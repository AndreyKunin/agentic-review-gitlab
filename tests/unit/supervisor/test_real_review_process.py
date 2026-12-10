"""The real thing end to end (plan step 13): the supervisor starts ``ai-review review-process`` as an OS
process; it clones from gitlab-emu and talks to llm-emu over real sockets; the supervisor saves its steps
and usage and publishes the result."""

import asyncio
from datetime import UTC, datetime
from pathlib import Path

import httpx
import yaml

from ai_review.adapters.state.sqlite import SqliteStateStore
from ai_review.adapters.state.summary_note import SummaryNoteStore
from ai_review.application.supervisor import SubprocessLauncher, Supervisor, SupervisorSettings
from ai_review.domain.secrets import SecretValue
from ai_review.ports.state import NewConfigRevision, ReviewStatus
from tests.emulators.llm_emu.app import Emulator
from tests.support.gitlab_world import TOKENS, World, client_for
from tests.unit.config.helpers import defaults_data
from tests.unit.supervisor.test_supervisor import Deciders, new_review


def defaults_file(tmp_path: Path) -> Path:
    data = defaults_data()
    data["model"] = {
        "adapter": "openai_compatible",
        "model": "qwen",
        "verifier_model": "qwen",
        "max_concurrency_per_review": 4,
        "connection": {
            "base_url_env": "VLLM_BASE_URL",
            "capabilities": {"tool_calling": True, "context_window_tokens": 32768},
        },
    }
    data["network"]["allowed_hosts"] = ["127.0.0.1"]
    path = tmp_path / "defaults.yaml"
    path.write_bytes(yaml.safe_dump(data, sort_keys=False).encode())
    return path


async def test_a_real_review_process_reviews_and_the_supervisor_publishes(
    world: World, http: httpx.AsyncClient, served: str, served_llm: str, llm: Emulator, tmp_path: Path
) -> None:
    gitlab = client_for(http)
    snapshot = await gitlab.get_merge_request(world.ref)
    launcher = SubprocessLauncher(
        extra_env={
            "GITLAB_URL": f"http://{served}",
            "AI_REVIEW_DEFAULTS_FILE": str(defaults_file(tmp_path)),
            "VLLM_BASE_URL": f"http://{served_llm}/v1",
        },
        # secrets reach the child on stdin only (design §8.8); the service hides every secret name from its
        # children (cli.hidden_names). GITLAB_READ_TOKEN too: a CI variable of that name made the child clone
        # the emulator's repository with a token it does not know (CI, 2026-12-10)
        hidden=("GITLAB_API_TOKEN", "GITLAB_READ_TOKEN"),
    )
    async with SqliteStateStore(tmp_path / "ai-review.db") as store:
        await store.add_config_revision(NewConfigRevision(content_sha256="0" * 64, submitted_by="seed"))
        await store.activate_config_revision(1)
        supervisor = Supervisor(
            store=store,
            gitlab=gitlab,
            mr_state=SummaryNoteStore(gitlab),
            launcher=launcher,
            settings=SupervisorSettings(
                child_secrets={"GITLAB_API_TOKEN": SecretValue(TOKENS["bot"])},
                max_reviews=5,
                max_memory_bytes=2_000_000_000,
                max_workspace_bytes=200_000_000,
                work_dir=tmp_path / "work",
                poll_s=0.2,
            ),
            deciders=Deciders(),
            now=lambda: datetime(2026, 11, 29, 12, tzinfo=UTC),
        )
        await supervisor.start()
        review = await store.create_review(new_review(world.ref, snapshot.head_sha))
        await supervisor.fill()
        await asyncio.wait_for(supervisor.wait_idle(), 90)
        done = await store.get_review(review.id)
        assert done is not None, "no review"
        assert done.status is ReviewStatus.SUCCEEDED, done.failure
        assert done.verdict == "commented"  # on demand: never blocks
        usage = await store.usage_today("2026-11-29")
        assert usage.calls == len(llm.state.log) > 0  # every call the process made, recorded once
        steps = {s.step for s in await store.load_steps(review.id)}
        assert {"triage", "context", "review", "verify"} <= steps
        bodies = [t.body for t in await gitlab.list_bot_threads(world.ref)]
        assert len(bodies) == 2 and any("SQL built by concatenation" in b for b in bodies)
        assert not (tmp_path / "work" / review.id).exists()
        assert await store.integrity_check() == []
