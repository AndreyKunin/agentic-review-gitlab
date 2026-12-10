"""Finding details in a thread's first note, and rebuilding the MR state from threads (design §4.5)."""

import json

import pytest

from ai_review.domain.findings import FindingState, Severity
from ai_review.domain.fingerprints import FindingId, fingerprint
from ai_review.domain.review_state import (
    GateState,
    ThreadFacts,
    TrackedFinding,
    decode_finding_details,
    encode_finding_details,
    rebuild_state,
)


def tracked(
    file: str = "a/b.py", evidence: str = "x = 1", title: str = "Problem --> <b>here</b>"
) -> TrackedFinding:
    return TrackedFinding(
        severity=Severity.HIGH,
        state=FindingState.OPEN,
        file=file,
        line=3,
        title=title,
        key="security",
        evidence=evidence,
        has_thread=True,
        state_changed_sha=None,
    )


def fid(f: TrackedFinding) -> FindingId:
    return fingerprint(f.file, f.key, f.evidence)


def test_details_round_trip_and_cannot_end_the_comment_early() -> None:
    finding = tracked()
    block = encode_finding_details(finding)
    assert block.startswith("<!-- ai-review:details ") and block.endswith(" -->")
    assert "-->" not in block[: -len(" -->")] and "<b>" not in block
    assert decode_finding_details(f"Body text\n\n{block}", fid(finding), FindingState.OPEN) == finding


def details(**changes: object) -> str:
    item: dict[str, object] = {
        "v": 1,
        "severity": "high",
        "file": "a/b.py",
        "line": 3,
        "title": "t",
        "key": "security",
    }
    item["evidence"] = "x = 1"
    item.update(changes)
    return f"<!-- ai-review:details {json.dumps(item)} -->"


@pytest.mark.parametrize(
    "body",
    [
        "no details here",
        "<!-- ai-review:details not json -->",
        '<!-- ai-review:details {"v":1} -->',
        details(v=2),
        details(severity="urgent"),
        details(line="3"),
        details(file="../x"),
        details(evidence="other"),
    ],
)
def test_wrong_details_are_ignored(body: str) -> None:
    assert decode_finding_details(body, fid(tracked()), FindingState.OPEN) is None


def test_two_details_blocks_are_ignored() -> None:
    block = encode_finding_details(tracked())
    assert decode_finding_details(block + block, fid(tracked()), FindingState.OPEN) is None


def test_rebuild_from_threads() -> None:
    open_one = tracked("a/open.py")
    fixed_one = tracked("a/fixed.py")
    accepted_one = tracked("a/accepted.py")
    facts = [
        ThreadFacts(fid(open_one), encode_finding_details(open_one), resolved=False, resolved_by_bot=False),
        ThreadFacts(fid(fixed_one), encode_finding_details(fixed_one), resolved=True, resolved_by_bot=True),
        ThreadFacts(
            fid(accepted_one), encode_finding_details(accepted_one), resolved=True, resolved_by_bot=False
        ),
        ThreadFacts(
            FindingId("F-0000dead"), "an old thread without details", resolved=False, resolved_by_bot=False
        ),
        ThreadFacts(
            fid(open_one), encode_finding_details(open_one), resolved=True, resolved_by_bot=False
        ),  # duplicate
    ]
    state = rebuild_state(facts)
    assert (state.gate, state.gate_sha, state.last_reviewed_sha) == (GateState.NONE, None, None)
    assert {i: f.state for i, f in state.findings.items()} == {
        fid(open_one): FindingState.OPEN,
        fid(fixed_one): FindingState.FIXED,
        fid(accepted_one): FindingState.ACCEPTED,
    }
    assert all(f.has_thread for f in state.findings.values())
    assert rebuild_state([]).findings == {}


def test_a_thread_the_reviewer_resolved_after_accepting_a_reason_rebuilds_as_accepted() -> None:
    """The reviewer's accepted reply resolves the thread again (GitLab unresolves on a reply without
    "resolve"), so GitLab names the bot as the resolver: the marker keeps it from reading as fixed."""
    one = tracked("a/accepted.py")
    accepted = ThreadFacts(
        fid(one), encode_finding_details(one), resolved=True, resolved_by_bot=True, accepted=True
    )
    assert rebuild_state([accepted]).findings[fid(one)].state is FindingState.ACCEPTED


def test_details_carry_the_brief_and_details_without_one_still_read() -> None:
    from dataclasses import replace

    briefed = replace(tracked(), brief="One sentence. Two sentences.")
    block = encode_finding_details(briefed)
    assert '"brief":"One sentence. Two sentences."' in block
    assert decode_finding_details(block, fid(briefed), FindingState.OPEN) == briefed
    older = decode_finding_details(details(), fid(tracked()), FindingState.OPEN)  # written before briefs
    assert older is not None and older.brief == ""
