"""U-T3-VAL: the checks of a Tier 3 result that need no code (design §1.2, §4.12; plan T9)."""

from typing import Any

import pytest

from ai_review.application.local_review import LocalResult, result_schema
from ai_review.application.local_validation import label_problems, parse_result

FINDING: dict[str, Any] = {
    "severity": "high",
    "category": "security",
    "file": "src/app.py",
    "line": 3,
    "title": "A problem",
    "explanation_md": "Why.",
    "evidence": "x = 1",
    "secret": False,
}


def result(*findings: dict[str, Any], **changes: Any) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "findings": list(findings),
        "severity_threshold": "high",
    } | changes


@pytest.mark.parametrize("path", ["../etc/passwd", "/abs/path.py", "src\\app.py", "", "src/../app.py"])
def test_u_t3_val_01_a_path_that_is_not_clean_is_refused(path: str) -> None:
    problems = parse_result(result(FINDING | {"file": path}))
    assert isinstance(problems, list) and [p.split(":")[0] for p in problems] == ["findings.0.file"]


@pytest.mark.parametrize(
    ("change", "where"),
    [
        ({"severity": "huge"}, "findings.0.severity"),
        ({"title": "  "}, "findings.0.title"),
        ({"title": "t" * 201}, "findings.0.title"),
        ({"explanation_md": "e" * 4001}, "findings.0.explanation_md"),
        ({"line": 0}, "findings.0.line"),
        ({"evidence": ""}, "findings.0.evidence"),
    ],
)
def test_u_t3_val_08_values_and_lengths(change: dict[str, Any], where: str) -> None:
    problems = parse_result(result(FINDING | change))
    assert isinstance(problems, list) and [p.split(":")[0] for p in problems] == [where]


def test_u_t3_val_08_the_applied_values_and_the_schema_version() -> None:
    problems = parse_result(result(severity_threshold="none", schema_version=2))
    assert isinstance(problems, list)
    assert sorted(p.split(":")[0] for p in problems) == ["schema_version", "severity_threshold"]


def test_tier3_has_no_gate_so_gate_fields_are_refused() -> None:
    problems = parse_result(result(gate_mode="blocking", fail_on="high", gate_job="gate"))
    assert isinstance(problems, list)
    assert sorted(p.split(":")[0] for p in problems) == ["fail_on", "gate_job", "gate_mode"]


def _parsed(**changes: Any) -> LocalResult:
    parsed = parse_result(result(**changes))
    assert isinstance(parsed, LocalResult)
    return parsed


def test_u_t3_val_09_labels_must_be_the_briefs_and_given_once() -> None:
    parsed = _parsed(
        rechecks=[
            {"id": "O1", "status": "fixed", "reason": "r"},
            {"id": "O3", "status": "fixed", "reason": "r"},
            {"id": "O1", "status": "obsolete", "reason": "r"},
        ],
        judgments=[{"id": "O2", "verdict": "valid", "reason": "r"}],
    )
    assert label_problems(parsed, {"O1": "a", "O2": "b"}, {"R1": "c"}) == [
        "rechecks.1.id: not a label of the brief (it has: O1, O2)",
        "rechecks.2.id: O1 is given more than once",
        "judgments.0.id: not a label of the brief (it has: R1)",
    ]


def test_u_t3_val_10_a_missing_recheck_is_no_problem() -> None:
    assert label_problems(_parsed(), {"O1": "a", "O2": "b"}, {"R1": "c"}) == []


def test_labels_sort_by_number() -> None:
    parsed = _parsed(rechecks=[{"id": "O99", "status": "fixed", "reason": "r"}])
    labels = {f"O{n}": "x" for n in (1, 2, 10)}
    assert label_problems(parsed, labels, {}) == [
        "rechecks.0.id: not a label of the brief (it has: O1, O2, O10)"
    ]


def test_u_t3_val_12_every_problem_at_once_and_none_quotes_what_was_sent() -> None:
    problems = parse_result(
        result(
            FINDING | {"severity": "SECRETVALUE"},
            FINDING | {"file": "../SECRETVALUE"},
            severity_threshold="SECRETVALUE",
        )
    )
    assert isinstance(problems, list) and len(problems) == 3
    assert all("SECRETVALUE" not in p for p in problems)


def test_unknown_fields_are_refused() -> None:
    problems = parse_result(result(FINDING | {"id": "F-1"}, extra=True))
    assert isinstance(problems, list) and sorted(p.split(":")[0] for p in problems) == [
        "extra",
        "findings.0.id",
    ]


def test_a_result_that_is_not_an_object() -> None:
    assert parse_result([1, 2]) == ["result: Input should be a valid dictionary or instance of LocalResult"]


def test_u_t3_val_14_no_limit_on_the_number_of_findings() -> None:
    many = [FINDING | {"evidence": f"x = {n}"} for n in range(500)]
    parsed = parse_result(result(*many))
    assert isinstance(parsed, LocalResult) and len(parsed.findings) == 500


# ── whether a finding is about a secret: the agent's decision (user decision 2026-12-25) ──


def test_u_t3_val_15_every_finding_says_whether_it_is_about_a_secret() -> None:
    """The agent decides by reasoning, in any language; the service keeps no word lists or credential
    patterns, so it cannot guess: a finding without ``secret`` is refused."""
    problems = parse_result(result({k: v for k, v in FINDING.items() if k != "secret"}))
    assert isinstance(problems, list) and [p.split(":")[0] for p in problems] == ["findings.0.secret"]


@pytest.mark.parametrize("text", ["password = os.environ['DB_PASSWORD']", "Пароль хранится в коде"])
def test_u_t3_val_15_no_text_is_refused_for_its_words_or_shape(text: str) -> None:
    """A text that names a password, in any language, decides nothing: the agent's ``secret`` does."""
    assert isinstance(parse_result(result(FINDING | {"title": text, "evidence": text})), LocalResult)


def test_u_t3_val_16_the_schema_tells_the_agent_what_secret_does() -> None:
    schema = result_schema()
    flag = schema["$defs"]["LocalFinding"]["properties"]["secret"]  # type: ignore[index]
    assert flag["type"] == "boolean" and "none of this finding's text" in flag["description"]
    assert "secret" in schema["$defs"]["LocalFinding"]["required"]  # type: ignore[index]
