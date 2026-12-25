"""The Tier 2 supervisor (design §4.7): the queue, one process per running review, and all writes.

The supervisor is the only part of the service that writes to the database and to GitLab. It starts the
oldest queued review whenever fewer than ``concurrency.max_reviews`` run, each in its own operating-system
process (``application/review_process.py``) with its own work directory, and handles what the process
reports: step outputs and token usage are saved as they arrive; the finished result is published (step 7,
``publish_result``) and the attempt finished together with the gate checks that waited for it; a failure is
put on the MR and leaves the gate unchanged. Then the MR's next waiting gate check is decided. A turn that
could not be given then (GitLab unreachable, or the service stopped in between) is given at start-up or at
the next poll.

Limits per process: over ``review_process.max_memory_mb`` or ``max_workspace_mb``, or still running when its
time limit plus a margin has passed, the process is stopped and the review fails with that reason; other
reviews carry on. A process that dies without a result is ``process_crashed``. A review a newer commit
superseded (``cancel_requested``) is told to stop at its next step boundary.

Start-up: attempts left running by a stopped service are marked interrupted and queued again; leftover work
directories are deleted. Shutdown (SIGTERM → ``drain``): no new reviews start; each process finishes its
current step, then stops; after the grace period the rest are killed. Their attempts stay ``running`` in the
database, so the next start resumes them from their last saved step.
"""

import asyncio
import contextlib
import json
import logging
import os
import shutil
import signal
import sys
from collections.abc import AsyncIterator, Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Protocol

from ai_review.application.budget_guard import reservation
from ai_review.application.question_handler import QuestionRunner
from ai_review.application.review_orchestrator import PublishedResult, publish_result, report_failure
from ai_review.application.review_process import (
    FAILURE,
    MAX_LINE_BYTES,
    EffectiveConfig,
    JobSpec,
    SavedStep,
    encode,
)
from ai_review.application.steps.model import EngineResult
from ai_review.application.user_messages import failure_message
from ai_review.domain.failures import BatchRef, Failure, FailureKind, ReviewStep
from ai_review.domain.review_state import GateDecision, GateOutcome
from ai_review.domain.secrets import SecretValue
from ai_review.domain.verdict import Verdict
from ai_review.ports.gitlab import BotThread, GitLabError, GitLabPort, MrRef
from ai_review.ports.state import (
    AttemptOutcome,
    AttemptRecord,
    CandidateState,
    GateDecider,
    GateResult,
    JobKind,
    JobRef,
    MrStateStore,
    ReviewFinding,
    ReviewKind,
    ReviewOutcome,
    ReviewRecord,
    StateStore,
    StepRecord,
    StepStatus,
    TokenAmounts,
    UsageRecord,
    budget_day,
    reset_text,
)

log = logging.getLogger("ai_review.supervisor")


@dataclass(frozen=True)
class SupervisorSettings:
    max_reviews: int  # concurrency.max_reviews
    max_memory_bytes: int  # review_process.max_memory_mb
    max_workspace_bytes: int  # review_process.max_workspace_mb
    work_dir: Path  # AI_REVIEW_WORK_DIR: one directory per running review, <work_dir>/<review id>
    grace_s: float = 30.0  # how long a draining process may take to finish its step
    time_margin_s: float = 300.0  # a review's own time limit stops it; the supervisor's limit comes later
    poll_s: float = 1.0  # how often limits and the queue are checked
    daily_limit: TokenAmounts | None = None  # budget.daily (plan step 17 reserves against it)
    resets_at: str = "00:00Z"
    # the secrets a review process needs (GitLab tokens, model key), given on its stdin with the job spec
    child_secrets: Mapping[str, SecretValue] = field(default_factory=dict, repr=False)


def spec_message(spec: Any, secrets: Mapping[str, SecretValue]) -> dict[str, Any]:
    """The first line for a child: its spec and, revealed only here, its secrets (design §8.8)."""
    message: dict[str, Any] = spec.model_dump(mode="json")
    message["secrets"] = {name: value.reveal() for name, value in secrets.items()}
    return message


class ChildProcess(Protocol):
    @property
    def pid(self) -> int: ...

    async def send(self, message: Mapping[str, Any]) -> None: ...

    def messages(self) -> AsyncIterator[dict[str, Any]]: ...

    def kill(self) -> None: ...

    async def wait(self) -> int: ...


class Launcher(Protocol):
    async def start(self, job_id: str, work_dir: Path) -> ChildProcess: ...


class GateDeciders(Protocol):
    """Builds the gate decider for an MR's waiting check (plan step 14: GitLab facts and the MR's
    settings, fetched before the store is called). None: it cannot be decided now; the check waits."""

    async def decider_for(self, mr: MrRef) -> GateDecider | None: ...


MemoryReader = Callable[[int], int | None]  # pid → resident memory in bytes; None: unknown


def proc_memory(pid: int) -> int | None:
    """Resident memory of a process, from ``/proc/<pid>/status`` (Linux); None elsewhere or when gone."""
    try:
        with open(f"/proc/{pid}/status", "rb") as status:
            for line in status:
                if line.startswith(b"VmRSS:"):
                    return int(line.split()[1]) * 1024
    except OSError:
        return None
    return None


def directory_size(path: Path) -> int:
    total = 0
    with contextlib.suppress(OSError):
        for entry in os.scandir(path):
            with contextlib.suppress(OSError):
                if entry.is_dir(follow_symlinks=False):
                    total += directory_size(Path(entry.path))
                else:
                    total += entry.stat(follow_symlinks=False).st_size
    return total


class _Subprocess:
    def __init__(self, process: asyncio.subprocess.Process) -> None:
        self._process = process

    @property
    def pid(self) -> int:
        return self._process.pid

    async def send(self, message: Mapping[str, Any]) -> None:
        stdin = self._process.stdin
        if stdin is None or stdin.is_closing():
            return
        with contextlib.suppress(ConnectionError):
            stdin.write(encode(message))
            await stdin.drain()

    async def messages(self) -> AsyncIterator[dict[str, Any]]:
        assert self._process.stdout is not None
        while line := await self._process.stdout.readline():
            try:
                found = json.loads(line)
            except ValueError:
                log.warning("review process %s wrote a line that is not a message", self.pid)
                continue
            if isinstance(found, dict):
                yield found

    def kill(self) -> None:
        with contextlib.suppress(ProcessLookupError):
            self._process.kill()

    async def wait(self) -> int:
        return await self._process.wait()


class SubprocessLauncher:
    """Starts ``argv`` (default: this Python running ``ai-review review-process``) with the service's
    environment, ``AI_REVIEW_WORK_DIR`` set to the review's own directory, and ``extra_env``."""

    def __init__(
        self,
        argv: Sequence[str] | None = None,
        extra_env: Mapping[str, str] | None = None,
        hidden: Collection[str] = (),
    ) -> None:
        self.argv = list(argv or [sys.executable, "-m", "ai_review.cli", "review-process"])
        self.hidden = frozenset(hidden)
        self.extra_env = dict(extra_env or {})

    async def start(self, job_id: str, work_dir: Path) -> ChildProcess:
        # secret names are left out: a child gets its secrets on stdin, never in its environment (§8.8)
        inherited = {k: v for k, v in os.environ.items() if k not in self.hidden}
        env = {**inherited, **self.extra_env, "AI_REVIEW_WORK_DIR": str(work_dir)}
        process = await asyncio.create_subprocess_exec(
            *self.argv,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            env=env,
            limit=MAX_LINE_BYTES,
        )
        return _Subprocess(process)


@dataclass
class _Run:
    attempt: AttemptRecord
    child: ChildProcess | None = None
    step: ReviewStep = ReviewStep.PREPARE
    batch: BatchRef | None = None
    stopped_for: Failure | None = None  # set when the supervisor stopped the process over a limit
    used: TokenAmounts = field(
        default_factory=lambda: TokenAmounts(0, 0)
    )  # this attempt's tokens so far, from its usage messages
    ended: dict[str, Any] | None = None  # the process's last word: result, failure, superseded, stopped
    cancel_sent: bool = False
    task: asyncio.Task[None] | None = field(default=None, repr=False)


class Supervisor:
    def __init__(
        self,
        *,
        store: StateStore,
        gitlab: GitLabPort,
        mr_state: MrStateStore,
        launcher: Launcher,
        settings: SupervisorSettings,
        deciders: GateDeciders,
        now: Callable[[], datetime],
        memory_of: MemoryReader = proc_memory,
        questions: QuestionRunner | None = None,
        on_mr_activity: Callable[[MrRef], None] = lambda mr: None,
    ) -> None:
        self.store = store
        self.gitlab = gitlab
        self.mr_state = mr_state
        self.launcher = launcher
        self.settings = settings
        self.deciders = deciders
        self.now = now
        self.memory_of = memory_of
        self.questions = questions  # plan step 15: question processes, beside the reviews
        self.on_mr_activity = on_mr_activity  # a review of the MR ended: look there for unanswered questions
        if questions is not None:
            questions.changed = self.notify
        self.running: dict[str, _Run] = {}
        self._draining = False
        self._wake = asyncio.Event()
        self.drained = asyncio.Event()
        self._drain_task: asyncio.Task[None] | None = None
        self._signal_restore: Callable[[], object] | None = None

    # ── lifecycle ────────────────────────────────────────────────────────────

    async def start(self) -> list[str]:
        """Start-up recovery: interrupted attempts queued again, leftover work directories deleted."""
        requeued = await self.store.requeue_interrupted()
        self.settings.work_dir.mkdir(parents=True, exist_ok=True)
        for leftover in self.settings.work_dir.iterdir():
            if leftover.name.startswith(("rev_", "q_")):
                await asyncio.to_thread(shutil.rmtree, leftover, True)
        if requeued:
            log.info("resuming %d interrupted reviews: %s", len(requeued), ", ".join(requeued))
        return requeued

    @property
    def draining(self) -> bool:
        return self._draining

    def notify(self) -> None:
        """A review was queued: look at the queue now rather than at the next poll."""
        self._wake.set()

    async def run(self) -> None:
        """Start queued reviews until ``drain`` is called."""
        while not self._draining:
            await self.give_waiting_turns()
            await self.fill()
            if self.questions is not None:
                await self.questions.fill()
            self._wake.clear()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._wake.wait(), self.settings.poll_s)

    async def fill(self) -> int:
        """Start queued reviews while fewer than ``max_reviews`` run; returns how many started."""
        started = 0
        while not self._draining and len(self.running) < self.settings.max_reviews:
            attempt = await self.store.start_next_attempt(
                self.settings.max_reviews, self._day(), self.settings.daily_limit, self.settings.resets_at
            )
            if attempt is None:
                break
            if attempt.budget_exhausted:
                reset = reset_text(self.settings.resets_at)
                await self._report(attempt.review, Failure(kind=FailureKind.DAILY_BUDGET, detail=reset))
                await self._next_check(attempt.review.mr)
                continue
            run = _Run(attempt)
            self.running[attempt.review.id] = run
            mr = attempt.review.mr
            log.info("review %s of MR %s!%s started (attempt %s)",
                     attempt.review.id, mr.project_id, mr.mr_iid, attempt.attempt_no)  # fmt: skip
            run.task = asyncio.create_task(self._run(run), name=f"review {attempt.review.id}")
            started += 1
        return started

    async def drain(self, grace_s: float | None = None) -> None:
        """SIGTERM: start nothing new; every process finishes its current step and stops; after the grace
        period the rest are killed. Their attempts stay running and resume at the next start."""
        self._draining = True
        self._wake.set()
        if self.questions is not None:
            await self.questions.drain(grace_s)
        runs = list(self.running.values())
        for run in runs:
            if run.child is not None:
                await run.child.send({"type": "drain"})
        tasks = [run.task for run in runs if run.task is not None]
        if not tasks:
            return
        _, pending = await asyncio.wait(tasks, timeout=self.settings.grace_s if grace_s is None else grace_s)
        for run in runs:
            if run.task in pending and run.child is not None:
                log.warning("review %s did not stop within the grace period; killed", run.attempt.review.id)
                run.child.kill()
        if pending:
            await asyncio.wait(pending)

    def install_signal_handlers(self) -> None:
        """SIGTERM (the platform stopping the container) → ``drain``. Uses the event loop's handler where
        there is one (Linux), else ``signal.signal``. ``drained`` is set when the drain has finished."""
        loop = asyncio.get_running_loop()

        def on_term() -> None:
            if self._drain_task is None:
                log.info("SIGTERM: draining")
                self._drain_task = loop.create_task(self._drain_then_signal())

        try:
            loop.add_signal_handler(signal.SIGTERM, on_term)
            self._signal_restore = lambda: loop.remove_signal_handler(signal.SIGTERM)
        except NotImplementedError:  # no loop signal handlers (Windows)
            previous = signal.signal(signal.SIGTERM, lambda *_: loop.call_soon_threadsafe(on_term))
            self._signal_restore = lambda: signal.signal(signal.SIGTERM, previous)

    def request_drain(self) -> None:
        """Drain as SIGTERM does — for a restart with a new configuration (design §5.4); ``drained`` is set
        when it has finished. Asking twice changes nothing."""
        if self._drain_task is None:
            self._drain_task = asyncio.get_running_loop().create_task(self._drain_then_signal())

    def remove_signal_handlers(self) -> None:
        if self._signal_restore is not None:
            self._signal_restore()
            self._signal_restore = None

    async def _drain_then_signal(self) -> None:
        await self.drain()
        self.drained.set()

    async def wait_idle(self) -> None:
        """Until no review runs (tests and drain)."""
        while self.running:
            await asyncio.wait([r.task for r in self.running.values() if r.task is not None])

    # ── one attempt ──────────────────────────────────────────────────────────

    async def _run(self, run: _Run) -> None:
        review = run.attempt.review
        work = self.settings.work_dir / review.id
        try:
            work.mkdir(parents=True, exist_ok=True)
            steps = await self.store.load_steps(review.id)
            spec = JobSpec(
                review_id=review.id,
                attempt_no=run.attempt.attempt_no,
                project_id=review.mr.project_id,
                mr_iid=review.mr.mr_iid,
                head_sha=review.head_sha,
                effective_config=dict(review.effective_config),
                max_workspace_bytes=self.settings.max_workspace_bytes,
                pipeline_project_id=review.pipeline.project_id if review.pipeline else None,
                pipeline_id=review.pipeline.pipeline_id if review.pipeline else None,
                saved=[
                    SavedStep(step=s.step, part=s.part_no, digest=s.input_digest, output=dict(s.output))
                    for s in steps
                    if s.status is StepStatus.SUCCEEDED and s.output is not None
                ],
            )
            run.child = await self.launcher.start(review.id, work)
            await run.child.send(spec_message(spec, self.settings.child_secrets))
            if self._draining:
                await run.child.send({"type": "drain"})
            monitor = asyncio.create_task(self._watch(run))
            try:
                async for message in run.child.messages():
                    await self._handle(run, message)
                await run.child.wait()
            finally:
                monitor.cancel()
            await self._conclude(run)
        except Exception:
            log.exception("supervising review %s failed", review.id)
            if run.child is not None:
                run.child.kill()
            await self._finish_failed(run, Failure(kind=FailureKind.INTERNAL, step=run.step))
        finally:
            await asyncio.to_thread(shutil.rmtree, work, True)
            self.running.pop(review.id, None)
            self._wake.set()
            # after the status is written: a line to wait for, where nothing else marks the end
            ended = await self.store.get_review(review.id)
            log.info("review %s ended: %s", review.id, ended.status.value if ended else "gone")

    async def _handle(self, run: _Run, message: Mapping[str, Any]) -> None:
        review, kind = run.attempt.review, message.get("type")
        if kind == "progress":
            run.step = ReviewStep(message["step"])
            batch = message.get("batch")
            run.batch = BatchRef(number=batch[0], total=batch[1]) if batch else None
        elif kind == "step":
            await self.store.save_step(
                review.id,
                StepRecord(
                    step=message["step"],
                    part_no=message["part"],
                    attempt_no=run.attempt.attempt_no,
                    status=StepStatus.SUCCEEDED,
                    input_digest=message["digest"],
                    output=message["output"],
                ),
            )
        elif kind == "reserve":
            await self._reserve(run, message)
        elif kind == "usage":
            run.used = TokenAmounts(
                run.used.input_tokens + int(message["input_tokens"]),
                run.used.output_tokens + int(message["output_tokens"]),
            )
            await self.store.record_usage(
                UsageRecord(
                    job=JobRef(JobKind.REVIEW, review.id, run.attempt.attempt_no),
                    call_no=message["call_no"],
                    step=message["step"],
                    part_no=message["part"],
                    provider=message["provider"],
                    model=message["model"],
                    input_tokens=message["input_tokens"],
                    output_tokens=message["output_tokens"],
                    cached_input_tokens=message.get("cached_input_tokens", 0),
                    latency_ms=message.get("latency_ms"),
                    provider_request_id=message.get("provider_request_id"),
                    usage_day=self._day(),
                )
            )
        elif kind in ("result", "failure", "superseded", "stopped"):
            run.ended = dict(message)
        else:
            log.warning("review %s: unknown message %r", review.id, kind)

    async def _reserve(self, run: _Run, message: Mapping[str, Any]) -> None:
        """Triage and context are done: hold the day's budget for the rest of the review (design §4.4) —
        what it used so far plus its estimate times 1.3, capped at its own limit — in one locked transaction,
        or refuse."""
        review = run.attempt.review
        config = EffectiveConfig.from_json(review.effective_config).review
        amount = TokenAmounts(
            reservation(run.used.input_tokens, int(message["input_tokens"]), config.max_input_tokens),
            reservation(run.used.output_tokens, int(message["output_tokens"]), config.max_output_tokens),
        )
        granted = self.settings.daily_limit is None or await self.store.reserve_budget(
            JobRef(JobKind.REVIEW, review.id, run.attempt.attempt_no),
            amount,
            self.settings.daily_limit,
            self._day(),
        )
        assert run.child is not None
        if granted:
            await run.child.send(
                {
                    "type": "reserved",
                    "input_tokens": amount.input_tokens,
                    "output_tokens": amount.output_tokens,
                }
            )
        else:
            log.info("review %s: the daily budget cannot hold %s", review.id, amount)
            await run.child.send({"type": "refused", "detail": reset_text(self.settings.resets_at)})

    async def _watch(self, run: _Run) -> None:
        """Limits: memory, workspace, time; and a cancel the database asks for."""
        review = run.attempt.review
        settings = self.settings
        config = EffectiveConfig.from_json(review.effective_config).review
        deadline = asyncio.get_running_loop().time() + config.timeout_min * 60 + settings.time_margin_s
        work = settings.work_dir / review.id
        assert run.child is not None
        while True:
            await asyncio.sleep(settings.poll_s)
            memory = self.memory_of(run.child.pid)
            if memory is not None and memory > settings.max_memory_bytes:
                return self._stop(run, FailureKind.MEMORY_LIMIT)
            if await asyncio.to_thread(directory_size, work) > settings.max_workspace_bytes:
                return self._stop(run, FailureKind.WORKSPACE_LIMIT)
            if asyncio.get_running_loop().time() > deadline:
                return self._stop(run, FailureKind.PROCESS_CRASHED, "it did not stop at its time limit")
            if not run.cancel_sent:
                current = await self.store.get_review(review.id)
                if current is not None and current.cancel_requested:
                    run.cancel_sent = True
                    await run.child.send({"type": "cancel"})

    def _stop(self, run: _Run, kind: FailureKind, detail: str | None = None) -> None:
        batch = run.batch if run.step is ReviewStep.BATCH_REVIEW else None
        run.stopped_for = Failure(kind=kind, step=run.step, batch=batch, detail=detail)
        log.warning("review %s stopped: %s", run.attempt.review.id, kind.value)
        assert run.child is not None
        run.child.kill()

    async def _conclude(self, run: _Run) -> None:
        review, ended = run.attempt.review, run.ended or {}
        kind = ended.get("type")
        if run.stopped_for is not None:
            await self._finish_failed(run, run.stopped_for)
        elif kind == "result":
            await self._publish(run, EngineResult.model_validate(ended["engine"]))
        elif kind == "failure":
            await self._finish_failed(run, FAILURE.validate_python(ended["failure"]))
        elif kind == "superseded" or (kind == "stopped" and ended.get("reason") == "cancel"):
            await self.store.finish_attempt(
                review.id,
                ReviewOutcome(
                    attempt=AttemptOutcome.SUPERSEDED,
                    gate=GateResult(outcome=GateOutcome.PASS),
                ),
            )
            await self._next_check(review.mr)
        elif kind == "stopped" or self._draining:
            log.info("review %s stopped for the shutdown; it resumes at the next start", review.id)
        else:
            batch = run.batch if run.step is ReviewStep.BATCH_REVIEW else None
            await self._finish_failed(
                run, Failure(kind=FailureKind.PROCESS_CRASHED, step=run.step, batch=batch)
            )

    # ── outcomes ─────────────────────────────────────────────────────────────

    async def _publish(self, run: _Run, engine: EngineResult) -> None:
        review = run.attempt.review
        effective = EffectiveConfig.from_json(review.effective_config)
        changes_gate = await self._changes_gate(review)
        try:
            snapshot = await self.gitlab.get_merge_request(review.mr)
            result = await publish_result(
                gitlab=self.gitlab,
                store=self.mr_state,
                snapshot=snapshot,
                engine=engine,
                config=effective.review,
                gate_config=effective.gate,
                changes_gate=changes_gate,
            )
            threads: dict[str, BotThread] = {
                t.finding_id: t for t in await self.gitlab.list_bot_threads(review.mr)
            }
        except GitLabError as error:
            from ai_review.application.user_messages import failure_of

            await self._finish_failed(run, failure_of(error, step=ReviewStep.PUBLISH), report=False)
            return
        # the MR's findings and gate are in the summary note publish_result just wrote (design §4.5); the
        # database keeps only this review's own record
        findings = [
            ReviewFinding(
                finding_id=f.id,
                severity=f.finding().severity,
                category=f.category,
                component=f.component,
                file_path=f.file,
                line=f.line,
                title=f.title,
                state=CandidateState.PUBLISHED if f.id in threads else CandidateState.CONFIRMED,
                body=f.model_dump(mode="json"),
                discussion_id=threads[f.id].discussion_id if f.id in threads else None,
            )
            for f in engine.verify.confirmed
        ]
        verdict = result.verdict
        partial = engine.partial is not None
        await self.store.finish_attempt(
            review.id,
            ReviewOutcome(
                attempt=AttemptOutcome.PARTIAL if partial else AttemptOutcome.SUCCEEDED,
                verdict=verdict.verdict.value,
                failure=None
                if result.partial_failure is None
                else FAILURE.dump_python(result.partial_failure, mode="json"),
                result=review_result(engine, result),
                findings=findings,
                gate=GateResult(outcome=verdict.outcome),
            ),
        )
        await self._next_check(review.mr)

    async def _changes_gate(self, review: ReviewRecord) -> bool:
        """Only a gate check's own review (not an advisory fork review) changes the gate."""
        if review.kind in (ReviewKind.ON_DEMAND, ReviewKind.ON_DEMAND_FULL):
            return False
        if not review.requested_by.startswith("gate_check:"):
            return False
        check = await self.store.get_gate_check(review.requested_by.removeprefix("gate_check:"))
        return check is not None and check.decision is not GateDecision.FORK

    async def _finish_failed(self, run: _Run, failure: Failure, *, report: bool = True) -> None:
        review = run.attempt.review
        if report:
            await self._report(review, failure)
        data = FAILURE.dump_python(failure, mode="json")
        current = await self.store.get_review(review.id)
        if current is not None and current.status.value == "running":
            await self.store.finish_attempt(
                review.id,
                ReviewOutcome(
                    attempt=AttemptOutcome.FAILED,
                    verdict=Verdict.ERROR.value,
                    failure=data,
                    gate=GateResult(outcome=GateOutcome.ERROR, failure=data),
                ),
            )
        await self._next_check(review.mr)

    async def _report(self, review: ReviewRecord, failure: Failure) -> None:
        """Put the failure message on top of the MR's summary note (design §6.1); GitLab down: log only."""
        message = failure_message(failure, reference=review.id)
        try:
            threads = await self.gitlab.list_bot_threads(review.mr)
            loaded = await self.mr_state.load(review.mr, threads)
            await report_failure(self.gitlab, review.mr, loaded.state, message)
        except GitLabError as error:
            log.warning(
                "review %s: the failure message could not be posted (%s)", review.id, error.kind.value
            )

    async def give_waiting_turns(self) -> None:
        """Waiting checks whose turn was missed (design §4.7) get it now; a failure is tried again at the
        next poll."""
        try:
            missed = await self.store.mrs_awaiting_turn()
        except Exception:
            log.exception("the waiting gate checks could not be read")
            return
        for mr in missed:
            if self._draining:
                return
            await self._next_check(mr)

    async def _next_check(self, mr: MrRef) -> None:
        """The MR's active review ended: its next waiting gate check gets its turn (design §4.7)."""
        self.on_mr_activity(mr)
        try:
            decide = await self.deciders.decider_for(mr)
        except Exception:
            log.exception("the gate decider for MR !%s could not be built", mr.mr_iid)
            return
        if decide is not None:
            await self.store.decide_waiting_check(mr, decide)
            self._wake.set()

    def _day(self) -> str:
        return budget_day(self.now(), self.settings.resets_at)


CHANGE_COUNTS = {
    "new": "new",
    "reappeared": "new",
    "still_open": "still_open",
    "fixed": "fixed",
    "accepted": "accepted",
    "obsolete": "obsolete",
}


def review_result(engine: EngineResult, published: PublishedResult) -> dict[str, Any]:
    """What the API shows of a finished review (design §5.3, the review resource)."""
    counts = dict.fromkeys(("new", "still_open", "fixed", "accepted", "obsolete"), 0)
    for change in published.published.plan.changes.values():
        if change in CHANGE_COUNTS:
            counts[CHANGE_COUNTS[change]] += 1
    open_counts = dict.fromkeys(("critical", "high", "medium", "low"), 0)
    for tracked in published.published.state.findings.values():
        if tracked.state.value == "open":
            open_counts[tracked.severity.value] += 1
    scope = engine.scope
    return {
        "message": published.message.text,
        "blocking": published.verdict.blocking,
        "open_above_threshold": published.verdict.open_above_threshold,
        "confirmed": len(engine.verify.confirmed),
        "findings": counts,
        "counts_open": open_counts,
        "scope": None
        if scope is None
        else {
            "affected": [c.component for c in scope.affected],
            "excluded": [c.component for c in scope.excluded],
        },
        "range": {"from": engine.prepared.base_sha, "to": engine.prepared.head_sha},
    }
