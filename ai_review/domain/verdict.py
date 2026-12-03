"""Review verdicts (design §4.3)."""

from enum import StrEnum


class Verdict(StrEnum):
    PASSED = "passed"  # nothing at or above severity_threshold
    COMMENTED = "commented"  # findings posted, none at or above gate.fail_on (or gate.mode = advisory)
    BLOCKED = "blocked"  # gate.mode = blocking and a finding at or above gate.fail_on
    SKIPPED = "skipped"  # draft, skip label, nothing in scope
    PARTIAL = "partial"  # budget or time limit reached — findings so far are published
    ERROR = "error"  # system error — see design §6; never fails the pipeline
