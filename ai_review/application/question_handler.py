"""Answers ``/ai-review ask`` questions, Tier 2 (design §3.4 flow 3, §5.3; plan step 15).

GitLab is the reliable store (design §4.8): a question is the comment that asks it, and it is answered when
the bot's reply under that comment carries ``<!-- ai-review:reply <note id> -->``. The database keeps only a
pointer to the comment (``questions``), so nothing is lost with it and nothing is answered twice:

- a question already replied to is never answered again — before a question runs and again before its
  answer is posted, the MR's discussions are read and the marker looked for;
- a question whose webhook never arrived (the service was down, GitLab does not resend; recorded 2026-11-30)
  or whose pointer was lost with the database is found by **catching up**: whenever the service handles
  anything for an MR, it looks in that MR for ``/ai-review ask`` comments of the last ``CATCH_UP`` days that
  have no reply (``unanswered_asks``), and queues them.

The **conversation** a question is answered from is rebuilt from the MR each time: the summary note, the AI
review's threads with their replies, earlier questions and answers, and the thread the question is in
(``conversation``). The model then reads the code with the review's read-only tools, within the files the MR
changes and the components they affect (``question_scope``), and ends with ``submit_answer``.

A question runs in its own process (``ai-review question-process``, composed in ``cli.py``), like a review:
it only reads GitLab (its client refuses writes and other projects), never opens the database, and reports
over JSON lines on standard output — ``usage`` per LLM call, then ``result`` (the answer), ``failure``,
``withdrawn`` (the comment was deleted, edited or already answered) or ``stopped`` (the service is stopping;
the question runs again after the restart). ``QuestionRunner`` in the supervisor starts at most
``concurrency.max_questions`` of them, reserves ``budget.per_question`` against the daily budget, and posts
the reply — the supervisor is the only writer (design §4.7).
"""

import asyncio
import contextlib
import logging
import re
import shutil
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Protocol

from pydantic import BaseModel, ConfigDict, Field, SecretStr, TypeAdapter, create_model

from ai_review.application import prompts
from ai_review.application.agent_loop import AgentLoopError, LoopLimits, run_agent_loop
from ai_review.application.analyser_reports import ReportsUnavailable, fetch_reports
from ai_review.application.budget_guard import ReviewBudget, ReviewLimitReached
from ai_review.application.steps import SubmissionFactory, ToolFactory
from ai_review.application.steps.components import dependents, direct_mapping
from ai_review.application.steps.prepare import found_secrets, is_ignored, whole_secrets
from ai_review.application.steps.publish import safe_text
from ai_review.application.user_messages import failure_of, question_failure_message, question_message
from ai_review.domain.failures import Failure, FailureKind
from ai_review.domain.review_state import find_finding_markers
from ai_review.domain.scope import AffectedComponent, Scope, ToolScope
from ai_review.domain.secrets import Redactor, SecretValue
from ai_review.ports.clock import Clock
from ai_review.ports.config import ComponentSpec, QuestionConfig
from ai_review.ports.gitlab import (
    GitLabError,
    GitLabPort,
    MrDiscussion,
    MrNote,
    MrRef,
    MrSnapshot,
    NoteRef,
    PipelineRef,
    SummaryNote,
)
from ai_review.ports.llm import CompletionRequest, CompletionResult, LlmAdapter, LlmError, ModelCapabilities
from ai_review.ports.state import (
    JobKind,
    JobRef,
    QuestionRecord,
    StateStore,
    TokenAmounts,
    UsageRecord,
    budget_day,
    reset_text,
)
from ai_review.ports.tools import ReviewRange, ToolContext
from ai_review.ports.workspace import WorkspaceError, WorkspacePort

log = logging.getLogger("ai_review.questions")

PROTOCOL_VERSION = 1
COMMAND = "/ai-review"
CATCH_UP = timedelta(days=7)  # how far back unanswered questions are looked for
# the lengths of questions, answers and the conversation are settings: review.questions (QuestionConfig)
ANSWER_STEP = "answer"  # llm_usage.step of a question's calls

_REPLY_MARKER = re.compile(r"<!-- ai-review:reply (\d+) -->")
_HIDDEN = re.compile(r"<!--.*?-->", re.DOTALL)


# ── replies and finding the questions ────────────────────────────────────────


def reply_marker(note_id: int) -> str:
    """The hidden marker of the bot's reply to the comment ``note_id``: that comment has had its reply."""
    return f"<!-- ai-review:reply {note_id} -->"


def ask_text(body: str) -> str | None:
    """The question of an ``/ai-review ask …`` comment ("" when nothing follows); None for anything else."""
    words = body.strip().split(maxsplit=2)
    if len(words) < 2 or words[0] != COMMAND or words[1].lower() != "ask":
        return None
    return words[2].strip() if len(words) == 3 else ""


def replied_notes(discussions: Iterable[MrDiscussion], bot: str) -> set[int]:
    """The comments the bot has replied to (by the marker in its own notes)."""
    found: set[int] = set()
    for discussion in discussions:
        for note in discussion.notes:
            if note.author_username == bot and not note.system:
                found.update(int(n) for n in _REPLY_MARKER.findall(note.body))
    return found


def unanswered_asks(
    discussions: Sequence[MrDiscussion], bot: str, now: datetime, max_age: timedelta = CATCH_UP
) -> list[tuple[MrDiscussion, MrNote]]:
    """``/ai-review ask`` comments of the last ``max_age`` without the bot's reply, oldest first."""
    replied = replied_notes(discussions, bot)
    found = [
        (discussion, note)
        for discussion in discussions
        for note in discussion.notes
        if not note.system
        and note.author_username != bot
        and note.note_id not in replied
        and note.created_at is not None
        and now - note.created_at <= max_age
        and ask_text(note.body) is not None
    ]
    return sorted(found, key=lambda pair: pair[1].note_id)


def started_by(discussion: MrDiscussion, username: str) -> bool:
    """The discussion's first comment (system notes aside) is ``username``'s."""
    first = next((n for n in discussion.notes if not n.system), None)
    return first is not None and first.author_username == username


async def post_reply(
    gitlab: GitLabPort, mr: MrRef, discussion_id: str, note_id: int, text: str
) -> NoteRef | None:
    """Answer the comment ``note_id`` with the marker, once: a comment that already has the bot's answer gets
    no second one (that answer is returned). None when the comment's discussion is gone.

    The reviewer never writes into a discussion a person started (user decision 2026-12-20): a comment in one
    of the reviewer's own discussions (a finding's thread, the summary note) is answered there; any other
    comment is answered in a comment of its own on the MR, which links to it. A comment of its own is not a
    thread, so it holds no merge back, and the person's comment stays as they left it."""
    bot = (await gitlab.bot()).username
    discussions = await gitlab.list_discussions(mr)
    discussion = next((d for d in discussions if d.discussion_id == discussion_id), None)
    if discussion is None:
        return None
    for each in discussions:
        for note in each.notes:
            if note.author_username != bot or note.system:
                continue
            if str(note_id) in _REPLY_MARKER.findall(note.body):
                return NoteRef(note_id=note.note_id, discussion_id=each.discussion_id)
    if started_by(discussion, bot):
        return await gitlab.reply_in_discussion(mr, discussion_id, f"{text}\n\n{reply_marker(note_id)}")
    snapshot = await gitlab.get_merge_request(mr)
    link = f"<sub>↩ In reply to [this comment]({snapshot.web_url}#note_{note_id}).</sub>"
    return await gitlab.create_note(mr, f"{text}\n\n{link}\n\n{reply_marker(note_id)}")


def answer_body(answer: str, model: str, max_chars: int) -> str:
    """The reply that carries an answer: the model's text made safe for a note (cut to
    ``review.questions.max_answer_chars``), and who wrote it."""
    text = answer.strip()
    if len(text) > max_chars:
        text = text[: max_chars - 1] + "…"
    return f"{safe_text(text)}\n\n{question_message('question.footer', model=model).text}"


# ── the conversation, rebuilt from the MR ────────────────────────────────────


def _visible(body: str, max_chars: int) -> str:
    """A note as people see it: hidden comments (markers, the state block) removed, cut to ``max_chars``."""
    text = _HIDDEN.sub("", body).strip()
    return text if len(text) <= max_chars else text[: max_chars - 1] + "…"


def _note_line(note: MrNote, bot: str, max_chars: int) -> str:
    who = "AI reviewer" if note.author_username == bot else f"@{note.author_username}"
    return f"**{who}:** {_visible(note.body, max_chars)}"


def conversation(
    snapshot: MrSnapshot,
    summary: SummaryNote | None,
    discussions: Sequence[MrDiscussion],
    bot: str,
    question: MrNote,
    *,
    max_chars: int,
    note_chars: int,
) -> str:
    """What the AI review and the people said in the MR, for answering ``question``, at most ``max_chars``
    (``review.questions.max_conversation_chars``; each note at most ``note_chars``). The parts closest to the
    question come first when the text must be cut: the question's own thread, the summary, the review's
    threads, then earlier questions and answers."""

    def line(note: MrNote) -> str:
        return _note_line(note, bot, note_chars)

    # answers posted as comments of their own (since 2026-12-20), by the comment they answer
    answers = {
        int(asked): n
        for d in discussions
        for n in d.notes
        if n.author_username == bot and not n.system
        for asked in _REPLY_MARKER.findall(n.body)
    }

    def with_answers(notes: Sequence[MrNote]) -> list[MrNote]:
        """``notes``, each question followed by its answer when that was posted outside the thread (the
        review of the Tier 3 MR, 2026-12-25: a follow-up in a person's thread lost the earlier answer)."""
        ids = {n.note_id for n in notes}
        result: list[MrNote] = []
        for n in notes:
            result.append(n)
            answer = answers.get(n.note_id)
            if answer is not None and answer.note_id not in ids and ask_text(n.body) is not None:
                result.append(answer)
        return result

    own: list[str] = []
    threads: list[str] = []
    earlier: list[str] = []
    for discussion in discussions:
        notes = [n for n in discussion.notes if not n.system]
        if not notes:
            continue
        if any(n.note_id == question.note_id for n in notes):
            before = [n for n in notes if n.note_id < question.note_id]
            own.extend(line(n) for n in with_answers(before))
            continue
        first = notes[0]
        if first.author_username == bot and find_finding_markers(first.body):
            threads.append("\n".join(line(n) for n in notes))
        elif any(ask_text(n.body) is not None for n in notes):
            earlier.append("\n".join(line(n) for n in with_answers(notes)))
    budget = max_chars

    def take(parts: Sequence[str]) -> tuple[list[str], int]:
        nonlocal budget
        kept: list[str] = []
        for part in parts:
            if len(part) > budget:
                break
            kept.append(part)
            budget -= len(part) + 2
        return kept, len(parts) - len(kept)

    own_kept, _ = take(["\n".join(own)] if own else [])
    summary_kept, _ = take([_visible(summary.body, note_chars)] if summary is not None else [])
    threads_kept, threads_left = take(threads)
    earlier_kept, earlier_left = take(earlier[::-1])  # the latest first
    sections = [
        f"## Merge request\n!{snapshot.ref.mr_iid} {snapshot.title} ({snapshot.source_branch} → "
        f"{snapshot.target_branch})",
        "## The AI review's summary\n" + (summary_kept[0] if summary_kept else "(no AI review yet)"),
    ]
    if threads:
        more = f"\n\n({threads_left} more threads not shown)" if threads_left else ""
        sections.append("## The AI review's threads\n" + "\n\n---\n\n".join(threads_kept) + more)
    if earlier:
        more = f"\n\n({earlier_left} older questions not shown)" if earlier_left else ""
        sections.append("## Earlier questions and answers\n" + "\n\n---\n\n".join(earlier_kept[::-1]) + more)
    if own_kept:
        sections.append("## The thread this question is in\n" + own_kept[0])
    return "\n\n".join(sections)


def question_scope(changed: Sequence[str], components: tuple[ComponentSpec, ...]) -> Scope:
    """What the tools may read for a question, without a model call: the files the MR changes and the
    components of the map they affect (the scope step's code part, design §4.3); the model may ask for more
    (``request_scope_expansion``)."""
    mapped = direct_mapping(list(changed), components)
    names = set(mapped)
    pulled = set(dependents(names, components))
    affected = tuple(
        AffectedComponent(
            component=c.name,
            reason="changed by the MR" if c.name in names else "depends on a changed component",
            paths=c.paths,
        )
        for c in components
        if (c.name in names or c.name in pulled) and c.paths
    )
    return Scope(affected=affected, excluded=(), changed_files=frozenset(changed))


# ── the question process ─────────────────────────────────────────────────────

_QUESTION_CONFIG: TypeAdapter[QuestionConfig] = TypeAdapter(QuestionConfig)
_FAILURE: TypeAdapter[Failure] = TypeAdapter(Failure)


def config_to_json(config: QuestionConfig) -> dict[str, Any]:
    data: dict[str, Any] = _QUESTION_CONFIG.dump_python(config, mode="json")
    return data


class AnswerSubmission(BaseModel):
    model_config = ConfigDict(extra="forbid")

    answer: str = Field(
        min_length=1, description="The answer in Markdown, for the people in the merge request."
    )


def answer_submission(max_chars: int) -> type[AnswerSubmission]:
    """``submit_answer``'s schema with the answer's limit (``review.questions.max_answer_chars``): a longer
    answer goes back to the model to be shortened."""
    return create_model(
        "AnswerSubmission",
        __base__=AnswerSubmission,
        answer=(
            str,
            Field(
                min_length=1,
                max_length=max_chars,
                description="The answer in Markdown, for the people in the merge request.",
            ),
        ),
    )


class QuestionSpec(BaseModel):
    """What the supervisor tells a question process: the question's comment, the MR's head and pipeline as
    they were when it started, and the settings. Never the question's text: it is read from GitLab."""

    protocol: int = PROTOCOL_VERSION
    question_id: str
    project_id: int
    mr_iid: int
    discussion_id: str
    note_id: int
    config: dict[str, Any]
    max_workspace_bytes: int
    pipeline_project_id: int | None = None  # the head pipeline, for the secret-detection report
    pipeline_id: int | None = None
    secrets: dict[str, SecretStr] = Field(default_factory=dict)  # from the supervisor, never the environment

    @property
    def mr(self) -> MrRef:
        return MrRef(project_id=self.project_id, mr_iid=self.mr_iid)

    @property
    def pipeline(self) -> PipelineRef | None:
        if self.pipeline_project_id is None or self.pipeline_id is None:
            return None
        return PipelineRef(project_id=self.pipeline_project_id, pipeline_id=self.pipeline_id)

    @property
    def question_config(self) -> QuestionConfig:
        return _QUESTION_CONFIG.validate_python(self.config)


class Channel(Protocol):
    def send(self, message: Mapping[str, Any]) -> None: ...

    async def receive(self) -> dict[str, Any] | None: ...


@dataclass(frozen=True)
class QuestionPorts:
    """What a question process works with: read-only GitLab for its project, its own workspace, the model."""

    gitlab: GitLabPort
    workspaces: WorkspacePort
    adapter: LlmAdapter
    clock: Clock
    tool_factory: ToolFactory
    submission_factory: SubmissionFactory


class _Usage:
    """Reports each LLM call's usage to the supervisor (``llm_usage``, step ``answer``)."""

    def __init__(self, inner: LlmAdapter, send: Callable[[Mapping[str, Any]], None]) -> None:
        self._inner, self._send, self._calls = inner, send, 0

    @property
    def name(self) -> str:
        return self._inner.name

    def capabilities(self, model: str) -> ModelCapabilities:
        return self._inner.capabilities(model)

    async def complete(self, request: CompletionRequest) -> CompletionResult:
        result = await self._inner.complete(request)
        self._calls += 1
        self._send(
            {
                "type": "usage",
                "call_no": self._calls,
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


async def answer_question(
    spec: QuestionSpec, ports: QuestionPorts, send: Callable[[Mapping[str, Any]], None]
) -> None:
    """Read the question and its conversation from GitLab, let the model read the code, send the answer."""
    gitlab, config = ports.gitlab, spec.question_config
    snapshot = await gitlab.get_merge_request(spec.mr)
    note = await gitlab.get_note(spec.mr, spec.note_id)
    question = ask_text(note.body) if note is not None and not note.system else None
    bot = (await gitlab.bot()).username
    discussions = await gitlab.list_discussions(spec.mr)
    if note is None or not question or spec.note_id in replied_notes(discussions, bot):
        send({"type": "withdrawn"})  # deleted, edited, or answered meanwhile
        return
    # the secret-detection report, from GitLab: its values are held in memory only (design §3.7)
    reports = await fetch_reports(gitlab, spec.pipeline)
    summary = await gitlab.find_summary_note(spec.mr)
    budget = ReviewBudget(
        max_input_tokens=config.max_input_tokens,
        max_output_tokens=config.max_output_tokens,
        timeout_ms=config.timeout_min * 60_000,
        clock=ports.clock,
    )
    budget.confirming()  # a question has one phase: the whole limit
    adapter = _Usage(ports.adapter, send)
    async with ports.workspaces.open(snapshot, spec.max_workspace_bytes) as workspace:
        redact = Redactor(await whole_secrets(workspace, found_secrets(reports.secret_report)))
        changed = [
            f.path
            for f in await workspace.changed_files(workspace.merge_base, workspace.head_sha)
            if not is_ignored(f.path, config.ignore)
        ]
        context = ToolContext(
            workspace=workspace,
            review_range=ReviewRange(base=workspace.merge_base, head=workspace.head_sha),
            scope=ToolScope(question_scope(changed, config.components), config.max_expansions),
            reports=reports.reports,
            redact=redact,
        )
        limits = LoopLimits(
            max_turns=config.max_turns,
            max_input_tokens=config.max_input_tokens,
            max_output_tokens=config.max_output_tokens,
            max_output_tokens_per_call=adapter.capabilities(config.model).max_output_tokens,
            deadline_ms=budget.deadline_ms,
        )
        message = prompts.answer_message(
            conversation(
                snapshot,
                summary,
                discussions,
                bot,
                note,
                max_chars=config.max_conversation_chars,
                note_chars=config.max_note_chars,
            ),
            changed,
            question[: config.max_question_chars],
            asked_by=note.author_username,
        )
        result = await run_agent_loop(
            adapter=adapter,
            model=config.model,
            system=prompts.answer_system(config.instructions, config.max_answer_chars),
            first_message=redact(message),
            tools=ports.tool_factory(context),
            submission=ports.submission_factory(
                "submit_answer", prompts.SUBMIT_ANSWER, answer_submission(config.max_answer_chars)
            ),
            limits=limits,
            clock=ports.clock,
            budget=budget,
        )
    send({"type": "result", "answer": redact(result.output.answer), "model": config.model})


async def run_question(spec: QuestionSpec, ports: QuestionPorts, channel: Channel) -> None:
    """The question process: answer ``spec`` and report over ``channel``. ``drain`` or a closed standard input
    stops it at once — a question is short, and it runs again after the restart."""
    if spec.protocol != PROTOCOL_VERSION:
        _fail(channel, Failure(kind=FailureKind.INTERNAL, detail=f"question spec protocol {spec.protocol}"))
        return
    work = asyncio.create_task(answer_question(spec, ports, channel.send))
    stop: list[str] = []

    async def control() -> None:
        while True:
            message = await channel.receive()
            if message is None or message.get("type") in ("drain", "cancel"):
                stop.append("drain" if message is None else str(message["type"]))
                work.cancel()
                return

    listener = asyncio.create_task(control())
    try:
        await work
    except asyncio.CancelledError:
        if not stop:
            raise
        channel.send({"type": "stopped", "reason": stop[0]})
    except ReviewLimitReached as reached:
        _fail(channel, Failure(kind=FailureKind.REVIEW_LIMIT, detail=reached.kind))
    except ReportsUnavailable as error:
        _fail(channel, error.failure)
    except (LlmError, AgentLoopError, GitLabError, WorkspaceError) as error:
        _fail(channel, failure_of(error, step=None))
    except Exception as error:  # a bug: the log has the stack, the MR only the reference
        _fail(channel, Failure(kind=FailureKind.INTERNAL, detail=type(error).__name__))
        raise
    finally:
        listener.cancel()


def _fail(channel: Channel, failure: Failure) -> None:
    channel.send({"type": "failure", "failure": _FAILURE.dump_python(failure, mode="json")})


# ── the supervisor's part ────────────────────────────────────────────────────


@dataclass(frozen=True)
class QuestionStart:
    """What the service decided for a queued question, from GitLab and the MR's settings: run ``spec``, or
    end it at once — with ``reply`` (not allowed for this project, an invalid project file) or without one
    (the comment was deleted, edited or already answered)."""

    spec: QuestionSpec | None = None
    reply: str | None = None


class QuestionPreparer(Protocol):
    async def prepare_question(self, question: QuestionRecord) -> QuestionStart: ...


@dataclass(frozen=True)
class QuestionSettings:
    max_questions: int  # concurrency.max_questions
    max_memory_bytes: int  # review_process.max_memory_mb (the same limits as a review process)
    max_workspace_bytes: int  # review_process.max_workspace_mb
    work_dir: Path  # <work_dir>/<question id>
    daily_limit: TokenAmounts | None = None
    resets_at: str = "00:00Z"
    grace_s: float = 30.0
    time_margin_s: float = 60.0  # a question's own time limit stops it; the supervisor's comes later
    poll_s: float = 1.0
    retry_s: float = 30.0  # GitLab could not be read: questions wait this long
    child_secrets: Mapping[str, SecretValue] = field(default_factory=dict, repr=False)  # on stdin


class ChildProcess(Protocol):
    @property
    def pid(self) -> int: ...

    async def send(self, message: Mapping[str, Any]) -> None: ...

    def messages(self) -> Any: ...  # AsyncIterator[dict[str, Any]]

    def kill(self) -> None: ...

    async def wait(self) -> int: ...


class Launcher(Protocol):
    async def start(self, job_id: str, work_dir: Path) -> ChildProcess: ...


@dataclass
class _Question:
    record: QuestionRecord
    child: ChildProcess | None = None
    ended: dict[str, Any] | None = None
    stopped_for: Failure | None = None
    task: asyncio.Task[None] | None = field(default=None, repr=False)


class QuestionRunner:
    """Runs queued questions, each in its own process, at most ``max_questions`` at a time (design §4.7)."""

    def __init__(
        self,
        *,
        store: StateStore,
        gitlab: GitLabPort,
        preparer: QuestionPreparer,
        launcher: Launcher,
        settings: QuestionSettings,
        now: Callable[[], datetime],
        memory_of: Callable[[int], int | None],
    ) -> None:
        self.store = store
        self.gitlab = gitlab
        self.preparer = preparer
        self.launcher = launcher
        self.settings = settings
        self.now = now
        self.memory_of = memory_of
        self.running: dict[str, _Question] = {}
        self.draining = False
        self.changed: Callable[[], None] = lambda: None  # a question ended: look at the queue again
        self._paused_until = 0.0  # GitLab was down: no question starts before this (loop time)

    async def fill(self) -> int:
        """Start queued questions while fewer than ``max_questions`` run; returns how many started."""
        started = 0
        if asyncio.get_running_loop().time() < self._paused_until:
            return 0
        while not self.draining and len(self.running) < self.settings.max_questions:
            record = await self.store.start_next_question(self.settings.max_questions)
            if record is None:
                break
            run = _Question(record)
            self.running[record.id] = run
            run.task = asyncio.create_task(self._run(run), name=f"question {record.id}")
            started += 1
        return started

    async def drain(self, grace_s: float | None = None) -> None:
        """Stop every question process; their questions stay running and are queued again at the start."""
        self.draining = True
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
                run.child.kill()
        if pending:
            await asyncio.wait(pending)

    async def wait_idle(self) -> None:
        while self.running:
            await asyncio.wait([r.task for r in self.running.values() if r.task is not None])

    def _day(self) -> str:
        return budget_day(self.now(), self.settings.resets_at)

    async def _run(self, run: _Question) -> None:
        record = run.record
        work = self.settings.work_dir / record.id
        job = JobRef(JobKind.QUESTION, record.id, 1)
        reserved = False
        try:
            start = await self.preparer.prepare_question(record)
            if start.spec is None:
                await self._end(record, start.reply, failure=None)
                return
            spec = start.spec
            if self.settings.daily_limit is not None:
                config = spec.question_config
                amount = TokenAmounts(config.max_input_tokens, config.max_output_tokens)
                reserved = await self.store.reserve_budget(
                    job, amount, self.settings.daily_limit, self._day()
                )
                if not reserved:
                    reset = reset_text(self.settings.resets_at)
                    await self._end(
                        record, None, failure=Failure(kind=FailureKind.DAILY_BUDGET, detail=reset)
                    )
                    return
            work.mkdir(parents=True, exist_ok=True)
            run.child = await self.launcher.start(record.id, work)
            message: dict[str, Any] = spec.model_dump(mode="json")
            message["secrets"] = {k: v.reveal() for k, v in self.settings.child_secrets.items()}
            await run.child.send(message)
            if self.draining:
                await run.child.send({"type": "drain"})
            watch = asyncio.create_task(self._watch(run, spec))
            try:
                async for message in run.child.messages():
                    await self._handle(run, message)
                await run.child.wait()
            finally:
                watch.cancel()
            await self._conclude(run, spec)
        except GitLabError as error:  # GitLab down: queued again, tried after a pause
            log.warning("question %s waits: GitLab %s", record.id, error.kind.value)
            await self.store.requeue_question(record.id)
            self._paused_until = asyncio.get_running_loop().time() + self.settings.retry_s
        except Exception:
            log.exception("question %s failed", record.id)
            if run.child is not None:
                run.child.kill()
            await self._end(record, None, failure=Failure(kind=FailureKind.INTERNAL), quiet=True)
        finally:
            if reserved:
                await self.store.release_budget(job)
            await asyncio.to_thread(shutil.rmtree, work, True)
            self.running.pop(record.id, None)
            self.changed()

    async def _handle(self, run: _Question, message: Mapping[str, Any]) -> None:
        kind = message.get("type")
        if kind == "usage":
            await self.store.record_usage(
                UsageRecord(
                    job=JobRef(JobKind.QUESTION, run.record.id, 1),
                    call_no=message["call_no"],
                    step=ANSWER_STEP,
                    part_no=0,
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
        elif kind in ("result", "failure", "withdrawn", "stopped"):
            run.ended = dict(message)
        else:
            log.warning("question %s: unknown message %r", run.record.id, kind)

    async def _watch(self, run: _Question, spec: QuestionSpec) -> None:
        settings = self.settings
        loop = asyncio.get_running_loop()
        deadline = loop.time() + spec.question_config.timeout_min * 60 + settings.time_margin_s
        assert run.child is not None
        while True:
            await asyncio.sleep(settings.poll_s)
            memory = self.memory_of(run.child.pid)
            if memory is not None and memory > settings.max_memory_bytes:
                run.stopped_for = Failure(kind=FailureKind.MEMORY_LIMIT)
            elif loop.time() > deadline:
                run.stopped_for = Failure(kind=FailureKind.PROCESS_CRASHED, detail="it did not stop in time")
            if run.stopped_for is not None:
                log.warning("question %s stopped: %s", run.record.id, run.stopped_for.kind.value)
                run.child.kill()
                return

    async def _conclude(self, run: _Question, spec: QuestionSpec) -> None:
        record, ended = run.record, run.ended or {}
        kind = ended.get("type")
        if run.stopped_for is not None:
            await self._end(record, None, failure=run.stopped_for)
        elif kind == "result":
            limit = spec.question_config.max_answer_chars
            body = answer_body(str(ended.get("answer") or ""), str(ended.get("model") or ""), limit)
            posted = await post_reply(self.gitlab, record.mr, record.discussion_id, record.note_id, body)
            await self.store.finish_question(record.id, posted.note_id if posted else None, None)
        elif kind == "failure":
            await self._end(record, None, failure=_FAILURE.validate_python(ended["failure"]))
        elif kind == "withdrawn":
            await self._end(record, None, failure=None)
        elif kind == "stopped" or self.draining:
            log.info("question %s stopped for the shutdown; it runs again at the next start", record.id)
        else:
            await self._end(record, None, failure=Failure(kind=FailureKind.PROCESS_CRASHED))

    async def _end(
        self, record: QuestionRecord, reply: str | None, *, failure: Failure | None, quiet: bool = False
    ) -> None:
        """Finish a question without an answer: with ``reply`` or the failure's message as the answer to the
        comment (never twice), or silently (withdrawn)."""
        text = reply
        if failure is not None:
            text = question_failure_message(failure, reference=record.id).text
        posted: NoteRef | None = None
        if text is not None:
            try:
                posted = await post_reply(self.gitlab, record.mr, record.discussion_id, record.note_id, text)
            except GitLabError as error:
                if not quiet:
                    log.warning(
                        "question %s: the reply could not be posted (%s)", record.id, error.kind.value
                    )
        data = None if failure is None else _FAILURE.dump_python(failure, mode="json")
        await self.store.finish_question(record.id, posted.note_id if posted else None, data)


def leftover_question_dirs(work_dir: Path) -> list[Path]:
    """Work directories of questions a stopped service left behind (``q_*``)."""
    with contextlib.suppress(OSError):
        return [p for p in work_dir.iterdir() if p.name.startswith("q_")]
    return []
