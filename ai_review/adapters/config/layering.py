"""Merges the three configuration layers (design §4.6): defaults.yaml → ai-review-rules.yaml → MR overrides.

Later layers win. A project overrides single settings inside ``triggers``, ``review`` (including the engine
settings, decision Q29) and ``gate``; its ``ignore`` list replaces the installation's (decision Q30);
``enabled`` falls back to ``projects.enabled_by_default``. The MR override (``/ai-review full``) changes no
setting — it is carried along for the review kind. The ``ai-review::skip`` label is a condition of the CI jobs
(``ci_jobs.yml``): a skipped MR has no AI review job at all.
"""

from dataclasses import dataclass
from typing import Any

from pydantic import Field, StrictBool, ValidationError

from ai_review.adapters.config.loader import ConfigInvalid, LoadedYaml, parse_text
from ai_review.adapters.config.schema import (
    BudgetSettings,
    Component,
    ConcurrencySettings,
    DefaultsFile,
    ExternalProcessing,
    GateSettings,
    LocalDefaultsFile,
    ModelSettings,
    NetworkSettings,
    PathPattern,
    ProjectFile,
    RetentionSettings,
    ReviewProcessSettings,
    ReviewSettings,
    TriggerSettings,
    _Model,
    convert_errors,
    diff_token_errors,
    validate_project,
)
from ai_review.domain.findings import Severity
from ai_review.ports.config import (
    ComponentSpec,
    GateConfig,
    InvestigationLimits,
    LocalReviewDefaults,
    ModelChoice,
    MrSettings,
    QuestionConfig,
    ReviewConfig,
    SettingsInvalid,
    VerifyLimits,
)
from ai_review.ports.gitlab import GitLabPort, MrSnapshot


@dataclass(frozen=True)
class MrOverrides:
    """The MR-level layer (design §4.6)."""

    full: bool = False  # /ai-review full: review the whole MR again


class EffectiveConfig(_Model):
    """The settings one review uses: installation settings plus the project's choices plus MR overrides."""

    model: ModelSettings = Field(description="The installation's adapter and model.")
    network: NetworkSettings = Field(description="Outbound network settings.")
    budget: BudgetSettings = Field(description="Token and time budgets.")
    concurrency: ConcurrencySettings = Field(description="How many jobs run at the same time.")
    review_process: ReviewProcessSettings = Field(description="Limits of each review process.")
    retention: RetentionSettings = Field(description="How long the service keeps data.")
    triggers: TriggerSettings = Field(description="MRs from forks, after the project's overrides.")
    review: ReviewSettings = Field(description="How the review is done, after the project's overrides.")
    gate: GateSettings = Field(description="When the pipeline is blocked, after the project's overrides.")
    ignore: tuple[PathPattern, ...] = Field(description="Path patterns not reviewed.")
    components: tuple[Component, ...] = Field(description="The project's component map; empty when none.")
    instructions: str | None = Field(description="The project's team rules, if any.")
    enabled: StrictBool = Field(description="The project's switch, or projects.enabled_by_default.")
    external_processing: ExternalProcessing = Field(description="Whether the code may leave the company.")
    full: StrictBool = Field(description="A full review of the whole MR was asked for.")

    @property
    def reviewable(self) -> bool:
        """Whether the project may be reviewed at all (design §3.5): enabled, external processing allowed."""
        return self.enabled and self.external_processing == "allowed"


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    merged = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _deep_merge(merged[key], value)
        else:
            merged[key] = value
    return merged


def effective_config(
    defaults: DefaultsFile,
    project: ProjectFile | None,
    overrides: MrOverrides | None = None,
    *,
    project_doc: LoadedYaml | None = None,
) -> EffectiveConfig:
    """Merge the layers and validate the result. Raises ConfigInvalid, naming the project file's line."""
    overrides = overrides or MrOverrides()
    base = defaults.model_dump()
    chosen = project.model_dump(exclude_unset=True, exclude_none=True) if project is not None else {}
    merged: dict[str, Any] = {
        key: base[key]
        for key in ("model", "network", "budget", "concurrency", "review_process", "retention", "ignore")
    }
    for section in ("triggers", "review", "gate"):
        merged[section] = _deep_merge(base[section], chosen.get(section, {}))
    if "ignore" in chosen:
        merged["ignore"] = chosen["ignore"]
    merged["components"] = chosen.get("components", ())
    merged["instructions"] = chosen.get("instructions")
    merged["enabled"] = chosen.get("enabled", defaults.projects.enabled_by_default)
    merged["external_processing"] = chosen.get("external_processing", "allowed")
    merged["full"] = overrides.full

    doc = project_doc or LoadedYaml(source="ai-review-rules.yaml", data={}, lines={})
    try:
        effective = EffectiveConfig.model_validate(merged)
    except ValidationError as error:  # pragma: no cover - both layers were validated; kept as a safety net
        raise ConfigInvalid(convert_errors(error, doc, project_file=True)) from None
    errors = diff_token_errors(effective.review, effective.model, doc)
    if errors:
        raise ConfigInvalid(errors)
    return effective


def review_config(effective: EffectiveConfig) -> ReviewConfig:
    """What the review engine reads (ports/config.py), taken from the merged settings."""
    review = effective.review
    diff_tokens = None if review.max_review_diff_tokens == "auto" else int(review.max_review_diff_tokens)
    investigations = review.investigations
    return ReviewConfig(
        model=effective.model.model,
        verifier_model=effective.model.verifier_model,
        triage_model=effective.model.triage_model or effective.model.model,
        max_concurrency=effective.model.max_concurrency_per_review,
        severity_threshold=Severity(review.severity_threshold),
        focus=tuple(review.focus),
        max_turns=review.max_turns,
        max_file_diff_lines=review.max_file_diff_lines,
        max_review_diff_tokens=diff_tokens,
        investigations=InvestigationLimits(
            investigations.max_per_review, investigations.parallel, investigations.max_turns
        ),
        verify=VerifyLimits(review.verify.max_items_per_call, review.verify.max_tokens_per_call),
        max_expansions=review.scope.max_expansions,
        ignore=tuple(effective.ignore),
        components=tuple(
            ComponentSpec(name=c.name, paths=tuple(c.paths), depends_on=tuple(c.depends_on))
            for c in effective.components
        ),
        instructions=effective.instructions,
        max_input_tokens=effective.budget.per_review.max_input_tokens,
        max_output_tokens=effective.budget.per_review.max_output_tokens,
        timeout_min=effective.budget.per_review.timeout_min,
        full=effective.full,
    )


def question_config(effective: EffectiveConfig) -> QuestionConfig:
    """What answering a question reads (ports/config.py): the review's model and rules, its own limits."""
    budget = effective.budget.per_question
    limits = effective.review.questions
    return QuestionConfig(
        model=effective.model.model,
        max_input_tokens=budget.max_input_tokens,
        max_output_tokens=budget.max_output_tokens,
        timeout_min=budget.timeout_min,
        max_turns=effective.review.investigations.max_turns,
        max_expansions=effective.review.scope.max_expansions,
        ignore=tuple(effective.ignore),
        components=tuple(
            ComponentSpec(name=c.name, paths=tuple(c.paths), depends_on=tuple(c.depends_on))
            for c in effective.components
        ),
        instructions=effective.instructions,
        max_question_chars=limits.max_question_chars,
        max_answer_chars=limits.max_answer_chars,
        max_conversation_chars=limits.max_conversation_chars,
        max_note_chars=limits.max_note_chars,
    )


def gate_config(effective: EffectiveConfig) -> GateConfig:
    """What the gate check reads (ports/config.py), taken from the merged settings."""
    return GateConfig(
        enabled=effective.enabled,
        external_processing_allowed=effective.external_processing == "allowed",
        forks=effective.triggers.forks,
        mode=effective.gate.mode,
        fail_on=Severity(effective.gate.fail_on),
        severity_threshold=Severity(effective.review.severity_threshold),
        max_inline_comments=effective.review.max_inline_comments,
        focus=tuple(effective.review.focus),
    )


async def read_project_file(gitlab: GitLabPort, mr: MrSnapshot, name: str) -> tuple[ProjectFile | None, Any]:
    """The project file on the MR's **target** branch (an MR cannot change its own review, F-PROJ-05);
    ``(None, None)`` when there is none. Raises ``ConfigInvalid``."""
    raw = await gitlab.read_repository_file(mr.target_project_id, name, mr.target_branch)
    if raw is None:
        return None, None
    doc = parse_text(raw, name)
    return validate_project(doc), doc


class GitLabMrSettings:
    """``MrSettingsProvider`` (ports/config.py) for the Tier 2 service: the active defaults, the project file
    read from GitLab."""

    def __init__(
        self, defaults: DefaultsFile, gitlab: GitLabPort, *, project_file_name: str, config_revision: int
    ) -> None:
        self.defaults = defaults
        self.gitlab = gitlab
        self.project_file_name = project_file_name
        self.config_revision = config_revision

    async def for_mr(self, mr: MrSnapshot, *, full: bool = False) -> MrSettings:
        try:
            project_file, doc = await read_project_file(self.gitlab, mr, self.project_file_name)
        except ConfigInvalid as error:
            raise SettingsInvalid(str(error.errors[0])) from error
        effective = effective_config(self.defaults, project_file, MrOverrides(full=full), project_doc=doc)
        return MrSettings(
            review=review_config(effective),
            gate=gate_config(effective),
            model=ModelChoice(adapter=self.defaults.model.adapter, model=self.defaults.model.model),
            config_revision=self.config_revision,
            question=question_config(effective),
        )


def local_review_defaults(defaults: LocalDefaultsFile) -> LocalReviewDefaults:
    """Tier 3 (design §4.10): the installation's defaults a brief carries — from defaults.yaml only; the
    developer's agent applies the project file over them in its own checkout."""
    return LocalReviewDefaults(
        enabled_by_default=defaults.projects.enabled_by_default,
        ignore=tuple(defaults.ignore),
        focus=tuple(defaults.review.focus),
        severity_threshold=Severity(defaults.review.severity_threshold),
    )
