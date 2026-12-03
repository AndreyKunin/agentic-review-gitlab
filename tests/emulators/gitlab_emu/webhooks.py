"""Note Hook deliveries, shaped like GitLab 19.6's (recorded: payload keys and delivery headers)."""

import itertools
import time
import uuid
from dataclasses import dataclass
from typing import Any

import httpx

from tests.emulators.gitlab_emu.model import TIME, Discussion, MergeRequest, Note, Project, User
from tests.emulators.gitlab_emu.state import GitLabState

_UUIDS = itertools.count(1)


def _uuid() -> str:
    return str(uuid.UUID(int=next(_UUIDS)))  # deterministic, valid UUIDs


def note_payload(
    state: GitLabState, project: Project, mr: MergeRequest, discussion: Discussion, note: Note, author: User
) -> dict[str, Any]:
    head = state.shas(mr)[2]
    web = f"http://gitlab-emu/{project.path}"
    return {
        "object_kind": "note",
        "event_type": "note",
        "user": {
            "id": author.id,
            "name": author.username,
            "username": author.username,
            "avatar_url": None,
            "email": "[REDACTED]",
        },
        "project_id": project.id,
        "project": {
            "id": project.id,
            "name": project.path.rsplit("/", 1)[-1],
            "path_with_namespace": project.path,
            "web_url": web,
            "git_http_url": f"{web}.git",
            "default_branch": project.default_branch,
            "namespace": project.path.split("/")[0],
            "visibility_level": 0,
        },
        "repository": {
            "name": project.path.rsplit("/", 1)[-1],
            "url": f"{web}.git",
            "description": None,
            "homepage": web,
        },
        "object_attributes": {
            "id": note.id,
            "note": note.body,
            "noteable_type": "MergeRequest",
            "noteable_id": mr.id,
            "author_id": author.id,
            "project_id": project.id,
            "discussion_id": discussion.id,
            "type": None,
            "system": False,
            "action": "create",
            "internal": False,
            "position": None,
            "created_at": TIME,
            "updated_at": TIME,
            "url": f"{web}/-/merge_requests/{mr.iid}#note_{note.id}",
        },
        "merge_request": {
            "id": mr.id,
            "iid": mr.iid,
            "title": mr.title,
            "state": mr.state,
            "draft": mr.draft,
            "work_in_progress": mr.draft,
            "labels": [{"title": label} for label in mr.labels],
            "source_branch": mr.source_branch,
            "target_branch": mr.target_branch,
            "source_project_id": mr.source_project_id,
            "target_project_id": mr.project_id,
            "author_id": mr.author.id,
            "last_commit": {"id": head},
            "url": f"{web}/-/merge_requests/{mr.iid}",
        },
    }


@dataclass(frozen=True)
class Delivery:
    url: str
    status: int | None
    event_uuid: str


async def deliver(
    http: httpx.AsyncClient,
    url: str,
    payload: dict[str, Any],
    *,
    token: str | None,
    event_uuid: str | None = None,
) -> Delivery:
    """POST one delivery with GitLab's headers; the same ``event_uuid`` repeats one (test plan F-CMD-08)."""
    event = event_uuid or _uuid()
    idempotency = _uuid()
    headers = {
        "Content-Type": "application/json",
        "User-Agent": "GitLab/19.6.2-emu",
        "X-Gitlab-Event": "Note Hook",
        "X-Gitlab-Event-UUID": event,
        "X-Gitlab-Webhook-UUID": _uuid(),
        "X-Gitlab-Instance": "http://gitlab-emu",
        "Idempotency-Key": idempotency,
        "webhook-id": idempotency,
        "webhook-timestamp": str(int(time.time())),
    }
    if token is not None:
        headers["X-Gitlab-Token"] = token
    try:
        response = await http.post(url, json=payload, headers=headers)
        status: int | None = response.status_code
    except httpx.HTTPError:
        status = None
    return Delivery(url=url, status=status, event_uuid=event)
