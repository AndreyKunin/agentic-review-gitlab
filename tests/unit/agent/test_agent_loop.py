"""U-agent loop (test plan §3): every way a step's conversation can end leads to a defined result."""

import asyncio
from collections.abc import Mapping, Sequence
from typing import Any

import pytest
from pydantic import BaseModel, ConfigDict, Field

from ai_review.adapters.tools.submit_tools import SubmitTool
from ai_review.application.agent_loop import (
    FINAL_CALLS,
    MAX_CALLS_PER_TURN,
    STEP_LABEL,
    AgentLoopError,
    AgentLoopErrorKind,
    AgentResult,
    LoopLimits,
    call_line,
    run_agent_loop,
)
from ai_review.domain.failures import FailureKind
from ai_review.ports.llm import (
    ARGUMENTS_ERROR,
    CacheHint,
    CompletionRequest,
    CompletionResult,
    LlmError,
    LlmErrorKind,
    Message,
    TextPart,
    ToolCallPart,
    ToolResultPart,
    ToolSpec,
    Usage,
)
from ai_review.ports.tools import ToolOutput
from tests.support.fakes import FakeClock
from tests.support.scripted import ScriptedAdapter, call, result


class Findings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    findings: list[str]
    summary: str = Field(min_length=1)


SUBMIT = SubmitTool("submit_findings", "Submit the findings.", Findings)
GOOD = {"findings": ["SQL built by concatenation"], "summary": "One problem."}
LIMITS = LoopLimits(
    max_turns=4, max_input_tokens=100_000, max_output_tokens=10_000, max_output_tokens_per_call=1000
)


def submit(call_id: str = "s1", **arguments: Any) -> ToolCallPart:
    return call("submit_findings", call_id, **(arguments or GOOD))


class EchoTool:
    def __init__(self, name: str = "read_file", error: bool = False) -> None:
        self.spec = ToolSpec(
            name=name, description="Read.", input_schema={"type": "object", "properties": {}}
        )
        self.seen: list[Mapping[str, Any]] = []
        self.error = error

    async def run(self, arguments: Mapping[str, Any]) -> ToolOutput:
        self.seen.append(arguments)
        return ToolOutput(f"{self.spec.name}: {dict(arguments)}", is_error=self.error)


async def loop(
    adapter: ScriptedAdapter,
    *,
    tools: Sequence[Any] = (),
    limits: LoopLimits = LIMITS,
    clock: FakeClock | None = None,
    budget: Any = None,
) -> AgentResult[Findings]:
    return await run_agent_loop(
        adapter=adapter,
        model="m",
        system="You review code.",
        first_message="Here is the diff.",
        tools=list(tools),
        submission=SUBMIT,
        limits=limits,
        clock=clock or FakeClock(),
        budget=budget,
    )


def _tool_names(request: CompletionRequest) -> list[str]:
    return [t.name for t in request.tools]


def _last(request: CompletionRequest) -> Message:
    return request.messages[-1]


def _result_text(request: CompletionRequest) -> str:
    """The first tool result of the request's last message."""
    part = _last(request).parts[0]
    assert isinstance(part, ToolResultPart)
    return part.content


# ── ending well ──────────────────────────────────────────────────────────────


async def test_an_immediate_submit_ends_the_step() -> None:
    adapter = ScriptedAdapter(result(submit()))
    outcome = await loop(adapter, tools=[EchoTool()])
    assert outcome.output == Findings(**GOOD)
    assert (outcome.calls, outcome.tool_rounds, outcome.forced, outcome.usage) == (
        1,
        0,
        False,
        Usage(100, 10),
    )
    (request,) = adapter.requests
    assert (request.system, request.model, request.cache_hint) == ("You review code.", "m", CacheHint.PREFIX)
    assert request.messages == (Message(role="user", parts=(TextPart("Here is the diff."),)),)
    assert _tool_names(request) == ["read_file", "submit_findings"]
    assert request.max_output_tokens == 1000


async def test_tool_rounds_then_submit() -> None:
    tool = EchoTool()
    adapter = ScriptedAdapter(
        result(call("read_file", path="a.py")), result(call("read_file", "c2", path="b.py")), result(submit())
    )
    outcome = await loop(adapter, tools=[tool])
    assert [dict(a) for a in tool.seen] == [{"path": "a.py"}, {"path": "b.py"}]
    assert (outcome.calls, outcome.tool_rounds, outcome.usage) == (3, 2, Usage(300, 30))
    second = adapter.requests[1]
    assert second.messages[-1] == Message(
        role="tool", parts=(ToolResultPart("c1", "read_file: {'path': 'a.py'}"),)
    )
    assert [m.role for m in outcome.messages] == [
        "user",
        "assistant",
        "tool",
        "assistant",
        "tool",
        "assistant",
    ]


async def test_parallel_tool_calls_run_together_and_answer_in_order() -> None:
    started: list[str] = []
    both = asyncio.Event()

    class Waiting(EchoTool):
        async def run(self, arguments: Mapping[str, Any]) -> ToolOutput:
            started.append(arguments["path"])
            if len(started) == 2:
                both.set()
            await asyncio.wait_for(both.wait(), 2)  # finishes only if both run at the same time
            return ToolOutput(f"read {arguments['path']}")

    adapter = ScriptedAdapter(
        result(call("read_file", "c1", path="a"), call("read_file", "c2", path="b")), result(submit())
    )
    await loop(adapter, tools=[Waiting()])
    results = adapter.requests[1].messages[-1].parts
    assert [(r.call_id, r.content) for r in results] == [("c1", "read a"), ("c2", "read b")]  # type: ignore[union-attr]


async def test_tool_errors_unknown_tools_and_bad_arguments_go_back_to_the_model() -> None:
    bad_json = ToolCallPart(
        call_id="c3", tool_name="read_file", arguments={}, arguments_error=ARGUMENTS_ERROR
    )
    adapter = ScriptedAdapter(
        result(call("read_file", "c1"), call("delete_repo", "c2"), bad_json), result(submit())
    )
    await loop(adapter, tools=[EchoTool(error=True)])
    parts = adapter.requests[1].messages[-1].parts
    assert parts == (
        ToolResultPart("c1", "read_file: {}", is_error=True),
        ToolResultPart("c2", "No tool 'delete_repo' here. Tools: read_file, submit_findings.", is_error=True),
        ToolResultPart("c3", f"Invalid arguments: {ARGUMENTS_ERROR}.", is_error=True),
    )


async def test_too_many_calls_in_one_reply() -> None:
    calls = [call("read_file", f"c{n}", n=n) for n in range(MAX_CALLS_PER_TURN + 2)]
    tool = EchoTool()
    adapter = ScriptedAdapter(result(*calls), result(submit()))
    await loop(adapter, tools=[tool])
    assert len(tool.seen) == MAX_CALLS_PER_TURN
    parts = adapter.requests[1].messages[-1].parts
    assert len(parts) == MAX_CALLS_PER_TURN + 2
    assert parts[-1] == ToolResultPart(
        f"c{MAX_CALLS_PER_TURN + 1}",
        f"Not run: at most {MAX_CALLS_PER_TURN} tool calls per reply.",
        is_error=True,
    )


async def test_a_valid_submit_wins_over_other_calls_in_the_same_reply() -> None:
    tool = EchoTool()
    adapter = ScriptedAdapter(result(call("read_file"), submit(), submit("s2", findings=[], summary="other")))
    outcome = await loop(adapter, tools=[tool])
    assert outcome.output == Findings(**GOOD) and tool.seen == []


async def test_a_reply_without_tool_calls_is_reminded() -> None:
    adapter = ScriptedAdapter(result(TextPart("I think it is fine.")), result(submit()))
    outcome = await loop(adapter)
    assert _last(adapter.requests[1]) == Message(
        role="user",
        parts=(TextPart("Use the tools if you need more information, then call submit_findings."),),
    )
    assert outcome.tool_rounds == 1


async def test_an_empty_reply_is_not_sent_back_empty() -> None:
    adapter = ScriptedAdapter(result(TextPart("  ")), result(submit()))
    await loop(adapter)
    assert adapter.requests[1].messages[1] == Message(role="assistant", parts=(TextPart("(empty reply)"),))


# ── the schema ───────────────────────────────────────────────────────────────


async def test_an_invalid_submit_is_corrected() -> None:
    adapter = ScriptedAdapter(result(submit(findings="not a list")), result(submit("s2")))
    outcome = await loop(adapter)
    feedback = _last(adapter.requests[1]).parts[0]
    assert isinstance(feedback, ToolResultPart) and feedback.is_error and feedback.call_id == "s1"
    assert feedback.content.startswith("Not accepted: the submission does not match the schema.\n- findings:")
    assert "- summary: Field required" in feedback.content
    assert outcome.output == Findings(**GOOD)


async def test_submit_arguments_that_are_not_json_are_corrected_too() -> None:
    broken = ToolCallPart(
        call_id="s1", tool_name="submit_findings", arguments={}, arguments_error=ARGUMENTS_ERROR
    )
    adapter = ScriptedAdapter(result(broken), result(submit("s2")))
    await loop(adapter)
    feedback = _last(adapter.requests[1]).parts[0]
    assert isinstance(feedback, ToolResultPart) and f"(top level): {ARGUMENTS_ERROR}" in feedback.content


async def test_other_calls_beside_an_invalid_submit_are_not_run() -> None:
    tool = EchoTool()
    adapter = ScriptedAdapter(result(call("read_file"), submit(summary="")), result(submit("s2")))
    await loop(adapter, tools=[tool])
    parts = _last(adapter.requests[1]).parts
    assert parts[0] == ToolResultPart(
        "c1", "Not run: submit_findings was called in the same reply.", is_error=True
    )
    assert tool.seen == []


async def test_the_third_invalid_submit_ends_the_step() -> None:
    adapter = ScriptedAdapter(result(submit(summary="")))
    with pytest.raises(AgentLoopError) as caught:
        await loop(adapter)
    assert caught.value.kind is AgentLoopErrorKind.INVALID_OUTPUT
    assert caught.value.failure_kind is FailureKind.INVALID_MODEL_OUTPUT
    assert (caught.value.calls, len(adapter.requests)) == (3, 3)  # 2 corrections, then give up
    assert caught.value.usage == Usage(300, 30)


# ── limits: submit now ───────────────────────────────────────────────────────


async def test_after_the_last_tool_round_the_model_must_submit() -> None:
    tool = EchoTool()
    limits = LoopLimits(
        max_turns=2, max_input_tokens=100_000, max_output_tokens=10_000, max_output_tokens_per_call=1000
    )
    adapter = ScriptedAdapter(
        result(call("read_file", "c1")),
        result(call("read_file", "c2")),
        result(call("read_file", "c3")),
        result(submit()),
    )
    outcome = await loop(adapter, tools=[tool], limits=limits)
    assert len(tool.seen) == 2  # the third request is not run
    told = _last(adapter.requests[3]).parts[0]
    assert told == ToolResultPart(
        "c3",
        "Not run. This step has used all 2 tool rounds. "
        "Call submit_findings now with what you have found so far.",
        is_error=True,
    )
    # the same tools as before, so the provider's prompt cache still serves the request
    assert _tool_names(adapter.requests[3]) == ["read_file", "submit_findings"]
    assert outcome.forced and outcome.tool_rounds == 2


async def test_after_submit_now_tool_calls_are_not_run_and_the_last_call_offers_only_submitting() -> None:
    tool = EchoTool()
    limits = LoopLimits(
        max_turns=1, max_input_tokens=100_000, max_output_tokens=10_000, max_output_tokens_per_call=1000
    )
    assert FINAL_CALLS == 3
    adapter = ScriptedAdapter(
        result(call("read_file", "c1")),
        result(call("read_file", "c2")),  # the round limit is reached: told to submit, not run
        result(call("read_file", "c3")),  # final call 1: still not submitting, not run
        result(call("read_file", "c4")),  # final call 2: not run
        result(submit()),  # final call 3, the last one
    )
    outcome = await loop(adapter, tools=[tool], limits=limits)
    assert len(tool.seen) == 1
    both = ["read_file", "submit_findings"]
    assert [_tool_names(r) for r in adapter.requests] == [both, both, both, both, ["submit_findings"]]
    assert outcome.forced


async def test_the_input_token_share_is_projected_from_the_last_call() -> None:
    limits = LoopLimits(
        max_turns=10, max_input_tokens=250, max_output_tokens=10_000, max_output_tokens_per_call=1000
    )
    adapter = ScriptedAdapter(
        result(call("read_file", "c1")), result(call("read_file", "c2")), result(submit())
    )
    outcome = await loop(adapter, tools=[EchoTool()], limits=limits)
    # after call 2: used 200 + next ~100 > 250 → submit now
    assert _result_text(adapter.requests[2]).startswith(
        "Not run. This step has used its share of input tokens."
    )
    assert outcome.forced and outcome.calls == 3


async def test_the_output_token_share() -> None:
    limits = LoopLimits(
        max_turns=10, max_input_tokens=100_000, max_output_tokens=500, max_output_tokens_per_call=1000
    )
    adapter = ScriptedAdapter(result(call("read_file"), usage=Usage(10, 300)), result(submit()))
    outcome = await loop(adapter, tools=[EchoTool()], limits=limits)
    assert "share of output tokens" in _result_text(adapter.requests[1])
    assert outcome.forced


async def test_the_time_limit() -> None:
    clock = FakeClock()
    limits = LoopLimits(
        max_turns=10,
        max_input_tokens=100_000,
        max_output_tokens=10_000,
        max_output_tokens_per_call=1000,
        deadline_ms=5_000,
    )

    def slow(request: CompletionRequest) -> CompletionResult:
        clock.advance(6_000)
        return result(call("read_file"))

    adapter = ScriptedAdapter(slow, result(submit()))
    outcome = await loop(adapter, tools=[EchoTool()], limits=limits, clock=clock)
    assert "This step has used its time." in _result_text(adapter.requests[1])
    assert outcome.forced


async def test_no_time_at_all_means_submit_from_the_start() -> None:
    limits = LoopLimits(
        max_turns=10,
        max_input_tokens=100_000,
        max_output_tokens=10_000,
        max_output_tokens_per_call=1000,
        deadline_ms=0,
    )
    adapter = ScriptedAdapter(result(submit()))
    outcome = await loop(adapter, tools=[EchoTool()], limits=limits)
    first = adapter.requests[0]
    assert first.messages[0].parts == (
        TextPart("Here is the diff."),
        TextPart("This step has used its time. Call submit_findings now with what you have found so far."),
    )
    assert _tool_names(first) == ["read_file", "submit_findings"] and outcome.forced


async def test_text_replies_use_up_rounds_too() -> None:
    limits = LoopLimits(
        max_turns=1, max_input_tokens=100_000, max_output_tokens=10_000, max_output_tokens_per_call=1000
    )
    adapter = ScriptedAdapter(result(TextPart("thinking")), result(submit()))
    outcome = await loop(adapter, limits=limits)
    assert _last(adapter.requests[1]).text == (
        "This step has used all 1 tool rounds. Call submit_findings now with what you have found so far."
    )
    assert outcome.forced


async def test_after_submit_now_other_tools_are_refused() -> None:
    limits = LoopLimits(
        max_turns=0, max_input_tokens=100_000, max_output_tokens=10_000, max_output_tokens_per_call=1000
    )
    adapter = ScriptedAdapter(result(call("read_file")), result(TextPart("ok")), result(submit()))
    tool = EchoTool()
    outcome = await loop(adapter, tools=[tool], limits=limits)
    assert tool.seen == []
    assert adapter.requests[0].messages[0].parts[1] == TextPart(
        "This step has used all 0 tool rounds. Call submit_findings now with what you have found so far."
    )
    assert _last(adapter.requests[1]).parts[0] == ToolResultPart(
        "c1",
        "Not run. Only submitting is possible now. Call submit_findings now with what you have found so far.",
        is_error=True,
    )
    assert _last(adapter.requests[2]).text == (
        "Only submitting is possible now. Call submit_findings now with what you have found so far."
    )
    assert outcome.forced and outcome.calls == 3


async def test_a_model_that_never_submits() -> None:
    limits = LoopLimits(
        max_turns=2, max_input_tokens=100_000, max_output_tokens=10_000, max_output_tokens_per_call=1000
    )
    adapter = ScriptedAdapter(result(TextPart("no")))
    with pytest.raises(AgentLoopError) as caught:
        await loop(adapter, limits=limits)
    assert caught.value.kind is AgentLoopErrorKind.NO_SUBMISSION
    assert len(adapter.requests) == 2 + FINAL_CALLS  # two rounds, then the calls after "submit now"


# ── output limit, refusal ────────────────────────────────────────────────────


async def test_a_cut_off_reply_is_asked_to_be_briefer() -> None:
    cut_call = ToolCallPart(
        call_id="s1", tool_name="submit_findings", arguments={}, arguments_error=ARGUMENTS_ERROR
    )
    adapter = ScriptedAdapter(
        result(TextPart("Long analysis"), stop="max_tokens"),
        result(cut_call, stop="max_tokens"),
        result(submit("s2")),
    )
    outcome = await loop(adapter)
    note = (
        "Your reply was cut off at the output limit and was not used. "
        "Reply more briefly: fewer, shorter items; then call submit_findings."
    )
    assert _last(adapter.requests[1]) == Message(role="user", parts=(TextPart(note),))
    assert _last(adapter.requests[2]) == Message(
        role="tool", parts=(ToolResultPart("s1", note, is_error=True),)
    )
    assert adapter.requests[1].messages[1].text == "Long analysis"  # the cut reply stays, so roles alternate
    assert outcome.output == Findings(**GOOD)


async def test_the_third_cut_off_ends_the_step() -> None:
    adapter = ScriptedAdapter(result(TextPart("..."), stop="max_tokens"))
    with pytest.raises(AgentLoopError) as caught:
        await loop(adapter)
    assert caught.value.kind is AgentLoopErrorKind.OUTPUT_TOO_LONG and caught.value.calls == 3


async def test_a_refusal_ends_the_step() -> None:
    with pytest.raises(AgentLoopError) as caught:
        await loop(ScriptedAdapter(result(TextPart("I cannot help"), stop="refused")))
    assert caught.value.kind is AgentLoopErrorKind.REFUSED and caught.value.calls == 1


# ── budget, errors ───────────────────────────────────────────────────────────


class Budget:
    def __init__(self, stop_before: int | None = None) -> None:
        self.events: list[str] = []
        self.stop_before = stop_before

    def before_call(self) -> None:
        self.events.append("before")
        if self.stop_before is not None and self.events.count("before") == self.stop_before:
            raise RuntimeError("per-review limit reached")

    def record(self, usage: Usage) -> None:
        self.events.append(f"used {usage.input_tokens}/{usage.output_tokens}")


async def test_the_budget_is_asked_before_and_told_after_every_call() -> None:
    budget = Budget()
    await loop(
        ScriptedAdapter(result(call("read_file")), result(submit())), tools=[EchoTool()], budget=budget
    )
    assert budget.events == ["before", "used 100/10", "before", "used 100/10"]


async def test_the_budget_can_stop_the_step_before_a_call() -> None:
    adapter = ScriptedAdapter(result(call("read_file")), result(submit()))
    with pytest.raises(RuntimeError, match="per-review limit"):
        await loop(adapter, tools=[EchoTool()], budget=Budget(stop_before=2))
    assert len(adapter.requests) == 1  # the second call was never made


async def test_provider_errors_and_tool_bugs_pass_through() -> None:
    error = LlmError(LlmErrorKind.AUTH, provider="scripted")
    with pytest.raises(LlmError):
        await loop(ScriptedAdapter(error))

    class Broken(EchoTool):
        async def run(self, arguments: Mapping[str, Any]) -> ToolOutput:
            raise ZeroDivisionError

    with pytest.raises(ZeroDivisionError):
        await loop(ScriptedAdapter(result(call("read_file")), result(submit())), tools=[Broken()])


async def test_a_tool_may_not_share_the_submit_name() -> None:
    with pytest.raises(ValueError, match="both a tool and the submission"):
        await loop(ScriptedAdapter(result(submit())), tools=[EchoTool("submit_findings")])


@pytest.mark.parametrize(
    "bad",
    [
        {"max_turns": -1},
        {"max_corrections": -1},
        {"max_input_tokens": 0},
        {"max_output_tokens_per_call": 0},
    ],
)
def test_limits_are_checked(bad: dict[str, int]) -> None:
    values = {
        "max_turns": 1,
        "max_input_tokens": 1,
        "max_output_tokens": 1,
        "max_output_tokens_per_call": 1,
    } | bad
    with pytest.raises(ValueError):
        LoopLimits(**values)


# ── shortening used tool results (plan R4; design §4.3, context management) ──

LONG = "x" * 1_000


class LongTool(EchoTool):
    async def run(self, arguments: Mapping[str, Any]) -> ToolOutput:
        self.seen.append(arguments)
        return ToolOutput(f"{arguments.get('path')}: {LONG}")


def _results(request: CompletionRequest) -> list[str]:
    return [
        p.content
        for m in request.messages
        if m.role == "tool"
        for p in m.parts
        if isinstance(p, ToolResultPart)
    ]


SHORTENING = LoopLimits(
    max_turns=6, max_input_tokens=100_000, max_output_tokens=10_000, max_output_tokens_per_call=1000,
    shorten_after=2,
)  # fmt: skip


async def test_a_result_used_two_turns_ago_is_sent_as_a_note() -> None:
    adapter = ScriptedAdapter(
        result(call("read_file", "c1", path="a.py")),
        result(call("read_file", "c2", path="b.py")),
        result(call("read_file", "c3", path="c.py")),
        result(submit()),
    )
    outcome = await loop(adapter, tools=[LongTool()], limits=SHORTENING)
    second, third, fourth = adapter.requests[1:]
    assert _results(second) == [f"a.py: {LONG}"]
    assert _results(third) == [f"a.py: {LONG}", f"b.py: {LONG}"]  # a.py was used by one reply only
    label = 'read_file({"path": "a.py"})'
    note = f"[shortened: the result of {label} was used two replies ago; call it again if needed]"
    assert _results(fourth) == [note, f"b.py: {LONG}", f"c.py: {LONG}"]
    assert fourth.messages[0] == second.messages[0]  # the first message never changes
    # the loop's own record keeps every result whole
    first = next(p for m in outcome.messages if m.role == "tool" for p in m.parts)
    assert isinstance(first, ToolResultPart) and first.content == f"a.py: {LONG}"


async def test_short_results_and_errors_stay() -> None:
    adapter = ScriptedAdapter(
        result(call("read_file", "c1", path="a.py")),
        result(call("read_file", "c2")),
        result(call("read_file", "c3")),
        result(submit()),
    )
    await loop(adapter, tools=[EchoTool()], limits=SHORTENING)
    assert _results(adapter.requests[3])[0] == "read_file: {'path': 'a.py'}"  # shorter than a note


async def test_without_shortening_nothing_changes() -> None:
    adapter = ScriptedAdapter(
        *(result(call("read_file", f"c{n}", path=f"{n}.py")) for n in range(3)), result(submit())
    )
    await loop(adapter, tools=[LongTool()])
    assert all(LONG in text for text in _results(adapter.requests[3]))


async def test_context_too_long_once_shortens_every_result_and_asks_again() -> None:
    too_long = LlmError(LlmErrorKind.CONTEXT_TOO_LONG, provider="scripted")
    adapter = ScriptedAdapter(result(call("read_file", "c1", path="a.py")), too_long, result(submit()))
    outcome = await loop(adapter, tools=[LongTool()], limits=SHORTENING)
    assert outcome.output == Findings(**GOOD)
    failed, retried = adapter.requests[1], adapter.requests[2]
    assert _results(failed) == [f"a.py: {LONG}"]
    assert _results(retried)[0].startswith("[shortened: the result of read_file(")


async def test_context_too_long_twice_ends_the_step() -> None:
    too_long = LlmError(LlmErrorKind.CONTEXT_TOO_LONG, provider="scripted")
    adapter = ScriptedAdapter(result(call("read_file", "c1", path="a.py")), too_long, too_long)
    with pytest.raises(LlmError) as raised:
        await loop(adapter, tools=[LongTool()], limits=SHORTENING)
    assert raised.value.kind is LlmErrorKind.CONTEXT_TOO_LONG


async def test_without_shortening_context_too_long_passes_through_at_once() -> None:
    too_long = LlmError(LlmErrorKind.CONTEXT_TOO_LONG, provider="scripted")
    adapter = ScriptedAdapter(result(call("read_file", "c1", path="a.py")), too_long, result(submit()))
    with pytest.raises(LlmError):
        await loop(adapter, tools=[LongTool()])  # the previous engine splits its batch instead
    assert len(adapter.requests) == 2


# ── the log: one line per call ───────────────────────────────────────────────


def test_a_call_line_names_the_step_tokens_and_tools() -> None:
    usage = Usage(81_149, 412, cached_input_tokens=73_209)
    asked = [call("read_file", "c1"), call("read_file", "c2"), call("git_diff", "c3")]
    assert call_line("review", 2, usage, asked, "submit_review") == (
        "review call 2 — 81.1k input (73.2k cached), 412 output; asks for read_file x2, git_diff"
    )


def test_a_call_line_for_submitting_text_and_no_step() -> None:
    assert call_line("verify", 1, Usage(900, 50), [call("submit_verdicts")], "submit_verdicts") == (
        "verify call 1 — 900 input, 50 output; submits"
    )
    assert (
        call_line(None, 3, Usage(10, 5), [], "submit_review")
        == "model call 3 — 10 input, 5 output; no tool call"
    )


async def test_every_call_is_logged_at_info_with_its_step(caplog: pytest.LogCaptureFixture) -> None:
    adapter = ScriptedAdapter(result(call("read_file", "c1", path="secret/path.py")), result(submit()))
    token = STEP_LABEL.set("review")
    try:
        with caplog.at_level("INFO", logger="ai_review.progress"):
            await loop(adapter, tools=[EchoTool()])
    finally:
        STEP_LABEL.reset(token)
    lines = [r.getMessage() for r in caplog.records if r.name == "ai_review.progress"]
    assert [r.levelname for r in caplog.records if r.name == "ai_review.progress"] == ["INFO", "INFO"]
    assert lines[0].startswith("review call 1 — ") and lines[0].endswith("; asks for read_file")
    assert lines[1].startswith("review call 2 — ") and lines[1].endswith("; submits")
    assert not any("secret/path.py" in line for line in lines)  # names only, never a tool's arguments


async def test_the_step_share_counts_cached_input_at_a_tenth() -> None:
    limits = LoopLimits(
        max_turns=10, max_input_tokens=250, max_output_tokens=10_000, max_output_tokens_per_call=1000
    )
    cached = Usage(100, 10, cached_input_tokens=100)  # counted as 10
    adapter = ScriptedAdapter(
        result(call("read_file", "c1"), usage=cached),
        result(call("read_file", "c2"), usage=cached),
        result(call("read_file", "c3"), usage=cached),
        result(submit(), usage=cached),
    )
    outcome = await loop(adapter, tools=[EchoTool()], limits=limits)
    # 300 raw input tokens would cross the share of 250 (test_the_input_token_share_is_projected_…); 30 do not
    assert not outcome.forced and outcome.tool_rounds == 3
