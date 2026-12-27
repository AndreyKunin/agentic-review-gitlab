"""How ``ai-review serve`` starts (user decision 2026-12-12: no reconfiguration while it runs): it reads
AI_REVIEW_DEFAULTS_FILE once, checks it with its secrets and environment, and records which file it runs with.
A change is a restart (the setup scripts' --upgrade). The service itself (``_run_service``) is replaced by a
recorder."""

import asyncio
import sqlite3
from pathlib import Path
from typing import Any

import httpx
import httpx2
import pytest
import yaml

from ai_review import cli, sandbox
from ai_review.adapters.config.schema import LocalDefaultsFile
from ai_review.http.app import create_local_app
from ai_review.http.in_flight import InFlight
from tests.unit.config.helpers import defaults_data, local_defaults_data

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


# ── Tier 3 (design §2.1; plan T0): no model, no review processes, no webhooks ──

TIER3_ENVIRON = {
    "GITLAB_URL": "https://gitlab.example",
    "GITLAB_API_TOKEN": "token",
    "AI_REVIEW_SIGNING_KEY": "s" * 32,
}


@pytest.fixture
def ran_local(monkeypatch: pytest.MonkeyPatch) -> list[tuple[int, Any]]:
    seen: list[tuple[int, Any]] = []

    async def run_local_service(environ: Any, store: Any, revision: int, prepared: Any) -> int:
        seen.append((revision, prepared))
        return cli.EXIT_OK

    async def run_service(environ: Any, store: Any, revision: int, prepared: Any) -> int:
        raise AssertionError("a Tier 3 installation never starts the Tier 2 service")

    monkeypatch.setattr(cli, "_run_local_service", run_local_service)
    monkeypatch.setattr(cli, "_run_service", run_service)
    return seen


def _tier3_environ(tmp_path: Path) -> dict[str, str]:
    path = tmp_path / "defaults.yaml"
    path.write_bytes(yaml.safe_dump(local_defaults_data()).encode())
    return {**TIER3_ENVIRON, "AI_REVIEW_DATA_DIR": str(tmp_path), "AI_REVIEW_DEFAULTS_FILE": str(path)}


async def test_u_t3_srv_01_a_tier3_service_starts_without_a_model_and_records_its_file(
    tmp_path: Path, ran_local: list[tuple[int, Any]]
) -> None:
    assert await cli._serve(_tier3_environ(tmp_path)) == cli.EXIT_OK
    ((revision, prepared),) = ran_local
    assert revision == 1 and isinstance(prepared.defaults, LocalDefaultsFile)
    assert {k: v.reveal() for k, v in prepared.secrets.items()} == {
        "GITLAB_API_TOKEN": "token", "AI_REVIEW_SIGNING_KEY": "s" * 32
    }  # fmt: skip
    assert _revisions(tmp_path) == [(1, "active")]


async def test_u_t3_srv_01_a_tier3_service_without_its_signing_key_does_not_start(
    tmp_path: Path, ran_local: list[tuple[int, Any]], capsys: pytest.CaptureFixture[str]
) -> None:
    environ = {k: v for k, v in _tier3_environ(tmp_path).items() if k != "AI_REVIEW_SIGNING_KEY"}
    assert await cli._serve(environ) == cli.EXIT_ENVIRONMENT
    assert ran_local == [] and "AI_REVIEW_SIGNING_KEY" in capsys.readouterr().err


async def test_u_t3_srv_02_03_the_tier3_app_answers_its_probes_and_nothing_of_tier2() -> None:
    ready = [False]
    transport = httpx.ASGITransport(app=create_local_app(ready=lambda: ready[0]))
    async with httpx.AsyncClient(transport=transport, base_url="http://service") as client:
        assert (await client.get("/healthz")).json() == {"status": "ok"}
        assert (await client.get("/readyz")).status_code == 503
        ready[0] = True
        assert (await client.get("/readyz")).json() == {"status": "ready"}
        assert (await client.post("/v1/gitlab-events", json={})).status_code == 404  # no webhooks (SRV-02)
        gate_check = "/v1/projects/1/merge-requests/1/gate-checks"
        assert (await client.post(gate_check, json={})).status_code == 404  # no reviewing gate check (SRV-03)
        assert (await client.get("/v1/openapi.json")).status_code == 404  # no REST in Tier 3 (design §5.8)


async def test_t5_the_tier3_service_serves_the_mcp_endpoint_behind_the_sign_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Plan T5: the real start builds the MCP endpoint, runs it while serving, and asks for a token first."""
    seen: list[httpx2.Response] = []

    class Served:
        def __init__(self, config: Any) -> None:
            self.app = config.app
            self.should_exit = False

        async def serve(self) -> None:  # uvicorn's place: one request, then the start returns
            transport = httpx2.ASGITransport(app=self.app)
            async with httpx2.AsyncClient(transport=transport, base_url="https://review.example") as client:
                seen.append(await client.post("/mcp", json={}))
                seen.append(await client.get("/.well-known/oauth-protected-resource/mcp"))

    monkeypatch.setattr(cli, "_Server", Served)
    assert await cli._serve(_tier3_environ(tmp_path)) == cli.EXIT_OK
    challenge, metadata = seen
    assert challenge.status_code == 401
    assert challenge.headers["www-authenticate"].startswith(
        'Bearer resource_metadata="https://review.example/'
    )
    assert metadata.json()["authorization_servers"] == ["https://gitlab.example"]


async def _endless(scope: Any, receive: Any, send: Any) -> None:
    """An ASGI app whose one response never ends: an agent's MCP stream, held open for its session."""
    await send(
        {"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"text/event-stream")]}
    )
    await send({"type": "http.response.body", "body": b": open\n\n", "more_body": True})
    await asyncio.Event().wait()


async def test_u_t3_srv_05_a_stop_does_not_wait_for_an_agents_open_stream(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An agent keeps its MCP stream open for its whole session. A stop waits for open connections only
    ``SHUTDOWN_GRACE_S``, then closes them: before, it waited until the platform killed the container (Docker
    Compose: 5 minutes) on every upgrade while any developer had an agent open (found 2026-12-25)."""
    monkeypatch.setattr(cli, "SHUTDOWN_GRACE_S", 1)
    server = cli._local_server(_endless, port=0, log_level="warning", host="127.0.0.1")
    serving = asyncio.create_task(server.serve())
    async with asyncio.timeout(5):
        while not server.started:  # noqa: ASYNC110 - uvicorn tells it only by this flag
            await asyncio.sleep(0.01)
    port = server.servers[0].sockets[0].getsockname()[1]
    async with httpx.AsyncClient() as client, client.stream("GET", f"http://127.0.0.1:{port}/mcp") as stream:
        assert stream.status_code == 200
        server.should_exit = True  # what SIGTERM does (_serve_until_sigterm)
        async with asyncio.timeout(5):  # the grace period and a margin, far below the platform's limit
            await serving


def _slow_call(calls: InFlight, seconds: float) -> Any:
    """An ASGI app whose one request is a tool call that takes ``seconds``, a publish for example."""

    async def app(scope: Any, receive: Any, send: Any) -> None:
        async with calls.call():
            await asyncio.sleep(seconds)
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"published"})

    return app


async def _started(server: cli._Server) -> int:
    async with asyncio.timeout(5):
        while not server.started:  # noqa: ASYNC110 - uvicorn tells it only by this flag
            await asyncio.sleep(0.01)
    return int(server.servers[0].sockets[0].getsockname()[1])


async def test_u_t3_srv_06_a_stop_lets_a_running_tool_call_finish(monkeypatch: pytest.MonkeyPatch) -> None:
    """The review of the Tier 3 MR, 2026-12-25: a stop cut every connection after ``SHUTDOWN_GRACE_S``, so a
    publish still running was cancelled, leaving its threads without the summary note. A stop now waits for
    the running tool calls first (at most ``STOP_DRAIN_S``), then closes the idle streams."""
    monkeypatch.setattr(cli, "SHUTDOWN_GRACE_S", 1)
    calls = InFlight()
    server = cli._local_server(_slow_call(calls, 2.5), port=0, log_level="warning", host="127.0.0.1")
    serving = asyncio.create_task(server.serve())
    port = await _started(server)
    async with httpx.AsyncClient() as client:
        request = asyncio.create_task(client.post(f"http://127.0.0.1:{port}/mcp"))
        async with asyncio.timeout(5):
            while not calls.running:  # noqa: ASYNC110 - the call has started
                await asyncio.sleep(0.01)
        stopping = asyncio.create_task(cli._stop_when_idle(server, calls))  # what SIGTERM starts
        response = await request
    assert (response.status_code, response.text) == (200, "published")
    async with asyncio.timeout(5):
        await stopping
        await serving


async def test_u_t3_srv_07_a_stop_waits_for_a_tool_call_at_most_stop_drain_s(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A call that does not end does not hold the stop until the platform kills the container."""
    monkeypatch.setattr(cli, "SHUTDOWN_GRACE_S", 1)
    monkeypatch.setattr(cli, "STOP_DRAIN_S", 0.5)
    calls = InFlight()
    server = cli._local_server(_slow_call(calls, 3600), port=0, log_level="warning", host="127.0.0.1")
    serving = asyncio.create_task(server.serve())
    port = await _started(server)
    async with httpx.AsyncClient() as client:
        request = asyncio.create_task(client.post(f"http://127.0.0.1:{port}/mcp"))
        async with asyncio.timeout(5):
            while not calls.running:  # noqa: ASYNC110 - the call has started
                await asyncio.sleep(0.01)
        async with asyncio.timeout(5):
            await cli._stop_when_idle(server, calls)
            await serving
        request.cancel()


def test_u_t3_srv_04_a_tier3_service_outside_its_hardened_container_reads_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ran_local: list[tuple[int, Any]]
) -> None:
    monkeypatch.setattr(sandbox, "check", lambda environ, strict: sandbox.Verdict(False, ("not sandboxed",)))
    assert cli.serve_main(_tier3_environ(tmp_path)) == cli.EXIT_ENVIRONMENT
    assert ran_local == [] and not (tmp_path / "ai-review.db").exists()


def test_the_plain_http_switch_is_read_from_the_environment_and_warned_about(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Tests only: production is HTTPS only (user decision 2026-12-21)."""
    assert cli.plain_http_allowed({"AI_REVIEW_ALLOW_PLAIN_HTTP": "1"}) is True
    assert "tests only" in capsys.readouterr().err
    for value in ("", "0", "yes", "true"):
        assert cli.plain_http_allowed({"AI_REVIEW_ALLOW_PLAIN_HTTP": value}) is False
    assert cli.plain_http_allowed({}) is False
