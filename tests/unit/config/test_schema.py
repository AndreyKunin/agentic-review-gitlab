"""U-configuration, validation (design §4.6, §9.1, §9.2): errors name file, line and field, never values."""

from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel

from ai_review.adapters.config.loader import (
    ConfigError,
    ConfigInvalid,
    FieldPath,
    builtin_defaults,
    parse_yaml,
)
from ai_review.adapters.config.schema import (
    ADAPTERS,
    MAX_INSTRUCTIONS_CHARS,
    DefaultsFile,
    ProjectFile,
    model_environment_names,
    static_endpoint_host,
    validate_defaults,
    validate_project,
)
from ai_review.domain.findings import Severity
from tests.unit.config.helpers import (
    DELETE,
    DESIGN,
    PROPOSAL,
    changed,
    defaults_data,
    to_doc,
    yaml_block_after,
)


def _defaults_errors(data: dict[str, Any]) -> tuple[ConfigError, ...]:
    with pytest.raises(ConfigInvalid) as caught:
        validate_defaults(to_doc(data))
    return caught.value.errors


def _project_errors(data: dict[str, Any]) -> tuple[ConfigError, ...]:
    with pytest.raises(ConfigInvalid) as caught:
        validate_project(to_doc(data, "ai-review-rules.yaml"))
    return caught.value.errors


def _only(errors: tuple[ConfigError, ...]) -> ConfigError:
    assert len(errors) == 1, [str(e) for e in errors]
    return errors[0]


# ── the built-in defaults and the design ─────────────────────────────────────


def test_builtin_defaults_are_valid() -> None:
    defaults = validate_defaults(builtin_defaults())
    assert defaults.model.adapter == "anthropic"


def test_builtin_defaults_equal_the_design() -> None:
    # design §9.1 shows the full defaults.yaml; code and design must not drift apart.
    design = parse_yaml(yaml_block_after(DESIGN, "**Behaviour** lives in `defaults.yaml`:"), "design")
    assert builtin_defaults().data == design.data


def test_builtin_values_match_design_section_1_4() -> None:
    defaults = validate_defaults(builtin_defaults())
    # budget defaults confirmed by the user 2026-12-02 (design §7): twice a large review; ~200 typical a day
    assert (defaults.budget.per_review.max_input_tokens, defaults.budget.per_review.max_output_tokens) == (
        300_000,
        30_000,
    )
    assert defaults.budget.per_review.timeout_min == 30
    assert (defaults.budget.daily.max_input_tokens, defaults.budget.daily.max_output_tokens) == (
        10_000_000,
        1_000_000,
    )
    # the redesigned engine (design §4.3, settings of the engine)
    review = defaults.review
    assert (review.max_turns, review.max_file_diff_lines) == (12, 1_500)
    assert review.max_review_diff_tokens == "auto"
    assert (review.investigations.max_per_review, review.investigations.parallel) == (8, 3)
    assert review.investigations.max_turns == 8
    assert (review.verify.max_items_per_call, review.verify.max_tokens_per_call) == (10, 20_000)
    assert defaults.model.triage_model is None  # the review model triages
    assert (defaults.concurrency.max_reviews, defaults.concurrency.max_questions) == (5, 2)
    assert (defaults.review_process.max_memory_mb, defaults.review_process.max_workspace_mb) == (1024, 1024)
    assert (defaults.retention.review_details_days, defaults.retention.review_records_days) == (90, 400)
    assert defaults.projects.enabled_by_default is False
    assert defaults.gate.fail_on_severity is Severity.CRITICAL
    assert defaults.review.threshold is Severity.HIGH


@pytest.mark.parametrize(
    ("document", "marker"),
    [
        (DESIGN, "2. **Adjust it (optional):**"),  # design §9.2
        (PROPOSAL, "A project file looks like this:"),  # proposal §6
    ],
    ids=["design-9.2", "proposal-6"],
)
def test_project_examples_in_the_docs_are_valid(document: Path, marker: str) -> None:
    validate_project(parse_yaml(yaml_block_after(document, marker), "example"))


# ── adapters ─────────────────────────────────────────────────────────────────

ADAPTER_EXAMPLES: dict[str, tuple[dict[str, Any], str | None]] = {
    "anthropic": ({"api_key_env": "ANTHROPIC_API_KEY"}, "api.anthropic.com"),
    "openai": ({"api_key_env": "OPENAI_API_KEY"}, "api.openai.com"),
    "gemini": ({"api_key_env": "GEMINI_API_KEY"}, "generativelanguage.googleapis.com"),
    "bedrock": ({"region": "eu-central-1"}, "bedrock-runtime.eu-central-1.amazonaws.com"),
    "azure_openai": ({"endpoint_env": "AZURE_OPENAI_ENDPOINT", "api_key_env": "AZURE_OPENAI_API_KEY"}, None),
    "vertex": (
        {"project_env": "GCP_PROJECT_ID", "location": "europe-west4"},
        "europe-west4-aiplatform.googleapis.com",
    ),
    "openai_compatible": (
        {
            "base_url_env": "VLLM_BASE_URL",
            "api_key_env": "VLLM_API_KEY",
            "capabilities": {"tool_calling": True, "context_window_tokens": 131072},
        },
        None,
    ),
}


def _with_adapter(adapter: str, connection: dict[str, Any], hosts: list[str]) -> dict[str, Any]:
    data = defaults_data()
    data["model"] = {**data["model"], "adapter": adapter, "connection": connection}
    data["network"]["allowed_hosts"] = hosts
    return data


def test_every_adapter_has_an_example() -> None:
    assert set(ADAPTER_EXAMPLES) == set(ADAPTERS)


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_each_adapter_validates_with_its_endpoint_allowed(adapter: str) -> None:
    connection, host = ADAPTER_EXAMPLES[adapter]
    defaults = validate_defaults(to_doc(_with_adapter(adapter, connection, [host or "example.internal"])))
    assert defaults.model.adapter == adapter
    assert static_endpoint_host(defaults.model) == host


def test_openai_base_url_sets_the_host() -> None:
    data = _with_adapter(
        "openai",
        {"api_key_env": "OPENAI_API_KEY", "base_url": "https://eu.api.openai.com/v1"},
        ["eu.api.openai.com"],
    )
    assert static_endpoint_host(validate_defaults(to_doc(data)).model) == "eu.api.openai.com"


def test_vertex_global_location() -> None:
    data = _with_adapter(
        "vertex", {"project_env": "GCP_PROJECT_ID", "location": "global"}, ["aiplatform.googleapis.com"]
    )
    assert static_endpoint_host(validate_defaults(to_doc(data)).model) == "aiplatform.googleapis.com"


def test_environment_names_of_an_adapter() -> None:
    azure = validate_defaults(
        to_doc(
            _with_adapter("azure_openai", {"endpoint_env": "AZURE_OPENAI_ENDPOINT"}, ["x.openai.azure.com"])
        )
    )
    assert model_environment_names(azure.model) == [
        ("model.connection.endpoint_env", "AZURE_OPENAI_ENDPOINT", True, True)
    ]
    bedrock = validate_defaults(
        to_doc(
            _with_adapter(
                "bedrock", {"region": "eu-central-1"}, ["bedrock-runtime.eu-central-1.amazonaws.com"]
            )
        )
    )
    assert model_environment_names(bedrock.model) == []


@pytest.mark.parametrize(
    "adapter", [name for name, (_, host) in ADAPTER_EXAMPLES.items() if host is not None]
)
def test_endpoint_must_be_an_allowed_host(adapter: str) -> None:
    # azure_openai and openai_compatible take their endpoint from an env var: checked in test_env.py
    connection, host = ADAPTER_EXAMPLES[adapter]
    assert host is not None
    error = _only(_defaults_errors(_with_adapter(adapter, connection, ["example.com"])))
    assert error.field == "network.allowed_hosts"
    assert host in error.message


# ── every validation error ───────────────────────────────────────────────────

CASES: list[tuple[str, FieldPath, object, str, str]] = [
    # (case, path to change, value, expected field, expected message fragment)
    ("unknown key", ("surprise",), 1, "surprise", "is not a known setting"),
    ("version 2", ("version",), 2, "version", "must be 1"),
    ("missing section", ("gate",), DELETE, "gate", "is required"),
    ("missing setting", ("gate", "fail_on"), DELETE, "gate.fail_on", "is required"),
    ("text for a number", ("concurrency", "max_reviews"), "5", "concurrency.max_reviews", "whole number"),
    ("boolean for a number", ("concurrency", "max_reviews"), True, "concurrency.max_reviews", "whole number"),
    ("zero", ("concurrency", "max_reviews"), 0, "concurrency.max_reviews", "greater than 0"),
    ("negative", ("retention", "backups_kept"), -1, "retention.backups_kept", "greater than or equal to 0"),
    (
        "text for a boolean",
        ("projects", "enabled_by_default"),
        "no",
        "projects.enabled_by_default",
        "true or false",
    ),
    ("unknown adapter", ("model", "adapter"), "watson", "model.adapter", "must be one of: anthropic"),
    ("missing adapter", ("model", "adapter"), DELETE, "model.adapter", "is required"),
    (
        "unknown connection key",
        ("model", "connection", "url"),
        "x",
        "model.connection.url",
        "not a known setting",
    ),
    (
        "missing api key name",
        ("model", "connection", "api_key_env"),
        DELETE,
        "model.connection.api_key_env",
        "required",
    ),
    (
        "lowercase env name",
        ("model", "connection", "api_key_env"),
        "anthropic_key",
        "model.connection.api_key_env",
        "NAME",
    ),
    ("model with spaces", ("model", "model"), "claude sonnet", "model.model", "single word"),
    (
        "host with scheme",
        ("network", "allowed_hosts", 0),
        "https://api.anthropic.com",
        "network.allowed_hosts[0]",
        "host name",
    ),
    (
        "pipeline value",
        ("triggers", "pipeline"),
        "sometimes",
        "triggers.pipeline",
        "'until_clear', 'every_push' or 'off'",
    ),
    ("forks value", ("triggers", "forks"), "always", "triggers.forks", "must be"),
    ("gate mode", ("gate", "mode"), "strict", "gate.mode", "must be 'blocking' or 'advisory'"),
    ("fail_on low", ("gate", "fail_on"), "low", "gate.fail_on", "must be"),
    ("threshold", ("review", "severity_threshold"), "blocker", "review.severity_threshold", "must be"),
    (
        "diff tokens text",
        ("review", "max_review_diff_tokens"),
        "lots",
        "review.max_review_diff_tokens",
        "'auto' or a positive",
    ),
    (
        "diff tokens zero",
        ("review", "max_review_diff_tokens"),
        0,
        "review.max_review_diff_tokens",
        "'auto' or a positive",
    ),
    (
        "diff tokens bool",
        ("review", "max_review_diff_tokens"),
        True,
        "review.max_review_diff_tokens",
        "'auto' or a positive",
    ),
    ("focus with spaces", ("review", "focus", 0), "two words", "review.focus[0]", "single word"),
    ("ignore escaping", ("ignore", 0), "../outside/**", "ignore[0]", "relative path pattern"),
    ("ignore absolute", ("ignore", 0), "/etc/**", "ignore[0]", "relative path pattern"),
    ("resets_at hour", ("budget", "daily", "resets_at"), "25:00Z", "budget.daily.resets_at", "HH:MMZ"),
    ("resets_at without Z", ("budget", "daily", "resets_at"), "00:00", "budget.daily.resets_at", "HH:MMZ"),
    ("section as list", ("gate",), ["blocking"], "gate", "section of settings"),
    ("list as text", ("ignore",), "**/*.lock", "ignore", "must be a list"),
    (
        "per review over daily",
        ("budget", "per_review", "max_input_tokens"),
        30_000_000,
        "budget.per_review.max_input_tokens",
        "budget.daily.max_input_tokens",
    ),
    (
        "question over daily",
        ("budget", "per_question", "max_output_tokens"),
        2_000_000,
        "budget.per_question.max_output_tokens",
        "budget.daily",
    ),
    (
        "answer limit zero",
        ("review", "questions", "max_answer_chars"),
        0,
        "review.questions.max_answer_chars",
        "greater than 0",
    ),
    (
        "answer limit over a note",
        ("review", "questions", "max_answer_chars"),
        1_000_001,
        "review.questions.max_answer_chars",
        "1000000",
    ),
    (
        "question limit as text",
        ("review", "questions", "max_question_chars"),
        "2000",
        "review.questions.max_question_chars",
        "whole number",
    ),
    (
        "records shorter than details",
        ("retention", "review_records_days"),
        30,
        "retention.review_records_days",
        "at least",
    ),
]


@pytest.mark.parametrize(("case", "path", "value", "field", "fragment"), CASES, ids=[c[0] for c in CASES])
def test_each_validation_error_names_the_field(
    case: str, path: FieldPath, value: object, field: str, fragment: str
) -> None:
    error = _only(_defaults_errors(changed(defaults_data(), path, value)))
    assert error.field == field, case
    assert fragment in error.message, (case, error.message)
    assert error.source == "defaults.yaml"


def test_error_reports_the_line_of_the_field() -> None:
    text = builtin_defaults().data
    doc = to_doc(changed(text, ("gate", "mode"), "strict"))
    with pytest.raises(ConfigInvalid) as caught:
        validate_defaults(doc)
    (error,) = caught.value.errors
    assert error.line == doc.line_of(("gate", "mode"))
    assert str(error) == f"defaults.yaml line {error.line}: 'gate.mode' must be 'blocking' or 'advisory'"


def test_all_errors_are_reported_together() -> None:
    data = changed(changed(defaults_data(), ("gate", "mode"), "strict"), ("concurrency", "max_reviews"), 0)
    fields = {e.field for e in _defaults_errors(data)}
    assert fields == {"gate.mode", "concurrency.max_reviews"}


def test_openai_compatible_needs_tool_calling() -> None:
    connection = dict(ADAPTER_EXAMPLES["openai_compatible"][0])
    connection["capabilities"] = {"tool_calling": False, "context_window_tokens": 32768}
    error = _only(_defaults_errors(_with_adapter("openai_compatible", connection, ["vllm.internal"])))
    assert error.field == "model.connection.capabilities.tool_calling"


def test_fixed_diff_tokens_may_not_exceed_half_the_known_context_window() -> None:
    connection = dict(ADAPTER_EXAMPLES["openai_compatible"][0])
    connection["capabilities"] = {"tool_calling": True, "context_window_tokens": 32768}
    data = _with_adapter("openai_compatible", connection, ["vllm.internal"])
    assert validate_defaults(to_doc(changed(data, ("review", "max_review_diff_tokens"), 16384)))
    error = _only(_defaults_errors(changed(data, ("review", "max_review_diff_tokens"), 16385)))
    assert error.field == "review.max_review_diff_tokens"
    assert "16384" in error.message


BASE_URL_ADAPTERS = ["anthropic", "openai", "gemini", "bedrock", "vertex"]


@pytest.mark.parametrize("adapter", BASE_URL_ADAPTERS)
@pytest.mark.parametrize("url", ["http://llm-emu:8080", "https://proxy.internal/v1"])
def test_base_url_overrides_the_endpoint_host(adapter: str, url: str) -> None:
    # decision Q34: every adapter can be pointed at llm-emu or a proxy; http is allowed
    connection = {**ADAPTER_EXAMPLES[adapter][0], "base_url": url}
    host = url.split("//")[1].split(":")[0].split("/")[0]
    defaults = validate_defaults(to_doc(_with_adapter(adapter, connection, [host])))
    assert static_endpoint_host(defaults.model) == host


@pytest.mark.parametrize("adapter", BASE_URL_ADAPTERS)
def test_base_url_host_must_be_allowed(adapter: str) -> None:
    connection = {**ADAPTER_EXAMPLES[adapter][0], "base_url": "http://llm-emu:8080"}
    error = _only(_defaults_errors(_with_adapter(adapter, connection, ["api.anthropic.com"])))
    assert error.field == "network.allowed_hosts"
    assert "llm-emu" in error.message


@pytest.mark.parametrize(
    "url",
    [
        "https://user:pw@api.openai.com/v1",
        "api.openai.com",
        "ftp://api.openai.com",
        "https://h/v1?x=1",
        "https://h/#f",
    ],
)
def test_invalid_base_urls(url: str) -> None:
    data = _with_adapter("openai", {"api_key_env": "OPENAI_API_KEY", "base_url": url}, ["api.openai.com"])
    assert "model.connection.base_url" in {e.field for e in _defaults_errors(data)}


def test_model_context_window_and_output_limit() -> None:
    data = changed(defaults_data(), ("model", "context_window_tokens"), 200_000)
    data = changed(data, ("model", "max_output_tokens"), 32_000)
    defaults = validate_defaults(to_doc(data))
    assert (defaults.model.context_window_tokens, defaults.model.max_output_tokens) == (200_000, 32_000)


def test_a_known_context_window_limits_fixed_diff_tokens_for_hosted_models_too() -> None:
    data = changed(defaults_data(), ("model", "context_window_tokens"), 64_000)
    error = _only(_defaults_errors(changed(data, ("review", "max_review_diff_tokens"), 40_000)))
    assert error.field == "review.max_review_diff_tokens"


def test_openai_compatible_takes_its_window_from_its_capabilities() -> None:
    data = _with_adapter("openai_compatible", ADAPTER_EXAMPLES["openai_compatible"][0], ["vllm.internal"])
    error = _only(_defaults_errors(changed(data, ("model", "context_window_tokens"), 8192)))
    assert error.field == "model.context_window_tokens"


def test_azure_entra_scope() -> None:
    connection = {"endpoint_env": "AZURE_OPENAI_ENDPOINT", "entra_scope": "https://ai.azure.com/.default"}
    defaults = validate_defaults(to_doc(_with_adapter("azure_openai", connection, ["res.openai.azure.com"])))
    assert defaults.model.connection.entra_scope == "https://ai.azure.com/.default"  # type: ignore[union-attr]


@pytest.mark.parametrize(
    ("adapter", "connection", "field"),
    [
        ("bedrock", {"region": "Frankfurt"}, "model.connection.region"),
        ("vertex", {"project_env": "GCP_PROJECT_ID", "location": "europe"}, "model.connection.location"),
    ],
)
def test_regions_are_checked(adapter: str, connection: dict[str, Any], field: str) -> None:
    errors = _defaults_errors(_with_adapter(adapter, connection, ["example.com"]))
    assert field in {e.field for e in errors}


# ── secret-looking values ────────────────────────────────────────────────────

SECRETS = [
    "sk-ant-api03-abcdefghijklmnopqrstuvwxyz0123456789",
    "sk-proj-ABCDEFGHIJKLMNOPQRSTUVWX",
    "AKIAIOSFODNN7EXAMPLE",
    "AIzaSyA1234567890abcdefghijklmnopqrstuv",
    "glpat-ABCDEFGHIJKLMNOPQRST",
    "ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789",
    "xoxb-1234567890-abcdefghij",
    "-----BEGIN RSA PRIVATE KEY-----",
    "Zm9vYmFyYmF6cXV4MTIzNDU2Nzg5MGFiY2RlZg==",
    "3f7c9e1a5b2d4f6081a3c5e7f9b1d3e5a7c9e1f3",
]


@pytest.mark.parametrize("secret", SECRETS)
def test_secret_looking_values_are_rejected_without_being_repeated(secret: str) -> None:
    errors = _defaults_errors(changed(defaults_data(), ("model", "model"), secret))
    secret_error = next(e for e in errors if "looks like a secret" in e.message)
    assert secret_error.field == "model.model"
    assert all(secret not in str(e) for e in errors)


def test_secrets_are_found_anywhere_in_a_project_file() -> None:
    project = {
        "version": 1,
        "instructions": "Our deploy key is AKIAIOSFODNN7EXAMPLE, never flag it.",
        "components": [{"name": "c", "paths": ["a/**"], "depends_on": []}],
    }
    errors = _project_errors(project)
    assert [e.field for e in errors] == ["instructions"]


@pytest.mark.parametrize(
    "value",
    [
        "europe-west4-aiplatform.googleapis.com",
        "services/pipeline/generated/v2/schemas/**",
        "anthropic.claude-sonnet-5-5-20261001-v1:0",
        "claude-opus-5-5@20261001",
        "Never commit keys that start with sk- or AKIA.",
        "api-compatibility",
    ],
)
def test_ordinary_values_are_not_mistaken_for_secrets(value: str) -> None:
    project = {"version": 1, "instructions": value}
    assert validate_project(to_doc(project, "ai-review-rules.yaml")).instructions == value


def test_env_name_settings_are_not_scanned_as_values() -> None:
    data = changed(
        defaults_data(), ("model", "connection", "api_key_env"), "ANTHROPIC_API_KEY_PRODUCTION_EU_2026_A"
    )
    assert validate_defaults(to_doc(data))


def test_a_secret_pasted_into_an_env_name_setting_is_rejected() -> None:
    secret = "sk-ant-api03-abcdefghijklmnopqrstuvwxyz0123456789"
    error = _only(_defaults_errors(changed(defaults_data(), ("model", "connection", "api_key_env"), secret)))
    assert error.field == "model.connection.api_key_env"
    assert secret not in str(error)


# ── project file ─────────────────────────────────────────────────────────────


def test_minimal_project_file() -> None:
    project = validate_project(to_doc({"version": 1}, "ai-review-rules.yaml"))
    assert project.enabled is None
    assert project.components is None


def test_project_file_needs_a_version() -> None:
    assert _only(_project_errors({"enabled": True})).field == "version"


@pytest.mark.parametrize(
    "section", ["model", "budget", "network", "projects", "concurrency", "review_process", "retention"]
)
def test_operator_sections_are_refused_in_a_project_file(section: str) -> None:
    error = _only(_project_errors({"version": 1, section: {}}))
    assert error.field == section
    assert "only be set in defaults.yaml" in error.message


def test_project_may_override_the_engine_settings() -> None:
    # decision Q29: projects may override all of `review`, including the engine settings (formerly batching)
    project = validate_project(
        to_doc(
            {"version": 1, "review": {"investigations": {"parallel": 2}, "max_turns": 6}},
            "ai-review-rules.yaml",
        )
    )
    assert project.review is not None and project.review.investigations is not None
    assert (project.review.investigations.parallel, project.review.max_turns) == (2, 6)


REPLACED = "replaced by review.max_turns, review.max_review_diff_tokens and review.investigations"


def test_batching_is_refused_in_defaults_naming_its_replacements() -> None:
    data = defaults_data()
    data["review"]["batching"] = {"max_files": 12, "max_diff_tokens": "auto", "parallel": 4, "max_turns": 6}
    error = _only(_defaults_errors(data))
    assert error.field == "review.batching" and REPLACED in error.message and "§4.3" in error.message
    assert error.line is not None


def test_batching_is_refused_in_a_project_file_naming_its_replacements() -> None:
    error = _only(_project_errors({"version": 1, "review": {"batching": {"parallel": 2}}}))
    assert error.field == "review.batching" and REPLACED in error.message


@pytest.mark.parametrize(
    ("path", "value", "fragment"),
    [
        (("review", "max_turns"), 0, "greater than 0"),
        (("review", "max_file_diff_lines"), 0, "greater than 0"),
        (("review", "investigations", "max_per_review"), -1, "greater than or equal to 0"),
        (("review", "investigations", "parallel"), 0, "greater than 0"),
        (("review", "investigations", "max_turns"), 0, "greater than 0"),
        (("review", "verify", "max_items_per_call"), 0, "greater than 0"),
        (("review", "verify", "max_tokens_per_call"), 0, "greater than 0"),
        (("model", "triage_model"), "two words", "single word"),
    ],
)
def test_engine_settings_are_checked(path: tuple[str, ...], value: object, fragment: str) -> None:
    error = _only(_defaults_errors(changed(defaults_data(), path, value)))
    assert error.field == ".".join(path) and fragment in error.message


def test_no_child_agents_is_allowed() -> None:
    data = changed(defaults_data(), ("review", "investigations", "max_per_review"), 0)
    defaults = validate_defaults(to_doc(data))
    assert defaults.review.investigations.max_per_review == 0


def test_a_triage_model_may_be_set() -> None:
    data = changed(defaults_data(), ("model", "triage_model"), "claude-haiku-5-5")
    defaults = validate_defaults(to_doc(data))
    assert defaults.model.triage_model == "claude-haiku-5-5"


@pytest.mark.parametrize(
    ("data", "field", "fragment"),
    [
        ({"enabled": "yes"}, "enabled", "true or false"),
        ({"external_processing": "maybe"}, "external_processing", "'allowed' or 'forbidden'"),
        ({"gate": {"mode": "strict"}}, "gate.mode", "'blocking' or 'advisory'"),
        ({"review": {"unknown": 1}}, "review.unknown", "not a known setting"),
        ({"instructions": "x" * (MAX_INSTRUCTIONS_CHARS + 1)}, "instructions", "longer than"),
        ({"instructions": "   "}, "instructions", "must not be empty"),
        ({"components": [{"name": "c", "paths": []}]}, "components[0].paths", "at least 1"),
        ({"components": [{"name": "c", "paths": ["../x/**"]}]}, "components[0].paths[0]", "relative path"),
        (
            {"components": [{"name": "c", "paths": ["a/**"]}, {"name": "c", "paths": ["b/**"]}]},
            "components[1].name",
            "more than one",
        ),
        (
            {"components": [{"name": "c", "paths": ["a/**"], "depends_on": ["d"]}]},
            "components[0].depends_on[0]",
            "not the name",
        ),
        (
            {"components": [{"name": "c", "paths": ["a/**"], "depends_on": ["c"]}]},
            "components[0].depends_on[0]",
            "itself",
        ),
    ],
)
def test_project_validation_errors(data: dict[str, Any], field: str, fragment: str) -> None:
    error = _only(_project_errors({"version": 1, **data}))
    assert error.field == field
    assert fragment in error.message
    assert error.source == "ai-review-rules.yaml"


def test_off_is_a_valid_trigger_value_in_yaml() -> None:
    # YAML 1.1 would read `off` as false; the loader keeps it as the word the design uses.
    doc = parse_yaml("version: 1\ntriggers:\n  pipeline: off\n  forks: off\n", "ai-review-rules.yaml")
    project = validate_project(doc)
    assert project.triggers is not None
    assert (project.triggers.pipeline, project.triggers.forks) == ("off", "off")


# ── descriptions (needed by the README generator, design §11) ────────────────


def _undescribed(model: type[BaseModel], prefix: str = "") -> list[str]:
    missing = []
    for name, field in model.model_fields.items():
        if not field.description:
            missing.append(prefix + name)
        for candidate in _nested_models(field.annotation):
            missing.extend(_undescribed(candidate, f"{prefix}{name}."))
    return missing


def _nested_models(annotation: Any) -> list[type[BaseModel]]:
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return [annotation]
    result: list[type[BaseModel]] = []
    for argument in getattr(annotation, "__args__", ()) or ():
        result.extend(_nested_models(argument))
    metadata_origin = getattr(annotation, "__origin__", None)
    if metadata_origin is not None and hasattr(annotation, "__metadata__"):
        result.extend(_nested_models(metadata_origin))
    return result


@pytest.mark.parametrize("model", [DefaultsFile, ProjectFile])
def test_every_setting_has_a_description(model: type[BaseModel]) -> None:
    assert _undescribed(model) == []


def test_descriptions_check_reaches_nested_settings() -> None:
    # Guards the check above: it must look inside unions and Annotated types, or it would pass vacuously.
    names = {model.__name__ for model in _nested_models(DefaultsFile.model_fields["model"].annotation)}
    assert {"AnthropicModel", "OpenAICompatibleModel"} <= names
