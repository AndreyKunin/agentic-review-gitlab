"""The REST subset of gitlab-emu (`/api/v4/…`): exactly the calls the reviewer's GitLab client makes.

Routing works on the raw, still-encoded path, because GitLab accepts a project path as one encoded segment
(``local%2Fagent-review``) and a file path likewise (``services%2Fpipeline%2Fapp.py``).
"""

import asyncio
import json
import re
from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import parse_qs, unquote

from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from tests.emulators.gitlab_emu.model import (
    DEVELOPER,
    REPORTER,
    Draft,
    MergeRequest,
    Project,
    User,
    git,
)
from tests.emulators.gitlab_emu.state import NOT_FOUND, EmuError, GitLabState

type Handler = Callable[["Call"], Awaitable[Response]]


class Call:
    def __init__(
        self,
        state: GitLabState,
        request: Request,
        user: User,
        params: dict[str, str],
        query: dict[str, str],
        body: Any,
    ) -> None:
        self.state, self.request, self.user, self.params, self.query, self.body = (
            state,
            request,
            user,
            params,
            query,
            body,
        )

    def project(self) -> Project:
        return self.state.project(unquote(self.params["project"]), self.user)

    def mr(self) -> tuple[Project, MergeRequest]:
        project = self.project()
        return project, self.state.merge_request(project, int(self.params["iid"]))

    def need(self, level: int) -> Project:
        project = self.project()
        if not self.user.admin and project.members.get(self.user.id, 0) < level:
            raise EmuError(403, "403 Forbidden")
        return project

    def field(self, name: str) -> Any:
        if isinstance(self.body, dict) and name in self.body:
            return self.body[name]
        return self.query.get(name)


def _page(call: Call, items: list[Any]) -> Response:
    page = int(call.query.get("page", "1") or 1)
    per_page = min(int(call.query.get("per_page", "20") or 20), 100)
    chunk = items[(page - 1) * per_page : page * per_page]
    total_pages = max(1, -(-len(items) // per_page))
    headers = {
        "x-page": str(page),
        "x-per-page": str(per_page),
        "x-total": str(len(items)),
        "x-total-pages": str(total_pages),
        "x-next-page": str(page + 1) if page < total_pages else "",
    }
    return JSONResponse(chunk, headers=headers)


# ── handlers ─────────────────────────────────────────────────────────────────


async def current_user(call: Call) -> Response:
    return JSONResponse({**call.user.as_json(), "is_admin": call.user.admin, "bot": False})


async def version(call: Call) -> Response:
    return JSONResponse({"version": "19.6.2-emu", "revision": "emu"})


async def users(call: Call) -> Response:
    wanted = call.query.get("username")
    return JSONResponse([u.as_json() for u in call.state.users.values() if wanted in {None, u.username}])


async def project(call: Call) -> Response:
    p = call.project()
    return JSONResponse(
        {
            "id": p.id,
            "path_with_namespace": p.path,
            "default_branch": p.default_branch,
            "http_url_to_repo": f"http://gitlab-emu/{p.path}.git",
            "ssh_url_to_repo": f"git@gitlab-emu:{p.path}.git",
            "forked_from_project": {"id": p.forked_from} if p.forked_from else None,
        }
    )


def _project_json(p: Project) -> dict[str, Any]:
    return {
        "id": p.id,
        "path_with_namespace": p.path,
        "default_branch": p.default_branch,
        "http_url_to_repo": f"http://gitlab-emu/{p.path}.git",
        "ssh_url_to_repo": f"git@gitlab-emu:{p.path}.git",
        "archived": False,
        "forked_from_project": {"id": p.forked_from} if p.forked_from else None,
    }


def _visible(call: Call, projects: list[Project]) -> list[Project]:
    """The projects the caller is a member of, at ``min_access_level`` or above (admins: all); ``active=true``
    leaves out the projects scheduled for deletion."""
    level = int(call.query.get("min_access_level", "0") or 0)
    active = str(call.query.get("active", "")).lower() == "true"
    return [
        p for p in sorted(projects, key=lambda q: q.id)
        if (call.user.admin or p.members.get(call.user.id, 0) >= max(level, 10))
        and not (active and p.pending_delete)
    ]  # fmt: skip


async def projects(call: Call) -> Response:
    """GET /projects: as GitLab, the projects the token's user can see; ``min_access_level`` narrows them."""
    return _page(call, [_project_json(p) for p in _visible(call, list(call.state.projects.values()))])


async def group_projects(call: Call) -> Response:
    """GET /groups/:id/projects: projects directly in the group, or below it with ``include_subgroups``."""
    group = unquote(call.params["group"])
    nested = str(call.query.get("include_subgroups", "")).lower() == "true"
    found = [
        p for p in call.state.projects.values()
        if p.path.rsplit("/", 1)[0] == group or (nested and p.path.startswith(group + "/"))
    ]  # fmt: skip
    if not found:
        raise EmuError(404, "404 Group Not Found")
    return _page(call, [_project_json(p) for p in _visible(call, found)])


async def merge_request(call: Call) -> Response:
    _, mr = call.mr()
    return JSONResponse(call.state.mr_json(mr))


async def versions(call: Call) -> Response:
    _, mr = call.mr()
    base, start, head = call.state.shas(mr)
    return JSONResponse(
        [
            {
                "id": 1,
                "head_commit_sha": head,
                "base_commit_sha": base,
                "start_commit_sha": start,
                "created_at": "2026-11-27T10:00:00.000Z",
                "merge_request_id": mr.id,
                "state": "collected",
                "real_size": "1",
                "patch_id_sha": head,
            }
        ]
    )


async def file_raw(call: Call) -> Response:
    p = call.project()
    path, ref = unquote(call.params["file"]), call.query.get("ref", p.default_branch)
    try:
        content = await asyncio.to_thread(_show, p, ref, path)
    except Exception:
        raise EmuError(404, "404 File Not Found") from None
    return Response(content, media_type="text/plain")


def _show(p: Project, ref: str, path: str) -> bytes:
    import subprocess

    return subprocess.run(
        ["git", "-C", str(p.repo), "show", f"{ref}:{path}"], capture_output=True, check=True
    ).stdout


async def tree(call: Call) -> Response:
    p = call.project()
    ref = call.query.get("ref", p.default_branch)
    args = ["ls-tree", "-t", ref] + (["-r"] if call.query.get("recursive") == "true" else [])
    try:
        listing = await asyncio.to_thread(git, p.repo, *args)
    except Exception:
        raise EmuError(404, "404 Tree Not Found") from None
    items = []
    for line in listing.splitlines():
        meta, path = line.split("\t", 1)
        mode, kind, sha = meta.split()
        items.append({"id": sha, "name": path.rsplit("/", 1)[-1], "type": kind, "path": path, "mode": mode})
    return _page(call, items)


async def member(call: Call) -> Response:
    p = call.project()
    uid = int(call.params["uid"])
    level = p.members.get(uid)
    if level is None or uid not in call.state.users:
        raise EmuError(404, NOT_FOUND)
    return JSONResponse({**call.state.users[uid].as_json(), "access_level": level, "expires_at": None})


async def notes(call: Call) -> Response:
    _, mr = call.mr()
    if call.request.method == "POST":
        call.need(REPORTER)
        discussion, note = call.state.add_note(mr, str(call.field("body") or ""), call.user, individual=True)
        return JSONResponse(note.as_json(mr, discussion), status_code=201)
    items = [n.as_json(mr, d) for d in mr.discussions for n in d.notes]
    items.sort(key=lambda n: n["id"], reverse=call.query.get("sort") != "asc")
    return _page(call, items)


async def get_note(call: Call) -> Response:
    _, mr = call.mr()
    for discussion in mr.discussions:
        for item in discussion.notes:
            if item.id == int(call.params["note"]):
                return JSONResponse(item.as_json(mr, discussion))
    raise EmuError(404, NOT_FOUND)


async def pipeline_jobs(call: Call) -> Response:
    p = call.project()
    pipeline = call.state.pipelines.get(int(call.params["pipeline"]))
    if pipeline is None or pipeline.project_id != p.id:
        raise EmuError(404, "404 Not found")
    jobs = [
        {
            "id": job.id,
            "name": job.name,
            "status": "success",
            "pipeline": {"id": pipeline.id, "project_id": p.id, "sha": pipeline.sha},
            "artifacts": [
                {
                    "file_type": kind,
                    "size": len(content),
                    "filename": f"gl-{kind}-report.json",
                    "file_format": "raw",
                }
                for kind, content in job.reports.items()
            ],
        }
        for job in pipeline.jobs
    ]
    return _page(call, jobs)


async def job_artifacts(call: Call) -> Response:
    p = call.need(DEVELOPER)  # the Secret Detection template sets artifacts:access: developer
    job = call.state.job(p, int(call.params["job"]))
    kind = call.query.get("file_type", "archive")
    if kind not in job.reports:
        raise EmuError(404, "404 Not found")
    if call.state.redirect_artifacts:
        key = f"{job.id}-{kind}"
        call.state.objects[key] = job.reports[kind]
        return Response(status_code=302, headers={"location": f"http://object-store.emu/_objects/{key}"})
    return Response(job.reports[kind], media_type="application/octet-stream")


async def note(call: Call) -> Response:
    _, mr = call.mr()
    call.need(REPORTER)
    for discussion in mr.discussions:
        for item in discussion.notes:
            if item.id == int(call.params["note"]):
                if item.author.id != call.user.id:
                    raise EmuError(403, "403 Forbidden")
                if call.request.method == "DELETE":  # a note alone in its discussion takes it along
                    discussion.notes.remove(item)
                    if not discussion.notes:
                        mr.discussions.remove(discussion)
                    return Response(status_code=204)
                item.body = str(call.field("body") or "")
                return JSONResponse(item.as_json(mr, discussion))
    raise EmuError(404, NOT_FOUND)


async def discussions(call: Call) -> Response:
    _, mr = call.mr()
    # as GitLab: plain comments are listed too, each as an individual discussion (recording)
    return _page(call, [d.as_json(mr) for d in mr.discussions])


async def discussion(call: Call) -> Response:
    _, mr = call.mr()
    found = call.state.discussion(mr, call.params["discussion"])
    if call.request.method == "PUT":
        call.need(REPORTER)
        found.set_resolved(str(call.field("resolved")).lower() == "true", call.user)
    return JSONResponse(found.as_json(mr))


async def discussion_notes(call: Call) -> Response:
    _, mr = call.mr()
    call.need(REPORTER)
    found = call.state.discussion(mr, call.params["discussion"])
    from tests.emulators.gitlab_emu.model import Note

    new = Note(id=call.state.ids.next("note"), body=str(call.field("body") or ""), author=call.user)
    call.state.reply(found, new)
    return JSONResponse(new.as_json(mr, found), status_code=201)


async def draft_notes(call: Call) -> Response:
    _, mr = call.mr()
    if call.request.method == "POST":
        call.need(REPORTER)
        reply_to = call.field("in_reply_to_discussion_id")
        if reply_to is not None:
            call.state.discussion(mr, str(reply_to))
        draft = Draft(
            id=call.state.ids.next("draft"),
            author=call.user,
            note=str(call.field("note") or ""),
            position=call.field("position"),
            in_reply_to=str(reply_to) if reply_to is not None else None,
            resolve=bool(call.field("resolve_discussion")),
        )
        mr.drafts.append(draft)
        return JSONResponse(draft.as_json(mr), status_code=201)
    return _page(call, [d.as_json(mr) for d in mr.drafts if d.author.id == call.user.id])


async def draft_note(call: Call) -> Response:
    _, mr = call.mr()
    call.need(REPORTER)
    if call.request.method == "PUT":  # as GitLab 19.6: the author edits the draft in place (recorded)
        for draft in mr.drafts:
            if draft.id == int(call.params["draft"]) and draft.author.id == call.user.id:
                draft.note = str(call.field("note") or draft.note)
                return JSONResponse(draft.as_json(mr))
        raise EmuError(404, NOT_FOUND)
    before = len(mr.drafts)
    mr.drafts = [
        d for d in mr.drafts if not (d.id == int(call.params["draft"]) and d.author.id == call.user.id)
    ]
    if len(mr.drafts) == before:
        raise EmuError(404, NOT_FOUND)
    return Response(status_code=204)


async def bulk_publish(call: Call) -> Response:
    _, mr = call.mr()
    call.need(REPORTER)
    call.state.publish(mr, call.user)
    return Response(status_code=204)


async def hooks(call: Call) -> Response:
    p = call.project()
    from tests.emulators.gitlab_emu.model import MAINTAINER

    if not call.user.admin and p.members.get(call.user.id, 0) < MAINTAINER:
        raise EmuError(403, "403 Forbidden")
    if call.request.method == "POST":
        if p.pending_delete:  # seen on GitLab 19.6: a project waiting for deletion refuses a new webhook
            raise EmuError(403, "403 Forbidden")
        hook = call.state.add_hook(p, call.body if isinstance(call.body, dict) else {})
        return JSONResponse(_hook_json(hook, p), status_code=201)
    if "hook" in call.params:  # PUT or DELETE one webhook (the setup scripts' webhooks.py)
        found = next((h for h in p.hooks if h.id == int(call.params["hook"])), None)
        if found is None:
            raise EmuError(404, "404 Not found")
        if call.request.method == "DELETE":
            p.hooks.remove(found)
            return Response(status_code=204)
        body = call.body if isinstance(call.body, dict) else {}
        found.url = str(body.get("url", found.url))
        found.token = body.get("token", found.token)
        return JSONResponse(_hook_json(found, p))
    return JSONResponse([_hook_json(h, p) for h in p.hooks])


async def group_applications(call: Call) -> Response:
    """A group's OAuth applications, as GitLab 19.6.2 answers (recorded 2026-12-25): only its Owners (and
    administrators) may list, create and delete them; the secret is shown once, at creation; ``PUT`` answers
    200 and changes nothing."""
    group = unquote(call.params["group"])
    known = group in call.state.group_owners or any(
        p.path.startswith(group + "/") for p in call.state.projects.values()
    )
    if not known:
        raise EmuError(404, "404 Group Not Found")
    if not call.user.admin and call.user.id not in call.state.group_owners.get(group, set()):
        raise EmuError(403, "403 Forbidden")
    apps = call.state.group_apps.setdefault(group, [])
    if call.request.method == "POST":
        body = call.body if isinstance(call.body, dict) else {}
        missing = [k for k in ("name", "redirect_uri", "scopes") if not body.get(k)]
        if missing:
            raise EmuError(400, ", ".join(f"{k} is missing" for k in missing))
        created = call.state.add_group_app(group, body)
        return JSONResponse({**_app_json(created), "secret": "gloas-" + "s" * 64}, status_code=201)
    if "app" in call.params:
        found = next((a for a in apps if a.id == int(call.params["app"])), None)
        if found is None:
            raise EmuError(404, "404 Application Not Found")
        if call.request.method == "DELETE":
            apps.remove(found)
            return Response(status_code=204)
        return JSONResponse(_app_json(found))  # GET, and PUT, which changes nothing (recorded)
    return JSONResponse([_app_json(a) for a in apps])


def _app_json(app: Any) -> dict[str, Any]:
    return {
        "id": app.id,
        "application_id": app.application_id,
        "application_name": app.name,
        "callback_url": app.callback_url,
        "confidential": app.confidential,
        "scopes": app.scopes,
    }


def _hook_json(hook: Any, p: Project) -> dict[str, Any]:
    return {
        "id": hook.id,
        "url": hook.url,
        "project_id": p.id,
        "note_events": hook.note_events,
        "merge_requests_events": hook.merge_requests_events,
        "push_events": hook.push_events,
        "enable_ssl_verification": True,
        "token_present": hook.token is not None,
    }


# GitLab 19.6.2's answer to an OAuth token whose scopes do not cover the call (recorded: read_user, /projects)
INSUFFICIENT_SCOPE = {
    "error": "insufficient_scope",
    "error_description": "The request requires higher privileges than provided by the access token.",
    "scope": "ai_workflows api read_api",
}

_P = r"(?P<project>[^/]+)"
_MR = _P + r"/merge_requests/(?P<iid>\d+)"
ROUTES: list[tuple[str, re.Pattern[str], Handler]] = [
    (method, re.compile("^/api/v4" + pattern + "$"), handler)
    for method, pattern, handler in [
        ("GET", "/user", current_user),
        ("GET", "/version", version),
        ("GET", "/users", users),
        ("GET", "/projects", projects),
        ("GET", r"/groups/(?P<group>[^/]+)/projects", group_projects),
        ("GET", r"/groups/(?P<group>[^/]+)/applications", group_applications),
        ("POST", r"/groups/(?P<group>[^/]+)/applications", group_applications),
        ("GET", r"/groups/(?P<group>[^/]+)/applications/(?P<app>\d+)", group_applications),
        ("PUT", r"/groups/(?P<group>[^/]+)/applications/(?P<app>\d+)", group_applications),
        ("DELETE", r"/groups/(?P<group>[^/]+)/applications/(?P<app>\d+)", group_applications),
        ("GET", "/projects/" + _P, project),
        ("GET", "/projects/" + _MR, merge_request),
        ("GET", "/projects/" + _MR + "/versions", versions),
        ("GET", "/projects/" + _P + r"/repository/files/(?P<file>[^/]+)/raw", file_raw),
        ("GET", "/projects/" + _P + "/repository/tree", tree),
        ("GET", "/projects/" + _P + r"/members/all/(?P<uid>\d+)", member),
        ("GET", "/projects/" + _MR + "/notes", notes),
        ("POST", "/projects/" + _MR + "/notes", notes),
        ("GET", "/projects/" + _MR + r"/notes/(?P<note>\d+)", get_note),
        ("PUT", "/projects/" + _MR + r"/notes/(?P<note>\d+)", note),
        ("DELETE", "/projects/" + _MR + r"/notes/(?P<note>\d+)", note),
        ("GET", "/projects/" + _P + r"/pipelines/(?P<pipeline>\d+)/jobs", pipeline_jobs),
        ("GET", "/projects/" + _P + r"/jobs/(?P<job>\d+)/artifacts", job_artifacts),
        ("GET", "/projects/" + _MR + "/discussions", discussions),
        ("GET", "/projects/" + _MR + r"/discussions/(?P<discussion>[0-9a-f]+)", discussion),
        ("PUT", "/projects/" + _MR + r"/discussions/(?P<discussion>[0-9a-f]+)", discussion),
        ("POST", "/projects/" + _MR + r"/discussions/(?P<discussion>[0-9a-f]+)/notes", discussion_notes),
        ("GET", "/projects/" + _MR + "/draft_notes", draft_notes),
        ("POST", "/projects/" + _MR + "/draft_notes", draft_notes),
        ("POST", "/projects/" + _MR + "/draft_notes/bulk_publish", bulk_publish),
        ("DELETE", "/projects/" + _MR + r"/draft_notes/(?P<draft>\d+)", draft_note),
        ("PUT", "/projects/" + _MR + r"/draft_notes/(?P<draft>\d+)", draft_note),
        ("GET", "/projects/" + _P + "/hooks", hooks),
        ("POST", "/projects/" + _P + "/hooks", hooks),
        ("PUT", "/projects/" + _P + r"/hooks/(?P<hook>\d+)", hooks),
        ("DELETE", "/projects/" + _P + r"/hooks/(?P<hook>\d+)", hooks),
    ]
]


async def dispatch(state: GitLabState, request: Request) -> Response:
    raw_path = request.scope.get("raw_path", request.url.path.encode()).split(b"?")[0].decode()
    status = 500
    username = None
    try:
        fault = state.take_fault(request.method, raw_path)
        if fault is not None:
            if fault.delay_s:
                await asyncio.sleep(fault.delay_s)
            headers = {"retry-after": "1"} if fault.status == 429 else {}
            status = fault.status
            return JSONResponse(
                {"message": f"{fault.status} emulated fault"}, status_code=fault.status, headers=headers
            )
        private = request.headers.get("private-token")
        bearer = request.headers.get("authorization", "").removeprefix("Bearer ").strip()
        oauth = state.oauth_tokens.get(bearer) if not private else None
        if oauth is not None:  # an OAuth token works as Bearer only (recorded: 401 in PRIVATE-TOKEN)
            if not oauth.valid:
                raise EmuError(401, "401 Unauthorized")
            user = state.users[oauth.user_id]
            if not (raw_path == "/api/v4/user" and "read_user" in oauth.scopes):
                status = 403
                return JSONResponse(INSUFFICIENT_SCOPE, status_code=403)
        else:
            user = state.user_by_token(private or bearer)
        username = user.username
        for method, pattern, handler in ROUTES:
            match = pattern.match(raw_path)
            if match and method == request.method:
                query = {k: v[-1] for k, v in parse_qs(request.url.query, keep_blank_values=True).items()}
                raw = await request.body()
                body = json.loads(raw) if raw and "json" in request.headers.get("content-type", "") else None
                response = await handler(Call(state, request, user, match.groupdict(), query, body))
                status = response.status_code
                return response
        status = 404
        return JSONResponse({"error": "404 Not Found"}, status_code=404)
    except EmuError as error:
        status = error.status
        return JSONResponse({"message": error.message}, status_code=error.status)
    finally:
        state.calls.append({"method": request.method, "path": raw_path, "user": username, "status": status})
