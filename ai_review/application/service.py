"""The Tier 2 service core (design §5.3): gate checks, on-demand reviews, retries and ``/ai-review`` comments.

The REST layer (``ai_review/http``) authenticates the caller and turns these calls into HTTP; this module
decides. For a gate check it reads the MR's facts from GitLab — head, draft flag, labels, fork, the
reviewer's threads and summary note — and the MR's settings, **before** it calls the store, and hands the
store a pure ``GateDecider`` built from them (``gate_policy.gate_decider``; design §4.8). It is also the
supervisor's ``GateDeciders``: when an MR's active review ends, the next waiting check is decided from fresh
facts the same way.

GitLab is the reliable store; the service's database only queues work and keeps a history. So the MR's gate
state and findings are read from the summary note and the threads (design §4.5), a review's analyser reports
from its pipeline's artifacts when it runs (design §3.7), and a ``/ai-review`` comment from GitLab when it is
handled: the database keeps only a pointer to it, ``pending`` until handled, so a restart or a GitLab outage
in between delays the command but never loses it (design §5.3).
"""

import asyncio
import contextlib
import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any

from pydantic import TypeAdapter

from ai_review.application.gate_policy import GateFacts, failed_decider, gate_decider, plan_on_demand
from ai_review.application.question_handler import (
    QuestionSpec,
    QuestionStart,
    ask_text,
    config_to_json,
    post_reply,
    unanswered_asks,
)
from ai_review.application.review_orchestrator import awaiting_answer, blocker_accepted, report_failure
from ai_review.application.review_process import EffectiveConfig
from ai_review.application.user_messages import (
    command_message,
    failure_message,
    gate_message,
    question_message,
)
from ai_review.domain.failures import Failure, FailureKind
from ai_review.domain.findings import FindingState, Severity
from ai_review.domain.review_state import GateState, ReviewState
from ai_review.ports.config import MrSettings, MrSettingsProvider, SettingsInvalid
from ai_review.ports.gitlab import GitLabError, GitLabPort, MrRef, MrSnapshot, PipelineRef
from ai_review.ports.state import (
    EventOutcome,
    GateCheckRecord,
    GateDecider,
    GitLabEvent,
    MrStateStore,
    NewGateCheck,
    NewQuestion,
    NewReview,
    QuestionRecord,
    ReviewKind,
    ReviewRecord,
    ReviewStatus,
    StateStore,
    StateStoreError,
    Trigger,
)

log = logging.getLogger("ai_review.service")

DEVELOPER = 30  # GitLab access level
COMMAND = "/ai-review"
_FAILURE: TypeAdapter[Failure] = TypeAdapter(Failure)


class ServiceError(Exception):
    """A request the service refuses; the REST layer turns it into problem details (design §5.1)."""

    status = 400
    problem = "bad-request"

    def __init__(self, detail: str) -> None:
        super().__init__(detail)
        self.detail = detail


class NotFound(ServiceError):
    status, problem = 404, "not-found"


class Conflict(ServiceError):
    status, problem = 409, "conflict"


class NotAllowed(ServiceError):
    status, problem = 422, "review-not-allowed"


@dataclass(frozen=True)
class GateCheckRequest:
    mr: MrRef
    head_sha: str
    pipeline_id: int
    job_id: int
    pipeline_project_id: int  # the CI job's project: where its pipeline runs (a fork MR's: the fork)

    @property
    def pipeline(self) -> PipelineRef:
        return PipelineRef(project_id=self.pipeline_project_id, pipeline_id=self.pipeline_id)


@dataclass(frozen=True)
class ReviewRequest:
    mr: MrRef
    head_sha: str | None  # None: the MR's head now
    full: bool
    trigger: Trigger
    requested_by: str  # GitLab username, or 'project:<id>' for a CI job
    pipeline: PipelineRef | None = None  # the manual job's pipeline; None: the MR's head pipeline, if any


@dataclass(frozen=True)
class MrGate:
    """The MR's gate as the summary note records it (design §4.5)."""

    state: GateState
    gate_sha: str | None
    mode: str | None  # the MR's current settings; None when they cannot be read
    fail_on: Severity | None
    blocking_findings: tuple[str, ...]  # open findings at or above ``fail_on``


@dataclass(frozen=True)
class NoteEvent:
    """The parts of GitLab's Note Hook the service uses."""

    mr: MrRef
    discussion_id: str
    note_id: int
    user_id: int
    username: str
    text: str


def parse_note_event(payload: Mapping[str, Any]) -> NoteEvent | None:
    """A Note Hook on an MR whose comment starts with ``/ai-review``; None for anything else."""
    attributes = payload.get("object_attributes") or {}
    mr = payload.get("merge_request") or {}
    if payload.get("object_kind") != "note" or attributes.get("noteable_type") != "MergeRequest" or not mr:
        return None
    text = str(attributes.get("note") or "").strip()
    first = text.split(maxsplit=1)[0] if text else ""
    if first != COMMAND:
        return None
    user = payload.get("user") or {}
    try:
        return NoteEvent(
            mr=MrRef(project_id=int(mr["target_project_id"]), mr_iid=int(mr["iid"])),
            discussion_id=str(attributes["discussion_id"]),
            note_id=int(attributes["id"]),
            user_id=int(user["id"]),
            username=str(user["username"]),
            text=text,
        )
    except KeyError, TypeError, ValueError:
        return None


def _effective(settings: MrSettings, *, full: bool, again: bool = False) -> dict[str, Any]:
    """``again``: a review on request — on a commit already reviewed, the last range is reviewed again."""
    review = replace(settings.review, full=full or settings.review.full, again=again)
    return EffectiveConfig(review=review, gate=settings.gate).to_json()


@dataclass
class ReviewService:
    store: StateStore
    gitlab: GitLabPort  # the bot's client: reads, and replies to commands
    mr_state: MrStateStore
    settings: MrSettingsProvider
    notify: Callable[[], None] = lambda: None  # wakes the supervisor when a review or question was queued
    max_workspace_bytes: int = 2 * 1024**3  # review_process.max_workspace_mb, for question processes
    now: Callable[[], datetime] = field(default=lambda: datetime.now(UTC))
    _comments: asyncio.Lock = field(default_factory=asyncio.Lock)  # one round of pending comments at a time
    _touched: set[MrRef] = field(default_factory=set)  # MRs to look in for questions without a reply

    # ── gate checks ──────────────────────────────────────────────────────────

    async def create_gate_check(self, request: GateCheckRequest) -> GateCheckRecord:
        self.touch(request.mr)
        snapshot = await self.gitlab.get_merge_request(request.mr)
        check = NewGateCheck(
            mr=request.mr,
            head_sha=request.head_sha,
            pipeline_id=request.pipeline_id,
            job_id=request.job_id,
            pipeline_project_id=request.pipeline_project_id,
        )
        try:
            settings = await self.settings.for_mr(snapshot)
        except SettingsInvalid as error:
            failure = Failure(kind=FailureKind.INVALID_PROJECT_FILE, detail=error.detail)
            state = await self._state(snapshot.ref)
            record = await self.store.create_gate_check(
                check, failed_decider(_FAILURE.dump_python(failure, mode="json"), state)
            )
            if record.status == "finished":
                await self._report(snapshot, failure, reference=record.id)
            return record
        decide = await self._decider(snapshot, settings)
        record = await self.store.create_gate_check(check, decide)
        if record.review_id is not None:
            self.notify()
        return record

    async def decider_for(self, mr: MrRef) -> GateDecider | None:
        """The supervisor's ``GateDeciders``: a decider for the MR's next waiting check, from fresh facts."""
        snapshot = await self.gitlab.get_merge_request(mr)
        try:
            settings = await self.settings.for_mr(snapshot)
        except SettingsInvalid as error:
            failure = Failure(kind=FailureKind.INVALID_PROJECT_FILE, detail=error.detail)
            return failed_decider(_FAILURE.dump_python(failure, mode="json"), await self._state(mr))
        return await self._decider(snapshot, settings)

    async def _state(self, mr: MrRef) -> ReviewState | None:
        """The summary note's state block (rebuilt from the threads when it is missing or unreadable)."""
        threads = await self.gitlab.list_bot_threads(mr)
        return (await self.mr_state.load(mr, threads)).state

    async def _decider(self, snapshot: MrSnapshot, settings: MrSettings) -> GateDecider:
        threads = await self.gitlab.list_bot_threads(snapshot.ref)
        loaded = await self.mr_state.load(snapshot.ref, threads)
        refs = snapshot.diff_refs
        template = NewReview(
            mr=snapshot.ref,
            project_path=snapshot.target_project_path,
            head_sha=snapshot.head_sha,
            base_sha=refs.base_sha if refs else None,
            start_sha=refs.start_sha if refs else None,
            range_from_sha=None,
            kind=ReviewKind.FULL_REVIEW,
            trigger=Trigger.GATE_CHECK,
            requested_by="gate_check",
            adapter=settings.model.adapter,
            model=settings.model.model,
            config_revision=settings.config_revision,
            effective_config=_effective(settings, full=False),
        )
        return gate_decider(
            GateFacts(
                config=settings.gate,
                head_sha=snapshot.head_sha,
                draft=snapshot.draft,
                from_fork=snapshot.from_fork,
                state=loaded.state,
                blocker_accepted=blocker_accepted(loaded.state, threads, settings.gate),
                review=template,
                replied=awaiting_answer(loaded.state, threads),
            )
        )

    async def mr_gate(self, mr: MrRef) -> MrGate:
        """The MR's gate and its blocking findings, from the summary note; mode and threshold from the MR's
        current settings."""
        snapshot = await self.gitlab.get_merge_request(mr)
        state = await self._state(mr)
        try:
            gate = (await self.settings.for_mr(snapshot)).gate
            mode, fail_on = gate.mode, gate.fail_on
        except SettingsInvalid:
            mode, fail_on = None, None
        threshold = fail_on or Severity.CRITICAL
        blocking = tuple(
            sorted(
                finding_id
                for finding_id, f in (state.findings.items() if state else ())
                if f.state is FindingState.OPEN and f.severity.at_or_above(threshold)
            )
        )
        return MrGate(
            state=state.gate if state else GateState.NONE,
            gate_sha=state.gate_sha if state else None,
            mode=mode,
            fail_on=fail_on,
            blocking_findings=blocking,
        )

    async def summary_note_url(self, mr: MrRef) -> str | None:
        """The link to the MR's summary note, found in GitLab; None when the MR has none yet."""
        note = await self.gitlab.find_summary_note(mr)
        if note is None or note.hidden:  # nothing open: no note to link to
            return None
        snapshot = await self.gitlab.get_merge_request(mr)
        return f"{snapshot.web_url}#note_{note.note_id}"

    async def get_gate_check(self, check_id: str) -> GateCheckRecord:
        found = await self.store.get_gate_check(check_id)
        if found is None:
            raise NotFound(f"no gate check {check_id}")
        return found

    # ── reviews ──────────────────────────────────────────────────────────────

    async def create_review(self, request: ReviewRequest) -> ReviewRecord:
        """An on-demand review (never changes the gate): the active one when the MR already has one."""
        self.touch(request.mr)
        snapshot = await self.gitlab.get_merge_request(request.mr)
        if request.head_sha is not None and request.head_sha != snapshot.head_sha:
            raise Conflict(f"head_sha {request.head_sha[:12]} is no longer the MR's head")
        try:
            settings = await self.settings.for_mr(snapshot, full=request.full)
        except SettingsInvalid as error:
            failure = Failure(kind=FailureKind.INVALID_PROJECT_FILE, detail=error.detail)
            raise NotAllowed(failure_message(failure).text) from error
        plan = plan_on_demand(settings.gate)
        if plan.review is None:
            assert plan.message_id is not None
            raise NotAllowed(gate_message(plan.message_id).text)
        if snapshot.from_fork and settings.gate.forks == "off":
            raise NotAllowed(gate_message("gate.fork_off").text)
        threads = await self.gitlab.list_bot_threads(snapshot.ref)
        loaded = await self.mr_state.load(snapshot.ref, threads)
        reviewed = loaded.state.last_reviewed_sha if loaded.state is not None else None
        full = request.full or reviewed is None
        refs = snapshot.diff_refs
        review = await self.store.create_review(
            NewReview(
                mr=snapshot.ref,
                project_path=snapshot.target_project_path,
                head_sha=snapshot.head_sha,
                base_sha=refs.base_sha if refs else None,
                start_sha=refs.start_sha if refs else None,
                range_from_sha=None if full else reviewed,
                kind=ReviewKind.ON_DEMAND_FULL if request.full else ReviewKind.ON_DEMAND,
                trigger=request.trigger,
                requested_by=request.requested_by,
                adapter=settings.model.adapter,
                model=settings.model.model,
                config_revision=settings.config_revision,
                effective_config=_effective(settings, full=full, again=True),
                pipeline=request.pipeline or snapshot.head_pipeline,
            )
        )
        if review.created:
            self.notify()
        return review

    async def get_review(self, review_id: str) -> ReviewRecord:
        found = await self.store.get_review(review_id)
        if found is None:
            raise NotFound(f"no review {review_id}")
        return found

    async def retry(self, review_id: str, trigger: Trigger, requested_by: str) -> ReviewRecord:
        """A new attempt of a failed or partial review: it resumes at the first unfinished step."""
        await self.get_review(review_id)
        try:
            review = await self.store.requeue_review(review_id, trigger, requested_by)
        except StateStoreError as error:
            raise Conflict(str(error)) from error
        self.notify()
        return review

    # ── /ai-review comments ──────────────────────────────────────────────────

    async def receive_comment(self, event_uuid: str, event: NoteEvent) -> bool:
        """Record a delivered comment as a pointer, ``pending``; False when this delivery was seen before."""
        return await self.store.remember_event(
            GitLabEvent(
                event_uuid=event_uuid,
                event_kind="note",
                outcome=EventOutcome.PENDING,
                mr=event.mr,
                discussion_id=event.discussion_id,
                note_id=event.note_id,
            )
        )

    async def handle_pending(self, limit: int = 20) -> int:
        """Handle comments not handled yet, oldest first, each read from GitLab as it is now; returns how many
        were handled. One GitLab cannot answer for stays ``pending`` and is tried again next time."""
        async with self._comments:
            return await self._handle_round(limit)

    async def run_comments(self, stopping: Callable[[], bool], poll_s: float = 5.0) -> None:
        """Handle pending comments at start-up and then every ``poll_s`` seconds until ``stopping()``."""
        while not stopping():
            try:
                await self.handle_pending()
                async with self._comments:
                    await self.catch_up()
            except Exception:
                log.exception("pending /ai-review comments could not be handled")
            for _ in range(max(1, int(poll_s / 0.25))):
                if stopping():
                    return
                with contextlib.suppress(TimeoutError):
                    await asyncio.sleep(0.25)

    async def _handle_round(self, limit: int) -> int:
        handled = 0
        for pending in await self.store.pending_events(limit):
            try:
                outcome = await self._handle_pending(pending)
            except GitLabError as error:
                log.warning(
                    "/ai-review comment %s not handled yet: GitLab %s", pending.note_id, error.kind.value
                )
                continue
            except Exception:  # a bug: logged once, not retried for ever
                log.exception("/ai-review comment %s failed", pending.note_id)
                outcome = EventOutcome.IGNORED
            await self.store.finish_event(pending.event_uuid, outcome)
            handled += 1
        return handled

    async def _handle_pending(self, pending: GitLabEvent) -> EventOutcome:
        if pending.mr is None or pending.note_id is None or pending.discussion_id is None:
            return EventOutcome.IGNORED
        note = await self.gitlab.get_note(pending.mr, pending.note_id)
        if note is None or note.system:
            return EventOutcome.IGNORED  # deleted since: nothing to do
        text = note.body.strip()
        if (text.split(maxsplit=1)[0] if text else "") != COMMAND:
            return EventOutcome.IGNORED  # edited since: no longer a command
        event = NoteEvent(
            mr=pending.mr,
            discussion_id=pending.discussion_id,
            note_id=note.note_id,
            user_id=note.author_id,
            username=note.author_username,
            text=text,
        )
        outcome = await self.handle_command(event)
        log.info("/ai-review on MR !%s by %s: %s", event.mr.mr_iid, event.username, outcome)
        return EventOutcome(outcome)

    async def handle_command(self, event: NoteEvent) -> str:
        """Act on an ``/ai-review`` comment; returns the event's outcome (``queued``, ``ignored``,
        ``rejected``). Replies go into the comment's discussion."""
        self.touch(event.mr)
        access = await self.gitlab.get_member_access_level(event.mr.project_id, event.user_id)
        if access < DEVELOPER:
            await self._reply(event, command_message("command.refused").text)
            return "rejected"
        words = event.text.split(maxsplit=2)
        command = words[1].lower() if len(words) > 1 else ""
        if command in ("", "full"):
            request = ReviewRequest(
                mr=event.mr,
                head_sha=None,
                full=command == "full",
                trigger=Trigger.COMMENT,
                requested_by=event.username,
            )
            try:
                review = await self.create_review(request)
            except ServiceError as error:
                await self._reply(event, error.detail)
                return "rejected"
            if not review.created:
                await self._reply(event, command_message("command.already_running").text)
            return "queued"
        if command == "retry":
            last = await self.store.latest_review(event.mr)
            if last is None or last.status not in (ReviewStatus.FAILED, ReviewStatus.PARTIAL):
                await self._reply(event, command_message("command.nothing_to_retry").text)
                return "ignored"
            try:
                await self.retry(last.id, Trigger.COMMENT, event.username)
            except Conflict:
                await self._reply(event, command_message("command.already_running").text)
                return "ignored"
            return "queued"
        if command == "ask":
            return await self._ask(event)
        await self._reply(event, command_message("command.help").text)
        return "ignored"

    async def _reply(self, event: NoteEvent, text: str) -> None:
        """A reply under the comment, with its marker, never twice; the thread a reply to a plain comment
        makes is resolved (``question_handler.post_reply``)."""
        await post_reply(self.gitlab, event.mr, event.discussion_id, event.note_id, text)

    # ── questions (plan step 15) ─────────────────────────────────────────────

    async def _ask(self, event: NoteEvent) -> str:
        """Queue a question as a pointer to its comment; it is answered by a question process."""
        question = ask_text(event.text) or ""
        if not question:
            await self._reply(event, question_message("question.empty").text)
            return "ignored"
        await self.store.create_question(
            NewQuestion(
                mr=event.mr, discussion_id=event.discussion_id, note_id=event.note_id, asked_by=event.username
            )
        )
        self.notify()
        return "queued"

    async def prepare_question(self, question: QuestionRecord) -> QuestionStart:
        """The supervisor's ``QuestionPreparer``: may this question run now, and with what? Read from GitLab
        and the MR's settings when it starts, so a project switched off meanwhile is respected."""
        note = await self.gitlab.get_note(question.mr, question.note_id)
        if note is None or note.system or not ask_text(note.body):
            return QuestionStart()  # deleted or edited since
        snapshot = await self.gitlab.get_merge_request(question.mr)
        try:
            settings = await self.settings.for_mr(snapshot)
        except SettingsInvalid as error:
            failure = Failure(kind=FailureKind.INVALID_PROJECT_FILE, detail=error.detail)
            return QuestionStart(reply=failure_message(failure).text)
        plan = plan_on_demand(settings.gate)
        if plan.review is None:
            assert plan.message_id is not None
            return QuestionStart(reply=gate_message(plan.message_id).text)
        if snapshot.from_fork and settings.gate.forks == "off":
            return QuestionStart(reply=gate_message("gate.fork_off").text)
        question_text = ask_text(note.body) or ""
        limit = settings.question.max_question_chars  # review.questions: the project may change it
        if len(question_text) > limit:
            text = question_message("question.too_long", length=len(question_text), limit=limit).text
            return QuestionStart(reply=text)
        pipeline = snapshot.head_pipeline
        return QuestionStart(
            spec=QuestionSpec(
                question_id=question.id,
                project_id=question.mr.project_id,
                mr_iid=question.mr.mr_iid,
                discussion_id=question.discussion_id,
                note_id=question.note_id,
                config=config_to_json(settings.question),
                max_workspace_bytes=self.max_workspace_bytes,
                pipeline_project_id=pipeline.project_id if pipeline else None,
                pipeline_id=pipeline.pipeline_id if pipeline else None,
            )
        )

    def touch(self, mr: MrRef) -> None:
        """Something happened in this MR: look there for questions without a reply (``catch_up``)."""
        self._touched.add(mr)

    async def catch_up(self) -> int:
        """Handle ``/ai-review ask`` comments of the touched MRs that have no reply (their webhook never
        arrived, or the database lost their pointer); returns how many were handled. An MR GitLab cannot
        answer for now stays touched."""
        handled = 0
        bot: str | None = None
        for mr in list(self._touched):
            self._touched.discard(mr)
            try:
                bot = bot or (await self.gitlab.bot()).username
                discussions = await self.gitlab.list_discussions(mr)
                for discussion, note in unanswered_asks(discussions, bot, self.now()):
                    event = NoteEvent(
                        mr=mr,
                        discussion_id=discussion.discussion_id,
                        note_id=note.note_id,
                        user_id=note.author_id,
                        username=note.author_username,
                        text=note.body.strip(),
                    )
                    outcome = await self.handle_command(event)
                    log.info("question %s on MR !%s caught up: %s", note.note_id, mr.mr_iid, outcome)
                    handled += 1
            except GitLabError as error:
                log.warning("MR !%s not caught up: GitLab %s", mr.mr_iid, error.kind.value)
                self._touched.add(mr)
            except Exception:
                log.exception("MR !%s could not be caught up", mr.mr_iid)
        return handled

    async def _report(self, snapshot: MrSnapshot, failure: Failure, *, reference: str) -> None:
        threads = await self.gitlab.list_bot_threads(snapshot.ref)
        loaded = await self.mr_state.load(snapshot.ref, threads)
        await report_failure(
            self.gitlab, snapshot.ref, loaded.state, failure_message(failure, reference=reference)
        )
