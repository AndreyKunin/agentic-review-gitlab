"""The agent loop over every adapter and llm-emu: tool round, correction, submit, real codecs."""

import itertools
import json
from collections.abc import AsyncIterator, Mapping
from typing import Any

import httpx
import pytest

from ai_review.adapters.tools.submit_tools import SubmitTool
from ai_review.application.agent_loop import LoopLimits, run_agent_loop
from ai_review.ports.llm import ToolSpec
from ai_review.ports.tools import ToolOutput
from tests.emulators.llm_emu.app import Emulator, create_emulator
from tests.support.fakes import FakeClock
from tests.unit.agent.test_agent_loop import Findings
from tests.unit.llm.test_adapters_with_emu import ROUTES, _adapter, _script

SUBMIT = SubmitTool("submit_findings", "Submit the findings.", Findings)


class ReadFile:
    spec = ToolSpec(
        name="read_file",
        description="Read a file.",
        input_schema={"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]},
    )

    async def run(self, arguments: Mapping[str, Any]) -> ToolOutput:
        return ToolOutput(f"content of {arguments['path']}")


@pytest.fixture
def emulator() -> Emulator:
    return create_emulator()


@pytest.fixture
async def http(emulator: Emulator) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=emulator.api)) as client:
        yield client


def _roles(protocol: str, body: dict[str, Any]) -> list[str]:
    if protocol in {"anthropic", "bedrock"}:
        return [m["role"] for m in body["messages"]]
    if protocol == "gemini":
        return [c["role"] for c in body["contents"]]
    return []  # OpenAI protocols carry tool results as their own items


@pytest.mark.parametrize("route", list(ROUTES))
async def test_a_step_through_the_real_codec(route: str, emulator: Emulator, http: httpx.AsyncClient) -> None:
    _script(
        emulator,
        {"tool_calls": [{"name": "read_file", "arguments": {"path": "services/db.py"}}]},
        {"tool_calls": [{"name": "submit_findings", "arguments": {"findings": "oops"}}]},
        {"tool_calls": [{"name": "submit_findings", "arguments": {"findings": ["SQL"], "summary": "One."}}]},
    )
    model = ROUTES[route][3]
    outcome = await run_agent_loop(
        adapter=_adapter(route, http),
        model=model,
        system="step: batch_review",
        first_message="diff of batch 1",
        tools=[ReadFile()],
        submission=SUBMIT,
        limits=LoopLimits(
            max_turns=4, max_input_tokens=10**6, max_output_tokens=10**5, max_output_tokens_per_call=512
        ),
        clock=FakeClock(),
    )
    assert outcome.output == Findings(findings=["SQL"], summary="One.")
    assert (outcome.calls, outcome.tool_rounds) == (3, 1)
    assert outcome.usage.input_tokens > 0  # llm-emu's deterministic counts came through
    second, third = (json.dumps(entry["body"]) for entry in emulator.state.log[1:3])
    assert "content of services/db.py" in second  # the tool result reached the model
    assert "Not accepted: the submission does not match the schema." in third
    protocol = ROUTES[route][4]
    for entry in emulator.state.log:
        roles = _roles(protocol, entry["body"])
        assert all(a != b for a, b in itertools.pairwise(roles)), (route, roles)
