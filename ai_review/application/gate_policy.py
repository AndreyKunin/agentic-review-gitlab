"""Gate-check decision table (design §3.5, §5.3): what an MR pipeline's ai-review job does, before a review.

Checked in this order:

1. project not enabled or external processing forbidden → pass, ``disabled``;
2. the commit is no longer the MR's head → pass, ``superseded`` (the newer pipeline reviews the newer code);
3. the MR comes from a fork → ``on_request`` / ``off``: pass, ``fork``; ``auto``: an advisory review,
   ``fork``;
4. otherwise a review, every time: a full review while the gate is *none*, else a re-review — of the commits
   since the last review, or, on a commit already reviewed (a rerun, a Retry), of the last review's range
   again, with every open finding rechecked and the people's new replies judged (user decision 2026-12-13:
   no outcome is reused without the model).

Drafts are reviewed like any MR. The ``ai-review::skip`` label is a condition of the CI jobs
(``ci_jobs.yml``), not a decision here.

``gate_decider`` turns the table into the Tier 2 store's ``GateDecider`` (design §4.8): a pure function the
store runs inside its "create gate check" transaction. In both tiers the MR's gate state is the summary note's
state block (design §4.5) — GitLab keeps it, not the service's database. It must stay pure — no I/O, no
synchronisation, no waiting (``GateDecider`` contract, ports/state.py); this module is checked for that by
``tests/unit/test_gate_decider_purity.py``.
"""

from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Any, Literal

from ai_review.domain.review_state import GateDecision, GateOutcome, GateState, ReviewState
from ai_review.ports.config import GateConfig
from ai_review.ports.state import GateDecided, GateDecider, GateInputs, NewReview, Trigger
from ai_review.ports.state import ReviewKind as StoredKind

type ReviewKind = Literal["full", "re_review", "advisory"]


@dataclass(frozen=True)
class GatePlan:
    decision: GateDecision
    outcome: GateOutcome | None  # set when the check ends without a review
    review: ReviewKind | None  # set when a review runs
    message_id: str | None = None  # the user message for a check that ends at once (user_messages.py)

    @property
    def reviews(self) -> bool:
        return self.review is not None


def plan_gate_check(
    *, config: GateConfig, state: ReviewState | None, head_sha: str, pipeline_sha: str, from_fork: bool
) -> GatePlan:
    """What the gate check of ``pipeline_sha`` does (design §3.5)."""
    if not config.external_processing_allowed:
        return GatePlan(GateDecision.DISABLED, GateOutcome.PASS, None, "gate.forbidden")
    if not config.enabled:
        return GatePlan(GateDecision.DISABLED, GateOutcome.PASS, None, "gate.disabled")
    if pipeline_sha != head_sha:
        return GatePlan(GateDecision.SUPERSEDED, GateOutcome.PASS, None, "gate.superseded")
    if from_fork:
        if config.forks == "auto":
            return GatePlan(GateDecision.FORK, None, "advisory")
        return GatePlan(GateDecision.FORK, GateOutcome.PASS, None, f"gate.fork_{config.forks}")
    if state is None or state.gate is GateState.NONE:
        return GatePlan(GateDecision.FULL_REVIEW, None, "full")
    return GatePlan(GateDecision.RE_REVIEW, None, "re_review")


def plan_on_demand(config: GateConfig) -> GatePlan:
    """An on-demand review (``/ai-review``, Tier 2): the project switches still apply (F-PROJ-04)."""
    if not config.external_processing_allowed:
        return GatePlan(GateDecision.DISABLED, GateOutcome.PASS, None, "gate.forbidden")
    if not config.enabled:
        return GatePlan(GateDecision.DISABLED, GateOutcome.PASS, None, "gate.disabled")
    return GatePlan(GateDecision.RE_REVIEW, None, "re_review")


@dataclass(frozen=True)
class GateFacts:
    """What the gate decision needs from GitLab and the settings, fetched before the store is called."""

    config: GateConfig
    head_sha: str  # the MR's head now
    from_fork: bool
    state: (
        ReviewState | None
    )  # the summary note's state block: the gate, its commit, the last reviewed commit
    review: NewReview  # the review to create, if one is needed: kind, range and requester are filled in


def gate_decider(facts: GateFacts) -> GateDecider:
    """The store's ``GateDecider`` for one MR (design §4.8): the gate, the last reviewed commit and the
    findings all come from the summary note (``facts.state``); the review it starts reads the check's
    pipeline's analyser reports from GitLab when it runs (``analyser_reports``)."""

    def decide(inputs: GateInputs) -> GateDecided:
        state = facts.state
        plan = plan_gate_check(
            config=facts.config,
            state=state,
            head_sha=facts.head_sha,
            pipeline_sha=inputs.check.head_sha,
            from_fork=facts.from_fork,
        )
        if plan.review is None:
            assert plan.outcome is not None
            return GateDecided(decision=plan.decision, outcome=plan.outcome, message_id=plan.message_id)
        reviewed = state.last_reviewed_sha if state is not None else None
        full = plan.review == "full" or reviewed is None
        effective = dict(facts.review.effective_config)
        if full and "review" in effective:
            effective["review"] = {**effective["review"], "full": True}
        return GateDecided(
            decision=plan.decision,
            review=replace(
                facts.review,
                head_sha=inputs.check.head_sha,
                kind=StoredKind.FULL_REVIEW if full else StoredKind.RE_REVIEW,
                range_from_sha=None if full else reviewed,
                trigger=Trigger.GATE_CHECK,
                requested_by=f"gate_check:{inputs.check.id}",
                effective_config=effective,
                pipeline=inputs.check.pipeline,
            ),
        )

    return decide


def failed_decider(failure: Mapping[str, Any], state: ReviewState | None) -> GateDecider:
    """A check that cannot run a review (an invalid project file): outcome error, gate unchanged. The
    decision is what the check would have done — a full review on a gate *none*, else a re-review."""
    none = state is None or state.gate is GateState.NONE
    decision = GateDecision.FULL_REVIEW if none else GateDecision.RE_REVIEW

    def decide(inputs: GateInputs) -> GateDecided:
        return GateDecided(decision=decision, outcome=GateOutcome.ERROR, failure=failure)

    return decide
