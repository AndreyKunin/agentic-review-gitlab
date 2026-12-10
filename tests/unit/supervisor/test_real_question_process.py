"""The real thing end to end (plan step 15): a question comes in through the service, the supervisor's
``QuestionRunner`` starts ``ai-review question-process`` as an OS process, which clones from gitlab-emu and
talks to llm-emu over real sockets; the answer is posted under the question, once."""

import asyncio
import sys
from datetime import UTC, datetime
from pathlib import Path

import httpx

from ai_review.adapters.config.layering import GitLabMrSettings
from ai_review.adapters.config.loader import read_yaml_file
from ai_review.adapters.config.schema import validate_defaults
from ai_review.adapters.state.sqlite import SqliteStateStore
from ai_review.adapters.state.summary_note import SummaryNoteStore
from ai_review.application.question_handler import QuestionRunner, QuestionSettings, reply_marker
from ai_review.application.service import NoteEvent, ReviewService
from ai_review.application.supervisor import SubprocessLauncher, proc_memory
from ai_review.domain.secrets import SecretValue
from ai_review.ports.state import JobKind, NewConfigRevision, NewQuestion, QuestionStatus, TokenAmounts
from tests.emulators.llm_emu.app import Emulator
from tests.emulators.llm_emu.engine import Scenario
from tests.support.gitlab_world import TOKENS, World, client_for
from tests.unit.supervisor.test_question_process import ANSWER, QUESTION, SCENARIO
from tests.unit.supervisor.test_real_review_process import defaults_file


async def test_a_real_question_process_answers_and_the_supervisor_posts_it(
    world: World, http: httpx.AsyncClient, served: str, served_llm: str, llm: Emulator, tmp_path: Path
) -> None:
    llm.state.reset()
    llm.state.load_scenario(Scenario.model_validate(SCENARIO))
    path = defaults_file(tmp_path)
    gitlab = client_for(http)
    state = world.emu.state
    dev = next(u for u in state.users.values() if u.username == "dev")
    discussion, note = state.add_note(world.mr, QUESTION, dev, individual=True)
    async with SqliteStateStore(tmp_path / "ai-review.db") as store:
        await store.add_config_revision(NewConfigRevision(content_sha256="0" * 64, submitted_by="seed"))
        await store.activate_config_revision(1)
        service = ReviewService(
            store=store,
            gitlab=gitlab,
            mr_state=SummaryNoteStore(gitlab),
            settings=GitLabMrSettings(
                validate_defaults(read_yaml_file(path)),
                gitlab,
                project_file_name="ai-review-rules.yaml",
                config_revision=1,
            ),
            max_workspace_bytes=200_000_000,
        )
        runner = QuestionRunner(
            store=store,
            gitlab=gitlab,
            preparer=service,
            launcher=SubprocessLauncher(
                [sys.executable, "-m", "ai_review.cli", "question-process"],
                extra_env={
                    "GITLAB_URL": f"http://{served}",
                    "AI_REVIEW_DEFAULTS_FILE": str(path),
                    "VLLM_BASE_URL": f"http://{served_llm}/v1",
                },
                # on stdin only (design §8.8); GITLAB_READ_TOKEN hidden as the service does (a CI variable
                # of that name broke the clone from the emulator, 2026-12-10)
                hidden=("GITLAB_API_TOKEN", "GITLAB_READ_TOKEN"),
            ),
            settings=QuestionSettings(
                child_secrets={"GITLAB_API_TOKEN": SecretValue(TOKENS["bot"])},
                max_questions=2,
                max_memory_bytes=2_000_000_000,
                max_workspace_bytes=200_000_000,
                work_dir=tmp_path / "work",
                daily_limit=TokenAmounts(10_000_000, 1_000_000),
                poll_s=0.2,
            ),
            now=lambda: datetime(2026, 11, 30, 12, tzinfo=UTC),
            memory_of=proc_memory,
        )
        event = NoteEvent(
            mr=world.ref,
            discussion_id=discussion.id,
            note_id=note.id,
            user_id=dev.id,
            username="dev",
            text=QUESTION,
        )
        assert await service.handle_command(event) == "queued"
        assert await runner.fill() == 1
        await asyncio.wait_for(runner.wait_idle(), 90)
        record = await store.create_question(
            NewQuestion(mr=world.ref, discussion_id=discussion.id, note_id=note.id, asked_by="dev")
        )
        assert not record.created
        done = await store.get_question(record.id)
        assert done is not None and done.status is QuestionStatus.ANSWERED, done and done.failure
        (reply,) = [n for n in state.discussion(world.mr, discussion.id).notes if n.author.username != "dev"]
        assert reply.id == done.answer_note_id
        assert reply.body.startswith(ANSWER) and reply.body.endswith(reply_marker(note.id))
        usage = await store.usage_of_job(JobKind.QUESTION, record.id)
        assert usage.calls == len(llm.state.log) == 2 and usage.reserved == TokenAmounts(0, 0)
        assert not (tmp_path / "work" / record.id).exists()
        # the next round finds it answered: no second process, no second reply
        assert await service.catch_up() == 0
        assert await runner.fill() == 0
        assert await store.integrity_check() == []
