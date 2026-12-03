"""The engine's view of the settings (ports/config.py), built from the merged configuration."""

from ai_review.adapters.config.layering import MrOverrides, effective_config, review_config
from ai_review.adapters.config.loader import builtin_defaults
from ai_review.adapters.config.schema import validate_defaults, validate_project
from ai_review.domain.findings import Severity
from ai_review.ports.config import ComponentSpec, InvestigationLimits, VerifyLimits
from tests.unit.config.helpers import changed, defaults_data, to_doc

DEFAULTS = validate_defaults(builtin_defaults())


def test_built_in_defaults() -> None:
    config = review_config(effective_config(DEFAULTS, None))
    assert (config.model, config.verifier_model, config.max_concurrency) == (
        "claude-sonnet-5-5",
        "claude-sonnet-5-5",
        4,
    )
    assert (config.severity_threshold, config.focus) == (
        Severity.HIGH,
        ("security", "correctness", "api-compatibility"),
    )
    assert (config.max_turns, config.max_file_diff_lines, config.max_review_diff_tokens) == (12, 1_500, None)
    assert config.investigations == InvestigationLimits(max_per_review=8, parallel=3, max_turns=8)
    assert config.verify == VerifyLimits(max_items_per_call=10, max_tokens_per_call=20_000)
    assert config.triage_model == "claude-sonnet-5-5"  # not set: the review model
    assert (config.max_expansions, config.ignore) == (5, ("**/*.lock", "**/generated/**"))
    assert (config.max_input_tokens, config.max_output_tokens, config.timeout_min) == (300_000, 30_000, 30)
    assert (config.components, config.instructions, config.full) == ((), None, False)


def test_project_choices_and_overrides_reach_the_engine() -> None:
    project = validate_project(
        to_doc(
            {
                "version": 1,
                "review": {"severity_threshold": "medium", "max_review_diff_tokens": 8000},
                "components": [
                    {"name": "api", "paths": ["api/**"], "depends_on": ["libs"]},
                    {"name": "libs", "paths": ["libs/**"]},
                ],
                "instructions": "Flag raw SQL.",
                "ignore": ["docs/**"],
            }
        )
    )
    config = review_config(effective_config(DEFAULTS, project, MrOverrides(full=True)))
    assert config.severity_threshold is Severity.MEDIUM and config.max_review_diff_tokens == 8000
    assert config.components == (
        ComponentSpec("api", ("api/**",), ("libs",)),
        ComponentSpec("libs", ("libs/**",), ()),
    )
    assert (config.instructions, config.ignore, config.full) == ("Flag raw SQL.", ("docs/**",), True)


def test_a_question_uses_the_reviews_model_and_rules_with_its_own_limits() -> None:
    from ai_review.adapters.config.layering import question_config

    project = validate_project(
        to_doc(
            {
                "version": 1,
                "review": {"investigations": {"max_turns": 3}, "scope": {"max_expansions": 2}},
                "components": [{"name": "api", "paths": ["api/**"]}],
                "instructions": "Flag raw SQL.",
                "ignore": ["docs/**"],
            }
        )
    )
    config = question_config(effective_config(DEFAULTS, project))
    assert config.model == "claude-sonnet-5-5"
    assert (config.max_input_tokens, config.max_output_tokens, config.timeout_min) == (200_000, 10_000, 5)
    assert (config.max_turns, config.max_expansions) == (3, 2)  # a question is answered like a child agent
    limits = (config.max_question_chars, config.max_answer_chars, config.max_conversation_chars)
    assert (*limits, config.max_note_chars) == (2000, 8000, 60_000, 4000)  # the built-in review.questions
    assert config.components == (ComponentSpec("api", ("api/**",), ()),)
    assert (config.instructions, config.ignore) == ("Flag raw SQL.", ("docs/**",))


def test_a_triage_model_reaches_the_engine() -> None:
    data = changed(defaults_data(), ("model", "triage_model"), "claude-haiku-5-5")
    defaults = validate_defaults(to_doc(data))
    assert review_config(effective_config(defaults, None)).triage_model == "claude-haiku-5-5"
