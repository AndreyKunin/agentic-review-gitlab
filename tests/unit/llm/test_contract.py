"""Runs the shared contract suite (contract.py) for every adapter: all seven routes must behave the same."""

import httpx
import pytest

from ai_review.adapters.config.schema import ADAPTERS
from ai_review.ports.llm import LlmError
from tests.support.fakes import FakeClock
from tests.unit.llm.contract import (
    ALL_CASE_NAMES,
    ERROR_CASES,
    SUCCESS_CASES,
    ErrorCase,
    Harness,
    SuccessCase,
    prepared,
)
from tests.unit.llm.harness_anthropic import AnthropicHarness
from tests.unit.llm.harness_bedrock import BedrockHarness
from tests.unit.llm.harness_gemini import GeminiHarness, VertexClaudeHarness, VertexGeminiHarness
from tests.unit.llm.harness_openai import AzureOpenAIHarness, OpenAIHarness
from tests.unit.llm.harness_openai_compatible import OpenAICompatibleHarness

HARNESSES: list[Harness] = [
    AnthropicHarness(),
    OpenAIHarness(),
    GeminiHarness(),
    BedrockHarness(),
    AzureOpenAIHarness(),
    VertexGeminiHarness(),
    VertexClaudeHarness(),  # Vertex with a Claude model: same adapter, Anthropic protocol
    OpenAICompatibleHarness(),
]

# Values that must never show up in an error: credentials, and provider text that could echo a prompt.
LEAK_MARKERS = [
    "vllm-key-marker",
    "sk-ant-marker",
    "sk-marker",
    "az-marker",
    "AIza-marker",
    "maximum context length",
    "prompt is too long",
    "Incorrect API key",
    "exceeds the maximum number of tokens",
    "Input is too long",
]


def _provider(harness: Harness) -> str:
    return harness.name.split("-")[0]  # vertex-claude is the vertex adapter


def _transport(harness: Harness, case: str, clock: FakeClock) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        harness.check_request(case, request)
        clock.advance(250)  # the provider takes 250 ms
        return harness.respond(case)(request)

    return httpx.MockTransport(handler)


@pytest.mark.parametrize("harness", HARNESSES, ids=lambda h: h.name)
@pytest.mark.parametrize("case", SUCCESS_CASES, ids=lambda c: c.name)
async def test_success_case(harness: Harness, case: SuccessCase) -> None:
    clock = FakeClock()
    adapter = harness.adapter(_transport(harness, case.name, clock), clock)
    result = await adapter.complete(prepared(harness, case.request))
    assert result == case.expected
    assert result.latency_ms == 250


@pytest.mark.parametrize("harness", HARNESSES, ids=lambda h: h.name)
@pytest.mark.parametrize("case", ERROR_CASES, ids=lambda c: c.name)
async def test_error_case(harness: Harness, case: ErrorCase) -> None:
    clock = FakeClock()
    adapter = harness.adapter(_transport(harness, case.name, clock), clock)
    with pytest.raises(LlmError) as caught:
        await adapter.complete(prepared(harness, SUCCESS_CASES[0].request))
    assert caught.value.kind is case.kind
    assert caught.value.retry_after_ms == case.retry_after_ms
    assert caught.value.provider == _provider(harness)


@pytest.mark.parametrize("harness", HARNESSES, ids=lambda h: h.name)
async def test_errors_never_carry_provider_text_or_credentials(harness: Harness) -> None:
    clock = FakeClock()
    for case in ERROR_CASES:
        adapter = harness.adapter(_transport(harness, case.name, clock), clock)
        with pytest.raises(LlmError) as caught:
            await adapter.complete(prepared(harness, SUCCESS_CASES[0].request))
        text = str(caught.value)
        assert not [marker for marker in LEAK_MARKERS if marker in text], (case.name, text)


@pytest.mark.parametrize("harness", HARNESSES, ids=lambda h: h.name)
def test_every_harness_answers_every_case(harness: Harness) -> None:
    for name in ALL_CASE_NAMES:
        assert callable(harness.respond(name)), name


def test_every_adapter_is_in_the_suite() -> None:
    # plan step 4, "done when": all seven pass the same contract suite
    assert {_provider(h) for h in HARNESSES} == set(ADAPTERS)
