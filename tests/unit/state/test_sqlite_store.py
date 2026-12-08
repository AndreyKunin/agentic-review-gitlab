"""U-SQLite store (test plan §3; plan step 12): every key transaction of design §4.8 and its constraints."""

import asyncio
import sqlite3
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from ai_review.adapters.state.migrations import LATEST_VERSION, MIGRATIONS, Migration
from ai_review.adapters.state.sqlite import SqliteStateStore, new_ulid, parse_timestamp, timestamp
from ai_review.domain.findings import Severity
from ai_review.domain.review_state import GateDecision, GateOutcome
from ai_review.ports.gitlab import MrRef, PipelineRef
from ai_review.ports.state import (
    AttemptOutcome,
    CandidateState,
    ConfigStatus,
    DatabaseVersionError,
    EventOutcome,
    GateDecided,
    GateDecider,
    GateInputs,
    GateResult,
    GitLabEvent,
    IdempotentRequest,
    JobKind,
    JobRef,
    NewConfigRevision,
    NewGateCheck,
    NewQuestion,
    QuestionStatus,
    ReviewFinding,
    ReviewKind,
    ReviewOutcome,
    ReviewStatus,
    StateStoreError,
    StepRecord,
    StepStatus,
    TokenAmounts,
    Trigger,
    UsageRecord,
    budget_day,
)
from tests.unit.state.conftest import HEAD, MR, NEWER, OTHER_MR, Now, new_review

DAY = "2026-11-14"
LIMIT = TokenAmounts(1000, 100)


def usage(job_id: str, call_no: int, tokens: int = 100, out: int = 10, attempt_no: int = 1) -> UsageRecord:
    return UsageRecord(
        job=JobRef(JobKind.REVIEW, job_id, attempt_no),
        call_no=call_no,
        step="investigate",
        part_no=1,
        provider="anthropic",
        model="claude-sonnet-5-5",
        input_tokens=tokens,
        output_tokens=out,
        usage_day=DAY,
    )


def finding(
    finding_id: str = "F-1295bbfd", state: CandidateState = CandidateState.PUBLISHED
) -> ReviewFinding:
    return ReviewFinding(
        finding_id=finding_id,
        severity=Severity.CRITICAL,
        category="security",
        component="data-pipeline",
        file_path="services/pipeline/db.py",
        line=12,
        title="SQL built by concatenation",
        state=state,
        body={"explanation_md": "x"},
        discussion_id="d1" if state is CandidateState.PUBLISHED else None,
    )


async def started(store: SqliteStateStore, **changes: object) -> str:
    review = await store.create_review(new_review(**changes))  # type: ignore[arg-type]
    attempt = await store.start_next_attempt(5, DAY, None)
    assert attempt is not None and attempt.review.id == review.id
    return review.id


def review_now(inputs: GateInputs) -> GateDecided:
    return GateDecided(
        decision=GateDecision.FULL_REVIEW,
        review=new_review(
            head=inputs.check.head_sha,
            trigger=Trigger.GATE_CHECK,
            requested_by=f"gate_check:{inputs.check.id}",
            pipeline=inputs.check.pipeline,
        ),
    )


def gate_check(head: str = HEAD, job: int = 1) -> NewGateCheck:
    return NewGateCheck(
        mr=MR, head_sha=head, pipeline_id=100 + job, job_id=job, pipeline_project_id=MR.project_id
    )


# ── connection, ids, timestamps ──────────────────────────────────────────────


async def test_the_connection_settings_of_the_design(store: SqliteStateStore) -> None:
    db = sqlite3.connect(store.path)
    try:
        assert db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"  # WAL is kept in the file
        assert db.execute("PRAGMA user_version").fetchone()[0] == LATEST_VERSION
    finally:
        db.close()

    def pragmas() -> tuple[int, int, int]:
        c = store._db  # the store's own connection
        return (
            c.execute("PRAGMA foreign_keys").fetchone()[0],
            c.execute("PRAGMA busy_timeout").fetchone()[0],
            c.execute("PRAGMA synchronous").fetchone()[0],
        )

    assert await store._run(pragmas) == (1, 5000, 1)  # synchronous NORMAL = 1


def test_timestamps_are_rfc3339_utc_with_milliseconds() -> None:
    moment = datetime(2026, 11, 14, 10, 22, 31, 123456, tzinfo=UTC)
    assert timestamp(moment) == "2026-11-14T10:22:31.123Z"
    assert parse_timestamp("2026-11-14T10:22:31.123Z") == moment.replace(microsecond=123000)
    assert parse_timestamp(None) is None


def test_ulids_sort_by_creation_time() -> None:
    first, value = new_ulid(datetime(2026, 1, 1, tzinfo=UTC))
    later, _ = new_ulid(datetime(2026, 1, 1, 0, 0, 0, 1000, tzinfo=UTC))
    assert len(first) == 26 and first < later
    assert set(first) <= set("0123456789ABCDEFGHJKMNPQRSTVWXYZ")
    same, next_value = new_ulid(datetime(2026, 1, 1, tzinfo=UTC), after=value)
    assert same > first and next_value > value
    top = (int(datetime(2026, 1, 1, tzinfo=UTC).timestamp() * 1000) << 80) | (2**80 - 1)
    assert new_ulid(datetime(2026, 1, 1, tzinfo=UTC), after=top)[1] == top + 1  # never smaller than before


def test_the_budget_day_starts_at_resets_at() -> None:
    assert budget_day(datetime(2026, 11, 14, 5, 59, tzinfo=UTC), "06:00Z") == "2026-11-13"
    assert budget_day(datetime(2026, 11, 14, 6, 0, tzinfo=UTC), "06:00Z") == "2026-11-14"
    assert budget_day(datetime(2026, 11, 14, 0, 0, tzinfo=UTC), "00:00Z") == "2026-11-14"


async def test_a_closed_store_refuses_work(tmp_path: Path) -> None:
    store = await SqliteStateStore(tmp_path / "x.db").open()
    await store.close()
    with pytest.raises(RuntimeError):  # the worker thread is gone
        await store.get_gate_check("gc_x")


# ── migrations ───────────────────────────────────────────────────────────────


async def test_a_new_file_gets_the_latest_schema_and_no_backup(tmp_path: Path) -> None:
    async with SqliteStateStore(tmp_path / "ai-review.db") as store:
        assert await store.integrity_check() == []
    assert not (tmp_path / "backups").exists()


async def test_reopening_a_current_file_changes_nothing(tmp_path: Path) -> None:
    path = tmp_path / "ai-review.db"
    async with SqliteStateStore(path) as store:
        await store.add_config_revision(NewConfigRevision(content_sha256="a" * 64, submitted_by="seed"))
    async with SqliteStateStore(path) as store:
        assert [r.revision for r in await store.config_revisions()] == [1]
    assert not (tmp_path / "backups").exists()


async def test_a_migration_is_applied_after_a_backup_copy(tmp_path: Path) -> None:
    path = tmp_path / "ai-review.db"
    async with SqliteStateStore(path) as store:
        await store.add_config_revision(NewConfigRevision(content_sha256="a" * 64, submitted_by="seed"))
    following = LATEST_VERSION + 1
    added = Migration(
        following,
        "ALTER TABLE config_revisions ADD COLUMN note TEXT;\nCREATE INDEX x ON config_revisions (note);",
    )
    async with SqliteStateStore(path, migrations=(*MIGRATIONS, added)) as store:
        assert [r.revision for r in await store.config_revisions()] == [1]  # data kept
    db = sqlite3.connect(path)
    assert db.execute("PRAGMA user_version").fetchone()[0] == following
    assert "note" in [c[1] for c in db.execute("PRAGMA table_info(config_revisions)")]
    db.close()
    backup = sqlite3.connect(tmp_path / "backups" / f"ai-review-before-v{following}-{LATEST_VERSION}.db")
    assert backup.execute("PRAGMA user_version").fetchone()[0] == LATEST_VERSION
    assert backup.execute("SELECT COUNT(*) FROM config_revisions").fetchone()[0] == 1
    backup.close()


async def test_a_failing_migration_is_rolled_back_whole(tmp_path: Path) -> None:
    path = tmp_path / "ai-review.db"
    async with SqliteStateStore(path):
        pass
    broken = Migration(
        LATEST_VERSION + 1,
        "ALTER TABLE config_revisions ADD COLUMN note TEXT;\nCREATE TABLE reviews (x TEXT);",
    )
    store = SqliteStateStore(path, migrations=(*MIGRATIONS, broken))
    with pytest.raises(
        DatabaseVersionError, match=f"from version {LATEST_VERSION} failed and was rolled back"
    ):
        await store.open()
    await store.close()
    db = sqlite3.connect(path)
    assert db.execute("PRAGMA user_version").fetchone()[0] == LATEST_VERSION
    assert "note" not in [
        c[1] for c in db.execute("PRAGMA table_info(config_revisions)")
    ]  # nothing half-done
    db.close()


async def test_a_file_from_a_newer_version_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "ai-review.db"
    db = sqlite3.connect(path)
    db.execute("PRAGMA user_version = 9")
    db.close()
    store = SqliteStateStore(path)
    with pytest.raises(DatabaseVersionError, match="has version 9, newer than this ai-review understands"):
        await store.open()
    await store.close()


# ── reviews and attempts ─────────────────────────────────────────────────────


async def test_one_active_review_per_mr(store: SqliteStateStore) -> None:
    first = await store.create_review(new_review())
    second = await store.create_review(new_review(head=NEWER))
    assert first.created and first.status is ReviewStatus.QUEUED and first.id.startswith("rev_")
    assert not second.created and second.id == first.id  # the active one is returned
    other = await store.create_review(new_review(mr=OTHER_MR))
    assert other.created and other.id != first.id


async def test_the_database_itself_rejects_a_second_active_review(store: SqliteStateStore) -> None:
    await store.create_review(new_review())

    def insert_twice() -> None:
        store._db.execute(
            "INSERT INTO reviews (id, project_id, project_path, mr_iid, head_sha, kind, requested_by, "
            "adapter, "
            "model, config_revision, effective_config_json, status, created_at, updated_at) VALUES "
            "('rev_x', 4211, 'grp/app', 57, 'h', 'full_review', 'dev', 'a', 'm', 1, '{}', 'running', 't', "
            "'t')"
        )

    with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
        await store._run(insert_twice)


async def test_a_finished_review_frees_the_mr(store: SqliteStateStore, now: Now) -> None:
    review_id = await started(store)
    await store.finish_attempt(review_id, ReviewOutcome(attempt=AttemptOutcome.SUCCEEDED, verdict="passed"))
    now.advance(milliseconds=1)
    assert (await store.create_review(new_review(head=NEWER))).created
    latest = await store.latest_review(MR)
    assert latest is not None and latest.head_sha == NEWER


async def test_attempts_start_oldest_first_and_within_the_limit(store: SqliteStateStore, now: Now) -> None:
    a = await store.create_review(new_review())
    now.advance(seconds=1)
    b = await store.create_review(new_review(mr=OTHER_MR, trigger=Trigger.COMMENT, requested_by="alice"))
    first = await store.start_next_attempt(1, DAY, None)
    assert first is not None and first.review.id == a.id and first.attempt_no == 1
    assert (first.trigger, first.requested_by) == (Trigger.MANUAL_JOB, "dev")
    assert first.review.status is ReviewStatus.RUNNING and first.review.attempt_count == 1
    assert await store.start_next_attempt(1, DAY, None) is None  # one running is the limit
    second = await store.start_next_attempt(2, DAY, None)
    assert second is not None and second.review.id == b.id and second.trigger is Trigger.COMMENT
    assert await store.start_next_attempt(5, DAY, None) is None  # nothing queued


async def test_an_attempt_does_not_start_when_the_day_is_used_up(store: SqliteStateStore) -> None:
    await store.record_usage(usage("rev_earlier", 1, tokens=1000))
    check = await store.create_gate_check(gate_check(), review_now)
    attempt = await store.start_next_attempt(5, DAY, LIMIT)
    assert attempt is not None and attempt.budget_exhausted
    review = attempt.review
    assert (review.status, review.verdict, review.failure) == (
        ReviewStatus.FAILED,
        "error",
        {"kind": "daily_budget", "detail": "00:00 UTC"},
    )
    finished = await store.get_gate_check(check.id)
    assert finished is not None and (finished.status, finished.outcome) == ("finished", GateOutcome.ERROR)


async def test_open_reservations_count_towards_a_used_up_day(store: SqliteStateStore) -> None:
    assert await store.reserve_budget(
        JobRef(JobKind.REVIEW, "rev_other", 1), TokenAmounts(990, 10), LIMIT, DAY
    )
    await store.create_review(new_review())
    attempt = await store.start_next_attempt(5, DAY, TokenAmounts(990, 100))
    assert attempt is not None and attempt.budget_exhausted


async def test_steps_are_saved_and_replaced(store: SqliteStateStore, now: Now) -> None:
    review_id = await started(store)
    before = await store.get_review(review_id)
    now.advance(seconds=5)
    step = StepRecord(
        step="investigate", part_no=2, attempt_no=1, status=StepStatus.RUNNING, input_digest="d1"
    )
    await store.save_step(review_id, step)
    done = StepRecord(
        step="investigate",
        part_no=2,
        attempt_no=1,
        status=StepStatus.SUCCEEDED,
        input_digest="d2",
        output={"findings": []},
    )
    await store.save_step(review_id, done)
    await store.save_step(
        review_id,
        StepRecord(
            step="triage",
            part_no=0,
            attempt_no=1,
            status=StepStatus.FAILED,
            input_digest="s",
            error={"kind": "x"},
        ),
    )
    steps = {(s.step, s.part_no): s for s in await store.load_steps(review_id)}
    assert len(steps) == 2
    batch = steps[("investigate", 2)]
    assert (batch.input_digest, batch.output, batch.status) == ("d2", {"findings": []}, StepStatus.SUCCEEDED)
    assert batch.finished_at is not None and steps[("triage", 0)].error == {"kind": "x"}
    after = await store.get_review(review_id)
    assert before is not None and after is not None and after.updated_at > before.updated_at


async def test_a_step_for_an_unknown_review_is_refused(store: SqliteStateStore) -> None:
    step = StepRecord(step="triage", part_no=0, attempt_no=1, status=StepStatus.RUNNING, input_digest="d")
    with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
        await store.save_step("rev_missing", step)


async def test_an_unknown_step_name_is_refused(store: SqliteStateStore) -> None:
    review_id = await started(store)
    with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
        await store.save_step(
            review_id,
            StepRecord(step="dream", part_no=0, attempt_no=1, status=StepStatus.RUNNING, input_digest="d"),
        )


async def test_finishing_an_attempt_records_everything_at_once(store: SqliteStateStore) -> None:
    review_id = await started(store)
    job = JobRef(JobKind.REVIEW, review_id, 1)
    assert await store.reserve_budget(job, TokenAmounts(500, 50), LIMIT, DAY)
    result = await store.finish_attempt(
        review_id,
        ReviewOutcome(
            attempt=AttemptOutcome.SUCCEEDED,
            verdict="blocked",
            result={"threads": 1},
            findings=[finding(), finding("F-00000002", CandidateState.REJECTED)],
        ),
    )
    assert result.gate_checks == ()
    review = await store.get_review(review_id)
    assert review is not None and (review.status, review.verdict, review.result) == (
        ReviewStatus.SUCCEEDED,
        "blocked",
        {"threads": 1},
    )
    assert review.finished_at is not None
    assert [f.state for f in await store.review_findings(review_id)] == [
        CandidateState.REJECTED,
        CandidateState.PUBLISHED,
    ]
    assert (await store.usage_today(DAY)).reserved == TokenAmounts(0, 0)  # released


async def test_only_a_running_review_can_finish(store: SqliteStateStore) -> None:
    queued = await store.create_review(new_review())
    with pytest.raises(StateStoreError, match="is queued, not running"):
        await store.finish_attempt(queued.id, ReviewOutcome(attempt=AttemptOutcome.SUCCEEDED))
    with pytest.raises(StateStoreError, match="is missing, not running"):
        await store.finish_attempt("rev_none", ReviewOutcome(attempt=AttemptOutcome.SUCCEEDED))
    await store.start_next_attempt(5, DAY, None)
    with pytest.raises(StateStoreError, match="requeue_interrupted"):
        await store.finish_attempt(queued.id, ReviewOutcome(attempt=AttemptOutcome.INTERRUPTED))


async def test_interrupted_attempts_resume_after_a_restart(store: SqliteStateStore) -> None:
    review_id = await started(store)
    await store.reserve_budget(JobRef(JobKind.REVIEW, review_id, 1), TokenAmounts(100, 10), LIMIT, DAY)
    await store.save_step(
        review_id,
        StepRecord(
            step="triage", part_no=0, attempt_no=1, status=StepStatus.SUCCEEDED, input_digest="s", output={}
        ),
    )
    question = await store.create_question(NewQuestion(mr=MR, discussion_id="d", note_id=5, asked_by="dev"))
    await store.start_next_question(2)
    assert await store.requeue_interrupted() == [review_id]
    assert (await store.usage_today(DAY)).reserved == TokenAmounts(0, 0)
    attempt = await store.start_next_attempt(5, DAY, None)
    assert attempt is not None and (attempt.attempt_no, attempt.trigger) == (2, Trigger.RESTART)
    assert len(await store.load_steps(review_id)) == 1  # the saved step is still there to reuse

    def outcomes() -> list[tuple[int, str | None]]:
        rows = store._db.execute("SELECT attempt_no, outcome FROM review_attempts ORDER BY attempt_no")
        return [(r[0], r[1]) for r in rows]

    assert await store._run(outcomes) == [(1, "interrupted"), (2, None)]
    again = await store.start_next_question(2)
    assert again is not None and again.id == question.id


async def test_a_failed_review_can_be_retried(store: SqliteStateStore) -> None:
    review_id = await started(store)
    await store.finish_attempt(
        review_id,
        ReviewOutcome(
            attempt=AttemptOutcome.FAILED, verdict="error", failure={"kind": "provider_unavailable"}
        ),
    )
    retried = await store.requeue_review(review_id, Trigger.ADMIN, "ops")
    assert retried.status is ReviewStatus.QUEUED and retried.finished_at is None
    attempt = await store.start_next_attempt(5, DAY, None)
    assert attempt is not None and (attempt.attempt_no, attempt.trigger, attempt.requested_by) == (
        2,
        Trigger.ADMIN,
        "ops",
    )


async def test_only_failed_or_partial_reviews_are_retried(store: SqliteStateStore) -> None:
    review_id = await started(store)
    with pytest.raises(StateStoreError, match="is running; only a failed or partial review can be retried"):
        await store.requeue_review(review_id, Trigger.ADMIN, "ops")
    with pytest.raises(StateStoreError, match="no review rev_none"):
        await store.requeue_review("rev_none", Trigger.ADMIN, "ops")
    await store.finish_attempt(review_id, ReviewOutcome(attempt=AttemptOutcome.PARTIAL, verdict="partial"))
    await store.create_review(new_review(head=NEWER))  # another review of the MR is active now
    with pytest.raises(StateStoreError, match="already has an active review"):
        await store.requeue_review(review_id, Trigger.ADMIN, "ops")


async def test_cancel_is_requested_only_for_active_reviews(store: SqliteStateStore) -> None:
    review_id = await started(store)
    await store.request_cancel(review_id)
    review = await store.get_review(review_id)
    assert review is not None and review.cancel_requested
    await store.finish_attempt(review_id, ReviewOutcome(attempt=AttemptOutcome.SUPERSEDED))
    finished = await store.get_review(review_id)
    assert finished is not None and finished.status is ReviewStatus.SUPERSEDED


# ── budget and usage ─────────────────────────────────────────────────────────


async def test_usage_is_recorded_once_per_call(store: SqliteStateStore) -> None:
    assert await store.record_usage(usage("rev_a", 1))
    assert not await store.record_usage(usage("rev_a", 1))  # the same call reported twice
    assert await store.record_usage(usage("rev_a", 1, attempt_no=2))  # another attempt
    assert await store.record_usage(usage("rev_a", 2))
    totals = await store.usage_today(DAY)
    assert (totals.calls, totals.input_tokens, totals.output_tokens) == (3, 300, 30)
    assert (await store.usage_today("2026-11-15")).calls == 0


async def test_a_reservation_fits_or_is_refused(store: SqliteStateStore) -> None:
    a, b = JobRef(JobKind.REVIEW, "rev_a", 1), JobRef(JobKind.REVIEW, "rev_b", 1)
    await store.record_usage(usage("rev_done", 1, tokens=400, out=40))
    assert await store.reserve_budget(a, TokenAmounts(600, 60), LIMIT, DAY)  # exactly the limit
    assert not await store.reserve_budget(b, TokenAmounts(1, 0), LIMIT, DAY)
    assert (await store.usage_today(DAY)).reserved == TokenAmounts(600, 60)
    await store.record_usage(usage("rev_a", 1, tokens=200, out=20))  # a used part of its reservation
    assert (await store.usage_today(DAY)).reserved == TokenAmounts(400, 40)  # used is not counted twice
    await store.release_budget(a)
    assert await store.reserve_budget(b, TokenAmounts(400, 40), LIMIT, DAY)


async def test_what_the_attempt_already_used_is_not_counted_twice_when_it_reserves(
    store: SqliteStateStore,
) -> None:
    """A review reserves after its scope call: used so far + estimate (design §4.4). The day then holds
    the reservation once, used part included — the scope call must not count against the day twice."""
    job = JobRef(JobKind.REVIEW, "rev_a", 1)
    await store.record_usage(usage("rev_a", 1, tokens=300, out=30))  # the scope call
    assert await store.reserve_budget(job, TokenAmounts(1000, 100), LIMIT, DAY)  # 300 used + 700 to come
    assert (await store.usage_today(DAY)).reserved == TokenAmounts(700, 70)
    assert not await store.reserve_budget(JobRef(JobKind.REVIEW, "rev_b", 1), TokenAmounts(1, 0), LIMIT, DAY)


async def test_the_output_limit_counts_on_its_own(store: SqliteStateStore) -> None:
    assert not await store.reserve_budget(
        JobRef(JobKind.QUESTION, "q_1", 1), TokenAmounts(1, 101), LIMIT, DAY
    )


async def test_reserving_again_for_the_same_attempt_replaces_it(store: SqliteStateStore) -> None:
    job = JobRef(JobKind.REVIEW, "rev_a", 1)
    assert await store.reserve_budget(job, TokenAmounts(900, 90), LIMIT, DAY)
    assert await store.reserve_budget(job, TokenAmounts(1000, 100), LIMIT, DAY)  # not 1900
    assert (await store.usage_today(DAY)).reserved == TokenAmounts(1000, 100)


async def test_concurrent_reservations_on_two_connections_never_overrun(tmp_path: Path) -> None:
    path = tmp_path / "ai-review.db"
    async with SqliteStateStore(path) as first, SqliteStateStore(path) as second:
        jobs = [JobRef(JobKind.REVIEW, f"rev_{n}", 1) for n in range(20)]
        results = await asyncio.gather(
            *(
                (first if n % 2 else second).reserve_budget(job, TokenAmounts(300, 30), LIMIT, DAY)
                for n, job in enumerate(jobs)
            )
        )
        assert sum(results) == 3  # 3 * 300 <= 1000 < 4 * 300
        assert (await first.usage_today(DAY)).reserved == TokenAmounts(900, 90)
        assert await first.integrity_check() == []


# ── gate checks ──────────────────────────────────────────────────────────────


async def test_a_check_decided_at_once_finishes_with_its_outcome(store: SqliteStateStore) -> None:
    seen: list[GateInputs] = []

    def not_needed(inputs: GateInputs) -> GateDecided:
        seen.append(inputs)
        return GateDecided(decision=GateDecision.NOT_NEEDED, outcome=GateOutcome.PASS)

    check = await store.create_gate_check(gate_check(), not_needed)
    assert check.id.startswith("gc_") and check.status == "finished" and check.review_id is None
    assert (check.decision, check.outcome) == (GateDecision.NOT_NEEDED, GateOutcome.PASS)
    assert seen[0].previous is None and seen[0].check.status == "waiting"


async def test_a_check_that_needs_a_review_waits_for_it_and_gets_its_outcome(
    store: SqliteStateStore,
) -> None:
    check = await store.create_gate_check(gate_check(), review_now)
    assert check.status == "waiting" and check.decision is GateDecision.FULL_REVIEW and check.review_id
    review = await store.get_review(check.review_id)
    assert review is not None and review.requested_by == f"gate_check:{check.id}"
    attempt = await store.start_next_attempt(5, DAY, None)
    assert attempt is not None and attempt.trigger is Trigger.GATE_CHECK
    done = await store.finish_attempt(
        check.review_id,
        ReviewOutcome(
            attempt=AttemptOutcome.SUCCEEDED,
            verdict="blocked",
            gate=GateResult(outcome=GateOutcome.BLOCK),
        ),
    )
    assert done.gate_checks == (check.id,)
    finished = await store.get_gate_check(check.id)
    assert finished is not None and (finished.status, finished.outcome) == ("finished", GateOutcome.BLOCK)
    assert review.pipeline == PipelineRef(project_id=MR.project_id, pipeline_id=101)  # the check's pipeline
    assert await store.latest_finished_check(MR, HEAD) == finished


async def test_a_failed_review_ends_its_checks_with_an_error(store: SqliteStateStore) -> None:
    check = await store.create_gate_check(gate_check(), review_now)
    await store.start_next_attempt(5, DAY, None)
    failure = {"kind": "provider_unavailable"}
    assert check.review_id is not None
    await store.finish_attempt(
        check.review_id,
        ReviewOutcome(
            attempt=AttemptOutcome.FAILED,
            verdict="error",
            failure=failure,
            gate=GateResult(outcome=GateOutcome.ERROR, failure=failure),
        ),
    )
    finished = await store.get_gate_check(check.id)
    assert finished is not None and (finished.outcome, finished.failure) == (GateOutcome.ERROR, failure)


async def _failed_check(store: SqliteStateStore, decide: GateDecider = review_now) -> str:
    """A gate check whose review failed after saving a step; the review's id."""
    check = await store.create_gate_check(gate_check(), decide)
    assert check.review_id is not None
    await store.start_next_attempt(5, DAY, None)
    saved = StepRecord(
        step="triage", part_no=0, attempt_no=1, status=StepStatus.SUCCEEDED, input_digest="t", output={"x": 1}
    )
    await store.save_step(check.review_id, saved)
    failure = {"kind": "provider_unavailable"}
    await store.finish_attempt(
        check.review_id,
        ReviewOutcome(attempt=AttemptOutcome.FAILED, verdict="error", failure=failure,
                      gate=GateResult(outcome=GateOutcome.ERROR, failure=failure)),
    )  # fmt: skip
    return check.review_id


async def test_the_retried_check_of_a_commit_resumes_its_failed_review(store: SqliteStateStore) -> None:
    """The job's Retry (a new check of the same commit) resumes the review that failed, from its saved steps
    (design §5.3 / §6: "the service resumes the failed review for the same commit"; found by I-FAIL-02)."""
    failed = await _failed_check(store)
    retry = await store.create_gate_check(gate_check(job=2), review_now)
    assert retry.review_id == failed and retry.decision is GateDecision.FULL_REVIEW
    review = await store.get_review(failed)
    assert review is not None and review.status is ReviewStatus.QUEUED and review.finished_at is None
    assert review.pipeline == PipelineRef(project_id=MR.project_id, pipeline_id=102)  # the new check's
    assert [s.step for s in await store.load_steps(failed)] == ["triage"]  # kept: the attempt resumes there
    attempt = await store.start_next_attempt(5, DAY, None)
    assert attempt is not None and attempt.review.id == failed and attempt.attempt_no == 2
    assert (attempt.trigger, attempt.requested_by) == (Trigger.GATE_CHECK, f"gate_check:{retry.id}")
    done = await store.finish_attempt(
        failed, ReviewOutcome(attempt=AttemptOutcome.SUCCEEDED, verdict="blocked",
                              gate=GateResult(outcome=GateOutcome.BLOCK))
    )  # fmt: skip
    assert done.gate_checks == (retry.id,)  # the retry's check gets the outcome; the first ended in error
    first = await store.get_gate_check((await store.latest_finished_check(MR, HEAD)).id)  # type: ignore[union-attr]
    assert first is not None and first.id == retry.id


def _review_with(**changes: object) -> GateDecider:
    def decide(inputs: GateInputs) -> GateDecided:
        decided = review_now(inputs)
        assert decided.review is not None
        return replace(decided, review=replace(decided.review, **changes))  # type: ignore[arg-type]

    return decide


@pytest.mark.parametrize(
    "changes",
    [
        {"kind": ReviewKind.RE_REVIEW, "range_from_sha": "c" * 40},  # another kind of review
        {"config_revision": 2},  # settings changed since: the saved steps were made with others
    ],
    ids=["another-kind", "other-settings"],
)
async def test_a_failed_review_is_not_resumed_for_a_different_review(
    store: SqliteStateStore, changes: dict[str, object]
) -> None:
    failed = await _failed_check(store)
    if "config_revision" in changes:
        await store.add_config_revision(NewConfigRevision(content_sha256="2" * 64, submitted_by="ops"))
    retry = await store.create_gate_check(gate_check(job=2), _review_with(**changes))
    assert retry.review_id is not None and retry.review_id != failed


async def test_only_the_mrs_latest_review_is_resumed_and_only_when_it_failed(store: SqliteStateStore) -> None:
    failed = await _failed_check(store)
    newer = await store.create_gate_check(gate_check(head=NEWER, job=2), review_now)  # another commit
    assert newer.review_id not in (None, failed)
    await store.start_next_attempt(5, DAY, None)
    assert newer.review_id is not None
    passed = ReviewOutcome(
        attempt=AttemptOutcome.SUCCEEDED, verdict="passed", gate=GateResult(outcome=GateOutcome.PASS)
    )
    await store.finish_attempt(newer.review_id, passed)
    again = await store.create_gate_check(gate_check(job=3), review_now)  # the first commit again
    assert again.review_id not in (None, failed, newer.review_id)  # its failed review is history now


async def test_checks_of_one_mr_wait_their_turn(store: SqliteStateStore) -> None:
    first = await store.create_gate_check(gate_check(job=1), review_now)
    calls: list[GateInputs] = []

    def decide(inputs: GateInputs) -> GateDecided:
        calls.append(inputs)
        assert inputs.previous is not None  # the first check of this commit, finished
        return GateDecided(decision=GateDecision.REUSED, outcome=inputs.previous.outcome)

    retry = await store.create_gate_check(gate_check(job=2), decide)  # same commit: the job's Retry
    assert retry.status == "waiting" and retry.decision is None and calls == []
    assert await store.decide_waiting_check(MR, decide) is None  # the review is still active
    await store.start_next_attempt(5, DAY, None)
    assert first.review_id is not None
    await store.finish_attempt(
        first.review_id,
        ReviewOutcome(attempt=AttemptOutcome.SUCCEEDED, gate=GateResult(outcome=GateOutcome.PASS)),
    )
    decided = await store.decide_waiting_check(MR, decide)
    assert decided is not None and decided.id == retry.id
    assert (decided.decision, decided.outcome) == (GateDecision.REUSED, GateOutcome.PASS)
    assert calls[0].previous is not None
    assert calls[0].previous.id == first.id
    assert await store.decide_waiting_check(MR, decide) is None  # nothing waits any more


async def test_mrs_whose_waiting_check_missed_its_turn_are_listed(store: SqliteStateStore) -> None:
    assert await store.mrs_awaiting_turn() == []  # nothing waits
    first = await store.create_gate_check(gate_check(job=1), review_now)
    assert await store.mrs_awaiting_turn() == []  # decided at once: it has its review
    await store.create_gate_check(gate_check(job=2), review_now)
    assert await store.mrs_awaiting_turn() == []  # waits behind the active review
    await store.start_next_attempt(5, DAY, None)
    assert first.review_id is not None
    await store.finish_attempt(
        first.review_id,
        ReviewOutcome(attempt=AttemptOutcome.SUCCEEDED, gate=GateResult(outcome=GateOutcome.PASS)),
    )
    assert await store.mrs_awaiting_turn() == [MR]  # the review ended; the turn was not given yet
    await store.decide_waiting_check(MR, review_now)
    assert await store.mrs_awaiting_turn() == []  # given: the check has its review


async def test_a_check_for_a_newer_commit_supersedes_the_waiting_ones(store: SqliteStateStore) -> None:
    old = await store.create_gate_check(gate_check(HEAD, job=1), review_now)
    newer = await store.create_gate_check(gate_check(NEWER, job=2), review_now)
    superseded = await store.get_gate_check(old.id)
    assert superseded is not None
    assert (superseded.status, superseded.decision, superseded.outcome) == (
        "finished",
        GateDecision.SUPERSEDED,
        GateOutcome.PASS,
    )
    assert old.review_id is not None
    review = await store.get_review(old.review_id)
    assert review is not None and review.cancel_requested  # stops at its next step boundary
    assert newer.status == "waiting" and newer.decision is None  # decided when the old review ends


async def test_a_superseded_check_is_never_reused(store: SqliteStateStore) -> None:
    await store.create_gate_check(gate_check(HEAD, job=1), review_now)
    await store.create_gate_check(gate_check(NEWER, job=2), review_now)
    seen: list[GateInputs] = []

    def record(inputs: GateInputs) -> GateDecided:
        seen.append(inputs)
        return GateDecided(decision=GateDecision.SUPERSEDED, outcome=GateOutcome.PASS)

    await store.start_next_attempt(5, DAY, None)
    active = await store.latest_review(MR)
    assert active is not None
    await store.finish_attempt(active.id, ReviewOutcome(attempt=AttemptOutcome.SUPERSEDED))
    await store.create_gate_check(gate_check(HEAD, job=3), record)  # a late Retry of the old pipeline
    assert seen[-1].previous is None


async def test_finishing_a_check_directly(store: SqliteStateStore) -> None:
    check = await store.create_gate_check(gate_check(), review_now)
    await store.finish_gate_check(check.id, GateOutcome.PASS)
    finished = await store.get_gate_check(check.id)
    assert finished is not None and (finished.status, finished.outcome) == ("finished", GateOutcome.PASS)
    with pytest.raises(StateStoreError, match="already finished"):
        await store.finish_gate_check(check.id, GateOutcome.PASS)
    with pytest.raises(StateStoreError, match="no gate check gc_none"):
        await store.finish_gate_check("gc_none", GateOutcome.PASS)


async def test_the_database_keeps_no_copy_of_the_gate_or_the_mr_findings(store: SqliteStateStore) -> None:
    """Both are the summary note's (design §4.5): GitLab keeps them, so losing the database loses neither."""

    def tables() -> set[str]:
        return {r[0] for r in store._db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}

    assert not {"mr_gates", "mr_findings"} & await store._run(tables)


async def test_a_review_keeps_only_a_reference_to_its_pipeline(store: SqliteStateStore) -> None:
    pipeline = PipelineRef(project_id=77, pipeline_id=880123)  # a fork MR's pipeline runs in the fork
    with_pipeline = await store.create_review(new_review(pipeline=pipeline))
    assert with_pipeline.pipeline == pipeline
    other = await store.create_review(new_review(mr=OTHER_MR))
    assert other.pipeline is None
    check = await store.create_gate_check(
        NewGateCheck(mr=MrRef(4211, 99), head_sha=HEAD, pipeline_id=5, job_id=6, pipeline_project_id=77),
        review_now,
    )
    assert check.pipeline == PipelineRef(project_id=77, pipeline_id=5)


def test_a_decision_has_either_an_outcome_or_a_review() -> None:
    with pytest.raises(ValueError, match="either an outcome or a review"):
        GateDecided(decision=GateDecision.FULL_REVIEW)
    with pytest.raises(ValueError, match="either an outcome or a review"):
        GateDecided(decision=GateDecision.FULL_REVIEW, outcome=GateOutcome.PASS, review=new_review())


# ── questions and conversations ──────────────────────────────────────────────


async def test_one_question_per_comment(store: SqliteStateStore) -> None:
    asked = NewQuestion(mr=MR, discussion_id="d1", note_id=11, asked_by="dev")
    first = await store.create_question(asked)
    again = await store.create_question(asked)
    assert first.created and first.id.startswith("q_") and not again.created and again.id == first.id


async def test_questions_run_within_their_limit_and_finish(store: SqliteStateStore) -> None:
    a = await store.create_question(NewQuestion(mr=MR, discussion_id="d1", note_id=11, asked_by="dev"))
    b = await store.create_question(NewQuestion(mr=MR, discussion_id="d2", note_id=12, asked_by="dev"))
    started_a = await store.start_next_question(1)
    assert started_a is not None and started_a.id == a.id and started_a.status is QuestionStatus.RUNNING
    assert await store.start_next_question(1) is None
    await store.finish_question(a.id, answer_note_id=99, failure=None)
    started_b = await store.start_next_question(1)
    assert started_b is not None and started_b.id == b.id
    await store.finish_question(b.id, answer_note_id=None, failure={"kind": "provider_unavailable"})
    with pytest.raises(StateStoreError, match="is not running"):
        await store.finish_question(b.id, answer_note_id=1, failure=None)
    assert await store.start_next_question(1) is None


async def test_a_question_is_read_back_and_can_be_queued_again(store: SqliteStateStore) -> None:
    first = await store.create_question(NewQuestion(mr=MR, discussion_id="d1", note_id=11, asked_by="dev"))
    later = await store.create_question(NewQuestion(mr=MR, discussion_id="d2", note_id=12, asked_by="dev"))
    assert await store.get_question("q_missing") is None
    running = await store.start_next_question(2)
    assert running is not None and running.id == first.id
    await store.requeue_question(first.id)  # GitLab could not be read: back in the queue, in its place
    found = await store.get_question(first.id)
    assert found is not None and found.status is QuestionStatus.QUEUED and not found.created
    again = await store.start_next_question(2)
    assert again is not None and again.id == first.id and again.id != later.id
    await store.finish_question(first.id, answer_note_id=5, failure=None)
    with pytest.raises(StateStoreError, match="is not running"):
        await store.requeue_question(first.id)
    done = await store.get_question(first.id)
    assert done is not None and (done.status, done.answer_note_id) == (QuestionStatus.ANSWERED, 5)


async def test_the_same_comment_asks_once(store: SqliteStateStore) -> None:
    first = await store.create_question(NewQuestion(mr=MR, discussion_id="d1", note_id=11, asked_by="dev"))
    again = await store.create_question(NewQuestion(mr=MR, discussion_id="d1", note_id=11, asked_by="dev"))
    assert first.created and not again.created and again.id == first.id


# ── configuration, deduplication, idempotency ────────────────────────────────


async def test_configuration_revisions(store: SqliteStateStore) -> None:
    second = await store.add_config_revision(
        NewConfigRevision(content_sha256="b" * 64, submitted_by="ops", summary="max_reviews 5 → 3")
    )
    with pytest.raises(StateStoreError, match="another configuration revision is still being applied"):
        await store.add_config_revision(NewConfigRevision(content_sha256="c" * 64, submitted_by="ops"))
    await store.activate_config_revision(second)
    third = await store.add_config_revision(NewConfigRevision(content_sha256="c" * 64, submitted_by="ops"))
    await store.reject_config_revision(third, {"detail": "the service did not start"})
    statuses = {r.revision: r.status for r in await store.config_revisions()}
    assert statuses == {1: ConfigStatus.SUPERSEDED, 2: ConfigStatus.ACTIVE, 3: ConfigStatus.REJECTED}
    revisions = await store.config_revisions()
    assert revisions[1].applied_at is not None and revisions[2].error == {
        "detail": "the service did not start"
    }
    with pytest.raises(StateStoreError, match="revision 3 is rejected, not pending"):
        await store.activate_config_revision(third)
    with pytest.raises(StateStoreError, match="revision 9 is missing, not pending"):
        await store.reject_config_revision(9, {})


async def test_a_webhook_delivery_is_handled_once(store: SqliteStateStore) -> None:
    event = GitLabEvent(
        event_uuid="uuid-1", event_kind="note", outcome=EventOutcome.QUEUED, mr=MR, job_id="q_1"
    )
    assert await store.remember_event(event)
    assert not await store.remember_event(event)
    assert await store.remember_event(
        GitLabEvent(event_uuid="uuid-2", event_kind="push", outcome=EventOutcome.IGNORED)
    )


async def test_a_comment_is_kept_as_a_pointer_until_it_is_handled(store: SqliteStateStore) -> None:
    def comment(uuid: str, note_id: int) -> GitLabEvent:
        return GitLabEvent(
            event_uuid=uuid, event_kind="note", outcome=EventOutcome.PENDING, mr=MR, discussion_id="d1",
            note_id=note_id,
        )  # fmt: skip

    assert await store.pending_events(10) == []
    assert await store.remember_event(comment("u1", 11))
    assert await store.remember_event(comment("u2", 12))
    assert not await store.remember_event(comment("u1", 11))  # GitLab delivered it again
    pending = await store.pending_events(10)
    assert [(e.event_uuid, e.note_id, e.discussion_id, e.mr) for e in pending] == [
        ("u1", 11, "d1", MR),
        ("u2", 12, "d1", MR),
    ]  # oldest first; the comment's text is not stored: it is read from GitLab
    assert [e.event_uuid for e in await store.pending_events(1)] == ["u1"]
    await store.finish_event("u1", EventOutcome.QUEUED, job_id="rev_1")
    assert [e.event_uuid for e in await store.pending_events(10)] == ["u2"]

    def row() -> tuple[str, str | None, str | None]:
        r = store._db.execute("SELECT outcome, job_id, handled_at FROM gitlab_events WHERE event_uuid = 'u1'")
        return tuple(r.fetchone())

    outcome, job_id, handled_at = await store._run(row)
    assert (outcome, job_id) == ("queued", "rev_1") and handled_at is not None


async def test_idempotency_keys_replay_until_they_expire(store: SqliteStateStore, now: Now) -> None:
    request = IdempotentRequest(
        caller="project:4211",
        key="job-1",
        request_sha256="h1",
        resource_type="gate_check",
        resource_id="gc_1",
        status_code=202,
    )
    assert await store.find_request("project:4211", "job-1") is None
    assert await store.remember_request(request, timedelta(hours=24)) == request
    other = IdempotentRequest(**{**request.__dict__, "request_sha256": "h2", "resource_id": "gc_2"})
    assert await store.remember_request(other, timedelta(hours=24)) == request  # the first one wins
    assert await store.find_request("project:4211", "job-1") == request
    assert await store.find_request("admin:ops", "job-1") is None  # keys are per caller
    now.advance(hours=24)
    assert await store.find_request("project:4211", "job-1") is None
    assert await store.remember_request(other, timedelta(hours=24)) == other


# ── housekeeping and backups ─────────────────────────────────────────────────


async def test_housekeeping_deletes_exactly_the_expired_rows(store: SqliteStateStore, now: Now) -> None:
    from ai_review.application.retention import RetentionPolicy, cutoffs

    start = now.value
    old_id = await started(store, mr=OTHER_MR)  # a review that finished 100 days ago
    await store.save_step(
        old_id,
        StepRecord(
            step="triage", part_no=0, attempt_no=1, status=StepStatus.SUCCEEDED, input_digest="s", output={}
        ),
    )
    await store.finish_attempt(old_id, ReviewOutcome(attempt=AttemptOutcome.SUCCEEDED, findings=[finding()]))
    old_usage = UsageRecord(**{**usage(old_id, 1).__dict__, "usage_day": "2026-08-01"})
    await store.record_usage(old_usage)
    await store.record_usage(UsageRecord(**{**usage(old_id, 2).__dict__, "usage_day": "2026-08-01"}))
    await store.remember_event(GitLabEvent(event_uuid="old", event_kind="note", outcome=EventOutcome.IGNORED))
    old_question = await store.create_question(
        NewQuestion(mr=MR, discussion_id="d", note_id=1, asked_by="dev")
    )
    await store.start_next_question(2)
    await store.finish_question(old_question.id, 5, None)
    now.value = start + timedelta(days=100)
    fresh_id = await started(store)  # still running: never deleted
    await store.save_step(
        fresh_id,
        StepRecord(
            step="triage", part_no=0, attempt_no=1, status=StepStatus.SUCCEEDED, input_digest="s", output={}
        ),
    )
    await store.record_usage(
        UsageRecord(**{**usage(fresh_id, 1).__dict__, "usage_day": budget_day(now.value, "00:00Z")})
    )
    await store.remember_event(GitLabEvent(event_uuid="new", event_kind="note", outcome=EventOutcome.IGNORED))
    policy = RetentionPolicy(review_details_days=90, review_records_days=400, backups_kept=2)
    report = await store.housekeep(cutoffs(now.value, policy))
    deleted = {table: n for table, n in report.deleted.items() if n}
    assert deleted == {
        "llm_usage": 2,
        "review_steps": 1,
        "review_findings": 1,
        "questions": 1,
        "gitlab_events": 1,
    }
    assert report.folded_usage_rows == 1
    assert [s.step for s in await store.load_steps(fresh_id)] == ["triage"]
    assert await store.get_review(old_id) is not None  # records outlive their details

    def daily() -> list[tuple[str, int, int]]:
        return [
            (r[0], r[1], r[2])
            for r in store._db.execute("SELECT usage_day, calls, input_tokens FROM usage_daily")
        ]

    assert await store._run(daily) == [("2026-08-01", 2, 200)]
    now.value = start + timedelta(days=401)
    late = await store.housekeep(cutoffs(now.value, policy))
    assert late.deleted["reviews"] == 1 and late.deleted["review_attempts"] == 1
    assert await store.get_review(old_id) is None
    assert await store.get_review(fresh_id) is not None  # active reviews are never deleted


async def test_housekeeping_folds_into_existing_daily_totals(store: SqliteStateStore, now: Now) -> None:
    from ai_review.application.retention import RetentionPolicy, cutoffs

    policy = RetentionPolicy(review_details_days=90, review_records_days=400, backups_kept=0)
    day = {"usage_day": "2026-08-01"}
    await store.record_usage(UsageRecord(**{**usage("rev_a", 1).__dict__, **day}))
    await store.housekeep(cutoffs(now.value, policy))
    await store.record_usage(UsageRecord(**{**usage("rev_a", 2).__dict__, **day}))  # recorded late
    await store.housekeep(cutoffs(now.value, policy))

    def daily() -> list[tuple[int, int]]:
        return [(r[0], r[1]) for r in store._db.execute("SELECT calls, input_tokens FROM usage_daily")]

    assert await store._run(daily) == [(2, 200)]


async def test_old_gate_records_go_and_waiting_checks_stay(store: SqliteStateStore, now: Now) -> None:
    from ai_review.application.retention import RetentionPolicy, cutoffs

    done = await store.create_gate_check(
        gate_check(job=1),
        lambda _: GateDecided(decision=GateDecision.NOT_NEEDED, outcome=GateOutcome.PASS),
    )
    pending = GitLabEvent(
        event_uuid="pending", event_kind="note", outcome=EventOutcome.PENDING, mr=MR, discussion_id="d",
        note_id=1,
    )  # fmt: skip
    await store.remember_event(pending)
    now.advance(days=401)
    waiting = await store.create_gate_check(gate_check(NEWER, job=2), review_now)
    report = await store.housekeep(cutoffs(now.value, RetentionPolicy(90, 400, 0)))
    assert report.deleted["gate_checks"] == 1 and report.deleted["gitlab_events"] == 0
    assert [e.event_uuid for e in await store.pending_events(5)] == ["pending"]  # kept until handled
    assert await store.get_gate_check(done.id) is None
    assert await store.get_gate_check(waiting.id) is not None


async def test_backups_are_rotated(store: SqliteStateStore, tmp_path: Path) -> None:
    (tmp_path / "backups").mkdir()
    (tmp_path / "backups" / "ai-review-before-v2-1.db").write_bytes(b"")  # not a daily copy
    for day in ("2026-11-12", "2026-11-13", "2026-11-14"):
        path = await store.backup(day, keep=2)
        assert path is not None and path.endswith(f"ai-review-{day}.db")
    names = sorted(p.name for p in (tmp_path / "backups").iterdir())
    assert names == ["ai-review-2026-11-13.db", "ai-review-2026-11-14.db", "ai-review-before-v2-1.db"]
    again = await store.backup("2026-11-14", keep=2)  # a second run the same day replaces the copy
    assert again is not None
    copy = sqlite3.connect(again)
    assert copy.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert copy.execute("SELECT COUNT(*) FROM config_revisions").fetchone()[0] == 1
    copy.close()
    assert await store.backup("2026-11-15", keep=0) is None


async def test_queues_keep_arrival_order_within_one_millisecond(store: SqliteStateStore) -> None:
    # the clock does not move: every row gets the same created_at, so only the ids can keep the order
    ids = [
        (await store.create_question(NewQuestion(mr=MR, discussion_id="d", note_id=n, asked_by="dev"))).id
        for n in range(50)
    ]
    assert ids == sorted(ids)
    reviews = [(await store.create_review(new_review(mr=MrRef(4211, n)))).id for n in range(50)]
    assert reviews == sorted(reviews)
    first = await store.start_next_attempt(5, DAY, None)
    assert first is not None and first.review.id == reviews[0]


async def test_a_store_that_was_never_opened_says_so(tmp_path: Path) -> None:
    store = SqliteStateStore(tmp_path / "x.db")
    with pytest.raises(StateStoreError, match="the database is not open"):
        await store.get_gate_check("gc_x")
    await store.close()


async def test_a_review_for_an_unknown_configuration_revision_is_refused(store: SqliteStateStore) -> None:
    with pytest.raises(StateStoreError, match="review not created: FOREIGN KEY constraint failed"):
        await store.create_review(new_review(config_revision=99))


async def test_findings_of_a_review_are_saved_as_they_progress(store: SqliteStateStore) -> None:
    review_id = await started(store)
    await store.save_findings(review_id, [finding(state=CandidateState.CANDIDATE)])
    await store.save_findings(review_id, [finding(state=CandidateState.CONFIRMED)])
    assert [f.state for f in await store.review_findings(review_id)] == [CandidateState.CONFIRMED]


async def test_finishing_a_check_without_a_gate_change(store: SqliteStateStore) -> None:
    check = await store.create_gate_check(gate_check(), review_now)
    await store.finish_gate_check(check.id, GateOutcome.ERROR, {"kind": "still_running"})
    finished = await store.get_gate_check(check.id)
    assert finished is not None and finished.failure == {"kind": "still_running"}


async def test_reviews_are_listed_newest_first_page_by_page(store: SqliteStateStore, now: Now) -> None:
    ids = []
    for n in range(5):
        now.advance(seconds=1)
        review = await store.create_review(new_review(mr=MrRef(4211, 100 + n)))
        ids.append(review.id)
    other = await store.create_review(new_review(mr=MrRef(99, 1)))
    first = await store.list_reviews(project_id=4211, limit=2)
    second = await store.list_reviews(project_id=4211, limit=2, before=first[-1].id)
    third = await store.list_reviews(project_id=4211, limit=2, before=second[-1].id)
    assert [r.id for r in first + second + third] == ids[::-1]  # all exactly once, newest first
    assert await store.list_reviews(project_id=4211, before=third[-1].id) == []
    assert [r.id for r in await store.list_reviews(mr_iid=1)] == [other.id]
    assert len(await store.list_reviews(status=ReviewStatus.QUEUED, limit=100)) == 6
    assert await store.list_reviews(status=ReviewStatus.RUNNING) == []


async def test_the_usage_of_one_job_counts_every_attempt(store: SqliteStateStore) -> None:
    await store.record_usage(usage("rev_a", 1))
    await store.record_usage(usage("rev_a", 1, attempt_no=2, tokens=50, out=5))
    await store.record_usage(usage("rev_b", 1))
    totals = await store.usage_of_job(JobKind.REVIEW, "rev_a")
    assert (totals.calls, totals.input_tokens, totals.output_tokens) == (2, 150, 15)
    assert (await store.usage_of_job(JobKind.QUESTION, "rev_a")).calls == 0


async def test_a_check_that_ends_at_once_keeps_its_message(store: SqliteStateStore) -> None:
    skip = GateDecided(decision=GateDecision.SKIPPED, outcome=GateOutcome.PASS, message_id="gate.skipped")
    check = await store.create_gate_check(gate_check(), lambda _: skip)
    assert check.message_id == "gate.skipped"
    old = await store.create_gate_check(gate_check(job=2), review_now)
    await store.create_gate_check(gate_check(NEWER, job=3), review_now)
    superseded = await store.get_gate_check(old.id)
    assert superseded is not None and superseded.message_id == "gate.superseded"


# ── migration 2: the redesigned engine's step names (plan R2) ────────────────


async def test_migration_2_keeps_saved_steps_and_accepts_the_new_step_names(tmp_path: Path) -> None:
    """A version-1 database with a review interrupted in batch review: its saved steps survive (the previous
    engine resumes them until plan R6), and the redesigned engine's step names can be saved."""
    path = tmp_path / "ai-review.db"
    async with SqliteStateStore(path, migrations=MIGRATIONS[:1]) as old:
        await old.add_config_revision(NewConfigRevision(content_sha256="0" * 64, submitted_by="seed"))
        await old.activate_config_revision(1)
        review = await old.create_review(new_review())
        await old.save_step(
            review.id,
            StepRecord(step="batch_review", part_no=2, attempt_no=1, status=StepStatus.SUCCEEDED,
                       input_digest="d", output={"n": 1}),
        )  # fmt: skip
    async with SqliteStateStore(path, migrations=MIGRATIONS[:2]) as store:
        (kept,) = await store.load_steps(review.id)
        assert (kept.step, kept.part_no, kept.output) == ("batch_review", 2, {"n": 1})
        for name in ("filter", "triage", "context", "review", "investigate"):
            await store.save_step(
                review.id,
                StepRecord(step=name, part_no=0, attempt_no=1, status=StepStatus.SUCCEEDED, input_digest="d",
                           output={}),
            )  # fmt: skip
        assert {s.step for s in await store.load_steps(review.id)} >= {
            "triage",
            "investigate",
            "batch_review",
        }
        assert await store.integrity_check() == []
    db = sqlite3.connect(path)
    assert db.execute("PRAGMA user_version").fetchone()[0] == 2
    with pytest.raises(sqlite3.IntegrityError):
        db.execute(
            "INSERT INTO review_steps (review_id, step, attempt_no, status, input_digest, started_at) "
            "VALUES (?, 'guess', 1, 'running', 'd', 'x')",
            (review.id,),
        )
    db.close()


# ── migration 3: the previous engine's step names removed (plan R6) ──────────


async def test_migration_3_drops_the_previous_engines_saved_steps_and_names(tmp_path: Path) -> None:
    """A review saved by the previous engine cannot be resumed by the new one: its steps of the old names are
    deleted (the review runs again from the start); prepare, verify and publish rows are kept."""
    path = tmp_path / "ai-review.db"
    async with SqliteStateStore(path, migrations=MIGRATIONS[:2]) as old:
        await old.add_config_revision(NewConfigRevision(content_sha256="0" * 64, submitted_by="seed"))
        await old.activate_config_revision(1)
        review = await old.create_review(new_review())
        for name in ("scope", "batch_review", "verify", "triage"):
            await old.save_step(
                review.id,
                StepRecord(step=name, part_no=0, attempt_no=1, status=StepStatus.SUCCEEDED, input_digest="d",
                           output={}),
            )  # fmt: skip
    async with SqliteStateStore(path) as store:
        assert sorted(s.step for s in await store.load_steps(review.id)) == ["triage", "verify"]
        assert await store.integrity_check() == []
    db = sqlite3.connect(path)
    assert db.execute("PRAGMA user_version").fetchone()[0] == 3
    for name in ("scope", "plan", "batch_review", "cross_component", "summarise"):
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(
                "INSERT INTO review_steps (review_id, step, attempt_no, status, input_digest, started_at) "
                "VALUES (?, ?, 1, 'running', 'd', 'x')",
                (review.id, name),
            )
    db.close()
