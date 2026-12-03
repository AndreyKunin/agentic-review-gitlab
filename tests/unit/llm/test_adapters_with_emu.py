"""Every adapter against llm-emu, in process (test plan §2.2): the pairs every functional test will rely on.

Each adapter is pointed at the emulator through its endpoint setting (``base_url`` or the endpoint env var),
as the functional environment does. Credentials are replaced by NoAuth: llm-emu accepts any signature.
"""

import asyncio
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest

from ai_review.adapters.config.env import SecretSource
from ai_review.adapters.config.schema import validate_defaults
from ai_review.adapters.llm import registry
from ai_review.adapters.llm.credentials import NoAuth
from ai_review.ports.llm import (
    ARGUMENTS_ERROR,
    CompletionRequest,
    LlmAdapter,
    LlmError,
    LlmErrorKind,
    Message,
    TextPart,
    ToolSpec,
)
from tests.emulators.llm_emu.app import Emulator, create_emulator
from tests.emulators.llm_emu.engine import Fault, Scenario
from tests.support.fakes import FakeClock
from tests.unit.config.helpers import defaults_data, to_doc

EMU = "http://llm-emu"

# adapter name → (adapter type, connection, env, request model, llm-emu protocol, variant)
ROUTES: dict[str, tuple[str, dict[str, Any], dict[str, str], str, str, str]] = {
    "anthropic": (
        "anthropic",
        {"api_key_env": "K", "base_url": EMU},
        {"K": "k"},
        "claude-sonnet-5-5",
        "anthropic",
        "",
    ),
    "openai": (
        "openai",
        {"api_key_env": "K", "base_url": f"{EMU}/v1"},
        {"K": "k"},
        "gpt-6.1-sol",
        "openai_responses",
        "",
    ),
    "gemini": ("gemini", {"api_key_env": "K", "base_url": EMU}, {"K": "k"}, "gemini-4-carbon", "gemini", ""),
    "bedrock": (
        "bedrock",
        {"region": "eu-central-1", "base_url": EMU},
        {},
        "arn:aws:bedrock:eu-central-1:1:inference-profile/eu.x",
        "bedrock",
        "",
    ),
    "azure_openai": (
        "azure_openai",
        {"endpoint_env": "E", "api_key_env": "K"},
        {"E": EMU, "K": "k"},
        "review-deployment",
        "openai_responses",
        "",
    ),
    "vertex-gemini": (
        "vertex",
        {"project_env": "P", "location": "europe-west4", "base_url": EMU},
        {"P": "proj"},
        "gemini-4-carbon",
        "gemini",
        "vertex",
    ),
    "vertex-claude": (
        "vertex",
        {"project_env": "P", "location": "europe-west4", "base_url": EMU},
        {"P": "proj"},
        "claude-opus-5-5",
        "anthropic",
        "",
    ),
    "openai_compatible": (
        "openai_compatible",
        {"base_url_env": "B", "capabilities": {"tool_calling": True, "context_window_tokens": 32768}},
        {"B": f"{EMU}/v1"},
        "qwen",
        "openai_chat",
        "",
    ),
}

SUBMIT = ToolSpec(name="submit_findings", description="Submit.", input_schema={"type": "object"})


def _request(model: str, timeout_ms: int = 120_000) -> CompletionRequest:
    return CompletionRequest(
        model=model,
        system="step: batch_review",
        messages=(Message(role="user", parts=(TextPart("diff of batch 1"),)),),
        tools=(SUBMIT,),
        max_output_tokens=512,
        timeout_ms=timeout_ms,
    )


@pytest.fixture
def emulator() -> Emulator:
    return create_emulator()


@pytest.fixture
async def http(emulator: Emulator) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=emulator.api)) as client:
        yield client


def _adapter(route: str, http: httpx.AsyncClient) -> LlmAdapter:
    adapter_type, connection, env, _, _, _ = ROUTES[route]
    data = defaults_data()
    data["model"] = {**data["model"], "adapter": adapter_type, "connection": connection}
    data["network"]["allowed_hosts"] = ["llm-emu"]
    settings = validate_defaults(to_doc(data)).model
    return registry.create(
        settings, SecretSource(env), registry.AdapterContext(http=http, clock=FakeClock(), auth=NoAuth())
    )


def _script(emulator: Emulator, *replies: dict[str, Any]) -> None:
    emulator.state.load_scenario(Scenario.model_validate({"rules": [{"replies": list(replies)}]}))


def _fault(emulator: Emulator, **fault: Any) -> None:
    emulator.state.add_faults([Fault.model_validate(fault)])


async def _complete(route: str, http: httpx.AsyncClient, **request: Any) -> Any:
    return await _adapter(route, http).complete(_request(ROUTES[route][3], **request))


@pytest.mark.parametrize("route", ROUTES)
async def test_a_submit_call_round_trip(route: str, emulator: Emulator, http: httpx.AsyncClient) -> None:
    _script(
        emulator,
        {"tool_calls": [{"name": "submit_findings", "arguments": {"findings": [{"id": "F-1295bbfd"}]}}]},
    )
    result = await _complete(route, http)
    (call,) = result.message.tool_calls
    assert (result.stop_reason, call.tool_name, dict(call.arguments)) == (
        "tool_use",
        "submit_findings",
        {"findings": [{"id": "F-1295bbfd"}]},
    )
    assert result.usage.input_tokens > 0
    (logged,) = emulator.state.log
    assert logged["protocol"] == ROUTES[route][4]
    assert logged.get("variant", "") == ROUTES[route][5]


@pytest.mark.parametrize("route", ROUTES)
async def test_text_and_the_system_prompt_reach_the_emulator(
    route: str, emulator: Emulator, http: httpx.AsyncClient
) -> None:
    emulator.state.load_scenario(
        Scenario.model_validate(
            {
                "rules": [
                    {
                        "match": {
                            "system_contains": "batch_review",
                            "message_contains": "batch 1",
                            "has_tool": "submit_findings",
                        },
                        "replies": [{"text": "ok"}],
                    }
                ]
            }
        )
    )
    result = await _complete(route, http)
    assert (result.message.text, result.stop_reason) == ("ok", "end_turn")


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize(("finish", "stop"), [("length", "max_tokens"), ("content_filter", "refused")])
async def test_finish_reasons(
    route: str, finish: str, stop: str, emulator: Emulator, http: httpx.AsyncClient
) -> None:
    _script(emulator, {"text": "partial", "finish": finish})
    assert (await _complete(route, http)).stop_reason == stop


FAULTS: list[tuple[str, LlmErrorKind]] = [
    ("rate_limited", LlmErrorKind.RATE_LIMITED),
    ("quota_exhausted", LlmErrorKind.QUOTA_EXHAUSTED),
    ("auth", LlmErrorKind.AUTH),
    ("permission", LlmErrorKind.PERMISSION),
    ("server_error", LlmErrorKind.UNAVAILABLE),
    ("overloaded", LlmErrorKind.OVERLOADED),
    ("context_too_long", LlmErrorKind.CONTEXT_TOO_LONG),
    ("invalid_request", LlmErrorKind.INVALID_REQUEST),
    ("malformed_json", LlmErrorKind.MALFORMED_RESPONSE),
]


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize(("fault", "kind"), FAULTS, ids=[f for f, _ in FAULTS])
async def test_each_emulated_fault_maps_to_its_kind(
    route: str, fault: str, kind: LlmErrorKind, emulator: Emulator, http: httpx.AsyncClient
) -> None:
    _script(emulator, {"text": "ok"})
    _fault(emulator, kind=fault, retry_after_s=3)
    with pytest.raises(LlmError) as caught:
        await _complete(route, http)
    assert caught.value.kind is kind
    if kind is LlmErrorKind.RATE_LIMITED:
        assert caught.value.retry_after_ms == 3000


@pytest.mark.parametrize("route", ROUTES)
async def test_invalid_tool_arguments(route: str, emulator: Emulator, http: httpx.AsyncClient) -> None:
    _script(emulator, {"text": "x"})
    _fault(emulator, kind="invalid_tool_arguments")
    (call,) = (await _complete(route, http)).message.tool_calls
    assert (call.arguments_error, dict(call.arguments)) == (ARGUMENTS_ERROR, {})


@pytest.mark.parametrize("route", ROUTES)
async def test_a_server_that_never_answers_times_out(
    route: str, emulator: Emulator, http: httpx.AsyncClient
) -> None:
    _fault(emulator, kind="hang")
    async with asyncio.timeout(5):  # guards the test; the adapter's own deadline must end the call first
        with pytest.raises(LlmError) as caught:
            await _complete(route, http, timeout_ms=50)
    assert caught.value.kind is LlmErrorKind.TIMEOUT


def test_every_adapter_type_has_a_route() -> None:
    from ai_review.adapters.config.schema import ADAPTERS

    assert {adapter_type for adapter_type, *_ in ROUTES.values()} == set(ADAPTERS)
