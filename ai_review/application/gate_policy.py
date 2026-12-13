"""Gate-check decision table (design §3.5, §5.3): what an MR pipeline's ai-review job does, before a review.

Checked in this order (design §3.5's flowchart, with the cases it leaves out placed where they cannot change
the flowchart's answers):

1. project not enabled, external processing forbidden, or ``triggers.pipeline: off`` → pass, ``disabled``;
2. the commit is no longer the MR's head → pass, ``superseded`` (the newer pipeline decides);
3. the MR has the ``ai-review::skip`` label → pass, ``skipped``, gate state unchanged;
4. the MR comes from a fork → ``on_request`` / ``off``: pass, ``fork``; ``auto``: an advisory review,
   ``fork``;
5. the MR is a draft and ``review_drafts`` is false → block (pass with ``gate.mode: advisory``), ``draft``;
6. this commit was already gate-checked with a final outcome → that outcome, ``reused`` — unless it was
   blocked and a person has since resolved or deleted a blocking thread, or no open blocking finding is left
   in the state block (``review_orchestrator.blocker_accepted``): then a re-review, which on the same commit
   only rechecks and judges why threads were resolved: a model call only when people replied (F-GATE-05,
   I-RACE-03). A person's reply or resolve the reviewer has not answered yet, in any open finding's thread, is
   a change too (``review_orchestrator.awaiting_answer``, UAT 2026-12-13): the same commit is rechecked —
   the findings' code read again — and the reply judged, whatever the gate;
7. gate state *none* → full review; *blocked*, or ``every_push`` (the default) with new commits → re-review of
   the commits since the last finished review; *clear* with ``until_clear`` → pass, ``not_needed``.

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
    *,
    config: GateConfig,
    state: ReviewState | None,
    head_sha: str,
    pipeline_sha: str,
    draft: bool,
    from_fork: bool,
    blocker_accepted: bool = False,
    replied: bool = False,
) -> GatePlan:
    """What the gate check of ``pipeline_sha`` does (design §3.5)."""
    if not config.external_processing_allowed:
        return GatePlan(GateDecision.DISABLED, GateOutcome.PASS, None, "gate.forbidden")
    if not config.enabled:
        return GatePlan(GateDecision.DISABLED, GateOutcome.PASS, None, "gate.disabled")
    if config.pipeline == "off":
        return GatePlan(GateDecision.DISABLED, GateOutcome.PASS, None, "gate.pipeline_off")
    if pipeline_sha != head_sha:
        return GatePlan(GateDecision.SUPERSEDED, GateOutcome.PASS, None, "gate.superseded")
    if config.skip:
        return GatePlan(GateDecision.SKIPPED, GateOutcome.PASS, None, "gate.skipped")
    if from_fork:
        if config.forks == "auto":
            return GatePlan(GateDecision.FORK, None, "advisory")
        return GatePlan(GateDecision.FORK, GateOutcome.PASS, None, f"gate.fork_{config.forks}")
    if draft and not config.review_drafts:
        outcome = GateOutcome.BLOCK if config.blocking else GateOutcome.PASS
        return GatePlan(GateDecision.DRAFT, outcome, None, "gate.draft")
    gate = state.gate if state is not None else GateState.NONE
    if state is not None and gate is GateState.BLOCKED and state.gate_sha == head_sha and blocker_accepted:
        # a person resolved or deleted a blocking thread since: recheck without new commits, judge the reasons
        return GatePlan(GateDecision.RE_REVIEW, None, "re_review")
    if state is not None and gate is not GateState.NONE and state.gate_sha == head_sha and replied:
        # a person's comment in a finding's thread is a change: recheck those findings, judge the comment
        return GatePlan(GateDecision.RE_REVIEW, None, "re_review")
    if state is not None and gate is not GateState.NONE and state.gate_sha == head_sha:
        outcome = GateOutcome.BLOCK if gate is GateState.BLOCKED and config.blocking else GateOutcome.PASS
        return GatePlan(GateDecision.REUSED, outcome, None, "gate.reused")
    if gate is GateState.NONE:
        return GatePlan(GateDecision.FULL_REVIEW, None, "full")
    if gate is GateState.BLOCKED or config.pipeline == "every_push":
        return GatePlan(GateDecision.RE_REVIEW, None, "re_review")
    return GatePlan(GateDecision.NOT_NEEDED, GateOutcome.PASS, None, "gate.not_needed")


def plan_on_demand(config: GateConfig) -> GatePlan:
    """An on-demand review (manual job, ``/ai-review``): the project switches still apply (F-PROJ-04);
    the skip label and ``triggers.pipeline`` do not — they concern pipelines (design §3.5)."""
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
    draft: bool
    from_fork: bool
    state: (
        ReviewState | None
    )  # the summary note's state block: the gate, its commit, the last reviewed commit
    blocker_accepted: bool  # a person resolved or deleted a blocking thread (review_orchestrator)
    review: NewReview  # the review to create, if one is needed: kind, range and requester are filled in
    replied: bool = False  # a person's reply or resolve awaits the reviewer's answer (review_orchestrator)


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
            draft=facts.draft,
            from_fork=facts.from_fork,
            blocker_accepted=facts.blocker_accepted,
            replied=facts.replied,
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
