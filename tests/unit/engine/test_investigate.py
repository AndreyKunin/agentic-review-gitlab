"""U-child agents (plan R5; design §4.3 step 4, D5): the investigate tool — its answer contract, one level
only, its limits, checked quotes, failures, resume, attribution — and two questions in one turn under
llm-emu."""

import asyncio
import dataclasses
import hashlib
import json
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest

from ai_review.application.budget_guard import ReviewLimitReached
from ai_review.application.review_orchestrator import MemoryStepCache
from ai_review.application.steps import EngineContext
from ai_review.application.steps.investigate import Investigations, render_answer
from ai_review.application.steps.model import ComponentData, InvestigationData, ScopeResult, UsageData
from ai_review.application.threads import ThreadPlan
from ai_review.domain.scope import ToolScope
from ai_review.ports.config import InvestigationLimits
from ai_review.ports.llm import CompletionRequest, CompletionResult, LlmError, LlmErrorKind
from ai_review.ports.tools import ReviewRange
from tests.emulators.llm_emu.app import Emulator, create_emulator
from tests.emulators.llm_emu.engine import Scenario
from tests.support.scripted import ScriptedAdapter, call, result, submitting
from tests.unit.engine.conftest import MakeContext, sample_config
from tests.unit.engine.test_engine_with_emu import rule, tool
from tests.unit.engine.test_whole_review import WHOLE, _steps, _whole

DB = "services/pipeline/db.py"
DB_LINE_1 = "def find_user(conn, user_id):"
ANSWER = {"answer": "Only db.py defines it.", "status": "answered", "evidence": [
    {"file": DB, "lines": [1, 1], "quote": DB_LINE_1}]}  # fmt: skip


def _scope() -> ToolScope:
    scope = ScopeResult(
        affected=(ComponentData(component="data-pipeline", reason="r", paths=("services/pipeline/**",)),),
        excluded=(), changed_files=(DB,),
    )  # fmt: skip
    return ToolScope(scope.scope(), 5)


class Scopes:
    def __init__(self) -> None:
        self.numbers: list[int] = []

    def __call__(self, number: int) -> Any:
        @contextmanager
        def scope() -> Iterator[None]:
            self.numbers.append(number)
            yield

        return scope()


def _tool(
    context: EngineContext, cache: MemoryStepCache | None = None, scopes: Scopes | None = None
) -> Investigations:
    context.tool_scope = _scope()
    ws = context.workspace
    return Investigations(
        context, ReviewRange(base=ws.merge_base, head=ws.head_sha), "Adds exports.",
        key=lambda q, hints: hashlib.sha256(f"{q}|{hints}".encode()).hexdigest(),
        cache=cache or MemoryStepCache(), step_scope=scopes or Scopes(),
    )  # fmt: skip


def _config(**investigations: int) -> Any:
    limits = InvestigationLimits(**{"max_per_review": 8, "parallel": 3, "max_turns": 8, **investigations})
    return dataclasses.replace(sample_config(), investigations=limits)


async def test_the_answer_comes_back_with_checked_quotes(make_context: MakeContext) -> None:
    adapter = ScriptedAdapter(
        result(call("find_usages", symbol="find_user")), submitting("submit_answer", **ANSWER)
    )
    tool = _tool(make_context(adapter))
    output = await tool.run({"question": "Who calls find_user?", "hint_paths": [DB]})
    assert output.content == f"Answer (answered): Only db.py defines it.\n- {DB}:1: {DB_LINE_1}"
    (found,) = tool.found
    assert (found.number, found.status, found.unverified, found.calls) == (1, "answered", False, 2)


async def test_the_child_has_a_fresh_conversation_and_no_investigate(make_context: MakeContext) -> None:
    adapter = ScriptedAdapter(submitting("submit_answer", **ANSWER))
    await _tool(make_context(adapter)).run({"question": "Who calls find_user?", "hint_paths": [DB]})
    (request,) = adapter.requests
    assert request.system.startswith("Review step: investigate\n") and "never guess" in request.system
    names = {t.name for t in request.tools}
    assert "submit_answer" in names and {"find_usages", "read_file", "git_diff"} <= names
    assert "investigate" not in names and "submit_review" not in names  # one level only
    (message,) = request.messages
    assert message.text == (
        "## What the merge request does\nAdds exports.\n\n## Question\nWho calls find_user?\n\n"
        f"## Start with\n- {DB}"
    )


async def test_an_invented_quote_is_removed_and_the_answer_marked(make_context: MakeContext) -> None:
    invented = {
        **ANSWER,
        "evidence": [
            {"file": DB, "lines": [1, 1], "quote": "def find_user(conn):"},
            {"file": "web/app.ts", "lines": [1, 1], "quote": "export"},
        ],
    }
    tool = _tool(make_context(ScriptedAdapter(submitting("submit_answer", **invented))))
    output = await tool.run({"question": "q"})
    assert output.content.endswith("(unverified: a quoted line was not found in the code and was removed)")
    assert tool.found[0].evidence == () and tool.found[0].unverified  # out of scope counts as not found too


async def test_a_quote_may_differ_in_whitespace(make_context: MakeContext) -> None:
    spaced = {
        **ANSWER,
        "evidence": [{"file": DB, "lines": [1, 2], "quote": "def  find_user(conn,\tuser_id):"}],
    }
    tool = _tool(make_context(ScriptedAdapter(submitting("submit_answer", **spaced))))
    await tool.run({"question": "q"})
    assert len(tool.found[0].evidence) == 1 and not tool.found[0].unverified


async def test_at_most_max_per_review(make_context: MakeContext) -> None:
    tool = _tool(
        make_context(ScriptedAdapter(submitting("submit_answer", **ANSWER)), config=_config(max_per_review=1))
    )
    assert not (await tool.run({"question": "first"})).is_error
    refused = await tool.run({"question": "second"})
    assert refused.is_error and "No more investigations in this review (at most 1)" in refused.content


async def test_all_children_together_at_most_40_percent(make_context: MakeContext) -> None:
    adapter = ScriptedAdapter(submitting("submit_answer", **ANSWER))
    tool = _tool(make_context(adapter))
    tool.used = UsageData(input_tokens=int(0.4 * sample_config().max_input_tokens), output_tokens=0)
    refused = await tool.run({"question": "q"})
    assert (
        refused.is_error and "No budget left for investigations" in refused.content and adapter.requests == []
    )


async def test_a_child_that_runs_out_answers_partly(make_context: MakeContext) -> None:
    # 15 % of 600 tokens = 90 per child; the first call (100 in) uses it up: the second must submit
    config = dataclasses.replace(sample_config(), max_input_tokens=600)
    adapter = ScriptedAdapter(result(call("read_file", path=DB)), submitting("submit_answer", **ANSWER))
    tool = _tool(make_context(adapter, config=config))
    output = await tool.run({"question": "q"})
    assert output.content.startswith("Answer (partly):") and tool.found[0].status == "partly"


async def test_a_failing_model_gives_unknown_and_the_review_goes_on(make_context: MakeContext) -> None:
    adapter = ScriptedAdapter(LlmError(LlmErrorKind.UNAVAILABLE, provider="scripted"))
    tool = _tool(make_context(adapter))
    output = await tool.run({"question": "q"})
    assert (
        not output.is_error
        and output.content == "Answer (unknown): The investigation could not finish (unavailable)."
    )


async def test_the_per_review_limit_is_the_reviews(make_context: MakeContext) -> None:
    class Stop:
        def before_call(self) -> None:
            raise ReviewLimitReached("input_tokens", "reading")

        def record(self, usage: Any) -> None:
            pass

    tool = _tool(make_context(ScriptedAdapter(submitting("submit_answer", **ANSWER)), budget=Stop()))
    with pytest.raises(ReviewLimitReached):
        await tool.run({"question": "q"})


async def test_a_resumed_review_reuses_the_saved_answer(make_context: MakeContext) -> None:
    cache = MemoryStepCache()
    first = ScriptedAdapter(submitting("submit_answer", **ANSWER))
    await _tool(make_context(first), cache).run({"question": "Who calls find_user?"})
    again = ScriptedAdapter(submitting("submit_answer", **ANSWER))
    tool = _tool(make_context(again), cache)
    output = await tool.run({"question": "Who calls find_user?"})
    assert again.requests == [] and output.content.startswith("Answer (answered):")
    assert tool.started == 0  # a saved answer does not count against the limit


async def test_calls_are_attributed_to_the_child(make_context: MakeContext) -> None:
    scopes = Scopes()
    tool = _tool(make_context(ScriptedAdapter(submitting("submit_answer", **ANSWER))), scopes=scopes)
    await tool.run({"question": "a"})
    await tool.run({"question": "b"})
    assert scopes.numbers == [1, 2]


class Slow(ScriptedAdapter):
    def __init__(self, *replies: Any) -> None:
        super().__init__(*replies)
        self.running = self.most = 0

    async def complete(self, request: CompletionRequest) -> CompletionResult:
        self.running += 1
        self.most = max(self.most, self.running)
        await asyncio.sleep(0.05)
        self.running -= 1
        return await super().complete(request)


@pytest.mark.parametrize(("parallel", "most"), [(1, 1), (3, 3)])
async def test_children_at_the_same_time(make_context: MakeContext, parallel: int, most: int) -> None:
    adapter = Slow(submitting("submit_answer", **ANSWER))
    tool = _tool(make_context(adapter, config=_config(parallel=parallel)))
    await asyncio.gather(*(tool.run({"question": f"q{n}"}) for n in range(3)))
    assert adapter.most == most


async def test_invalid_arguments(make_context: MakeContext) -> None:
    tool = _tool(make_context(ScriptedAdapter(submitting("submit_answer", **ANSWER))))
    assert (await tool.run({"question": ""})).is_error
    assert (await tool.run({"question": "q", "hint_paths": "x"})).is_error


def test_how_an_answer_reads() -> None:
    found = InvestigationData(number=1, question="q", answer="No.", status="unknown", unverified=True)
    assert (
        render_answer(found)
        == "Answer (unknown): No.\n(unverified: a quoted line was not found in the code and was removed)"
    )


# ── two questions in one turn, under llm-emu (plan R5 done when) ─────────────

TWO_QUESTIONS = {
    "tool_calls": [
        {"name": "investigate", "arguments": {"question": "Who calls find_user?"}},
        {"name": "investigate", "arguments": {"question": "Is export used elsewhere?"}},
    ]
}


@pytest.fixture
def emulator() -> Emulator:
    scenario = json.loads(json.dumps(WHOLE))
    review_rule = next(r for r in scenario["rules"] if r["match"]["system_contains"] == "Review step: review")
    review_rule["replies"] = [TWO_QUESTIONS, review_rule["replies"][-1]]
    scenario["rules"].insert(
        0,
        rule(
            "investigate",
            tool("find_usages", symbol="find_user"),
            tool(
                "submit_answer",
                answer="No callers outside db.py.",
                status="answered",
                evidence=[{"file": DB, "lines": [1, 1], "quote": DB_LINE_1}],
            ),
        ),
    )
    emu = create_emulator()
    emu.state.load_scenario(Scenario.model_validate(scenario))
    return emu


@pytest.fixture
async def http(emulator: Emulator) -> Any:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=emulator.api)) as client:
        yield client


async def test_two_questions_in_one_turn_and_only_answers_in_the_review(
    http: httpx.AsyncClient, emulator: Emulator, repo: Path
) -> None:
    engine = await _whole(http, repo)
    steps = _steps(emulator)
    # llm-emu's replies for a step are one sequence: one child reads (find_usages), then both answer
    assert steps.count("investigate") == 3 and steps.count("review") == 2
    review_requests = [
        e["body"] for e in emulator.state.log if "Review step: review" in json.dumps(e["body"])
    ]
    second = json.dumps(review_requests[1], ensure_ascii=False)
    assert second.count("Answer (answered): No callers outside db.py.") == 2
    assert "No uses of find_user" not in second  # the children's reading stays in their conversations
    assert [i.question for i in engine.investigations] == [
        "Who calls find_user?",
        "Is export used elsewhere?",
    ]
    assert engine.review is not None and engine.review.usage.input_tokens > sum(
        i.usage.input_tokens for i in engine.investigations
    )


async def test_the_summary_note_lists_the_investigations(
    http: httpx.AsyncClient, emulator: Emulator, repo: Path
) -> None:
    from ai_review.application.steps.publish import summary_note

    engine = await _whole(http, repo)
    note = summary_note(engine, ThreadPlan(findings={}, new_threads=(), replies=(), changes={}, rows=()))
    assert (
        "**Investigations:** Who calls find_user? → No callers outside db.py. (answered) · "
        "Is export used elsewhere? → No callers outside db.py. (answered)"
    ) in note


async def test_a_childs_calls_are_recorded_as_step_investigate(
    http: httpx.AsyncClient, emulator: Emulator, repo: Path
) -> None:
    from ai_review.adapters.tools import read_only_tools
    from ai_review.adapters.tools.submit_tools import SubmitTool
    from ai_review.application.review_orchestrator import CURRENT_STEP, run_whole_review
    from ai_review.domain.failures import BatchRef, ReviewStep
    from tests.support.fakes import FakeClock
    from tests.unit.engine.test_engine_with_emu import _config, _workspace
    from tests.unit.llm.test_adapters_with_emu import _adapter

    inner = _adapter("openai_compatible", http)
    seen: list[Any] = []

    class Recording:
        name = inner.name

        def capabilities(self, model: str) -> Any:
            return inner.capabilities(model)

        async def complete(self, request: CompletionRequest) -> CompletionResult:
            seen.append(CURRENT_STEP.get())
            return await inner.complete(request)

    await run_whole_review(
        config=_config(),
        adapter=Recording(),
        workspace=_workspace(repo),
        clock=FakeClock(),
        tool_factory=read_only_tools,
        submission_factory=SubmitTool,
    )
    children = [s for s in seen if s is not None and s[0] is ReviewStep.INVESTIGATE]
    assert {s[1] for s in children} == {BatchRef(number=1, total=8), BatchRef(number=2, total=8)}
    assert [s[0] for s in seen if s is not None].count(ReviewStep.REVIEW) == 2
