"""Fixtures for the Tier 2 supervisor and review processes (plan step 13)."""

import asyncio
import threading
from collections.abc import AsyncIterator, Iterator, Mapping
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn

from ai_review.adapters.state.summary_note import SummaryNoteStore
from ai_review.adapters.tools import read_only_tools
from ai_review.adapters.tools.submit_tools import SubmitTool
from ai_review.adapters.workspace.git_workspace import GitWorkspaceFactory
from ai_review.application.budget_guard import reservation
from ai_review.application.review_process import ChildPorts, EffectiveConfig, JobSpec
from ai_review.domain.secrets import SecretValue
from tests.emulators.llm_emu.app import Emulator, create_emulator
from tests.emulators.llm_emu.engine import Scenario
from tests.support.fakes import FakeClock
from tests.support.gitlab_world import TOKENS, World, client_for
from tests.unit.engine.test_engine_with_emu import SCENARIO
from tests.unit.engine.test_m1_gate_check import configs
from tests.unit.llm.test_adapters_with_emu import _adapter


class MemoryChannel:
    """A review process's pipes, in memory: what it sent, and control messages for it."""

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []
        self.inbox: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
        self.refuse: str | None = None  # answer "reserve" with "refused" and this reset time
        self.grant: tuple[int, int] | None = None  # grant this (input, output) instead of what was asked

    def send(self, message: Mapping[str, Any]) -> None:
        self.sent.append(dict(message))
        if message.get("type") == "reserve":  # as the supervisor does when the day has room (or not)
            if self.refuse is not None:
                self.inbox.put_nowait({"type": "refused", "detail": self.refuse})
            else:
                # what the supervisor grants: used so far + the estimate x 1.3, capped (design §4.4)
                review, _ = configs()
                limits = {"input_tokens": review.max_input_tokens, "output_tokens": review.max_output_tokens}
                granted = {
                    kind: reservation(
                        sum(m[kind] for m in self.sent if m.get("type") == "usage"),
                        message[kind],
                        limits[kind],
                    )
                    for kind in ("input_tokens", "output_tokens")
                }
                if self.grant is not None:
                    granted = {"input_tokens": self.grant[0], "output_tokens": self.grant[1]}
                self.inbox.put_nowait({"type": "reserved", **granted})

    async def receive(self) -> dict[str, Any] | None:
        return await self.inbox.get()

    def types(self) -> list[str]:
        return [m["type"] for m in self.sent]

    def of(self, kind: str) -> list[dict[str, Any]]:
        return [m for m in self.sent if m["type"] == kind]


@pytest.fixture
def llm() -> Emulator:
    emu = create_emulator()
    emu.state.load_scenario(Scenario.model_validate(SCENARIO))
    return emu


@pytest.fixture
def served_llm(llm: Emulator) -> Iterator[str]:
    """llm-emu on a real socket, for processes the tests start."""
    server = uvicorn.Server(uvicorn.Config(llm.api, host="127.0.0.1", port=0, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    while not server.started:
        thread.join(0.05)
    yield f"127.0.0.1:{server.servers[0].sockets[0].getsockname()[1]}"
    server.should_exit = True
    thread.join(5)


@pytest.fixture
async def llm_http(llm: Emulator) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=llm.api)) as client:
        yield client


@pytest.fixture
def ports(
    world: World, http: httpx.AsyncClient, llm_http: httpx.AsyncClient, served: str, tmp_path: Path
) -> ChildPorts:
    gitlab = client_for(http).read_only(world.ref.project_id)
    return ChildPorts(
        gitlab=gitlab,
        state_store=SummaryNoteStore(gitlab),
        workspaces=GitWorkspaceFactory(
            gitlab_url=f"http://{served}", token=SecretValue(TOKENS["bot"]), work_dir=tmp_path / "work"
        ),
        adapter=_adapter("openai_compatible", llm_http),
        clock=FakeClock(),
        tool_factory=read_only_tools,
        submission_factory=SubmitTool,
    )


def effective_config(**labels: Any) -> dict[str, Any]:
    review, gate = configs(**labels)
    return EffectiveConfig(review=review, gate=gate).to_json()


async def spec_for(world: World, http: httpx.AsyncClient, **changes: Any) -> JobSpec:
    snapshot = await client_for(http).get_merge_request(world.ref)
    values: dict[str, Any] = {
        "review_id": "rev_TEST",
        "attempt_no": 1,
        "project_id": world.ref.project_id,
        "mr_iid": world.ref.mr_iid,
        "head_sha": snapshot.head_sha,
        "effective_config": effective_config(),
        "max_workspace_bytes": 50_000_000,
    }
    values.update(changes)
    return JobSpec(**values)
