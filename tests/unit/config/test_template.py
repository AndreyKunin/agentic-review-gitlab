"""``ai-review config init`` behind the scenes (ai_review/adapters/config/template.py): the built-in template
plus the model the operator chose — valid for every adapter, the rest of the template unchanged, and a clear
refusal of options that are missing or do not belong to the adapter."""

from typing import Any

import pytest
import yaml

from ai_review.adapters.config.loader import builtin_defaults, builtin_defaults_text, parse_text
from ai_review.adapters.config.schema import ADAPTERS, validate_defaults
from ai_review.adapters.config.template import NEEDS, InitProblem, installation_file

# what each adapter needs, and the hosts its file must allow
CASES: dict[str, tuple[dict[str, Any], list[str]]] = {
    "anthropic": ({}, ["api.anthropic.com"]),
    "openai": ({}, ["api.openai.com"]),
    "gemini": ({}, ["generativelanguage.googleapis.com"]),
    "bedrock": (
        {"region": "eu-central-1"},
        ["bedrock-runtime.eu-central-1.amazonaws.com", "sts.eu-central-1.amazonaws.com"],
    ),
    "azure_openai": ({"endpoint_host": "team.openai.azure.com"}, ["team.openai.azure.com"]),
    "vertex": (
        {"region": "europe-west4"},
        [
            "europe-west4-aiplatform.googleapis.com",
            "oauth2.googleapis.com",
            "sts.googleapis.com",
            "iamcredentials.googleapis.com",
        ],
    ),
    "openai_compatible": (
        {"endpoint_host": "vllm.lan", "context_window": 131072},
        ["vllm.lan"],
    ),
}


def test_every_adapter_is_covered() -> None:
    assert sorted(CASES) == sorted(ADAPTERS)


@pytest.mark.parametrize("adapter", list(CASES))
def test_the_file_is_valid_and_names_the_chosen_model_and_its_hosts(adapter: str) -> None:
    options, hosts = CASES[adapter]
    text = installation_file(adapter, "the-model", **options)
    defaults = validate_defaults(parse_text(text.encode(), "defaults.yaml"))
    assert (defaults.model.adapter, defaults.model.model, defaults.model.verifier_model) == (
        adapter, "the-model", "the-model"
    )  # fmt: skip
    assert list(defaults.network.allowed_hosts) == hosts


def test_everything_but_the_model_and_its_hosts_is_the_template_unchanged() -> None:
    text = installation_file("openai", "m")
    written, template = yaml.safe_load(text), builtin_defaults().data
    assert written.pop("model")["adapter"] == "openai"
    written["network"]["allowed_hosts"] = []
    assert written == template
    kept = [line for line in builtin_defaults_text().splitlines() if line.startswith("#")]
    assert all(line in text.splitlines() for line in kept)  # the template's comments too


def test_a_verifier_model_can_be_given() -> None:
    data = yaml.safe_load(installation_file("anthropic", "big", "small"))
    assert (data["model"]["model"], data["model"]["verifier_model"]) == ("big", "small")


def test_the_variable_names_are_the_ones_tier_1_uses() -> None:
    data = yaml.safe_load(installation_file("azure_openai", "m", endpoint_host="x.openai.azure.com"))
    assert data["model"]["connection"] == {
        "endpoint_env": "AI_REVIEW_MODEL_BASE_URL",
        "api_key_env": "AI_REVIEW_MODEL_API_KEY",
    }
    data = yaml.safe_load(installation_file("vertex", "m", region="europe-west4"))
    assert data["model"]["connection"] == {
        "project_env": "AI_REVIEW_MODEL_PROJECT",
        "location": "europe-west4",
    }


def test_the_global_vertex_location_uses_the_global_host() -> None:
    data = yaml.safe_load(installation_file("vertex", "m", region="global"))
    assert data["network"]["allowed_hosts"][0] == "aiplatform.googleapis.com"


@pytest.mark.parametrize(
    ("adapter", "option"), [(a, o) for a, needs in NEEDS.items() for o in needs], ids=lambda x: str(x)
)
def test_a_missing_option_the_adapter_needs_is_named(adapter: str, option: str) -> None:
    options = {k: v for k, v in CASES[adapter][0].items() if k != option}
    flag = "--" + option.replace("_", "-")
    with pytest.raises(InitProblem, match=f"^{flag} is required for the {adapter} adapter: "):
        installation_file(adapter, "m", **options)


@pytest.mark.parametrize(
    ("adapter", "options", "flag"),
    [
        ("openai", {"region": "eu-central-1"}, "--region"),
        ("anthropic", {"endpoint_host": "x.example"}, "--endpoint-host"),
        ("bedrock", {"region": "eu-central-1", "context_window": 1000}, "--context-window"),
        ("azure_openai", {"endpoint_host": "x.example", "context_window": 1000}, "--context-window"),
    ],
)
def test_an_option_that_does_not_belong_to_the_adapter_is_refused(
    adapter: str, options: dict[str, Any], flag: str
) -> None:
    with pytest.raises(InitProblem, match=f"^{flag} does not apply to the {adapter} adapter$"):
        installation_file(adapter, "m", **options)


def test_an_unknown_adapter_is_refused_with_the_list() -> None:
    with pytest.raises(InitProblem, match=r"^--adapter must be one of: anthropic, "):
        installation_file("llama", "m")
