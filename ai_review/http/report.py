"""``GET /v1/report`` — the success metrics for a period, administrators only (design §5.3; plan step 17)."""

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Query, Request

from ai_review.application.report import InvalidPeriod, Period, build_report
from ai_review.application.retention import RetentionPolicy
from ai_review.http.auth import ADMIN_TOKEN, Authenticator
from ai_review.http.problem import Problem
from ai_review.ports.gitlab import GitLabPort
from ai_review.ports.state import MrStateReader, StateStore


@dataclass
class ReportSources:
    """What the report reads besides the database: the MRs' summary notes, retention, and today's date."""

    gitlab: GitLabPort
    mr_state: MrStateReader
    policy: RetentionPolicy
    today: Callable[[], date] = field(default=lambda: datetime.now(UTC).date())


def router(*, store: StateStore, sources: ReportSources, auth: Authenticator) -> APIRouter:
    api = APIRouter(prefix="/v1")

    @api.get("/report", openapi_extra=ADMIN_TOKEN)
    async def report(
        request: Request,
        first: Annotated[date, Query(alias="from", description="First day, UTC (YYYY-MM-DD).")],
        last: Annotated[date, Query(alias="to", description="Last day, included.")],
        project_id: Annotated[int | None, Query(gt=0, description="Only this project.")] = None,
    ) -> dict[str, Any]:
        """Reviews, gate checks, findings and tokens of a period."""
        await auth.admin_caller(request.headers)
        try:
            period = Period(first, last)
        except InvalidPeriod as error:
            raise Problem(
                400, "invalid-request", "The request is not valid; see errors.",
                errors=[{"pointer": "/to", "detail": str(error)}],
            ) from None  # fmt: skip
        return await build_report(
            store=store, gitlab=sources.gitlab, mr_state=sources.mr_state, period=period,
            project_id=project_id, policy=sources.policy, today=sources.today(),
        )  # fmt: skip

    return api
