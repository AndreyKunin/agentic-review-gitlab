"""How ``ai-review serve`` starts with a configuration revision (plan step 16 part A; design §5.4): the seed
at first start, a pending revision, the roll-back of one that fails (F-CFG-04 at unit level), and the
re-execution after a change. The service itself (``_run_service``) is replaced by a recorder."""

import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

from ai_review import cli
from ai_review.adapters.config.store import ConfigFiles, digest
from ai_review.adapters.state.sqlite import SqliteStateStore
from ai_review.ports.state import ConfigStatus, NewConfigRevision
from tests.unit.config.helpers import defaults_data

ENVIRON = {
    "GITLAB_URL": "https://gitlab.example",
    "GITLAB_API_TOKEN": "token",
    "GITLAB_WEBHOOK_SECRET": "hook",
    "ANTHROPIC_API_KEY": "key",
    "AI_REVIEW_ADMINS": "ops",
}


@pytest.fixture
def ran(monkeypatch: pytest.MonkeyPatch) -> list[tuple[int, Any]]:
    seen: list[tuple[int, Any]] = []

    async def run_service(environ: Any, store: Any, files: Any, revision: int, prepared: Any) -> int:
        seen.append((revision, prepared))
        return cli.EXIT_OK

    monkeypatch.setattr(cli, "_run_service", run_service)
    return seen


def _environ(tmp_path: Path, **extra: str) -> dict[str, str]:
    """The service's environment, with the seed an installation must give (the built-in file has none)."""
    seed = tmp_path / "seed.yaml"
    if not seed.exists():
        seed.write_bytes(yaml.safe_dump(defaults_data()).encode())
    return {**ENVIRON, "AI_REVIEW_DATA_DIR": str(tmp_path), "AI_REVIEW_DEFAULTS_FILE": str(seed), **extra}


async def _statuses(tmp_path: Path) -> dict[int, ConfigStatus]:
    async with SqliteStateStore(tmp_path / "ai-review.db") as store:
        return {r.revision: r.status for r in await store.config_revisions()}


async def _pending(tmp_path: Path, content: bytes) -> int:
    async with SqliteStateStore(tmp_path / "ai-review.db") as store:
        number = await store.add_config_revision(
            NewConfigRevision(content_sha256=digest(content), submitted_by="ops")
        )
    ConfigFiles(tmp_path).write(number, content)
    return number


async def test_the_first_start_takes_the_seed(tmp_path: Path, ran: list[tuple[int, Any]]) -> None:
    assert await cli._serve(_environ(tmp_path)) == cli.EXIT_OK
    ((revision, prepared),) = ran
    assert revision == 1 and prepared.defaults.version == 1
    assert {k: v.reveal() for k, v in prepared.secrets.items()} == {
        "GITLAB_API_TOKEN": "token", "GITLAB_WEBHOOK_SECRET": "hook", "ANTHROPIC_API_KEY": "key"
    }  # fmt: skip
    assert await _statuses(tmp_path) == {1: ConfigStatus.ACTIVE}


async def test_without_a_seed_the_first_start_is_refused_with_the_reason(
    tmp_path: Path, ran: list[tuple[int, Any]], capsys: pytest.CaptureFixture[str]
) -> None:
    environ = {k: v for k, v in _environ(tmp_path).items() if k != "AI_REVIEW_DEFAULTS_FILE"}
    assert await cli._serve(environ) == cli.EXIT_ENVIRONMENT
    assert ran == [] and await _statuses(tmp_path) == {}
    assert cli.SEED_MISSING in capsys.readouterr().err


async def test_a_pending_revision_starts_and_becomes_active(
    tmp_path: Path, ran: list[tuple[int, Any]]
) -> None:
    await cli._serve(_environ(tmp_path))
    data = defaults_data()
    data["budget"]["daily"]["max_input_tokens"] = 40_000_000
    number = await _pending(tmp_path, yaml.safe_dump(data).encode())
    await cli._serve(_environ(tmp_path))
    assert ran[-1][0] == number and ran[-1][1].defaults.budget.daily.max_input_tokens == 40_000_000
    assert await _statuses(tmp_path) == {1: ConfigStatus.SUPERSEDED, number: ConfigStatus.ACTIVE}


async def test_f_cfg_04_a_revision_that_cannot_start_is_rejected_and_the_service_keeps_working(
    tmp_path: Path, ran: list[tuple[int, Any]], capsys: pytest.CaptureFixture[str]
) -> None:
    await cli._serve(_environ(tmp_path))
    data = defaults_data()
    data["secrets"] = {
        "provider": "kubernetes",
        "kubernetes": {"directory": "/nowhere"},
    }  # valid, cannot start
    number = await _pending(tmp_path, yaml.safe_dump(data).encode())
    assert await cli._serve(_environ(tmp_path)) == cli.EXIT_OK
    assert ran[-1][0] == 1  # started with the previous revision
    assert await _statuses(tmp_path) == {1: ConfigStatus.ACTIVE, number: ConfigStatus.REJECTED}
    async with SqliteStateStore(tmp_path / "ai-review.db") as store:
        rejected = next(r for r in await store.config_revisions() if r.revision == number)
    assert rejected.error is not None and "secrets (kubernetes)" in rejected.error["detail"]
    err = capsys.readouterr().err
    assert f"configuration revision {number} rejected; starting with revision 1" in err


async def test_when_even_the_active_revision_cannot_start_the_service_stops(
    tmp_path: Path, ran: list[tuple[int, Any]], capsys: pytest.CaptureFixture[str]
) -> None:
    await cli._serve(_environ(tmp_path))
    environ = {k: v for k, v in _environ(tmp_path).items() if k != "GITLAB_URL"}
    assert await cli._serve(environ) == cli.EXIT_ENVIRONMENT
    assert "configuration revision 1: GITLAB_URL is not set" in capsys.readouterr().err
    assert await _statuses(tmp_path) == {1: ConfigStatus.ACTIVE}  # nothing rejected: the environment is wrong


def test_after_a_change_serve_re_executes_itself_in_place(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def restart(environ: Any) -> int:
        return cli.RESTART

    executed: list[tuple[str, list[str]]] = []

    def execv(path: str, args: list[str]) -> None:
        executed.append((path, args))
        raise SystemExit(0)

    monkeypatch.setattr(cli, "_serve", restart)
    monkeypatch.setattr("ai_review.cli.os.execv", execv)
    with pytest.raises(SystemExit):
        cli.serve_main({**_environ(tmp_path), "AI_REVIEW_ALLOW_UNSANDBOXED": "1"})
    assert executed == [(sys.executable, [sys.executable, "-m", "ai_review.cli", "serve"])]


async def test_secrets_check_uses_the_active_revision(tmp_path: Path, ran: list[tuple[int, Any]]) -> None:
    import io

    await cli._serve(_environ(tmp_path))
    data = defaults_data()
    data["secrets"] = {"provider": "kubernetes", "kubernetes": {"directory": "/nowhere"}}
    async with SqliteStateStore(tmp_path / "ai-review.db") as store:
        number = await store.add_config_revision(
            NewConfigRevision(
                content_sha256=digest(content := yaml.safe_dump(data).encode()), submitted_by="ops"
            )
        )
        ConfigFiles(tmp_path).write(number, content)
        await store.activate_config_revision(number)
    out, err = io.StringIO(), io.StringIO()
    environ = {
        k: v for k, v in _environ(tmp_path).items() if not k.startswith(("GITLAB_API", "GITLAB_WEB", "ANTH"))
    }
    assert (
        await __import__("asyncio").to_thread(cli.secrets_check_main, environ, out, err)
        == cli.EXIT_ENVIRONMENT
    )
    assert "secrets (kubernetes): provider directory /nowhere does not exist" in err.getvalue()
