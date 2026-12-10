"""Findings and severities (design §5.6, §3.5, §3.6, §4.8)."""

import itertools

import pytest
from hypothesis import given
from hypothesis import strategies as st

from ai_review.domain.findings import AcceptedHow, Finding, FindingState, Severity, Side
from ai_review.domain.fingerprints import FindingId, fingerprint

# ── Severity ────────────────────────────────────────────────────────────────


def test_severity_values_match_the_design() -> None:
    # design §5.6 and the CHECK constraints of design §4.8
    assert {s.value for s in Severity} == {"critical", "high", "medium", "low"}


def test_severities_sort_from_low_to_critical() -> None:
    assert sorted(Severity) == [Severity.LOW, Severity.MEDIUM, Severity.HIGH, Severity.CRITICAL]
    assert max(Severity) is Severity.CRITICAL


RANK = {Severity.LOW: 0, Severity.MEDIUM: 1, Severity.HIGH: 2, Severity.CRITICAL: 3}


@pytest.mark.parametrize(("a", "b"), list(itertools.product(Severity, repeat=2)))
def test_comparisons_follow_rank_not_spelling(a: Severity, b: Severity) -> None:
    # Severity is a str enum; alphabetical order ("critical" < "high") would be wrong.
    assert (a < b) == (RANK[a] < RANK[b])
    assert (a <= b) == (RANK[a] <= RANK[b])
    assert (a > b) == (RANK[a] > RANK[b])
    assert (a >= b) == (RANK[a] >= RANK[b])
    assert a.at_or_above(b) == (RANK[a] >= RANK[b])


def test_severity_does_not_compare_with_plain_strings() -> None:
    with pytest.raises(TypeError):
        _ = Severity.HIGH < "low"


def test_severity_parses_from_its_value() -> None:
    assert Severity("critical") is Severity.CRITICAL
    with pytest.raises(ValueError):
        Severity("blocker")


# ── other finding vocabularies ───────────────────────────────────────────────


def test_finding_state_values_match_the_design() -> None:
    # mr_findings.state, design §4.8; lifecycle in §3.6
    assert {s.value for s in FindingState} == {"open", "fixed", "accepted", "obsolete"}


def test_accepted_how_values_match_the_design() -> None:
    # mr_findings.accepted_how, design §4.8
    assert {a.value for a in AcceptedHow} == {"resolved", "deleted"}


def test_side_values_match_the_design() -> None:
    assert {s.value for s in Side} == {"new", "old"}


# ── Finding ──────────────────────────────────────────────────────────────────


def _make(**overrides: object) -> Finding:
    fields: dict[str, object] = {
        "severity": Severity.CRITICAL,
        "category": "authorization",
        "component": "data-pipeline",
        "file": "services/pipeline/routes/exports.py",
        "line": 48,
        "side": Side.NEW,
        "title": "user_id read from the query string",
        "explanation_md": "The caller chooses whose data is exported.",
        "evidence": "user_id = request.query_params['user_id']",
        "suggestion": "user_id = request.state.user.id",
        "rule_id": "identity-from-session",
    }
    fields.update(overrides)
    return Finding.create(**fields)  # type: ignore[arg-type]


def test_create_computes_the_id_from_file_rule_and_evidence() -> None:
    finding = _make()
    assert finding.id == fingerprint(
        "services/pipeline/routes/exports.py",
        "identity-from-session",
        "user_id = request.query_params['user_id']",
    )
    assert finding.key == "identity-from-session"


def test_category_is_the_key_when_there_is_no_rule() -> None:
    finding = _make(rule_id=None)
    assert finding.key == "authorization"
    assert finding.id == fingerprint(finding.file, "authorization", finding.evidence)


@given(st.integers(min_value=1, max_value=1_000_000), st.integers(min_value=1, max_value=1_000_000))
def test_moving_the_finding_to_another_line_keeps_its_id(line_a: int, line_b: int) -> None:
    assert _make(line=line_a).id == _make(line=line_b).id


def test_finding_without_a_line_is_allowed() -> None:
    # e.g. a secret found in an earlier commit: thread on the MR, not on a line (design §3.6)
    assert _make(line=None).line is None


def test_optional_fields_may_be_absent() -> None:
    finding = _make(component=None, suggestion=None, rule_id=None)
    assert finding.component is None
    assert finding.suggestion is None


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"title": ""}, "title"),
        ({"title": "   "}, "title"),
        ({"category": ""}, "category"),
        ({"explanation_md": ""}, "explanation"),
        ({"line": 0}, "line"),
        ({"line": -3}, "line"),
        ({"file": "/abs/path.py"}, "path"),
        ({"file": "a/../b.py"}, "path"),
        ({"evidence": "  \n "}, "evidence"),
        ({"rule_id": ""}, "rule_id"),
        ({"component": ""}, "component"),
        ({"suggestion": ""}, "suggestion"),
    ],
)
def test_invalid_findings_are_rejected(overrides: dict[str, object], message: str) -> None:
    with pytest.raises(ValueError, match=message):
        _make(**overrides)


def test_direct_construction_with_a_wrong_id_is_rejected() -> None:
    good = _make()
    with pytest.raises(ValueError, match="id"):
        Finding(
            id=FindingId("F-00000000"),
            severity=good.severity,
            category=good.category,
            component=good.component,
            file=good.file,
            line=good.line,
            side=good.side,
            title=good.title,
            explanation_md=good.explanation_md,
            evidence=good.evidence,
            suggestion=good.suggestion,
            rule_id=good.rule_id,
        )


def test_direct_construction_with_an_unclean_path_is_rejected() -> None:
    good = _make()
    with pytest.raises(ValueError, match="path"):
        Finding(
            id=good.id,
            severity=good.severity,
            category=good.category,
            component=good.component,
            file="../outside.py",
            line=good.line,
            side=good.side,
            title=good.title,
            explanation_md=good.explanation_md,
            evidence=good.evidence,
            suggestion=good.suggestion,
            rule_id=good.rule_id,
        )


def test_findings_are_immutable() -> None:
    finding = _make()
    with pytest.raises(AttributeError):
        finding.title = "changed"  # type: ignore[misc]


# ── a finding's brief in the summary note (user decision 2026-12-09) ────────


@pytest.mark.parametrize(
    ("text", "brief"),
    [
        ("One. Two. Three. Four.", "One. Two. Three."),
        ("Only one sentence", "Only one sentence"),
        ("First paragraph.\n\nSecond paragraph.", "First paragraph."),
        ("Wrapped\nacross   lines. Done!", "Wrapped across lines. Done!"),
        ("Calls `f()`. Then `g()` fails? Yes. No.", "Calls `f()`. Then `g()` fails? Yes."),
        ("Version 1.2.3 is used. It is old.", "Version 1.2.3 is used. It is old."),  # no split inside 1.2.3
        ("", ""),
    ],
)
def test_a_brief_is_at_most_three_sentences_of_the_first_paragraph(text: str, brief: str) -> None:
    from ai_review.domain.findings import brief_of

    assert brief_of(text) == brief


def test_a_long_brief_is_cut_to_the_limit() -> None:
    from ai_review.domain.findings import BRIEF_CHARS, brief_of

    cut = brief_of("word " * 300)
    assert len(cut) == BRIEF_CHARS and cut.endswith("\u2026") and "\n" not in cut
