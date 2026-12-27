"""U-T3-LEASE, the application's part: waiting for an MR's lease, the takeover, the commit and its fence
(design §4.7, plan T7). A real SQLite store on a fake clock; the waits move the clock instead of sleeping."""

import asyncio
import inspect
import logging
import sqlite3
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from ai_review.adapters.state.sqlite import SqliteStateStore
from ai_review.application.local_review import LocalReviewRefused
from ai_review.application.mr_lease import VERSION_CONFLICT, MrLease
from ai_review.ports.gitlab import MrRef

MR = MrRef(project_id=4, mr_iid=17)
TIMEOUT = timedelta(seconds=30)


class Clock:
    """The store's clock; a wait moves it and is recorded. ``on_wait`` may act while a change waits."""

    def __init__(self) -> None:
        self.value = datetime(2026, 12, 21, 9, 0, tzinfo=UTC)
        self.waits: list[float] = []
        self.on_wait: Callable[[], object] | None = None

    def __call__(self) -> datetime:
        return self.value

    async def sleep(self, seconds: float) -> None:
        self.waits.append(seconds)
        self.value += timedelta(seconds=seconds)
        if self.on_wait is not None:
            result = self.on_wait()
            if inspect.isawaitable(result):
                await result


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
async def store(tmp_path: Path, clock: Clock) -> AsyncIterator[SqliteStateStore]:
    async with SqliteStateStore(tmp_path / "ai-review.db", now=clock) as opened:
        yield opened


def lease(store: SqliteStateStore, clock: Clock, jitter: float = 0.0, name: str = "chg_b") -> MrLease:
    return MrLease(store, TIMEOUT, sleep=clock.sleep, jitter=lambda: jitter, new_change=lambda: name)


async def test_u_t3_lease_02_a_free_lease_is_taken_without_waiting(
    store: SqliteStateStore, clock: Clock
) -> None:
    held = await lease(store, clock).take(MR)
    assert (held.change, held.version, clock.waits) == ("chg_b", 0, [])


async def test_u_t3_lease_03_a_timed_out_lease_is_taken_over_at_once_and_logged(
    store: SqliteStateStore, clock: Clock, caplog: pytest.LogCaptureFixture
) -> None:
    await store.take_lease(MR, "chg_a", TIMEOUT)
    clock.value += timedelta(seconds=45)
    with caplog.at_level(logging.WARNING, "ai_review.application.mr_lease"):
        held = await lease(store, clock).take(MR)
    assert held.change == "chg_b" and clock.waits == []
    assert "timed out and was taken over from change chg_a by change chg_b" in caplog.text


async def test_u_t3_lease_04_the_wait_backs_off_exponentially_and_takes_the_lease_when_it_is_freed(
    store: SqliteStateStore, clock: Clock
) -> None:
    await store.take_lease(MR, "chg_a", TIMEOUT)

    def free_after_four_waits() -> object:
        return store.free_lease(MR, "chg_a") if len(clock.waits) == 4 else None

    clock.on_wait = free_after_four_waits
    held = await lease(store, clock).take(MR)
    assert held.change == "chg_b"
    assert clock.waits == [0.25, 0.5, 1.0, 2.0]


async def test_u_t3_lease_04_jitter_shortens_each_wait_by_up_to_half(
    store: SqliteStateStore, clock: Clock
) -> None:
    await store.take_lease(MR, "chg_a", TIMEOUT)
    clock.on_wait = lambda: store.free_lease(MR, "chg_a") if len(clock.waits) == 3 else None
    await lease(store, clock, jitter=0.999).take(MR)
    assert clock.waits == pytest.approx([0.125, 0.25, 0.5], rel=1e-2)


async def test_u_t3_lease_05_a_holder_that_never_frees_is_taken_over_within_the_time_out(
    store: SqliteStateStore, clock: Clock, caplog: pytest.LogCaptureFixture
) -> None:
    await store.take_lease(MR, "chg_a", TIMEOUT)
    clock.value += timedelta(seconds=3)
    with caplog.at_level(logging.WARNING, "ai_review.application.mr_lease"):
        held = await lease(store, clock).take(MR)
    assert held.change == "chg_b"
    assert clock.waits == [0.25, 0.5, 1.0, 2.0, 4.0, 8.0, 11.25]  # the last wait ends at the time-out
    assert sum(clock.waits) == 27.0  # 3 + 27 = 30 seconds: no "busy" answer, no wait past the time-out
    assert "taken over from change chg_a" in caplog.text


async def test_u_t3_lease_06_a_refreshed_lease_keeps_a_waiting_change_out(
    store: SqliteStateStore, clock: Clock
) -> None:
    await store.take_lease(MR, "chg_a", TIMEOUT)

    async def holder_works() -> None:  # the holder refreshes after each GitLab call, then commits
        if len(clock.waits) < 8:
            assert await store.refresh_lease(MR, "chg_a")
        else:
            assert await store.commit_lease(MR, "chg_a") == 1

    clock.on_wait = holder_works
    held = await lease(store, clock).take(MR)
    assert sum(clock.waits) > 30  # the holder worked past the time-out and was never taken over
    assert held.version == 1


async def test_u_t3_lease_07_commit_returns_the_new_version(store: SqliteStateStore, clock: Clock) -> None:
    held = await lease(store, clock).take(MR)
    await held.refresh()  # still ours: no error
    assert await held.commit() == 1
    assert await store.mr_version(MR) == 1


async def test_u_t3_lease_08_a_stopped_holder_that_comes_back_changes_nothing_and_gets_409(
    store: SqliteStateStore, clock: Clock, caplog: pytest.LogCaptureFixture
) -> None:
    stopped = await lease(store, clock, name="chg_a").take(MR)
    clock.value += timedelta(seconds=31)
    taker = await lease(store, clock, name="chg_b").take(MR)
    with (
        caplog.at_level(logging.ERROR, "ai_review.application.mr_lease"),
        pytest.raises(LocalReviewRefused) as refused,
    ):
        await stopped.commit()
    assert (refused.value.status, refused.value.name, refused.value.detail) == (
        409, "version-conflict", VERSION_CONFLICT
    )  # fmt: skip
    assert "was taken over while change chg_a held it" in caplog.text
    assert await store.mr_version(MR) == 0
    assert await taker.commit() == 1


async def test_u_t3_lease_13_a_refresh_that_finds_the_lease_taken_over_stops_the_change(
    store: SqliteStateStore, clock: Clock
) -> None:
    """The refresh after each GitLab call is the check before the next one: a change whose lease was taken
    over must write nothing more (found by the review of the Tier 3 MR, 2026-12-25: its result was thrown
    away, and both changes wrote with the same bot)."""
    stopped = await lease(store, clock, name="chg_a").take(MR)
    clock.value += timedelta(seconds=31)
    await lease(store, clock, name="chg_b").take(MR)
    with pytest.raises(LocalReviewRefused) as refused:
        await stopped.refresh()
    assert (refused.value.status, refused.value.name) == (409, "version-conflict")


async def test_u_t3_lease_14_a_held_lease_is_kept_alive_through_a_request_longer_than_the_time_out(
    store: SqliteStateStore, clock: Clock
) -> None:
    """One GitLab request may take longer than the time-out (three attempts of 30 s each). While a change
    holds the lease, a timer refreshes it every third of the time-out, so only a change that has stopped is
    taken over."""
    beats: list[float] = []
    six = asyncio.Event()

    async def beat(seconds: float) -> None:  # time passes during the one slow request
        if len(beats) == 6:
            six.set()
            await asyncio.Event().wait()  # the request goes on
        beats.append(seconds)
        clock.value += timedelta(seconds=seconds)
        await asyncio.sleep(0)

    held = await MrLease(store, TIMEOUT, beat=beat, new_change=lambda: "chg_a").take(MR)
    async with held.kept():
        await six.wait()
        assert sum(beats) == 60  # twice the time-out
        assert not (await store.take_lease(MR, "chg_b", TIMEOUT)).taken
    assert beats == [10.0] * 6
    assert await held.commit() == 1


class _RefreshFailsOnce:
    """The store, but the timer's second refresh fails, as one database write can."""

    def __init__(self, store: SqliteStateStore) -> None:
        self.store, self.refreshes = store, 0

    def __getattr__(self, name: str) -> object:
        return getattr(self.store, name)

    async def refresh_lease(self, mr: object, change: str) -> bool:
        self.refreshes += 1
        if self.refreshes == 2:
            raise sqlite3.OperationalError("database is locked")
        return await self.store.refresh_lease(mr, change)  # type: ignore[arg-type]


async def test_u_t3_lease_15_a_failed_refresh_of_the_timer_does_not_fail_the_change(
    store: SqliteStateStore, clock: Clock
) -> None:
    """The review of the Tier 3 MR, 2026-12-25: one failed write of the timer ended it, and its error came out
    at the end of a publish that had finished, as its result. The timer logs it and goes on."""
    failing = _RefreshFailsOnce(store)
    beats = asyncio.Event()

    async def beat(seconds: float) -> None:
        if failing.refreshes >= 3:
            beats.set()
            await asyncio.Event().wait()
        await asyncio.sleep(0)

    held = await MrLease(failing, TIMEOUT, beat=beat, new_change=lambda: "chg_a").take(MR)  # type: ignore[arg-type]
    async with held.kept():
        await asyncio.wait_for(beats.wait(), 5)  # the timer went on after the failure
    assert await held.commit() == 1


async def test_u_t3_lease_09_freeing_leaves_the_version(store: SqliteStateStore, clock: Clock) -> None:
    held = await lease(store, clock).take(MR)
    await held.free()
    assert await store.mr_version(MR) == 0
    assert (await lease(store, clock, name="chg_c").take(MR)).change == "chg_c"  # free at once
    assert clock.waits == []


async def test_freeing_a_lease_taken_over_is_logged_and_changes_nothing(
    store: SqliteStateStore, clock: Clock, caplog: pytest.LogCaptureFixture
) -> None:
    stopped = await lease(store, clock, name="chg_a").take(MR)
    clock.value += timedelta(seconds=31)
    await lease(store, clock, name="chg_b").take(MR)
    with caplog.at_level(logging.WARNING, "ai_review.application.mr_lease"):
        await stopped.free()
    assert "before it wrote anything" in caplog.text
    assert (await store.take_lease(MR, "chg_c", TIMEOUT)).previous_owner == "chg_b"


async def test_each_change_gets_its_own_owner_name(store: SqliteStateStore) -> None:
    names = {MrLease(store, TIMEOUT).new_change() for _ in range(50)}
    assert len(names) == 50 and all(n.startswith("chg_") for n in names)


async def test_taking_the_lease_is_logged_with_the_change(
    store: SqliteStateStore, clock: Clock, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.INFO, "ai_review.application.mr_lease"):
        await lease(store, clock).take(MR)
    assert "change chg_b holds the lease of MR 4!17" in caplog.text
