"""StateStore interface (design §4.5).

``MrStateStore`` is the part every tier needs: the state an MR carries between reviews (gate, last reviewed
commit, every finding). Both tiers keep it in the MR's summary note (``adapters/state/summary_note.py``):
the MR stays the source of truth for what has been posted (design §4.5).

``StateStore`` is the Tier 2 service's database (design §4.8, plan step 12; adapter
``adapters/state/sqlite.py``): the queue of reviews and questions, the reviews' saved steps, gate checks,
token usage and reservations, configuration history and deduplication — never what GitLab keeps (gate
state, findings, comments and conversations are read from the MR; design §4.8).
Only the supervisor uses it — review processes never touch the database (design §4.7). Each method is one
transaction of design §4.8, *Key transactions*.
"""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Any, Literal, Protocol

from ai_review.domain.findings import Severity
from ai_review.domain.review_state import GateDecision, GateOutcome, ReviewState
from ai_review.ports.gitlab import BotThread, MrRef, PipelineRef

JsonObject = Mapping[str, Any]


@dataclass(frozen=True)
class LoadedState:
    state: ReviewState | None  # None: the MR has never been reviewed
    origin: Literal["stored", "rebuilt", "none"]
    reason: str | None = None  # why it was rebuilt: the block was missing or unreadable


class MrStateReader(Protocol):
    async def load(self, mr: MrRef, threads: list[BotThread]) -> LoadedState: ...


class MrStateStore(MrStateReader, Protocol):
    async def save(self, mr: MrRef, summary_md: str, state: ReviewState, *, shown: bool = True) -> None: ...


# ── values of the database's enumerated columns (design §4.8) ────────────────


class ReviewKind(StrEnum):
    FULL_REVIEW = "full_review"
    RE_REVIEW = "re_review"
    ON_DEMAND = "on_demand"
    ON_DEMAND_FULL = "on_demand_full"


class ReviewStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    PARTIAL = "partial"
    FAILED = "failed"
    SUPERSEDED = "superseded"


class Trigger(StrEnum):
    """What started an attempt."""

    GATE_CHECK = "gate_check"
    MANUAL_JOB = "manual_job"
    COMMENT = "comment"
    ADMIN = "admin"
    RESTART = "restart"


class AttemptOutcome(StrEnum):
    SUCCEEDED = "succeeded"
    PARTIAL = "partial"
    FAILED = "failed"
    SUPERSEDED = "superseded"
    INTERRUPTED = "interrupted"


class StepStatus(StrEnum):
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"


class CandidateState(StrEnum):
    """A finding inside one review: ``review_findings.state``."""

    CANDIDATE = "candidate"
    CONFIRMED = "confirmed"
    REJECTED = "rejected"
    PUBLISHED = "published"


class QuestionStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    ANSWERED = "answered"
    FAILED = "failed"


class EventOutcome(StrEnum):
    PENDING = "pending"  # a comment not handled yet: read from GitLab again until it is
    QUEUED = "queued"
    IGNORED = "ignored"
    REJECTED = "rejected"


class ConfigStatus(StrEnum):
    PENDING = "pending"
    ACTIVE = "active"
    REJECTED = "rejected"
    SUPERSEDED = "superseded"


class JobKind(StrEnum):
    REVIEW = "review"
    QUESTION = "question"


# ── errors ───────────────────────────────────────────────────────────────────


class StateStoreError(Exception):
    """A request the database's current state does not allow; the message names the conflict."""


class DatabaseVersionError(StateStoreError):
    """The database file was written by a newer version of ai-review, or a migration failed."""


# ── reviews, attempts, steps ─────────────────────────────────────────────────


@dataclass(frozen=True, kw_only=True)
class NewReview:
    mr: MrRef
    project_path: str
    head_sha: str
    base_sha: str | None
    start_sha: str | None
    range_from_sha: str | None  # None: full review from the merge base
    kind: ReviewKind
    trigger: Trigger
    requested_by: str  # 'gate_check:<id>' or the GitLab username
    adapter: str
    model: str
    config_revision: int
    effective_config: JsonObject
    pipeline: PipelineRef | None = None  # whose analyser reports each attempt reads from GitLab (§3.7)


@dataclass(frozen=True, kw_only=True)
class ReviewRecord:
    id: str
    mr: MrRef
    project_path: str
    head_sha: str
    base_sha: str | None
    start_sha: str | None
    range_from_sha: str | None
    kind: ReviewKind
    requested_by: str
    adapter: str
    model: str
    config_revision: int
    effective_config: JsonObject
    status: ReviewStatus
    verdict: str | None
    failure: JsonObject | None
    result: JsonObject | None
    attempt_count: int
    cancel_requested: bool
    created_at: datetime
    updated_at: datetime
    finished_at: datetime | None
    created: bool = True  # False: create_review returned the MR's already active review
    pipeline: PipelineRef | None = None


@dataclass(frozen=True, kw_only=True)
class AttemptRecord:
    review: ReviewRecord
    attempt_no: int
    trigger: Trigger
    requested_by: str
    started_at: datetime
    # True: the day's budget was already used up, so the attempt did not start; the review is failed with
    # failure daily_budget and its waiting gate checks ended with outcome error (design §4.4)
    budget_exhausted: bool = False


@dataclass(frozen=True, kw_only=True)
class StepRecord:
    step: str  # prepare | filter | triage | context | review | investigate | verify | publish; until plan R6
    # also the previous engine's scope | plan | batch_review | cross_component | summarise
    part_no: int
    attempt_no: int
    status: StepStatus
    input_digest: str
    output: JsonObject | None = None
    error: JsonObject | None = None
    started_at: datetime | None = None  # None: now
    finished_at: datetime | None = None


@dataclass(frozen=True, kw_only=True)
class ReviewFinding:
    """One finding inside one review, from candidate to published (``review_findings``)."""

    finding_id: str
    severity: Severity
    category: str
    component: str | None
    file_path: str
    line: int | None
    title: str
    state: CandidateState
    body: JsonObject  # the full finding (design §5.6)
    rejected_reason: str | None = None
    discussion_id: str | None = None


@dataclass(frozen=True, kw_only=True)
class GateResult:
    """What a finished review means for the gate checks that wait for it. The MR's gate state itself is kept
    in the summary note's state block (design §4.5), written when the review is published."""

    outcome: GateOutcome
    failure: JsonObject | None = None


@dataclass(frozen=True, kw_only=True)
class ReviewOutcome:
    attempt: AttemptOutcome  # not INTERRUPTED: interrupted attempts are requeued at start-up
    verdict: str | None = None  # passed | commented | blocked | skipped | partial | error
    failure: JsonObject | None = None
    result: JsonObject | None = None
    findings: Sequence[ReviewFinding] = ()
    gate: GateResult | None = None


@dataclass(frozen=True, kw_only=True)
class FinishedAttempt:
    gate_checks: tuple[str, ...]  # gate checks finished with this attempt


# ── gate checks ──────────────────────────────────────────────────────────────


@dataclass(frozen=True, kw_only=True)
class NewGateCheck:
    mr: MrRef
    head_sha: str
    pipeline_id: int
    job_id: int
    pipeline_project_id: int  # where the pipeline ran: a fork MR's own pipeline runs in the fork

    @property
    def pipeline(self) -> PipelineRef:
        return PipelineRef(project_id=self.pipeline_project_id, pipeline_id=self.pipeline_id)


@dataclass(frozen=True, kw_only=True)
class GateCheckRecord:
    id: str
    mr: MrRef
    head_sha: str
    pipeline_id: int
    job_id: int
    decision: GateDecision | None  # None while the check waits for its turn (design §4.7)
    review_id: str | None
    status: Literal["waiting", "finished"]
    outcome: GateOutcome | None
    failure: JsonObject | None
    created_at: datetime
    finished_at: datetime | None
    message_id: str | None = None  # the user message of a check that ended at once (user_messages.py)
    pipeline_project_id: int  # where the pipeline ran

    @property
    def pipeline(self) -> PipelineRef:
        return PipelineRef(project_id=self.pipeline_project_id, pipeline_id=self.pipeline_id)


@dataclass(frozen=True, kw_only=True)
class GateInputs:
    """What the database knows when a gate check's turn comes. The MR's gate state is not here: it is the
    summary note's (design §4.5), read from GitLab before the store is called."""

    check: GateCheckRecord
    previous: GateCheckRecord | None  # latest finished check of the same MR and commit


@dataclass(frozen=True, kw_only=True)
class GateDecided:
    """The supervisor's decision for a check: either a final outcome, or a review to run first."""

    decision: GateDecision
    outcome: GateOutcome | None = None
    review: NewReview | None = None
    failure: JsonObject | None = None
    message_id: str | None = None  # the user message of a check that ends at once (user_messages.py)

    def __post_init__(self) -> None:
        if (self.outcome is None) == (self.review is None):
            raise ValueError("a gate decision has either an outcome or a review to run")


GateDecider = Callable[[GateInputs], GateDecided]
"""The gate decision the store runs inside its "create gate check" transaction (design §4.8).

CONTRACT — a gate decider is a pure function:

- **no I/O**: no GitLab or other network call, no file, database, process or log access;
- **no synchronisation and no waiting**: no lock, queue, event, sleep, thread or ``await`` (it is a plain
  synchronous function; the store refuses a coroutine function);
- **deterministic**: its result depends only on its argument and on values it captured beforehand.

Why: it runs on the store's single database thread while the write lock is held (``BEGIN IMMEDIATE``).
Anything slow inside it stops every other database call of the service, and after ``busy_timeout`` (5 s)
other writers fail with "database is locked". Whatever the decision needs from GitLab or the settings — MR
head, draft flag, labels, fork, threads, configuration — is fetched **before** the store is called and
captured by the function; for ``decide_waiting_check`` it is fetched again at that moment.

Enforced by tests: ``tests/support/purity.py`` (``assert_pure``: an audit hook fails any file, network,
process, sleep, thread or database event, plus a time budget) and ``tests/unit/test_gate_decider_purity.py``
(the modules a decider is built from import no I/O or synchronisation module).
"""


# ── questions ────────────────────────────────────────────────────────────────


@dataclass(frozen=True, kw_only=True)
class NewQuestion:
    mr: MrRef
    discussion_id: str
    note_id: int
    asked_by: str


@dataclass(frozen=True, kw_only=True)
class QuestionRecord:
    id: str
    mr: MrRef
    discussion_id: str
    note_id: int
    asked_by: str
    status: QuestionStatus
    answer_note_id: int | None
    failure: JsonObject | None
    created_at: datetime
    finished_at: datetime | None
    created: bool = True  # False: the comment already had a question


# ── budget and usage ─────────────────────────────────────────────────────────


@dataclass(frozen=True)
class TokenAmounts:
    input_tokens: int
    output_tokens: int


@dataclass(frozen=True)
class JobRef:
    kind: JobKind
    job_id: str
    attempt_no: int


@dataclass(frozen=True, kw_only=True)
class UsageRecord:
    job: JobRef
    call_no: int
    step: str
    part_no: int
    provider: str
    model: str
    input_tokens: int
    output_tokens: int
    usage_day: str  # budget_day() of the call
    cached_input_tokens: int = 0
    latency_ms: int | None = None
    provider_request_id: str | None = None


@dataclass(frozen=True, kw_only=True)
class UsageTotals:
    calls: int
    input_tokens: int
    cached_input_tokens: int
    output_tokens: int
    reserved: TokenAmounts  # open reservations not yet used


def budget_day(now: datetime, resets_at: str) -> str:
    """The budget day a moment belongs to: days start at ``budget.daily.resets_at`` ("HH:MMZ", UTC)."""
    hours, minutes = int(resets_at[0:2]), int(resets_at[3:5])
    shifted = now - timedelta(hours=hours, minutes=minutes)
    return shifted.date().isoformat()


def reset_text(resets_at: str) -> str:
    """When the daily budget starts again, for people: ``"06:00Z"`` → ``"06:00 UTC"``."""
    return f"{resets_at[0:5]} UTC"


# ── configuration, deduplication, idempotency ────────────────────────────────


@dataclass(frozen=True, kw_only=True)
class NewConfigRevision:
    content_sha256: str
    submitted_by: str  # GitLab username, or 'seed'
    summary: str = ""


@dataclass(frozen=True, kw_only=True)
class ConfigRevision:
    revision: int
    status: ConfigStatus
    content_sha256: str
    summary: str
    submitted_by: str
    submitted_at: datetime
    applied_at: datetime | None
    error: JsonObject | None


@dataclass(frozen=True, kw_only=True)
class IdempotentRequest:
    caller: str  # 'project:4211' or 'admin:<username>'
    key: str
    request_sha256: str
    resource_type: str
    resource_id: str
    status_code: int


@dataclass(frozen=True, kw_only=True)
class GitLabEvent:
    event_uuid: str
    event_kind: str
    outcome: EventOutcome
    mr: MrRef | None = None
    job_id: str | None = None
    discussion_id: str | None = None  # a comment: where it is, so it can be read from GitLab (design §5.3)
    note_id: int | None = None


# ── housekeeping ─────────────────────────────────────────────────────────────


@dataclass(frozen=True, kw_only=True)
class HousekeepingCutoffs:
    details_before: datetime  # now - retention.review_details_days
    records_before: datetime  # now - retention.review_records_days
    events_before: datetime  # now - 7 days
    now: datetime


@dataclass(frozen=True, kw_only=True)
class HousekeepingReport:
    deleted: Mapping[str, int] = field(default_factory=dict)  # table → rows deleted
    folded_usage_rows: int = 0


# ── the admin report (design §5.3, plan step 17) ─────────────────────────────


@dataclass(frozen=True)
class ReportReview:
    kind: ReviewKind
    status: ReviewStatus
    failure_kind: str | None


@dataclass(frozen=True)
class ReportCheck:
    mr: MrRef
    outcome: str  # pass, block or error
    reviewed: bool  # it ran a review (decision full_review or re_review)
    created_at: datetime
    finished_at: datetime


@dataclass(frozen=True)
class ReportFinding:
    mr: MrRef
    finding_id: str
    severity: Severity


@dataclass(frozen=True)
class ReportFacts:
    """What the database knows about a period: its own records, never what GitLab keeps (design §4.5)."""

    reviews: list[ReportReview]  # created in the period
    checks: list[ReportCheck]  # finished checks created in the period, oldest first
    findings: list[ReportFinding]  # published by reviews created in the period, once per MR and finding
    review_tokens: list[TokenAmounts]  # per review created in the period that recorded usage
    tokens_total: TokenAmounts  # usage days in the period; with a project, only usage that names it


class StateStore(Protocol):
    """The Tier 2 database (design §4.5, §4.8). Every method is one transaction."""

    # reviews, attempts, steps
    async def create_review(self, review: NewReview) -> ReviewRecord: ...
    async def get_review(self, review_id: str) -> ReviewRecord | None: ...
    async def latest_review(self, mr: MrRef) -> ReviewRecord | None: ...
    async def list_reviews(
        self,
        *,
        project_id: int | None = None,
        mr_iid: int | None = None,
        status: ReviewStatus | None = None,
        before: str | None = None,
        limit: int = 20,
    ) -> list[ReviewRecord]: ...
    async def requeue_review(self, review_id: str, trigger: Trigger, requested_by: str) -> ReviewRecord: ...
    async def request_cancel(self, review_id: str) -> None: ...
    async def start_next_attempt(
        self, max_running: int, usage_day: str, daily_limit: TokenAmounts | None, resets_at: str = "00:00Z"
    ) -> AttemptRecord | None: ...
    async def requeue_interrupted(self) -> list[str]: ...
    async def save_step(self, review_id: str, step: StepRecord) -> None: ...
    async def load_steps(self, review_id: str) -> list[StepRecord]: ...
    async def save_findings(self, review_id: str, findings: Sequence[ReviewFinding]) -> None: ...
    async def finish_attempt(self, review_id: str, outcome: ReviewOutcome) -> FinishedAttempt: ...
    # questions: pointers to their comments; the conversation is read from GitLab (design §4.8)
    async def create_question(self, question: NewQuestion) -> QuestionRecord: ...
    async def get_question(self, question_id: str) -> QuestionRecord | None: ...
    async def start_next_question(self, max_running: int) -> QuestionRecord | None: ...
    async def requeue_question(self, question_id: str) -> None: ...  # running → queued (GitLab was down)
    async def finish_question(
        self, question_id: str, answer_note_id: int | None, failure: JsonObject | None
    ) -> None: ...
    # budget
    async def reserve_budget(
        self, job: JobRef, tokens: TokenAmounts, daily_limit: TokenAmounts, usage_day: str
    ) -> bool: ...
    async def release_budget(self, job: JobRef) -> None: ...
    async def record_usage(self, usage: UsageRecord) -> bool: ...
    async def usage_today(self, usage_day: str) -> UsageTotals: ...
    async def usage_of_job(self, kind: JobKind, job_id: str) -> UsageTotals: ...
    # gate and MR-level findings
    async def create_gate_check(self, check: NewGateCheck, decide: GateDecider) -> GateCheckRecord: ...
    async def decide_waiting_check(self, mr: MrRef, decide: GateDecider) -> GateCheckRecord | None: ...
    async def mrs_awaiting_turn(self) -> list[MrRef]: ...
    async def get_gate_check(self, check_id: str) -> GateCheckRecord | None: ...
    async def latest_finished_check(self, mr: MrRef, head_sha: str) -> GateCheckRecord | None: ...
    async def finish_gate_check(
        self, check_id: str, outcome: GateOutcome, failure: JsonObject | None = None
    ) -> None: ...
    # configuration, deduplication, idempotency
    async def add_config_revision(self, revision: NewConfigRevision) -> int: ...
    async def activate_config_revision(self, revision: int) -> None: ...
    async def reject_config_revision(self, revision: int, error: JsonObject) -> None: ...
    async def config_revisions(self) -> list[ConfigRevision]: ...
    async def remember_event(self, event: GitLabEvent) -> bool: ...
    async def pending_events(self, limit: int) -> list[GitLabEvent]: ...
    async def finish_event(
        self, event_uuid: str, outcome: EventOutcome, job_id: str | None = None
    ) -> None: ...
    async def find_request(self, caller: str, key: str) -> IdempotentRequest | None: ...
    async def remember_request(self, request: IdempotentRequest, ttl: timedelta) -> IdempotentRequest: ...
    # housekeeping
    async def housekeep(self, cutoffs: HousekeepingCutoffs) -> HousekeepingReport: ...

    # the admin report: [start, end) in UTC; project_id None for all projects
    async def report_facts(self, start: datetime, end: datetime, project_id: int | None) -> ReportFacts: ...
    async def backup(self, day: str, keep: int) -> str | None: ...
    async def integrity_check(self) -> list[str]: ...
