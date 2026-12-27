"""Tier 3: the checks of a result that the service can make without the code (design §1.2, §4.12; plan T9).

The service never reads the reviewed code, so it checks only what it can see: the format (allowed values, text
lengths, a clean repository path for every finding), and that the rechecks and judgments name labels from the
brief, each at most once. Whether a finding is about a secret is the agent's decision (``secret``), made by
reasoning: the service keeps no word lists or credential patterns (user decision 2026-12-25). The agent has
checked each finding's file, line and evidence in its checkout
(design §4.11). There is no limit on the number of findings; only the whole request has a size limit
(``http/mcp.py``). Every problem is listed at once, and no problem quotes what was sent.
"""

from collections import Counter
from collections.abc import Collection, Iterable
from typing import Any

from pydantic import ValidationError

from ai_review.application.local_review import LocalResult


def parse_result(data: Any) -> LocalResult | list[str]:
    """The result, or every problem of its format: where it is and what is wrong, never the value. Whether a
    finding is about a secret is the agent's decision (``secret``; design §4.11): the service looks for no
    words or shapes in its texts (user decision 2026-12-25)."""
    try:
        return LocalResult.model_validate(data)
    except ValidationError as error:
        return [
            f"{'.'.join(str(part) for part in problem['loc']) or 'result'}: {problem['msg']}"
            for problem in error.errors(include_input=False, include_url=False)
        ]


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
