"""U-thread lifecycle (test plan §3): every transition of design §3.6, thread selection and order."""

import random
from typing import Any

from hypothesis import given
from hypothesis import strategies as st

from ai_review.application.steps.model import FindingData, Recheck, ReplyJudgment
from ai_review.application.threads import (
    OBJECTION_MARKER,
    ThreadPlan,
    ThreadRules,
    needs_judgment,
    objected,
    plan_threads,
    selection_key,
)
from ai_review.domain.findings import Finding, FindingState, Severity, Side
from ai_review.domain.fingerprints import FindingId
from ai_review.domain.review_state import GateState, ReviewState, TrackedFinding
from ai_review.ports.gitlab import BotThread, ThreadNote

HEAD = "abcdef1234567890abcdef1234567890abcdef12"
RULES = ThreadRules(
    severity_threshold=Severity.HIGH,
    fail_on=Severity.CRITICAL,
    max_inline_comments=15,
    focus=("security", "correctness"),
)


def finding(n: int, severity: str = "high", **changes: Any) -> FindingData:
    values: dict[str, Any] = {
        "severity": severity,
        "category": "security",
        "file": f"src/f{n:02d}.py",
        "line": 10 + n,
        "rule_id": None,
    } | changes
    created = Finding.create(
        severity=Severity(values["severity"]),
        category=values["category"],
        component=None,
        file=values["file"],
        line=values["line"],
        side=Side.NEW,
        title=f"Problem {n}",
        explanation_md="Explained.",
        evidence=f"evidence_{n} = True",
        suggestion=None,
        rule_id=values["rule_id"],
    )
    return FindingData.of(created, "batch 1")


def tracked_of(
    f: FindingData, state: FindingState = FindingState.OPEN, has_thread: bool = True
) -> TrackedFinding:
    return TrackedFinding(
        severity=Severity(f.severity),
        state=state,
        file=f.file,
        line=f.line,
        title=f.title,
        key=f.rule_id or f.category,
        evidence=f.evidence,
        has_thread=has_thread,
        state_changed_sha="1234567" if state in (FindingState.FIXED, FindingState.OBSOLETE) else None,
    )


def state_of(*items: tuple[FindingData, FindingState, bool]) -> ReviewState:
    return ReviewState(
        gate=GateState.BLOCKED,
        gate_sha="1234567",
        last_reviewed_sha="1234567",
        findings={FindingId(f.id): tracked_of(f, s, t) for f, s, t in items},
    )


def thread(f: FindingData, resolved: bool = False, by_bot: bool = False, n: int = 1) -> BotThread:
    return BotThread(
        discussion_id=f"{n:040x}",
        first_note_id=n,
        finding_id=FindingId(f.id),
        resolved=resolved,
        resolved_by="ai-review-bot" if resolved and by_bot else ("dev" if resolved else None),
        has_position=True,
        resolved_by_bot=resolved and by_bot,
    )


def plan(
    state: ReviewState | None = None,
    threads: list[BotThread] | None = None,
    confirmed: list[FindingData] | None = None,
    rechecked: list[Recheck] | None = None,
    rules: ThreadRules = RULES,
    judgments: list[ReplyJudgment] | None = None,
) -> ThreadPlan:
    return plan_threads(
        state=state,
        threads=threads or [],
        confirmed=confirmed or [],
        rechecked=rechecked or [],
        rules=rules,
        head_sha=HEAD,
        judgments=judgments or [],
    )


def recheck(f: FindingData, status: str, line: int | None = None) -> Recheck:
    return Recheck.model_validate({"id": f.id, "status": status, "line": line, "reason": "r"})


A, B, C = finding(1, "critical"), finding(2, "high"), finding(3, "medium")


# ── transitions ──────────────────────────────────────────────────────────────


def test_new_finding_gets_a_thread() -> None:
    result = plan(confirmed=[A.model_copy(update={"commit": "c" * 40})])
    assert result.findings[FindingId(A.id)].found_sha == "c" * 40  # its code, for later rechecks
    assert [f.id for f in result.new_threads] == [A.id]
    assert (
        result.findings[FindingId(A.id)].state is FindingState.OPEN
        and result.findings[FindingId(A.id)].has_thread
    )
    assert result.changes == {A.id: "new"} and result.replies == ()


def test_still_present_posts_nothing_and_follows_the_line() -> None:
    result = plan(
        state_of((A, FindingState.OPEN, True)), [thread(A)], rechecked=[recheck(A, "still_present", 40)]
    )
    assert (result.new_threads, result.replies) == ((), ())
    assert result.changes[A.id] == "still_open" and result.findings[FindingId(A.id)].line == 40


def test_fixed_replies_and_resolves() -> None:
    result = plan(state_of((A, FindingState.OPEN, True)), [thread(A)], rechecked=[recheck(A, "fixed")])
    (reply,) = result.replies
    assert (reply.kind, reply.finding_id, reply.discussion_id) == ("fixed", A.id, f"{1:040x}")
    fixed = result.findings[FindingId(A.id)]
    assert (fixed.state, fixed.state_changed_sha) == (FindingState.FIXED, HEAD)


def test_obsolete_replies_and_resolves() -> None:
    result = plan(state_of((B, FindingState.OPEN, True)), [thread(B)], rechecked=[recheck(B, "obsolete")])
    assert [r.kind for r in result.replies] == ["obsolete"]
    assert result.findings[FindingId(B.id)].state is FindingState.OBSOLETE


def judgment(f: FindingData, outcome: str, reason: str = "") -> ReplyJudgment:
    return ReplyJudgment.model_validate({"id": f.id, "outcome": outcome, "reason": reason})


def with_replies(t: BotThread, *notes: ThreadNote) -> BotThread:
    return BotThread(**{**t.__dict__, "replies": notes})


def test_a_person_resolving_with_a_reason_that_holds_accepts_it() -> None:
    result = plan(
        state_of((A, FindingState.OPEN, True)),
        [thread(A, resolved=True)],
        rechecked=[recheck(A, "still_present")],
        judgments=[judgment(A, "accepted", "Test data.")],
    )
    assert result.findings[FindingId(A.id)].state is FindingState.ACCEPTED
    assert result.changes[A.id] == "accepted"
    (reply,) = result.replies
    assert (reply.kind, reply.reason, reply.discussion_id) == ("accepted", "Test data.", f"{1:040x}")


def test_a_reason_that_does_not_hold_reopens_the_thread() -> None:
    result = plan(
        state_of((A, FindingState.OPEN, True)),
        [thread(A, resolved=True)],
        rechecked=[recheck(A, "still_present", 33)],
        judgments=[judgment(A, "disputed", "Still reachable.")],
    )
    kept = result.findings[FindingId(A.id)]
    assert (kept.state, kept.line, result.changes[A.id]) == (FindingState.OPEN, 33, "reopened")
    (reply,) = result.replies
    assert (reply.kind, reply.reason) == ("disputed", "Still reachable.")


def test_resolving_without_a_reason_reopens_the_thread_with_a_question() -> None:
    result = plan(
        state_of((A, FindingState.OPEN, True)),
        [thread(A, resolved=True)],
        judgments=[judgment(A, "no_reason")],
    )
    assert result.findings[FindingId(A.id)].state is FindingState.OPEN
    assert [(r.kind, r.reason) for r in result.replies] == [("ask_reason", "")]


def test_resolving_again_after_the_reviewers_objection_is_final() -> None:
    objection = ThreadNote(author="ai-review-bot", body=f"↩️ Reopened ... {OBJECTION_MARKER}", by_bot=True)
    resolved_again = with_replies(thread(A, resolved=True), objection)
    assert objected(resolved_again)
    result = plan(
        state_of((A, FindingState.OPEN, True)),
        [resolved_again],
        judgments=[judgment(A, "disputed", "ignored")],  # a judgment made anyway does not count
    )
    assert result.findings[FindingId(A.id)].state is FindingState.ACCEPTED and result.replies == ()


def test_an_objection_marker_written_by_a_person_is_not_the_reviewers() -> None:
    forged = ThreadNote(author="dev", body=OBJECTION_MARKER, by_bot=False)
    assert not objected(with_replies(thread(A, resolved=True), forged))


# ── a person's reply in a thread left open (user decision 2026-12-12) ────────

SAID = ThreadNote(author="dev", body="This is a fake generated test key.", by_bot=False)


def test_a_reply_that_holds_in_an_open_thread_accepts_the_finding() -> None:
    """UAT 2026-12-12: replying why, without resolving, got no answer; the reviewer judges the reply."""
    result = plan(
        state_of((A, FindingState.OPEN, True)),
        [with_replies(thread(A), SAID)],
        rechecked=[recheck(A, "still_present")],
        judgments=[judgment(A, "accepted", "It is test data.")],
    )
    assert (result.findings[FindingId(A.id)].state, result.changes[A.id]) == (
        FindingState.ACCEPTED,
        "accepted",
    )
    assert [(r.kind, r.reason) for r in result.replies] == [("accepted", "It is test data.")]


def test_a_reply_that_does_not_hold_in_an_open_thread_is_answered_and_stays_open() -> None:
    result = plan(
        state_of((A, FindingState.OPEN, True)),
        [with_replies(thread(A), SAID)],
        rechecked=[recheck(A, "still_present", 33)],
        judgments=[judgment(A, "disputed", "The key is a real key format and is used.")],
    )
    kept = result.findings[FindingId(A.id)]
    assert (kept.state, kept.line, result.changes[A.id]) == (FindingState.OPEN, 33, "still_open")
    assert [(r.kind, r.reason) for r in result.replies] == [
        ("rebutted", "The key is a real key format and is used.")
    ]


def test_a_reply_that_gives_no_reason_in_an_open_thread_gets_no_answer() -> None:
    result = plan(
        state_of((A, FindingState.OPEN, True)),
        [with_replies(thread(A), SAID)],
        rechecked=[recheck(A, "still_present")],
        judgments=[judgment(A, "no_claim")],
    )
    assert (result.findings[FindingId(A.id)].state, result.replies) == (FindingState.OPEN, ())


def test_a_fix_found_meanwhile_wins_over_a_rebuttal() -> None:
    result = plan(
        state_of((A, FindingState.OPEN, True)),
        [with_replies(thread(A), SAID)],
        rechecked=[recheck(A, "fixed")],
        judgments=[judgment(A, "disputed", "r")],
    )
    assert result.findings[FindingId(A.id)].state is FindingState.FIXED
    assert [r.kind for r in result.replies] == ["fixed"]


def test_a_thread_resolved_but_not_judged_yet_stays_open_and_silent() -> None:
    result = plan(
        state_of((A, FindingState.OPEN, True)),
        [thread(A, resolved=True)],
        rechecked=[recheck(A, "still_present")],
    )
    assert result.findings[FindingId(A.id)].state is FindingState.OPEN
    assert (result.changes[A.id], result.replies) == ("still_open", ())


def test_needs_judgment() -> None:
    open_a = tracked_of(A)
    assert needs_judgment(open_a, thread(A, resolved=True))
    assert not needs_judgment(open_a, thread(A))  # not resolved, nobody replied
    said = ThreadNote(author="dev", body="This is a fake key.", by_bot=False)
    answered = ThreadNote(author="ai-review-bot", body="↩️ The reason given does not hold.", by_bot=True)
    assert needs_judgment(open_a, with_replies(thread(A), said))  # open, a person's reply unanswered
    assert not needs_judgment(open_a, with_replies(thread(A), said, answered))  # the reviewer answered it
    assert needs_judgment(open_a, with_replies(thread(A), said, answered, said))  # a person replied again
    assert not needs_judgment(open_a, thread(A, resolved=True, by_bot=True))  # the reviewer resolved it
    assert not needs_judgment(open_a, None)  # deleted: accepted, nothing to judge
    assert not needs_judgment(tracked_of(A, FindingState.ACCEPTED), thread(A, resolved=True))
    assert not needs_judgment(tracked_of(A, has_thread=False), thread(A, resolved=True))


def test_a_placeholder_secret_is_resolved_with_its_reason() -> None:
    placeholder = Recheck(
        id=A.id, status="placeholder", line=None, reason="the value looks like a placeholder: p"
    )
    result = plan(state_of((A, FindingState.OPEN, True)), [thread(A)], rechecked=[placeholder])
    assert (
        result.findings[FindingId(A.id)].state is FindingState.OBSOLETE and result.changes[A.id] == "obsolete"
    )
    (reply,) = result.replies
    assert (reply.kind, reply.reason) == ("placeholder", "the value looks like a placeholder: p")


def test_a_person_deleting_the_thread_accepts_it() -> None:
    result = plan(state_of((A, FindingState.OPEN, True)), [], rechecked=[recheck(A, "fixed")])
    assert result.findings[FindingId(A.id)].state is FindingState.ACCEPTED and result.replies == ()


def test_an_accepted_finding_is_never_raised_again() -> None:
    result = plan(state_of((A, FindingState.ACCEPTED, True)), [thread(A, resolved=True)], confirmed=[A])
    assert (result.new_threads, result.replies) == ((), ())
    assert result.findings[FindingId(A.id)].state is FindingState.ACCEPTED


def test_a_reappeared_finding_reopens_its_thread() -> None:
    result = plan(
        state_of((A, FindingState.FIXED, True)), [thread(A, resolved=True, by_bot=True)], confirmed=[A]
    )
    assert [r.kind for r in result.replies] == ["reappeared"] and result.new_threads == ()
    back = result.findings[FindingId(A.id)]
    assert (back.state, back.state_changed_sha, result.changes[A.id]) == (
        FindingState.OPEN,
        HEAD,
        "reappeared",
    )


def test_an_obsolete_finding_that_comes_back_is_reopened_too() -> None:
    result = plan(
        state_of((B, FindingState.OBSOLETE, True)), [thread(B, resolved=True, by_bot=True)], confirmed=[B]
    )
    assert [r.kind for r in result.replies] == ["reappeared"]


def test_a_reappeared_finding_whose_thread_is_gone_may_get_a_new_one() -> None:
    result = plan(state_of((A, FindingState.FIXED, True)), [], confirmed=[A])
    assert [f.id for f in result.new_threads] == [A.id] and result.changes[A.id] == "reappeared"


def test_a_summary_only_finding_has_no_thread_to_lose() -> None:
    result = plan(state_of((C, FindingState.OPEN, False)), [], rechecked=[recheck(C, "fixed")])
    assert result.findings[FindingId(C.id)].state is FindingState.FIXED and result.replies == ()


def test_terminal_states_stay() -> None:
    result = plan(
        state_of((A, FindingState.FIXED, True), (B, FindingState.ACCEPTED, True)), [thread(A, True, True)]
    )
    assert {i: c for i, c in result.changes.items()} == {A.id: "unchanged", B.id: "unchanged"}


# ── safe to plan again after a crash mid-publish ─────────────────────────────


def test_a_thread_posted_before_a_crash_is_not_posted_again() -> None:
    # publish posted A's thread, then crashed before saving the state: the state does not know A yet.
    result = plan(state=None, threads=[thread(A)], confirmed=[A])
    assert result.new_threads == () and result.findings[FindingId(A.id)].has_thread


def test_a_reply_posted_before_a_crash_is_not_posted_again() -> None:
    # the reviewer already resolved A's thread as fixed; the state still says open
    result = plan(
        state_of((A, FindingState.OPEN, True)),
        [thread(A, resolved=True, by_bot=True)],
        rechecked=[recheck(A, "fixed")],
    )
    assert result.replies == () and result.findings[FindingId(A.id)].state is FindingState.FIXED
    reopened = plan(state_of((A, FindingState.FIXED, True)), [thread(A)], confirmed=[A])  # already reopened
    assert reopened.replies == () and reopened.findings[FindingId(A.id)].state is FindingState.OPEN


def test_a_new_finding_whose_thread_a_person_already_resolved_is_accepted() -> None:
    result = plan(state=None, threads=[thread(A, resolved=True)], confirmed=[A])
    assert result.new_threads == () and result.findings[FindingId(A.id)].state is FindingState.ACCEPTED


# ── which findings get a thread (design §3.6) ────────────────────────────────


def test_below_the_threshold_only_a_row() -> None:
    result = plan(confirmed=[C])
    assert result.new_threads == () and not result.findings[FindingId(C.id)].has_thread


def test_blocking_findings_always_get_threads() -> None:
    criticals = [finding(n, "critical") for n in range(20)]
    high = finding(50, "high")
    result = plan(
        confirmed=[*criticals, high], rules=ThreadRules(Severity.HIGH, Severity.CRITICAL, 15, ("security",))
    )
    assert len(result.new_threads) == 20 and not result.findings[FindingId(high.id)].has_thread  # F-THR-09


def test_existing_threads_count_towards_the_limit() -> None:
    old = [finding(n, "high") for n in range(30, 32)]
    new = [finding(n, "high") for n in range(5)]
    rules = ThreadRules(Severity.MEDIUM, Severity.CRITICAL, 5, ("security",))
    result = plan(
        state_of(*((f, FindingState.OPEN, True) for f in old)),
        [thread(f, n=i) for i, f in enumerate(old, 1)],
        new,
        rules=rules,
    )
    assert len(result.new_threads) == 3  # 5 places, 2 taken by existing threads


def test_the_order_of_threads_f_thr_12() -> None:
    rules = ThreadRules(Severity.MEDIUM, Severity.CRITICAL, 3, ("security", "correctness"))
    high_rule = finding(1, "high", rule_id="no-raw-sql", file="z.py")
    high_security = finding(2, "high", file="b.py")
    high_correctness = finding(3, "high", category="correctness", file="a.py")
    high_other = finding(4, "high", category="style", file="a.py")
    medium = finding(5, "medium", rule_id="r")
    no_line = finding(6, "high", file="b.py", line=None)
    result = plan(
        confirmed=[medium, high_other, high_correctness, no_line, high_security, high_rule], rules=rules
    )
    assert [f.id for f in result.new_threads] == [high_rule.id, high_security.id, no_line.id]
    # the summary table: the state block keeps rule or category as one key, so the rule criterion cannot apply
    expected = [high_security, no_line, high_correctness, high_other, high_rule, medium]
    assert result.rows == tuple(FindingId(f.id) for f in expected)


@given(st.permutations(range(8)), st.integers(0, 8))
def test_input_order_never_changes_the_threads(order: list[int], limit: int) -> None:
    severities = ["critical", "high", "high", "medium", "high", "low", "medium", "high"]
    pool = [finding(n, severities[n], rule_id="r" if n % 3 == 0 else None) for n in range(8)]
    rules = ThreadRules(Severity.MEDIUM, Severity.CRITICAL, limit, ("security",))
    first = plan(confirmed=pool, rules=rules)
    shuffled = plan(confirmed=[pool[i] for i in order], rules=rules)
    assert [f.id for f in first.new_threads] == [f.id for f in shuffled.new_threads]
    assert first.rows == shuffled.rows


def test_selection_key_ranks_as_documented() -> None:
    items = [finding(n, random.Random(n).choice(["low", "high", "critical"])) for n in range(10)]
    ranked = sorted(items, key=lambda f: selection_key(f, ("security",)))
    ranks = [Severity(f.severity).rank for f in ranked]
    assert ranks == sorted(ranks, reverse=True)


def test_rows_list_open_findings_first() -> None:
    result = plan(
        state_of((A, FindingState.FIXED, True), (B, FindingState.ACCEPTED, True)),
        [thread(A, True, True), thread(B, True, n=2)],
        confirmed=[C],
    )
    assert result.rows == (FindingId(C.id), FindingId(A.id), FindingId(B.id))


def test_resolved_before_a_crash_but_still_in_the_code_is_reopened() -> None:
    # found by the property test: review 2 resolved A as fixed and crashed before saving; review 3 finds A
    result = plan(
        state_of((A, FindingState.OPEN, True)),
        [thread(A, resolved=True, by_bot=True)],
        rechecked=[recheck(A, "still_present")],
    )
    assert [r.kind for r in result.replies] == ["reappeared"]
    assert (result.findings[FindingId(A.id)].state, result.changes[A.id]) == (FindingState.OPEN, "reappeared")


def test_a_thread_the_state_does_not_know_is_adopted() -> None:
    # found by the property test: a crashed review posted A's thread; the next review no longer finds A
    from ai_review.application.steps.publish import thread_body

    posted = thread(A)
    posted = BotThread(**{**posted.__dict__, "body": thread_body(A, placed=True)})
    result = plan(state_of(), [posted])
    assert (
        result.findings[FindingId(A.id)].state is FindingState.OPEN
        and result.findings[FindingId(A.id)].has_thread
    )
    resolved_by_person = BotThread(**{**posted.__dict__, "resolved": True, "resolved_by": "dev"})
    assert plan(state_of(), [resolved_by_person]).findings[FindingId(A.id)].state is FindingState.ACCEPTED
    by_bot = BotThread(**{**posted.__dict__, "resolved": True, "resolved_by": "bot", "resolved_by_bot": True})
    assert plan(state_of(), [by_bot]).findings[FindingId(A.id)].state is FindingState.FIXED
    from ai_review.domain.review_state import ACCEPTED_MARKER

    accepted = with_replies(
        by_bot, ThreadNote(author="bot", body=f"👍 Accepted: ok\n\n{ACCEPTED_MARKER}", by_bot=True)
    )
    assert accepted.accepted and not with_replies(by_bot, ThreadNote("dev", ACCEPTED_MARKER, False)).accepted
    assert plan(state_of(), [accepted]).findings[FindingId(A.id)].state is FindingState.ACCEPTED
    no_details = thread(B)  # an old thread without details: nothing to adopt
    assert FindingId(B.id) not in plan(state_of(), [no_details]).findings


# ── Tier 3: no limit on threads (design §4.11; plan T9) ───────────────────────

NO_LIMIT = ThreadRules(
    severity_threshold=Severity.HIGH, fail_on=Severity.CRITICAL, max_inline_comments=None, focus=("security",)
)


def test_u_t3_thr_01_without_a_limit_every_finding_at_or_above_the_threshold_gets_a_thread() -> None:
    many = [finding(n, "high") for n in range(1, 41)]
    result = plan(confirmed=many, rules=NO_LIMIT)
    assert len(result.new_threads) == 40
    assert all(f.has_thread for f in result.findings.values())


def test_u_t3_thr_02_with_a_limit_nothing_changed() -> None:
    many = [finding(n, "high") for n in range(1, 41)]
    limited = plan(confirmed=many)  # max_inline_comments 15
    assert len(limited.new_threads) == 15
    assert sum(not f.has_thread for f in limited.findings.values()) == 25


def test_u_t3_thr_03_below_the_threshold_a_summary_row_with_or_without_a_limit() -> None:
    for rules in (RULES, NO_LIMIT):
        result = plan(confirmed=[A, C], rules=rules)
        assert [f.id for f in result.new_threads] == [A.id]
        assert not result.findings[FindingId(C.id)].has_thread
