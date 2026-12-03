"""CLI: ``ai-review config validate`` and ``ai-review config show`` (design §3.3; test plan §3, CLI row)."""

import argparse
import io
from pathlib import Path

import pytest
import yaml

from ai_review.cli import EXIT_ENVIRONMENT, EXIT_INVALID, EXIT_OK, build_parser, main
from tests.unit.config.helpers import changed, defaults_data

BUILTIN = Path(__file__).resolve().parents[2] / "ai_review" / "adapters" / "config" / "defaults.yaml"


def _run(argv: list[str], environ: dict[str, str] | None = None) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    code = main(argv, environ=environ or {}, out=out, err=err)
    return code, out.getvalue(), err.getvalue()


def _write(path: Path, data: object) -> Path:
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    return path


# ── config validate ──────────────────────────────────────────────────────────


def test_validate_the_builtin_defaults() -> None:
    code, out, err = _run(["config", "validate", str(BUILTIN)])
    assert (code, err) == (EXIT_OK, "")
    assert "valid defaults file" in out


def test_validate_reports_field_and_line(tmp_path: Path) -> None:
    path = tmp_path / "defaults.yaml"
    text = BUILTIN.read_text(encoding="utf-8").replace("mode: blocking", "mode: strict")
    path.write_text(text, encoding="utf-8")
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


def test_show_the_builtin_defaults() -> None:
    code, out, err = _run(["config", "show"])
    assert (code, err) == (EXIT_OK, "")
    shown = yaml.safe_load(out)
    assert shown["model"]["adapter"] == "anthropic"
    assert shown["enabled"] is False
    assert shown["triggers"]["pipeline"] == "until_clear"


def test_show_applies_project_and_overrides(tmp_path: Path) -> None:
    project = _write(
        tmp_path / "ai-review-rules.yaml", {"version": 1, "enabled": True, "gate": {"mode": "advisory"}}
    )
    code, out, _ = _run(
        ["config", "show", "--project-file", str(project), "--label", "ai-review::skip", "--full"]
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


def test_show_with_an_invalid_project_file(tmp_path: Path) -> None:
    project = _write(tmp_path / "ai-review-rules.yaml", {"version": 1, "gate": {"mode": "strict"}})
    code, out, err = _run(["config", "show", "--project-file", str(project)])
    assert (code, out) == (EXIT_INVALID, "")
    assert "'gate.mode'" in err


def test_show_never_prints_secret_values() -> None:
    _, out, _ = _run(
        ["config", "show"], {"ANTHROPIC_API_KEY": "sk-ant-marker-value", "GITLAB_API_TOKEN": "glpat-x"}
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


def _actions(parser: argparse.ArgumentParser, prefix: str = "") -> list[tuple[str, argparse.Action]]:
    found = []
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for name, sub in action.choices.items():
                found.extend(_actions(sub, f"{prefix}{name} "))
        elif not isinstance(action, argparse._HelpAction):
            found.append((prefix, action))
    return found


def test_every_option_has_a_help_text() -> None:
    # needed by the README generator (design §11)
    missing = [f"{prefix}{action.dest}" for prefix, action in _actions(build_parser()) if not action.help]
    assert missing == []
    assert len(_actions(build_parser())) >= 6
