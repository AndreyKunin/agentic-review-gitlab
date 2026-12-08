"""Tier 2 SQLite state store (design §4.8).

One file on the service's volume, written only by the supervisor. Each public method is one transaction of
design §4.8, *Key transactions*; those that check and then write (queue, budget, gate checks) start with
``BEGIN IMMEDIATE``, which takes the write lock first, so two writers can never interleave between the
check and the write — not even two connections to the same file.

The connection lives in one worker thread of its own; the async methods hand their transaction to it, so
the event loop never blocks on the disk. Timestamps come from the injected ``now`` (RFC 3339 UTC with
milliseconds) and ids are prefixed ULIDs, which sort by creation time.
"""

import asyncio
import inspect
import json
import os
import re
import secrets
import sqlite3
from collections.abc import Callable, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, TypeVar

from ai_review.adapters.state.migrations import MIGRATIONS, Migration, split_statements
from ai_review.domain.findings import Severity
from ai_review.domain.review_state import GateDecision, GateOutcome
from ai_review.ports.gitlab import MrRef, PipelineRef
from ai_review.ports.state import (
    AttemptOutcome,
    AttemptRecord,
    CandidateState,
    ConfigRevision,
    ConfigStatus,
    DatabaseVersionError,
    EventOutcome,
    FinishedAttempt,
    GateCheckRecord,
    GateDecided,
    GateDecider,
    GateInputs,
    GateResult,
    GitLabEvent,
    HousekeepingCutoffs,
    HousekeepingReport,
    IdempotentRequest,
    JobKind,
    JobRef,
    JsonObject,
    NewConfigRevision,
    NewGateCheck,
    NewQuestion,
    NewReview,
    QuestionRecord,
    QuestionStatus,
    ReportCheck,
    ReportFacts,
    ReportFinding,
    ReportReview,
    ReviewFinding,
    ReviewKind,
    ReviewOutcome,
    ReviewRecord,
    ReviewStatus,
    StateStoreError,
    StepRecord,
    StepStatus,
    TokenAmounts,
    Trigger,
    UsageRecord,
    UsageTotals,
    reset_text,
)

T = TypeVar("T")

CONNECTION_PRAGMAS = (
    "PRAGMA journal_mode = WAL",  # readers never block the writer
    "PRAGMA foreign_keys = ON",
    "PRAGMA busy_timeout = 5000",  # ms
    "PRAGMA synchronous = NORMAL",  # durable at each checkpoint; safe with WAL
)
BACKUP_NAME = re.compile(r"^ai-review-(\d{4}-\d{2}-\d{2})\.db$")
_CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"


def utc_now() -> datetime:
    return datetime.now(UTC)


def timestamp(moment: datetime) -> str:
    """RFC 3339 UTC with milliseconds: ``2026-11-14T10:22:31.123Z``."""
    moment = moment.astimezone(UTC)
    return moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z"


def _failure_kind(failure_json: str | None) -> str | None:
    if not failure_json:
        return None
    kind = json.loads(failure_json).get("kind")
    return str(kind) if kind else None


def parse_timestamp(text: str | None) -> datetime | None:
    if text is None:
        return None
    return datetime.strptime(text, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=UTC)


def new_ulid(moment: datetime, after: int = 0) -> tuple[str, int]:
    """A ULID: 48 bits of milliseconds since 1970, then 80 random bits, in Crockford base 32.

    Monotonic: an id is always greater than ``after`` (the previous id's value) — within one millisecond the
    previous value plus one — so ids keep arrival order even when the clock does not move. Returns the id
    and its value.
    """
    value = (int(moment.timestamp() * 1000) << 80) | secrets.randbits(80)
    if value <= after:
        value = after + 1
    return "".join(_CROCKFORD[(value >> shift) & 31] for shift in range(125, -1, -5)), value


def _json(value: Any) -> str | None:
    return None if value is None else json.dumps(value, ensure_ascii=False, sort_keys=True)


def _load(text: str | None) -> Any:
    return None if text is None else json.loads(text)


class SqliteStateStore:
    """``StateStore`` on one SQLite file (design §4.5, §4.8)."""

    def __init__(
        self,
        path: Path,
        *,
        now: Callable[[], datetime] = utc_now,
        backup_dir: Path | None = None,
        migrations: Sequence[Migration] = MIGRATIONS,
    ) -> None:
        self.path = path
        self.backup_dir = backup_dir or path.parent / "backups"
        self._now = now
        self._migrations = tuple(migrations)
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="ai-review-db")
        self._connection: sqlite3.Connection | None = None
        self._last_ulid = 0  # ids of this store are monotonic (new_ulid)

    # ── lifecycle ────────────────────────────────────────────────────────────

    async def open(self) -> SqliteStateStore:
        """Connect, apply pending migrations (after a backup copy), and return the store."""
        await self._run(self._open)
        return self

    async def close(self) -> None:
        if self._connection is not None:
            await self._run(self._close)
        self._executor.shutdown(wait=True)

    async def __aenter__(self) -> SqliteStateStore:
        return await self.open()

    async def __aexit__(self, *_: object) -> None:
        await self.close()

    async def _run(self, function: Callable[..., T], *args: Any) -> T:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._executor, function, *args)

    def _open(self) -> None:
        existed = self.path.exists() and self.path.stat().st_size > 0
        self.path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(self.path, isolation_level=None, check_same_thread=True)
        connection.row_factory = sqlite3.Row
        for pragma in CONNECTION_PRAGMAS:
            connection.execute(pragma)
        self._connection = connection
        version = connection.execute("PRAGMA user_version").fetchone()[0]
        latest = self._migrations[-1].version if self._migrations else 0
        if version > latest:
            self._close()
            raise DatabaseVersionError(
                f"the database {self.path.name} has version {version}, newer than this ai-review "
                f"understands ({latest}); use a newer image or restore a backup"
            )
        pending = [m for m in self._migrations if m.version > version]
        if not pending:
            return
        if existed:
            self._backup_to(self.backup_dir / f"ai-review-before-v{pending[-1].version}-{version}.db")
        try:
            connection.execute("BEGIN IMMEDIATE")
            for migration in pending:
                for statement in split_statements(migration.sql):
                    connection.execute(statement)
            connection.execute(f"PRAGMA user_version = {pending[-1].version}")
            connection.execute("COMMIT")
        except sqlite3.Error as error:
            connection.execute("ROLLBACK")
            self._close()
            raise DatabaseVersionError(
                f"migrating the database from version {version} failed and was rolled back: {error}"
            ) from error

    def _close(self) -> None:
        if self._connection is not None:
            self._connection.close()
            self._connection = None

    def _backup_to(self, target: Path) -> None:
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists():
            target.unlink()
        self._db.execute("VACUUM INTO ?", (str(target),))

    @property
    def _db(self) -> sqlite3.Connection:
        if self._connection is None:
            raise StateStoreError("the database is not open")
        return self._connection

    @contextmanager
    def _transaction(self, immediate: bool = False) -> Iterator[sqlite3.Connection]:
        db = self._db
        db.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")
        try:
            yield db
        except BaseException:
            db.execute("ROLLBACK")
            raise
        db.execute("COMMIT")

    def _stamp(self) -> str:
        return timestamp(self._now())

    def _id(self, prefix: str) -> str:
        ulid, self._last_ulid = new_ulid(self._now(), self._last_ulid)
        return f"{prefix}_{ulid}"

    # ── reviews, attempts, steps ─────────────────────────────────────────────

    async def create_review(self, review: NewReview) -> ReviewRecord:
        """A queued review; if the MR already has an active one, that one (``created=False``)."""
        return await self._run(self._create_review_tx, review)

    def _create_review_tx(self, review: NewReview) -> ReviewRecord:
        with self._transaction(immediate=True) as db:
            return self._create_review(db, review)

    def _create_review(self, db: sqlite3.Connection, review: NewReview) -> ReviewRecord:
        now = self._stamp()
        review_id = self._id("rev")
        try:
            db.execute(
                "INSERT INTO reviews (id, project_id, project_path, mr_iid, head_sha, base_sha, start_sha, "
                "range_from_sha, pipeline_project_id, pipeline_id, kind, requested_by, adapter, model, "
                "config_revision, effective_config_json, status, next_trigger, next_requested_by, "
                "created_at, "
                "updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'queued', ?, ?, ?, ?)",
                (
                    review_id, review.mr.project_id, review.project_path, review.mr.mr_iid, review.head_sha,
                    review.base_sha, review.start_sha, review.range_from_sha,
                    review.pipeline.project_id if review.pipeline else None,
                    review.pipeline.pipeline_id if review.pipeline else None, review.kind.value,
                    review.requested_by, review.adapter, review.model, review.config_revision,
                    _json(review.effective_config), review.trigger.value, review.requested_by, now, now,
                ),
            )  # fmt: skip
        except sqlite3.IntegrityError as error:
            active = self._active_review(db, review.mr)
            if active is None:
                raise StateStoreError(f"review not created: {error}") from error
            return _replace_created(active, False)
        found = self._review(db, review_id)
        assert found is not None
        return found

    async def get_review(self, review_id: str) -> ReviewRecord | None:
        return await self._run(lambda: self._review(self._db, review_id))

    async def latest_review(self, mr: MrRef) -> ReviewRecord | None:
        def read() -> ReviewRecord | None:
            row = self._db.execute(
                "SELECT * FROM reviews WHERE project_id = ? AND mr_iid = ? ORDER BY created_at DESC, id DESC "
                "LIMIT 1",
                (mr.project_id, mr.mr_iid),
            ).fetchone()
            return None if row is None else _review_record(row)

        return await self._run(read)

    async def list_reviews(
        self,
        *,
        project_id: int | None = None,
        mr_iid: int | None = None,
        status: ReviewStatus | None = None,
        before: str | None = None,
        limit: int = 20,
    ) -> list[ReviewRecord]:
        """Newest first (ids sort by creation time); ``before`` is the cursor: the previous page's last id."""
        clauses: list[str] = []
        values: list[object] = []
        for column, value in (("project_id", project_id), ("mr_iid", mr_iid)):
            if value is not None:
                clauses.append(f"{column} = ?")
                values.append(value)
        if status is not None:
            clauses.append("status = ?")
            values.append(status.value)
        if before is not None:
            clauses.append("id < ?")
            values.append(before)
        where = f"WHERE {' AND '.join(clauses)} " if clauses else ""

        def read() -> list[ReviewRecord]:
            rows = self._db.execute(
                f"SELECT * FROM reviews {where}ORDER BY id DESC LIMIT ?", (*values, limit)
            ).fetchall()
            return [_review_record(row) for row in rows]

        return await self._run(read)

    def _review(self, db: sqlite3.Connection, review_id: str) -> ReviewRecord | None:
        row = db.execute("SELECT * FROM reviews WHERE id = ?", (review_id,)).fetchone()
        return None if row is None else _review_record(row)

    def _active_review(self, db: sqlite3.Connection, mr: MrRef) -> ReviewRecord | None:
        row = db.execute(
            "SELECT * FROM reviews WHERE project_id = ? AND mr_iid = ? AND status IN ('queued', 'running')",
            (mr.project_id, mr.mr_iid),
        ).fetchone()
        return None if row is None else _review_record(row)

    async def requeue_review(self, review_id: str, trigger: Trigger, requested_by: str) -> ReviewRecord:
        """Retry a finished review that failed or was partial: queued again, resuming from its saved steps."""

        def tx() -> ReviewRecord:
            with self._transaction(immediate=True) as db:
                review = self._review(db, review_id)
                if review is None:
                    raise StateStoreError(f"no review {review_id}")
                if review.status not in (ReviewStatus.FAILED, ReviewStatus.PARTIAL):
                    raise StateStoreError(f"review {review_id} is {review.status.value}; only a failed or "
                                          "partial review can be retried")  # fmt: skip
                try:
                    db.execute(
                        "UPDATE reviews SET status = 'queued', next_trigger = ?, next_requested_by = ?, "
                        "cancel_requested = 0, finished_at = NULL, updated_at = ? WHERE id = ?",
                        (trigger.value, requested_by, self._stamp(), review_id),
                    )
                except sqlite3.IntegrityError as error:
                    raise StateStoreError(
                        f"the MR already has an active review; {review_id} not retried"
                    ) from error
                found = self._review(db, review_id)
                assert found is not None
                return found

        return await self._run(tx)

    async def request_cancel(self, review_id: str) -> None:
        """Ask a running review to stop at its next step boundary (a newer commit superseded it)."""

        def tx() -> None:
            with self._transaction() as db:
                db.execute(
                    "UPDATE reviews SET cancel_requested = 1, updated_at = ? WHERE id = ? "
                    "AND status IN ('queued', 'running')",
                    (self._stamp(), review_id),
                )

        await self._run(tx)

    async def start_next_attempt(
        self, max_running: int, usage_day: str, daily_limit: TokenAmounts | None, resets_at: str = "00:00Z"
    ) -> AttemptRecord | None:
        """The oldest queued review → running, with a new attempt; None if none is queued or enough run.

        When the day's budget is already used up the attempt is not started: it is recorded as failed, the
        review fails with ``daily_budget`` and the gate checks waiting for it end with outcome ``error``.
        """
        return await self._run(self._start_next_attempt, max_running, usage_day, daily_limit, resets_at)

    def _start_next_attempt(
        self, max_running: int, usage_day: str, daily_limit: TokenAmounts | None, resets_at: str
    ) -> AttemptRecord | None:
        with self._transaction(immediate=True) as db:
            running = db.execute("SELECT COUNT(*) FROM reviews WHERE status = 'running'").fetchone()[0]
            if running >= max_running:
                return None
            row = db.execute(
                "SELECT * FROM reviews WHERE status = 'queued' ORDER BY created_at, id LIMIT 1"
            ).fetchone()
            if row is None:
                return None
            review = _review_record(row)
            now = self._stamp()
            attempt_no = review.attempt_count + 1
            trigger = Trigger(row["next_trigger"] or Trigger.ADMIN.value)
            requested_by = row["next_requested_by"] or review.requested_by
            exhausted = daily_limit is not None and self._day_used_up(db, usage_day, daily_limit)
            db.execute(
                "INSERT INTO review_attempts (review_id, attempt_no, trigger, requested_by, started_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (review.id, attempt_no, trigger.value, requested_by, now),
            )
            db.execute(
                "UPDATE reviews SET status = 'running', attempt_count = ?, next_trigger = NULL, "
                "next_requested_by = NULL, updated_at = ? WHERE id = ?",
                (attempt_no, now, review.id),
            )
            if exhausted:
                failure = {"kind": "daily_budget", "detail": reset_text(resets_at)}
                self._finish(db, review.id, attempt_no, ReviewOutcome(
                    attempt=AttemptOutcome.FAILED, verdict="error", failure=failure,
                    gate=GateResult(outcome=GateOutcome.ERROR, failure=failure),
                ))  # fmt: skip
            found = self._review(db, review.id)
            assert found is not None
            return AttemptRecord(
                review=found,
                attempt_no=attempt_no,
                trigger=trigger,
                requested_by=requested_by,
                started_at=parse_timestamp(now) or self._now(),
                budget_exhausted=exhausted,
            )

    def _day_used_up(self, db: sqlite3.Connection, usage_day: str, limit: TokenAmounts) -> bool:
        used = self._usage(db, usage_day)
        reserved = self._open_reservations(db)
        return (
            used.input_tokens + reserved.input_tokens >= limit.input_tokens
            or used.output_tokens + reserved.output_tokens >= limit.output_tokens
        )

    async def requeue_interrupted(self) -> list[str]:
        """At start-up: attempts left running by a stopped service are interrupted and their reviews
        queued."""

        def tx() -> list[str]:
            with self._transaction(immediate=True) as db:
                now = self._stamp()
                rows = db.execute("SELECT id, attempt_count FROM reviews WHERE status = 'running'").fetchall()
                for row in rows:
                    db.execute(
                        "UPDATE review_attempts SET outcome = 'interrupted', finished_at = ? "
                        "WHERE review_id = ? AND attempt_no = ? AND finished_at IS NULL",
                        (now, row["id"], row["attempt_count"]),
                    )
                    db.execute(
                        "DELETE FROM budget_reservations WHERE job_kind = 'review' AND job_id = ?",
                        (row["id"],),
                    )
                    db.execute(
                        "UPDATE reviews SET status = 'queued', next_trigger = 'restart', "
                        "next_requested_by = 'restart', updated_at = ? WHERE id = ?",
                        (now, row["id"]),
                    )
                db.execute("UPDATE questions SET status = 'queued' WHERE status = 'running'")
                return [row["id"] for row in rows]

        return await self._run(tx)

    async def save_step(self, review_id: str, step: StepRecord) -> None:
        """Upsert a step's (or part's) output and touch the review, in one transaction."""

        def tx() -> None:
            with self._transaction() as db:
                now = self._stamp()
                db.execute(
                    "INSERT INTO review_steps (review_id, step, part_no, attempt_no, status, input_digest, "
                    "output_json, error_json, started_at, finished_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT (review_id, step, part_no) DO UPDATE SET attempt_no = excluded.attempt_no, "
                    "status = excluded.status, input_digest = excluded.input_digest, "
                    "output_json = excluded.output_json, error_json = excluded.error_json, "
                    "started_at = excluded.started_at, finished_at = excluded.finished_at",
                    (
                        review_id, step.step, step.part_no, step.attempt_no, step.status.value,
                        step.input_digest,
                        _json(step.output), _json(step.error),
                        timestamp(step.started_at) if step.started_at else now,
                        timestamp(step.finished_at) if step.finished_at
                        else (now if step.status is not StepStatus.RUNNING else None),
                    ),
                )  # fmt: skip
                db.execute("UPDATE reviews SET updated_at = ? WHERE id = ?", (now, review_id))

        await self._run(tx)

    async def load_steps(self, review_id: str) -> list[StepRecord]:
        def read() -> list[StepRecord]:
            rows = self._db.execute(
                "SELECT * FROM review_steps WHERE review_id = ? ORDER BY started_at, step, part_no",
                (review_id,),
            ).fetchall()
            return [
                StepRecord(
                    step=row["step"],
                    part_no=row["part_no"],
                    attempt_no=row["attempt_no"],
                    status=StepStatus(row["status"]),
                    input_digest=row["input_digest"],
                    output=_load(row["output_json"]),
                    error=_load(row["error_json"]),
                    started_at=parse_timestamp(row["started_at"]),
                    finished_at=parse_timestamp(row["finished_at"]),
                )
                for row in rows
            ]

        return await self._run(read)

    async def save_findings(self, review_id: str, findings: Sequence[ReviewFinding]) -> None:
        def tx() -> None:
            with self._transaction() as db:
                self._save_findings(db, review_id, findings)

        await self._run(tx)

    def _save_findings(
        self, db: sqlite3.Connection, review_id: str, findings: Sequence[ReviewFinding]
    ) -> None:
        for f in findings:
            db.execute(
                "INSERT INTO review_findings (review_id, finding_id, severity, category, component, "
                "file_path, "
                "line, title, state, rejected_reason, discussion_id, body_json) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (review_id, finding_id) DO UPDATE "
                "SET "
                "severity = excluded.severity, category = excluded.category, component = excluded.component, "
                "file_path = excluded.file_path, line = excluded.line, title = excluded.title, "
                "state = excluded.state, rejected_reason = excluded.rejected_reason, "
                "discussion_id = excluded.discussion_id, body_json = excluded.body_json",
                (
                    review_id, f.finding_id, f.severity.value, f.category, f.component, f.file_path, f.line,
                    f.title, f.state.value, f.rejected_reason, f.discussion_id, _json(f.body),
                ),
            )  # fmt: skip

    async def review_findings(self, review_id: str) -> list[ReviewFinding]:
        def read() -> list[ReviewFinding]:
            rows = self._db.execute(
                "SELECT * FROM review_findings WHERE review_id = ? ORDER BY finding_id", (review_id,)
            ).fetchall()
            return [
                ReviewFinding(
                    finding_id=r["finding_id"], severity=Severity(r["severity"]), category=r["category"],
                    component=r["component"], file_path=r["file_path"], line=r["line"], title=r["title"],
                    state=CandidateState(r["state"]), body=_load(r["body_json"]),
                    rejected_reason=r["rejected_reason"], discussion_id=r["discussion_id"],
                )
                for r in rows
            ]  # fmt: skip

        return await self._run(read)

    async def finish_attempt(self, review_id: str, outcome: ReviewOutcome) -> FinishedAttempt:
        """End the running attempt: review status and result, findings, budget released, conversation
        (if its version still matches), and the gate checks that wait for this review."""

        def tx() -> FinishedAttempt:
            with self._transaction(immediate=True) as db:
                review = self._review(db, review_id)
                if review is None or review.status is not ReviewStatus.RUNNING:
                    state = "missing" if review is None else review.status.value
                    raise StateStoreError(f"review {review_id} is {state}, not running")
                return self._finish(db, review_id, review.attempt_count, outcome)

        return await self._run(tx)

    def _finish(
        self, db: sqlite3.Connection, review_id: str, attempt_no: int, outcome: ReviewOutcome
    ) -> FinishedAttempt:
        if outcome.attempt is AttemptOutcome.INTERRUPTED:
            raise StateStoreError("an interrupted attempt is requeued with requeue_interrupted()")
        now = self._stamp()
        db.execute(
            "UPDATE review_attempts SET outcome = ?, failure_json = ?, finished_at = ? "
            "WHERE review_id = ? AND attempt_no = ?",
            (outcome.attempt.value, _json(outcome.failure), now, review_id, attempt_no),
        )
        db.execute(
            "UPDATE reviews SET status = ?, verdict = ?, failure_json = ?, result_json = ?, finished_at = ?, "
            "updated_at = ? WHERE id = ?",
            (
                ReviewStatus(outcome.attempt.value).value, outcome.verdict, _json(outcome.failure),
                _json(outcome.result), now, now, review_id,
            ),
        )  # fmt: skip
        self._save_findings(db, review_id, outcome.findings)
        review = self._review(db, review_id)
        assert review is not None
        db.execute("DELETE FROM budget_reservations WHERE job_kind = 'review' AND job_id = ?", (review_id,))
        finished: list[str] = []
        if outcome.gate is not None:
            checks = db.execute(
                "SELECT id, head_sha FROM gate_checks WHERE review_id = ? AND status = 'waiting' "
                "ORDER BY created_at, id",
                (review_id,),
            ).fetchall()
            for check in checks:
                self._finish_check(db, check["id"], outcome.gate.outcome, outcome.gate.failure)
                finished.append(check["id"])
        return FinishedAttempt(gate_checks=tuple(finished))

    # ── questions and conversations ──────────────────────────────────────────

    async def create_question(self, question: NewQuestion) -> QuestionRecord:
        """A queued question; a comment that already asked returns its question (``created=False``)."""

        def tx() -> QuestionRecord:
            with self._transaction(immediate=True) as db:
                existing = db.execute(
                    "SELECT * FROM questions WHERE note_id = ?", (question.note_id,)
                ).fetchone()
                if existing is not None:
                    return _question_record(existing, created=False)
                question_id = self._id("q")
                db.execute(
                    "INSERT INTO questions (id, project_id, mr_iid, discussion_id, note_id, asked_by, "
                    "status, "
                    "created_at) VALUES (?, ?, ?, ?, ?, ?, 'queued', ?)",
                    (question_id, question.mr.project_id, question.mr.mr_iid, question.discussion_id,
                     question.note_id, question.asked_by, self._stamp()),
                )  # fmt: skip
                row = db.execute("SELECT * FROM questions WHERE id = ?", (question_id,)).fetchone()
                return _question_record(row)

        return await self._run(tx)

    async def start_next_question(self, max_running: int) -> QuestionRecord | None:
        def tx() -> QuestionRecord | None:
            with self._transaction(immediate=True) as db:
                running = db.execute("SELECT COUNT(*) FROM questions WHERE status = 'running'").fetchone()[0]
                if running >= max_running:
                    return None
                row = db.execute(
                    "SELECT * FROM questions WHERE status = 'queued' ORDER BY created_at, id LIMIT 1"
                ).fetchone()
                if row is None:
                    return None
                db.execute("UPDATE questions SET status = 'running' WHERE id = ?", (row["id"],))
                found = db.execute("SELECT * FROM questions WHERE id = ?", (row["id"],)).fetchone()
                return _question_record(found)

        return await self._run(tx)

    async def get_question(self, question_id: str) -> QuestionRecord | None:
        def read() -> QuestionRecord | None:
            row = self._db.execute("SELECT * FROM questions WHERE id = ?", (question_id,)).fetchone()
            return None if row is None else _question_record(row, created=False)

        return await self._run(read)

    async def requeue_question(self, question_id: str) -> None:
        """A running question back in the queue, where it keeps its place (GitLab could not be read)."""

        def tx() -> None:
            with self._transaction(immediate=True) as db:
                changed = db.execute(
                    "UPDATE questions SET status = 'queued' WHERE id = ? AND status = 'running'",
                    (question_id,),
                ).rowcount
                if not changed:
                    raise StateStoreError(f"question {question_id} is not running")

        await self._run(tx)

    async def finish_question(
        self, question_id: str, answer_note_id: int | None, failure: JsonObject | None
    ) -> None:
        def tx() -> None:
            with self._transaction() as db:
                status = QuestionStatus.FAILED if failure is not None else QuestionStatus.ANSWERED
                cursor = db.execute(
                    "UPDATE questions SET status = ?, answer_note_id = ?, failure_json = ?, finished_at = ? "
                    "WHERE id = ? AND status = 'running'",
                    (status.value, answer_note_id, _json(failure), self._stamp(), question_id),
                )
                if cursor.rowcount != 1:
                    raise StateStoreError(f"question {question_id} is not running")

        await self._run(tx)

    # ── budget and usage ─────────────────────────────────────────────────────

    async def reserve_budget(
        self, job: JobRef, tokens: TokenAmounts, daily_limit: TokenAmounts, usage_day: str
    ) -> bool:
        """Hold ``tokens`` against the day if used + open reservations + this ≤ the limit (design §4.4).

        One reservation per attempt: reserving again for the same attempt replaces its amount. ``tokens``
        includes what the attempt already used (a review reserves after its scope call), which is already
        in the day's usage, so only the rest of the reservation is added to it.
        """

        def tx() -> bool:
            with self._transaction(immediate=True) as db:
                db.execute(
                    "DELETE FROM budget_reservations WHERE job_kind = ? AND job_id = ? AND attempt_no = ?",
                    (job.kind.value, job.job_id, job.attempt_no),
                )
                used = self._usage(db, usage_day)
                reserved = self._open_reservations(db)
                own = db.execute(
                    "SELECT COALESCE(SUM(input_tokens), 0), COALESCE(SUM(output_tokens), 0) FROM llm_usage "
                    "WHERE job_kind = ? AND job_id = ? AND attempt_no = ? AND usage_day = ?",
                    (job.kind.value, job.job_id, job.attempt_no, usage_day),
                ).fetchone()
                own_in, own_out = int(own[0]), int(own[1])
                fits = (
                    used.input_tokens + reserved.input_tokens + max(tokens.input_tokens - own_in, 0)
                    <= daily_limit.input_tokens
                    and used.output_tokens + reserved.output_tokens + max(tokens.output_tokens - own_out, 0)
                    <= daily_limit.output_tokens
                )
                if fits:
                    db.execute(
                        "INSERT INTO budget_reservations (job_kind, job_id, attempt_no, usage_day, "
                        "reserved_input_tokens, reserved_output_tokens, created_at) VALUES (?, ?, ?, ?, ?, "
                        "?, ?)",
                        (job.kind.value, job.job_id, job.attempt_no, usage_day, tokens.input_tokens,
                         tokens.output_tokens, self._stamp()),
                    )  # fmt: skip
                return fits

        return await self._run(tx)

    async def release_budget(self, job: JobRef) -> None:
        def tx() -> None:
            with self._transaction() as db:
                db.execute(
                    "DELETE FROM budget_reservations WHERE job_kind = ? AND job_id = ? AND attempt_no = ?",
                    (job.kind.value, job.job_id, job.attempt_no),
                )

        await self._run(tx)

    async def record_usage(self, usage: UsageRecord) -> bool:
        """Store one LLM call's tokens; False when the same call was already recorded (re-entrancy)."""

        def tx() -> bool:
            with self._transaction() as db:
                cursor = db.execute(
                    "INSERT OR IGNORE INTO llm_usage (job_kind, job_id, attempt_no, call_no, step, part_no, "
                    "provider, model, input_tokens, cached_input_tokens, output_tokens, latency_ms, "
                    "provider_request_id, usage_day, recorded_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, "
                    "?, ?, ?, ?)",
                    (
                        usage.job.kind.value, usage.job.job_id, usage.job.attempt_no, usage.call_no,
                        usage.step,
                        usage.part_no, usage.provider, usage.model, usage.input_tokens,
                        usage.cached_input_tokens,
                        usage.output_tokens, usage.latency_ms, usage.provider_request_id, usage.usage_day,
                        self._stamp(),
                    ),
                )  # fmt: skip
                return cursor.rowcount == 1

        return await self._run(tx)

    async def usage_today(self, usage_day: str) -> UsageTotals:
        def read() -> UsageTotals:
            with self._transaction() as db:
                used = self._usage(db, usage_day)
                return UsageTotals(
                    calls=used.calls,
                    input_tokens=used.input_tokens,
                    cached_input_tokens=used.cached_input_tokens,
                    output_tokens=used.output_tokens,
                    reserved=self._open_reservations(db),
                )

        return await self._run(read)

    async def usage_of_job(self, kind: JobKind, job_id: str) -> UsageTotals:
        """Every LLM call of one review or question, all attempts."""

        def read() -> UsageTotals:
            row = self._db.execute(
                "SELECT COUNT(*), COALESCE(SUM(input_tokens), 0), COALESCE(SUM(cached_input_tokens), 0), "
                "COALESCE(SUM(output_tokens), 0) FROM llm_usage WHERE job_kind = ? AND job_id = ?",
                (kind.value, job_id),
            ).fetchone()
            return UsageTotals(
                calls=row[0],
                input_tokens=row[1],
                cached_input_tokens=row[2],
                output_tokens=row[3],
                reserved=TokenAmounts(0, 0),
            )

        return await self._run(read)

    def _usage(self, db: sqlite3.Connection, usage_day: str) -> UsageTotals:
        row = db.execute(
            "SELECT COUNT(*), COALESCE(SUM(input_tokens), 0), COALESCE(SUM(cached_input_tokens), 0), "
            "COALESCE(SUM(output_tokens), 0) FROM llm_usage WHERE usage_day = ?",
            (usage_day,),
        ).fetchone()
        return UsageTotals(
            calls=row[0], input_tokens=row[1], cached_input_tokens=row[2], output_tokens=row[3],
            reserved=TokenAmounts(0, 0),
        )  # fmt: skip

    def _open_reservations(self, db: sqlite3.Connection) -> TokenAmounts:
        """What running attempts reserved and have not used yet (a reservation never counts below zero)."""
        row = db.execute(
            "SELECT COALESCE(SUM(MAX(r.reserved_input_tokens - COALESCE(u.input_tokens, 0), 0)), 0), "
            "COALESCE(SUM(MAX(r.reserved_output_tokens - COALESCE(u.output_tokens, 0), 0)), 0) "
            "FROM budget_reservations r LEFT JOIN ("
            "  SELECT job_kind, job_id, attempt_no, SUM(input_tokens) AS input_tokens, "
            "         SUM(output_tokens) AS output_tokens FROM llm_usage GROUP BY job_kind, job_id, "
            "attempt_no"
            ") u ON u.job_kind = r.job_kind AND u.job_id = r.job_id AND u.attempt_no = r.attempt_no"
        ).fetchone()
        return TokenAmounts(row[0], row[1])

    # ── gate and MR-level findings ───────────────────────────────────────────

    async def create_gate_check(self, check: NewGateCheck, decide: GateDecider) -> GateCheckRecord:
        """Insert the check as waiting; decide it at once unless the MR has an active review or an earlier
        waiting check (then it is decided when its turn comes, ``decide_waiting_check``). Waiting checks
        for other commits are superseded by this one, and a review running for them is asked to stop.

        ``decide`` runs inside this transaction, with the write lock held: it must keep the ``GateDecider``
        contract (ports/state.py) — pure, no I/O, no synchronisation or waiting."""
        _require_plain_function(decide)

        def tx() -> GateCheckRecord:
            with self._transaction(immediate=True) as db:
                now = self._stamp()
                mr = check.mr
                older = db.execute(
                    "SELECT id, review_id FROM gate_checks WHERE project_id = ? AND mr_iid = ? "
                    "AND status = 'waiting' AND head_sha <> ?",
                    (mr.project_id, mr.mr_iid, check.head_sha),
                ).fetchall()
                for row in older:
                    db.execute(
                        "UPDATE gate_checks SET status = 'finished', decision = 'superseded', "
                        "outcome = 'pass', message_id = 'gate.superseded', finished_at = ? WHERE id = ?",
                        (now, row["id"]),
                    )
                    if row["review_id"] is not None:
                        db.execute(
                            "UPDATE reviews SET cancel_requested = 1, updated_at = ? WHERE id = ? "
                            "AND status IN ('queued', 'running')",
                            (now, row["review_id"]),
                        )
                check_id = self._id("gc")
                db.execute(
                    "INSERT INTO gate_checks (id, project_id, mr_iid, head_sha, pipeline_id, "
                    "pipeline_project_id, "
                    "job_id, status, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, 'waiting', ?)",
                    (
                        check_id,
                        mr.project_id,
                        mr.mr_iid,
                        check.head_sha,
                        check.pipeline_id,
                        check.pipeline_project_id,
                        check.job_id,
                        now,
                    ),
                )
                earlier = db.execute(
                    "SELECT COUNT(*) FROM gate_checks WHERE project_id = ? AND mr_iid = ? AND status = "
                    "'waiting' "
                    "AND id <> ?",
                    (mr.project_id, mr.mr_iid, check_id),
                ).fetchone()[0]
                if earlier == 0 and self._active_review(db, mr) is None:
                    self._decide(db, check_id, decide)
                return self._check(db, check_id)

        return await self._run(tx)

    async def decide_waiting_check(self, mr: MrRef, decide: GateDecider) -> GateCheckRecord | None:
        """Decide the MR's oldest waiting check that has no review yet, if no review of the MR is active.

        ``decide`` keeps the ``GateDecider`` contract (ports/state.py), as for ``create_gate_check``."""
        _require_plain_function(decide)

        def tx() -> GateCheckRecord | None:
            with self._transaction(immediate=True) as db:
                if self._active_review(db, mr) is not None:
                    return None
                row = db.execute(
                    "SELECT id FROM gate_checks WHERE project_id = ? AND mr_iid = ? AND status = 'waiting' "
                    "AND review_id IS NULL ORDER BY created_at, id LIMIT 1",
                    (mr.project_id, mr.mr_iid),
                ).fetchone()
                if row is None:
                    return None
                self._decide(db, row["id"], decide)
                return self._check(db, row["id"])

        return await self._run(tx)

    async def mrs_awaiting_turn(self) -> list[MrRef]:
        """MRs with a waiting check that has no review yet and no active review in its way: their turn was
        not given when the review ended (GitLab could not be reached, or the service stopped in between)."""

        def tx() -> list[MrRef]:
            with self._transaction() as db:
                rows = db.execute(
                    "SELECT DISTINCT g.project_id, g.mr_iid FROM gate_checks g WHERE g.status = 'waiting' "
                    "AND g.review_id IS NULL AND NOT EXISTS (SELECT 1 FROM reviews r WHERE "
                    "r.project_id = g.project_id AND r.mr_iid = g.mr_iid "
                    "AND r.status IN ('queued', 'running')) "
                    "ORDER BY g.project_id, g.mr_iid"
                ).fetchall()
                return [MrRef(project_id=r["project_id"], mr_iid=r["mr_iid"]) for r in rows]

        return await self._run(tx)

    def _decide(self, db: sqlite3.Connection, check_id: str, decide: GateDecider) -> None:
        check = self._check(db, check_id)
        previous_row = db.execute(
            "SELECT * FROM gate_checks WHERE project_id = ? AND mr_iid = ? AND head_sha = ? "
            "AND status = 'finished' AND outcome IS NOT NULL AND decision <> 'superseded' "
            "ORDER BY created_at DESC, id DESC LIMIT 1",
            (check.mr.project_id, check.mr.mr_iid, check.head_sha),
        ).fetchone()
        decided: GateDecided = decide(
            GateInputs(check=check, previous=None if previous_row is None else _check_record(previous_row))
        )
        if not isinstance(decided, GateDecided):
            raise StateStoreError(f"a gate decider returned {type(decided).__name__}, not GateDecided")
        db.execute("UPDATE gate_checks SET decision = ? WHERE id = ?", (decided.decision.value, check_id))
        if decided.review is not None:
            resumed = self._resume_failed_review(db, decided.review)
            review = resumed if resumed is not None else self._create_review(db, decided.review)
            db.execute("UPDATE gate_checks SET review_id = ? WHERE id = ?", (review.id, check_id))
            return
        assert decided.outcome is not None
        self._finish_check(db, check_id, decided.outcome, decided.failure, decided.message_id)

    def _resume_failed_review(self, db: sqlite3.Connection, review: NewReview) -> ReviewRecord | None:
        """The MR's latest review, queued again, if it is the same review that failed: same commit, kind,
        range and settings (design §5.3: the job's Retry, or the next pipeline of the commit, resumes the
        failed review from its saved steps; found missing by I-FAIL-02). None: a new review is needed."""
        row = db.execute(
            "SELECT * FROM reviews WHERE project_id = ? AND mr_iid = ? "
            "ORDER BY created_at DESC, id DESC LIMIT 1",
            (review.mr.project_id, review.mr.mr_iid),
        ).fetchone()
        if row is None:
            return None
        latest = _review_record(row)
        same = (
            latest.status is ReviewStatus.FAILED
            and latest.head_sha == review.head_sha
            and latest.kind is review.kind
            and latest.range_from_sha == review.range_from_sha
            and latest.config_revision == review.config_revision
        )
        if not same:
            return None
        db.execute(
            "UPDATE reviews SET status = 'queued', next_trigger = ?, next_requested_by = ?, "
            "pipeline_project_id = ?, pipeline_id = ?, cancel_requested = 0, finished_at = NULL, "
            "updated_at = ? WHERE id = ?",
            (
                review.trigger.value,
                review.requested_by,
                review.pipeline.project_id if review.pipeline else None,
                review.pipeline.pipeline_id if review.pipeline else None,
                self._stamp(),
                latest.id,
            ),
        )
        return self._review(db, latest.id)

    async def get_gate_check(self, check_id: str) -> GateCheckRecord | None:
        def read() -> GateCheckRecord | None:
            row = self._db.execute("SELECT * FROM gate_checks WHERE id = ?", (check_id,)).fetchone()
            return None if row is None else _check_record(row)

        return await self._run(read)

    async def latest_finished_check(self, mr: MrRef, head_sha: str) -> GateCheckRecord | None:
        """The MR's latest finished, not superseded gate check of ``head_sha``."""

        def read() -> GateCheckRecord | None:
            row = self._db.execute(
                "SELECT * FROM gate_checks WHERE project_id = ? AND mr_iid = ? AND head_sha = ? "
                "AND status = 'finished' AND decision <> 'superseded' ORDER BY created_at DESC, id DESC "
                "LIMIT 1",
                (mr.project_id, mr.mr_iid, head_sha),
            ).fetchone()
            return None if row is None else _check_record(row)

        return await self._run(read)

    def _check(self, db: sqlite3.Connection, check_id: str) -> GateCheckRecord:
        row = db.execute("SELECT * FROM gate_checks WHERE id = ?", (check_id,)).fetchone()
        if row is None:
            raise StateStoreError(f"no gate check {check_id}")
        return _check_record(row)

    def _finish_check(
        self,
        db: sqlite3.Connection,
        check_id: str,
        outcome: GateOutcome,
        failure: JsonObject | None,
        message_id: str | None = None,
    ) -> None:
        db.execute(
            "UPDATE gate_checks SET status = 'finished', outcome = ?, failure_json = ?, message_id = ?, "
            "finished_at = ? WHERE id = ?",
            (outcome.value, _json(failure), message_id, self._stamp(), check_id),
        )

    async def finish_gate_check(
        self, check_id: str, outcome: GateOutcome, failure: JsonObject | None = None
    ) -> None:
        """Finish a waiting check (the MR's gate state is the summary note's: unchanged here)."""

        def tx() -> None:
            with self._transaction(immediate=True) as db:
                check = self._check(db, check_id)
                if check.status != "waiting":
                    raise StateStoreError(f"gate check {check_id} is already finished")
                self._finish_check(db, check_id, outcome, failure)

        await self._run(tx)

    # ── configuration, deduplication, idempotency ────────────────────────────

    async def add_config_revision(self, revision: NewConfigRevision) -> int:
        """A new pending revision; fails while another revision is pending."""

        def tx() -> int:
            with self._transaction(immediate=True) as db:
                try:
                    cursor = db.execute(
                        "INSERT INTO config_revisions (status, content_sha256, summary, submitted_by, "
                        "submitted_at) VALUES ('pending', ?, ?, ?, ?)",
                        (revision.content_sha256, revision.summary, revision.submitted_by, self._stamp()),
                    )
                except sqlite3.IntegrityError as error:
                    raise StateStoreError("another configuration revision is still being applied") from error
                assert cursor.lastrowid is not None
                return cursor.lastrowid

        return await self._run(tx)

    async def activate_config_revision(self, revision: int) -> None:
        """The service started with ``revision``: it becomes active, the previous active one superseded."""

        def tx() -> None:
            with self._transaction(immediate=True) as db:
                self._pending(db, revision)
                now = self._stamp()
                db.execute("UPDATE config_revisions SET status = 'superseded' WHERE status = 'active'")
                db.execute(
                    "UPDATE config_revisions SET status = 'active', applied_at = ? WHERE revision = ?",
                    (now, revision),
                )

        await self._run(tx)

    async def reject_config_revision(self, revision: int, error: JsonObject) -> None:
        def tx() -> None:
            with self._transaction(immediate=True) as db:
                self._pending(db, revision)
                db.execute(
                    "UPDATE config_revisions SET status = 'rejected', error_json = ? WHERE revision = ?",
                    (_json(error), revision),
                )

        await self._run(tx)

    def _pending(self, db: sqlite3.Connection, revision: int) -> None:
        row = db.execute("SELECT status FROM config_revisions WHERE revision = ?", (revision,)).fetchone()
        if row is None or row["status"] != ConfigStatus.PENDING.value:
            state = "missing" if row is None else row["status"]
            raise StateStoreError(f"configuration revision {revision} is {state}, not pending")

    async def config_revisions(self) -> list[ConfigRevision]:
        def read() -> list[ConfigRevision]:
            rows = self._db.execute("SELECT * FROM config_revisions ORDER BY revision").fetchall()
            return [
                ConfigRevision(
                    revision=r["revision"], status=ConfigStatus(r["status"]),
                    content_sha256=r["content_sha256"],
                    summary=r["summary"], submitted_by=r["submitted_by"],
                    submitted_at=parse_timestamp(r["submitted_at"]) or self._now(),
                    applied_at=parse_timestamp(r["applied_at"]), error=_load(r["error_json"]),
                )
                for r in rows
            ]  # fmt: skip

        return await self._run(read)

    async def remember_event(self, event: GitLabEvent) -> bool:
        """Record a webhook delivery; False when this delivery (same UUID) was already recorded. A comment is
        recorded as a pointer (MR, discussion, note), ``pending`` until it is handled."""

        def tx() -> bool:
            with self._transaction() as db:
                cursor = db.execute(
                    "INSERT OR IGNORE INTO gitlab_events (event_uuid, event_kind, project_id, mr_iid, "
                    "discussion_id, note_id, outcome, job_id, received_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, "
                    "?)",
                    (
                        event.event_uuid, event.event_kind, event.mr.project_id if event.mr else None,
                        event.mr.mr_iid if event.mr else None, event.discussion_id, event.note_id,
                        event.outcome.value, event.job_id, self._stamp(),
                    ),
                )  # fmt: skip
                return cursor.rowcount == 1

        return await self._run(tx)

    async def pending_events(self, limit: int) -> list[GitLabEvent]:
        """Comments not handled yet, oldest first: after a restart, or GitLab not answering while handling."""

        def read() -> list[GitLabEvent]:
            rows = self._db.execute(
                "SELECT * FROM gitlab_events WHERE outcome = 'pending' ORDER BY received_at, event_uuid "
                "LIMIT ?",
                (limit,),
            ).fetchall()
            return [
                GitLabEvent(
                    event_uuid=r["event_uuid"],
                    event_kind=r["event_kind"],
                    outcome=EventOutcome(r["outcome"]),
                    mr=None
                    if r["project_id"] is None
                    else MrRef(project_id=r["project_id"], mr_iid=r["mr_iid"]),
                    job_id=r["job_id"],
                    discussion_id=r["discussion_id"],
                    note_id=r["note_id"],
                )
                for r in rows
            ]

        return await self._run(read)

    async def finish_event(self, event_uuid: str, outcome: EventOutcome, job_id: str | None = None) -> None:
        """A comment was handled: what came of it."""

        def tx() -> None:
            with self._transaction() as db:
                db.execute(
                    "UPDATE gitlab_events SET outcome = ?, job_id = COALESCE(?, job_id), handled_at = ? "
                    "WHERE event_uuid = ?",
                    (outcome.value, job_id, self._stamp(), event_uuid),
                )

        return await self._run(tx)

    async def find_request(self, caller: str, key: str) -> IdempotentRequest | None:
        def read() -> IdempotentRequest | None:
            row = self._db.execute(
                "SELECT * FROM idempotency_keys WHERE caller = ? AND key = ? AND expires_at > ?",
                (caller, key, self._stamp()),
            ).fetchone()
            return None if row is None else _request(row)

        return await self._run(read)

    async def remember_request(self, request: IdempotentRequest, ttl: timedelta) -> IdempotentRequest:
        """Store a request's result under its key; if the key is already stored (and not expired), the
        stored request is returned unchanged — the caller compares ``request_sha256``."""

        def tx() -> IdempotentRequest:
            with self._transaction(immediate=True) as db:
                now = self._now()
                db.execute(
                    "DELETE FROM idempotency_keys WHERE caller = ? AND key = ? AND expires_at <= ?",
                    (request.caller, request.key, timestamp(now)),
                )
                db.execute(
                    "INSERT OR IGNORE INTO idempotency_keys (caller, key, request_sha256, resource_type, "
                    "resource_id, status_code, created_at, expires_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        request.caller, request.key, request.request_sha256, request.resource_type,
                        request.resource_id, request.status_code, timestamp(now), timestamp(now + ttl),
                    ),
                )  # fmt: skip
                row = db.execute(
                    "SELECT * FROM idempotency_keys WHERE caller = ? AND key = ?",
                    (request.caller, request.key),
                ).fetchone()
                return _request(row)

        return await self._run(tx)

    # ── the admin report ─────────────────────────────────────────────────────

    async def report_facts(self, start: datetime, end: datetime, project_id: int | None) -> ReportFacts:
        """The database's records for ``[start, end)`` (design §5.3), read in one transaction."""

        def read() -> ReportFacts:
            since, until = timestamp(start), timestamp(end)
            only = "" if project_id is None else " AND r.project_id = :project"
            args: dict[str, Any] = {"since": since, "until": until, "project": project_id}
            with self._transaction() as db:
                reviews = [
                    ReportReview(
                        kind=ReviewKind(row["kind"]),
                        status=ReviewStatus(row["status"]),
                        failure_kind=_failure_kind(row["failure_json"]),
                    )
                    for row in db.execute(
                        "SELECT kind, status, failure_json FROM reviews r "
                        f"WHERE created_at >= :since AND created_at < :until{only}",
                        args,
                    )
                ]  # fmt: skip
                checks = [
                    ReportCheck(
                        mr=MrRef(row["project_id"], row["mr_iid"]),
                        outcome=row["outcome"],
                        reviewed=row["decision"] in ("full_review", "re_review"),
                        created_at=parse_timestamp(row["created_at"]) or start,
                        finished_at=parse_timestamp(row["finished_at"]) or start,
                    )
                    for row in db.execute(
                        "SELECT project_id, mr_iid, outcome, decision, created_at, finished_at "
                        "FROM gate_checks r "
                        f"WHERE status = 'finished' AND created_at >= :since AND created_at < :until{only} "
                        "ORDER BY created_at, id",
                        args,
                    )
                ]  # fmt: skip
                findings = [
                    ReportFinding(MrRef(row[0], row[1]), row[2], Severity(row[3]))
                    for row in db.execute(  # the severity the latest review gave it (SQLite's bare column)
                        "SELECT r.project_id, r.mr_iid, f.finding_id, f.severity, MAX(r.created_at) "
                        "FROM review_findings f "
                        "JOIN reviews r ON r.id = f.review_id WHERE f.state = 'published' "
                        f"AND r.created_at >= :since AND r.created_at < :until{only} "
                        "GROUP BY r.project_id, r.mr_iid, f.finding_id ORDER BY 1, 2, 3",
                        args,
                    )
                ]  # fmt: skip
                review_tokens = [
                    TokenAmounts(row[0], row[1])
                    for row in db.execute(
                        "SELECT SUM(u.input_tokens), SUM(u.output_tokens) FROM llm_usage u "
                        "JOIN reviews r ON u.job_kind = 'review' AND r.id = u.job_id "
                        f"WHERE r.created_at >= :since AND r.created_at < :until{only} GROUP BY r.id",
                        args,
                    )
                ]  # fmt: skip
                days = {"first": start.date().isoformat(), "after": end.date().isoformat(), **args}
                if project_id is None:
                    total = db.execute(
                        "SELECT COALESCE(SUM(input_tokens), 0), COALESCE(SUM(output_tokens), 0) FROM ("
                        "  SELECT input_tokens, output_tokens, usage_day FROM llm_usage UNION ALL "
                        "  SELECT input_tokens, output_tokens, usage_day FROM usage_daily"
                        ") WHERE usage_day >= :first AND usage_day < :after",
                        days,
                    ).fetchone()
                else:  # daily totals name no project: only the detailed rows count
                    total = db.execute(
                        "SELECT COALESCE(SUM(u.input_tokens), 0), COALESCE(SUM(u.output_tokens), 0) "
                        "FROM llm_usage u WHERE u.usage_day >= :first AND u.usage_day < :after AND ("
                        "  (u.job_kind = 'review' AND u.job_id IN "
                        "      (SELECT id FROM reviews WHERE project_id = :project))"
                        "  OR (u.job_kind = 'question' AND u.job_id IN "
                        "      (SELECT id FROM questions WHERE project_id = :project)))",
                        days,
                    ).fetchone()
                return ReportFacts(
                    reviews=reviews,
                    checks=checks,
                    findings=findings,
                    review_tokens=review_tokens,
                    tokens_total=TokenAmounts(total[0], total[1]),
                )

        return await self._run(read)

    # ── housekeeping ─────────────────────────────────────────────────────────

    async def housekeep(self, cutoffs: HousekeepingCutoffs) -> HousekeepingReport:
        """Steps 1-4 of design §4.8, *Daily housekeeping*, in one transaction. Active reviews, waiting
        checks, running questions and open reservations are never deleted."""
        return await self._run(self._housekeep, cutoffs)

    def _housekeep(self, cutoffs: HousekeepingCutoffs) -> HousekeepingReport:
        details = timestamp(cutoffs.details_before)
        records = timestamp(cutoffs.records_before)
        details_day = cutoffs.details_before.date().isoformat()
        records_day = cutoffs.records_before.date().isoformat()
        deleted: dict[str, int] = {}
        with self._transaction(immediate=True) as db:
            # 1. fold old per-call usage into daily totals
            folded = db.execute(
                "INSERT INTO usage_daily (usage_day, provider, model, calls, input_tokens, "
                "cached_input_tokens, "
                "output_tokens) SELECT usage_day, provider, model, COUNT(*), SUM(input_tokens), "
                "SUM(cached_input_tokens), SUM(output_tokens) FROM llm_usage WHERE usage_day < ? "
                "GROUP BY usage_day, provider, model "
                "ON CONFLICT (usage_day, provider, model) DO UPDATE SET calls = calls + excluded.calls, "
                "input_tokens = input_tokens + excluded.input_tokens, "
                "cached_input_tokens = cached_input_tokens + excluded.cached_input_tokens, "
                "output_tokens = output_tokens + excluded.output_tokens",
                (details_day,),
            ).rowcount
            deleted["llm_usage"] = db.execute(
                "DELETE FROM llm_usage WHERE usage_day < ?", (details_day,)
            ).rowcount
            # 2. details
            finished_before = "SELECT id FROM reviews WHERE finished_at IS NOT NULL AND finished_at < ?"
            deleted["review_steps"] = db.execute(
                f"DELETE FROM review_steps WHERE review_id IN ({finished_before})", (details,)
            ).rowcount
            deleted["review_findings"] = db.execute(
                f"DELETE FROM review_findings WHERE review_id IN ({finished_before})", (details,)
            ).rowcount
            deleted["questions"] = db.execute(
                "DELETE FROM questions WHERE status IN ('answered', 'failed') AND created_at < ?", (details,)
            ).rowcount
            # 3. records
            deleted["gate_checks"] = db.execute(
                "DELETE FROM gate_checks WHERE status = 'finished' AND created_at < ?", (records,)
            ).rowcount
            attempts = db.execute(
                f"SELECT COUNT(*) FROM review_attempts WHERE review_id IN ({finished_before})", (records,)
            ).fetchone()[0]
            deleted["reviews"] = db.execute(
                "DELETE FROM reviews WHERE finished_at IS NOT NULL AND finished_at < ?", (records,)
            ).rowcount
            deleted["review_attempts"] = attempts
            deleted["usage_daily"] = db.execute(
                "DELETE FROM usage_daily WHERE usage_day < ?", (records_day,)
            ).rowcount
            # 4. deduplication
            deleted["idempotency_keys"] = db.execute(
                "DELETE FROM idempotency_keys WHERE expires_at <= ?", (timestamp(cutoffs.now),)
            ).rowcount
            deleted["gitlab_events"] = db.execute(  # a comment not handled yet stays until it is
                "DELETE FROM gitlab_events WHERE received_at < ? AND outcome <> 'pending'",
                (timestamp(cutoffs.events_before),),
            ).rowcount
        return HousekeepingReport(deleted=deleted, folded_usage_rows=folded)

    async def backup(self, day: str, keep: int) -> str | None:
        """Step 5: ``VACUUM INTO <backups>/ai-review-<day>.db``, keeping the newest ``keep`` daily copies
        (copies taken before migrations are not counted). None when ``keep`` is 0."""

        def run() -> str | None:
            if keep == 0:
                return None
            target = self.backup_dir / f"ai-review-{day}.db"
            self._backup_to(target)
            daily = sorted(p for p in self.backup_dir.iterdir() if BACKUP_NAME.match(p.name))
            for old in daily[:-keep]:
                os.remove(old)
            return str(target)

        return await self._run(run)

    async def integrity_check(self) -> list[str]:
        """Problems found by ``PRAGMA integrity_check`` and ``foreign_key_check``; empty when sound."""

        def read() -> list[str]:
            problems = [r[0] for r in self._db.execute("PRAGMA integrity_check").fetchall() if r[0] != "ok"]
            problems += [
                f"foreign key: {r[0]} row {r[1]} → {r[2]}"
                for r in self._db.execute("PRAGMA foreign_key_check")
            ]
            return problems

        return await self._run(read)


def _require_plain_function(decide: GateDecider) -> None:
    """Refuse a coroutine function before any transaction starts: a decider never awaits (contract)."""
    call = getattr(decide, "__call__", None)  # noqa: B004 — callable objects too
    if inspect.iscoroutinefunction(decide) or inspect.iscoroutinefunction(call):
        raise TypeError("a gate decider must be a plain synchronous function (GateDecider contract)")


# ── row → record ─────────────────────────────────────────────────────────────


def _replace_created(record: ReviewRecord, created: bool) -> ReviewRecord:
    return replace(record, created=created)


def _review_record(row: sqlite3.Row) -> ReviewRecord:
    return ReviewRecord(
        id=row["id"],
        mr=MrRef(project_id=row["project_id"], mr_iid=row["mr_iid"]),
        project_path=row["project_path"],
        head_sha=row["head_sha"],
        base_sha=row["base_sha"],
        start_sha=row["start_sha"],
        range_from_sha=row["range_from_sha"],
        kind=ReviewKind(row["kind"]),
        requested_by=row["requested_by"],
        adapter=row["adapter"],
        model=row["model"],
        config_revision=row["config_revision"],
        effective_config=_load(row["effective_config_json"]),
        status=ReviewStatus(row["status"]),
        verdict=row["verdict"],
        failure=_load(row["failure_json"]),
        result=_load(row["result_json"]),
        attempt_count=row["attempt_count"],
        cancel_requested=bool(row["cancel_requested"]),
        created_at=_must(parse_timestamp(row["created_at"])),
        updated_at=_must(parse_timestamp(row["updated_at"])),
        finished_at=parse_timestamp(row["finished_at"]),
        pipeline=None
        if row["pipeline_id"] is None
        else PipelineRef(project_id=row["pipeline_project_id"], pipeline_id=row["pipeline_id"]),
    )


def _check_record(row: sqlite3.Row) -> GateCheckRecord:
    return GateCheckRecord(
        id=row["id"],
        mr=MrRef(project_id=row["project_id"], mr_iid=row["mr_iid"]),
        head_sha=row["head_sha"],
        pipeline_id=row["pipeline_id"],
        job_id=row["job_id"],
        decision=None if row["decision"] is None else GateDecision(row["decision"]),
        review_id=row["review_id"],
        status=row["status"],
        outcome=None if row["outcome"] is None else GateOutcome(row["outcome"]),
        failure=_load(row["failure_json"]),
        created_at=_must(parse_timestamp(row["created_at"])),
        finished_at=parse_timestamp(row["finished_at"]),
        message_id=row["message_id"],
        pipeline_project_id=row["pipeline_project_id"],
    )


def _question_record(row: sqlite3.Row, created: bool = True) -> QuestionRecord:
    return QuestionRecord(
        id=row["id"],
        mr=MrRef(project_id=row["project_id"], mr_iid=row["mr_iid"]),
        discussion_id=row["discussion_id"],
        note_id=row["note_id"],
        asked_by=row["asked_by"],
        status=QuestionStatus(row["status"]),
        answer_note_id=row["answer_note_id"],
        failure=_load(row["failure_json"]),
        created_at=_must(parse_timestamp(row["created_at"])),
        finished_at=parse_timestamp(row["finished_at"]),
        created=created,
    )


def _request(row: sqlite3.Row) -> IdempotentRequest:
    return IdempotentRequest(
        caller=row["caller"],
        key=row["key"],
        request_sha256=row["request_sha256"],
        resource_type=row["resource_type"],
        resource_id=row["resource_id"],
        status_code=row["status_code"],
    )


def _must(value: datetime | None) -> datetime:
    assert value is not None
    return value
