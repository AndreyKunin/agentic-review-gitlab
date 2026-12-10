"""U-budget guard, per-review part (test plan §3): limits before each call, reading share, partial reviews."""

from pathlib import Path
from typing import Any

import pytest

from ai_review.adapters.tools import read_only_tools
from ai_review.adapters.tools.submit_tools import SubmitTool
from ai_review.application.budget_guard import READING_SHARE, ReviewBudget, ReviewLimitReached, counted_input
from ai_review.application.review_orchestrator import LIMIT_SUMMARY, MemoryStepCache, run_whole_review
from ai_review.ports.llm import Usage
from tests.support.fakes import FakeClock
from tests.support.scripted import ScriptedAdapter, call, result, submitting
from tests.unit.engine.conftest import sample_config, workspace
from tests.unit.engine.test_review_steps import _routes, candidate


def budget(clock: FakeClock | None = None, **limits: Any) -> ReviewBudget:
    values = {"max_input_tokens": 1_000, "max_output_tokens": 100, "timeout_ms": 60_000} | limits
    return ReviewBudget(clock=clock or FakeClock(), **values)


def test_calls_are_allowed_until_the_reading_share_is_used() -> None:
    guard = budget()
    guard.before_call()
    guard.record(Usage(700, 10))
    guard.before_call()  # 700 < 800
    guard.record(Usage(100, 10))
    with pytest.raises(ReviewLimitReached) as caught:
        guard.before_call()  # 800 = 80 % of 1 000
    assert (caught.value.kind, caught.value.phase) == ("input_tokens", "reading")
    guard.confirming()
    guard.before_call()  # the rest is for verification and the summary
    guard.record(Usage(200, 10))
    with pytest.raises(ReviewLimitReached) as caught:
        guard.before_call()
    assert (caught.value.kind, caught.value.phase) == ("input_tokens", "confirming")
    assert (guard.calls, guard.input_tokens, guard.output_tokens) == (3, 1_000, 30)


def test_output_tokens_and_time() -> None:
    guard = budget()
    guard.record(Usage(1, 80))
    with pytest.raises(ReviewLimitReached) as caught:
        guard.before_call()
    assert caught.value.kind == "output_tokens"
    clock = FakeClock()
    timed = budget(clock)
    clock.advance(int(60_000 * READING_SHARE))
    with pytest.raises(ReviewLimitReached) as caught:
        timed.before_call()
    assert caught.value.kind == "time"
    timed.confirming()
    timed.before_call()
    assert timed.deadline_ms == 60_000
    clock.advance(20_000)
    with pytest.raises(ReviewLimitReached):
        timed.before_call()


def test_cached_tokens_count_at_a_tenth() -> None:
    guard = budget()
    guard.record(Usage(500, 5, cached_input_tokens=400))
    assert (guard.input_tokens, guard.cached_input_tokens) == (100 + 40, 400)


@pytest.mark.parametrize(
    ("usage", "counted"),
    [
        (Usage(500, 5), 500),  # nothing cached: every token counts
        (Usage(500, 5, cached_input_tokens=500), 50),  # all cached
        (Usage(500, 5, cached_input_tokens=1), 500),  # a part of a token rounds up
        (Usage(0, 5), 0),
    ],
)
def test_counted_input(usage: Usage, counted: int) -> None:
    assert counted_input(usage) == counted


def test_a_cached_review_stays_within_a_limit_its_raw_tokens_cross() -> None:
    """MR !5's shape: a ~75k first message sent on 4 turns is 300k raw, about 98k counted when cached."""
    guard = budget(max_input_tokens=300_000, max_output_tokens=30_000)
    guard.record(Usage(75_000, 500))  # the first turn writes the cache
    for _ in range(3):
        guard.before_call()
        guard.record(Usage(76_000, 500, cached_input_tokens=75_000))
    guard.before_call()  # 75 000 + 3 * (1 000 + 7 500) = 100 500 < 240 000
    assert guard.input_tokens == 100_500


# ── partial reviews ──────────────────────────────────────────────────────────


async def _run(repo: Path, adapter: ScriptedAdapter, guard: ReviewBudget, **options: Any):  # type: ignore[no-untyped-def]
    return await run_whole_review(
        config=options.pop("config", sample_config()),
        adapter=adapter,
        workspace=workspace(repo),
        clock=guard.clock,
        tool_factory=read_only_tools,
        submission_factory=SubmitTool,
        budget=guard,
        **options,
    )


async def test_running_out_while_reading_submits_in_time_and_verifies_what_was_found(repo: Path) -> None:
    # every call costs 100 input tokens; reading may use 80 % of 400 = 320: triage and the review's first call
    # leave 120 — less than two more calls — so the review is told to submit, and verification has the rest
    routes = _routes(
        review=[
            result(call("read_file", path="services/pipeline/db.py")),
            submitting("submit_review", findings=[candidate()], what_changed="Adds exports."),
        ]
    )
    adapter = ScriptedAdapter(routes=routes)
    outcome = await _run(repo, adapter, budget(max_input_tokens=400, max_output_tokens=10_000))
    partial = outcome.partial
    assert partial is not None and (partial.step, partial.limit) == ("review", "input_tokens")
    assert outcome.review is not None and outcome.review.forced_by == "input_tokens"
    assert [f.title for f in outcome.verify.confirmed] == [
        "SQL built by concatenation"
    ]  # verified after the stop
    second = adapter.step_requests("review")[1]
    assert "The review has nearly used its input tokens." in str(second.messages[-1])


async def test_a_review_cut_short_is_not_saved_so_a_retry_reviews_again(repo: Path) -> None:
    """Test plan F-BUD-02: a retry of a partial review runs the review again; triage is reused. A red test
    found the cut-short review saved, so a retry repeated nothing (plan R6)."""
    routes = _routes(
        review=[
            result(call("read_file", path="services/pipeline/db.py")),
            submitting("submit_review", findings=[candidate()], what_changed="Adds exports."),
        ]
    )
    cache = MemoryStepCache()
    adapter = ScriptedAdapter(routes=routes)
    first = await _run(repo, adapter, budget(max_input_tokens=400, max_output_tokens=10_000), cache=cache)
    assert first.review is not None and first.review.forced_by == "input_tokens"
    assert cache.get("triage", 0) is not None and cache.get("review", 0) is None
    retry = ScriptedAdapter(routes=routes)
    again = await _run(repo, retry, budget(max_input_tokens=10**6, max_output_tokens=10**6), cache=cache)
    assert retry.step_requests("triage") == [] and len(retry.step_requests("review")) == 2
    assert again.partial is None and cache.get("review", 0) is not None


async def test_running_out_while_verifying_leaves_candidates_out(repo: Path) -> None:
    routes = _routes(
        review=[
            submitting(
                "submit_review",
                findings=[candidate(), candidate(category="other", title="Other")],
                what_changed="Adds exports.",
            )
        ]
    )
    adapter = ScriptedAdapter(routes=routes)
    # triage and the review use 200 = the whole limit: the verification call cannot start
    guard = budget(max_input_tokens=200, max_output_tokens=10_000)
    cache = MemoryStepCache()
    outcome = await _run(repo, adapter, guard, cache=cache)
    assert outcome.partial is not None and outcome.partial.step == "verify"
    assert outcome.verify.confirmed == () and len(outcome.verify.unverified) == 2
    assert (outcome.partial.unverified, outcome.partial.limit) == (2, "input_tokens")
    assert cache.get("verify", 0) is None  # an incomplete verification is not saved for a resume


async def test_running_out_during_triage_reviews_nothing(repo: Path) -> None:
    adapter = ScriptedAdapter(routes=_routes())
    guard = budget(max_input_tokens=1, max_output_tokens=10_000)
    guard.record(Usage(1, 0))  # already used up
    outcome = await _run(repo, adapter, guard)
    assert outcome.partial is not None and outcome.partial.step == "triage"
    assert (outcome.scope, outcome.triage, outcome.review) == (None, None, None)
    assert outcome.summary.what_changed == LIMIT_SUMMARY
    assert adapter.requests == []


async def test_a_review_within_its_limit_is_not_partial(repo: Path) -> None:
    outcome = await _run(
        repo, ScriptedAdapter(routes=_routes()), budget(max_input_tokens=10**6, max_output_tokens=10**6)
    )
    assert outcome.partial is None and outcome.verify.unverified == ()


async def test_rechecks_cut_short_keep_findings_open(repo: Path) -> None:
    from ai_review.application.steps.model import OpenFinding
    from ai_review.application.steps.verify import verify
    from tests.unit.engine.test_review_steps import _prepared, _with_scope

    prepared = await _prepared(repo)
    open_one = OpenFinding(
        id="F-0000000a",
        severity="high",
        file="services/pipeline/db.py",
        line=2,
        title="t",
        key="k",
        evidence="gone code",
        has_thread=True,
    )
    prepared = prepared.model_copy(update={"open_findings": (open_one,)})
    guard = budget(max_input_tokens=1, max_output_tokens=10)
    guard.record(Usage(5, 0))
    guard.confirming()
    from ai_review.application.steps import EngineContext
    from ai_review.domain.secrets import Redactor
    from tests.unit.engine.conftest import sample_config as config_of

    context = EngineContext(
        config=config_of(), adapter=ScriptedAdapter(result()), workspace=workspace(repo), clock=guard.clock,
        deadline_ms=10**9, redact=Redactor(), tool_factory=read_only_tools, submission_factory=SubmitTool,
        budget=guard,
    )  # fmt: skip
    outcome = await verify(_with_scope(context, prepared), prepared, [], [], set())
    assert outcome.rechecked == () and outcome.unrechecked == ("F-0000000a",)
