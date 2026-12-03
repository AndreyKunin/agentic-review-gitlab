"""The admin report: the proposal's success metrics for a period (design §5.3; plan step 17).

The database gives its own records — reviews, gate checks, what each review published, token usage. What
became of each published finding (fixed, accepted, obsolete, still open) lives in the MR's summary note in
GitLab (design §4.5), so it is read from there, one MR at a time, never copied into the database.

A period that reaches further back than the retention settings keep (design §4.8) returns what is there and
lists the parts that are missing in ``incomplete``, each with the first day it is complete from.
"""

import asyncio
import math
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Any

from ai_review.application.retention import RetentionPolicy
from ai_review.domain.findings import FindingState, Severity
from ai_review.ports.gitlab import GitLabPort, MrRef
from ai_review.ports.state import MrStateReader, ReportFacts, ReviewKind, ReviewStatus, StateStore

NOTES_AT_ONCE = 8  # summary notes read from GitLab in parallel
SEVERITIES = (Severity.CRITICAL, Severity.HIGH, Severity.MEDIUM, Severity.LOW)
STATES = (FindingState.FIXED, FindingState.ACCEPTED, FindingState.OBSOLETE, FindingState.OPEN)
DETAIL_PARTS = ("findings", "fixed_share_critical_high", "tokens_per_review")
RECORD_PARTS = ("reviews", "failures_by_kind", "gate_checks", "time_to_review_minutes", "tokens_total")


class InvalidPeriod(ValueError):
    pass


@dataclass(frozen=True)
class Period:
    first: date  # both days included, UTC
    last: date

    def __post_init__(self) -> None:
        if self.last < self.first:
            raise InvalidPeriod("`to` is before `from`")

    @property
    def start(self) -> datetime:
        return datetime.combine(self.first, time(), UTC)

    @property
    def end(self) -> datetime:  # exclusive
        return datetime.combine(self.last + timedelta(days=1), time(), UTC)


def percentile(values: Sequence[float], share: float) -> int | None:
    """Nearest-rank percentile, rounded to a whole number; None without values."""
    if not values:
        return None
    ordered = sorted(values)
    return round(ordered[max(1, math.ceil(share * len(ordered))) - 1])


def incomplete(
    period: Period, project_id: int | None, policy: RetentionPolicy, today: date
) -> list[dict[str, Any]]:
    """The parts a period beyond retention lacks: details go after ``review_details_days``, records after
    ``review_records_days``; tokens of one project come from details only (daily totals name no project)."""
    details_from = today - timedelta(days=policy.review_details_days)
    records_from = today - timedelta(days=policy.review_records_days)
    missing: dict[str, date] = {}
    if period.first < details_from:
        missing |= dict.fromkeys(DETAIL_PARTS, details_from)
        if project_id is not None:
            missing["tokens_total"] = details_from
    if period.first < records_from:
        missing |= {part: records_from for part in RECORD_PARTS if part not in missing}
    return [{"part": part, "available_from": day.isoformat()} for part, day in missing.items()]


async def finding_states(
    gitlab: GitLabPort, mr_state: MrStateReader, mrs: Sequence[MrRef]
) -> dict[MrRef, Mapping[str, FindingState]]:
    """Each MR's findings as its summary note (or, without one, its threads) says today."""
    slots = asyncio.Semaphore(NOTES_AT_ONCE)

    async def one(mr: MrRef) -> tuple[MrRef, Mapping[str, FindingState]]:
        async with slots:
            loaded = await mr_state.load(mr, await gitlab.list_bot_threads(mr))
        found = loaded.state.findings if loaded.state is not None else {}
        return mr, {str(fid): tracked.state for fid, tracked in found.items()}

    return dict(await asyncio.gather(*(one(mr) for mr in mrs)))


def figures(
    facts: ReportFacts, states: Mapping[MrRef, Mapping[str, FindingState]]
) -> tuple[dict[str, Any], int]:
    """Everything but the period and ``incomplete``; also how many findings no longer appear in GitLab."""
    reviews = facts.reviews
    kinds = Counter(r.kind for r in reviews)
    findings: dict[str, dict[str, int]] = {
        s.value: {"raised": 0} | {state.value: 0 for state in STATES} for s in SEVERITIES
    }
    unknown = 0
    for finding in facts.findings:
        row = findings[finding.severity.value]
        row["raised"] += 1
        state = states.get(finding.mr, {}).get(finding.finding_id)
        if state is None:
            unknown += 1  # the MR, its note and its threads are gone
        else:
            row[state.value] += 1
    fixed = sum(findings[s]["fixed"] for s in ("critical", "high"))
    accepted = sum(findings[s]["accepted"] for s in ("critical", "high"))
    blocked_before: set[MrRef] = set()
    cleared = 0
    for check in facts.checks:  # oldest first
        if check.outcome == "block":
            blocked_before.add(check.mr)
        elif check.outcome == "pass" and check.mr in blocked_before:
            cleared += 1
            blocked_before.discard(check.mr)
    minutes = [(c.finished_at - c.created_at).total_seconds() / 60 for c in facts.checks if c.reviewed]
    inputs = [t.input_tokens for t in facts.review_tokens]
    outputs = [t.output_tokens for t in facts.review_tokens]
    return {
        "reviews": {
            "total": len(reviews),
            "full": kinds[ReviewKind.FULL_REVIEW],
            "re_review": kinds[ReviewKind.RE_REVIEW],
            "on_demand": kinds[ReviewKind.ON_DEMAND] + kinds[ReviewKind.ON_DEMAND_FULL],
            "partial": sum(r.status is ReviewStatus.PARTIAL for r in reviews),
            "failed": sum(r.status is ReviewStatus.FAILED for r in reviews),
        },
        "failures_by_kind": dict(
            sorted(Counter(r.failure_kind for r in reviews if r.failure_kind is not None).items())
        ),
        "gate_checks": {
            "total": len(facts.checks),
            "blocked": sum(c.outcome == "block" for c in facts.checks),
            "cleared_after_block": cleared,
        },
        "findings": findings,
        "fixed_share_critical_high": round(fixed / (fixed + accepted), 2) if fixed + accepted else None,
        "time_to_review_minutes": {"p50": percentile(minutes, 0.5), "p90": percentile(minutes, 0.9)},
        "tokens_per_review": {
            "input_p50": percentile(inputs, 0.5),
            "input_p90": percentile(inputs, 0.9),
            "output_p50": percentile(outputs, 0.5),
            "output_p90": percentile(outputs, 0.9),
        },
        "tokens_total": {
            "input": facts.tokens_total.input_tokens,
            "output": facts.tokens_total.output_tokens,
        },
    }, unknown


async def build_report(
    *,
    store: StateStore,
    gitlab: GitLabPort,
    mr_state: MrStateReader,
    period: Period,
    project_id: int | None,
    policy: RetentionPolicy,
    today: date,
) -> dict[str, Any]:
    facts = await store.report_facts(period.start, period.end, project_id)
    mrs = sorted({f.mr for f in facts.findings}, key=lambda mr: (mr.project_id, mr.mr_iid))
    body, unknown = figures(facts, await finding_states(gitlab, mr_state, mrs))
    missing = incomplete(period, project_id, policy, today)
    if unknown:
        missing.append({"part": "findings", "unknown_state": unknown})
    return {
        "period": {"from": period.first.isoformat(), "to": period.last.isoformat()},
        "project_id": project_id,
        **body,
        "incomplete": missing,
    }
