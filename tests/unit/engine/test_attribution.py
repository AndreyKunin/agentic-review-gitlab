"""U-T3-ATTR: who asked for each Tier 3 note, kept in GitLab (design §4.13; plan T8). Publishing runs on
gitlab-emu, as in ``test_publish.py``; markers are read back with a client that has the signing key."""

import logging
from typing import Any, get_args

import httpx
import pytest

from ai_review.adapters.gitlab.client import GitLabClient
from ai_review.application.steps.model import ReplyJudgment
from ai_review.application.steps.publish import (
    _MENTION,
    NO_MENTION,
    NoteAttribution,
    attributed_findings,
    requested_line,
    review_items,
    safe_text,
)
from ai_review.application.threads import ReplyKind, ThreadPlan, ThreadReply
from ai_review.domain.findings import FindingState, Severity
from ai_review.domain.fingerprints import FindingId, fingerprint
from ai_review.domain.review_state import (
    GateState,
    NoteKind,
    Requester,
    ReviewState,
    StateBlockFound,
    TrackedFinding,
    attribution_marker,
    decode_state_block,
    encode_state_block,
    read_attribution,
)
from ai_review.domain.secrets import SecretValue
from ai_review.domain.signing import Purpose, Signer
from ai_review.ports.gitlab import DiffRefs, MrRef, MrSnapshot, NewThread, Reply
from tests.support.fakes import FakeClock
from tests.support.gitlab_world import BASE, TOKENS
from tests.unit.engine import test_publish
from tests.unit.engine.test_publish import (
    POOL,
    Mr,
    _result,
    bot_threads,
    person,
    review,
    saved_state,
)

mr = test_publish.mr  # the MR on gitlab-emu, a fixture
SIGNER = Signer(SecretValue("s" * 32))
ALICE = Requester(user_id=42, username="alice", version=7)
BOB = Requester(user_id=43, username="bob", version=8)
BY_ALICE = NoteAttribution(SIGNER, ALICE, agent="Claude Code", model="claude-opus-5-5")
FINDING = FindingId(POOL[0].id)


def signed_client(http: httpx.AsyncClient) -> GitLabClient:
    return GitLabClient(
        base_url=BASE, token=SecretValue(TOKENS["bot"]), http=http, clock=FakeClock(), signer=SIGNER
    )


# ── U-T3-ATTR-01, 02: the marker and its signature ───────────────────────────


def test_u_t3_attr_02_the_marker_has_the_decided_form_and_its_signature_covers_every_part() -> None:
    marker = attribution_marker(SIGNER, NoteKind.THREAD, FINDING, ALICE)
    signature = marker.split()[-2]
    assert marker == f"<!-- ai-review:by 42 alice 7 {signature} -->"
    assert SIGNER.verify(signature, Purpose.ATTRIBUTION, "thread", FINDING, 42, "alice", 7)
    assert not SIGNER.verify(signature, Purpose.FINGERPRINT, "thread", FINDING, 42, "alice", 7)
    assert read_attribution(SIGNER, f"text\n\n{marker}", NoteKind.THREAD, FINDING) == ALICE
    other = FindingId(POOL[1].id)
    assert read_attribution(SIGNER, marker, NoteKind.REPLY, FINDING) is None  # moved to another kind
    assert read_attribution(SIGNER, marker, NoteKind.THREAD, other) is None  # moved to another finding
    assert read_attribution(Signer(SecretValue("t" * 32)), marker, NoteKind.THREAD, FINDING) is None
    for edited in (
        marker.replace(" 42 ", " 43 "),
        marker.replace(" alice ", " mallory "),
        marker.replace(" 7 ", " 8 "),
    ):
        assert read_attribution(SIGNER, edited, NoteKind.THREAD, FINDING) is None
    assert read_attribution(SIGNER, marker + marker, NoteKind.THREAD, FINDING) is None  # one marker only
    summary = attribution_marker(SIGNER, NoteKind.SUMMARY, None, ALICE)
    assert read_attribution(SIGNER, summary, NoteKind.SUMMARY, None) == ALICE


@pytest.mark.parametrize(
    ("user_id", "username", "version"),
    [(0, "alice", 1), (1, "", 1), (1, "al ice", 1), (1, "-->", 1), (1, "alice", 0), (True, "alice", 1)],
)
def test_a_requester_is_a_gitlab_user_and_a_produced_version(
    user_id: Any, username: str, version: int
) -> None:
    with pytest.raises(ValueError):
        Requester(user_id, username, version)


def test_u_t3_attr_01_every_reply_kind_carries_the_marker_of_its_thread() -> None:
    kinds: tuple[ReplyKind, ...] = get_args(ReplyKind.__value__)
    plan = ThreadPlan(
        findings={},
        new_threads=(POOL[0],),
        replies=tuple(
            ThreadReply(f"d{n}", FindingId(POOL[1].id), kind, "why") for n, kind in enumerate(kinds)
        ),
        changes={},
        rows=(),
    )
    result = _result_without_mr()
    items = review_items(plan, result, BY_ALICE)
    thread, replies = items[0], items[1:]
    assert isinstance(thread, NewThread)
    assert read_attribution(SIGNER, thread.body, NoteKind.THREAD, FINDING) == ALICE
    assert len(replies) == len(kinds) == 8
    for reply in replies:
        assert isinstance(reply, Reply)
        assert read_attribution(SIGNER, reply.body, NoteKind.REPLY, FindingId(POOL[1].id)) == ALICE
    plain = review_items(plan, result)
    assert all("ai-review:by" not in item.body for item in plain)


def _result_without_mr() -> Any:
    snapshot = MrSnapshot(
        ref=MrRef(project_id=1, mr_iid=1),
        title="t",
        source_project_id=1,
        target_project_id=1,
        source_branch="f",
        target_branch="main",
        head_sha="e" * 40,
        diff_refs=DiffRefs(base_sha="b" * 40, start_sha="5" * 40, head_sha="e" * 40),
        state="opened",
        author_username="dev",
        web_url="http://x",
        target_project_path="grp/app",
    )
    return _result(snapshot, [], [])


async def test_u_t3_attr_01_and_05_every_note_on_gitlab_carries_it_and_it_reads_back(
    mr: Mr, http: httpx.AsyncClient
) -> None:
    await review(mr, {0, 1, 2}, attribution=BY_ALICE)
    later = NoteAttribution(SIGNER, BOB)
    await review(mr, {1, 2}, attribution=later)  # 0 fixed: a reply by bob's change
    person(mr, POOL[1], "resolve")
    accepted = ReplyJudgment(id=POOL[1].id, outcome="accepted", reason="Only internal callers.")
    await review(mr, {1, 2}, attribution=later, judgments=[accepted])

    threads = {t.finding_id: t for t in await signed_client(http).list_bot_threads(mr.snapshot.ref)}
    assert {t.requested_by for t in threads.values()} == {ALICE}  # every first note: alice's change
    fixed = threads[FindingId(POOL[0].id)].replies
    assert [(n.by_bot, n.requested_by) for n in fixed] == [(True, BOB)]
    assert threads[FindingId(POOL[1].id)].replies[-1].requested_by == BOB  # the accepted reply

    note = await mr.gitlab.find_summary_note(mr.snapshot.ref)
    assert note is not None
    assert read_attribution(SIGNER, note.body, NoteKind.SUMMARY, None) == BOB

    unsigned = await mr.gitlab.list_bot_threads(mr.snapshot.ref)  # Tiers 1 and 2: nothing is read
    assert all(t.requested_by is None and all(n.requested_by is None for n in t.replies) for t in unsigned)


# ── U-T3-ATTR-03, 04: the visible line ───────────────────────────────────────


async def test_u_t3_attr_03_the_visible_line_is_in_the_summary_note_only(mr: Mr) -> None:
    await review(mr, {0, 1, 2}, attribution=BY_ALICE)
    note = await mr.gitlab.find_summary_note(mr.snapshot.ref)
    assert note is not None
    line = (
        "<sub>Last review requested by @\u200balice with Claude Code (claude-opus-5-5), "
        "review version 7.</sub>"
    )
    assert line in note.body
    for found in bot_threads(mr).values():
        assert all("Last review requested" not in n.body for n in found[0].notes)


def test_u_t3_attr_03_the_agent_and_the_model_only_when_known() -> None:
    assert requested_line(NoteAttribution(SIGNER, ALICE)) == (
        "<sub>Last review requested by @\u200balice, review version 7.</sub>"
    )
    assert requested_line(NoteAttribution(SIGNER, ALICE, agent="Codex")).endswith(
        "alice with Codex, review version 7.</sub>"
    )
    assert requested_line(NoteAttribution(SIGNER, ALICE, model="gpt")).endswith(
        "alice with gpt, review version 7.</sub>"
    )


def test_u_t3_attr_04_the_visible_line_never_mentions_anyone() -> None:
    hostile = NoteAttribution(SIGNER, ALICE, agent="@bob /close\n<!-- x -->", model="@all")
    line = requested_line(hostile)
    assert _MENTION.search(line) is None
    assert safe_text(line) == line  # nothing left for safe_text to make safe
    assert NO_MENTION + "alice" in line and "\n" not in line


# ── U-T3-ATTR-06, 07: forged and edited markers ──────────────────────────────


async def test_u_t3_attr_06_a_marker_pasted_into_a_persons_note_is_ignored(
    mr: Mr, http: httpx.AsyncClient
) -> None:
    await review(mr, {0}, attribution=BY_ALICE)
    (discussion,) = bot_threads(mr)[FINDING]
    copied = attribution_marker(SIGNER, NoteKind.REPLY, FINDING, ALICE)  # a valid marker, by a person
    dev = next(u for u in mr.world.emu.state.users.values() if u.username == "dev")
    _, note = mr.world.emu.state.add_note(mr.mr, f"me\n\n{copied}", dev, individual=False)
    mr.mr.discussions.pop()
    mr.world.emu.state.reply(discussion, note)
    (thread,) = await signed_client(http).list_bot_threads(mr.snapshot.ref)
    assert [(n.author, n.by_bot, n.requested_by) for n in thread.replies] == [("dev", False, None)]


async def test_u_t3_attr_07_an_edited_marker_in_the_bots_note_is_ignored_and_logged(
    mr: Mr, http: httpx.AsyncClient, caplog: pytest.LogCaptureFixture
) -> None:
    await review(mr, {0}, attribution=BY_ALICE)
    (discussion,) = bot_threads(mr)[FINDING]
    first = discussion.notes[0]
    first.body = first.body.replace("ai-review:by 42 ", "ai-review:by 43 ")  # someone with the bot's token
    with caplog.at_level(logging.WARNING, "ai_review.adapters.gitlab.client"):
        (thread,) = await signed_client(http).list_bot_threads(mr.snapshot.ref)
    assert thread.requested_by is None
    assert f"the attribution marker in the bot's note {first.id} of MR" in caplog.text
    assert "does not verify; it is ignored" in caplog.text


# ── U-T3-ATTR-08: the state block ────────────────────────────────────────────


def _tracked(state: FindingState = FindingState.OPEN, **who: int) -> TrackedFinding:
    return TrackedFinding(
        severity=Severity.HIGH,
        state=state,
        file="a.py",
        line=3,
        title="T",
        key="security",
        evidence="x = 1",
        has_thread=True,
        state_changed_sha=None,
        **who,  # type: ignore[arg-type]
    )


FID = fingerprint("a.py", "security", "x = 1")


def test_u_t3_attr_08_the_block_records_who_raised_and_who_changed_each_finding() -> None:
    state = ReviewState(
        gate=GateState.NONE,
        gate_sha=None,
        last_reviewed_sha=None,
        findings={FID: _tracked(raised_by=42, changed_by=43)},
    )
    block = encode_state_block(state)
    assert '"raised_by":42' in block and '"changed_by":43' in block
    decoded = decode_state_block(block)
    assert isinstance(decoded, StateBlockFound) and decoded.state == state


def test_u_t3_attr_08_an_older_block_without_the_fields_still_reads_and_tier2_writes_none() -> None:
    plain = ReviewState(
        gate=GateState.NONE, gate_sha=None, last_reviewed_sha=None, findings={FID: _tracked()}
    )
    block = encode_state_block(plain)
    assert "raised_by" not in block and "changed_by" not in block  # Tiers 1 and 2: unchanged
    decoded = decode_state_block(block)
    assert isinstance(decoded, StateBlockFound) and decoded.state.findings[FID].raised_by is None


def test_a_block_with_a_wrong_user_id_is_unreadable() -> None:
    block = encode_state_block(
        ReviewState(gate=GateState.NONE, gate_sha=None, last_reviewed_sha=None, findings={FID: _tracked()})
    )
    for wrong in ('"raised_by":"42"', '"raised_by":0', '"changed_by":true'):
        assert not isinstance(
            decode_state_block(block.replace('"thread"', f'{wrong},"thread"')), StateBlockFound
        )


def test_u_t3_attr_08_raised_by_whoever_first_asked_and_changed_by_whoever_changed_its_state() -> None:
    raised = attributed_findings({FID: _tracked()}, None, 42)
    assert (raised[FID].raised_by, raised[FID].changed_by) == (42, None)
    before = ReviewState(gate=GateState.NONE, gate_sha=None, last_reviewed_sha=None, findings=raised)
    same = attributed_findings({FID: _tracked()}, before, 43)
    assert (same[FID].raised_by, same[FID].changed_by) == (42, None)  # nothing changed: kept
    fixed = attributed_findings({FID: _tracked(FindingState.FIXED)}, before, 43)
    assert (fixed[FID].raised_by, fixed[FID].changed_by) == (42, 43)


async def test_u_t3_attr_08_publishing_records_both_in_gitlab(mr: Mr) -> None:
    await review(mr, {0, 1}, attribution=BY_ALICE)
    await review(mr, {1}, attribution=NoteAttribution(SIGNER, BOB))
    state = await saved_state(mr)
    assert (state.findings[FINDING].raised_by, state.findings[FINDING].changed_by) == (42, 43)  # fixed by bob
    other = state.findings[FindingId(POOL[1].id)]
    assert (other.raised_by, other.changed_by) == (42, None)


# ── U-T3-ATTR-09: Tiers 1 and 2 ──────────────────────────────────────────────


async def test_u_t3_attr_09_tier1_and_tier2_notes_carry_no_marker_and_no_line(mr: Mr) -> None:
    await review(mr, {0, 1, 2})
    await review(mr, {1, 2})
    bodies = [n.body for d in mr.mr.discussions for n in d.notes]
    assert bodies and all("ai-review:by" not in b and "Last review requested" not in b for b in bodies)
    state = await saved_state(mr)
    assert all(f.raised_by is None and f.changed_by is None for f in state.findings.values())
