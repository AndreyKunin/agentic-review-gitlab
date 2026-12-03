"""Turns open findings into a verdict (design §4.3) and the gate check's outcome (design §3.5).

A blocking finding is open, at or above ``gate.fail_on``, and — having a thread — not resolved by a person
(the thread lifecycle has already turned such findings into *accepted*). With ``gate.mode: blocking`` one
blocking finding blocks the pipeline; a partial review that found one blocks too (the finding is real). A
partial review without one is an error: the gate state does not change and the next pipeline tries again.
An advisory review (a fork MR, design §3.5) and an on-demand review never block and never change the gate.
"""

from collections.abc import Mapping
from dataclasses import dataclass

from ai_review.domain.findings import FindingState
from ai_review.domain.fingerprints import FindingId
from ai_review.domain.review_state import GateOutcome, GateState, ReviewState, TrackedFinding
from ai_review.domain.verdict import Verdict
from ai_review.ports.config import GateConfig


@dataclass(frozen=True)
class GateVerdict:
    verdict: Verdict
    outcome: GateOutcome
    gate: GateState  # the gate state to save
    gate_sha: str | None
    blocking: int  # open blocking findings
    open_above_threshold: int


def blocking_findings(findings: Mapping[FindingId, TrackedFinding], config: GateConfig) -> list[FindingId]:
    return sorted(
        i
        for i, f in findings.items()
        if f.state is FindingState.OPEN and f.severity.at_or_above(config.fail_on)
    )


def decide(
    *,
    findings: Mapping[FindingId, TrackedFinding],
    config: GateConfig,
    previous: ReviewState | None,
    head_sha: str,
    partial: bool,
    changes_gate: bool,
) -> GateVerdict:
    """The verdict of a finished (or partial) review; ``changes_gate`` is false for advisory and on-demand
    reviews."""
    blocking = blocking_findings(findings, config)
    above = sum(
        1
        for f in findings.values()
        if f.state is FindingState.OPEN and f.severity.at_or_above(config.severity_threshold)
    )
    unchanged_gate = previous.gate if previous is not None else GateState.NONE
    unchanged_sha = previous.gate_sha if previous is not None else None
    if blocking and config.blocking and changes_gate:
        return GateVerdict(
            Verdict.BLOCKED, GateOutcome.BLOCK, GateState.BLOCKED, head_sha, len(blocking), above
        )
    if partial:
        return GateVerdict(
            Verdict.PARTIAL, GateOutcome.ERROR, unchanged_gate, unchanged_sha, len(blocking), above
        )
    verdict = Verdict.COMMENTED if above or blocking else Verdict.PASSED
    if not changes_gate:
        return GateVerdict(verdict, GateOutcome.PASS, unchanged_gate, unchanged_sha, len(blocking), above)
    return GateVerdict(verdict, GateOutcome.PASS, GateState.CLEAR, head_sha, len(blocking), above)
