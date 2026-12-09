"""``ai-review run`` (Tier 1, plan step 11): the CLI end to end, in process, against both emulators. The
installation's settings are CI/CD variables; the analyser reports come from the pipeline in GitLab."""

import io
import json
import socket
from pathlib import Path
from typing import Any

import httpx
import pytest

from ai_review.ci_job import fork_pipeline
from ai_review.cli import main
from tests.emulators.llm_emu.app import Emulator, create_emulator
from tests.emulators.llm_emu.engine import Fault, Scenario
from tests.support import git_commits
from tests.support.gitlab_world import TOKENS, World
from tests.unit.engine.test_engine_with_emu import SCENARIO

# the Tier 1 settings: the model the job uses, as CI/CD variables
MODEL_VARIABLES = {
    "AI_REVIEW_MODEL_ADAPTER": "openai_compatible",
    "AI_REVIEW_MODEL": "qwen",
    "AI_REVIEW_MODEL_BASE_URL": "http://llm-emu/v1",
    "AI_REVIEW_MODEL_CONTEXT_WINDOW": "32768",
}


@pytest.fixture
def llm() -> Emulator:
    emu = create_emulator()
    emu.state.load_scenario(Scenario.model_validate(SCENARIO))
    return emu


def environ(world: World, served: str, tmp_path: Path, **extra: str) -> dict[str, str]:
    head = world.emu.state.shas(world.mr)[2]
    return {
        "GITLAB_URL": f"http://{served}",
        "GITLAB_API_TOKEN": TOKENS["bot"],
        "AI_REVIEW_WORK_DIR": str(tmp_path / "work"),
        **MODEL_VARIABLES,
        "CI_MERGE_REQUEST_PROJECT_ID": str(world.monorepo.id),
        "CI_MERGE_REQUEST_SOURCE_PROJECT_ID": str(world.monorepo.id),
        "CI_MERGE_REQUEST_IID": str(world.mr.iid),
        "CI_COMMIT_SHA": head,
        "CI_JOB_ID": "777",
    } | extra


async def run(env: dict[str, str], http: httpx.AsyncClient | None, *args: str) -> tuple[int, str, str]:
    import asyncio

    out, err = io.StringIO(), io.StringIO()
    code = await asyncio.to_thread(main, ["run", *args], environ=env, out=out, err=err, http=None)
    # the unit tests run outside the hardened container: Tier 1 only warns about it (test_sandbox.py)
    errors = [line for line in err.getvalue().splitlines(keepends=True) if not line.startswith("sandbox: ")]
    return code, out.getvalue(), "".join(errors)


# The CLI runs its own event loop (asyncio.run), so it gets a fresh client inside: route llm-emu with a
# transport that works across loops.
@pytest.fixture(autouse=True)
def llm_route(llm: Emulator, monkeypatch: pytest.MonkeyPatch) -> None:
    real = httpx.AsyncClient.__init__

    def init(self: httpx.AsyncClient, *args: Any, **kwargs: Any) -> None:
        kwargs.setdefault("mounts", {"http://llm-emu": httpx.ASGITransport(app=llm.api)})
        real(self, *args, **kwargs)

    monkeypatch.setattr(httpx.AsyncClient, "__init__", init)


async def _note(world: World) -> str | None:
    found = [d for d in world.mr.discussions if d.notes[0].body.startswith("<!-- ai-review:summary -->")]
    return found[0].notes[0].body if found else None


async def test_the_gate_job_blocks_then_reuses(
    world: World, served: str, tmp_path: Path, llm: Emulator
) -> None:
    env = environ(world, served, tmp_path)
    code, out, err = await run(env, None)
    assert (code, err) == (1, ""), out
    assert out.startswith("ai-review: full_review — ❌ 1 blocking issue — pipeline failed")
    assert "SQL built by concatenation" in (await _note(world) or "")
    calls = len(llm.state.log)
    code, out, _ = await run(env, None)
    assert (code, out.strip()) == (
        1,
        "ai-review: reused — This commit was already checked by AI review: blocked.",
    )
    assert len(llm.state.log) == calls
    assert not list((tmp_path / "work").iterdir())  # the workspace is gone


async def test_a_fork_pipeline_passes_before_reading_anything(tmp_path: Path) -> None:
    env = {
        "CI_MERGE_REQUEST_PROJECT_ID": "1",
        "CI_MERGE_REQUEST_SOURCE_PROJECT_ID": "2",
    }  # no GitLab, no secrets
    code, out, err = await run(env, None)
    assert (code, err) == (0, "") and out.startswith(
        "ai-review: fork — MRs from forks are reviewed on request"
    )
    assert fork_pipeline(env) and not fork_pipeline({"CI_MERGE_REQUEST_PROJECT_ID": "1"})


async def test_a_missing_setting_is_exit_2(tmp_path: Path) -> None:
    code, _, err = await run({}, None)
    assert code == 2 and "GITLAB_URL is not set" in err and "GITLAB_API_TOKEN is not set" in err


async def test_missing_model_settings_are_exit_2(world: World, served: str, tmp_path: Path) -> None:
    env = environ(world, served, tmp_path)
    del env["AI_REVIEW_MODEL_ADAPTER"], env["AI_REVIEW_MODEL_BASE_URL"]
    code, _, err = await run(env, None)
    assert code == 2 and err.splitlines() == ["AI_REVIEW_MODEL_ADAPTER is not set"]
    env = environ(world, served, tmp_path)
    del env["AI_REVIEW_MODEL_BASE_URL"]
    code, _, err = await run(env, None)
    assert code == 2 and err.splitlines() == [
        "AI_REVIEW_MODEL_BASE_URL is not set (needed by the openai_compatible adapter)"
    ]


async def test_a_defaults_file_is_not_read_in_tier_1(world: World, served: str, tmp_path: Path) -> None:
    """Tier 1's settings are CI/CD variables only: a leftover AI_REVIEW_DEFAULTS_FILE changes nothing."""
    env = environ(world, served, tmp_path, AI_REVIEW_DEFAULTS_FILE=str(tmp_path / "missing.yaml"))
    code, out, err = await run(env, None)
    assert (code, err) == (1, ""), out


async def test_an_invalid_project_file_is_exit_2_with_a_note(
    world: World, served: str, tmp_path: Path, llm: Emulator
) -> None:
    git_commits.commit(
        world.monorepo.repo, "main", {"ai-review-rules.yaml": "version: 1\ngate:\n  mode: strict\n"}
    )
    code, out, _ = await run(environ(world, served, tmp_path), None)
    assert code == 2 and out.startswith(
        "⚠️ AI review not run: ai-review-rules.yaml line 3: 'gate.mode' must be"
    )
    assert llm.state.log == []  # no model call
    note = await _note(world)
    assert note is not None and "AI review not run" in note


async def test_a_dry_run_posts_nothing(world: World, served: str, tmp_path: Path) -> None:
    code, out, _ = await run(environ(world, served, tmp_path), None, "--dry-run")
    assert code == 1
    assert "--- dry run: nothing was posted ---" in out and "new thread on services/pipeline/db.py:2" in out
    assert "summary note:\n### 🤖 AI review" in out
    assert world.mr.discussions == []  # nothing in the MR


async def test_an_on_demand_review_never_blocks(world: World, served: str, tmp_path: Path) -> None:
    code, out, _ = await run(environ(world, served, tmp_path), None, "--on-demand")
    assert code == 0 and "Advisory review" in out
    assert await _note(world) is not None


async def test_the_job_stops_itself_before_its_time_limit(
    world: World, served: str, tmp_path: Path, llm: Emulator
) -> None:
    llm.state.add_faults([Fault.model_validate({"kind": "hang", "times": 100})])
    env = environ(world, served, tmp_path, CI_JOB_TIMEOUT="121")  # leaves 1 s
    code, out, _ = await run(env, None)
    assert code == 2 and out.startswith(
        "⚠️ AI review stopped 2 minutes before the CI job's time limit (reference job-777)."
    )


async def test_an_unreachable_gitlab_is_exit_2(tmp_path: Path) -> None:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    env = {
        "GITLAB_URL": f"http://127.0.0.1:{port}",
        "GITLAB_API_TOKEN": "t",
        **MODEL_VARIABLES,
        "CI_MERGE_REQUEST_PROJECT_ID": "1",
        "CI_MERGE_REQUEST_IID": "1",
    }
    code, out, _ = await run(env, None)
    assert code == 2 and "GitLab did not answer" in out


async def test_the_mr_must_be_named(world: World, served: str, tmp_path: Path) -> None:
    env = environ(world, served, tmp_path)
    del env["CI_MERGE_REQUEST_IID"]
    code, _, err = await run(env, None)
    assert code == 2 and "needs the MR" in err


def _secret_pipeline(world: World, content: bytes | None = None) -> tuple[str, dict[str, str]]:
    """A pipeline of the MR whose secret_detection job found a key: the value and the job's variables."""
    value = "AKIAIOSFODNN7EXAMPLE"
    head = world.emu.state.shas(world.mr)[2]
    report = {
        "scan": {"type": "secret_detection"},
        "vulnerabilities": [
            {
                "name": "AWS access token",
                "raw_source_code_extract": value,
                "location": {"file": "services/pipeline/db.py", "start_line": 1, "commit": {"sha": head}},
            }
        ],
    }
    reports = {"secret_detection": {"secret_detection": content or json.dumps(report).encode()}}
    created = world.emu.state.add_pipeline(world.monorepo, head, reports, world.mr)
    return value, {"CI_PROJECT_ID": str(world.monorepo.id), "CI_PIPELINE_ID": str(created.id)}


async def test_the_reports_come_from_the_pipeline_and_the_secret_never_reaches_the_model(
    world: World, served: str, tmp_path: Path, llm: Emulator
) -> None:
    value, variables = _secret_pipeline(world)
    code, out, err = await run(environ(world, served, tmp_path, **variables), None)
    assert code == 1, out + err
    assert value not in json.dumps([entry["body"] for entry in llm.state.log])
    note = await _note(world) or ""
    assert "AWS access token" in note and value not in note  # a critical finding that names the rule only
    assert "Secret detection did not run" not in note


async def test_without_a_pipeline_the_note_says_secret_detection_did_not_run(
    world: World, served: str, tmp_path: Path
) -> None:
    code, out, _ = await run(environ(world, served, tmp_path), None)  # no CI_PIPELINE_ID
    assert code == 1, out
    assert "Secret detection did not run" in (await _note(world) or "")


async def test_a_secret_report_that_cannot_be_read_stops_before_the_model(
    world: World, served: str, tmp_path: Path, llm: Emulator
) -> None:
    _, variables = _secret_pipeline(world, b"{truncated")
    code, out, _ = await run(environ(world, served, tmp_path, **variables), None)
    assert code == 2 and "AI review not run" in out, out
    assert llm.state.log == []  # nothing was sent unscanned
    assert "AI review not run" in (await _note(world) or "")


async def test_the_ci_command_reviews_in_the_job_without_a_service_url(
    world: World, served: str, tmp_path: Path
) -> None:
    import asyncio

    out, err = io.StringIO(), io.StringIO()
    env = environ(world, served, tmp_path)
    code = await asyncio.to_thread(main, ["ci", "--on-demand"], environ=env, out=out, err=err, http=None)
    assert code == 0 and "Advisory review" in out.getvalue()


def test_the_ci_command_asks_the_service_when_its_url_is_set() -> None:
    """With AI_REVIEW_SERVICE_URL, `ai-review ci` is `ai-review submit --wait`: here it stops at the ID
    token, which only a CI job has."""
    out, err = io.StringIO(), io.StringIO()
    env = {"AI_REVIEW_SERVICE_URL": "http://127.0.0.1:9", "CI_MERGE_REQUEST_PROJECT_ID": "1"}
    code = main(["ci"], environ=env, out=out, err=err, http=None)
    assert code == 2 and "AI_REVIEW_ID_TOKEN" in out.getvalue() + err.getvalue()
