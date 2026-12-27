"""ConfigProvider interface (design §4.5): the settings the review engine reads, as plain data.

The configuration module (an adapter) validates and merges the files; the engine sees only ``ReviewConfig``,
so the application layer never depends on the configuration adapter.
"""

from dataclasses import dataclass
from typing import Protocol

from ai_review.domain.findings import Severity
from ai_review.ports.gitlab import MrSnapshot


@dataclass(frozen=True)
class ComponentSpec:
    name: str
    paths: tuple[str, ...]
    depends_on: tuple[str, ...] = ()


@dataclass(frozen=True)
class InvestigationLimits:
    max_per_review: int  # review.investigations: child agents (design §4.3)
    parallel: int
    max_turns: int


@dataclass(frozen=True)
class VerifyLimits:
    max_items_per_call: int  # review.verify
    max_tokens_per_call: int


@dataclass(frozen=True, kw_only=True)
class ReviewConfig:
    """What one review uses: installation settings after the project's choices and the MR's overrides."""

    model: str
    verifier_model: str
    triage_model: str  # model.triage_model, or the review model
    max_concurrency: int  # LLM calls of one review at the same time (model.max_concurrency_per_review)
    severity_threshold: Severity
    focus: tuple[str, ...]
    max_turns: int  # review.max_turns: tool rounds of the review agent
    max_file_diff_lines: int  # review.max_file_diff_lines
    max_review_diff_tokens: int | None  # review.max_review_diff_tokens; None: auto (half the context window)
    investigations: InvestigationLimits
    verify: VerifyLimits
    max_expansions: int  # review.scope.max_expansions
    ignore: tuple[str, ...]
    components: tuple[ComponentSpec, ...]
    instructions: str | None
    max_input_tokens: int  # budget.per_review
    max_output_tokens: int
    timeout_min: int
    full: bool  # a full review of the whole MR was asked for


@dataclass(frozen=True, kw_only=True)
class GateConfig:
    """What a gate check decides with (design §3.5): project switches, forks and the gate settings."""

    enabled: bool  # the project's switch, or projects.enabled_by_default
    external_processing_allowed: bool  # external_processing is not "forbidden"
    forks: str  # triggers.forks: on_request | auto | off
    mode: str  # gate.mode: blocking | advisory
    fail_on: Severity  # gate.fail_on
    severity_threshold: Severity  # review.severity_threshold
    max_inline_comments: int | None  # review.max_inline_comments; None: no limit (Tier 3)
    focus: tuple[str, ...]  # review.focus

    @property
    def blocking(self) -> bool:
        return self.mode == "blocking"


@dataclass(frozen=True, kw_only=True)
class QuestionConfig:
    """What answering one ``/ai-review ask`` uses (Tier 2, plan step 15): the review's model and project
    rules, with the question's own limits (``budget.per_question``)."""

    model: str
    max_input_tokens: int  # budget.per_question
    max_output_tokens: int
    timeout_min: int
    max_turns: int  # review.investigations.max_turns: a question is answered like a child agent
    max_expansions: int  # review.scope.max_expansions
    ignore: tuple[str, ...]
    components: tuple[ComponentSpec, ...]
    instructions: str | None
    max_question_chars: int  # review.questions: the project may override them
    max_answer_chars: int
    max_conversation_chars: int
    max_note_chars: int


@dataclass(frozen=True, kw_only=True)
class ModelChoice:
    """The installation's model, recorded with every review (``reviews.adapter``/``model``)."""

    adapter: str
    model: str


@dataclass(frozen=True, kw_only=True)
class MrSettings:
    """The effective settings of one MR: defaults, the target branch's project file, MR overrides (§4.6)."""

    review: ReviewConfig
    gate: GateConfig
    model: ModelChoice
    config_revision: int
    question: QuestionConfig


@dataclass(frozen=True, kw_only=True)
class LocalReviewDefaults:
    """Tier 3 (design §4.10): the installation's defaults a brief carries. The service never reads a project's
    files: the developer's agent reads ``ai-review-rules.yaml`` in its checkout and applies it over these."""

    enabled_by_default: bool  # projects.enabled_by_default
    ignore: tuple[str, ...]
    focus: tuple[str, ...]
    severity_threshold: Severity


class SettingsInvalid(Exception):
    """The MR's project file does not validate; ``detail`` names the file, line and setting (design §6.1)."""

    def __init__(self, detail: str) -> None:
        super().__init__(detail)
        self.detail = detail


class MrSettingsProvider(Protocol):
    """Tier 2: the settings of an MR at the moment of a gate check or an on-demand review."""

    async def for_mr(self, mr: MrSnapshot, *, full: bool = False) -> MrSettings:
        """Raises ``SettingsInvalid`` for an invalid project file, ``GitLabError`` when it cannot be read."""
        ...
