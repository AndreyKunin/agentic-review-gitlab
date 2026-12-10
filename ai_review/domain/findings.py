"""Findings and severities (design §5.6), and the states a finding has in an MR (design §3.6, §4.8)."""

import re
from dataclasses import dataclass
from enum import StrEnum
from typing import Self

from ai_review.domain.fingerprints import FindingId, check_evidence, fingerprint
from ai_review.domain.scope import is_clean_repository_path


class Severity(StrEnum):
    """Ordered by rank, not by spelling: LOW < MEDIUM < HIGH < CRITICAL."""

    CRITICAL = "critical"
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"

    @property
    def rank(self) -> int:
        return _RANK[self]

    def at_or_above(self, other: Severity) -> bool:
        return self.rank >= other.rank

    def _other_rank(self, other: object) -> int:
        if not isinstance(other, Severity):
            # str's own ordering would compare spellings; refuse instead.
            raise TypeError(f"cannot compare Severity with {type(other).__name__}")
        return other.rank

    def __lt__(self, other: object) -> bool:
        return self.rank < self._other_rank(other)

    def __le__(self, other: object) -> bool:
        return self.rank <= self._other_rank(other)

    def __gt__(self, other: object) -> bool:
        return self.rank > self._other_rank(other)

    def __ge__(self, other: object) -> bool:
        return self.rank >= self._other_rank(other)


_RANK = {Severity.LOW: 0, Severity.MEDIUM: 1, Severity.HIGH: 2, Severity.CRITICAL: 3}


class Side(StrEnum):
    """Which side of the diff a line number refers to."""

    NEW = "new"
    OLD = "old"


class FindingState(StrEnum):
    """A finding's state in an MR across reviews (design §3.6)."""

    OPEN = "open"
    FIXED = "fixed"
    ACCEPTED = "accepted"
    OBSOLETE = "obsolete"


class AcceptedHow(StrEnum):
    """How a person accepted a finding (design §3.6): resolving or deleting its thread."""

    RESOLVED = "resolved"
    DELETED = "deleted"


def require_text(value: str | None, name: str, *, optional: bool = False) -> None:
    if value is None and optional:
        return
    if value is None or not value.strip():
        raise ValueError(f"{name} must not be empty")


def require_line(line: int | None) -> None:
    if line is not None and (isinstance(line, bool) or line < 1):
        raise ValueError(f"line must be 1 or more, got {line!r}")


@dataclass(frozen=True, kw_only=True)
class Finding:
    """One problem the reviewer reports (design §5.6). Build it with ``Finding.create``."""

    id: FindingId
    severity: Severity
    category: str
    component: str | None
    file: str
    line: int | None
    side: Side
    title: str
    explanation_md: str
    evidence: str
    suggestion: str | None
    rule_id: str | None

    @property
    def key(self) -> str:
        """What the fingerprint uses besides file and evidence: the rule, or the category."""
        return self.rule_id if self.rule_id is not None else self.category

    def __post_init__(self) -> None:
        require_text(self.category, "category")
        require_text(self.title, "title")
        require_text(self.explanation_md, "explanation_md")
        require_text(self.component, "component", optional=True)
        require_text(self.suggestion, "suggestion", optional=True)
        require_text(self.rule_id, "rule_id", optional=True)
        require_line(self.line)
        if not is_clean_repository_path(self.file):
            raise ValueError(f"file path {self.file!r} is not a clean repository path")
        check_evidence(self.evidence)
        expected = fingerprint(self.file, self.key, self.evidence)
        if self.id != expected:
            raise ValueError(f"finding id {self.id} does not match its content (expected {expected})")

    @classmethod
    def create(
        cls,
        *,
        severity: Severity,
        category: str,
        component: str | None,
        file: str,
        line: int | None,
        side: Side,
        title: str,
        explanation_md: str,
        evidence: str,
        suggestion: str | None,
        rule_id: str | None,
    ) -> Self:
        require_text(category, "category")
        require_text(rule_id, "rule_id", optional=True)
        if not is_clean_repository_path(file):
            raise ValueError(f"file path {file!r} is not a clean repository path")
        check_evidence(evidence)
        key = rule_id if rule_id is not None else category
        return cls(
            id=fingerprint(file, key, evidence),
            severity=severity,
            category=category,
            component=component,
            file=file,
            line=line,
            side=side,
            title=title,
            explanation_md=explanation_md,
            evidence=evidence,
            suggestion=suggestion,
            rule_id=rule_id,
        )


BRIEF_SENTENCES = 3
BRIEF_CHARS = 600
_SENTENCE_END = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9`'\"(*])")


def brief_of(text: str) -> str:
    """At most three sentences of ``text``'s first paragraph, on one line: a finding's brief in the summary
    note (user decision 2026-12-09: 2-3 sentences, not more)."""
    first = text.strip().split("\n\n", 1)[0]
    sentences = _SENTENCE_END.split(" ".join(first.split()))
    brief = " ".join(sentences[:BRIEF_SENTENCES])
    return brief if len(brief) <= BRIEF_CHARS else brief[: BRIEF_CHARS - 1].rstrip() + "…"
