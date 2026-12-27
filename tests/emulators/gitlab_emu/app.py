"""The two ASGI apps of gitlab-emu: GitLab (REST, git over HTTP, OIDC) and the test-only control API."""

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import httpx
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from tests.emulators.gitlab_emu import api, git_http
from tests.emulators.gitlab_emu.model import DEVELOPER, MergeRequest
from tests.emulators.gitlab_emu.oidc import TokenIssuer
from tests.emulators.gitlab_emu.state import EmuError, Fault, GitLabState
from tests.emulators.gitlab_emu.webhooks import Delivery, deliver, note_payload

# GitLab 19.6.2's answer to an unknown, expired or revoked token, or a personal access token (recorded)
INVALID_TOKEN = {
    "error": "invalid_token",
    "error_description": "The access token is invalid",
    "state": "unauthorized",
}


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class NewUser(_Model):
    username: str
    token: str
    admin: bool = False


class NewProject(_Model):
    path: str
    repo: str  # path of a bare repository on disk
    default_branch: str = "main"
    members: dict[str, int] = Field(default_factory=dict)  # username → access level
    forked_from: str | None = None


class NewGroupOwner(_Model):
    group: str  # a group's full path
    username: str


class NewMergeRequest(_Model):
    project: str
    source_branch: str
    target_branch: str = "main"
    author: str
    title: str = "Change"
    description: str | None = None
    draft: bool = False
    labels: list[str] = Field(default_factory=list)
    source_project: str | None = None


class MergeRequestUpdate(_Model):
    draft: bool | None = None
    labels: list[str] | None = None
    refresh_head: bool = True  # after commits were pushed to the source branch
    state: Literal["opened", "merged", "closed"] | None = None


class NewPipeline(_Model):
    project: str  # where it ran
    sha: str
    jobs: dict[str, dict[str, Any]] = Field(default_factory=dict)  # job name → file_type → report (JSON)
    mr_project: str | None = None  # the MR it ran for
    mr_iid: int | None = None


class NewOAuthToken(_Model):
    """A token as GitLab issues one after a person signs in to an OAuth application (design §5.9)."""

    username: str
    application_uid: str
    scopes: list[str] = Field(default_factory=lambda: ["read_user"])
    expires_in_seconds: int = 7200


class OAuthTokenChange(_Model):
    token: str
    action: str  # revoke | expire


class PersonComment(_Model):
    project: str
    iid: int
    username: str
    body: str
    webhook: bool = True  # deliver a Note Hook to the project's hooks
    url: str | None = None  # or to this URL instead
    repeat: int = Field(default=1, ge=1)  # deliveries with the same X-Gitlab-Event-UUID
    discussion_id: str | None = None  # a reply in this discussion; None: a new plain comment
    created_at: str | None = None  # ISO time; None: the emulator's fixed time


class ThreadAction(_Model):
    project: str
    iid: int
    discussion_id: str
    username: str
    action: str  # resolve | unresolve | delete


class NewFault(_Model):
    method: str = "*"
    path: str  # regular expression over the raw request path
    status: int
    times: int = Field(default=1, ge=1)
    delay_s: float = Field(default=0.0, ge=0)


class NewIdToken(_Model):
    project: str  # the project whose pipeline runs the job (a fork's for a fork MR)
    audience: str = "ai-review"
    sha: str
    pipeline_id: int = 1000
    job_id: int = 5000
    lifetime_s: int = 300
    now: float | None = None
    signing: str = "valid"  # valid | stranger | none
    extra: dict[str, Any] = Field(default_factory=dict)


@dataclass
class GitLabEmulator:
    api: FastAPI
    control: FastAPI
    state: GitLabState
    issuer: TokenIssuer


def create_emulator(
    *, base_url: str = "http://gitlab-emu", webhook_http: httpx.AsyncClient | None = None
) -> GitLabEmulator:
    state = GitLabState()
    issuer = TokenIssuer(issuer=base_url)
    sender = webhook_http or httpx.AsyncClient(timeout=10)
    gitlab = FastAPI(title="gitlab-emu", openapi_url=None, docs_url=None, redoc_url=None)
    control = FastAPI(title="gitlab-emu control", openapi_url=None, docs_url=None, redoc_url=None)

    @gitlab.get("/.well-known/openid-configuration")
    async def discovery() -> dict[str, Any]:
        return issuer.discovery()

    @gitlab.get("/oauth/discovery/keys")
    async def jwks() -> dict[str, Any]:
        return issuer.jwks()

    @gitlab.get("/.well-known/oauth-authorization-server")
    async def oauth_metadata() -> dict[str, Any]:
        """GitLab's OAuth metadata (RFC 8414), with the keys GitLab 19.6.2 sends that sign-in uses."""
        return {
            "issuer": base_url,
            "authorization_endpoint": f"{base_url}/oauth/authorize",
            "token_endpoint": f"{base_url}/oauth/token",
            "revocation_endpoint": f"{base_url}/oauth/revoke",
            "introspection_endpoint": f"{base_url}/oauth/introspect",
            "registration_endpoint": f"{base_url}/oauth/register",
            "jwks_uri": f"{base_url}/oauth/discovery/keys",
            "scopes_supported": ["api", "read_api", "read_user", "openid", "profile", "email"],
            "response_types_supported": ["code"],
            "grant_types_supported": [
                "authorization_code",
                "client_credentials",
                "device_code",
                "refresh_token",
            ],
            "token_endpoint_auth_methods_supported": ["client_secret_basic", "client_secret_post"],
            "code_challenge_methods_supported": ["plain", "S256"],
        }

    @gitlab.get("/oauth/token/info")
    async def token_info(request: Request) -> JSONResponse:
        """``GET /oauth/token/info`` as GitLab 19.6.2 answers it (recorded): only for a valid OAuth token."""
        bearer = request.headers.get("authorization", "").removeprefix("Bearer ").strip()
        found = state.oauth_tokens.get(bearer)
        state.calls.append({"method": "GET", "path": "/oauth/token/info", "user": None, "status": 0})
        if found is None or not found.valid:
            state.calls[-1]["status"] = 401
            return JSONResponse(INVALID_TOKEN, status_code=401)
        state.calls[-1]["status"] = 200
        return JSONResponse(
            {
                "resource_owner_id": found.user_id,
                "scope": list(found.scopes),
                "scopes": list(found.scopes),
                "expires_in": found.expires_in_seconds,
                "expires_in_seconds": found.expires_in_seconds,
                "application": {"uid": found.application_uid},
                "created_at": 1797800000,
            }
        )

    @gitlab.api_route(
        "/api/v4/{rest:path}", methods=["GET", "POST", "PUT", "DELETE"], include_in_schema=False
    )
    async def rest(request: Request, rest: str) -> Response:
        return await api.dispatch(state, request)

    @gitlab.get("/_objects/{key}", include_in_schema=False)
    async def objects(request: Request, key: str) -> Response:
        """The object storage artifact downloads are redirected to: records who came, and with what."""
        state.object_requests.append(
            {"host": request.url.hostname, "private_token": "private-token" in request.headers}
        )
        if key not in state.objects:
            return Response(status_code=404)
        return Response(state.objects[key], media_type="application/octet-stream")

    @gitlab.api_route(
        "/{namespace}/{name}.git/{git_path:path}", methods=["GET", "POST"], include_in_schema=False
    )
    async def git(request: Request, namespace: str, name: str, git_path: str) -> Response:
        return await git_http.serve(state, request, f"{namespace}/{name}", git_path)

    # ── control ──────────────────────────────────────────────────────────────

    @control.exception_handler(EmuError)
    async def emu_error(request: Request, error: EmuError) -> JSONResponse:
        return JSONResponse({"message": error.message}, status_code=error.status)

    def user(username: str) -> Any:
        found = next((u for u in state.users.values() if u.username == username), None)
        if found is None:
            raise HTTPException(404, f"no user {username}")
        return found

    def project(path: str) -> Any:
        found = next((p for p in state.projects.values() if p.path == path), None)
        if found is None:
            raise HTTPException(404, f"no project {path}")
        return found

    def merge_request(path: str, iid: int) -> MergeRequest:
        found = state.merge_requests.get((project(path).id, iid))
        if found is None:
            raise HTTPException(404, f"no MR {path}!{iid}")
        return found

    @control.post("/_emu/reset")
    async def reset() -> dict[str, bool]:
        state.__init__()  # type: ignore[misc]
        return {"reset": True}

    @control.post("/_emu/users")
    async def add_user(new: NewUser) -> dict[str, Any]:
        created = state.add_user(new.username, new.token, admin=new.admin)
        return {"id": created.id, "username": created.username}

    @control.post("/_emu/projects")
    async def add_project(new: NewProject) -> dict[str, Any]:
        forked = project(new.forked_from).id if new.forked_from else None
        created = state.add_project(
            new.path, Path(new.repo), default_branch=new.default_branch, forked_from=forked
        )
        for username, level in new.members.items():
            created.members[user(username).id] = level
        return {"id": created.id, "path": created.path}

    @control.post("/_emu/group-owners")
    async def add_group_owner(new: NewGroupOwner) -> dict[str, Any]:
        state.group_owners.setdefault(new.group, set()).add(user(new.username).id)
        return {"group": new.group, "owner": new.username}

    @control.get("/_emu/group-apps/{group:path}")
    async def group_apps(group: str) -> list[dict[str, Any]]:
        return [
            {"id": a.id, "application_id": a.application_id, "name": a.name, "callback_url": a.callback_url,
             "scopes": a.scopes, "confidential": a.confidential}
            for a in state.group_apps.get(group, [])
        ]  # fmt: skip

    @control.post("/_emu/merge_requests")
    async def add_merge_request(new: NewMergeRequest) -> dict[str, Any]:
        created = state.add_merge_request(
            project(new.project),
            source_branch=new.source_branch,
            target_branch=new.target_branch,
            author=user(new.author),
            title=new.title,
            description=new.description,
            draft=new.draft,
            labels=new.labels,
            source_project=project(new.source_project) if new.source_project else None,
        )
        return {"iid": created.iid, "project_id": created.project_id, "head_sha": state.shas(created)[2]}

    @control.post("/_emu/merge_requests/{path:path}/{iid}/update")
    async def update_merge_request(path: str, iid: int, update: MergeRequestUpdate) -> dict[str, Any]:
        mr = merge_request(path, iid)
        if update.draft is not None:
            mr.draft = update.draft
        if update.labels is not None:
            mr.labels = sorted(update.labels)
        if update.state is not None:
            mr.state = update.state
        if update.refresh_head:
            state.refresh_head(mr)
        return {"head_sha": state.shas(mr)[2]}

    @control.get("/_emu/merge_requests/{path:path}/{iid}")
    async def inspect(path: str, iid: int) -> dict[str, Any]:
        mr = merge_request(path, iid)
        return {
            "discussions": [d.as_json(mr) for d in mr.discussions],
            "drafts": [d.as_json(mr) for d in mr.drafts],
            "mr": state.mr_json(mr),
        }

    @control.post("/_emu/pipelines")
    async def add_pipeline(new: NewPipeline) -> dict[str, Any]:
        """A finished pipeline whose jobs uploaded report artifacts (``artifacts:reports``)."""
        mr = merge_request(new.mr_project, new.mr_iid) if new.mr_project and new.mr_iid else None
        jobs = {
            name: {kind: json.dumps(report).encode() for kind, report in reports.items()}
            for name, reports in new.jobs.items()
        }
        created = state.add_pipeline(project(new.project), new.sha, jobs, mr)
        return {
            "id": created.id,
            "project_id": created.project_id,
            "jobs": {j.name: j.id for j in created.jobs},
        }

    @control.post("/_emu/oauth-tokens")
    async def add_oauth_token(new: NewOAuthToken) -> dict[str, str]:
        """A person signed in: GitLab issued an OAuth token to the application ``application_uid``."""
        found = state.add_oauth_token(
            user(new.username), new.application_uid, tuple(new.scopes), new.expires_in_seconds
        )
        return {"token": found.token}

    @control.post("/_emu/oauth-tokens/change")
    async def change_oauth_token(change: OAuthTokenChange) -> dict[str, bool]:
        found = state.oauth_tokens.get(change.token)
        if found is None:
            raise HTTPException(404, "no such token")
        if change.action == "revoke":
            found.revoked = True
        elif change.action == "expire":
            found.expires_in_seconds = 0
        else:
            raise HTTPException(422, "action must be revoke or expire")
        return {"valid": found.valid}

    @control.post("/_emu/comments")
    async def comment(new: PersonComment) -> dict[str, Any]:
        """A person comments in an MR; GitLab then delivers a Note Hook."""
        p, author = project(new.project), user(new.username)
        mr = merge_request(new.project, new.iid)
        if new.discussion_id is None:
            discussion, note = state.add_note(mr, new.body, author, individual=True)
        else:
            from tests.emulators.gitlab_emu.model import Note

            discussion = state.discussion(mr, new.discussion_id)
            note = Note(id=state.ids.next("note"), body=new.body, author=author)
            state.reply(discussion, note)
        if new.created_at is not None:
            note.created_at = new.created_at
        deliveries: list[Delivery] = []
        if new.webhook:
            payload = note_payload(state, p, mr, discussion, note, author)
            targets = [(new.url, None)] if new.url else [(h.url, h.token) for h in p.hooks if h.note_events]
            for url, token in targets:
                first = await deliver(sender, url or "", payload, token=token)
                deliveries.append(first)
                for _ in range(new.repeat - 1):
                    deliveries.append(
                        await deliver(sender, url or "", payload, token=token, event_uuid=first.event_uuid)
                    )
        return {
            "note_id": note.id,
            "discussion_id": discussion.id,
            "deliveries": [
                {"url": d.url, "status": d.status, "event_uuid": d.event_uuid} for d in deliveries
            ],
        }

    @control.post("/_emu/threads")
    async def thread(action: ThreadAction) -> dict[str, Any]:
        """A person resolves, reopens or deletes a thread (design §3.6)."""
        mr = merge_request(action.project, action.iid)
        found = state.discussion(mr, action.discussion_id)
        if action.action == "delete":
            mr.discussions = [d for d in mr.discussions if d.id != found.id]
        elif action.action in {"resolve", "unresolve"}:
            found.set_resolved(action.action == "resolve", user(action.username))
        else:
            raise HTTPException(422, "action must be resolve, unresolve or delete")
        return {"ok": True}

    @control.post("/_emu/faults")
    async def add_fault(new: NewFault) -> dict[str, int]:
        state.faults.append(
            Fault(
                method=new.method.upper(),
                path=re.compile(new.path),
                status=new.status,
                remaining=new.times,
                delay_s=new.delay_s,
            )
        )
        return {"faults": len(state.faults)}

    @control.get("/_emu/calls")
    async def calls() -> list[dict[str, Any]]:
        return state.calls

    @control.post("/_emu/id-tokens")
    async def id_token(new: NewIdToken) -> dict[str, str]:
        p = project(new.project)
        token = issuer.mint(
            project_id=p.id,
            project_path=p.path,
            audience=new.audience,
            sha=new.sha,
            pipeline_id=new.pipeline_id,
            job_id=new.job_id,
            now=new.now,
            lifetime_s=new.lifetime_s,
            signing=new.signing,
            extra=new.extra,
        )
        return {"token": token}

    @control.get("/_emu/health")
    async def health() -> JSONResponse:
        return JSONResponse({"projects": len(state.projects), "developer_level": DEVELOPER})

    return GitLabEmulator(api=gitlab, control=control, state=state, issuer=issuer)
