"""U-T3-MCP: the MCP endpoint of the Tier 3 service (design §5.8; plan T5).

Each test goes through the whole service: the SDK's own MCP client talks Streamable HTTP to the FastAPI app
of ``create_local_app``, in process, and the service asks gitlab-emu with the real ``GitLabClient``. People
sign in with OAuth tokens that gitlab-emu issued to the installation's application.
"""

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx
import httpx2
import pytest
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp_types import CallToolResult, TextContent, TextResourceContents

from ai_review.adapters.gitlab.client import GitLabClient
from ai_review.adapters.state.sqlite import SqliteStateStore
from ai_review.adapters.state.summary_note import SummaryNoteStore
from ai_review.application.local_apply import LocalApplyService
from ai_review.application.local_review import (
    LocalReviewService,
    result_schema,
    review_instructions,
)
from ai_review.application.mr_lease import MrLease
from ai_review.domain.findings import Severity
from ai_review.domain.secrets import SecretValue
from ai_review.domain.signing import Signer
from ai_review.http.app import create_local_app
from ai_review.http.mcp import MAX_REQUEST_BYTES, ONLY_FROM_SKILL, McpDependencies, McpEndpoint
from ai_review.http.mcp_auth import AccessCheck, GitLabSignIn, PerPersonLimit
from ai_review.ports.config import LocalReviewDefaults
from ai_review.ports.gitlab import GitLabError, GitLabErrorKind
from tests.support.fakes import FakeClock
from tests.support.gitlab_world import BASE, TOKENS, World
from tests.unit.config.helpers import TEST_CLIENT_ID

SERVICE = "https://review.example"
DEFAULTS = LocalReviewDefaults(
    enabled_by_default=True,
    ignore=(),
    focus=(),
    severity_threshold=Severity.HIGH,
)
SKILL = 1  # min_skill_version in these tests


class Unreachable:
    """A GitLab that cannot be reached for the project lookup (U-T3-MCP-04, 503)."""

    async def project_id(self, path_or_id: str) -> int:
        raise GitLabError(GitLabErrorKind.UNAVAILABLE)


@dataclass
class Service:
    """The dependencies of one service. Each connection serves them with a new endpoint and app, inside the
    test's own task: the SDK runs an endpoint once, and must stop it in the task that started it. The server
    is stateless, so the sign-in cache and the limit, which live in the dependencies, carry over."""

    world: World
    deps: McpDependencies

    def app(self) -> tuple[McpEndpoint, Any]:
        endpoint = McpEndpoint(self.deps)
        return endpoint, create_local_app(authorization_server=BASE, mcp=endpoint)

    def token(
        self, who: str = "dev", *, client_id: str = TEST_CLIENT_ID, scopes: tuple[str, ...] = ("read_user",)
    ) -> str:
        state = self.world.emu.state
        user = next(u for u in state.users.values() if u.username == who)
        return state.add_oauth_token(user, client_id, scopes).token

    @asynccontextmanager
    async def raw(self, token: str | None = None) -> AsyncIterator[httpx2.AsyncClient]:
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        endpoint, app = self.app()
        async with (
            endpoint.running(),
            httpx2.AsyncClient(
                transport=httpx2.ASGITransport(app=app), base_url=SERVICE, headers=headers
            ) as http,
        ):
            yield http

    @asynccontextmanager
    async def client(self, token: str) -> AsyncIterator[Client]:
        async with (
            self.raw(token) as http,
            Client(streamable_http_client(f"{SERVICE}/mcp", http_client=http)) as c,
        ):
            yield c


@pytest.fixture
async def gitlab_http(world: World) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=world.emu.api), base_url=BASE) as http:
        yield http


@pytest.fixture
async def store(tmp_path: Path) -> AsyncIterator[SqliteStateStore]:
    async with SqliteStateStore(tmp_path / "ai-review.db") as opened:
        yield opened


def build(
    world: World,
    gitlab_http: httpx.AsyncClient,
    store: SqliteStateStore,
    *,
    per_hour: int = 100,
    project_gitlab: Any = None,
) -> Service:
    signer = Signer(SecretValue("k" * 32))
    gitlab = GitLabClient(
        base_url=BASE, token=SecretValue(TOKENS["bot"]), http=gitlab_http, clock=FakeClock(), signer=signer
    )
    clock = FakeClock()
    deps = McpDependencies(
        sign_in=GitLabSignIn(gitlab, client_id=TEST_CLIENT_ID, clock=clock),
        access=AccessCheck(gitlab, minimum=30),
        limit=PerPersonLimit(per_hour, clock=clock),
        reviews=LocalReviewService(
            gitlab=gitlab,
            mr_state=SummaryNoteStore(gitlab),
            defaults=DEFAULTS,
            signer=signer,
            versions=store,
        ),
        publisher=LocalApplyService(
            gitlab=gitlab,
            state_store=SummaryNoteStore,
            lease=MrLease(store, timedelta(seconds=30)),
            signer=signer,
            focus=DEFAULTS.focus,
        ),
        gitlab=project_gitlab or gitlab,
        min_skill_version=SKILL,
    )
    return Service(world, deps)


@pytest.fixture
def service(world: World, gitlab_http: httpx.AsyncClient, store: SqliteStateStore) -> Service:
    return build(world, gitlab_http, store)


def text(result: CallToolResult) -> str:
    block = result.content[0]
    assert isinstance(block, TextContent)
    return block.text


def refusal(result: CallToolResult) -> tuple[int, str]:
    assert result.is_error
    problem = json.loads(text(result))
    assert set(problem) == {"status", "name", "detail"}
    return problem["status"], problem["name"]


def brief_args(world: World, **extra: Any) -> dict[str, Any]:
    return {"project": world.monorepo.path, "mr": world.mr.iid, "skill_version": SKILL} | extra


# ── the brief through the whole service ──────────────────────────────────────


async def test_a_developer_gets_the_brief_of_an_open_mr(service: Service) -> None:
    world = service.world
    async with service.client(service.token()) as client:
        result = await client.call_tool("ai_review_brief", brief_args(world))
    assert not result.is_error
    brief = result.structured_content
    assert brief is not None
    assert (brief["project_id"], brief["mr_iid"], brief["publish"]) == (world.monorepo.id, world.mr.iid, True)
    assert brief == json.loads(text(result))
    assert brief["instructions"] == review_instructions()


async def test_the_project_may_be_given_by_its_id(service: Service) -> None:
    world = service.world
    async with service.client(service.token()) as client:
        result = await client.call_tool("ai_review_brief", brief_args(world, project=str(world.monorepo.id)))
    assert not result.is_error


# ── U-T3-MCP-01 to 03: what the server offers ───────────────────────────────


async def test_u_t3_mcp_01_the_brief_tool_is_read_only_and_only_for_the_skill(service: Service) -> None:
    async with service.client(service.token()) as client:
        tools = {tool.name: tool for tool in (await client.list_tools()).tools}
    assert set(tools) == {"ai_review_brief", "ai_review_submit"}
    brief = tools["ai_review_brief"]
    assert brief.annotations is not None and brief.annotations.read_only_hint is True
    assert brief.annotations.destructive_hint is False
    assert ONLY_FROM_SKILL in (brief.description or "")
    assert set(brief.input_schema["required"]) == {"project", "mr"}
    assert set(brief.input_schema["properties"]) == {"project", "mr", "skill_version"}


async def test_u_t3_mcp_01_the_submit_tool_is_a_write_tool_and_only_for_the_skill(service: Service) -> None:
    async with service.client(service.token()) as client:
        tools = {tool.name: tool for tool in (await client.list_tools()).tools}
    submit = tools["ai_review_submit"]
    assert submit.annotations is not None and submit.annotations.read_only_hint is False
    assert submit.annotations.idempotent_hint is False
    assert ONLY_FROM_SKILL in (submit.description or "")
    assert set(submit.input_schema["required"]) == {
        "project", "mr", "version", "fingerprint", "fingerprint_hmac", "head_sha", "result"
    }  # fmt: skip
    assert set(submit.input_schema["properties"]) == {
        "project", "mr", "version", "fingerprint", "fingerprint_hmac", "head_sha", "result", "skill_version",
        "agent", "model",
    }  # fmt: skip


async def test_u_t3_mcp_02_the_server_instructions_say_only_from_the_skill(service: Service) -> None:
    async with service.client(service.token()) as client:
        assert ONLY_FROM_SKILL in (client.instructions or "")


async def test_u_t3_mcp_03_the_resources_and_the_prompt_carry_the_briefs_text(service: Service) -> None:
    async with service.client(service.token()) as client:
        resources = {str(r.uri): r for r in (await client.list_resources()).resources}
        schema = (await client.read_resource("ai-review://schema/result")).contents[0]
        instructions = (await client.read_resource("ai-review://instructions")).contents[0]
        prompts = {p.name: p for p in (await client.list_prompts()).prompts}
        prompt = await client.get_prompt("ai-review")
        brief = (await client.call_tool("ai_review_brief", brief_args(service.world))).structured_content
    assert set(resources) == {"ai-review://schema/result", "ai-review://instructions"}
    assert all(ONLY_FROM_SKILL in (r.description or "") for r in resources.values())
    assert ONLY_FROM_SKILL in (prompts["ai-review"].description or "")
    assert isinstance(schema, TextResourceContents) and isinstance(instructions, TextResourceContents)
    assert json.loads(schema.text) == result_schema()
    assert brief is not None
    assert instructions.text == brief["instructions"] == review_instructions()
    message = prompt.messages[0].content
    assert isinstance(message, TextContent) and message.text == review_instructions()


# ── U-T3-MCP-04: every refusal is a tool error with its status ──────────────


async def test_u_t3_mcp_04_a_reporter_is_refused_403(service: Service) -> None:
    async with service.client(service.token("reporter")) as client:
        result = await client.call_tool("ai_review_brief", brief_args(service.world))
    assert refusal(result) == (403, "access-denied")


async def test_u_t3_mcp_04_someone_outside_the_project_is_refused_as_for_a_missing_project(
    service: Service,
) -> None:
    """The review of the Tier 3 MR, 2026-12-25: an outsider got 403 for a project the bot can see and 404 for
    one that does not exist, so they could tell that a private project exists; GitLab hides that."""
    async with service.client(service.token("outsider")) as client:
        outside = await client.call_tool("ai_review_brief", brief_args(service.world))
        missing = await client.call_tool("ai_review_brief", brief_args(service.world, project="grp/nothing"))
    assert refusal(outside) == refusal(missing) == (404, "project-not-found")
    assert outside.content == missing.content


async def test_u_t3_mcp_04_a_missing_mr_is_404(service: Service) -> None:
    async with service.client(service.token()) as client:
        result = await client.call_tool("ai_review_brief", brief_args(service.world, mr=999))
    assert refusal(result)[0] == 404


async def test_u_t3_mcp_04_a_missing_project_is_404(service: Service) -> None:
    async with service.client(service.token()) as client:
        result = await client.call_tool("ai_review_brief", brief_args(service.world, project="grp/nothing"))
    assert refusal(result) == (404, "project-not-found")


async def test_u_t3_mcp_04_too_many_requests_are_refused_429_for_that_person_only(
    world: World, gitlab_http: httpx.AsyncClient, store: SqliteStateStore
) -> None:
    service = build(world, gitlab_http, store, per_hour=2)
    dev, maintainer = service.token("dev"), service.token("maintainer")
    async with service.client(dev) as client:
        answers = [await client.call_tool("ai_review_brief", brief_args(world)) for _ in range(3)]
    assert [a.is_error for a in answers] == [False, False, True]
    assert refusal(answers[2]) == (429, "too-many-requests")
    async with service.client(maintainer) as client:
        assert not (await client.call_tool("ai_review_brief", brief_args(world))).is_error


async def test_u_t3_mcp_04_gitlab_unreachable_is_503(
    world: World, gitlab_http: httpx.AsyncClient, store: SqliteStateStore
) -> None:
    service = build(world, gitlab_http, store, project_gitlab=Unreachable())
    async with service.client(service.token()) as client:
        result = await client.call_tool("ai_review_brief", brief_args(world))
    assert refusal(result) == (503, "gitlab-unavailable")


# ── U-T3-MCP-05: no token, or one the service does not take ─────────────────

INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-11-25",
        "capabilities": {},
        "clientInfo": {"name": "t", "version": "1"},
    },
}
ACCEPT = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
CHALLENGE = (
    f'Bearer resource_metadata="{SERVICE}/.well-known/oauth-protected-resource/mcp", scope="read_user"'
)


async def test_u_t3_mcp_05_no_token_gets_401_with_where_to_sign_in(service: Service) -> None:
    async with service.raw() as http:
        answer = await http.post("/mcp", json=INITIALIZE, headers=ACCEPT)
    assert answer.status_code == 401
    assert answer.headers["www-authenticate"] == CHALLENGE
    assert answer.json()["type"] == "/v1/problems/invalid-token"  # ours: the SDK never saw the request


@pytest.mark.parametrize("kind", ["unknown", "another application", "more scopes", "a personal access token"])
async def test_u_t3_mcp_05_a_token_the_service_does_not_take_gets_401(service: Service, kind: str) -> None:
    if kind == "another application":
        token = service.token(client_id="9" * 64)
    elif kind == "more scopes":
        token = service.token(scopes=("read_user", "api"))
    else:
        token = {"unknown": "oauth-not-issued", "a personal access token": "dev-token"}[kind]
    async with service.raw(token) as http:
        answer = await http.post("/mcp", json=INITIALIZE, headers=ACCEPT)
    assert answer.status_code == 401
    assert answer.headers["www-authenticate"] == CHALLENGE + ', error="invalid_token"'


async def test_the_metadata_still_answers_without_a_token(service: Service) -> None:
    async with service.raw() as http:
        answer = await http.get("/.well-known/oauth-protected-resource/mcp")
    assert answer.status_code == 200
    assert answer.json()["authorization_servers"] == [BASE]


def test_the_mcp_endpoint_needs_the_authorization_server(service: Service) -> None:
    with pytest.raises(ValueError, match="authorization server"):
        create_local_app(mcp=McpEndpoint(service.deps))


# ── U-T3-MCP-06: the skill's version ─────────────────────────────────────────


@pytest.mark.parametrize("version", [None, 0])
async def test_u_t3_mcp_06_a_missing_or_old_skill_is_told_to_update(
    service: Service, version: int | None
) -> None:
    args = brief_args(service.world)
    if version is None:
        del args["skill_version"]
    else:
        args["skill_version"] = version
    async with service.client(service.token()) as client:
        result = await client.call_tool("ai_review_brief", args)
    assert refusal(result) == (426, "skill-too-old")
    assert json.loads(text(result))["detail"] == "Update the ai-review skill."


async def test_u_t3_mcp_06_a_newer_skill_is_accepted(service: Service) -> None:
    async with service.client(service.token()) as client:
        result = await client.call_tool("ai_review_brief", brief_args(service.world, skill_version=SKILL + 1))
    assert not result.is_error


# ── U-T3-MCP-07: the request size ────────────────────────────────────────────


def _ping(size: int) -> bytes:
    """A ping request of exactly ``size`` bytes."""
    head, tail = b'{"jsonrpc":"2.0","id":1,"method":"ping","params":{"_meta":{"pad":"', b'"}}}'
    return head + b"x" * (size - len(head) - len(tail)) + tail


@pytest.mark.parametrize(("size", "status"), [(MAX_REQUEST_BYTES, 200), (MAX_REQUEST_BYTES + 1, 413)])
async def test_u_t3_mcp_07_a_request_above_1_mib_is_refused(service: Service, size: int, status: int) -> None:
    headers = ACCEPT | {"MCP-Protocol-Version": "2025-11-25"}
    async with service.raw(service.token()) as http:
        answer = await http.post("/mcp", content=_ping(size), headers=headers)
    assert answer.status_code == status


# ── U-T3-MCP-08: malformed arguments ─────────────────────────────────────────


@pytest.mark.parametrize(
    "change",
    [
        {"mr": "seventeen"},
        {"mr": 0},
        {"project": ""},
        {"skill_version": "new"},
        {"mr": None},
    ],
)
async def test_u_t3_mcp_08_malformed_arguments_are_a_tool_error(
    service: Service, change: dict[str, Any]
) -> None:
    args = brief_args(service.world) | change
    async with service.client(service.token()) as client:
        result = await client.call_tool("ai_review_brief", args)
    assert result.is_error
    assert "Traceback" not in text(result) and 'File "' not in text(result)


async def test_u_t3_mcp_08_a_missing_argument_is_a_tool_error(service: Service) -> None:
    args = brief_args(service.world)
    del args["mr"]
    async with service.client(service.token()) as client:
        result = await client.call_tool("ai_review_brief", args)
    assert result.is_error
    assert "Traceback" not in text(result)


async def test_u_t3_mcp_08_an_unknown_argument_is_ignored_and_a_misspelled_one_refused(
    service: Service,
) -> None:
    """The SDK ignores arguments a tool does not take (it has no setting to refuse them). Every misspelling
    that matters is still refused: ``project`` and ``mr`` are required, and the skill's version is checked."""
    args = brief_args(service.world)
    async with service.client(service.token()) as client:
        assert not (await client.call_tool("ai_review_brief", args | {"color": "red"})).is_error
        del args["skill_version"]
        misspelled = await client.call_tool("ai_review_brief", args | {"skillVersion": SKILL})
    assert refusal(misspelled) == (426, "skill-too-old")


async def test_u_t3_mcp_04_a_project_id_that_does_not_exist_is_refused_as_for_a_non_member(
    service: Service,
) -> None:
    """GitLab answers "not a member" for it, so the service does not tell whether the project exists."""
    async with service.client(service.token()) as client:
        result = await client.call_tool("ai_review_brief", brief_args(service.world, project="99999"))
    assert refusal(result) == (404, "project-not-found")
