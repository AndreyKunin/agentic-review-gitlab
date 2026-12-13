"""How ``ai-review serve`` starts (user decision 2026-12-12: no reconfiguration while it runs): it reads
AI_REVIEW_DEFAULTS_FILE once, checks it with its secrets and environment, and records which file it runs with.
A change is a restart (the setup scripts' --upgrade). The service itself (``_run_service``) is replaced by a
recorder."""

import sqlite3
from pathlib import Path
from typing import Any

import pytest
import yaml

from ai_review import cli
from tests.unit.config.helpers import defaults_data

ENVIRON = {
    "GITLAB_URL": "https://gitlab.example",
    "GITLAB_API_TOKEN": "token",
    "GITLAB_WEBHOOK_SECRET": "hook",
    "ANTHROPIC_API_KEY": "key",
}


@pytest.fixture
def ran(monkeypatch: pytest.MonkeyPatch) -> list[tuple[int, Any]]:
    seen: list[tuple[int, Any]] = []

    async def run_service(environ: Any, store: Any, revision: int, prepared: Any) -> int:
        seen.append((revision, prepared))
        return cli.EXIT_OK

    monkeypatch.setattr(cli, "_run_service", run_service)
    return seen


def _environ(tmp_path: Path, data: dict[str, Any] | None = None) -> dict[str, str]:
    path = tmp_path / "defaults.yaml"
    path.write_bytes(yaml.safe_dump(data or defaults_data()).encode())
    return {**ENVIRON, "AI_REVIEW_DATA_DIR": str(tmp_path), "AI_REVIEW_DEFAULTS_FILE": str(path)}


def _revisions(tmp_path: Path) -> list[tuple[int, str]]:
    db = sqlite3.connect(tmp_path / "ai-review.db")
    try:
        return db.execute("SELECT revision, status FROM config_revisions ORDER BY revision").fetchall()
    finally:
        db.close()


async def test_the_service_starts_with_its_defaults_file_and_records_it(
    tmp_path: Path, ran: list[tuple[int, Any]]
) -> None:
    assert await cli._serve(_environ(tmp_path)) == cli.EXIT_OK
    ((revision, prepared),) = ran
    assert revision == 1 and prepared.defaults.version == 1
    assert {k: v.reveal() for k, v in prepared.secrets.items()} == {
        "GITLAB_API_TOKEN": "token", "GITLAB_WEBHOOK_SECRET": "hook", "ANTHROPIC_API_KEY": "key"
    }  # fmt: skip


async def test_a_restart_with_a_changed_file_runs_with_the_new_one(
    tmp_path: Path, ran: list[tuple[int, Any]]
) -> None:
    await cli._serve(_environ(tmp_path))
    await cli._serve(_environ(tmp_path))  # the same file: the same revision
    data = defaults_data()
    data["budget"]["daily"]["max_input_tokens"] = 40_000_000
    await cli._serve(_environ(tmp_path, data))
    assert [r for r, _ in ran] == [1, 1, 2]
    assert ran[-1][1].defaults.budget.daily.max_input_tokens == 40_000_000
    assert _revisions(tmp_path) == [(1, "superseded"), (2, "active")]


async def test_without_a_defaults_file_the_service_does_not_start(
    tmp_path: Path, ran: list[tuple[int, Any]], capsys: pytest.CaptureFixture[str]
) -> None:
    environ = {k: v for k, v in _environ(tmp_path).items() if k != "AI_REVIEW_DEFAULTS_FILE"}
    assert await cli._serve(environ) == cli.EXIT_ENVIRONMENT
    assert ran == [] and cli.SEED_MISSING in capsys.readouterr().err
    missing = {**_environ(tmp_path), "AI_REVIEW_DEFAULTS_FILE": str(tmp_path / "gone.yaml")}
    assert await cli._serve(missing) == cli.EXIT_ENVIRONMENT
    assert "gone.yaml" in capsys.readouterr().err


async def test_a_file_that_cannot_start_stops_the_service_with_every_problem(
    tmp_path: Path, ran: list[tuple[int, Any]], capsys: pytest.CaptureFixture[str]
) -> None:
    data = defaults_data()
    data["secrets"] = {"provider": "kubernetes", "kubernetes": {"directory": "/nowhere"}}
    assert await cli._serve(_environ(tmp_path, data)) == cli.EXIT_ENVIRONMENT
    assert ran == [] and "configuration: secrets (kubernetes)" in capsys.readouterr().err
    environ = {k: v for k, v in _environ(tmp_path).items() if k != "GITLAB_URL"}
    assert await cli._serve(environ) == cli.EXIT_ENVIRONMENT
    assert "configuration: GITLAB_URL is not set" in capsys.readouterr().err
    assert not (tmp_path / "ai-review.db").exists()  # nothing recorded for a start that did not happen
