"""The admin report (design §5.3; plan step 17; test plan U-report): the store's facts for a period and the
report built from them and from the MRs' summary notes."""

from collections.abc import Mapping
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import pytest

from ai_review.adapters.state.sqlite import SqliteStateStore
from ai_review.application.report import InvalidPeriod, Period, build_report, incomplete, percentile
from ai_review.application.retention import RetentionPolicy
from ai_review.domain.findings import Severity
from ai_review.domain.fingerprints import FindingId
from ai_review.ports.gitlab import BotThread, MrRef
from ai_review.ports.state import LoadedState, TokenAmounts
from tests.support import report_data
from tests.support.report_data import EXPECTED, EXPECTED_4211, ID, NOTE_STATES, OTHER, PROJECT, note_state

OCTOBER = Period(date(2026, 10, 1), date(2026, 10, 31))
POLICY = RetentionPolicy(review_details_days=90, review_records_days=400, backups_kept=7)
TODAY = date(2026, 11, 15)


class Notes:
    """The MRs' summary notes as GitLab has them: ``NOTE_STATES``, unless changed."""

    def __init__(self, states: Mapping[tuple[int, int], Mapping[FindingId, str]] = NOTE_STATES) -> None:
        self.states = states
        self.read: list[MrRef] = []

    async def list_bot_threads(self, mr: MrRef) -> list[BotThread]:
        return []

    async def load(self, mr: MrRef, threads: list[BotThread]) -> LoadedState:
        self.read.append(mr)
        found = self.states.get((mr.project_id, mr.mr_iid))
        if found is None:
            return LoadedState(state=None, origin="none")
        return LoadedState(state=note_state(found), origin="stored")


@pytest.fixture
async def prepared(store: SqliteStateStore, tmp_path: Path) -> SqliteStateStore:
    report_data.insert(tmp_path / "ai-review.db")
    return store


async def report(
    store: SqliteStateStore, notes: Notes, project_id: int | None = None, **kw: Any
) -> dict[str, Any]:
    return await build_report(
        store=store, gitlab=notes, mr_state=notes, period=kw.get("period", OCTOBER),  # type: ignore[arg-type]
        project_id=project_id, policy=POLICY, today=kw.get("today", TODAY),
    )  # fmt: skip


async def test_every_figure_matches_the_prepared_data(prepared: SqliteStateStore) -> None:
    assert await report(prepared, Notes()) == EXPECTED


async def test_one_project_counts_only_its_own_records(prepared: SqliteStateStore) -> None:
    assert await report(prepared, Notes(), project_id=PROJECT) == EXPECTED_4211


async def test_each_mr_with_published_findings_is_read_once(prepared: SqliteStateStore) -> None:
    notes = Notes()
    await report(prepared, notes)
    assert sorted(notes.read, key=lambda m: (m.project_id, m.mr_iid)) == [
        MrRef(OTHER, 1),
        MrRef(PROJECT, 1),
        MrRef(PROJECT, 2),
    ]  # MR 3 published nothing


async def test_findings_gone_from_gitlab_are_raised_but_counted_as_unknown(
    prepared: SqliteStateStore,
) -> None:
    states = {k: v for k, v in NOTE_STATES.items() if k != (OTHER, 1)}  # that MR was deleted
    got = await report(prepared, Notes(states))
    assert got["findings"]["high"] == {"raised": 2, "fixed": 0, "accepted": 1, "obsolete": 0, "open": 0}
    assert got["incomplete"] == [{"part": "findings", "unknown_state": 1}]
    assert got["fixed_share_critical_high"] == 0.5


async def test_an_empty_period_has_zeros_and_no_percentiles(prepared: SqliteStateStore) -> None:
    got = await report(prepared, Notes(), period=Period(date(2026, 8, 20), date(2026, 8, 31)))
    assert got["reviews"]["total"] == 0 and got["gate_checks"]["total"] == 0
    assert got["fixed_share_critical_high"] is None
    assert got["time_to_review_minutes"] == {"p50": None, "p90": None}
    assert got["tokens_total"] == {"input": 0, "output": 0}


async def test_a_period_beyond_retention_lists_what_is_missing(prepared: SqliteStateStore) -> None:
    got = await report(prepared, Notes(), period=Period(date(2025, 1, 1), date(2026, 10, 31)))
    assert got["reviews"]["total"] == 7  # what is there is still returned: October and rev_r7 of September
    assert {"part": "findings", "unknown_state": 1} in got["incomplete"]  # rev_r7's F-z is in no note
    assert {p["part"]: p["available_from"] for p in got["incomplete"] if "available_from" in p} == {
        "findings": "2026-08-17", "fixed_share_critical_high": "2026-08-17",
        "tokens_per_review": "2026-08-17",
        "reviews": "2025-10-11", "failures_by_kind": "2025-10-11", "gate_checks": "2025-10-11",
        "time_to_review_minutes": "2025-10-11", "tokens_total": "2025-10-11",
    }  # fmt: skip


def test_tokens_of_one_project_are_complete_only_within_the_details() -> None:
    period = Period(date(2026, 8, 1), date(2026, 10, 31))  # before 2026-08-17, after 2025-11-10
    assert [p["part"] for p in incomplete(period, None, POLICY, TODAY)] == [
        "findings", "fixed_share_critical_high", "tokens_per_review"
    ]  # fmt: skip
    assert [p["part"] for p in incomplete(period, PROJECT, POLICY, TODAY)][-1] == "tokens_total"


def test_a_period_ending_before_it_starts_is_refused() -> None:
    with pytest.raises(InvalidPeriod):
        Period(date(2026, 10, 31), date(2026, 10, 1))


def test_one_day_is_a_valid_period() -> None:
    day = Period(date(2026, 10, 2), date(2026, 10, 2))
    assert (day.start, day.end) == (datetime(2026, 10, 2, tzinfo=UTC), datetime(2026, 10, 3, tzinfo=UTC))


@pytest.mark.parametrize(
    ("values", "share", "expected"),
    [([], 0.5, None), ([7], 0.9, 7), ([5, 21, 9], 0.5, 9), ([5, 21, 9], 0.9, 21), ([1, 2, 3, 4], 0.5, 2)],
)
def test_percentiles_are_nearest_rank(values: list[float], share: float, expected: int | None) -> None:
    assert percentile(values, share) == expected


async def test_a_finding_takes_the_severity_its_latest_review_gave(
    prepared: SqliteStateStore, tmp_path: Path
) -> None:
    import sqlite3

    db = sqlite3.connect(tmp_path / "ai-review.db")
    with db:
        db.execute(
            "UPDATE review_findings SET severity = 'medium' WHERE review_id = 'rev_r2' AND finding_id = ?",
            (ID["a"],),
        )
    db.close()
    facts = await prepared.report_facts(OCTOBER.start, OCTOBER.end, None)
    (fa,) = [f for f in facts.findings if f.finding_id == ID["a"]]
    assert fa.severity is Severity.MEDIUM  # rev_r2 is newer than rev_r1


async def test_the_facts_include_both_ends_of_the_period(prepared: SqliteStateStore) -> None:
    facts = await prepared.report_facts(
        datetime(2026, 9, 30, tzinfo=UTC), datetime(2026, 10, 2, 10, 0, 0, 1000, tzinfo=UTC), None
    )
    assert len(facts.reviews) == 2  # rev_r7 at the start, rev_r1 just before the end
    assert facts.tokens_total == TokenAmounts(1 + 10_000, 1 + 1_000)  # the days 09-30 and 10-01
