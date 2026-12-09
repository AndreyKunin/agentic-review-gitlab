"""Secrets end to end through the commands (plan step 16 part B; design §8.8): ``ai-review secrets check``,
``serve`` refusing to start, Tier 1 refusing a store, and children getting their secrets only on stdin."""

import io
import json
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

from ai_review.adapters.config.schema import validate_defaults
from ai_review.adapters.config.variables import settings_from_variables
from ai_review.application.supervisor import SubprocessLauncher, spec_message
from ai_review.cli import EXIT_ENVIRONMENT, EXIT_OK, main, serve_main
from ai_review.domain.secrets import SecretValue
from tests.unit.config.helpers import complete_defaults, defaults_data

TOKEN = "glpat-" + "cli0secret0value0001"
SERVICE = {
    "GITLAB_URL": "https://gitlab.example",
    "GITLAB_API_TOKEN": TOKEN,
    "GITLAB_WEBHOOK_SECRET": "hook",
    "ANTHROPIC_API_KEY": "sk-ant-" + "cli-value-abcdefghijklmnopqrstu",
    "AI_REVIEW_ADMINS": "ops",
}


@pytest.fixture(autouse=True)
def _installation_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The service's seed: required (the built-in file has no model); a test may replace it."""
    path = tmp_path / "installation.yaml"
    path.write_bytes(yaml.safe_dump(defaults_data()).encode())
    monkeypatch.setitem(SERVICE, "AI_REVIEW_DEFAULTS_FILE", str(path))


def _defaults_file(tmp_path: Path, secrets: dict[str, Any]) -> Path:
    data = defaults_data()
    data["secrets"] = secrets
    path = tmp_path / "defaults.yaml"
    path.write_bytes(yaml.safe_dump(data, sort_keys=False).encode())
    return path


def _check(environ: dict[str, str]) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    code = main(["secrets", "check"], environ=environ, out=out, err=err)
    return code, out.getvalue(), err.getvalue()


def test_secrets_check_lists_each_name_and_never_a_value() -> None:
    code, out, err = _check(SERVICE)
    assert code == EXIT_OK and err == ""
    assert out.splitlines() == [
        "secrets (environment): GITLAB_API_TOKEN ok",
        "secrets (environment): GITLAB_WEBHOOK_SECRET ok",
        "secrets (environment): ANTHROPIC_API_KEY ok",
        "secrets (environment): GITLAB_READ_TOKEN not set (optional)",
    ]
    assert TOKEN not in out


@pytest.mark.skipif(sys.platform == "win32", reason="the directory is a container (POSIX) path")
def test_secrets_check_names_every_problem(tmp_path: Path) -> None:
    mounted = tmp_path / "mounted"
    mounted.mkdir()
    (mounted / "GITLAB_API_TOKEN").write_bytes(TOKEN.encode())
    (mounted / "GITLAB_WEBHOOK_SECRET").write_bytes(b"")
    path = _defaults_file(tmp_path, {"provider": "kubernetes", "kubernetes": {"directory": "/run/s"}})
    text = path.read_bytes().decode().replace("/run/s", mounted.as_posix())
    path.write_bytes(text.encode())
    code, out, err = _check({"AI_REVIEW_DEFAULTS_FILE": str(path)})
    assert code == EXIT_ENVIRONMENT and out == ""
    assert err.splitlines() == [
        "secrets (kubernetes): GITLAB_WEBHOOK_SECRET is empty",
        "secrets (kubernetes): ANTHROPIC_API_KEY is missing",
    ]


def test_secrets_check_refuses_a_secret_in_two_places(tmp_path: Path) -> None:
    path = _defaults_file(tmp_path, {"provider": "kubernetes", "kubernetes": {"directory": "/run/ai-review"}})
    code, _, err = _check({"AI_REVIEW_DEFAULTS_FILE": str(path), "GITLAB_API_TOKEN": TOKEN})
    assert code == EXIT_ENVIRONMENT
    assert "secrets (kubernetes): GITLAB_API_TOKEN is set in the environment too; remove it there" in err
    assert TOKEN not in err


def test_an_invalid_defaults_file_stops_the_check(tmp_path: Path) -> None:
    path = _defaults_file(tmp_path, {"provider": "vault"})
    code, _, err = _check({"AI_REVIEW_DEFAULTS_FILE": str(path)})
    assert code == EXIT_ENVIRONMENT and "'secrets.vault' is required when secrets.provider is vault" in err


def test_serve_does_not_start_without_its_secrets(capsys: pytest.CaptureFixture[str]) -> None:
    environ = {k: v for k, v in SERVICE.items() if k != "GITLAB_WEBHOOK_SECRET"}
    environ["AI_REVIEW_ALLOW_UNSANDBOXED"] = "1"  # a unit test is no hardened container
    assert serve_main(environ) == EXIT_ENVIRONMENT
    assert "secrets (environment): GITLAB_WEBHOOK_SECRET is missing" in capsys.readouterr().err


def test_tier_1_reads_only_the_environment() -> None:
    """A Tier 1 job's secrets are CI/CD variables: its settings have no other secret provider to choose."""
    settings = settings_from_variables(
        {"AI_REVIEW_MODEL_ADAPTER": "openai", "AI_REVIEW_MODEL": "m", "AI_REVIEW_MODEL_API_KEY": "k"}
    )
    assert settings.secrets.provider == "environment"


# ── children: secrets on stdin, never in their environment ──────────────────


def test_the_first_line_carries_the_spec_and_its_secrets() -> None:
    from ai_review.application.review_process import JobSpec

    spec = JobSpec(review_id="r", attempt_no=1, project_id=1, mr_iid=1, head_sha="a" * 40,
                   effective_config={}, max_workspace_bytes=1)  # fmt: skip
    message = spec_message(spec, {"GITLAB_API_TOKEN": SecretValue(TOKEN)})
    assert message["secrets"] == {"GITLAB_API_TOKEN": TOKEN} and message["review_id"] == "r"
    assert JobSpec.model_validate(message).secrets["GITLAB_API_TOKEN"].get_secret_value() == TOKEN


async def test_a_child_is_started_without_the_secret_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GITLAB_API_TOKEN", TOKEN)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "key")
    monkeypatch.setenv("SOMETHING_ELSE", "kept")
    script = "import json, os, sys; sys.stdout.write(json.dumps(dict(os.environ)) + '\\n')"
    launcher = SubprocessLauncher(
        [sys.executable, "-c", script], hidden=("GITLAB_API_TOKEN", "ANTHROPIC_API_KEY")
    )
    child = await launcher.start("job", tmp_path)
    lines = [line async for line in child.messages()]
    await child.wait()
    (environment,) = lines
    assert "GITLAB_API_TOKEN" not in environment and "ANTHROPIC_API_KEY" not in environment
    assert environment["SOMETHING_ELSE"] == "kept" and environment["AI_REVIEW_WORK_DIR"] == str(tmp_path)
    assert TOKEN not in json.dumps(environment)


def test_the_hidden_names_are_every_secret_of_the_service() -> None:
    from ai_review.adapters.secrets.registry import hidden_names

    names = hidden_names(validate_defaults(complete_defaults()))
    assert set(names) == {
        "GITLAB_API_TOKEN",
        "GITLAB_WEBHOOK_SECRET",
        "GITLAB_READ_TOKEN",
        "ANTHROPIC_API_KEY",
        "GITLAB_TOKEN",
    }
