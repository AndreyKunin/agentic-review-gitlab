"""Step 5b, people's reasons for resolving the reviewer's threads (steps/replies.py; user decision
2026-12-09):
which threads are judged, a thread without a reply decided by code, one model call for the rest, and what is
sent to it."""

from pathlib import Path

import pytest

from ai_review.application.agent_loop import FINAL_CALLS
from ai_review.application.steps.replies import judge_replies, people_replies, to_judge
from ai_review.domain.findings import FindingState, Severity
from ai_review.domain.fingerprints import FindingId, fingerprint
from ai_review.domain.review_state import GateState, ReviewState, TrackedFinding
from ai_review.domain.secrets import FoundSecret, Redactor, SecretValue
from ai_review.ports.gitlab import BotThread, ThreadNote
from ai_review.ports.llm import CompletionResult
from tests.support.scripted import ScriptedAdapter, result, submitting
from tests.unit.engine.conftest import MakeContext, sample_config

EVIDENCE = {"a": "def connect(", "b": "conn.execute(", "c": "import sqlite3", "d": "def query("}


def finding_id(key: str) -> FindingId:
    return fingerprint("services/pipeline/db.py", "security", EVIDENCE[key])


def tracked(key: str, state: FindingState = FindingState.OPEN) -> TrackedFinding:
    return TrackedFinding(
        severity=Severity.CRITICAL,
        state=state,
        file="services/pipeline/db.py",
        line=2,
        title=f"Problem {key}",
        key="security",
        evidence=EVIDENCE[key],
        has_thread=True,
        state_changed_sha=None,
    )


def state(*keys: str) -> ReviewState:
    return ReviewState(
        gate=GateState.BLOCKED,
        gate_sha="1234567",
        last_reviewed_sha="1234567",
        findings={finding_id(k): tracked(k) for k in keys},
    )


def note(author: str, body: str) -> ThreadNote:
    return ThreadNote(author=author, body=body, by_bot=author == "bot")


def thread(key: str, *replies: ThreadNote, resolved: bool = True, by_bot: bool = False) -> BotThread:
    return BotThread(
        discussion_id=key * 40,
        first_note_id=1,
        finding_id=finding_id(key),
        resolved=resolved,
        resolved_by=("bot" if by_bot else "dev") if resolved else None,
        has_position=True,
        resolved_by_bot=resolved and by_bot,
        body=f"🔴 **Critical** · finding `{finding_id(key)}`\n\n**Problem {key}**\n\n"
        "<!-- ai-review:details x -->",
        replies=replies,
    )


def judgments(*items: tuple[str, str, str]) -> CompletionResult:
    return submitting(
        "submit_judgments", judgments=[{"id": i, "verdict": v, "reason": r} for i, v, r in items]
    )


def label(key: str, *judged: str) -> str:
    """A thread's label: R1, R2, ... in the order of the finding ids of the threads the model judges."""
    return f"R{sorted(finding_id(k) for k in judged).index(finding_id(key)) + 1}"


def test_only_open_findings_a_person_resolved_without_an_objection_are_judged() -> None:
    objection = note("bot", "↩️ Reopened <!-- ai-review:objection -->")
    threads = [
        thread("a"),
        thread("b", resolved=False),
        thread("c", by_bot=True),
        thread("d", objection),
    ]
    assert [i for i, _, _ in to_judge(state("a", "b", "c", "d"), threads)] == [finding_id("a")]
    assert to_judge(None, threads) == []


def test_an_open_thread_is_judged_when_a_persons_reply_is_unanswered() -> None:
    """User decision 2026-12-12: a reply without resolving is judged too; the reviewer's answer ends it."""
    threads = [
        thread("a", note("dev", "It is test data."), resolved=False),
        thread(
            "b", note("dev", "It is test data."), note("bot", "↩️ The reason does not hold."), resolved=False
        ),
        thread("c", resolved=False),  # no reply: an ordinary open finding
    ]
    assert [i for i, _, _ in to_judge(state("a", "b", "c"), threads)] == [finding_id("a")]


async def test_an_open_threads_reply_is_judged_and_may_give_no_reason(make_context: MakeContext) -> None:
    adapter = ScriptedAdapter(
        judgments(
            (label("a", "a", "b"), "valid", "It is test data."),
            (label("b", "a", "b"), "no_claim", "The reply asks a question."),
        )
    )
    threads = [
        thread("a", note("dev", "This is a fake generated test key."), resolved=False),
        thread("b", note("dev", "Which line do you mean?"), resolved=False),
    ]
    judged = await judge_replies(make_context(adapter), state("a", "b"), threads)
    assert {j.id: j.outcome for j in judged.judgments} == {
        finding_id("a"): "accepted",
        finding_id("b"): "no_claim",
    }
    sent = adapter.requests[0].messages[0].parts[0].text  # type: ignore[union-attr]
    assert "The thread is open." in sent and "resolving" not in sent


async def test_no_claim_on_a_resolved_thread_does_not_accept_it(make_context: MakeContext) -> None:
    adapter = ScriptedAdapter(judgments((label("a", "a"), "no_claim", "No reason given.")))
    judged = await judge_replies(make_context(adapter), state("a"), [thread("a", note("dev", "ok"))])
    assert [(j.outcome, j.reason) for j in judged.judgments] == [("disputed", "No reason given.")]


def test_people_replies_leave_out_the_reviewer_and_empty_notes() -> None:
    t = thread("a", note("dev", "It is test data."), note("bot", "↩️ asked"), note("ann", "<!-- x -->"))
    assert [n.author for n in people_replies(t)] == ["dev"]


async def test_a_thread_without_a_reply_is_decided_without_the_model(make_context: MakeContext) -> None:
    adapter = ScriptedAdapter()
    judged = await judge_replies(make_context(adapter), state("a"), [thread("a")])
    assert [(j.id, j.outcome) for j in judged.judgments] == [(finding_id("a"), "no_reason")]
    assert adapter.requests == [] and judged.calls == 0


async def test_replies_are_judged_in_one_call(
    make_context: MakeContext, caplog: pytest.LogCaptureFixture
) -> None:
    adapter = ScriptedAdapter(
        judgments(
            (label("a", "a", "b"), "valid", "It is test data. "),
            (label("b", "a", "b"), "invalid", "The input is not checked."),
        )
    )
    config = sample_config(instructions="Test data may hold fake keys.")
    threads = [
        thread("a", note("dev", "This is a fake key for the tests.")),
        thread(
            "b", note("dev", "Will fix later."), note("bot", "earlier reply"), note("ann", "Agreed, later.")
        ),
        thread("c"),  # no reply
    ]
    with caplog.at_level("INFO", logger="ai_review.progress"):
        judged = await judge_replies(make_context(adapter, config=config), state("a", "b", "c"), threads)
    outcomes = {j.id: (j.outcome, j.reason) for j in judged.judgments}
    assert outcomes == {
        finding_id("a"): ("accepted", "It is test data."),
        finding_id("b"): ("disputed", "The input is not checked."),
        finding_id("c"): ("no_reason", ""),
    }
    (request,) = adapter.requests
    assert (
        request.system.startswith("Review step: replies\n")
        and "Test data may hold fake keys." in request.system
    )
    assert request.model == config.verifier_model and request.tools[-1].name == "submit_judgments"
    sent = request.messages[0].parts[0].text  # type: ignore[union-attr]
    assert "### R1" in sent and "### R2" in sent and "### R3" not in sent
    assert "@dev:\nThis is a fake key for the tests." in sent and "@ann:\nAgreed, later." in sent
    assert "earlier reply" not in sent  # the reviewer's own notes are not reasons
    assert "ai-review:details" not in sent  # hidden markers are not shown
    assert "Code (head):" in sent and "user_id" in sent  # the code around the finding (db.py, planted)
    assert judged.calls == 1 and judged.usage.input_tokens > 0
    assert any(r.getMessage().startswith("replies call 1 — ") for r in caplog.records)


async def test_a_secret_in_a_reply_is_redacted(make_context: MakeContext) -> None:
    secret = FoundSecret(
        rule="AWS", file="x.py", line=1, commit=None, value=SecretValue("AKIAQX4RZ7TW2YB3NM5K")
    )
    adapter = ScriptedAdapter(judgments(("R1", "valid", "ok")))
    context = make_context(adapter, redact=Redactor([secret]))
    await judge_replies(
        context, state("a"), [thread("a", note("dev", "the key AKIAQX4RZ7TW2YB3NM5K is fake"))]
    )
    sent = adapter.requests[0].messages[0].parts[0].text  # type: ignore[union-attr]
    assert "AKIAQX4RZ7TW2YB3NM5K" not in sent and "[REDACTED: AWS]" in sent


async def test_a_thread_the_model_skips_gets_no_judgment(make_context: MakeContext) -> None:
    adapter = ScriptedAdapter(
        judgments((label("b", "a", "b"), "valid", "ok"), ("R9", "valid", "unknown label"))
    )
    threads = [thread("a", note("dev", "reason a")), thread("b", note("dev", "reason b"))]
    judged = await judge_replies(make_context(adapter), state("a", "b"), threads)
    assert [(j.id, j.outcome) for j in judged.judgments] == [(finding_id("b"), "accepted")]


async def test_a_failed_call_leaves_the_threads_for_the_next_review(make_context: MakeContext) -> None:
    adapter = ScriptedAdapter(result())  # never submits
    threads = [thread("a", note("dev", "reason a")), thread("b")]
    judged = await judge_replies(make_context(adapter), state("a", "b"), threads)
    assert [(j.id, j.outcome) for j in judged.judgments] == [(finding_id("b"), "no_reason")]
    assert judged.calls == 1 + FINAL_CALLS  # the reminder, then the calls allowed after it


async def test_the_file_gone_at_the_head_is_said(make_context: MakeContext, repo: Path) -> None:
    gone = TrackedFinding(**{**tracked("a").__dict__, "file": "no/such.py", "evidence": EVIDENCE["a"]})
    gone_id = fingerprint("no/such.py", "security", EVIDENCE["a"])
    st = ReviewState(
        gate=GateState.BLOCKED, gate_sha="1234567", last_reviewed_sha="1234567", findings={gone_id: gone}
    )
    t = BotThread(**{**thread("a", note("dev", "removed")).__dict__, "finding_id": gone_id})
    adapter = ScriptedAdapter(judgments(("R1", "valid", "The file is gone.")))
    await judge_replies(make_context(adapter), st, [t])
    assert "(the file is not in the head commit)" in adapter.requests[0].messages[0].parts[0].text  # type: ignore[union-attr]
