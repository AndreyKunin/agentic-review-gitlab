"""Gate vocabulary, hidden markers and the summary-note state block (design §3.5, §3.6, §4.5, §4.8).

The state block is Tier 1's only memory between pipelines. These tests prove the round trip and that a
missing, corrupted or hand-edited block is reported as such — never half-read (test plan §3, U-summary-note).
"""

import json
from typing import Any

import pytest
from hypothesis import given
from hypothesis import strategies as st

from ai_review.domain.findings import FindingState, Severity
from ai_review.domain.fingerprints import FindingId, fingerprint
from ai_review.domain.review_state import (
    STATE_BLOCK_VERSION,
    SUMMARY_MARKER,
    GateDecision,
    GateOutcome,
    GateState,
    ReviewState,
    StateBlockFound,
    StateBlockMissing,
    StateBlockUnreadable,
    TrackedFinding,
    decode_finding_details,
    decode_state_block,
    encode_finding_details,
    encode_state_block,
    find_finding_markers,
    finding_marker,
)
from tests.unit.domain.strategies import review_states

FILE = "services/pipeline/routes/exports.py"
KEY = "identity-from-session"
EVIDENCE = "user_id = request.query_params['user_id']"
ID = fingerprint(FILE, KEY, EVIDENCE)

FIXED_FILE = "services/pipeline/services/export.py"
FIXED_KEY = "logging"
FIXED_EVIDENCE = "stream.close()"
FIXED_ID = fingerprint(FIXED_FILE, FIXED_KEY, FIXED_EVIDENCE)


def _open_finding(**overrides: Any) -> TrackedFinding:
    fields: dict[str, Any] = {
        "severity": Severity.CRITICAL,
        "state": FindingState.OPEN,
        "file": FILE,
        "line": 48,
        "title": "user_id read from the query string",
        "key": KEY,
        "evidence": EVIDENCE,
        "has_thread": True,
        "state_changed_sha": None,
    }
    fields.update(overrides)
    return TrackedFinding(**fields)


def _state() -> ReviewState:
    return ReviewState(
        gate=GateState.BLOCKED,
        gate_sha="9f3c2a1",
        last_reviewed_sha="9f3c2a1",
        findings={
            ID: _open_finding(),
            FIXED_ID: TrackedFinding(
                severity=Severity.MEDIUM,
                state=FindingState.FIXED,
                file=FIXED_FILE,
                line=90,
                title="Stream error not logged before closing",
                key=FIXED_KEY,
                evidence=FIXED_EVIDENCE,
                has_thread=False,
                state_changed_sha="4e5f6a7",
            ),
        },
    )


def _payload() -> dict[str, Any]:
    """The JSON the encoder writes for _state(), as a plain dict to corrupt."""
    body = encode_state_block(_state())
    prefix, suffix = "<!-- ai-review:state ", " -->"
    assert body.startswith(prefix) and body.endswith(suffix)
    payload: dict[str, Any] = json.loads(body[len(prefix) : -len(suffix)])
    return payload


def _block(payload: object) -> str:
    return f"<!-- ai-review:state {json.dumps(payload)} -->"


# ── vocabularies ─────────────────────────────────────────────────────────────


def test_gate_state_values_match_the_design() -> None:
    assert {g.value for g in GateState} == {"none", "blocked", "clear"}


def test_gate_outcomes_map_to_exit_codes() -> None:
    # design §5.3 / §5.5: pass → 0, block → 1, error → 2
    assert {o.value: o.exit_code for o in GateOutcome} == {"pass": 0, "block": 1, "error": 2}


def test_gate_decision_values_match_the_database() -> None:
    # gate_checks.decision in design §4.8
    assert {d.value for d in GateDecision} == {
        "not_needed",
        "draft",
        "fork",
        "disabled",
        "skipped",
        "superseded",
        "reused",
        "full_review",
        "re_review",
    }


# ── markers ──────────────────────────────────────────────────────────────────


def test_summary_marker() -> None:
    assert SUMMARY_MARKER == "<!-- ai-review:summary -->"


def test_finding_marker() -> None:
    assert finding_marker(ID) == f"<!-- ai-review:finding {ID} -->"


def test_finding_markers_are_found_in_a_note_body() -> None:
    body = f"🔴 **Critical**\n\nText.\n\n{finding_marker(ID)}\n"
    assert find_finding_markers(body) == [ID]


def test_several_markers_are_returned_in_order() -> None:
    body = f"{finding_marker(FIXED_ID)} and {finding_marker(ID)}"
    assert find_finding_markers(body) == [FIXED_ID, ID]


@pytest.mark.parametrize(
    "body",
    [
        "no marker here",
        "<!-- ai-review:finding F-7c1e -->",  # old 4-character id
        "<!-- ai-review:finding F-1295BBFD -->",  # uppercase
        "<!-- ai-review:finding F-1295bbfd",  # not closed
        "<!--ai-review:finding F-1295bbfd-->",  # wrong spacing
        "<!-- ai-review:finding F-1295bbfd0 -->",  # too long
    ],
)
def test_malformed_markers_are_ignored(body: str) -> None:
    assert find_finding_markers(body) == []


# ── ReviewState ──────────────────────────────────────────────────────────────


def test_empty_state() -> None:
    state = ReviewState.empty()
    assert state.gate is GateState.NONE
    assert state.gate_sha is None
    assert state.last_reviewed_sha is None
    assert dict(state.findings) == {}


@pytest.mark.parametrize(
    ("gate", "gate_sha"),
    [(GateState.BLOCKED, None), (GateState.CLEAR, None), (GateState.NONE, "9f3c2a1")],
)
def test_gate_sha_goes_with_a_decided_gate(gate: GateState, gate_sha: str | None) -> None:
    with pytest.raises(ValueError, match="gate_sha"):
        ReviewState(gate=gate, gate_sha=gate_sha, last_reviewed_sha=None, findings={})


@pytest.mark.parametrize("sha", ["9F3C2A1", "9f3c2a", "x" * 7, "a" * 65, ""])
def test_shas_must_be_lowercase_hex_of_7_to_64(sha: str) -> None:
    with pytest.raises(ValueError, match="sha"):
        ReviewState(gate=GateState.NONE, gate_sha=None, last_reviewed_sha=sha, findings={})


def test_finding_id_must_match_its_content() -> None:
    with pytest.raises(ValueError, match="does not match"):
        ReviewState(
            gate=GateState.NONE, gate_sha=None, last_reviewed_sha=None, findings={FIXED_ID: _open_finding()}
        )


def test_accepted_finding_must_have_had_a_thread() -> None:
    # design §4.8: CHECK (state <> 'accepted' OR discussion_id IS NOT NULL) — only a thread can be accepted
    with pytest.raises(ValueError, match="accepted"):
        _open_finding(state=FindingState.ACCEPTED, has_thread=False)


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"line": 0}, "line"),
        ({"title": " "}, "title"),
        ({"key": ""}, "key"),
        ({"evidence": " \n"}, "evidence"),
        ({"file": "../x.py"}, "path"),
        ({"state_changed_sha": "XYZ1234"}, "sha"),
        ({"brief": "two\nlines"}, "brief"),
        ({"brief": "x" * 601}, "brief"),
    ],
)
def test_tracked_finding_validation(overrides: dict[str, Any], message: str) -> None:
    with pytest.raises(ValueError, match=message):
        _open_finding(**overrides)


def test_findings_mapping_cannot_be_changed_afterwards() -> None:
    state = _state()
    with pytest.raises(TypeError):
        state.findings[ID] = _open_finding()  # type: ignore[index]


# ── encoding ─────────────────────────────────────────────────────────────────


def test_round_trip_of_the_design_example() -> None:
    result = decode_state_block(encode_state_block(_state()))
    assert result == StateBlockFound(state=_state())


@given(review_states())
def test_round_trip_of_any_state(state: ReviewState) -> None:
    assert decode_state_block(encode_state_block(state)) == StateBlockFound(state=state)


def test_encoded_block_is_one_line_with_version_1() -> None:
    encoded = encode_state_block(_state())
    assert "\n" not in encoded
    assert encoded.startswith("<!-- ai-review:state {")
    assert encoded.endswith("} -->")
    assert STATE_BLOCK_VERSION == 1
    assert _payload()["v"] == 1


def test_encoding_is_deterministic() -> None:
    assert encode_state_block(_state()) == encode_state_block(_state())


@pytest.mark.parametrize(
    "title", ["ends the comment -->", "opens <!-- one", "a --!> b", "line\nbreak", "</p>&amp;"]
)
def test_text_cannot_end_the_hidden_comment_early(title: str) -> None:
    state = ReviewState(
        gate=GateState.NONE,
        gate_sha=None,
        last_reviewed_sha=None,
        findings={ID: _open_finding(title=title)},
    )
    encoded = encode_state_block(state)
    assert encoded.count("-->") == 1 and encoded.endswith(" -->")
    assert ">" not in encoded[: -len(" -->")].removeprefix("<!--")
    assert decode_state_block(encoded) == StateBlockFound(state=state)


@given(review_states())
def test_encoded_block_never_contains_a_comment_terminator_inside(state: ReviewState) -> None:
    encoded = encode_state_block(state)
    assert encoded.count("-->") == 1


# ── decoding ─────────────────────────────────────────────────────────────────


def test_block_is_found_inside_a_summary_note() -> None:
    note = f"{SUMMARY_MARKER}\n{encode_state_block(_state())}\n### 🤖 AI review — `9f3c2a1`\n\nText."
    assert decode_state_block(note) == StateBlockFound(state=_state())


@pytest.mark.parametrize("body", ["", "### 🤖 AI review", SUMMARY_MARKER, "<!-- ai-review:stat {} -->"])
def test_missing_block(body: str) -> None:
    assert decode_state_block(body) == StateBlockMissing()


def _corrupt(path: list[str | int], value: object) -> dict[str, Any]:
    payload = _payload()
    target: Any = payload
    for key in path[:-1]:
        target = target[key]
    if value is _DELETE:
        del target[path[-1]]
    else:
        target[path[-1]] = value
    return payload


_DELETE = object()

CORRUPTIONS: list[tuple[str, list[str | int], object]] = [
    ("version 2", ["v"], 2),
    ("version as text", ["v"], "1"),
    ("version as boolean", ["v"], True),
    ("version missing", ["v"], _DELETE),
    ("unknown top-level key", ["extra"], 1),
    ("gate missing", ["gate"], _DELETE),
    ("unknown gate", ["gate"], "open"),
    ("blocked without sha", ["gate_sha"], None),
    ("sha not hex", ["gate_sha"], "zzzzzzz"),
    ("sha as number", ["last_reviewed_sha"], 1234567),
    ("findings as list", ["findings"], []),
    ("bad id", ["findings", "F-7c1e"], {}),
    ("unknown severity", ["findings", ID, "severity"], "blocker"),
    ("severity as number", ["findings", ID, "severity"], 3),
    ("gate as number", ["gate"], 1),
    ("unknown state", ["findings", ID, "state"], "closed"),
    ("line zero", ["findings", ID, "line"], 0),
    ("line as text", ["findings", ID, "line"], "48"),
    ("line as boolean", ["findings", ID, "line"], True),
    ("line as float", ["findings", ID, "line"], 48.0),
    ("file escapes", ["findings", ID, "file"], "../etc/passwd"),
    ("empty title", ["findings", ID, "title"], ""),
    ("title as number", ["findings", ID, "title"], 5),
    ("thread as text", ["findings", ID, "thread"], "yes"),
    ("unknown finding key", ["findings", ID, "extra"], 1),
    ("finding key missing", ["findings", ID, "evidence"], _DELETE),
    ("edited evidence no longer matches id", ["findings", ID, "evidence"], "something else"),
    ("accepted without thread", ["findings", FIXED_ID, "state"], "accepted"),
]


@pytest.mark.parametrize(("case", "path", "value"), CORRUPTIONS, ids=[c[0] for c in CORRUPTIONS])
def test_corrupted_or_hand_edited_block_is_unreadable(
    case: str, path: list[str | int], value: object
) -> None:
    result = decode_state_block(_block(_corrupt(path, value)))
    assert isinstance(result, StateBlockUnreadable), case
    assert result.reason


@pytest.mark.parametrize(
    "inner",
    ["{", "[]", "null", "42", '"text"', "", "{'v': 1}", "[" * 100_000 + "]" * 100_000],
    ids=["truncated", "array", "null", "number", "string", "empty", "python-literal", "deeply-nested"],
)
def test_non_object_or_broken_json_is_unreadable(inner: str) -> None:
    result = decode_state_block(f"<!-- ai-review:state {inner} -->")
    assert isinstance(result, StateBlockUnreadable)


def test_two_blocks_are_unreadable() -> None:
    block = encode_state_block(_state())
    result = decode_state_block(f"{block}\n{block}")
    assert isinstance(result, StateBlockUnreadable)
    assert "more than one" in result.reason


def test_unreadable_reason_does_not_echo_note_content() -> None:
    # The note can be edited by people; its text must not flow into messages or logs.
    secret = "AKIA-SECRET-MARKER"
    result = decode_state_block(_block(_corrupt(["findings", ID, "title"], 5)) + secret)
    assert isinstance(result, StateBlockUnreadable)
    assert secret not in result.reason
    result = decode_state_block(f"<!-- ai-review:state {{{secret} -->")
    assert isinstance(result, StateBlockUnreadable)
    assert secret not in result.reason


@given(st.text())
def test_decoding_never_raises_on_any_text(text: str) -> None:
    decode_state_block(text)
    decode_state_block(f"<!-- ai-review:state {text} -->")


def test_decoded_ids_are_finding_ids() -> None:
    result = decode_state_block(encode_state_block(_state()))
    assert isinstance(result, StateBlockFound)
    assert set(result.state.findings) == {FindingId(ID), FindingId(FIXED_ID)}


# ── files a partial review left unread (user decision 2026-12-09) ────────────


def _with_unread(*paths: str) -> ReviewState:
    s = _state()
    return ReviewState(
        gate=s.gate, gate_sha=s.gate_sha, last_reviewed_sha=s.last_reviewed_sha, findings=s.findings,
        unread=paths,
    )  # fmt: skip


def test_unread_files_round_trip_and_are_written_only_when_there_are_some() -> None:
    state = _with_unread("services/a.py", "docs/b.md")
    encoded = encode_state_block(state)
    assert '"unread":["services/a.py","docs/b.md"]' in encoded
    assert decode_state_block(encoded) == StateBlockFound(state=state)
    assert '"unread"' not in encode_state_block(_state())  # a reader of the older block format still reads it


def test_a_block_without_unread_reads_as_none() -> None:
    payload = json.loads(encode_state_block(_state())[len("<!-- ai-review:state ") : -len(" -->")])
    assert "unread" not in payload
    found = decode_state_block(f"<!-- ai-review:state {json.dumps(payload)} -->")
    assert isinstance(found, StateBlockFound) and found.state.unread == ()


@pytest.mark.parametrize(
    ("unread", "reason"),
    [
        ("a.py", "unread: not a list of paths"),
        ([1], "unread: not a list of paths"),
        (["../etc/passwd"], "inconsistent state"),
        (["a.py", "a.py"], "inconsistent state"),
    ],
)
def test_a_bad_unread_list_makes_the_block_unreadable(unread: Any, reason: str) -> None:
    payload = json.loads(encode_state_block(_state())[len("<!-- ai-review:state ") : -len(" -->")])
    payload["unread"] = unread
    found = decode_state_block(f"<!-- ai-review:state {json.dumps(payload)} -->")
    assert isinstance(found, StateBlockUnreadable) and found.reason.startswith(reason)


def test_unread_is_capped() -> None:
    from ai_review.domain.review_state import MAX_UNREAD

    with pytest.raises(ValueError, match="more than"):
        _with_unread(*(f"f{n}.py" for n in range(MAX_UNREAD + 1)))


# ── a finding's brief (user decision 2026-12-09) ─────────────────────────────


def test_a_brief_round_trips_and_is_written_only_when_there_is_one() -> None:
    briefed = _open_finding(
        brief="The id comes from the query string. Anyone can read another user's export."
    )
    state = ReviewState(
        gate=GateState.BLOCKED, gate_sha="9f3c2a1", last_reviewed_sha="9f3c2a1", findings={ID: briefed}
    )
    encoded = encode_state_block(state)
    assert '"brief":"The id comes' in encoded
    assert decode_state_block(encoded) == StateBlockFound(state=state)
    assert '"brief"' not in encode_state_block(_state())  # none: the block is as an older reviewer wrote it


def test_a_block_written_before_briefs_reads_with_empty_briefs() -> None:
    found = decode_state_block(_block(_payload()))
    assert isinstance(found, StateBlockFound) and {f.brief for f in found.state.findings.values()} == {""}


def test_a_brief_that_is_not_text_makes_the_block_unreadable() -> None:
    payload = _payload()
    payload["findings"][ID]["brief"] = 7
    found = decode_state_block(_block(payload))
    assert isinstance(found, StateBlockUnreadable) and found.reason == f"findings.{ID}.brief: not a string"


# ── where the last review's diff started (user decision 2026-12-12) ──────────


def _with_base(base: str | None) -> ReviewState:
    s = _state()
    return ReviewState(
        gate=s.gate, gate_sha=s.gate_sha, last_reviewed_sha=s.last_reviewed_sha, findings=s.findings,
        last_reviewed_base=base,
    )  # fmt: skip


def test_the_last_reviews_base_round_trips_and_is_written_only_when_known() -> None:
    """Review now on an already reviewed commit reviews that range again: the state keeps where it began."""
    state = _with_base("1a2b3c4")
    encoded = encode_state_block(state)
    assert '"last_reviewed_base":"1a2b3c4"' in encoded
    assert decode_state_block(encoded) == StateBlockFound(state=state)
    assert '"last_reviewed_base"' not in encode_state_block(_state())  # an older reader still reads it


def test_a_block_without_the_base_reads_as_unknown() -> None:
    found = decode_state_block(encode_state_block(_state()))
    assert isinstance(found, StateBlockFound) and found.state.last_reviewed_base is None


def test_a_bad_base_makes_the_block_unreadable() -> None:
    payload = json.loads(encode_state_block(_state())[len("<!-- ai-review:state ") : -len(" -->")])
    payload["last_reviewed_base"] = "not a sha"
    found = decode_state_block(f"<!-- ai-review:state {json.dumps(payload)} -->")
    assert isinstance(found, StateBlockUnreadable) and found.reason.startswith("inconsistent state")


# ── the commit a finding was raised on (UAT 2026-12-13) ──────────────────────


def test_the_commit_a_finding_was_raised_on_round_trips_and_is_written_only_when_known() -> None:
    """A recheck reads that commit's code: Secret Detection names the commit that added a secret."""
    found = _open_finding(found_sha="8f583ad66b2b")
    state = ReviewState(
        gate=GateState.BLOCKED, gate_sha="9f3c2a1", last_reviewed_sha="9f3c2a1", findings={ID: found}
    )
    encoded = encode_state_block(state)
    assert '"found_sha":"8f583ad66b2b"' in encoded
    assert decode_state_block(encoded) == StateBlockFound(state=state)
    assert '"found_sha"' not in encode_state_block(_state())  # an older reader still reads it
    # a lost state block rebuilt from the threads keeps it too
    rebuilt = decode_finding_details(encode_finding_details(found), ID, FindingState.OPEN)
    assert rebuilt is not None and rebuilt.found_sha == "8f583ad66b2b"
    older = decode_finding_details(encode_finding_details(_open_finding()), ID, FindingState.OPEN)
    assert older is not None and older.found_sha is None


def test_a_bad_found_commit_makes_the_block_unreadable() -> None:
    payload = _payload()
    payload["findings"][ID]["found_sha"] = "not a sha"
    found = decode_state_block(_block(payload))
    assert isinstance(found, StateBlockUnreadable) and found.reason.startswith(f"findings.{ID}")
