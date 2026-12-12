"""Gate-check and review endpoints (design §5.2, §5.3).

``POST`` answers ``201`` when the result is final at once, ``202`` with ``Location`` when work was queued; the
caller then reads the resource, optionally long-polling with ``?wait=<seconds>`` (≤ 60), which returns as soon
as the resource is final. ``POST`` accepts ``Idempotency-Key``: the same key from the same caller returns the
first result; the same key with a different body is ``422``. Lists use cursor pagination (``limit`` ≤ 100).
"""

import asyncio
import hashlib
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any

from fastapi import APIRouter, Body, Depends, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from ai_review.application.service import GateCheckRequest, ReviewRequest, ReviewService
from ai_review.application.user_messages import failure_message, gate_message
from ai_review.domain.failures import Failure, FailureKind
from ai_review.http.auth import (
    ADMIN_TOKEN,
    CI_OR_ADMIN,
    CI_TOKEN,
    AdminCaller,
    Authenticator,
    Caller,
    CiCaller,
    authorize_project,
)
from ai_review.http.problem import Problem
from ai_review.ports.gitlab import MrRef, PipelineRef
from ai_review.ports.state import (
    GateCheckRecord,
    IdempotentRequest,
    JobKind,
    ReviewRecord,
    ReviewStatus,
    StateStore,
    StepStatus,
    Trigger,
)

MAX_BODY_BYTES = 64 * 1024
MAX_WAIT_S = 60
POLL_S = 0.2
IDEMPOTENCY_TTL = timedelta(hours=24)
SHA = r"^[0-9a-f]{7,64}$"
_FAILURE: TypeAdapter[Failure] = TypeAdapter(Failure)


class GateCheckBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    head_sha: str = Field(pattern=SHA)
    pipeline_id: int = Field(ge=1)
    job_id: int = Field(ge=1)


class ReviewBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    project_id: int = Field(ge=1)
    merge_request_iid: int = Field(ge=1)
    head_sha: str | None = Field(default=None, pattern=SHA)
    full: bool = False
    pipeline_id: int | None = Field(default=None, ge=1)  # the manual job's pipeline (CI ID token only)


def _time(moment: datetime | None) -> str | None:
    return None if moment is None else moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def never() -> bool:
    return False


async def _wait[T](
    load: Callable[[], Awaitable[T]],
    done: Callable[[T], bool],
    wait_s: int,
    draining: Callable[[], bool] = never,
) -> T:
    """Long-poll: the resource as soon as it is final, or as it is after ``wait_s`` seconds — or at once when
    the service drains (a restart in place or a shutdown), which would otherwise wait for this request to end
    (defect 2026-12-11: a restart waited 30 s for the long poll of the revision it was applying)."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + wait_s
    found = await load()
    while not done(found) and loop.time() < deadline and not draining():
        await asyncio.sleep(min(POLL_S, max(0.0, deadline - loop.time())))
        found = await load()
    return found


def failure_view(failure: dict[str, Any] | None, reference: str) -> dict[str, Any] | None:
    """``{kind, step, batch, message, retry}`` — the same content the MR shows (design §6)."""
    if not failure:
        return None
    parsed = _FAILURE.validate_python(failure)
    how = {
        FailureKind.INVALID_PROJECT_FILE: "fix ai-review-rules.yaml on the target branch, then rerun the "
        "pipeline",
        FailureKind.DAILY_BUDGET: "comment /ai-review after the daily budget resets",
        FailureKind.MISCONFIGURED: "retry after the operators fix the configuration",
        FailureKind.ANALYSER_REPORTS_UNAVAILABLE: "rerun the pipeline",
    }.get(parsed.kind, "comment /ai-review retry, or retry the CI job")
    return {
        "kind": parsed.kind.value,
        "step": parsed.step.value if parsed.step else None,
        "batch": {"number": parsed.batch.number, "total": parsed.batch.total} if parsed.batch else None,
        "message": failure_message(parsed, reference=reference).text,
        "retry": {"possible": True, "how": how, "after": None},
    }


class Views:
    """JSON views of the resources (design §5.3)."""

    def __init__(self, store: StateStore, service: ReviewService) -> None:
        self.store = store
        self.service = service

    async def gate(self, mr: MrRef) -> dict[str, Any]:
        """The MR's gate as its summary note records it (design §4.5); ``decided_by`` is the latest finished
        check of the gate's commit the database still knows (null when it does not)."""
        gate = await self.service.mr_gate(mr)
        decided_by = None
        if gate.gate_sha is not None:
            found = await self.store.latest_finished_check(mr, gate.gate_sha)
            decided_by = found.id if found else None
        return {
            "state": gate.state.value,
            "mode": gate.mode,
            "fail_on": gate.fail_on.value if gate.fail_on else None,
            "blocking_findings": list(gate.blocking_findings),
            "decided_by": decided_by,
        }

    async def note_url(self, mr: MrRef, final: bool) -> str | None:
        """The MR's summary note, looked up in GitLab once the resource is final."""
        return await self.service.summary_note_url(mr) if final else None

    async def gate_check(self, check: GateCheckRecord) -> dict[str, Any]:
        review = await self.store.get_review(check.review_id) if check.review_id else None
        message: str | None = None
        if check.message_id is not None:
            message = gate_message(check.message_id, outcome=check.outcome).text
        elif check.failure:
            message = failure_message(
                _FAILURE.validate_python(check.failure), reference=review.id if review else check.id
            ).text
        elif review is not None and review.result:
            message = review.result.get("message")
        return {
            "id": check.id,
            "project_id": check.mr.project_id,
            "merge_request_iid": check.mr.mr_iid,
            "head_sha": check.head_sha,
            "pipeline_id": check.pipeline_id,
            "job_id": check.job_id,
            "decision": check.decision.value if check.decision else None,
            "status": check.status,
            "outcome": check.outcome.value if check.outcome else None,
            "message": message,
            "gate": await self.gate(check.mr),
            "review": {"id": review.id, "href": f"/v1/reviews/{review.id}"} if review else None,
            "summary_note_url": await self.note_url(check.mr, check.status == "finished"),
            "failure": failure_view(
                dict(check.failure) if check.failure else None, review.id if review else check.id
            ),
            "created_at": _time(check.created_at),
            "finished_at": _time(check.finished_at),
        }

    async def review(self, review: ReviewRecord) -> dict[str, Any]:
        steps = await self.store.load_steps(review.id)
        usage = await self.store.usage_of_job(JobKind.REVIEW, review.id)
        listed: list[dict[str, Any]] = []
        for name in ("filter", "triage", "context", "review", "verify"):
            rows = [s for s in steps if s.step == name]
            if not rows:
                continue
            status = (
                "failed"
                if any(s.status is StepStatus.FAILED for s in rows)
                else ("running" if any(s.status is StepStatus.RUNNING for s in rows) else "succeeded")
            )
            entry: dict[str, Any] = {"name": name, "status": status}
            if name == "review":
                entry["investigations"] = sum(1 for s in steps if s.step == "investigate")
            listed.append(entry)
        result = review.result or {}
        return {
            "id": review.id,
            "project_id": review.mr.project_id,
            "merge_request_iid": review.mr.mr_iid,
            "kind": review.kind.value,
            "requested_by": review.requested_by,
            "status": review.status.value,
            "verdict": review.verdict,
            "reviewed_sha": review.head_sha,
            "range": result.get("range") or {"from": review.range_from_sha, "to": review.head_sha},
            "findings": result.get("findings"),
            "counts_open": result.get("counts_open"),
            "scope": result.get("scope"),
            "message": result.get("message"),
            "steps": listed,
            "model": {"adapter": review.adapter, "model": review.model},
            "usage": {
                "input_tokens": usage.input_tokens,
                "cached_input_tokens": usage.cached_input_tokens,
                "output_tokens": usage.output_tokens,
            },
            "attempts": review.attempt_count,
            "summary_note_url": await self.note_url(
                review.mr, review.status not in (ReviewStatus.QUEUED, ReviewStatus.RUNNING)
            ),
            "failure": failure_view(dict(review.failure) if review.failure else None, review.id),
            "created_at": _time(review.created_at),
            "finished_at": _time(review.finished_at),
        }


def router(
    service: ReviewService, store: StateStore, auth: Authenticator, draining: Callable[[], bool] = never
) -> APIRouter:
    api = APIRouter(prefix="/v1")
    views = Views(store, service)

    async def body_size(request: Request) -> None:
        if len(await request.body()) > MAX_BODY_BYTES:
            raise Problem(
                413, "request-too-large", f"The request body is larger than {MAX_BODY_BYTES} bytes."
            )

    async def idempotent(
        request: Request, caller: Caller, resource_type: str, create: Callable[[], Awaitable[tuple[str, int]]]
    ) -> tuple[str, int]:
        """(resource id, status code): the first result for a repeated ``Idempotency-Key``."""
        key = request.headers.get("idempotency-key")
        if not key:
            return await create()
        digest = hashlib.sha256(await request.body()).hexdigest()
        found = await store.find_request(caller.key, key)
        if found is None:
            resource_id, status = await create()
            found = await store.remember_request(
                IdempotentRequest(
                    caller=caller.key,
                    key=key,
                    request_sha256=digest,
                    resource_type=resource_type,
                    resource_id=resource_id,
                    status_code=status,
                ),
                IDEMPOTENCY_TTL,
            )
            if found.resource_id == resource_id:
                return resource_id, status
        if found.request_sha256 != digest or found.resource_type != resource_type:
            raise Problem(
                422, "idempotency-key-reused", "This Idempotency-Key was used with a different request."
            )
        return found.resource_id, found.status_code

    async def check_access(caller: Caller, mr: MrRef) -> None:
        """Admins, the MR's project, or — for a fork MR — its source project at its head."""
        if isinstance(caller, AdminCaller) or caller.project_id == mr.project_id:
            return
        authorize_project(caller, mr.project_id, await service.gitlab.get_merge_request(mr))

    @api.post(
        "/projects/{project_id}/merge-requests/{mr_iid}/gate-checks",
        status_code=202,
        dependencies=[Depends(body_size)],
        openapi_extra=CI_TOKEN,
    )
    async def create_gate_check(
        project_id: int,
        mr_iid: int,
        body: Annotated[GateCheckBody, Body()],
        request: Request,
        response: Response,
    ) -> dict[str, Any]:
        """Gate check for a pipeline: pass, block, or review first."""
        caller = await auth.ci_caller(request.headers)
        mr = MrRef(project_id=project_id, mr_iid=mr_iid)
        await check_access(caller, mr)

        async def create() -> tuple[str, int]:
            check = await service.create_gate_check(
                GateCheckRequest(
                    mr=mr,
                    head_sha=body.head_sha,
                    pipeline_id=body.pipeline_id,
                    job_id=body.job_id,
                    pipeline_project_id=caller.project_id,
                )
            )
            return check.id, 202 if check.status == "waiting" else 201

        check_id, status = await idempotent(request, caller, "gate_check", create)
        response.status_code = status
        response.headers["Location"] = f"/v1/gate-checks/{check_id}"
        return await views.gate_check(await service.get_gate_check(check_id))

    @api.get("/gate-checks/{check_id}", openapi_extra=CI_OR_ADMIN)
    async def get_gate_check(
        check_id: str, request: Request, wait: Annotated[int, Query(ge=0, le=MAX_WAIT_S)] = 0
    ) -> dict[str, Any]:
        """Outcome of a gate check; `?wait=` long-polls (max 60 s)."""
        caller = await auth.any_caller(request.headers)
        check = await service.get_gate_check(check_id)
        await check_access(caller, check.mr)
        check = await _wait(
            lambda: service.get_gate_check(check_id), lambda c: c.status == "finished", wait, draining
        )
        return await views.gate_check(check)

    @api.get("/projects/{project_id}/merge-requests/{mr_iid}/gate", openapi_extra=CI_OR_ADMIN)
    async def get_gate(project_id: int, mr_iid: int, request: Request) -> dict[str, Any]:
        """The MR's current gate state."""
        caller = await auth.any_caller(request.headers)
        mr = MrRef(project_id=project_id, mr_iid=mr_iid)
        await check_access(caller, mr)
        last = await store.latest_review(mr)
        gate = await views.gate(mr)
        record = await store.get_gate_check(gate["decided_by"]) if gate["decided_by"] else None
        return {
            **gate,
            "since": _time(record.finished_at) if record else None,
            "last_review": last.id if last else None,
        }

    @api.post("/reviews", status_code=202, dependencies=[Depends(body_size)], openapi_extra=CI_OR_ADMIN)
    async def create_review(
        body: Annotated[ReviewBody, Body()], request: Request, response: Response
    ) -> dict[str, Any]:
        """On-demand review: never blocks, never changes the gate."""
        caller = await auth.any_caller(request.headers)
        mr = MrRef(project_id=body.project_id, mr_iid=body.merge_request_iid)
        await check_access(caller, mr)
        trigger = Trigger.MANUAL_JOB if isinstance(caller, CiCaller) else Trigger.ADMIN
        by = caller.key if isinstance(caller, CiCaller) else caller.username
        pipeline = (
            PipelineRef(project_id=caller.project_id, pipeline_id=body.pipeline_id)
            if isinstance(caller, CiCaller) and body.pipeline_id is not None
            else None
        )

        async def create() -> tuple[str, int]:
            review = await service.create_review(
                ReviewRequest(
                    mr=mr,
                    head_sha=body.head_sha,
                    full=body.full,
                    trigger=trigger,
                    requested_by=by,
                    pipeline=pipeline,
                )
            )
            return review.id, 202 if review.created else 200

        review_id, status = await idempotent(request, caller, "review", create)
        response.status_code = status
        response.headers["Location"] = f"/v1/reviews/{review_id}"
        return await views.review(await service.get_review(review_id))

    @api.get("/reviews/{review_id}", openapi_extra=CI_OR_ADMIN)
    async def get_review(
        review_id: str, request: Request, wait: Annotated[int, Query(ge=0, le=MAX_WAIT_S)] = 0
    ) -> dict[str, Any]:
        """Status and result of a review; `?wait=` long-polls (max 60 s)."""
        caller = await auth.any_caller(request.headers)
        review = await service.get_review(review_id)
        await check_access(caller, review.mr)
        active = (ReviewStatus.QUEUED, ReviewStatus.RUNNING)
        review = await _wait(
            lambda: service.get_review(review_id), lambda r: r.status not in active, wait, draining
        )
        return await views.review(review)

    @api.get("/reviews", openapi_extra=ADMIN_TOKEN)
    async def list_reviews(
        request: Request,
        project_id: Annotated[int | None, Query(ge=1)] = None,
        merge_request_iid: Annotated[int | None, Query(ge=1)] = None,
        status: ReviewStatus | None = None,
        limit: Annotated[int, Query(ge=1, le=100)] = 20,
        cursor: str | None = None,
    ) -> dict[str, Any]:
        """List reviews, newest first."""
        await auth.admin_caller(request.headers)
        page = await store.list_reviews(
            project_id=project_id, mr_iid=merge_request_iid, status=status, before=cursor, limit=limit + 1
        )
        more = len(page) > limit
        items = [await views.review(r) for r in page[:limit]]
        return {"items": items, "next_cursor": page[limit - 1].id if more else None}

    @api.post("/reviews/{review_id}/attempts", status_code=202, openapi_extra=ADMIN_TOKEN)
    async def retry_review(review_id: str, request: Request, response: Response) -> dict[str, Any]:
        """Retry: a new attempt resumes at the first unfinished step."""
        caller = await auth.admin_caller(request.headers)
        review = await service.retry(review_id, Trigger.ADMIN, caller.username)
        response.headers["Location"] = f"/v1/reviews/{review.id}"
        return await views.review(review)

    return api
