"""Review steps (design §4.3) and failure kinds (design §6.1).

A Failure says what went wrong and where; the text people see is built from it by the message
catalogue (design §6, plan step 10), so nothing here is user-facing prose.
"""

from dataclasses import dataclass
from enum import StrEnum


class ReviewStep(StrEnum):
    """The steps of a review, in order (design §4.3; ``review_steps.step`` in design §4.8)."""

    PREPARE = "prepare"
    SCOPE = "scope"
    PLAN = "plan"
    BATCH_REVIEW = "batch_review"
    CROSS_COMPONENT = "cross_component"
    VERIFY = "verify"
    SUMMARISE = "summarise"
    PUBLISH = "publish"
    # the redesigned engine (design §4.3; plan R1-R6); the previous engine's steps above go in plan R6
    FILTER = "filter"
    TRIAGE = "triage"
    CONTEXT = "context"
    REVIEW = "review"
    INVESTIGATE = "investigate"

    @property
    def number(self) -> int:
        """The position in this list (the previous engine: 0-7 as it numbered its steps)."""
        return list(ReviewStep).index(self)


class FailureKind(StrEnum):
    """One kind per row of the failure catalogue (design §6.1)."""

    SERVICE_UNREACHABLE = "service_unreachable"  # Tier 2 client cannot reach the service
    PROVIDER_UNAVAILABLE = "provider_unavailable"  # model provider down / overloaded after retries
    RATE_LIMITED = "rate_limited"  # rate limited longer than the retry window
    QUOTA_EXHAUSTED = "quota_exhausted"  # vendor quota or spend limit reached
    MISCONFIGURED = "misconfigured"  # credentials invalid / model not enabled
    REVIEW_LIMIT = "review_limit"  # per-review token or time limit — the review is partial
    DAILY_BUDGET = "daily_budget"  # Tier 2 daily token budget used up
    INTERNAL = "internal"  # a bug
    INVALID_PROJECT_FILE = "invalid_project_file"  # ai-review-rules.yaml does not validate
    GITLAB_UNAVAILABLE = "gitlab_unavailable"  # GitLab API failing while publishing
    PROCESS_CRASHED = "process_crashed"  # Tier 2 review process died
    MEMORY_LIMIT = "memory_limit"  # Tier 2 review process exceeded max_memory_mb
    WORKSPACE_LIMIT = "workspace_limit"  # workspace exceeded max_workspace_mb
    STILL_RUNNING = "still_running"  # gate job's time limit ended before the outcome (Tier 2)
    INVALID_MODEL_OUTPUT = "invalid_model_output"  # no valid submit: schema, no submit, cut off, refused
    ANALYSER_REPORTS_UNAVAILABLE = (
        "analyser_reports_unavailable"  # the pipeline's secret report cannot be read
    )

    @property
    def partial(self) -> bool:
        """Whether findings confirmed so far are published (verdict ``partial``) rather than an error."""
        return self is FailureKind.REVIEW_LIMIT


@dataclass(frozen=True, kw_only=True)
class BatchRef:
    """'batch 6 of 10'."""

    number: int
    total: int

    def __post_init__(self) -> None:
        if not 1 <= self.number <= self.total:
            raise ValueError(f"batch {self.number} of {self.total} is not a valid batch reference")


@dataclass(frozen=True, kw_only=True)
class Failure:
    """What went wrong and where. ``detail`` comes from our own code, never from secrets or prompts."""

    kind: FailureKind
    step: ReviewStep | None = None
    batch: BatchRef | None = None
    provider: str | None = None
    detail: str | None = None

    def __post_init__(self) -> None:
        if self.batch is not None and self.step is not ReviewStep.BATCH_REVIEW:
            raise ValueError("a batch reference belongs to the batch_review step")
        for name in ("provider", "detail"):
            value = getattr(self, name)
            if value is not None and not value.strip():
                raise ValueError(f"{name} must not be empty when given")
