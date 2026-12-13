"""U-gate policy (test plan §3): every row of the decision table (design §3.5, §5.3), and the verdict."""

import dataclasses
from typing import Any

import pytest

from ai_review.application.gate import blocking_findings, decide
from ai_review.application.gate_policy import plan_gate_check
from ai_review.application.review_orchestrator import awaiting_answer, blocker_accepted
from ai_review.domain.findings import FindingState, Severity
from ai_review.domain.fingerprints import FindingId, fingerprint
from ai_review.domain.review_state import GateDecision, GateOutcome, GateState, ReviewState, TrackedFinding
from ai_review.domain.verdict import Verdict
from ai_review.ports.config import GateConfig
from ai_review.ports.gitlab import BotThread, ThreadNote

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


# ── the blocker a person accepted, as the state block records it (I-RACE-03, plan step 21) ────────────


def _tracked(
    name: str, severity: Severity, finding_state: FindingState, has_thread: bool = True
) -> tuple[FindingId, TrackedFinding]:
    finding = TrackedFinding(
        severity=severity, state=finding_state, file="db.py", line=2, title=name, key="security",
        evidence=name, has_thread=has_thread, state_changed_sha=None,
    )  # fmt: skip
    return fingerprint("db.py", "security", name), finding


def _blocked(*findings: tuple[FindingId, TrackedFinding], gate: GateState = GateState.BLOCKED) -> ReviewState:
    return dataclasses.replace(state(gate, HEAD), findings=dict(findings))


def _thread(finding: tuple[FindingId, TrackedFinding], resolved: bool) -> BotThread:
    return BotThread(
        discussion_id=f"d-{finding[0]}", first_note_id=1, finding_id=finding[0], resolved=resolved,
        resolved_by="dev" if resolved else None, has_position=True,
    )  # fmt: skip


def test_an_open_blocker_whose_thread_a_person_resolved_is_accepted() -> None:
    sql, query = (
        _tracked("sql", Severity.CRITICAL, FindingState.OPEN),
        _tracked("q", Severity.HIGH, FindingState.OPEN),
    )
    blocked = _blocked(sql, query)
    assert blocker_accepted(blocked, [_thread(sql, True), _thread(query, False)], CONFIG)
    assert not blocker_accepted(blocked, [_thread(sql, False), _thread(query, True)], CONFIG)


def test_a_blocked_gate_whose_blockers_an_on_demand_review_recorded_as_accepted_is_rechecked() -> None:
    """An on-demand review never changes the gate, but it writes what people did into the state block: the
    blocker the person accepted is ``accepted`` there, and the gate still says blocked. The next check of the
    same commit must recheck (no model call) instead of reusing *blocked* for ever (found by I-RACE-03)."""
    sql = _tracked("sql", Severity.CRITICAL, FindingState.ACCEPTED)
    query = _tracked("q", Severity.HIGH, FindingState.OPEN)  # below fail_on: not blocking
    recorded = _blocked(sql, query)
    threads = [_thread(sql, True), _thread(query, False)]
    assert blocker_accepted(recorded, threads, CONFIG)
    plan = check(CONFIG, recorded, blocker_accepted=blocker_accepted(recorded, threads, CONFIG))
    assert (plan.decision, plan.review) == (GateDecision.RE_REVIEW, "re_review")


def test_a_blocked_gate_with_a_blocker_still_open_is_reused() -> None:
    accepted = _tracked("sql", Severity.CRITICAL, FindingState.ACCEPTED)
    other = _tracked("other", Severity.CRITICAL, FindingState.OPEN)
    still = _blocked(accepted, other)
    assert not blocker_accepted(still, [_thread(accepted, True), _thread(other, False)], CONFIG)
    assert check(CONFIG, still, blocker_accepted=False).decision is GateDecision.REUSED
    unthreaded = _tracked("summary only", Severity.CRITICAL, FindingState.OPEN, has_thread=False)
    assert not blocker_accepted(_blocked(accepted, unthreaded), [_thread(accepted, True)], CONFIG)


def test_a_clear_gate_or_no_state_is_never_an_accepted_blocker() -> None:
    accepted = _tracked("sql", Severity.CRITICAL, FindingState.ACCEPTED)
    assert not blocker_accepted(_blocked(accepted, gate=GateState.CLEAR), [_thread(accepted, True)], CONFIG)
    assert not blocker_accepted(None, [], CONFIG)


# ── a person's reply is a change: the same commit is rechecked and the reply judged (UAT 2026-12-13) ───


def _replied(finding: tuple[FindingId, TrackedFinding], *notes: ThreadNote) -> BotThread:
    return dataclasses.replace(_thread(finding, False), replies=notes)


PERSON = ThreadNote(author="root", body="this is a fake secret planted for testing", by_bot=False)
BOT = ThreadNote(author="review-bot", body="↩️ The reason given does not hold.", by_bot=True)


def test_a_reply_in_an_open_finding_thread_is_rechecked_on_the_same_commit() -> None:
    """UAT 2026-12-13: a person replied in an open blocking thread and reran the pipeline; the rerun reused
    *blocked* and never read the reply."""
    secret = _tracked("secret", Severity.CRITICAL, FindingState.OPEN)
    blocked = _blocked(secret)
    assert awaiting_answer(blocked, [_replied(secret, PERSON)])
    plan = check(CONFIG, blocked, replied=True)
    assert (plan.decision, plan.review) == (GateDecision.RE_REVIEW, "re_review")
    # a comment in a thread that does not block is a change too
    minor = _tracked("minor", Severity.HIGH, FindingState.OPEN)
    clear = _blocked(minor, gate=GateState.CLEAR)
    assert awaiting_answer(clear, [_replied(minor, PERSON)])
    plan = check(CONFIG, clear, replied=True)
    assert (plan.decision, plan.review) == (GateDecision.RE_REVIEW, "re_review")


def test_a_reply_the_reviewer_answered_or_a_closed_finding_is_no_change() -> None:
    secret = _tracked("secret", Severity.CRITICAL, FindingState.OPEN)
    answered = _blocked(secret)
    assert not awaiting_answer(answered, [_replied(secret, PERSON, BOT)])
    assert not awaiting_answer(answered, [_replied(secret)])
    assert check(CONFIG, answered, replied=False).decision is GateDecision.REUSED
    fixed = _tracked("secret", Severity.CRITICAL, FindingState.FIXED)
    assert not awaiting_answer(_blocked(fixed), [_replied(fixed, PERSON)])
    assert not awaiting_answer(None, [])
