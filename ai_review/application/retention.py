"""Daily housekeeping and backups, Tier 2 (design §4.8).

At ``budget.daily.resets_at`` the supervisor calls ``run_housekeeping``: old usage rows are folded into daily
totals, details older than ``retention.review_details_days`` and records older than
``retention.review_records_days`` are deleted, expired idempotency keys and week-old webhook deliveries go,
and a backup copy of the database is written (the newest ``retention.backups_kept`` are kept).
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta

from ai_review.ports.state import HousekeepingCutoffs, HousekeepingReport, StateStore

EVENTS_KEPT = timedelta(days=7)
log = logging.getLogger(__name__)


@dataclass(frozen=True)
class RetentionPolicy:
    review_details_days: int
    review_records_days: int
    backups_kept: int


@dataclass(frozen=True)
class HousekeepingResult:
    report: HousekeepingReport
    backup: str | None  # path of the copy written, None when backups_kept is 0


def cutoffs(now: datetime, policy: RetentionPolicy) -> HousekeepingCutoffs:
    return HousekeepingCutoffs(
        details_before=now - timedelta(days=policy.review_details_days),
        records_before=now - timedelta(days=policy.review_records_days),
        events_before=now - EVENTS_KEPT,
        now=now,
    )


def next_run(now: datetime, resets_at: str) -> datetime:
    """The next moment the day resets (``"HH:MMZ"``, UTC) strictly after ``now``."""
    at = now.replace(hour=int(resets_at[0:2]), minute=int(resets_at[3:5]), second=0, microsecond=0)
    return at if at > now else at + timedelta(days=1)


async def run_housekeeping(store: StateStore, policy: RetentionPolicy, now: datetime) -> HousekeepingResult:
    """Steps 1-4 in one transaction, then the backup (step 5), named after the UTC date."""
    report = await store.housekeep(cutoffs(now, policy))
    backup = await store.backup(now.date().isoformat(), policy.backups_kept)
    return HousekeepingResult(report=report, backup=backup)


async def run_daily(
    store: StateStore,
    policy: RetentionPolicy,
    resets_at: str,
    now: Callable[[], datetime],
    stopping: Callable[[], bool],
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    tick_s: float = 1.0,
) -> None:
    """The service's daily task: housekeeping at every ``resets_at`` until the service stops.

    A reset missed while the service was down is not made up; the next one cleans up all that expired. A
    failed run is logged and tried again at the next reset. The loop wakes every ``tick_s``, so it notices a
    stop within a second and never cuts a run short.
    """
    due = next_run(now(), resets_at)
    while not stopping():
        if now() >= due:
            try:
                result = await run_housekeeping(store, policy, now())
                log.info(
                    "housekeeping done: deleted %s, folded %d usage rows, backup %s",
                    dict(result.report.deleted), result.report.folded_usage_rows, result.backup,
                )  # fmt: skip
            except Exception:
                log.exception("housekeeping failed; it runs again at the next reset")
            due = next_run(now(), resets_at)
        await sleep(tick_s)
