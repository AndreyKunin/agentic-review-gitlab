"""U-T3-VAL: the checks of a Tier 3 result that need no code (tier-3 §1, §4.9; plan T9)."""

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


# ── a secret under another category (found by the review of the Tier 3 MR, 2026-12-25) ──

# real-looking values, built here so that the repository's own scan finds none of them literally
GITLAB_TOKEN = "glpat-" + "x9Y8z7W6v5U4t3S2r1Q0"
PRIVATE_KEY = "-----BEGIN " + "RSA PRIVATE KEY-----"


@pytest.mark.parametrize(
    ("field", "text", "kind"),
    [
        ("evidence", f'TOKEN = "{GITLAB_TOKEN}"', "a GitLab token"),
        ("title", f"The token {GITLAB_TOKEN} is committed", "a GitLab token"),
        ("suggestion", f"Remove {PRIVATE_KEY} from the file", "a private key"),
    ],
)
def test_u_t3_val_15_a_credential_in_a_finding_of_another_category_is_refused(
    field: str, text: str, kind: str
) -> None:
    """The service cannot know what the agent named the category: a finding that is not reported as a
    secret, and whose text holds a known credential shape, is refused before anything is published."""
    problems = parse_result(result(FINDING | {field: text}))
    assert problems == [
        f"findings.0: its text holds what looks like {kind}. Report a secret with the category secret, "
        "or leave the value out of the text"
    ]
    assert GITLAB_TOKEN not in str(problems)  # the value is never repeated


@pytest.mark.parametrize(
    "category", ["secret", "Secrets", "hardcoded-secret", "leaked credentials", "api-key"]
)
def test_u_t3_val_15_a_credential_in_a_secret_finding_is_accepted_to_be_masked(category: str) -> None:
    assert isinstance(
        parse_result(result(FINDING | {"category": category, "evidence": GITLAB_TOKEN})), LocalResult
    )


def test_u_t3_val_16_the_schema_tells_the_agent_to_use_the_category_secret() -> None:
    schema = result_schema()
    category = schema["$defs"]["CandidateSubmission"]["properties"]["category"]  # type: ignore[index]
    assert "secret" in category["description"] and "none of its text" in category["description"]


@pytest.mark.parametrize("where", ["rechecks", "judgments"])
def test_u_t3_val_15_a_credential_in_a_reason_is_refused(where: str) -> None:
    item = (
        {"id": "O1", "status": "still_present", "reason": f"It still holds {GITLAB_TOKEN}."}
        if where == "rechecks"
        else {"id": "R1", "verdict": "invalid", "reason": f"{GITLAB_TOKEN} is used in production."}
    )
    problems = parse_result(result(**{where: [item]}))
    assert problems == [
        f"{where}.0.reason: it holds what looks like a GitLab token. Leave the value out of the reason"
    ]
