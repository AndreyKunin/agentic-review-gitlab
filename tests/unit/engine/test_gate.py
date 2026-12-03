"""U-gate policy (test plan §3): every row of the decision table (design §3.5, §5.3), and the verdict."""

import dataclasses
from typing import Any

import pytest

from ai_review.application.gate import blocking_findings, decide
from ai_review.application.gate_policy import plan_gate_check
from ai_review.domain.findings import FindingState, Severity
from ai_review.domain.fingerprints import FindingId, fingerprint
from ai_review.domain.review_state import GateDecision, GateOutcome, GateState, ReviewState, TrackedFinding
from ai_review.domain.verdict import Verdict
from ai_review.ports.config import GateConfig

HEAD = "a" * 40
OLD = "b" * 40
CONFIG = GateConfig(
    enabled=True,
    external_processing_allowed=True,
    pipeline="until_clear",
    review_drafts=False,
    forks="on_request",
    mode="blocking",
    fail_on=Severity.CRITICAL,
    severity_threshold=Severity.HIGH,
    max_inline_comments=15,
    focus=("security",),
    skip=False,
)


def state(gate: GateState, sha: str | None = OLD) -> ReviewState:
    return ReviewState(
        gate=gate, gate_sha=None if gate is GateState.NONE else sha, last_reviewed_sha=sha, findings={}
    )


def check(config: GateConfig = CONFIG, state_: ReviewState | None = None, **mr: Any):  # type: ignore[no-untyped-def]
    values: dict[str, Any] = {"head_sha": HEAD, "pipeline_sha": HEAD, "draft": False, "from_fork": False} | mr
    return plan_gate_check(config=config, state=state_, **values)


def with_(**changes: Any) -> GateConfig:
    return dataclasses.replace(CONFIG, **changes)


D, Out, S, cfg = GateDecision, GateOutcome, GateState, with_


@pytest.mark.parametrize(
    ("config", "state_", "mr", "decision", "outcome", "review", "message"),
    [
        # which projects are reviewed
        (cfg(external_processing_allowed=False), None, {}, D.DISABLED, Out.PASS, None, "gate.forbidden"),
        (cfg(enabled=False), None, {}, D.DISABLED, Out.PASS, None, "gate.disabled"),
        (cfg(pipeline="off"), None, {}, D.DISABLED, Out.PASS, None, "gate.pipeline_off"),
        # an older pipeline
        (CONFIG, state(S.BLOCKED), {"pipeline_sha": OLD}, D.SUPERSEDED, Out.PASS, None, "gate.superseded"),
        # the skip label — also on a draft
        (cfg(skip=True), state(S.BLOCKED), {}, D.SKIPPED, Out.PASS, None, "gate.skipped"),
        (cfg(skip=True), None, {"draft": True}, D.SKIPPED, Out.PASS, None, "gate.skipped"),
        # forks
        (CONFIG, None, {"from_fork": True}, D.FORK, Out.PASS, None, "gate.fork_on_request"),
        (cfg(forks="off"), None, {"from_fork": True}, D.FORK, Out.PASS, None, "gate.fork_off"),
        (cfg(forks="auto"), None, {"from_fork": True}, D.FORK, None, "advisory", None),
        # drafts
        (CONFIG, None, {"draft": True}, D.DRAFT, Out.BLOCK, None, "gate.draft"),
        (cfg(mode="advisory"), None, {"draft": True}, D.DRAFT, Out.PASS, None, "gate.draft"),
        (cfg(review_drafts=True), None, {"draft": True}, D.FULL_REVIEW, None, "full", None),
        # the same commit again (job Retry, rerun)
        (CONFIG, state(S.BLOCKED, HEAD), {}, D.REUSED, Out.BLOCK, None, "gate.reused"),
        (CONFIG, state(S.CLEAR, HEAD), {}, D.REUSED, Out.PASS, None, "gate.reused"),
        (cfg(mode="advisory"), state(S.BLOCKED, HEAD), {}, D.REUSED, Out.PASS, None, "gate.reused"),
        # the gate state
        (CONFIG, None, {}, D.FULL_REVIEW, None, "full", None),
        (CONFIG, state(S.NONE), {}, D.FULL_REVIEW, None, "full", None),
        (CONFIG, state(S.BLOCKED), {}, D.RE_REVIEW, None, "re_review", None),
        (CONFIG, state(S.CLEAR), {}, D.NOT_NEEDED, Out.PASS, None, "gate.not_needed"),
        (cfg(pipeline="every_push"), state(S.CLEAR), {}, D.RE_REVIEW, None, "re_review", None),
        (cfg(pipeline="every_push"), state(S.CLEAR, HEAD), {}, D.REUSED, Out.PASS, None, "gate.reused"),
    ],
)  # fmt: skip
def test_the_decision_table(
    config: GateConfig, state_: ReviewState | None, mr: dict[str, Any], decision: GateDecision,
    outcome: GateOutcome | None, review: str | None, message: str | None,
) -> None:  # fmt: skip
    plan = check(config, state_, **mr)
    assert (plan.decision, plan.outcome, plan.review, plan.message_id) == (decision, outcome, review, message)
    assert plan.reviews == (review is not None)


def test_forbidden_wins_over_everything() -> None:
    plan = check(
        with_(external_processing_allowed=False, skip=True),
        state(GateState.BLOCKED),
        draft=True,
        from_fork=True,
    )
    assert plan.message_id == "gate.forbidden"


# ── the verdict after a review ───────────────────────────────────────────────


def finding(
    severity: Severity, state_: FindingState = FindingState.OPEN, n: int = 1
) -> tuple[FindingId, TrackedFinding]:
    tracked = TrackedFinding(
        severity=severity, state=state_, file=f"a/f{n}.py", line=1, title="t", key="k", evidence=f"e{n}",
        has_thread=True, state_changed_sha=None,
    )  # fmt: skip
    return fingerprint(tracked.file, tracked.key, tracked.evidence), tracked


def findings(*items: tuple[FindingId, TrackedFinding]) -> dict[FindingId, TrackedFinding]:
    return dict(items)


def verdict(found: dict[FindingId, TrackedFinding], config: GateConfig = CONFIG, **options: Any):  # type: ignore[no-untyped-def]
    values: dict[str, Any] = {
        "previous": state(GateState.NONE),
        "head_sha": HEAD,
        "partial": False,
        "changes_gate": True,
    }
    return decide(findings=found, config=config, **(values | options))


def test_an_open_critical_finding_blocks() -> None:
    result = verdict(findings(finding(Severity.CRITICAL), finding(Severity.HIGH, n=2)))
    assert (result.verdict, result.outcome, result.gate, result.gate_sha) == (
        Verdict.BLOCKED,
        GateOutcome.BLOCK,
        GateState.BLOCKED,
        HEAD,
    )
    assert (result.blocking, result.open_above_threshold) == (1, 2)


@pytest.mark.parametrize("state_", [FindingState.FIXED, FindingState.ACCEPTED, FindingState.OBSOLETE])
def test_a_critical_finding_that_is_not_open_does_not_block(state_: FindingState) -> None:
    result = verdict(findings(finding(Severity.CRITICAL, state_)))
    assert (result.verdict, result.outcome, result.gate) == (
        Verdict.PASSED,
        GateOutcome.PASS,
        GateState.CLEAR,
    )


def test_open_findings_below_fail_on_are_commented() -> None:
    result = verdict(findings(finding(Severity.HIGH)))
    assert (result.verdict, result.outcome, result.gate) == (
        Verdict.COMMENTED,
        GateOutcome.PASS,
        GateState.CLEAR,
    )
    low = verdict(findings(finding(Severity.LOW)))
    assert low.verdict is Verdict.PASSED  # nothing at or above the threshold


def test_advisory_mode_never_blocks_but_clears() -> None:
    result = verdict(findings(finding(Severity.CRITICAL)), with_(mode="advisory"))
    assert (result.verdict, result.outcome, result.gate) == (
        Verdict.COMMENTED,
        GateOutcome.PASS,
        GateState.CLEAR,
    )


def test_fail_on_high() -> None:
    assert verdict(findings(finding(Severity.HIGH)), with_(fail_on=Severity.HIGH)).verdict is Verdict.BLOCKED


def test_a_partial_review_is_an_error_unless_it_found_a_blocker() -> None:
    previous = state(GateState.BLOCKED)
    partial = verdict(findings(finding(Severity.HIGH)), previous=previous, partial=True)
    assert (partial.verdict, partial.outcome, partial.gate, partial.gate_sha) == (
        Verdict.PARTIAL,
        GateOutcome.ERROR,
        GateState.BLOCKED,
        OLD,
    )
    blocked = verdict(findings(finding(Severity.CRITICAL)), partial=True)
    assert (blocked.verdict, blocked.outcome) == (Verdict.BLOCKED, GateOutcome.BLOCK)  # the finding is real


def test_advisory_and_on_demand_reviews_keep_the_gate() -> None:
    previous = state(GateState.CLEAR)
    result = verdict(findings(finding(Severity.CRITICAL)), previous=previous, changes_gate=False)
    assert (result.verdict, result.outcome, result.gate, result.gate_sha) == (
        Verdict.COMMENTED,
        GateOutcome.PASS,
        GateState.CLEAR,
        OLD,
    )
    first = verdict({}, previous=None, changes_gate=False)
    assert (first.gate, first.gate_sha) == (GateState.NONE, None)


def test_blocking_findings_are_listed_in_order() -> None:
    items = findings(
        finding(Severity.CRITICAL, n=1), finding(Severity.CRITICAL, n=2), finding(Severity.HIGH, n=3)
    )
    assert blocking_findings(items, CONFIG) == sorted(
        i for i, f in items.items() if f.severity is Severity.CRITICAL
    )


def test_a_blocker_accepted_since_the_check_is_rechecked_not_reused() -> None:
    plan = check(CONFIG, state(GateState.BLOCKED, HEAD), blocker_accepted=True)
    assert (plan.decision, plan.review) == (GateDecision.RE_REVIEW, "re_review")
    clear = check(CONFIG, state(GateState.CLEAR, HEAD), blocker_accepted=True)
    assert clear.decision is GateDecision.REUSED  # only a blocked gate can be cleared this way
