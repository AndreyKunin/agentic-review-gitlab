"""One review's own process, Tier 2 (design §4.7): steps 0-6 of one review, reported to the supervisor.

The supervisor starts the process (``ai-review review-process``, composed in ``cli.py``) and writes the
**job spec** as the first line of its standard input. The process answers with JSON lines on its standard
output — nothing else is ever written there; logs go to standard error:

=================  ==========================================================================================
``progress``       a step (or batch) started: ``step``, ``batch`` ([n, total] or null)
``step``           a step's output, to save: ``step``, ``part``, ``digest``, ``output``
``usage``          one LLM call's tokens: ``call_no``, ``step``, ``part``, ``provider``, ``model``, tokens, …
``result``         the review finished: ``engine`` (``EngineResult``); the supervisor publishes it (step 7)
``failure``        the review failed: ``failure`` (domain ``Failure``)
``superseded``     the MR's head moved; the newer pipeline decides
``stopped``        the review stopped at a step boundary as asked: ``reason`` (``drain`` or ``cancel``)
=================  ==========================================================================================

The supervisor may write ``{"type": "drain"}`` (the service is stopping: finish the running step, then stop;
the review resumes after the restart) or ``{"type": "cancel"}`` (a newer commit superseded the review). The
process stops right after the next step output it saves, so no finished step is lost. A closed standard
input (the supervisor is gone) cancels at once.

The process only reads: its GitLab client refuses writes and other projects (it may read the project its
pipeline ran in, for the analyser reports), and it never opens the database. The analyser reports — secret
values included — are downloaded from GitLab at the start of every attempt and exist only in its memory.
"""

import asyncio
import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any, Protocol

from pydantic import BaseModel, SecretStr, TypeAdapter

from ai_review.application.analyser_reports import ReportsUnavailable, fetch_reports
from ai_review.application.budget_guard import DailyBudgetRefused, ReviewBudget
from ai_review.application.review_orchestrator import (
    CURRENT_STEP,
    STEP_OBSERVER,
    StepFailed,
    mr_text,
    run_whole_review,
)
from ai_review.application.steps import SubmissionFactory, ToolFactory
from ai_review.application.steps.model import TokenEstimate
from ai_review.application.user_messages import failure_of
from ai_review.domain.failures import BatchRef, Failure, FailureKind, ReviewStep
from ai_review.ports.clock import Clock
from ai_review.ports.config import GateConfig, ReviewConfig
from ai_review.ports.gitlab import GitLabError, GitLabPort, MrRef, PipelineRef
from ai_review.ports.llm import CompletionRequest, CompletionResult, LlmAdapter, ModelCapabilities
from ai_review.ports.state import MrStateStore
from ai_review.ports.workspace import WorkspaceError, WorkspaceErrorKind, WorkspacePort

PROTOCOL_VERSION = 1
RESERVE_ANSWER_S = 120  # the supervisor answers a reservation at once; longer means it is gone
MAX_LINE_BYTES = 64 * 1024 * 1024  # one message per line; an EngineResult is a few hundred kB

_REVIEW_CONFIG: TypeAdapter[ReviewConfig] = TypeAdapter(ReviewConfig)
_GATE_CONFIG: TypeAdapter[GateConfig] = TypeAdapter(GateConfig)
FAILURE: TypeAdapter[Failure] = TypeAdapter(Failure)


# ── what a review keeps with it (reviews.effective_config_json) ──────────────


@dataclass(frozen=True)
class EffectiveConfig:
    """The settings a review started with (design §4.7: a review keeps them until it ends). Never the
    analyser reports: every attempt reads them from GitLab again (``analyser_reports``), so no secret value is
    stored."""

    review: ReviewConfig
    gate: GateConfig

    def to_json(self) -> dict[str, Any]:
        return {
            "review": _REVIEW_CONFIG.dump_python(self.review, mode="json"),
            "gate": _GATE_CONFIG.dump_python(self.gate, mode="json"),
        }

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> EffectiveConfig:
        return cls(
            review=_REVIEW_CONFIG.validate_python(data["review"]),
            gate=_GATE_CONFIG.validate_python(data["gate"]),
        )


# ── the job spec ─────────────────────────────────────────────────────────────


class SavedStep(BaseModel):
    step: str
    part: int
    digest: str
    output: dict[str, Any]


class JobSpec(BaseModel):
    """What the supervisor tells a review process (design §4.7: the review, its settings, saved steps)."""

    protocol: int = PROTOCOL_VERSION
    review_id: str
    attempt_no: int
    project_id: int
    mr_iid: int
    head_sha: str
    effective_config: dict[str, Any]
    max_workspace_bytes: int
    saved: list[SavedStep] = []
    # the pipeline whose analyser reports the review reads from GitLab; None: no pipeline (no reports)
    pipeline_project_id: int | None = None
    pipeline_id: int | None = None
    # the GitLab tokens and the model key, from the supervisor — never from the environment (design §8.8)
    secrets: dict[str, SecretStr] = {}

    @property
    def mr(self) -> MrRef:
        return MrRef(project_id=self.project_id, mr_iid=self.mr_iid)

    @property
    def pipeline(self) -> PipelineRef | None:
        if self.pipeline_project_id is None or self.pipeline_id is None:
            return None
        return PipelineRef(project_id=self.pipeline_project_id, pipeline_id=self.pipeline_id)


class Channel(Protocol):
    """The process's two pipes: messages out (one JSON line each), control messages in."""

    def send(self, message: Mapping[str, Any]) -> None: ...

    async def receive(self) -> dict[str, Any] | None:  # None: the supervisor closed its end
        ...


@dataclass(frozen=True)
class ChildPorts:
    """What a review process works with — read-only GitLab for its own project, its own workspace."""

    gitlab: GitLabPort
    state_store: MrStateStore  # only load() is used: reading the summary note
    workspaces: WorkspacePort
    adapter: LlmAdapter
    clock: Clock
    tool_factory: ToolFactory
    submission_factory: SubmissionFactory


def encode(message: Mapping[str, Any]) -> bytes:
    return json.dumps(message, ensure_ascii=False, separators=(",", ":")).encode() + b"\n"


def _batch(batch: BatchRef | None) -> list[int] | None:
    return None if batch is None else [batch.number, batch.total]


class _ReportingAdapter:
    """Reports each LLM call's usage, attributed to the step (and batch) that made it."""

    def __init__(self, inner: LlmAdapter, send: Callable[[Mapping[str, Any]], None]) -> None:
        self._inner = inner
        self._send = send
        self._calls = 0

    @property
    def name(self) -> str:
        return self._inner.name

    def capabilities(self, model: str) -> ModelCapabilities:
        return self._inner.capabilities(model)

    async def complete(self, request: CompletionRequest) -> CompletionResult:
        result = await self._inner.complete(request)
        self._calls += 1
        where = CURRENT_STEP.get()
        step, batch = where if where is not None else (ReviewStep.PREPARE, None)
        self._send(
            {
                "type": "usage",
                "call_no": self._calls,
                "step": step.value,
                "part": batch.number if batch else 0,
                "provider": self._inner.name,
                "model": request.model,
                "input_tokens": result.usage.input_tokens,
                "output_tokens": result.usage.output_tokens,
                "cached_input_tokens": result.usage.cached_input_tokens,
                "latency_ms": result.latency_ms,
                "provider_request_id": result.provider_request_id,
            }
        )
        return result


class _ChannelCache:
    """The step cache of a review process: saved outputs from the spec; new ones go to the supervisor.
    Saving an output is a step boundary: a stop that was asked for happens right after it."""

    def __init__(self, saved: Sequence[SavedStep], send: Callable[[Mapping[str, Any]], None]) -> None:
        self._saved = {(s.step, s.part): (s.digest, s.output) for s in saved}
        self._send = send
        self.at_boundary: Callable[[], object] = lambda: None

    def get(self, step: str, part: int) -> tuple[str, dict[str, Any]] | None:
        return self._saved.get((step, part))

    def put(self, step: str, part: int, digest: str, output: dict[str, Any]) -> None:
        self._saved[(step, part)] = (digest, output)
        self._send({"type": "step", "step": step, "part": part, "digest": digest, "output": output})
        self.at_boundary()


async def run_job(spec: JobSpec, ports: ChildPorts, channel: Channel) -> None:
    """Run steps 0-6 of the review in ``spec`` and report everything over ``channel``."""
    if spec.protocol != PROTOCOL_VERSION:
        channel.send(
            {
                "type": "failure",
                "failure": FAILURE.dump_python(
                    Failure(
                        kind=FailureKind.INTERNAL,
                        detail=f"job spec protocol {spec.protocol}, expected {PROTOCOL_VERSION}",
                    ),
                    mode="json",
                ),
            }
        )
        return
    effective = EffectiveConfig.from_json(spec.effective_config)
    cache = _ChannelCache(spec.saved, channel.send)
    stop: dict[str, str] = {}
    review_task: asyncio.Task[None] | None = None

    def stop_now() -> None:
        if stop and review_task is not None and not review_task.done():
            review_task.cancel()

    cache.at_boundary = lambda: asyncio.get_running_loop().call_soon(stop_now)
    answers: asyncio.Queue[dict[str, Any]] = asyncio.Queue()  # the supervisor's answers to "reserve"

    async def control() -> None:
        while True:
            message = await channel.receive()
            if message is None:  # the supervisor is gone: nobody would save what follows
                stop.setdefault("reason", "cancel")
                stop_now()
                return
            if message.get("type") in ("drain", "cancel"):
                stop.setdefault("reason", str(message["type"]))
            elif message.get("type") in ("reserved", "refused"):
                answers.put_nowait(message)

    def observe(step: ReviewStep, batch: BatchRef | None) -> None:
        channel.send({"type": "progress", "step": step.value, "batch": _batch(batch)})

    async def review() -> None:
        STEP_OBSERVER.set(observe)
        mr = spec.mr
        snapshot = await ports.gitlab.get_merge_request(mr)
        if snapshot.head_sha != spec.head_sha:
            channel.send({"type": "superseded"})
            return
        # the analyser reports, from GitLab: held in this process's memory only (design §3.7)
        reports = await fetch_reports(ports.gitlab, spec.pipeline)
        threads = await ports.gitlab.list_bot_threads(mr)
        loaded = await ports.state_store.load(mr, threads)
        config = effective.review
        budget = ReviewBudget(
            max_input_tokens=config.max_input_tokens,
            max_output_tokens=config.max_output_tokens,
            timeout_ms=config.timeout_min * 60_000,
            clock=ports.clock,
        )

        async def reserve(estimate: TokenEstimate) -> None:
            """Ask the supervisor to hold the day's budget (design §4.4); what it grants is this attempt's
            hard cap from now on."""
            channel.send({"type": "reserve", "input_tokens": estimate.input_tokens,
                          "output_tokens": estimate.output_tokens})  # fmt: skip
            try:
                async with asyncio.timeout(RESERVE_ANSWER_S):
                    answer = await answers.get()
            except TimeoutError:
                raise RuntimeError("the supervisor did not answer the reservation") from None
            if answer["type"] == "refused":
                raise DailyBudgetRefused(str(answer.get("detail") or "the next reset"))
            budget.max_input_tokens = min(budget.max_input_tokens, int(answer["input_tokens"]))
            budget.max_output_tokens = min(budget.max_output_tokens, int(answer["output_tokens"]))

        async with ports.workspaces.open(snapshot, spec.max_workspace_bytes) as workspace:
            engine = await run_whole_review(
                config=config,
                adapter=_ReportingAdapter(ports.adapter, channel.send),
                workspace=workspace,
                clock=ports.clock,
                tool_factory=ports.tool_factory,
                submission_factory=ports.submission_factory,
                state=loaded.state,
                threads=threads,
                reports=reports.reports,
                secret_report=reports.secret_report,
                budget=budget,
                cache=cache,
                reserve=reserve,
                mr_text=mr_text(snapshot),
            )
        channel.send({"type": "result", "engine": engine.model_dump(mode="json")})

    listener = asyncio.create_task(control())
    review_task = asyncio.create_task(review())
    try:
        await review_task
    except asyncio.CancelledError:
        if not stop:
            raise
        channel.send({"type": "stopped", "reason": stop["reason"]})
    except StepFailed as failed:
        cause = failed.__cause__ or failed
        _fail(channel, failure_of(cause, step=failed.step, batch=failed.batch))
    except WorkspaceError as error:
        if error.kind is WorkspaceErrorKind.HEAD_MOVED:
            channel.send({"type": "superseded"})
        else:
            _fail(channel, failure_of(error, step=ReviewStep.PREPARE))
    except GitLabError as error:
        _fail(channel, failure_of(error, step=ReviewStep.PREPARE))
    except ReportsUnavailable as error:
        _fail(channel, replace(error.failure, step=ReviewStep.PREPARE))
    except DailyBudgetRefused as refused:
        # asked after triage (design §4.4): the review is refused before it starts
        _fail(channel, Failure(kind=FailureKind.DAILY_BUDGET, step=ReviewStep.TRIAGE, detail=refused.detail))
    except Exception as error:  # a bug: the log has the stack, the MR only the reference
        where = CURRENT_STEP.get()
        _fail(
            channel,
            Failure(kind=FailureKind.INTERNAL, step=where[0] if where else None, detail=type(error).__name__),
        )
        raise
    finally:
        listener.cancel()


def _fail(channel: Channel, failure: Failure) -> None:
    channel.send({"type": "failure", "failure": FAILURE.dump_python(failure, mode="json")})
