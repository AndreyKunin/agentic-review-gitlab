"""U-fingerprints (test plan §3; design §5.6): a problem keeps its id; different problems differ."""

import re

import pytest
from hypothesis import given
from hypothesis import strategies as st

from ai_review.domain.fingerprints import (
    FINGERPRINT_HEX_LENGTH,
    MAX_EVIDENCE_CHARS,
    fingerprint,
    normalise_evidence,
    parse_finding_id,
)
from tests.unit.domain.strategies import clean_paths, evidence_texts, keys

ID_PATTERN = re.compile(r"F-[0-9a-f]{8}")

FILE = "services/pipeline/routes/exports.py"
KEY = "identity-from-session"
EVIDENCE = "user_id = request.query_params['user_id']"


def test_golden_value_pins_the_algorithm() -> None:
    # Threads are recognised by this id across reviews. If this value changes, every existing
    # thread loses its identity — change the algorithm only with a migration plan.
    assert fingerprint(FILE, KEY, EVIDENCE) == "F-1295bbfd"


def test_id_has_eight_hex_characters() -> None:
    assert FINGERPRINT_HEX_LENGTH == 8
    assert ID_PATTERN.fullmatch(fingerprint(FILE, KEY, EVIDENCE))


@given(clean_paths, keys, evidence_texts)
def test_id_format_holds_for_any_input(file: str, key: str, evidence: str) -> None:
    assert ID_PATTERN.fullmatch(fingerprint(file, key, evidence))


# ── stability: the same problem keeps its id ────────────────────────────────


@given(
    tokens=st.lists(st.text(min_size=1, max_size=10).filter(lambda t: "".join(t.split()) == t), min_size=1),
    separators=st.lists(st.sampled_from([" ", "  ", "\t", "\n", "\r\n", " \t "]), min_size=1),
    leading=st.sampled_from(["", " ", "\n\t"]),
    trailing=st.sampled_from(["", " ", "\n"]),
)
def test_whitespace_changes_keep_the_id(
    tokens: list[str], separators: list[str], leading: str, trailing: str
) -> None:
    compact = "".join(tokens)
    spaced = leading
    for index, token in enumerate(tokens):
        spaced += token + separators[index % len(separators)]
    spaced += trailing
    assert fingerprint(FILE, KEY, spaced) == fingerprint(FILE, KEY, compact)


def test_reindented_and_reformatted_evidence_keeps_the_id() -> None:
    assert fingerprint(FILE, KEY, "    user_id=request.query_params[ 'user_id' ]\n") == fingerprint(
        FILE, KEY, EVIDENCE
    )


@given(keys)
def test_key_ignores_case_and_surrounding_whitespace(key: str) -> None:
    assert fingerprint(FILE, f"  {key.upper()} ", EVIDENCE) == fingerprint(FILE, key, EVIDENCE)


# ── distinctness: different problems get different ids ──────────────────────


@given(evidence_texts, evidence_texts)
def test_different_evidence_gives_a_different_id(first: str, second: str) -> None:
    if normalise_evidence(first) != normalise_evidence(second):
        assert fingerprint(FILE, KEY, first) != fingerprint(FILE, KEY, second)


def test_different_problems_on_the_same_line_differ() -> None:
    # Same file and line, two rules: two findings.
    assert fingerprint(FILE, "identity-from-session", EVIDENCE) != fingerprint(
        FILE, "sql-injection", EVIDENCE
    )


def test_same_evidence_in_another_file_differs() -> None:
    assert fingerprint(FILE, KEY, EVIDENCE) != fingerprint("services/pipeline/routes/other.py", KEY, EVIDENCE)


def test_fields_cannot_bleed_into_each_other() -> None:
    # Without a separator, ("a/b", "cd") and ("a/bc", "d") would hash the same input.
    assert fingerprint("a/b", "cd", "x") != fingerprint("a/bc", "d", "x")


# ── invalid input ────────────────────────────────────────────────────────────


@pytest.mark.parametrize("evidence", ["", "   ", "\n\t\r\n"])
def test_evidence_without_content_is_rejected(evidence: str) -> None:
    with pytest.raises(ValueError, match="evidence"):
        fingerprint(FILE, KEY, evidence)


def test_evidence_longer_than_the_limit_is_rejected() -> None:
    with pytest.raises(ValueError, match="evidence"):
        fingerprint(FILE, KEY, "x" * (MAX_EVIDENCE_CHARS + 1))


def test_evidence_at_the_limit_is_accepted() -> None:
    assert ID_PATTERN.fullmatch(fingerprint(FILE, KEY, "x" * MAX_EVIDENCE_CHARS))


@pytest.mark.parametrize("key", ["", "  "])
def test_empty_key_is_rejected(key: str) -> None:
    with pytest.raises(ValueError, match="key"):
        fingerprint(FILE, key, EVIDENCE)


@pytest.mark.parametrize(
    "file", ["", "/etc/passwd", "../outside.py", "a/../b.py", "a\\b.py", "a//b.py", "./a.py"]
)
def test_unclean_file_path_is_rejected(file: str) -> None:
    with pytest.raises(ValueError, match="path"):
        fingerprint(file, KEY, EVIDENCE)


# ── parsing ids ──────────────────────────────────────────────────────────────


def test_parse_accepts_a_valid_id() -> None:
    assert parse_finding_id("F-1295bbfd") == "F-1295bbfd"


@pytest.mark.parametrize(
    "text",
    [
        "",
        "F-7c1e",
        "F-1295BBFD",
        "f-1295bbfd",
        "F-1295bbfd0",
        "F-1295bbfg",
        "1295bbfd",
        " F-1295bbfd",
        "F-1295bbfd\n",
    ],
)
def test_parse_rejects_anything_else(text: str) -> None:
    with pytest.raises(ValueError, match="finding id"):
        parse_finding_id(text)
