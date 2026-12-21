"""U-questions, the supervisor's side (plan step 15; ``QuestionRunner`` in application/question_handler.py):
queue and limit, the daily budget, the reply under the comment (once), failures, GitLab outages and drain."""

import asyncio
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest

from ai_review.adapters.state.sqlite import SqliteStateStore
from ai_review.application.question_handler import (
    QuestionRunner,
    QuestionSettings,
    QuestionSpec,
    QuestionStart,
    config_to_json,
    reply_marker,
)
from ai_review.ports.config import QuestionConfig
from ai_review.ports.gitlab import GitLabError, GitLabErrorKind
from ai_review.ports.state import (
    JobKind,
    NewQuestion,
    QuestionRecord,
    QuestionStatus,
    TokenAmounts,
)
from tests.emulators.gitlab_emu.model import Note
from tests.support.gitlab_world import World, client_for

CONFIG = QuestionConfig(
    model="qwen",
    max_input_tokens=1000,
    max_output_tokens=100,
    timeout_min=5,
    max_turns=3,
    max_expansions=1,
    ignore=(),
    components=(),
    instructions=None,
    max_question_chars=2000,
    max_answer_chars=30,
    max_conversation_chars=60_000,
    max_note_chars=4000,
)
DAY_LIMIT = TokenAmounts(2500, 250)  # two questions of 1000/100 fit, a third does not


class ScriptedChild:
    """A question process in memory: it answers with ``script`` or hangs until drained or killed."""

    def __init__(self, script: list[dict[str, Any]] | None, pid: int) -> None:
        self.script = script
        self.pid = pid
        self.inbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self.received: list[dict[str, Any]] = []
        self.killed = asyncio.Event()

    async def send(self, message: Mapping[str, Any]) -> None:
        self.received.append(dict(message))
        await self.inbox.put(dict(message))

    async def messages(self) -> AsyncIterator[dict[str, Any]]:
        await self.inbox.get()  # the spec
        if self.script is not None:
            for message in self.script:
                yield message
            return
        drain = asyncio.ensure_future(self.inbox.get())
        killed = asyncio.ensure_future(self.killed.wait())
        done, _ = await asyncio.wait([drain, killed], return_when=asyncio.FIRST_COMPLETED)
        drain.cancel()
        killed.cancel()
        if drain in done:
            yield {"type": "stopped", "reason": "drain"}

    def kill(self) -> None:
        self.killed.set()

    async def wait(self) -> int:
        return 0


USAGE = {"type": "usage", "call_no": 1, "provider": "openai_compatible", "model": "qwen",
         "input_tokens": 300, "output_tokens": 40}  # fmt: skip


@dataclass
class Launcher:
    scripts: dict[str, list[dict[str, Any]] | None] = field(default_factory=dict)
    children: dict[str, ScriptedChild] = field(default_factory=dict)

    async def start(self, job_id: str, work_dir: Path) -> ScriptedChild:
        assert await asyncio.to_thread(work_dir.is_dir)
        default: list[dict[str, Any]] = [
            USAGE,
            {"type": "result", "answer": "It is safe: `db.py` uses a parameter.", "model": "qwen"},
        ]
        child = ScriptedChild(self.scripts.get(job_id, default), pid=len(self.children) + 1)
        self.children[job_id] = child
        return child


@dataclass
class Preparer:
    starts: dict[str, QuestionStart] = field(default_factory=dict)
    failures: int = 0  # the next calls fail as when GitLab is down
    asked: list[str] = field(default_factory=list)

    async def prepare_question(self, question: QuestionRecord) -> QuestionStart:
        self.asked.append(question.id)
        if self.failures:
            self.failures -= 1
            raise GitLabError(GitLabErrorKind.UNAVAILABLE)
        if question.id in self.starts:
            return self.starts[question.id]
        return QuestionStart(
            spec=QuestionSpec(
                question_id=question.id,
                project_id=question.mr.project_id,
                mr_iid=question.mr.mr_iid,
                discussion_id=question.discussion_id,
                note_id=question.note_id,
                config=config_to_json(CONFIG),
                max_workspace_bytes=1_000_000,
            )
        )


@dataclass
class Env:
    world: World
    store: SqliteStateStore
    runner: QuestionRunner
    launcher: Launcher
    preparer: Preparer
    memory: dict[int, int]

    def ask(self, body: str = "/ai-review ask is it safe?") -> tuple[str, int]:
        state = self.world.emu.state
        dev = next(u for u in state.users.values() if u.username == "dev")
        discussion, note = state.add_note(self.world.mr, body, dev, individual=True)
        return discussion.id, note.id

    async def queue(self, body: str = "/ai-review ask is it safe?") -> QuestionRecord:
        discussion, note_id = self.ask(body)
        return await self.store.create_question(
            NewQuestion(mr=self.world.ref, discussion_id=discussion, note_id=note_id, asked_by="dev")
        )

    def bot_notes(self) -> list[str]:
        return [
            n.body for d in self.world.mr.discussions for n in d.notes if n.author.username == "ai-review-bot"
        ]

    async def status(self, question: QuestionRecord) -> QuestionRecord:
        found = await self.store.get_question(question.id)
        assert found is not None
        return found


@pytest.fixture
async def env(world: World, http: httpx.AsyncClient, tmp_path: Path) -> AsyncIterator[Env]:
    launcher, preparer, memory = Launcher(), Preparer(), dict[int, int]()
    async with SqliteStateStore(tmp_path / "ai-review.db") as store:
        runner = QuestionRunner(
            store=store,
            gitlab=client_for(http),
            preparer=preparer,
            launcher=launcher,
            settings=QuestionSettings(
                max_questions=2,
                max_memory_bytes=300_000_000,
                max_workspace_bytes=1_000_000,
                work_dir=tmp_path / "work",
                daily_limit=DAY_LIMIT,
                grace_s=1.0,
                poll_s=0.02,
                retry_s=60.0,
            ),
            now=lambda: datetime(2026, 11, 30, 12, tzinfo=UTC),
            memory_of=lambda pid: memory.get(pid, 100_000_000),
        )
        yield Env(world, store, runner, launcher, preparer, memory)
        await runner.drain(0.2)


async def run_all(env: Env) -> None:
    await env.runner.fill()
    await env.runner.wait_idle()


async def test_an_answer_is_posted_once_in_a_note_of_its_own(
    env: Env, tmp_path: Path
) -> None:
    question = await env.queue()
    await run_all(env)
    done = await env.status(question)
    assert done.status is QuestionStatus.ANSWERED and done.answer_note_id is not None
    (reply,) = env.bot_notes()
    assert reply.startswith("It is safe: `db.py` uses a pa…\n\n<sub>🤖 AI answer (qwen)")  # cut at 30
    assert reply.endswith(reply_marker(question.note_id))
    discussion = env.world.emu.state.discussion(env.world.mr, question.discussion_id)
    assert discussion.individual and len(discussion.notes) == 1  # the comment: untouched
    assert f"#note_{question.note_id}).</sub>" in reply  # the answer links to the question
    usage = await env.store.usage_of_job(JobKind.QUESTION, question.id)
    assert (usage.calls, usage.input_tokens, usage.output_tokens) == (1, 300, 40)
    assert usage.reserved == TokenAmounts(0, 0)  # the reservation was released
    spec = env.launcher.children[question.id].received[0]
    assert spec["note_id"] == question.note_id and "is it safe" not in str(spec)  # a pointer, not the text
    assert not (tmp_path / "work" / question.id).exists()


async def test_an_answer_found_already_posted_is_not_posted_again(env: Env) -> None:
    question = await env.queue()
    state = env.world.emu.state
    bot = next(u for u in state.users.values() if u.username == "ai-review-bot")
    found = state.discussion(env.world.mr, question.discussion_id)
    state.reply(
        found,
        Note(id=state.ids.next("note"), body=f"Earlier.\n\n{reply_marker(question.note_id)}", author=bot),
    )
    await run_all(env)
    assert env.bot_notes() == [f"Earlier.\n\n{reply_marker(question.note_id)}"]
    assert (await env.status(question)).status is QuestionStatus.ANSWERED


async def test_at_most_max_questions_run_at_once(env: Env) -> None:
    questions = [await env.queue(f"/ai-review ask number {i}?") for i in range(3)]
    for q in questions:
        env.launcher.scripts[q.id] = None  # they hang
    assert await env.runner.fill() == 2 and len(env.runner.running) == 2
    await env.runner.drain(0.5)
    statuses = [(await env.status(q)).status for q in questions]
    assert statuses == [QuestionStatus.RUNNING, QuestionStatus.RUNNING, QuestionStatus.QUEUED]


async def test_a_question_the_service_ends_at_once_gets_the_reply_it_was_given(env: Env) -> None:
    question = await env.queue()
    env.preparer.starts[question.id] = QuestionStart(reply="AI review is not allowed for this project.")
    await run_all(env)
    (reply,) = env.bot_notes()
    assert reply.startswith("AI review is not allowed for this project.\n\n<sub>↩ In reply to")
    assert reply.endswith(f"#note_{question.note_id}).</sub>\n\n{reply_marker(question.note_id)}")
    assert question.id not in env.launcher.children  # no process
    assert (await env.status(question)).status is QuestionStatus.ANSWERED


async def test_a_withdrawn_question_ends_without_a_reply(env: Env) -> None:
    question = await env.queue()
    env.preparer.starts[question.id] = QuestionStart()
    other = await env.queue("/ai-review ask another?")
    env.launcher.scripts[other.id] = [{"type": "withdrawn"}]
    await run_all(env)
    assert env.bot_notes() == []
    for q in (question, other):
        done = await env.status(q)
        assert done.status is QuestionStatus.ANSWERED and done.answer_note_id is None and done.failure is None


@pytest.mark.parametrize(
    ("script", "kind", "text"),
    [
        (
            [
                {
                    "type": "failure",
                    "failure": {"kind": "provider_unavailable", "provider": "openai_compatible"},
                }
            ],
            "provider_unavailable",
            "the model provider (openai_compatible) was unavailable; ask again later",
        ),
        ([USAGE], "process_crashed", "an internal error stopped it"),
        (
            [{"type": "failure", "failure": {"kind": "review_limit", "detail": "input_tokens"}}],
            "review_limit",
            "it needed more than a question may use (budget.per_question)",
        ),
    ],
)
async def test_a_failed_question_says_why_under_the_comment(
    env: Env, script: list[dict[str, Any]], kind: str, text: str
) -> None:
    question = await env.queue()
    env.launcher.scripts[question.id] = script
    await run_all(env)
    (reply,) = env.bot_notes()
    assert reply.startswith("⚠️ The AI could not answer this question: ") and text in reply
    assert f"Reference: `{question.id}`" in reply and reply.endswith(reply_marker(question.note_id))
    done = await env.status(question)
    assert done.status is QuestionStatus.FAILED and done.failure is not None and done.failure["kind"] == kind


async def test_the_daily_budget_is_reserved_and_a_used_up_day_refuses_without_a_process(env: Env) -> None:
    from ai_review.ports.state import JobRef

    assert await env.store.reserve_budget(
        JobRef(JobKind.REVIEW, "rev_x", 1), TokenAmounts(2000, 200), DAY_LIMIT, "2026-11-30"
    )
    question = await env.queue()
    await run_all(env)
    (reply,) = env.bot_notes()
    assert "today's AI budget is used up; it resets at 00:00 UTC" in reply
    assert question.id not in env.launcher.children
    assert (await env.status(question)).status is QuestionStatus.FAILED


async def test_gitlab_down_queues_the_question_again_and_pauses(env: Env) -> None:
    question = await env.queue()
    env.preparer.failures = 1
    await run_all(env)
    assert (await env.status(question)).status is QuestionStatus.QUEUED and env.bot_notes() == []
    assert await env.runner.fill() == 0  # paused: GitLab was just down
    env.runner._paused_until = 0.0  # the pause is over
    await run_all(env)
    assert (await env.status(question)).status is QuestionStatus.ANSWERED and len(env.bot_notes()) == 1


async def test_a_process_over_its_memory_limit_is_stopped(env: Env) -> None:
    question = await env.queue()
    env.launcher.scripts[question.id] = None
    env.memory[1] = 400_000_000
    await run_all(env)
    (reply,) = env.bot_notes()
    assert "it used more memory than allowed" in reply
    done = await env.status(question)
    assert done.failure is not None and done.failure["kind"] == "memory_limit"


async def test_a_drained_question_stays_running_and_runs_again_after_the_restart(env: Env) -> None:
    question = await env.queue()
    env.launcher.scripts[question.id] = None
    await env.runner.fill()
    await asyncio.sleep(0.05)
    await env.runner.drain(1.0)
    assert {"type": "drain"} in env.launcher.children[question.id].received
    assert (await env.status(question)).status is QuestionStatus.RUNNING and env.bot_notes() == []
    assert await env.runner.fill() == 0  # draining: nothing new
    await env.store.requeue_interrupted()  # the next start
    assert (await env.status(question)).status is QuestionStatus.QUEUED


async def test_a_bug_while_running_fails_the_question_quietly(
    env: Env, caplog: pytest.LogCaptureFixture
) -> None:
    question = await env.queue()

    async def broken(record: QuestionRecord) -> QuestionStart:
        raise RuntimeError("bug")

    env.preparer.prepare_question = broken  # type: ignore[method-assign, assignment]
    await run_all(env)
    done = await env.status(question)
    assert done.status is QuestionStatus.FAILED and "failed" in caplog.text
    assert len(env.bot_notes()) == 1 and "an internal error stopped it" in env.bot_notes()[0]
