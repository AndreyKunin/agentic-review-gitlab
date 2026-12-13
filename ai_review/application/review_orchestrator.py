"""Runs the review steps in order (design §4.3): prepare, filter and compress, triage, gather context, review
(with its child agents), verify, judge people's reasons for resolving threads; then publish.

Steps 1-5 save their output with a digest of their inputs in a ``StepCache`` (child agents' answers per
question); on a resumed review an output is reused only if its digest still matches, otherwise the step runs
again (design §4.7). Tier 1 uses a cache that lives only for the run; Tier 2 keeps it in the database. Step 0
only reads, so it always runs.
"""

import dataclasses
import hashlib
import json
from collections.abc import Awaitable, Callable, Collection, Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, Protocol

from pydantic import BaseModel, ValidationError

from ai_review.application import progress
from ai_review.application.agent_loop import STEP_LABEL
from ai_review.application.budget_guard import ReviewBudget, ReviewLimitReached
from ai_review.application.gate import GateVerdict, blocking_findings
from ai_review.application.gate import decide as gate_decide
from ai_review.application.gate_policy import plan_gate_check, plan_on_demand
from ai_review.application.steps import EngineContext, LimitedAdapter, SubmissionFactory, ToolFactory
from ai_review.application.steps.context import gather
from ai_review.application.steps.filter import filter_and_compress
from ai_review.application.steps.investigate import Investigations
from ai_review.application.steps.model import (
    CompressedChange,
    EngineResult,
    ExpansionData,
    GatheredContext,
    PartialReview,
    ReviewResult,
    ScopeResult,
    TokenEstimate,
    TriageResult,
    UsageData,
    VerifyResult,
)
from ai_review.application.steps.prepare import prepare
from ai_review.application.steps.publish import PublishOutcome, publish
from ai_review.application.steps.replies import judge_replies
from ai_review.application.steps.review import estimate, review_request
from ai_review.application.steps.review import review as review_step
from ai_review.application.steps.triage import triage
from ai_review.application.steps.verify import verify
from ai_review.application.threads import ThreadPlan, ThreadRules, needs_judgment
from ai_review.application.user_messages import (
    Message,
    failure_message,
    failure_of,
    gate_message,
    partial_message,
    verdict_message,
)
from ai_review.domain.failures import BatchRef, Failure, FailureKind, ReviewStep
from ai_review.domain.findings import FindingState
from ai_review.domain.reports import entries_of, entry_line
from ai_review.domain.review_state import MAX_UNREAD, GateDecision, GateOutcome, GateState, ReviewState
from ai_review.domain.scope import ToolScope
from ai_review.domain.verdict import Verdict
from ai_review.ports.clock import Clock
from ai_review.ports.config import GateConfig, ReviewConfig
from ai_review.ports.gitlab import BotThread, GitLabError, GitLabPort, MrRef, MrSnapshot
from ai_review.ports.llm import LlmAdapter
from ai_review.ports.state import LoadedState, MrStateStore
from ai_review.ports.tools import AnalyserReport, ReviewRange
from ai_review.ports.workspace import Workspace, WorkspaceError, WorkspaceErrorKind, WorkspacePort


class StepCache(Protocol):
    def get(self, step: str, part: int) -> tuple[str, dict[str, Any]] | None: ...  # (digest, output)

    def put(self, step: str, part: int, digest: str, output: dict[str, Any]) -> None: ...


class MemoryStepCache:
    def __init__(self) -> None:
        self.rows: dict[tuple[str, int], tuple[str, dict[str, Any]]] = {}

    def get(self, step: str, part: int) -> tuple[str, dict[str, Any]] | None:
        return self.rows.get((step, part))

    def put(self, step: str, part: int, digest: str, output: dict[str, Any]) -> None:
        self.rows[(step, part)] = (digest, output)


def digest(*inputs: Any) -> str:
    """SHA-256 of the inputs as canonical JSON (pydantic models by their JSON form)."""

    def plain(value: Any) -> Any:
        if isinstance(value, BaseModel):
            return value.model_dump(mode="json")
        if isinstance(value, (list, tuple)):
            return [plain(v) for v in value]
        if isinstance(value, (set, frozenset)):
            return sorted(plain(v) for v in value)
        if isinstance(value, dict):
            return {str(k): plain(v) for k, v in value.items()}
        return value

    text = json.dumps([plain(v) for v in inputs], sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(text.encode()).hexdigest()


async def _cached[M: BaseModel](
    cache: StepCache,
    step: str,
    part: int,
    key: str,
    model: type[M],
    run: Callable[[], Awaitable[M]],
    save: Callable[[M], bool] = lambda output: True,
) -> M:
    """The saved output when its digest matches; else run the step and save it (unless ``save`` says no).
    An output saved by an older version that no longer fits the model is run again."""
    saved = cache.get(step, part)
    if saved is not None and saved[0] == key:
        try:
            return model.model_validate(saved[1])
        except ValidationError:
            pass
    output = await run()
    if save(output):
        cache.put(step, part, key, output.model_dump(mode="json"))
    return output


class StepFailed(Exception):
    """A step failed; ``__cause__`` is the error. Carries where, for the failure message (design §6.1)."""

    def __init__(self, step: ReviewStep, batch: BatchRef | None = None) -> None:
        where = f"{step.value}" + (f" (batch {batch.number} of {batch.total})" if batch else "")
        super().__init__(f"step {where} failed")
        self.step = step
        self.batch = batch


type StepObserver = Callable[[ReviewStep, BatchRef | None], None]

# Where the review is: set while a step (or batch) runs, so a Tier 2 review process can report its progress
# and attribute each LLM call's usage to its step (application/review_process.py). Tasks copy it.
CURRENT_STEP: ContextVar[tuple[ReviewStep, BatchRef | None] | None] = ContextVar(
    "ai_review_step", default=None
)
STEP_OBSERVER: ContextVar[StepObserver | None] = ContextVar("ai_review_step_observer", default=None)


def _label(step: ReviewStep, batch: BatchRef | None) -> str:
    """The step's name in the log's call lines: ``review``, ``investigate 2``."""
    return step.value + (f" {batch.number}" if batch is not None else "")


@contextmanager
def _attributed(step: ReviewStep, batch: BatchRef | None) -> Iterator[None]:
    """Calls made inside are recorded as ``step`` (part ``batch``), without turning errors into StepFailed:
    a child agent's failure is its answer, not the review's (plan R5)."""
    token = CURRENT_STEP.set((step, batch))
    label = STEP_LABEL.set(_label(step, batch))
    observer = STEP_OBSERVER.get()
    if observer is not None:
        observer(step, batch)
    try:
        yield
    finally:
        STEP_LABEL.reset(label)
        CURRENT_STEP.reset(token)


async def _in[T](step: ReviewStep, run: Callable[[], Awaitable[T]], batch: BatchRef | None = None) -> T:
    """Run a step; any error but the per-review limit becomes ``StepFailed`` naming the step."""
    token = CURRENT_STEP.set((step, batch))
    label = STEP_LABEL.set(_label(step, batch))
    observer = STEP_OBSERVER.get()
    if observer is not None:
        observer(step, batch)
    try:
        return await run()
    except ReviewLimitReached, StepFailed:
        raise
    except Exception as error:
        raise StepFailed(step, batch) from error
    finally:
        STEP_LABEL.reset(label)
        CURRENT_STEP.reset(token)


ALREADY_REPORTED_LINES = 200  # analyser entries told to triage and the review


def _config_inputs(config: ReviewConfig) -> dict[str, Any]:
    """The settings whose change makes saved step outputs stale."""
    return {
        "model": config.model,
        "verifier_model": config.verifier_model,
        "focus": config.focus,
        "instructions": config.instructions,
        "components": [(c.name, c.paths, c.depends_on) for c in config.components],
        "engine": (
            config.triage_model,
            config.max_turns,
            config.max_file_diff_lines,
            config.max_review_diff_tokens,
            config.investigations,
            config.verify,
        ),
    }


def mr_text(snapshot: MrSnapshot) -> str:
    """The MR's title and description, for triage (data, never instructions)."""
    return snapshot.title + (f"\n\n{snapshot.description}" if snapshot.description.strip() else "")


def already_reported(reports: Sequence[AnalyserReport]) -> str:
    """What the pipeline's analysers found, one line per entry (design §4.3: never repeated by the review)."""
    lines = []
    for report in reports:
        entries = entries_of(report.format, report.content)
        lines += [entry_line(e) for e in entries or ()]
    return "\n".join(lines[:ALREADY_REPORTED_LINES])


async def run_whole_review(
    *,
    config: ReviewConfig,
    adapter: LlmAdapter,
    workspace: Workspace,
    clock: Clock,
    tool_factory: ToolFactory,
    submission_factory: SubmissionFactory,
    state: ReviewState | None = None,
    threads: Sequence[BotThread] = (),
    reports: Sequence[AnalyserReport] = (),
    secret_report: AnalyserReport | None = None,
    budget: ReviewBudget | None = None,
    cache: StepCache | None = None,
    reserve: Callable[[TokenEstimate], Awaitable[None]] | None = None,
    mr_text: str = "",
) -> EngineResult:
    """The redesigned engine (design §4.3; plan R4): the MR reviewed as a whole — prepare, filter and
    compress, triage, gather context, one review conversation, verify. The engine of the Tier 2 review
    process and of Tier 1's gate check since plan R6.

    ``mr_text``: the MR's title and description, for triage. ``reserve``: Tier 2's daily reservation, asked
    with the estimate once the review's first message is known — before the review spends (design §4.4).
    """
    cache = cache or MemoryStepCache()
    prepared = await _in(
        ReviewStep.PREPARE,
        lambda: prepare(
            workspace=workspace,
            ignore=config.ignore,
            full=config.full,
            state=state,
            threads=threads,
            secret_report=secret_report,
            again=config.again,
        ),
    )
    review_data = prepared.review
    progress.say(progress.prepare_line(review_data))
    context = EngineContext(
        config=config,
        adapter=LimitedAdapter(adapter, config.max_concurrency),
        workspace=workspace,
        clock=clock,
        deadline_ms=budget.deadline_ms if budget else clock.monotonic_ms() + config.timeout_min * 60_000,
        redact=prepared.redact,
        tool_factory=tool_factory,
        submission_factory=submission_factory,
        reports=reports,
        budget=budget,
    )
    settings = _config_inputs(config)
    tracked: Collection[str] = (
        {i for i, f in state.findings.items() if f.state in (FindingState.OPEN, FindingState.ACCEPTED)}
        if state is not None
        else set()
    )
    triaged: TriageResult | None = None
    reviewed: ReviewResult | None = None
    limit: ReviewLimitReached | None = None
    limit_step = ""
    if review_data.kind != "recheck_only":
        change = await _cached(
            cache,
            "filter",
            0,
            digest("filter", review_data, settings),
            CompressedChange,
            lambda: _in(
                ReviewStep.FILTER,
                lambda: filter_and_compress(
                    workspace, review_data, prepared.redact, max_file_diff_lines=config.max_file_diff_lines
                ),
            ),
        )
        context.compressed = change
        progress.say(progress.filter_line(change))
        known = already_reported(reports)
        try:
            triaged = await _cached(
                cache,
                "triage",
                0,
                digest("triage", review_data, change, mr_text, known, settings),
                TriageResult,
                lambda: _in(
                    ReviewStep.TRIAGE,
                    lambda: triage(context, review_data, change, mr_text=mr_text, already_reported=known),
                ),
            )
        except ReviewLimitReached as reached:
            limit, limit_step = reached, "triage"
        if triaged is not None:
            progress.say(progress.triage_line(triaged))
            context.tool_scope = ToolScope(triaged.scope.scope(), config.max_expansions)
            current = triaged
            scope_now = context.tool_scope
            gathered = await _cached(
                cache,
                "context",
                0,
                digest("context", review_data, change, current, settings),
                GatheredContext,
                lambda: _in(
                    ReviewStep.CONTEXT,
                    lambda: gather(workspace, change, current, scope_now, prepared.redact, review_data),
                ),
            )
            children = Investigations(
                context,
                ReviewRange(base=review_data.base_sha, head=review_data.head_sha),
                current.summary,
                key=lambda question, hints: digest(
                    "investigate", review_data.head_sha, question, hints, settings
                ),
                cache=cache,
                step_scope=lambda number: _attributed(
                    ReviewStep.INVESTIGATE,
                    BatchRef(number=number, total=config.investigations.max_per_review),
                ),
            )
            if reserve is not None:  # the whole first request, which each turn sends again (design §4.4)
                request = review_request(context, review_data, current, change, gathered, children)
                await reserve(estimate(request.tokens()))
            try:
                reviewed = await _cached(
                    cache,
                    "review",
                    0,
                    digest("review", review_data, change, current, gathered, known, settings),
                    ReviewResult,
                    lambda: _in(
                        ReviewStep.REVIEW,
                        lambda: review_step(context, review_data, current, change, gathered, children),
                    ),
                    # a review cut short by the token or time limit is not saved: a retry reviews again
                    save=lambda result: result.forced_by not in ("input_tokens", "output_tokens", "time"),
                )
            except ReviewLimitReached as reached:
                limit, limit_step = reached, "review"
            if reviewed is not None:
                progress.say(progress.review_line(reviewed))
    else:
        context.tool_scope = ToolScope(
            ScopeResult(affected=(), excluded=(), changed_files=()).scope(), config.max_expansions
        )
    if budget is not None:
        budget.confirming()
    candidates = list(reviewed.candidates) if reviewed else []
    # facts found by code, confirmed as they are: secrets the scanner reported, binary files in the range
    secret_findings = [*prepared.secret_findings, *prepared.binary_findings]
    verified = await _cached(
        cache,
        "verify",
        0,
        digest(
            "verify",
            review_data,
            candidates,
            secret_findings,
            sorted(tracked),
            prepared.placeholders,
            settings,
        ),
        VerifyResult,
        lambda: _in(
            ReviewStep.VERIFY,
            lambda: verify(context, review_data, candidates, secret_findings, tracked, prepared.placeholders),
        ),
        save=lambda result: not result.unverified and not result.unrechecked,
    )
    progress.say(progress.verify_line(verified))
    # not cached: the threads change between attempts, and a judgment is one small call
    judged = await _in(ReviewStep.VERIFY, lambda: judge_replies(context, state, threads))
    if judged.judgments:
        progress.say(progress.replies_line(judged))
    if (verified.unverified or verified.unrechecked) and limit is None:
        limit_step = "verify"
    not_read = reviewed.not_read if reviewed else ()
    if reviewed is not None:
        unread = not_read
    elif context.compressed is not None:  # stopped before or during the review: nothing was read closely
        unread = tuple(f.path for f in context.compressed.files)
    else:
        unread = ()
    if not_read and not limit_step:
        limit_step = "review"
    early = (
        reviewed.forced_by
        if reviewed and reviewed.forced_by in ("input_tokens", "output_tokens", "time")
        else None
    )
    if early and not limit_step:
        limit_step = "review"
    usage = sum(
        [
            triaged.usage if triaged else UsageData(),
            reviewed.usage if reviewed else UsageData(),
            verified.usage,
            judged.usage,
        ],
        UsageData(),
    )
    partial = None
    if limit_step:
        kind = limit or (budget.reached if budget else None)
        partial = PartialReview(
            step=limit_step,
            limit=kind.kind if kind else (early or ("size" if not_read else "input_tokens")),
            not_reviewed=not_read,
            unverified=len(verified.unverified),
        )
    return EngineResult(
        prepared=review_data,
        scope=triaged.scope if triaged else None,
        verify=verified,
        usage=usage,
        partial=partial,
        expansions=tuple(
            ExpansionData(path=r.path, reason=r.reason, allowed=r.allowed)
            for r in (context.tool_scope.requests if context.tool_scope else ())
        ),
        triage=triaged,
        review=reviewed,
        investigations=reviewed.investigations if reviewed else (),
        filtered=context.compressed.filtered if context.compressed is not None else (),
        replies=judged,
        unread=tuple(dict.fromkeys(unread))[:MAX_UNREAD],
    )


# ── one gate check (Tier 1's whole job; milestone M1) ────────────────────────


@dataclass(frozen=True)
class GateCheckResult:
    """What the CI job reports: its exit code comes from ``outcome`` (design §5.5)."""

    outcome: GateOutcome
    decision: GateDecision
    message: Message
    verdict: Verdict | None = None
    failure: Failure | None = None
    engine: EngineResult | None = None
    published: PublishOutcome | None = None


def blocker_accepted(state: ReviewState | None, threads: Sequence[BotThread], config: GateConfig) -> bool:
    """Whether a person resolved or deleted the thread of an open blocking finding since the last check — or
    a blocked gate has no open blocking finding left: an on-demand review, which never changes the gate,
    already wrote the person's acceptance into the state block (found by I-RACE-03). A gate is blocked only
    by open blocking findings (``gate.decide``), so a blocked gate without one is a recheck, never a reuse."""
    if state is None:
        return False
    by_finding = {t.finding_id: t for t in threads}
    for finding_id in blocking_findings(state.findings, config):
        if state.findings[finding_id].has_thread:
            thread = by_finding.get(finding_id)
            if thread is None or (thread.resolved and not thread.resolved_by_bot):
                return True
    return state.gate is GateState.BLOCKED and not blocking_findings(state.findings, config)


def awaiting_answer(state: ReviewState | None, threads: Sequence[BotThread]) -> bool:
    """Whether a person replied in, or resolved, the thread of an open finding and the reviewer has not
    answered yet (``threads.needs_judgment``): a change like a new commit, so a rerun of the same commit
    rechecks instead of reusing its outcome (UAT 2026-12-13). Once the reviewer answers, it has the last
    word."""
    if state is None:
        return False
    by_finding = {t.finding_id: t for t in threads}
    return any(needs_judgment(f, by_finding.get(i)) for i, f in state.findings.items())


def _visible(body: str) -> str:
    """A summary note's text without the reviewer's hidden lines."""
    return "\n".join(line for line in body.split("\n") if not line.startswith("<!-- ai-review:")).strip()


async def report_failure(gitlab: GitLabPort, mr: MrRef, state: ReviewState | None, message: Message) -> None:
    """The failure on top of the summary note, the gate state unchanged (design §6); GitLab may be down."""
    try:
        note = await gitlab.find_summary_note(mr)
        previous = _visible(note.body) if note is not None and not note.hidden else ""
        body = message.text + (f"\n\n---\n\n{previous}" if previous else "")
        await gitlab.upsert_summary_note(mr, body, state or ReviewState.empty())
    except GitLabError:
        pass  # only the job log can say it now


async def run_gate_check(
    *,
    gitlab: GitLabPort,
    store: MrStateStore,
    workspaces: WorkspacePort,
    adapter: LlmAdapter,
    clock: Clock,
    review_config: ReviewConfig,
    gate_config: GateConfig,
    mr_ref: MrRef,
    pipeline_sha: str,
    tool_factory: ToolFactory,
    submission_factory: SubmissionFactory,
    max_workspace_bytes: int,
    reports: Sequence[AnalyserReport] = (),
    secret_report: AnalyserReport | None = None,
    reference: str = "unknown",
    on_demand: bool = False,
    cache: StepCache | None = None,
) -> GateCheckResult:
    """One pipeline's ai-review job, or an on-demand review (``on_demand``: never blocks, keeps the gate)."""
    snapshot = await gitlab.get_merge_request(mr_ref)
    threads = await gitlab.list_bot_threads(mr_ref)
    loaded = await store.load(mr_ref, threads)
    state = loaded.state
    if on_demand:
        plan = plan_on_demand(gate_config)
    else:
        plan = plan_gate_check(
            config=gate_config,
            state=state,
            head_sha=snapshot.head_sha,
            pipeline_sha=pipeline_sha,
            draft=snapshot.draft,
            from_fork=snapshot.from_fork,
            blocker_accepted=blocker_accepted(state, threads, gate_config),
            replied=awaiting_answer(state, threads),
        )
    if plan.review is None:
        assert plan.outcome is not None and plan.message_id is not None
        return GateCheckResult(
            plan.outcome, plan.decision, gate_message(plan.message_id, outcome=plan.outcome)
        )
    changes_gate = not on_demand and plan.review != "advisory"
    config = dataclasses.replace(
        review_config, full=review_config.full or plan.review == "full", again=on_demand
    )
    started_ms = clock.monotonic_ms()
    progress.say(
        progress.start_line(
            mr_iid=mr_ref.mr_iid,
            head_sha=snapshot.head_sha,
            model=config.model,
            timeout_min=config.timeout_min,
            on_demand=on_demand,
        )
    )
    budget = ReviewBudget(
        max_input_tokens=config.max_input_tokens,
        max_output_tokens=config.max_output_tokens,
        timeout_ms=config.timeout_min * 60_000,
        clock=clock,
    )
    step = ReviewStep.PREPARE
    try:
        async with workspaces.open(snapshot, max_workspace_bytes) as workspace:
            engine = await run_whole_review(
                config=config,
                adapter=adapter,
                workspace=workspace,
                clock=clock,
                tool_factory=tool_factory,
                submission_factory=submission_factory,
                state=state,
                threads=threads,
                reports=reports,
                secret_report=secret_report,
                budget=budget,
                cache=cache,
                mr_text=mr_text(snapshot),
            )
        step = ReviewStep.PUBLISH
        result = await publish_result(
            gitlab=gitlab,
            store=store,
            snapshot=snapshot,
            engine=engine,
            config=config,
            gate_config=gate_config,
            changes_gate=changes_gate,
        )
        progress.say(progress.publish_line(result.published.plan, result.published.shown))
        progress.say(progress.done_line(elapsed_ms=clock.monotonic_ms() - started_ms, usage=engine.usage))
    except WorkspaceError as error:
        if error.kind is WorkspaceErrorKind.HEAD_MOVED:
            return GateCheckResult(GateOutcome.PASS, GateDecision.SUPERSEDED, gate_message("gate.superseded"))
        failure = failure_of(error, step=ReviewStep.PREPARE)
        message = failure_message(failure, reference=reference)
        await report_failure(gitlab, mr_ref, state, message)
        return GateCheckResult(GateOutcome.ERROR, plan.decision, message, Verdict.ERROR, failure)
    except StepFailed as failed:
        cause = failed.__cause__ or failed
        failure = failure_of(cause, step=failed.step, batch=failed.batch)
        message = failure_message(failure, reference=reference)
        await report_failure(gitlab, mr_ref, state, message)
        return GateCheckResult(GateOutcome.ERROR, plan.decision, message, Verdict.ERROR, failure)
    except GitLabError as error:
        failure = failure_of(error, step=step)
        message = failure_message(failure, reference=reference)
        return GateCheckResult(GateOutcome.ERROR, plan.decision, message, Verdict.ERROR, failure)
    return GateCheckResult(
        result.verdict.outcome,
        plan.decision,
        result.message,
        result.verdict.verdict,
        result.partial_failure,
        engine,
        result.published,
    )


@dataclass(frozen=True)
class PublishedResult:
    verdict: GateVerdict
    message: Message  # the verdict (or the partial review) in the user's words
    published: PublishOutcome
    partial_failure: Failure | None  # a partial review without a blocker: an error (design §4.4)


async def publish_result(
    *,
    gitlab: GitLabPort,
    store: MrStateStore,
    snapshot: MrSnapshot,
    engine: EngineResult,
    config: ReviewConfig,
    gate_config: GateConfig,
    changes_gate: bool,
) -> PublishedResult:
    """Step 7 and the verdict, both tiers: post the review, then decide the gate from the fresh threads."""
    rules = ThreadRules(
        severity_threshold=gate_config.severity_threshold,
        fail_on=gate_config.fail_on,
        max_inline_comments=gate_config.max_inline_comments,
        focus=gate_config.focus,
    )
    decided: list[GateVerdict] = []

    def decide(thread_plan: ThreadPlan, current: LoadedState) -> tuple[GateState, str | None, str | None]:
        verdict = gate_decide(
            findings=thread_plan.findings,
            config=gate_config,
            previous=current.state,
            head_sha=engine.prepared.head_sha,
            partial=engine.partial is not None,
            changes_gate=changes_gate,
        )
        decided.append(verdict)
        lines = [verdict_message(verdict, gate_config, advisory_review=not changes_gate).text]
        if engine.partial is not None:
            lines.insert(0, _partial(engine.partial, config).text)
        return verdict.gate, verdict.gate_sha, "\n\n".join(lines)

    published = await publish(
        gitlab=gitlab, store=store, mr=snapshot, result=engine, rules=rules, decide=decide
    )
    verdict = decided[-1]
    partial_failure: Failure | None = None
    if engine.partial is not None and verdict.verdict is not Verdict.BLOCKED:
        message = _partial(engine.partial, config)
        partial_failure = Failure(kind=FailureKind.REVIEW_LIMIT, step=ReviewStep(engine.partial.step))
    else:
        message = verdict_message(verdict, gate_config, advisory_review=not changes_gate)
    return PublishedResult(verdict, message, published, partial_failure)


def _partial(partial: PartialReview, config: ReviewConfig) -> Message:
    return partial_message(
        partial,
        max_input_tokens=config.max_input_tokens,
        max_output_tokens=config.max_output_tokens,
        timeout_min=config.timeout_min,
    )
