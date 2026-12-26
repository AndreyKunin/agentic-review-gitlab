"""U-questions, the question process's side (plan step 15; application/question_handler.py): what it reads
from GitLab, what it sends to the model, what it reports and how it stops."""

import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx
import pytest

from ai_review.adapters.config.layering import effective_config, question_config
from ai_review.adapters.config.schema import validate_defaults
from ai_review.adapters.tools import read_only_tools
from ai_review.adapters.tools.submit_tools import SubmitTool
from ai_review.adapters.workspace.git_workspace import GitWorkspaceFactory
from ai_review.application.question_handler import (
    PROTOCOL_VERSION,
    QuestionPorts,
    QuestionSpec,
    config_to_json,
    reply_marker,
    run_question,
)
from ai_review.domain.secrets import SecretValue
from tests.emulators.gitlab_emu.model import Note
from tests.emulators.llm_emu.app import Emulator
from tests.emulators.llm_emu.engine import Scenario
from tests.support.fakes import FakeClock
from tests.support.gitlab_world import TOKENS, World, client_for
from tests.unit.config.helpers import complete_defaults
from tests.unit.engine.test_engine_with_emu import rule, tool
from tests.unit.llm.test_adapters_with_emu import _adapter
from tests.unit.supervisor.conftest import MemoryChannel

ANSWER = "Yes: `services/pipeline/db.py` line 2 builds the SQL by concatenation."
QUESTION = "/ai-review ask is the SQL in db.py safe?"
SCENARIO = {
    "rules": [
        rule(
            "answer",
            tool("read_file", path="services/pipeline/db.py"),
            tool("submit_answer", answer=ANSWER),
        )
    ]
}


@pytest.fixture
def answering(llm: Emulator) -> Emulator:
    llm.state.reset()
    llm.state.load_scenario(Scenario.model_validate(SCENARIO))
    return llm


@pytest.fixture
def qports(
    world: World, http: httpx.AsyncClient, llm_http: httpx.AsyncClient, served: str, tmp_path: Path
) -> QuestionPorts:
    return QuestionPorts(
        gitlab=client_for(http).read_only(world.ref.project_id),
        workspaces=GitWorkspaceFactory(
            gitlab_url=f"http://{served}", token=SecretValue(TOKENS["bot"]), work_dir=tmp_path / "work"
        ),
        adapter=_adapter("openai_compatible", llm_http),
        clock=FakeClock(),
        tool_factory=read_only_tools,
        submission_factory=SubmitTool,
    )


def ask(world: World, body: str = QUESTION, *, by: str = "dev") -> tuple[str, int]:
    state = world.emu.state
    author = next(u for u in state.users.values() if u.username == by)
    discussion, note = state.add_note(world.mr, body, author, individual=True)
    return discussion.id, note.id


def spec(world: World, discussion_id: str, note_id: int, **changes: Any) -> QuestionSpec:
    config = question_config(effective_config(validate_defaults(complete_defaults()), None))
    values: dict[str, Any] = {
        "question_id": "q_TEST",
        "project_id": world.ref.project_id,
        "mr_iid": world.ref.mr_iid,
        "discussion_id": discussion_id,
        "note_id": note_id,
        "config": config_to_json(replace(config, model="qwen")),
        "max_workspace_bytes": 50_000_000,
    }
    values.update(changes)
    return QuestionSpec(**values)


def _sent(llm: Emulator) -> str:
    return json.dumps([entry["body"] for entry in llm.state.log])


async def test_a_question_is_answered_from_the_mr_and_the_code(
    world: World, qports: QuestionPorts, answering: Emulator
) -> None:
    discussion, note_id = ask(world)
    channel = MemoryChannel()
    await run_question(spec(world, discussion, note_id), qports, channel)
    assert channel.types()[-1] == "result"
    assert channel.of("result")[0] == {"type": "result", "answer": ANSWER, "model": "qwen"}
    first = answering.state.log[0]["body"]
    assert "Review step: answer" in json.dumps(first)
    sent = _sent(answering)
    assert "is the SQL in db.py safe?" in sent and "asked by @dev" in sent
    assert "services/pipeline/db.py" in sent  # the changed files are listed
    assert "def find_user(conn, user_id)" in sent  # the tool read the file
    usage = channel.of("usage")
    assert [u["call_no"] for u in usage] == [1, 2] and all(u["input_tokens"] > 0 for u in usage)


async def test_the_conversation_includes_the_review_and_earlier_answers(
    world: World, qports: QuestionPorts, answering: Emulator
) -> None:
    state = world.emu.state
    bot = next(u for u in state.users.values() if u.username == "ai-review-bot")
    state.add_note(
        world.mr, "<!-- ai-review:summary -->\n### 🤖 AI review\nOne blocking finding.", bot, individual=True
    )
    earlier_d, earlier_n = ask(world, "/ai-review ask what does it change?")
    answer = f"It adds exports.\n\n{reply_marker(earlier_n)}"
    earlier = state.discussion(world.mr, earlier_d)
    state.reply(earlier, Note(id=state.ids.next("note"), body=answer, author=bot))
    discussion, note_id = ask(world)
    await run_question(spec(world, discussion, note_id), qports, MemoryChannel())
    sent = _sent(answering)
    assert "One blocking finding." in sent and "It adds exports." in sent


@pytest.mark.parametrize("change", ["deleted", "edited", "answered", "empty"])
async def test_a_withdrawn_question_is_not_sent_to_the_model(
    world: World, qports: QuestionPorts, answering: Emulator, change: str
) -> None:
    state = world.emu.state
    discussion, note_id = ask(world, "/ai-review ask" if change == "empty" else QUESTION)
    found = state.discussion(world.mr, discussion)
    if change == "deleted":
        world.mr.discussions.remove(found)
    elif change == "edited":
        found.notes[0].body = "never mind"
    elif change == "answered":
        bot = next(u for u in state.users.values() if u.username == "ai-review-bot")
        state.reply(
            found, Note(id=state.ids.next("note"), body=f"Done.\n\n{reply_marker(note_id)}", author=bot)
        )
    channel = MemoryChannel()
    await run_question(spec(world, discussion, note_id), qports, channel)
    assert channel.types() == ["withdrawn"] and answering.state.log == []


async def test_a_secret_in_the_code_never_reaches_the_model_nor_the_answer(
    world: World, qports: QuestionPorts, answering: Emulator
) -> None:
    from tests.unit.supervisor.test_review_process import _secret_pipeline

    value, pipeline = _secret_pipeline(world, None)
    answering.state.load_scenario(
        Scenario.model_validate(
            {
                "rules": [
                    rule(
                        "answer",
                        tool("read_file", path="services/pipeline/config.py"),
                        tool("submit_answer", answer=f"The key is {value}."),
                    )
                ]
            }
        )
    )
    discussion, note_id = ask(world, f"/ai-review ask is {value} a real key?")
    channel = MemoryChannel()
    pipeline_spec = spec(
        world, discussion, note_id, pipeline_project_id=pipeline.project_id, pipeline_id=pipeline.pipeline_id
    )
    assert value not in pipeline_spec.model_dump_json()
    await run_question(pipeline_spec, qports, channel)
    sent = _sent(answering)
    assert value not in sent and "[REDACTED: AWS access token]" in sent
    assert channel.of("result")[0]["answer"] == "The key is [REDACTED: AWS access token]."
    assert value not in json.dumps(channel.sent)


async def test_a_key_reported_by_its_begin_line_never_reaches_the_model(
    world: World, qports: QuestionPorts, answering: Emulator
) -> None:
    """F-a3b59c34: Secret Detection reports a private key by its BEGIN line; the lines below it were sent to
    the model as they are. The block runs to its END line, and none of its lines is sent."""
    from tests.unit.supervisor.test_review_process import _secret_pipeline

    header, footer = "-----BEGIN " + "SAMPLE DATA-----", "-----END " + "SAMPLE DATA-----"
    block = "\n".join(
        [header, "TWFkZVVwRmlyc3RMaW5lT2ZUaGVCbG9jaw", "TWFkZVVwU2Vjb25kTGluZU9mVGhlQmxvY2s=", footer]
    )
    _, pipeline = _secret_pipeline(world, None, header, f'KEY = """\n{block}\n"""\n')
    answering.state.load_scenario(
        Scenario.model_validate(
            {
                "rules": [
                    rule(
                        "answer",
                        tool("read_file", path="services/pipeline/config.py"),
                        tool("submit_answer", answer="It is a key."),
                    )
                ]
            }
        )
    )
    discussion, note_id = ask(world, "/ai-review ask is the key in config.py real?")
    await run_question(
        spec(world, discussion, note_id, pipeline_project_id=pipeline.project_id,
             pipeline_id=pipeline.pipeline_id),
        qports, MemoryChannel(),
    )  # fmt: skip
    sent = _sent(answering)
    assert "[REDACTED: AWS access token]" in sent
    assert not any(line in sent for line in block.splitlines()), sent


async def test_an_unreadable_secret_report_fails_before_the_model(
    world: World, qports: QuestionPorts, answering: Emulator
) -> None:
    from tests.unit.supervisor.test_review_process import _secret_pipeline

    _, pipeline = _secret_pipeline(world, b"{truncated")
    discussion, note_id = ask(world)
    channel = MemoryChannel()
    await run_question(
        spec(
            world,
            discussion,
            note_id,
            pipeline_project_id=pipeline.project_id,
            pipeline_id=pipeline.pipeline_id,
        ),
        qports,
        channel,
    )
    assert channel.of("failure")[0]["failure"]["kind"] == "analyser_reports_unavailable"
    assert answering.state.log == []


@pytest.mark.parametrize(
    ("fault", "kind"),
    [
        ("server_error", "provider_unavailable"),
        ("quota_exhausted", "quota_exhausted"),
        ("auth", "misconfigured"),
    ],
)
async def test_a_provider_problem_is_a_failure(
    world: World, qports: QuestionPorts, answering: Emulator, fault: str, kind: str
) -> None:
    from tests.emulators.llm_emu.engine import Fault

    answering.state.add_faults([Fault.model_validate({"kind": fault, "times": 100})])
    discussion, note_id = ask(world)
    channel = MemoryChannel()
    await run_question(spec(world, discussion, note_id), qports, channel)
    assert channel.of("failure")[0]["failure"]["kind"] == kind and channel.of("result") == []


async def test_a_model_that_never_answers_is_invalid_output(
    world: World, qports: QuestionPorts, answering: Emulator
) -> None:
    answering.state.load_scenario(Scenario.model_validate({"rules": [rule("answer", {"text": "Hmm."})]}))
    discussion, note_id = ask(world)
    channel = MemoryChannel()
    await run_question(spec(world, discussion, note_id), qports, channel)
    assert channel.of("failure")[0]["failure"]["kind"] == "invalid_model_output"


async def test_the_question_limit_ends_it(world: World, qports: QuestionPorts, answering: Emulator) -> None:
    config = question_config(effective_config(validate_defaults(complete_defaults()), None))
    tiny = replace(config, model="qwen", max_input_tokens=10, max_output_tokens=10)
    answering.state.load_scenario(
        Scenario.model_validate(
            {"rules": [rule("answer", tool("read_file", path="services/pipeline/db.py"))]}
        )
    )
    discussion, note_id = ask(world)
    channel = MemoryChannel()
    await run_question(spec(world, discussion, note_id, config=config_to_json(tiny)), qports, channel)
    (failure,) = channel.of("failure")
    assert failure["failure"]["kind"] == "review_limit"


async def test_a_workspace_over_its_limit_is_a_failure(
    world: World, qports: QuestionPorts, answering: Emulator
) -> None:
    discussion, note_id = ask(world)
    channel = MemoryChannel()
    await run_question(spec(world, discussion, note_id, max_workspace_bytes=1), qports, channel)
    assert channel.of("failure")[0]["failure"]["kind"] == "workspace_limit" and answering.state.log == []


@pytest.mark.parametrize("message", [{"type": "drain"}, None])
async def test_a_drain_or_a_closed_pipe_stops_it_at_once(
    world: World, qports: QuestionPorts, answering: Emulator, message: dict[str, Any] | None
) -> None:
    discussion, note_id = ask(world)
    channel = MemoryChannel()
    channel.inbox.put_nowait(message)
    await run_question(spec(world, discussion, note_id), qports, channel)
    assert channel.sent[-1]["type"] == "stopped" and channel.of("result") == []


async def test_a_spec_of_another_protocol_is_refused(world: World, qports: QuestionPorts) -> None:
    channel = MemoryChannel()
    await run_question(spec(world, "d", 1, protocol=PROTOCOL_VERSION + 1), qports, channel)
    assert channel.of("failure")[0]["failure"]["kind"] == "internal"


async def test_the_process_cannot_write_to_gitlab(world: World, qports: QuestionPorts) -> None:
    from ai_review.ports.gitlab import GitLabError, GitLabErrorKind

    with pytest.raises(GitLabError) as caught:
        await qports.gitlab.reply_in_discussion(world.ref, "d", "x")
    assert caught.value.kind is GitLabErrorKind.NOT_ALLOWED


async def test_the_model_is_told_the_answers_limit_and_how_to_write_it(
    world: World, qports: QuestionPorts, answering: Emulator
) -> None:
    config = question_config(effective_config(validate_defaults(complete_defaults()), None))
    short = replace(config, model="qwen", max_answer_chars=300)  # a project's review.questions
    discussion, note_id = ask(world)
    await run_question(
        spec(world, discussion, note_id, config=config_to_json(short)), qports, MemoryChannel()
    )
    first = json.dumps(answering.state.log[0]["body"])
    assert "at most 300 characters" in first and "well under that" in first
    assert "Start with the direct answer" in first and "no restating the question" in first
    assert '"maxLength": 300' in first  # submit_answer's schema holds the same limit


async def test_a_too_long_answer_goes_back_to_the_model_to_be_shortened(
    world: World, qports: QuestionPorts, answering: Emulator
) -> None:
    config = question_config(effective_config(validate_defaults(complete_defaults()), None))
    short = replace(config, model="qwen", max_answer_chars=40)
    answering.state.load_scenario(
        Scenario.model_validate(
            {
                "rules": [
                    rule(
                        "answer",
                        tool("submit_answer", answer="Yes. " + "It is long. " * 20),
                        tool("submit_answer", answer="Yes: db.py:2 concatenates SQL."),
                    )
                ]
            }
        )
    )
    discussion, note_id = ask(world)
    channel = MemoryChannel()
    await run_question(spec(world, discussion, note_id, config=config_to_json(short)), qports, channel)
    assert channel.of("result")[0]["answer"] == "Yes: db.py:2 concatenates SQL."
    second = json.dumps(answering.state.log[1]["body"])
    assert "answer: String should have at most 40 characters" in second  # sent back to be shortened
