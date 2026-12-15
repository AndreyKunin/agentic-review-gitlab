"""Tier 1's settings from CI/CD variables (ai_review/adapters/config/variables.py): every adapter, the
variables each one needs or refuses, the limits, and the parts the user never sets (hosts, project switch)."""

from typing import Any

import pytest

from ai_review.adapters.config.env import EnvironmentInvalid
from ai_review.adapters.config.loader import builtin_defaults
from ai_review.adapters.config.schema import ADAPTERS
from ai_review.adapters.config.variables import CONNECTION_VARIABLES, settings_from_variables

# adapter → (its variables, the connection it gives, the allowed hosts)
CASES: dict[str, tuple[dict[str, str], dict[str, Any], list[str]]] = {
    "anthropic": (
        {"AI_REVIEW_MODEL_API_KEY": "k"},
        {"api_key_env": "AI_REVIEW_MODEL_API_KEY", "base_url": None},
        ["api.anthropic.com"],
    ),
    "openai": (
        {"AI_REVIEW_MODEL_API_KEY": "k", "AI_REVIEW_MODEL_BASE_URL": "https://eu.api.openai.com/v1"},
        {"api_key_env": "AI_REVIEW_MODEL_API_KEY", "base_url": "https://eu.api.openai.com/v1"},
        ["eu.api.openai.com"],
    ),
    "gemini": (
        {"AI_REVIEW_MODEL_API_KEY": "k"},
        {"api_key_env": "AI_REVIEW_MODEL_API_KEY", "base_url": None},
        ["generativelanguage.googleapis.com"],
    ),
    "bedrock": (
        {"AI_REVIEW_MODEL_REGION": "eu-central-1"},
        {"region": "eu-central-1", "base_url": None},
        ["bedrock-runtime.eu-central-1.amazonaws.com", "sts.eu-central-1.amazonaws.com"],
    ),
    "azure_openai": (
        {"AI_REVIEW_MODEL_BASE_URL": "https://team.openai.azure.com"},
        {"endpoint_env": "AI_REVIEW_MODEL_BASE_URL", "api_key_env": None},
        ["team.openai.azure.com"],
    ),
    "vertex": (
        {"AI_REVIEW_MODEL_PROJECT": "p-1", "AI_REVIEW_MODEL_REGION": "europe-west4"},
        {"project_env": "AI_REVIEW_MODEL_PROJECT", "location": "europe-west4", "base_url": None},
        [
            "europe-west4-aiplatform.googleapis.com",
            "oauth2.googleapis.com",
            "sts.googleapis.com",
            "iamcredentials.googleapis.com",
        ],
    ),
    "openai_compatible": (
        {"AI_REVIEW_MODEL_BASE_URL": "https://vllm.lan/v1", "AI_REVIEW_MODEL_CONTEXT_WINDOW": "131072"},
        {"base_url_env": "AI_REVIEW_MODEL_BASE_URL", "api_key_env": None},
        ["vllm.lan"],
    ),
}


def _variables(adapter: str, **more: str) -> dict[str, str]:
    return {"AI_REVIEW_MODEL_ADAPTER": adapter, "AI_REVIEW_MODEL": "the-model", **CASES[adapter][0], **more}


def _errors(environ: dict[str, str], **kwargs: Any) -> list[str]:
    with pytest.raises(EnvironmentInvalid) as caught:
        settings_from_variables(environ, **kwargs)
    return [str(error) for error in caught.value.errors]


def test_every_adapter_is_covered() -> None:
    assert sorted(CASES) == sorted(ADAPTERS) == sorted(CONNECTION_VARIABLES)


# ── success ──────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("adapter", list(CASES))
def test_each_adapter_gives_valid_settings_with_its_hosts(adapter: str) -> None:
    settings = settings_from_variables(_variables(adapter))
    model = settings.model
    assert (model.adapter, model.model, model.verifier_model, model.triage_model) == (
        adapter, "the-model", "the-model", None
    )  # fmt: skip
    connection = model.connection.model_dump()
    assert {k: connection.get(k) for k in CASES[adapter][1]} == CASES[adapter][1]
    assert list(settings.network.allowed_hosts) == CASES[adapter][2]


def test_the_rest_is_the_built_in_template_with_every_project_enabled() -> None:
    settings = settings_from_variables(_variables("anthropic"))
    template = builtin_defaults().data
    dumped = settings.model_dump(mode="json", exclude={"model", "network", "projects"})
    assert dumped["gate"] == template["gate"] and dumped["budget"]["daily"] == template["budget"]["daily"]
    assert settings.projects.enabled_by_default is True  # including the component is the opt-in
    assert settings.secrets.provider == "environment"


def test_the_verifier_and_triage_models_can_be_given() -> None:
    model = settings_from_variables(
        _variables("openai", AI_REVIEW_VERIFIER_MODEL="small", AI_REVIEW_TRIAGE_MODEL="cheap")
    ).model
    assert (model.model, model.verifier_model, model.triage_model) == ("the-model", "small", "cheap")


def test_the_limits_change_the_settings() -> None:
    settings = settings_from_variables(
        _variables(
            "openai",
            AI_REVIEW_MAX_CONCURRENCY="2",
            AI_REVIEW_MAX_INPUT_TOKENS="5000",
            AI_REVIEW_MAX_OUTPUT_TOKENS="700",
            AI_REVIEW_MAX_WORKSPACE_MB="64",
        )
    )
    assert settings.model.max_concurrency_per_review == 2
    assert (settings.budget.per_review.max_input_tokens, settings.budget.per_review.max_output_tokens) == (
        5000, 700
    )  # fmt: skip
    assert settings.review_process.max_workspace_mb == 64


def test_the_context_window_of_a_served_model() -> None:
    connection = settings_from_variables(_variables("openai_compatible")).model.connection
    assert connection.model_dump()["capabilities"] == {"tool_calling": True, "context_window_tokens": 131072}


def test_an_optional_key_is_used_when_set() -> None:
    connection = settings_from_variables(
        _variables("azure_openai", AI_REVIEW_MODEL_API_KEY="k")
    ).model.connection.model_dump()
    assert connection["api_key_env"] == "AI_REVIEW_MODEL_API_KEY"


def test_vertex_global_uses_the_global_host() -> None:
    settings = settings_from_variables(_variables("vertex", AI_REVIEW_MODEL_REGION="global"))
    assert settings.network.allowed_hosts[0] == "aiplatform.googleapis.com"


def test_empty_variables_count_as_not_set() -> None:
    settings = settings_from_variables(
        _variables("anthropic", AI_REVIEW_MODEL_BASE_URL="", AI_REVIEW_TRIAGE_MODEL="")
    )
    assert settings.model.triage_model is None and settings.model.connection.model_dump()["base_url"] is None


# ── failures: each names the variable ────────────────────────────────────────


def test_the_adapter_and_model_are_required() -> None:
    assert _errors({}) == ["AI_REVIEW_MODEL_ADAPTER is not set", "AI_REVIEW_MODEL is not set"]


def test_an_unknown_adapter_lists_the_known_ones() -> None:
    (error,) = _errors({"AI_REVIEW_MODEL_ADAPTER": "claude", "AI_REVIEW_MODEL": "m"})
    assert error == "AI_REVIEW_MODEL_ADAPTER must be one of: " + ", ".join(CONNECTION_VARIABLES)


@pytest.mark.parametrize(
    ("adapter", "name"), [(a, n) for a, (needed, _) in CONNECTION_VARIABLES.items() for n in needed]
)
def test_a_variable_the_adapter_needs_is_named(adapter: str, name: str) -> None:
    environ = {k: v for k, v in _variables(adapter).items() if k != name}
    assert _errors(environ) == [f"{name} is not set (needed by the {adapter} adapter)"]


@pytest.mark.parametrize(
    ("adapter", "name", "value"),
    [
        ("openai", "AI_REVIEW_MODEL_REGION", "eu-central-1"),
        ("anthropic", "AI_REVIEW_MODEL_CONTEXT_WINDOW", "1000"),
        ("bedrock", "AI_REVIEW_MODEL_API_KEY", "k"),
        ("vertex", "AI_REVIEW_MODEL_API_KEY", "k"),
        ("gemini", "AI_REVIEW_MODEL_PROJECT", "p"),
    ],
)
def test_a_variable_that_does_not_apply_to_the_adapter_is_refused(
    adapter: str, name: str, value: str
) -> None:
    assert _errors(_variables(adapter, **{name: value})) == [
        f"{name} does not apply to the {adapter} adapter"
    ]


@pytest.mark.parametrize(
    "name",
    ["AI_REVIEW_MODEL_CONTEXT_WINDOW", "AI_REVIEW_MAX_CONCURRENCY", "AI_REVIEW_MAX_INPUT_TOKENS",
     "AI_REVIEW_MAX_OUTPUT_TOKENS", "AI_REVIEW_MAX_WORKSPACE_MB"],
)  # fmt: skip
@pytest.mark.parametrize("value", ["0", "-1", "ten", "1.5"])
def test_a_number_must_be_a_whole_number_above_zero(name: str, value: str) -> None:
    assert _errors(_variables("openai_compatible", **{name: value})) == [
        f"{name} must be a whole number above 0"
    ]


def test_a_refused_value_names_its_variable_not_a_setting() -> None:
    (error,) = _errors(_variables("bedrock", AI_REVIEW_MODEL_REGION="Not a region"))
    assert error.startswith("AI_REVIEW_MODEL_REGION ") and "allowed_hosts" not in error


def test_a_model_id_with_spaces_is_refused_once_by_the_name_that_was_set() -> None:
    (error,) = _errors(_variables("openai", AI_REVIEW_MODEL="gpt x"))  # the verifier took the same id
    assert error.startswith("AI_REVIEW_MODEL ")
    errors = _errors(_variables("openai", AI_REVIEW_VERIFIER_MODEL="small model"))
    assert [e.split()[0] for e in errors] == ["AI_REVIEW_VERIFIER_MODEL"]


def test_the_key_may_be_absent_when_only_the_settings_are_shown() -> None:
    environ = {k: v for k, v in _variables("openai").items() if k != "AI_REVIEW_MODEL_API_KEY"}
    assert settings_from_variables(environ, need_key=False).model.adapter == "openai"
    assert _errors(environ) == ["AI_REVIEW_MODEL_API_KEY is not set (needed by the openai adapter)"]


def test_no_error_repeats_a_secret_value() -> None:
    errors = _errors(_variables("bedrock", AI_REVIEW_MODEL_API_KEY="SECRET-MARKER-123"))
    assert all("SECRET-MARKER-123" not in error for error in errors)
