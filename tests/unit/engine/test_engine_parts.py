"""Smaller parts of the engine: submission checks, the concurrency limit, prompts, the context's guards."""

import asyncio
from typing import Any

import pytest
from pydantic import ValidationError

from ai_review.adapters.tools.submit_tools import SubmitTool
from ai_review.application import prompts
from ai_review.application.steps import LimitedAdapter
from ai_review.application.steps.model import CandidateSubmission, ReviewSubmission
from ai_review.ports.llm import CompletionRequest, CompletionResult, Message, TextPart
from ai_review.ports.tools import ReviewRange
from tests.support.scripted import ScriptedAdapter, result
from tests.unit.engine.conftest import MakeContext

GOOD: dict[str, Any] = {
    "severity": "high",
    "category": "security",
    "file": "a/b.py",
    "line": 3,
    "title": "t",
    "explanation_md": "e",
    "evidence": "x = 1",
}


@pytest.mark.parametrize(
    ("change", "field"),
    [
        ({"file": "../etc/passwd"}, "file"),
        ({"file": "/abs.py"}, "file"),
        ({"title": "   "}, "title"),
        ({"evidence": " \n "}, "evidence"),
        ({"line": 0}, "line"),
        ({"severity": "urgent"}, "severity"),
        ({"side": "left"}, "side"),
    ],
)
def test_a_wrong_candidate_goes_back_to_the_model(change: dict[str, Any], field: str) -> None:
    with pytest.raises(ValidationError) as caught:
        CandidateSubmission.model_validate(GOOD | change)
    assert caught.value.errors()[0]["loc"][0] == field
    problems = SubmitTool("submit_review", "d", ReviewSubmission).parse({"findings": [GOOD | change]})
    assert isinstance(problems, list) and problems[0].startswith(f"findings.0.{field}")


async def test_at_most_n_calls_of_a_review_run_at_once() -> None:
    running = 0
    peak = 0

    class Slow(ScriptedAdapter):
        async def complete(self, request: CompletionRequest) -> CompletionResult:
            nonlocal running, peak
            running += 1
            peak = max(peak, running)
            await asyncio.sleep(0.01)
            running -= 1
            return result(TextPart("ok"))

    limited = LimitedAdapter(Slow(), 2)
    request = CompletionRequest(
        model="m",
        system="s",
        messages=(Message(role="user", parts=(TextPart("x"),)),),
        tools=(),
        max_output_tokens=1,
    )
    await asyncio.gather(*(limited.complete(request) for _ in range(6)))
    assert (
        peak == 2
        and limited.name == "scripted"
        and limited.capabilities("m").context_window_tokens == 100_000
    )


def test_tools_need_the_scope_first(make_context: MakeContext) -> None:
    context = make_context(ScriptedAdapter())
    with pytest.raises(RuntimeError, match="scope step has not run"):
        context.tools(ReviewRange(base="a", head="b"))


def test_prompts_name_their_step_and_default_focus() -> None:
    systems = {
        "triage": prompts.triage_system((), None),
        "review": prompts.review_system((), None, "scope"),
        "investigate": prompts.investigate_system(),
        "verify": prompts.verify_group_system(None),
    }
    for step, text in systems.items():
        assert text.startswith(f"Review step: {step}\n") and prompts.DATA_NOT_INSTRUCTIONS in text
    assert "Focus on: correctness and security." in systems["review"]
    assert "The team's rules" not in systems["review"]
    assert "Rule A" in prompts.review_system(("security",), "Rule A", "scope")
    assert "The team's rules" not in systems["verify"]
    with_rules = prompts.verify_group_system("Rule A")
    assert "Rule A" in with_rules and "a breach of a team rule is a real finding" in with_rules
    assert prompts.SEVERITY_RUBRIC in systems["review"] and prompts.SEVERITY_RUBRIC in systems["verify"]
    # defect (2026-12-11): "use the lowest level that fits" rated a rollback removed from the store's
    # transactions high, although the finding itself said every later write failed until a restart
    rubric = prompts.SEVERITY_RUBRIC
    assert "lowest" not in rubric and "When two levels fit, use the higher one" in rubric
    assert "inconsistent" in rubric and "until it is restarted" in rubric
    assert "never raise" not in systems["verify"] and "raise it" in systems["verify"]
    assert all(prompts.NOT_FOR_LINTERS in systems[s] for s in ("triage", "review", "investigate"))
    # the steps with tools are asked to batch their calls: each reply sends the whole conversation again
    assert all(prompts.BATCH_TOOL_CALLS in systems[s] for s in ("review", "investigate"))
    assert "several tool calls in one reply (up to 8)" in prompts.BATCH_TOOL_CALLS
    # credential-shaped test data is no finding: the review does not report it, the verifier rejects it
    assert prompts.PLACEHOLDER_SECRETS in systems["review"] and "Do not report it." in systems["review"]
    # placeholders by reasoning, in any language, never by words or shapes (user decision 2026-12-25)
    assert "never by its name, a keyword or its shape alone" in systems["verify"]
    assert "Reject such a finding or match." in systems["verify"]
    assert "Secret Detection's matches (S1, S2, ...)" in systems["verify"]
