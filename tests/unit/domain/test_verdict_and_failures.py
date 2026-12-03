"""Verdicts (design §4.3), review steps and failure kinds (design §4.8, §6.1)."""

import pytest

from ai_review.domain.failures import BatchRef, Failure, FailureKind, ReviewStep
from ai_review.domain.verdict import Verdict


def test_verdict_values_match_the_design() -> None:
    # design §4.3 and reviews.verdict in design §4.8
    assert {v.value for v in Verdict} == {"passed", "commented", "blocked", "skipped", "partial", "error"}


def test_review_steps_match_the_design_in_order() -> None:
    # review_steps.step in design §4.8 (migration 2 adds the redesigned engine's steps, plan R2/R4)
    assert [s.value for s in ReviewStep] == [
        "prepare",
        "scope",
        "plan",
        "batch_review",
        "cross_component",
        "verify",
        "summarise",
        "publish",
        "filter",
        "triage",
        "context",
        "review",
        "investigate",
    ]
    assert [s.number for s in ReviewStep] == list(range(13))


def test_failure_kinds_cover_the_failure_catalogue() -> None:
    # One kind per row of design §6.1, plus invalid_model_output (test plan F-FAIL-06).
    assert {k.value for k in FailureKind} == {
        "service_unreachable",
        "provider_unavailable",
        "rate_limited",
        "quota_exhausted",
        "misconfigured",
        "review_limit",
        "daily_budget",
        "internal",
        "invalid_project_file",
        "analyser_reports_unavailable",
        "gitlab_unavailable",
        "process_crashed",
        "memory_limit",
        "workspace_limit",
        "still_running",
        "invalid_model_output",
    }


def test_only_the_review_limit_gives_a_partial_review() -> None:
    # design §6.1: per-review token or time limit → findings so far are published, verdict partial
    assert [k for k in FailureKind if k.partial] == [FailureKind.REVIEW_LIMIT]


# ── BatchRef ─────────────────────────────────────────────────────────────────


def test_batch_ref() -> None:
    batch = BatchRef(number=6, total=10)
    assert (batch.number, batch.total) == (6, 10)


@pytest.mark.parametrize(("number", "total"), [(0, 10), (11, 10), (1, 0), (-1, 5)])
def test_invalid_batch_ref(number: int, total: int) -> None:
    with pytest.raises(ValueError, match="batch"):
        BatchRef(number=number, total=total)


# ── Failure ──────────────────────────────────────────────────────────────────


def test_failure_with_step_batch_and_provider() -> None:
    failure = Failure(
        kind=FailureKind.PROVIDER_UNAVAILABLE,
        step=ReviewStep.BATCH_REVIEW,
        batch=BatchRef(number=6, total=10),
        provider="Anthropic",
    )
    assert failure.kind is FailureKind.PROVIDER_UNAVAILABLE
    assert failure.detail is None


def test_failure_needs_only_a_kind() -> None:
    assert Failure(kind=FailureKind.DAILY_BUDGET).step is None


def test_batch_belongs_to_the_batch_review_step() -> None:
    with pytest.raises(ValueError, match="batch"):
        Failure(kind=FailureKind.INTERNAL, step=ReviewStep.VERIFY, batch=BatchRef(number=1, total=2))
    with pytest.raises(ValueError, match="batch"):
        Failure(kind=FailureKind.INTERNAL, batch=BatchRef(number=1, total=2))


@pytest.mark.parametrize("field", ["provider", "detail"])
def test_empty_texts_are_rejected(field: str) -> None:
    with pytest.raises(ValueError, match=field):
        Failure(kind=FailureKind.INTERNAL, **{field: "  "})  # type: ignore[arg-type]
