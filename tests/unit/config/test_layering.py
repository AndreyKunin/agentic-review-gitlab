"""U-configuration, merging (design §4.6): defaults → project file → MR overrides; later layers win."""

from typing import Any

import pytest
from hypothesis import given
from hypothesis import strategies as st

from ai_review.adapters.config.layering import SKIP_LABEL, EffectiveConfig, MrOverrides, effective_config
from ai_review.adapters.config.loader import ConfigInvalid
from ai_review.adapters.config.schema import DefaultsFile, ProjectFile, validate_defaults, validate_project
from tests.unit.config.helpers import changed, complete_defaults, defaults_data, to_doc

DEFAULTS = validate_defaults(complete_defaults())


def _project(data: dict[str, Any]) -> ProjectFile:
    return validate_project(to_doc({"version": 1, **data}, "ai-review-rules.yaml"))


def _effective(
    project: dict[str, Any] | None = None, overrides: MrOverrides | None = None
) -> EffectiveConfig:
    return effective_config(DEFAULTS, _project(project) if project is not None else None, overrides)


# ── no project file ──────────────────────────────────────────────────────────


def test_without_a_project_file_the_defaults_apply() -> None:
    config = _effective()
    assert config.triggers == DEFAULTS.triggers
    assert config.review == DEFAULTS.review
    assert config.gate == DEFAULTS.gate
    assert config.ignore == DEFAULTS.ignore
    assert config.components == ()
    assert config.instructions is None
    assert config.external_processing == "allowed"
    assert (config.skip, config.full) == (False, False)


@pytest.mark.parametrize("enabled_by_default", [True, False])
def test_without_a_project_file_enabled_follows_the_installation(enabled_by_default: bool) -> None:
    defaults = validate_defaults(
        to_doc(changed(defaults_data(), ("projects", "enabled_by_default"), enabled_by_default))
    )
    assert effective_config(defaults, None).enabled is enabled_by_default


# ── project overrides ────────────────────────────────────────────────────────


def test_a_project_overrides_single_settings_and_keeps_the_rest() -> None:
    config = _effective({"gate": {"mode": "advisory"}})
    assert config.gate.mode == "advisory"
    assert config.gate.fail_on == DEFAULTS.gate.fail_on


def test_nested_investigations_override_keeps_the_other_values() -> None:
    config = _effective({"review": {"investigations": {"parallel": 2}}})
    assert config.review.investigations.parallel == 2
    assert config.review.investigations.max_per_review == DEFAULTS.review.investigations.max_per_review
    assert config.review.severity_threshold == DEFAULTS.review.severity_threshold


def test_project_ignore_replaces_the_installation_list() -> None:
    # decision Q30
    assert _effective({"ignore": ["docs/**"]}).ignore == ("docs/**",)


def test_project_focus_replaces_the_installation_list() -> None:
    assert _effective({"review": {"focus": ["security"]}}).review.focus == ("security",)


def test_components_and_instructions_come_from_the_project() -> None:
    config = _effective(
        {
            "components": [{"name": "web", "paths": ["web/**"]}],
            "instructions": "## Must flag\n- SQL concatenation.",
        }
    )
    assert [c.name for c in config.components] == ["web"]
    assert config.instructions == "## Must flag\n- SQL concatenation."


def test_operator_settings_are_never_changed_by_a_project() -> None:
    config = _effective({"review": {"severity_threshold": "low"}, "gate": {"fail_on": "high"}})
    assert config.model == DEFAULTS.model
    assert config.budget == DEFAULTS.budget
    assert config.network == DEFAULTS.network


@pytest.mark.parametrize(
    ("enabled_by_default", "project", "enabled", "reviewable"),
    [
        (False, {}, False, False),  # opt-in installation, project silent
        (False, {"enabled": True}, True, True),
        (True, {}, True, True),  # opt-out installation, project silent
        (True, {"enabled": False}, False, False),
        (True, {"external_processing": "forbidden"}, True, False),
        (False, {"enabled": True, "external_processing": "forbidden"}, True, False),  # forbidden wins
        (False, {"enabled": True, "external_processing": "allowed"}, True, True),
    ],
)
def test_which_projects_are_reviewed(
    enabled_by_default: bool, project: dict[str, Any], enabled: bool, reviewable: bool
) -> None:
    # design §3.5, "Which projects are reviewed"
    defaults = validate_defaults(
        to_doc(changed(defaults_data(), ("projects", "enabled_by_default"), enabled_by_default))
    )
    config = effective_config(defaults, _project(project))
    assert (config.enabled, config.reviewable) == (enabled, reviewable)


# ── MR overrides ─────────────────────────────────────────────────────────────


def test_skip_label() -> None:
    assert SKIP_LABEL == "ai-review::skip"
    assert MrOverrides.from_mr(["bug", "ai-review::skip"]) == MrOverrides(skip=True, full=False)
    assert MrOverrides.from_mr(["bug"]).skip is False
    assert MrOverrides.from_mr(["AI-Review::Skip"]).skip is False  # exact label only


def test_full_review_request() -> None:
    assert MrOverrides.from_mr([], full=True) == MrOverrides(skip=False, full=True)


def test_overrides_reach_the_effective_config() -> None:
    config = _effective({"gate": {"mode": "advisory"}}, MrOverrides(skip=True, full=True))
    assert (config.skip, config.full) == (True, True)


# ── validation after merging ─────────────────────────────────────────────────


def _vllm_defaults(window: int) -> DefaultsFile:
    data = defaults_data()
    data["model"] = {
        **data["model"],
        "adapter": "openai_compatible",
        "connection": {
            "base_url_env": "VLLM_BASE_URL",
            "capabilities": {"tool_calling": True, "context_window_tokens": window},
        },
    }
    data["network"]["allowed_hosts"] = ["vllm.internal"]
    return validate_defaults(to_doc(data))


def test_project_diff_tokens_beyond_half_the_window_are_reported_in_the_project_file() -> None:
    project_doc = to_doc({"version": 1, "review": {"max_review_diff_tokens": 20000}}, "ai-review-rules.yaml")
    with pytest.raises(ConfigInvalid) as caught:
        effective_config(_vllm_defaults(32768), validate_project(project_doc), project_doc=project_doc)
    (error,) = caught.value.errors
    assert (error.source, error.field) == ("ai-review-rules.yaml", "review.max_review_diff_tokens")
    assert error.line == project_doc.line_of(("review", "max_review_diff_tokens"))


def test_project_diff_tokens_within_the_window_are_accepted() -> None:
    project = _project({"review": {"max_review_diff_tokens": 16384}})
    assert effective_config(_vllm_defaults(32768), project).review.max_review_diff_tokens == 16384


# ── property: the later layer wins, setting by setting ───────────────────────

_CHOICES: dict[tuple[str, str], list[Any]] = {
    ("triggers", "pipeline"): ["until_clear", "every_push", "off"],
    ("triggers", "review_drafts"): [True, False],
    ("triggers", "forks"): ["on_request", "auto", "off"],
    ("review", "severity_threshold"): ["critical", "high", "medium", "low"],
    ("review", "max_inline_comments"): [0, 1, 15, 100],
    ("gate", "mode"): ["blocking", "advisory"],
    ("gate", "fail_on"): ["critical", "high", "medium"],
}


@st.composite
def _overrides(draw: st.DrawFn) -> dict[tuple[str, str], Any]:
    chosen = draw(st.sets(st.sampled_from(sorted(_CHOICES))))
    return {key: draw(st.sampled_from(_CHOICES[key])) for key in chosen}


@given(_overrides())
def test_each_setting_comes_from_the_project_if_set_else_from_the_defaults(
    overrides: dict[tuple[str, str], Any],
) -> None:
    project: dict[str, Any] = {}
    for (section, key), value in overrides.items():
        project.setdefault(section, {})[key] = value
    config = _effective(project)
    for section, key in _CHOICES:
        expected = overrides.get((section, key), getattr(getattr(DEFAULTS, section), key))
        assert getattr(getattr(config, section), key) == expected
