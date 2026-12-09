"""U-configuration, environment (design §4.6, §9.1): required variables, checks, secrets, .env.local."""

import pickle
from pathlib import Path

import pytest

from ai_review.adapters.config.env import (
    ENV_VARS,
    EnvironmentInvalid,
    Role,
    SecretSource,
    check_model_environment,
    collect_environment,
    load_environment,
    read_env_file,
)
from ai_review.adapters.config.schema import validate_defaults
from ai_review.domain.secrets import SecretValue
from tests.unit.config.helpers import defaults_data, to_doc

FULL = {
    "GITLAB_URL": "https://gitlab.example.com",
    "GITLAB_API_TOKEN": "bot-token-marker",
    "GITLAB_WEBHOOK_SECRET": "webhook-secret-marker",
    "GITLAB_TOKEN": "operator-token-marker",
    "AI_REVIEW_ADMINS": "a.kunin, ops.bot",
    "AI_REVIEW_SERVICE_URL": "https://ai-review.example.com",
    "AI_REVIEW_DEFAULTS_FILE": "/etc/ai-review/defaults.yaml",
    "AI_REVIEW_MODEL_ADAPTER": "openai",
    "AI_REVIEW_MODEL": "gpt-x",
}


def _missing(environ: dict[str, str], role: Role) -> set[str]:
    with pytest.raises(EnvironmentInvalid) as caught:
        load_environment(environ, role)
    return {e.name for e in caught.value.errors if e.message == "is not set"}


# ── required variables per role ──────────────────────────────────────────────


@pytest.mark.parametrize(
    ("role", "required"),
    [
        # Tier 1: the settings are CI/CD variables and there is no default model
        (Role.RUN, {"GITLAB_URL", "GITLAB_API_TOKEN", "AI_REVIEW_MODEL_ADAPTER", "AI_REVIEW_MODEL"}),
        # Tier 2's review and question processes: the service passes its settings file
        (Role.CHILD, {"GITLAB_URL", "GITLAB_API_TOKEN", "AI_REVIEW_DEFAULTS_FILE"}),
        (Role.READ, {"GITLAB_URL", "GITLAB_API_TOKEN"}),
        (
            Role.SERVE,
            {
                "GITLAB_URL",
                "GITLAB_API_TOKEN",
                "GITLAB_WEBHOOK_SECRET",
                "AI_REVIEW_ADMINS",
                "AI_REVIEW_DEFAULTS_FILE",
            },
        ),
        (Role.SUBMIT, {"AI_REVIEW_SERVICE_URL"}),
        (Role.ADMIN, {"AI_REVIEW_SERVICE_URL", "GITLAB_TOKEN"}),
    ],
)
def test_all_missing_variables_are_listed_together(role: Role, required: set[str]) -> None:
    assert _missing({}, role) == required


@pytest.mark.parametrize("role", list(Role))
def test_everything_set_is_enough_for_every_role(role: Role) -> None:
    load_environment(FULL, role)


def test_offline_commands_need_nothing() -> None:
    load_environment({}, Role.OFFLINE)


def test_empty_value_counts_as_not_set() -> None:
    assert "GITLAB_URL" in _missing({**FULL, "GITLAB_URL": ""}, Role.RUN)


def test_defaults_apply_when_unset() -> None:
    env = load_environment({}, Role.OFFLINE)
    assert env.text("AI_REVIEW_OIDC_AUDIENCE") == "ai-review"
    assert env.text("AI_REVIEW_PROJECT_FILE") == "ai-review-rules.yaml"
    assert env.text("AI_REVIEW_DATA_DIR") == "/data"
    assert env.text("AI_REVIEW_WORK_DIR") == "/work"
    assert env.text("LOG_LEVEL") == "INFO"
    assert env.text("PORT") == "8080"
    assert env.text("AI_REVIEW_DEFAULTS_FILE") is None


# ── value checks ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("GITLAB_URL", "gitlab.example.com"),
        ("GITLAB_URL", "ftp://gitlab.example.com"),
        ("GITLAB_URL", "https://user:SECRETPW@gitlab.example.com"),
        ("AI_REVIEW_SERVICE_URL", "not a url"),
        ("PORT", "0"),
        ("PORT", "70000"),
        ("PORT", "http"),
        ("LOG_LEVEL", "verbose"),
        ("AI_REVIEW_ADMINS", "a b, c"),
        ("AI_REVIEW_ADMINS", "a,,b"),
        ("AI_REVIEW_PROJECT_FILE", "../rules.yaml"),
        ("AI_REVIEW_DATA_DIR", "   "),
        ("AI_REVIEW_MODEL_ADAPTER", "claude"),
        ("AI_REVIEW_MODEL_CONTEXT_WINDOW", "-5"),
        ("AI_REVIEW_MAX_INPUT_TOKENS", "lots"),
        ("AI_REVIEW_MODEL_BASE_URL", "llm.internal:8000"),
    ],
)
def test_invalid_values_are_named_but_not_repeated(name: str, value: str) -> None:
    with pytest.raises(EnvironmentInvalid) as caught:
        load_environment({name: value}, Role.OFFLINE)
    (error,) = caught.value.errors
    assert error.name == name
    assert value.strip() == "" or value not in str(error)


def test_admins_are_split_and_trimmed() -> None:
    assert load_environment(FULL, Role.SERVE).admins() == frozenset({"a.kunin", "ops.bot"})
    assert load_environment({}, Role.OFFLINE).admins() == frozenset()


# ── secrets ──────────────────────────────────────────────────────────────────


def test_secrets_are_only_reachable_through_secret() -> None:
    env = load_environment(FULL, Role.SERVE)
    token = env.secret("GITLAB_API_TOKEN")
    assert token is not None and token.reveal() == "bot-token-marker"
    with pytest.raises(TypeError):
        env.text("GITLAB_API_TOKEN")
    with pytest.raises(TypeError):
        env.secret("GITLAB_URL")


def test_secret_value_never_shows_itself() -> None:
    secret = SecretValue("bot-token-marker")
    shown = [str(secret), repr(secret), f"{secret}", f"{secret!r}", f"{secret:>20}", "%s" % secret]  # noqa: UP031
    assert all("bot-token-marker" not in text for text in shown)
    assert "bot-token-marker" not in str([secret]) and "bot-token-marker" not in str({"k": secret})


def test_secret_value_is_not_pickled() -> None:
    with pytest.raises(TypeError):
        pickle.dumps(SecretValue("bot-token-marker"))


def test_secret_comparison() -> None:
    secret = SecretValue("webhook-secret-marker")
    assert secret.matches("webhook-secret-marker")
    assert not secret.matches("webhook-secret-markeR")
    assert not secret.matches("")


def test_secret_source() -> None:
    source = SecretSource({"ANTHROPIC_API_KEY": "sk-marker", "EMPTY": ""})
    required = source.require("ANTHROPIC_API_KEY")
    assert required.reveal() == "sk-marker"
    assert source.optional("EMPTY") is None
    assert source.optional("NONE") is None
    with pytest.raises(EnvironmentInvalid, match="NONE is not set"):
        source.require("NONE")


def test_environment_errors_never_contain_secret_values() -> None:
    with pytest.raises(EnvironmentInvalid) as caught:
        load_environment({**FULL, "PORT": "x", "LOG_LEVEL": "loud"}, Role.SERVE)
    text = str(caught.value)
    assert all(marker not in text for marker in FULL.values())


# ── model credentials (design §4.6: missing variable for the adapter = start-up error) ──


def _defaults(adapter: str, connection: dict[str, object], hosts: list[str]):  # type: ignore[no-untyped-def]
    data = defaults_data()
    data["model"] = {**data["model"], "adapter": adapter, "connection": connection}
    data["network"]["allowed_hosts"] = hosts
    return validate_defaults(to_doc(data))


def test_the_adapter_key_must_be_set() -> None:
    defaults = _defaults("anthropic", {"api_key_env": "ANTHROPIC_API_KEY"}, ["api.anthropic.com"])
    (error,) = check_model_environment(defaults, SecretSource({}))
    assert error.name == "ANTHROPIC_API_KEY"
    assert "anthropic adapter" in error.message and "model.connection.api_key_env" in error.message
    assert check_model_environment(defaults, SecretSource({"ANTHROPIC_API_KEY": "sk-marker"})) == []


def test_bedrock_needs_no_variable() -> None:
    defaults = _defaults(
        "bedrock", {"region": "eu-central-1"}, ["bedrock-runtime.eu-central-1.amazonaws.com"]
    )
    assert check_model_environment(defaults, SecretSource({})) == []


def test_optional_key_may_be_absent_but_the_endpoint_is_required() -> None:
    defaults = _defaults(
        "azure_openai",
        {"endpoint_env": "AZURE_OPENAI_ENDPOINT", "api_key_env": "AZURE_OPENAI_API_KEY"},
        ["res.openai.azure.com"],
    )
    assert [e.name for e in check_model_environment(defaults, SecretSource({}))] == ["AZURE_OPENAI_ENDPOINT"]
    ok = SecretSource({"AZURE_OPENAI_ENDPOINT": "https://res.openai.azure.com/"})
    assert check_model_environment(defaults, ok) == []


@pytest.mark.parametrize(
    ("value", "fragment"),
    [
        ("https://elsewhere.example.com/v1", "elsewhere.example.com, which is not in network.allowed_hosts"),
        ("vllm.internal/v1", "must be an http(s) URL"),
        ("ftp://vllm.internal/v1", "must be an http(s) URL"),
    ],
)
def test_endpoint_from_the_environment_must_be_an_allowed_host(value: str, fragment: str) -> None:
    defaults = _defaults(
        "openai_compatible",
        {
            "base_url_env": "VLLM_BASE_URL",
            "capabilities": {"tool_calling": True, "context_window_tokens": 131072},
        },
        ["vllm.internal"],
    )
    (error,) = check_model_environment(defaults, SecretSource({"VLLM_BASE_URL": value}))
    assert error.name == "VLLM_BASE_URL"
    assert fragment in error.message
    assert (
        check_model_environment(defaults, SecretSource({"VLLM_BASE_URL": "http://vllm.internal:8000/v1"}))
        == []
    )


# ── .env.local ───────────────────────────────────────────────────────────────


def test_env_file_format(tmp_path: Path) -> None:
    path = tmp_path / ".env.local"
    path.write_text(
        "# comment\n\nGITLAB_URL=https://gitlab.example.com\nexport PORT=9000\n"
        "QUOTED=\"a b\"\nSINGLE='c d'\nEMPTY=\nSPACED = x = y \n",
        encoding="utf-8",
    )
    assert read_env_file(path) == {
        "GITLAB_URL": "https://gitlab.example.com",
        "PORT": "9000",
        "QUOTED": "a b",
        "SINGLE": "c d",
        "EMPTY": "",
        "SPACED": "x = y",
    }


@pytest.mark.parametrize("line", ["just-a-token-SECRETVALUE", "1BAD=x", "=value", "A-B=c"])
def test_malformed_env_file_line_names_its_number_not_its_content(tmp_path: Path, line: str) -> None:
    path = tmp_path / ".env.local"
    path.write_text(f"OK=1\n{line}\n", encoding="utf-8")
    with pytest.raises(EnvironmentInvalid) as caught:
        read_env_file(path)
    assert "line 2" in str(caught.value)
    assert "SECRETVALUE" not in str(caught.value)


def test_unreadable_env_file(tmp_path: Path) -> None:
    with pytest.raises(EnvironmentInvalid, match="AI_REVIEW_ENV_FILE"):
        read_env_file(tmp_path / "missing")


def test_env_file_is_loaded_only_when_named(tmp_path: Path) -> None:
    path = tmp_path / ".env.local"
    path.write_text("GITLAB_URL=https://from-file.example.com\nPORT=9000\n", encoding="utf-8")
    assert "PORT" not in collect_environment({"GITLAB_URL": "https://real.example.com"})
    collected = collect_environment(
        {"AI_REVIEW_ENV_FILE": str(path), "GITLAB_URL": "https://real.example.com"}
    )
    assert collected["GITLAB_URL"] == "https://real.example.com"  # the real environment wins
    assert collected["PORT"] == "9000"


def test_collect_reads_the_process_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AI_REVIEW_TEST_MARKER", "present")
    monkeypatch.delenv("AI_REVIEW_ENV_FILE", raising=False)
    assert collect_environment()["AI_REVIEW_TEST_MARKER"] == "present"


# ── declarations and the design ──────────────────────────────────────────────


def test_every_variable_is_declared_once_and_no_secret_has_a_default() -> None:
    names = [var.name for var in ENV_VARS]
    assert len(names) == len(set(names))
    assert all(var.default is None for var in ENV_VARS if var.secret)
