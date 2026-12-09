"""CLI: ``ai-review config validate`` and ``ai-review config show`` (design §3.3; test plan §3, CLI row)."""

import io
from pathlib import Path

import pytest
import yaml

from ai_review.cli import EXIT_ENVIRONMENT, EXIT_INVALID, EXIT_OK, main
from tests.unit.config.helpers import TEST_MODEL, changed, defaults_data

BUILTIN = Path(__file__).resolve().parents[2] / "ai_review" / "adapters" / "config" / "defaults.yaml"


def _run(argv: list[str], environ: dict[str, str] | None = None) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    code = main(argv, environ=environ or {}, out=out, err=err)
    return code, out.getvalue(), err.getvalue()


def _write(path: Path, data: object) -> Path:
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    return path


@pytest.fixture
def installation(tmp_path: Path) -> dict[str, str]:
    """An environment naming a complete installation file (the built-in one chooses no model)."""
    return {"AI_REVIEW_DEFAULTS_FILE": str(_write(tmp_path / "installation.yaml", defaults_data()))}


# ── config validate ──────────────────────────────────────────────────────────


def test_the_builtin_template_is_refused_because_it_chooses_no_model() -> None:
    code, out, err = _run(["config", "validate", str(BUILTIN)])
    assert (code, out) == (EXIT_INVALID, "")
    assert "'model' is required: no model is chosen by default" in err


def test_validate_a_complete_installation_file(installation: dict[str, str]) -> None:
    code, out, err = _run(["config", "validate", installation["AI_REVIEW_DEFAULTS_FILE"]])
    assert (code, err) == (EXIT_OK, "")
    assert "valid defaults file" in out


def test_validate_reports_field_and_line(tmp_path: Path) -> None:
    path = _write(tmp_path / "defaults.yaml", changed(defaults_data(), ("gate", "mode"), "strict"))
    code, out, err = _run(["config", "validate", str(path)])
    assert code == EXIT_INVALID and out == ""
    line = next(
        n for n, text in enumerate(path.read_text(encoding="utf-8").splitlines(), 1) if "mode: strict" in text
    )
    assert f"line {line}: 'gate.mode' must be 'blocking' or 'advisory'" in err


def test_project_file_is_recognised_by_its_name(tmp_path: Path) -> None:
    path = _write(tmp_path / "ai-review-rules.yaml", {"version": 1, "budget": {}})
    code, _, err = _run(["config", "validate", str(path)])
    assert code == EXIT_INVALID
    assert "'budget' may only be set in defaults.yaml" in err


def test_project_file_name_follows_the_environment(tmp_path: Path) -> None:
    path = _write(tmp_path / "review.yaml", {"version": 1, "enabled": True})
    code, out, _ = _run(["config", "validate", str(path)], {"AI_REVIEW_PROJECT_FILE": "review.yaml"})
    assert code == EXIT_OK and "valid project file" in out


def test_kind_can_be_given(tmp_path: Path) -> None:
    path = _write(tmp_path / "anything.yaml", {"version": 1, "enabled": True})
    assert _run(["config", "validate", str(path)])[0] == EXIT_INVALID  # read as defaults: sections missing
    assert _run(["config", "validate", str(path), "--kind", "project"])[0] == EXIT_OK


def test_validate_a_missing_file(tmp_path: Path) -> None:
    code, _, err = _run(["config", "validate", str(tmp_path / "nope.yaml")])
    assert code == EXIT_INVALID
    assert "does not exist" in err


# ── config show ──────────────────────────────────────────────────────────────


# ── config init ──────────────────────────────────────────────────────────────


def test_init_prints_a_valid_file_for_the_chosen_model(tmp_path: Path) -> None:
    code, out, err = _run(["config", "init", "--adapter", "gemini", "--model", "g-1"])
    assert (code, err) == (EXIT_OK, "")
    path = tmp_path / "printed.yaml"
    path.write_bytes(out.encode())
    assert _run(["config", "validate", str(path)])[0] == EXIT_OK
    assert yaml.safe_load(out)["model"]["connection"] == {"api_key_env": "AI_REVIEW_MODEL_API_KEY"}


def test_init_writes_a_new_file_and_names_the_variable_to_set(tmp_path: Path) -> None:
    path = tmp_path / "defaults.yaml"
    code, out, err = _run(["config", "init", "--adapter", "openai", "--model", "m", "--output", str(path)])
    assert (code, err) == (EXIT_OK, "")
    assert out.splitlines() == [
        f"{path}: written for the openai adapter, model m",
        "set before running ai-review: AI_REVIEW_MODEL_API_KEY",
    ]
    assert b"\r" not in path.read_bytes() and yaml.safe_load(path.read_bytes())["model"]["model"] == "m"


def test_init_never_overwrites_a_file(tmp_path: Path) -> None:
    path = tmp_path / "defaults.yaml"
    path.write_bytes(b"mine\n")
    code, out, err = _run(["config", "init", "--adapter", "openai", "--model", "m", "--output", str(path)])
    assert (code, out) == (EXIT_ENVIRONMENT, "") and "already exists: not overwritten" in err
    assert path.read_bytes() == b"mine\n"


def test_init_names_an_option_the_adapter_needs(tmp_path: Path) -> None:
    path = tmp_path / "defaults.yaml"
    code, out, err = _run(["config", "init", "--adapter", "bedrock", "--model", "m", "--output", str(path)])
    assert (code, out) == (EXIT_ENVIRONMENT, "")
    assert "ai-review config init: --region is required for the bedrock adapter" in err
    assert not path.exists()


@pytest.mark.parametrize(
    "argv",
    [["--model", "m"], ["--adapter", "openai"], ["--adapter", "llama", "--model", "m"]],
    ids=["no-adapter", "no-model", "unknown-adapter"],
)
def test_init_usage_errors_exit_2(argv: list[str]) -> None:
    with pytest.raises(SystemExit) as caught:
        main(["config", "init", *argv], environ={}, out=io.StringIO(), err=io.StringIO())
    assert caught.value.code == 2


def test_show_needs_the_installation_settings() -> None:
    code, out, err = _run(["config", "show"])
    assert (code, out) == (EXIT_INVALID, "")
    assert "needs the installation's settings: give --defaults FILE or set AI_REVIEW_DEFAULTS_FILE" in err


def test_show_the_tier_1_settings_from_the_variables() -> None:
    variables = {"AI_REVIEW_MODEL_ADAPTER": "openai", "AI_REVIEW_MODEL": "gpt-x"}
    code, out, err = _run(["config", "show"], {**variables, "AI_REVIEW_MAX_INPUT_TOKENS": "5000"})
    assert (code, err) == (EXIT_OK, "")
    shown = yaml.safe_load(out)
    assert (shown["model"]["adapter"], shown["model"]["model"]) == ("openai", "gpt-x")
    assert shown["enabled"] is True and shown["budget"]["per_review"]["max_input_tokens"] == 5000


def test_show_names_a_wrong_tier_1_variable() -> None:
    code, out, err = _run(["config", "show"], {"AI_REVIEW_MODEL_ADAPTER": "openai", "AI_REVIEW_MODEL": "m",
                                                "AI_REVIEW_MODEL_REGION": "eu-central-1"})  # fmt: skip
    assert (code, out) == (EXIT_ENVIRONMENT, "")
    assert err.splitlines() == ["AI_REVIEW_MODEL_REGION does not apply to the openai adapter"]


def test_show_the_installation_file(installation: dict[str, str]) -> None:
    code, out, err = _run(["config", "show"], installation)
    assert (code, err) == (EXIT_OK, "")
    shown = yaml.safe_load(out)
    assert shown["model"]["adapter"] == TEST_MODEL["adapter"]
    assert shown["enabled"] is False
    assert shown["triggers"]["pipeline"] == "until_clear"


def test_show_applies_project_and_overrides(tmp_path: Path, installation: dict[str, str]) -> None:
    project = _write(
        tmp_path / "ai-review-rules.yaml", {"version": 1, "enabled": True, "gate": {"mode": "advisory"}}
    )
    code, out, _ = _run(
        ["config", "show", "--project-file", str(project), "--label", "ai-review::skip", "--full"],
        installation,
    )
    shown = yaml.safe_load(out)
    assert code == EXIT_OK
    assert (shown["enabled"], shown["gate"]["mode"], shown["skip"], shown["full"]) == (
        True,
        "advisory",
        True,
        True,
    )


def test_show_uses_the_defaults_file_from_the_environment(tmp_path: Path) -> None:
    defaults = _write(tmp_path / "custom.yaml", changed(defaults_data(), ("gate", "fail_on"), "high"))
    _, out, _ = _run(["config", "show"], {"AI_REVIEW_DEFAULTS_FILE": str(defaults)})
    assert yaml.safe_load(out)["gate"]["fail_on"] == "high"
    other = _write(tmp_path / "other.yaml", changed(defaults_data(), ("gate", "fail_on"), "medium"))
    _, out, _ = _run(["config", "show", "--defaults", str(other)], {"AI_REVIEW_DEFAULTS_FILE": str(defaults)})
    assert yaml.safe_load(out)["gate"]["fail_on"] == "medium"  # the option wins


def test_show_with_an_invalid_project_file(tmp_path: Path, installation: dict[str, str]) -> None:
    project = _write(tmp_path / "ai-review-rules.yaml", {"version": 1, "gate": {"mode": "strict"}})
    code, out, err = _run(["config", "show", "--project-file", str(project)], installation)
    assert (code, out) == (EXIT_INVALID, "")
    assert "'gate.mode'" in err


def test_show_never_prints_secret_values(installation: dict[str, str]) -> None:
    _, out, _ = _run(
        ["config", "show"],
        {**installation, "ANTHROPIC_API_KEY": "sk-ant-marker-value", "GITLAB_API_TOKEN": "glpat-x"},
    )
    assert "sk-ant-marker-value" not in out and "glpat-x" not in out
    assert "ANTHROPIC_API_KEY" in out  # the name, not the value


# ── environment and usage problems ───────────────────────────────────────────


def test_invalid_environment_exits_2() -> None:
    code, _, err = _run(["config", "show"], {"LOG_LEVEL": "loud"})
    assert code == EXIT_ENVIRONMENT
    assert "LOG_LEVEL" in err


def test_missing_env_file_exits_2(tmp_path: Path) -> None:
    code, _, err = _run(["config", "show"], {"AI_REVIEW_ENV_FILE": str(tmp_path / "missing")})
    assert code == EXIT_ENVIRONMENT
    assert "AI_REVIEW_ENV_FILE" in err


@pytest.mark.parametrize("argv", [[], ["config"], ["config", "validate"], ["nonsense"]])
def test_usage_errors_exit_2(argv: list[str]) -> None:
    with pytest.raises(SystemExit) as caught:
        main(argv, environ={}, out=io.StringIO(), err=io.StringIO())
    assert caught.value.code == 2


def test_version(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as caught:
        main(["--version"], environ={})
    assert caught.value.code == 0
    assert capsys.readouterr().out.startswith("ai-review ")
