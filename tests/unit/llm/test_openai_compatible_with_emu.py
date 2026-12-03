"""The openai_compatible adapter against llm-emu, in process: the pair every functional test will use."""

import asyncio
import random
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest

from ai_review.adapters.llm.openai_compatible import OpenAICompatibleAdapter
from ai_review.adapters.llm.retry import RetryingAdapter
from ai_review.domain.secrets import SecretValue
from ai_review.ports.llm import (
    CompletionRequest,
    LlmError,
    LlmErrorKind,
    Message,
    ModelCapabilities,
    TextPart,
    ToolSpec,
)
from tests.emulators.llm_emu.app import Emulator, create_emulator
from tests.support.fakes import FakeClock

REQUEST = CompletionRequest(
    model="qwen",
    system="step: batch_review",
    messages=(Message(role="user", parts=(TextPart("diff of batch 1"),)),),
    tools=(ToolSpec(name="submit_findings", description="Submit.", input_schema={"type": "object"}),),
    max_output_tokens=512,
)


@pytest.fixture
def emulator() -> Emulator:
    return create_emulator()


@pytest.fixture
async def adapter(emulator: Emulator) -> AsyncIterator[OpenAICompatibleAdapter]:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=emulator.api)) as http:
        yield OpenAICompatibleAdapter(
            base_url="http://emu/v1",
            api_key=SecretValue("emu-key"),
            capabilities=ModelCapabilities(
                tool_calling=True, context_window_tokens=32768, max_output_tokens=32768, prompt_caching=False
            ),
            http=http,
            clock=FakeClock(),
        )


def _scenario(emulator: Emulator, *replies: dict[str, Any]) -> None:
    from tests.emulators.llm_emu.engine import Scenario

    emulator.state.load_scenario(Scenario.model_validate({"rules": [{"replies": list(replies)}]}))


def _fault(emulator: Emulator, **fault: Any) -> None:
    from tests.emulators.llm_emu.engine import Fault

    emulator.state.add_faults([Fault.model_validate(fault)])


async def test_a_submit_round_trip(emulator: Emulator, adapter: OpenAICompatibleAdapter) -> None:
    _scenario(
        emulator,
        {"tool_calls": [{"name": "submit_findings", "arguments": {"findings": [{"id": "F-1295bbfd"}]}}]},
    )
    result = await adapter.complete(REQUEST)
    (call,) = result.message.tool_calls
    assert (result.stop_reason, call.tool_name, dict(call.arguments)) == (
        "tool_use",
        "submit_findings",
        {"findings": [{"id": "F-1295bbfd"}]},
    )
    assert result.provider_request_id == "emu-req-1"
    logged = emulator.state.log[0]["body"]
    assert logged["messages"][0] == {"role": "system", "content": "step: batch_review"}


async def test_usage_follows_the_emulator_rule(emulator: Emulator, adapter: OpenAICompatibleAdapter) -> None:
    _scenario(emulator, {"text": "abcdefgh"})
    result = await adapter.complete(REQUEST)
    assert result.usage.output_tokens == 2  # 8 characters ÷ 4


@pytest.mark.parametrize(
    ("fault", "kind"),
    [
        ({"kind": "rate_limited", "retry_after_s": 3}, LlmErrorKind.RATE_LIMITED),
        ({"kind": "quota_exhausted"}, LlmErrorKind.QUOTA_EXHAUSTED),
        ({"kind": "auth"}, LlmErrorKind.AUTH),
        ({"kind": "permission"}, LlmErrorKind.PERMISSION),
        ({"kind": "server_error"}, LlmErrorKind.UNAVAILABLE),
        ({"kind": "overloaded"}, LlmErrorKind.OVERLOADED),
        ({"kind": "context_too_long"}, LlmErrorKind.CONTEXT_TOO_LONG),
        ({"kind": "invalid_request"}, LlmErrorKind.INVALID_REQUEST),
        ({"kind": "malformed_json"}, LlmErrorKind.MALFORMED_RESPONSE),
    ],
)
async def test_each_emulated_fault_maps_to_its_kind(
    emulator: Emulator, adapter: OpenAICompatibleAdapter, fault: dict[str, Any], kind: LlmErrorKind
) -> None:
    _scenario(emulator, {"text": "ok"})
    _fault(emulator, **fault)
    with pytest.raises(LlmError) as caught:
        await adapter.complete(REQUEST)
    assert caught.value.kind is kind
    if kind is LlmErrorKind.RATE_LIMITED:
        assert caught.value.retry_after_ms == 3000


async def test_invalid_tool_arguments_reach_the_caller_as_an_arguments_error(
    emulator: Emulator, adapter: OpenAICompatibleAdapter
) -> None:
    _scenario(emulator, {"text": "x"})
    _fault(emulator, kind="invalid_tool_arguments")
    (call,) = (await adapter.complete(REQUEST)).message.tool_calls
    assert call.arguments_error == "arguments are not a JSON object"


async def test_a_server_that_never_answers_times_out(
    emulator: Emulator, adapter: OpenAICompatibleAdapter
) -> None:
    _fault(emulator, kind="hang")
    request = CompletionRequest(
        model="qwen", system="", messages=REQUEST.messages, tools=(), max_output_tokens=5, timeout_ms=50
    )
    # The outer limit only guards the test: without the adapter's own deadline it fails instead of hanging.
    async with asyncio.timeout(5):
        with pytest.raises(LlmError) as caught:
            await adapter.complete(request)
    assert caught.value.kind is LlmErrorKind.TIMEOUT


async def test_retries_recover_from_transient_faults(
    emulator: Emulator, adapter: OpenAICompatibleAdapter
) -> None:
    _scenario(emulator, {"text": "finally"})
    _fault(emulator, kind="overloaded", times=2)
    clock = FakeClock()
    result = await RetryingAdapter(adapter, clock=clock, rng=random.Random(3)).complete(REQUEST)
    assert result.message.text == "finally"
    assert len(emulator.state.log) == 3
    assert len(clock.sleeps) == 2


async def test_retries_stop_after_four_attempts_against_a_failing_provider(
    emulator: Emulator, adapter: OpenAICompatibleAdapter
) -> None:
    # F-FAIL-01 in miniature: the provider keeps answering 503
    _scenario(emulator, {"text": "never"})
    _fault(emulator, kind="overloaded", times=10)
    with pytest.raises(LlmError) as caught:
        await RetryingAdapter(adapter, clock=FakeClock(), rng=random.Random(3)).complete(REQUEST)
    assert caught.value.kind is LlmErrorKind.OVERLOADED
    assert len(emulator.state.log) == 4
