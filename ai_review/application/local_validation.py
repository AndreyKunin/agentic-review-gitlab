"""Tier 3: the checks of a result that the service can make without the code (tier-3 §1, §4.9; plan T9).

The service never reads the reviewed code, so it checks only what it can see: the format (allowed values, text
lengths, a clean repository path for every finding), and that the rechecks and judgments name labels from the
brief, each at most once, and that no finding outside the category secret quotes a known credential shape
(``domain/credentials.py``). The agent has checked each finding's file, line and evidence in its checkout
(tier-3 §4.7). There is no limit on the number of findings; only the whole request has a size limit
(``http/mcp.py``). Every problem is listed at once, and no problem quotes what was sent.
"""

from collections import Counter
from collections.abc import Collection, Iterable
from typing import Any

from pydantic import ValidationError

from ai_review.application.local_review import LocalResult
from ai_review.application.steps.model import CandidateSubmission
from ai_review.domain.credentials import credential_kinds, names_a_secret


def parse_result(data: Any) -> LocalResult | list[str]:
    """The result, or every problem of its format: where it is and what is wrong, never the value. A finding
    that is not reported as a secret but whose text holds a known credential shape is a problem too: it would
    be posted unmasked (tier-3 §4.7; the review of the Tier 3 MR, 2026-12-25)."""
    try:
        result = LocalResult.model_validate(data)
    except ValidationError as error:
        return [
            f"{'.'.join(str(part) for part in problem['loc']) or 'result'}: {problem['msg']}"
            for problem in error.errors(include_input=False, include_url=False)
        ]
    problems = [
        f"findings.{n}: its text holds what looks like {kind}. Report a secret with the category secret, "
        "or leave the value out of the text"
        for n, finding in enumerate(result.findings)
        if not names_a_secret(finding.category)
        for kind in credential_kinds(_texts(finding))
    ]
    reasons = (
        ("rechecks", [r.reason for r in result.rechecks]),
        ("judgments", [j.reason for j in result.judgments]),
    )
    for where, texts in reasons:
        problems += [
            f"{where}.{n}.reason: it holds what looks like {kind}. Leave the value out of the reason"
            for n, text in enumerate(texts)
            for kind in credential_kinds(text)
        ]
    return problems or result


def _texts(finding: CandidateSubmission) -> str:
    parts = (finding.title, finding.explanation_md, finding.brief, finding.evidence, finding.suggestion,
             finding.rule_id, finding.component)  # fmt: skip
    return "\n".join(part for part in parts if part)


def label_problems(
    result: LocalResult, open_labels: Collection[str], thread_labels: Collection[str]
) -> list[str]:
    """Rechecks may name only the brief's open findings (O1, …) and judgments only its threads (R1, …), each
    once. An open finding without a recheck stays open, so none is required."""
    return [
        *_labels("rechecks", (r.id.strip() for r in result.rechecks), open_labels),
        *_labels("judgments", (j.id.strip() for j in result.judgments), thread_labels),
    ]


def _labels(where: str, given: Iterable[str], allowed: Collection[str]) -> list[str]:
    problems = []
    counts: Counter[str] = Counter()
    for n, label in enumerate(given):
        counts[label] += 1
        if label not in allowed:
            known = ", ".join(sorted(allowed, key=_label_order)) or "none"
            problems.append(f"{where}.{n}.id: not a label of the brief (it has: {known})")
        elif counts[label] == 2:
            problems.append(f"{where}.{n}.id: {label} is given more than once")
    return problems


def _label_order(label: str) -> tuple[str, int]:
    return label[:1], int(label[1:]) if label[1:].isdigit() else 0
