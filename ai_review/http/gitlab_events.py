"""GitLab webhook receiver (design §5.3): ``/ai-review`` comments.

``POST /v1/gitlab-events`` accepts GitLab's Note Hook. The ``X-Gitlab-Token`` must match the webhook secret
(``401`` otherwise, nothing processed). Other events get ``204``. A delivery GitLab sends again (same
``X-Gitlab-Event-UUID``) is processed once. The answer is ``202`` within a second.

The comment is not copied: the database keeps a pointer to it (MR, discussion, note), ``pending``, and the
command is then handled in the background from the comment **as GitLab holds it** (author, text — a comment
deleted or edited since is ignored). A restart or a GitLab outage before it is handled only delays it: pending
comments are handled again at start-up and every few seconds (``ReviewService.run_comments``).
"""

import asyncio
import logging
from typing import Any

from fastapi import APIRouter, Request, Response

from ai_review.application.service import ReviewService, parse_note_event
from ai_review.http.auth import WEBHOOK_SECRET, Authenticator
from ai_review.http.problem import Problem
from ai_review.ports.state import EventOutcome, GitLabEvent, StateStore

log = logging.getLogger("ai_review.http.events")


class Background:
    """The commands being handled; kept so they are not collected, and so shutdown and tests can wait."""

    def __init__(self) -> None:
        self.tasks: set[asyncio.Task[Any]] = set()

    def start(self, work: Any) -> None:
        task = asyncio.create_task(work)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def wait(self) -> None:
        while self.tasks:
            await asyncio.gather(*self.tasks, return_exceptions=True)


async def _handle(service: ReviewService) -> None:
    try:
        await service.handle_pending()
    except Exception:  # the comment stays pending: the next round handles it
        log.exception("pending /ai-review comments could not be handled")


def router(
    service: ReviewService, store: StateStore, auth: Authenticator, background: Background
) -> APIRouter:
    api = APIRouter(prefix="/v1")

    @api.post("/gitlab-events", status_code=202, openapi_extra=WEBHOOK_SECRET)
    async def gitlab_event(request: Request) -> Response:
        """Receive GitLab webhooks (Note Hook: `/ai-review` comments)."""
        auth.check_webhook(request.headers)
        if request.headers.get("x-gitlab-event") != "Note Hook":
            return Response(status_code=204)
        try:
            payload = await request.json()
        except ValueError as error:
            raise Problem(400, "invalid-request", "The webhook body is not JSON.") from error
        event = parse_note_event(payload) if isinstance(payload, dict) else None
        uuid = request.headers.get("x-gitlab-event-uuid") or ""
        if event is None:
            if uuid:
                await store.remember_event(
                    GitLabEvent(event_uuid=uuid, event_kind="note", outcome=EventOutcome.IGNORED)
                )
            return Response(status_code=204)
        if not uuid:  # GitLab always sends one; without it a repeat could not be recognised
            uuid = f"note-{event.mr.project_id}-{event.mr.mr_iid}-{event.note_id}"
        if not await service.receive_comment(uuid, event):
            return Response(status_code=202)  # this delivery was already recorded
        background.start(_handle(service))
        return Response(status_code=202)

    return api
