"""Daily housekeeping (design §4.8, application/retention.py): when it runs, what it deletes, the backup."""

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from ai_review.adapters.state.sqlite import SqliteStateStore
from ai_review.application.retention import RetentionPolicy, cutoffs, next_run, run_daily, run_housekeeping
from ai_review.ports.state import HousekeepingCutoffs, HousekeepingReport
from tests.unit.state.conftest import Now


def test_the_cutoffs_follow_the_retention_settings() -> None:
    now = datetime(2026, 11, 14, 0, 0, tzinfo=UTC)
    found = cutoffs(now, RetentionPolicy(review_details_days=90, review_records_days=400, backups_kept=2))
    assert found.details_before == now - timedelta(days=90)
    assert found.records_before == now - timedelta(days=400)
    assert found.events_before == now - timedelta(days=7) and found.now == now


def test_the_next_run_is_the_next_reset_strictly_after_now() -> None:
    assert next_run(datetime(2026, 11, 14, 5, 0, tzinfo=UTC), "06:30Z") == datetime(
        2026, 11, 14, 6, 30, tzinfo=UTC
    )
    assert next_run(datetime(2026, 11, 14, 6, 30, tzinfo=UTC), "06:30Z") == datetime(
        2026, 11, 15, 6, 30, tzinfo=UTC
    )
    assert next_run(datetime(2026, 12, 31, 23, 59, tzinfo=UTC), "00:00Z") == datetime(
        2027, 1, 1, 0, 0, tzinfo=UTC
    )


async def test_housekeeping_cleans_up_then_writes_a_backup_named_after_the_day(
    store: SqliteStateStore, now: Now, tmp_path: Path
) -> None:
    result = await run_housekeeping(store, RetentionPolicy(90, 400, 2), now.value)
    assert result.backup == str(tmp_path / "backups" / "ai-review-2026-11-14.db")
    assert result.backup in {str(p) for p in (tmp_path / "backups").iterdir()}
    assert sum(result.report.deleted.values()) == 0


async def test_no_backup_when_none_are_kept(store: SqliteStateStore, now: Now, tmp_path: Path) -> None:
    result = await run_housekeeping(store, RetentionPolicy(90, 400, 0), now.value)
    assert result.backup is None and not (tmp_path / "backups").exists()


# ── the daily run at budget.daily.resets_at (plan step 17) ───────────────────


class Clock:
    """A clock that a fake sleep moves forward; the loop stops after ``until``."""

    def __init__(self, start: datetime, until: datetime) -> None:
        self.at = start
        self.until = until

    def now(self) -> datetime:
        return self.at

    async def sleep(self, seconds: float) -> None:
        self.at += timedelta(seconds=seconds)

    def stopping(self) -> bool:
        return self.at >= self.until


class Store:
    """Records when housekeeping ran; fails the runs listed in ``fail``."""

    def __init__(self, fail: int = 0) -> None:
        self.runs: list[datetime] = []
        self.fail = fail

    async def housekeep(self, cutoffs: HousekeepingCutoffs) -> HousekeepingReport:
        self.runs.append(cutoffs.now)
        if self.fail:
            self.fail -= 1
            raise OSError("disk full")
        return HousekeepingReport()

    async def backup(self, name: str, keep: int) -> str | None:
        return f"/data/backups/ai-review-{name}.db"


POLICY = RetentionPolicy(review_details_days=90, review_records_days=400, backups_kept=7)


async def test_housekeeping_runs_once_a_day_at_the_reset_time() -> None:
    clock = Clock(datetime(2026, 12, 2, 5, 0, tzinfo=UTC), until=datetime(2026, 12, 4, 7, 0, tzinfo=UTC))
    store = Store()
    await run_daily(store, POLICY, "06:00Z", clock.now, clock.stopping, clock.sleep, tick_s=60)  # type: ignore[arg-type]
    assert store.runs == [datetime(2026, 12, d, 6, 0, tzinfo=UTC) for d in (2, 3, 4)]


async def test_starting_after_the_reset_time_waits_for_the_next_day() -> None:
    clock = Clock(datetime(2026, 12, 2, 6, 30, tzinfo=UTC), until=datetime(2026, 12, 3, 5, 0, tzinfo=UTC))
    store = Store()
    await run_daily(store, POLICY, "06:00Z", clock.now, clock.stopping, clock.sleep, tick_s=60)  # type: ignore[arg-type]
    assert store.runs == []  # a run missed while the service was down is not made up (design §4.8)


async def test_a_failed_run_is_logged_and_the_next_day_runs_again(caplog: pytest.LogCaptureFixture) -> None:
    clock = Clock(datetime(2026, 12, 2, 5, 0, tzinfo=UTC), until=datetime(2026, 12, 3, 7, 0, tzinfo=UTC))
    store = Store(fail=1)
    await run_daily(store, POLICY, "06:00Z", clock.now, clock.stopping, clock.sleep, tick_s=60)  # type: ignore[arg-type]
    assert len(store.runs) == 2  # the failure did not stop the loop
    assert "housekeeping failed" in caplog.text and "disk full" in caplog.text


async def test_the_loop_ends_when_the_service_stops() -> None:
    clock = Clock(datetime(2026, 12, 2, 5, 0, tzinfo=UTC), until=datetime(2026, 12, 2, 5, 0, tzinfo=UTC))
    store = Store()
    await run_daily(store, POLICY, "06:00Z", clock.now, clock.stopping, clock.sleep)  # type: ignore[arg-type]
    assert store.runs == []
