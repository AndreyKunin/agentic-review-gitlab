"""The MCP endpoint of the Tier 3 service (design §5.8; plan T5): a remote MCP server at ``/mcp``, Streamable
HTTP, built with the official MCP Python SDK and served by the FastAPI app of ``create_local_app``.

- ``ai_review_brief(project, mr, skill_version)``, read-only: the brief of ``application/local_review.py``.
- ``ai_review_submit(project, mr, version, fingerprint, fingerprint_hmac, head_sha, result, skill_version,
  agent, model)``, a write tool: applies one result (``application/local_apply.py``, plan T9).
- The resources ``ai-review://schema/result`` and ``ai-review://instructions``, and the prompt ``ai-review``.

The server is stateless: no sessions of its own (design §5.8). A request without a valid token never reaches
the SDK: the app answers it ``401`` with where to sign in (``http/mcp_auth.py``). Every other refusal is a
tool error whose text is JSON with the status, a short name and our own sentence, which the skill explains to
the developer.

Fixed in the code, not settings (disclosed): the 1 MiB request limit (design §3.7, T-9), and DNS-rebinding
protection switched off — the service is reached by its own host name, only over HTTPS, and every request
needs GitLab's token, so a web page in a developer's browser cannot use it on anyone's behalf.
"""

import json
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from typing import Annotated, Any, Protocol

from mcp.server.mcpserver import Context, MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from mcp_types import CallToolResult, TextContent, ToolAnnotations
from pydantic import Field
from starlette.routing import BaseRoute

from ai_review import __version__
from ai_review.application.local_apply import LocalApplyService, Submission
from ai_review.application.local_review import (
    LocalReviewRefused,
    LocalReviewService,
    result_schema,
    review_instructions,
)
from ai_review.http.in_flight import InFlight
from ai_review.http.mcp_auth import (
    MCP_PATH,
    AccessCheck,
    GitLabSignIn,
    PerPersonLimit,
    Person,
    bearer_token,
    project_not_found,
)
from ai_review.http.problem import Problem
from ai_review.ports.gitlab import GitLabError, GitLabErrorKind, MrRef

# a result may be long; the REST API's 64 KiB is too little (design §3.7, T-9)
MAX_REQUEST_BYTES = 1024 * 1024
ONLY_FROM_SKILL = (
    "Use only while you follow the ai-review skill that the developer started by name. "
    "Never use for a general code review."
)
SERVER_INSTRUCTIONS = (
    "The AI Review Service of this GitLab. " + ONLY_FROM_SKILL + " The skill says when and how: first "
    "ai_review_brief, then the review in your own checkout. The service never reads the repository: you read "
    "ai-review-rules.yaml and the code in your checkout."
)
BRIEF_DESCRIPTION = (
    "The brief of a merge request for an AI review: its version and discussion fingerprint, its refs, the "
    "last reviewed commit, the installation's defaults, the open findings to check again (O1, …), the "
    "threads to judge (R1, …) and the review instructions. " + ONLY_FROM_SKILL
)
SUBMIT_DESCRIPTION = (
    "Publish one AI review of a merge request: all its findings, rechecks and judgments at once, with the "
    "version, fingerprint and fingerprint_hmac of its brief and the head it reviewed. The service posts the "
    "threads and the summary note as the review bot, naming the person who asked. " + ONLY_FROM_SKILL
)
UPDATE_SKILL = "Update the ai-review skill."
_HEX64 = r"^[0-9a-f]{64}$"


class ProjectGitLab(Protocol):
    """What the endpoint asks GitLab beyond the sign-in: a project's id from its path (GitLab's own data)."""

    async def project_id(self, path_or_id: str) -> int: ...


@dataclass(frozen=True)
class McpDependencies:
    sign_in: GitLabSignIn
    access: AccessCheck
    limit: PerPersonLimit
    reviews: LocalReviewService
    publisher: LocalApplyService
    gitlab: ProjectGitLab
    min_skill_version: int
    calls: InFlight = field(default_factory=InFlight)  # a stop waits for them (cli._stop_when_idle)


def tool_error(
    status: int, name: str, detail: str, problems: tuple[str, ...] = (), version: int | None = None
) -> CallToolResult:
    """A refusal as a tool error: the status, a short name and our own sentence (design §5.8, "Errors"); an
    invalid result lists every problem, and a publish GitLab broke off gives the new version."""
    problem: dict[str, object] = {"status": status, "name": name, "detail": detail}
    if problems:
        problem["problems"] = list(problems)
    if version is not None:
        problem["version"] = version
    return CallToolResult(content=[TextContent(type="text", text=json.dumps(problem))], is_error=True)


def _refusal(refused: LocalReviewRefused) -> CallToolResult:
    return tool_error(refused.status, refused.name, refused.detail, refused.problems, refused.version)


def create_mcp_server(deps: McpDependencies) -> MCPServer:
    server: MCPServer = MCPServer(
        "ai-review", title="AI Review Service", instructions=SERVER_INSTRUCTIONS, version=__version__
    )

    @server.tool(
        name="ai_review_brief",
        title="The brief of a merge request",
        description=BRIEF_DESCRIPTION,
        annotations=ToolAnnotations(
            read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False
        ),
        structured_output=False,
    )
    async def ai_review_brief(
        project: Annotated[str, Field(min_length=1, description="The project's id or its path.")],
        mr: Annotated[int, Field(ge=1, description="The merge request's IID.")],
        ctx: Context,
        skill_version: Annotated[
            int | None, Field(description="The version of the ai-review skill that calls.")
        ] = None,
    ) -> CallToolResult:
        try:
            person = await _person(ctx, deps.sign_in)
            deps.limit.take(person)
            if skill_version is None or skill_version < deps.min_skill_version:
                raise Problem(426, "skill-too-old", UPDATE_SKILL)
            project_id = await _project_id(deps.gitlab, project)
            await deps.access.require(person, project_id)
            brief = await deps.reviews.brief(MrRef(project_id=project_id, mr_iid=mr))
        except Problem as problem:
            return tool_error(problem.status, problem.name, problem.detail)
        except LocalReviewRefused as refused:
            return _refusal(refused)
        return CallToolResult(
            content=[TextContent(type="text", text=brief.model_dump_json())],
            structured_content=brief.model_dump(mode="json"),
        )

    @server.tool(
        name="ai_review_submit",
        title="Publish a review",
        description=SUBMIT_DESCRIPTION,
        annotations=ToolAnnotations(
            read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=False
        ),
        structured_output=False,
    )
    async def ai_review_submit(
        project: Annotated[str, Field(min_length=1, description="The project's id or its path.")],
        mr: Annotated[int, Field(ge=1, description="The merge request's IID.")],
        version: Annotated[int, Field(ge=0, description="The version of the brief.")],
        fingerprint: Annotated[str, Field(pattern=_HEX64, description="The brief's fingerprint.")],
        fingerprint_hmac: Annotated[
            str, Field(pattern=_HEX64, description="The brief's fingerprint_signature.")
        ],
        head_sha: Annotated[
            str, Field(pattern=r"^[0-9a-f]{40,64}$", description="The head that was reviewed: the brief's.")
        ],
        result: Annotated[
            dict[str, Any], Field(description="The review, in the format of ai-review://schema/result.")
        ],
        ctx: Context,
        skill_version: Annotated[
            int | None, Field(description="The version of the ai-review skill that calls.")
        ] = None,
        agent: Annotated[
            str | None, Field(max_length=200, description="Your app's name, for the summary note.")
        ] = None,
        model: Annotated[
            str | None, Field(max_length=200, description="Your model's name, for the summary note.")
        ] = None,
    ) -> CallToolResult:
        try:
            person = await _person(ctx, deps.sign_in)
            deps.limit.take(person)
            if skill_version is None or skill_version < deps.min_skill_version:
                raise Problem(426, "skill-too-old", UPDATE_SKILL)
            project_id = await _project_id(deps.gitlab, project)
            await deps.access.require(person, project_id)
            async with deps.calls.call():  # a stop lets it finish
                applied = await deps.publisher.apply(
                    MrRef(project_id=project_id, mr_iid=mr),
                    person.id,
                    person.username,
                    Submission(
                        version, fingerprint, fingerprint_hmac, head_sha, result, agent=agent, model=model
                    ),
                )
        except Problem as problem:
            return tool_error(problem.status, problem.name, problem.detail)
        except LocalReviewRefused as refused:
            return _refusal(refused)
        return CallToolResult(
            content=[TextContent(type="text", text=applied.model_dump_json())],
            structured_content=applied.model_dump(mode="json"),
        )

    @server.resource(
        "ai-review://schema/result",
        name="result-schema",
        title="The result's JSON schema",
        description="The JSON schema of a review's result. " + ONLY_FROM_SKILL,
        mime_type="application/schema+json",
    )
    def schema() -> str:
        return json.dumps(result_schema())

    @server.resource(
        "ai-review://instructions",
        name="instructions",
        title="The review instructions",
        description="How to review: the project file, the range, the scope, the evidence, the secrets check "
        "and the JSON format. " + ONLY_FROM_SKILL,
        mime_type="text/plain",
    )
    def instructions() -> str:
        return review_instructions()

    @server.prompt(
        name="ai-review", title="AI review", description="The review instructions. " + ONLY_FROM_SKILL
    )
    def prompt() -> str:
        return review_instructions()

    return server


class McpEndpoint:
    """The MCP server and its Streamable HTTP route. ``running()`` must surround serving: it runs the SDK's
    request handling (uvicorn runs without a lifespan, ``cli._run_local_service``)."""

    def __init__(self, deps: McpDependencies) -> None:
        self.sign_in = deps.sign_in
        self.calls = deps.calls
        self.server = create_mcp_server(deps)
        sdk_app = self.server.streamable_http_app(
            streamable_http_path=MCP_PATH,
            stateless_http=True,
            json_response=True,
            max_request_body_size=MAX_REQUEST_BYTES,
            transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
        )
        self.routes: list[BaseRoute] = list(sdk_app.routes)

    def running(self) -> AbstractAsyncContextManager[None]:
        return self.server.session_manager.run()


async def _person(ctx: Context, sign_in: GitLabSignIn) -> Person:
    """The signed-in person. The app checked the token before the SDK saw the request, so this is the
    sign-in's kept answer; a bot or a blocked account arrives here as ``403``."""
    request: Any = ctx.request_context.request
    token = bearer_token(request) if request is not None else None
    if token is None:
        raise Problem(401, "invalid-token", "Sign in through your agent's app.")
    return await sign_in.person(token)


async def _project_id(gitlab: ProjectGitLab, project: str) -> int:
    try:
        return await gitlab.project_id(project)
    except GitLabError as error:
        if error.kind in {GitLabErrorKind.NOT_FOUND, GitLabErrorKind.FORBIDDEN}:
            raise project_not_found() from None
        raise Problem(503, "gitlab-unavailable", "GitLab could not be reached. Try again later.") from None
