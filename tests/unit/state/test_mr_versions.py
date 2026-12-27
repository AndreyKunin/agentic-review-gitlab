"""U-T3-LEASE, the store's part: the mr_versions table, one row and one lease per MR (design §4.7, plan T7).
Real SQLite on a file; the clock is the fixture ``now``."""

import asyncio
import sqlite3
from datetime import timedelta
from pathlib import Path

import pytest

from ai_review.adapters.state.migrations import MIGRATIONS, Migration
from ai_review.adapters.state.sqlite import SqliteStateStore
from ai_review.ports.state import DatabaseVersionError
from tests.unit.state.conftest import MR, OTHER_MR, Now

TIMEOUT = timedelta(seconds=30)


def rows(store: SqliteStateStore) -> list[tuple[int, int, int, str | None, str | None]]:
    db = sqlite3.connect(store.path)
    try:
        return [tuple(r) for r in db.execute("SELECT * FROM mr_versions ORDER BY project_id, mr_iid")]
    finally:
        db.close()


async def test_u_t3_lease_01_a_new_mr_is_at_version_0_and_gets_its_row_with_its_first_lease(
    store: SqliteStateStore,
) -> None:
    assert await store.mr_version(MR) == 0
    assert rows(store) == []
    attempt = await store.take_lease(MR, "chg_a", TIMEOUT)
    assert (attempt.taken, attempt.version, attempt.previous_owner) == (True, 0, None)
    assert rows(store) == [(4211, 57, 0, "chg_a", "2026-11-14T10:22:31.123Z")]


async def test_u_t3_lease_02_a_free_lease_is_taken_at_once(store: SqliteStateStore) -> None:
    first = await store.take_lease(MR, "chg_a", TIMEOUT)
    assert await store.free_lease(MR, "chg_a")
    again = await store.take_lease(MR, "chg_b", TIMEOUT)
    assert first.taken and again.taken and again.previous_owner is None


async def test_a_fresh_lease_is_refused_with_its_holder_and_the_time_until_it_times_out(
    store: SqliteStateStore, now: Now
) -> None:
    await store.take_lease(MR, "chg_a", TIMEOUT)
    now.advance(seconds=10)
    attempt = await store.take_lease(MR, "chg_b", TIMEOUT)
    assert (attempt.taken, attempt.previous_owner, attempt.expires_in) == (
        False, "chg_a", timedelta(seconds=20)
    )  # fmt: skip
    assert rows(store)[0][3] == "chg_a"


async def test_u_t3_lease_03_a_timed_out_lease_is_taken_over_and_names_its_previous_owner(
    store: SqliteStateStore, now: Now
) -> None:
    await store.take_lease(MR, "chg_a", TIMEOUT)
    now.advance(seconds=29.999)
    assert not (await store.take_lease(MR, "chg_b", TIMEOUT)).taken
    now.advance(seconds=0.001)  # exactly 30 seconds old: timed out
    attempt = await store.take_lease(MR, "chg_b", TIMEOUT)
    assert (attempt.taken, attempt.previous_owner) == (True, "chg_a")
    assert rows(store)[0][3] == "chg_b"


async def test_the_lease_of_one_mr_does_not_hold_another(store: SqliteStateStore) -> None:
    await store.take_lease(MR, "chg_a", TIMEOUT)
    assert (await store.take_lease(OTHER_MR, "chg_b", TIMEOUT)).taken


async def test_u_t3_lease_06_refreshing_moves_the_time_so_a_working_holder_never_times_out(
    store: SqliteStateStore, now: Now
) -> None:
    await store.take_lease(MR, "chg_a", TIMEOUT)
    for _ in range(5):
        now.advance(seconds=20)
        assert await store.refresh_lease(MR, "chg_a")
        assert not (await store.take_lease(MR, "chg_b", TIMEOUT)).taken
    assert rows(store)[0][4] == "2026-11-14T10:24:11.123Z"  # 100 seconds later


async def test_only_the_holder_refreshes(store: SqliteStateStore) -> None:
    await store.take_lease(MR, "chg_a", TIMEOUT)
    assert not await store.refresh_lease(MR, "chg_b")
    assert not await store.refresh_lease(OTHER_MR, "chg_a")


async def test_u_t3_lease_07_the_commit_raises_the_version_by_one_and_frees_the_lease(
    store: SqliteStateStore,
) -> None:
    await store.take_lease(MR, "chg_a", TIMEOUT)
    assert await store.commit_lease(MR, "chg_a") == 1
    assert rows(store) == [(4211, 57, 1, None, None)]
    assert await store.mr_version(MR) == 1
    attempt = await store.take_lease(MR, "chg_b", TIMEOUT)
    assert (attempt.taken, attempt.version) == (True, 1)
    assert await store.commit_lease(MR, "chg_b") == 2


async def test_u_t3_lease_08_the_fence_refuses_a_holder_whose_lease_was_taken_over(
    store: SqliteStateStore, now: Now
) -> None:
    await store.take_lease(MR, "chg_a", TIMEOUT)
    now.advance(seconds=31)  # chg_a stopped
    await store.take_lease(MR, "chg_b", TIMEOUT)
    assert await store.commit_lease(MR, "chg_a") is None  # chg_a comes back: nothing changes
    assert not await store.refresh_lease(MR, "chg_a")
    assert not await store.free_lease(MR, "chg_a")
    assert rows(store) == [(4211, 57, 0, "chg_b", "2026-11-14T10:23:02.123Z")]
    assert await store.commit_lease(MR, "chg_b") == 1


async def test_u_t3_lease_09_freeing_leaves_the_version(store: SqliteStateStore) -> None:
    await store.take_lease(MR, "chg_a", TIMEOUT)
    await store.commit_lease(MR, "chg_a")
    await store.take_lease(MR, "chg_b", TIMEOUT)
    assert await store.free_lease(MR, "chg_b")
    assert rows(store) == [(4211, 57, 1, None, None)]


async def test_u_t3_lease_10_two_changes_at_once_on_two_connections_one_wins(tmp_path: Path) -> None:
    path = tmp_path / "ai-review.db"
    async with SqliteStateStore(path) as first, SqliteStateStore(path) as second:
        for round_no in range(20):
            a, b = f"chg_a{round_no}", f"chg_b{round_no}"
            attempts = await asyncio.gather(
                first.take_lease(MR, a, TIMEOUT), second.take_lease(MR, b, TIMEOUT)
            )
            assert sorted(x.taken for x in attempts) == [False, True]
            winner, loser = (a, b) if attempts[0].taken else (b, a)
            commits = await asyncio.gather(first.commit_lease(MR, winner), second.commit_lease(MR, loser))
            assert sorted(commits, key=lambda v: v is None) == [round_no + 1, None]
        assert await first.mr_version(MR) == 20


async def test_u_t3_lease_11_many_changes_leave_exactly_one_row_per_mr(
    store: SqliteStateStore, now: Now
) -> None:
    for n in range(10):
        await store.take_lease(MR, f"chg_{n}", TIMEOUT)
        if n % 3 == 0:
            await store.free_lease(MR, f"chg_{n}")
        elif n % 3 == 1:
            await store.commit_lease(MR, f"chg_{n}")
        else:
            now.advance(seconds=31)  # stopped; the next change takes it over
    await store.take_lease(OTHER_MR, "chg_x", TIMEOUT)
    assert [(r[0], r[1]) for r in rows(store)] == [(4211, 57), (4211, 58)]


async def test_the_table_refuses_a_lease_owner_without_its_time(store: SqliteStateStore) -> None:
    db = sqlite3.connect(store.path)
    try:
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("INSERT INTO mr_versions (project_id, mr_iid, lease_owner) VALUES (1, 1, 'chg_a')")
        with pytest.raises(sqlite3.IntegrityError):  # one row per MR
            db.execute("INSERT INTO mr_versions (project_id, mr_iid) VALUES (1, 2), (1, 2)")
    finally:
        db.close()


# ── U-T3-LEASE-12: the migration ─────────────────────────────────────────────


async def tier2_database(path: Path) -> None:
    """A Tier 2 database at version 3, with a record in it."""
    async with SqliteStateStore(path, migrations=MIGRATIONS[:3]) as tier2:
        await tier2.record_config("a" * 64)


def tables(path: Path) -> set[str]:
    db = sqlite3.connect(path)
    try:
        return {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    finally:
        db.close()


async def test_u_t3_lease_12_the_migration_adds_the_table_to_a_tier2_database_after_a_backup(
    tmp_path: Path,
) -> None:
    path = tmp_path / "ai-review.db"
    await tier2_database(path)
    assert MIGRATIONS[3].version == 4
    async with SqliteStateStore(path) as store:
        assert await store.record_config("a" * 64) == 1  # the Tier 2 record is kept
        assert await store.mr_version(MR) == 0
    assert "mr_versions" in tables(path)
    backup = tmp_path / "backups" / "ai-review-before-v4-3.db"
    assert "mr_versions" not in tables(backup) and "config_revisions" in tables(backup)


async def test_u_t3_lease_12_a_failure_rolls_the_migration_back_whole(tmp_path: Path) -> None:
    path = tmp_path / "ai-review.db"
    await tier2_database(path)
    broken = Migration(5, "CREATE TABLE reviews (x TEXT);")
    store = SqliteStateStore(path, migrations=(*MIGRATIONS, broken))
    with pytest.raises(DatabaseVersionError, match="from version 3 failed and was rolled back"):
        await store.open()
    await store.close()
    assert "mr_versions" not in tables(path)
    db = sqlite3.connect(path)
    try:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 3
    finally:
        db.close()
