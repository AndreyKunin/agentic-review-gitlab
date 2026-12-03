"""One adapter against its real provider: plain answer, forced tool call, tool-result round trip.

Besides passing, these tests print what the provider reported, so the facts the docs left open can be checked
by eye (design §4.2): request ids, and whether cached tokens are counted inside the input tokens.
"""

import os
import random
from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest

from ai_review.adapters.clock import SystemClock
from ai_review.adapters.config.env import SecretSource, check_model_environment, collect_environment
from ai_review.adapters.config.loader import read_yaml_file
from ai_review.adapters.config.schema import DefaultsFile, validate_defaults
from ai_review.adapters.llm import registry
from ai_review.adapters.llm.retry import RetryingAdapter
from ai_review.ports.llm import (
    CompletionRequest,
    CompletionResult,
    LlmAdapter,
    Message,
    TextPart,
    ToolResultPart,
    ToolSpec,
)

ANSWER = ToolSpec(
    name="submit_answer",
    description="Submit the answer.",
    input_schema={"type": "object", "properties": {"answer": {"type": "string"}}, "required": ["answer"]},
)


@pytest.fixture(scope="module")
def defaults() -> DefaultsFile:
    return validate_defaults(read_yaml_file(Path(os.environ["AI_REVIEW_LIVE_DEFAULTS_FILE"])))


@pytest.fixture
async def adapter(defaults: DefaultsFile) -> AsyncIterator[LlmAdapter]:
    environ = collect_environment()
    problems = check_model_environment(defaults, SecretSource(environ))
    assert not problems, [str(p) for p in problems]
    clock = SystemClock()
    async with httpx.AsyncClient() as http:
        created = registry.create(
            defaults.model, SecretSource(environ), registry.AdapterContext(http=http, clock=clock)
        )
        yield RetryingAdapter(created, clock=clock, rng=random.Random())


def _report(label: str, result: CompletionResult) -> None:
    usage = result.usage
    facts = {
        "stop": result.stop_reason,
        "request_id": repr(result.provider_request_id),
        "latency_ms": result.latency_ms,
        "input": usage.input_tokens,
        "cached": usage.cached_input_tokens,
        "output": usage.output_tokens,
    }
    print(f"\n[{label}] " + " ".join(f"{key}={value}" for key, value in facts.items()))  # read by the tester


def _request(model: str, *messages: Message, tools: tuple[ToolSpec, ...] = ()) -> CompletionRequest:
    return CompletionRequest(
        model=model,
        system="You are a test. Follow the instruction exactly.",
        messages=messages,
        tools=tools,
        max_output_tokens=200,
        temperature=0.0,
    )


async def test_plain_answer(adapter: LlmAdapter, defaults: DefaultsFile) -> None:
    user = Message(role="user", parts=(TextPart("Reply with the single word: pong"),))
    result = await adapter.complete(_request(defaults.model.model, user))
    _report("plain", result)
    assert result.stop_reason == "end_turn"
    assert "pong" in result.message.text.lower()
    assert result.usage.input_tokens > 0 and result.usage.output_tokens > 0


async def test_tool_call_and_round_trip(adapter: LlmAdapter, defaults: DefaultsFile) -> None:
    model = defaults.model.model
    user = Message(
        role="user", parts=(TextPart("Call submit_answer with the answer 'pong'. Do not write text."),)
    )
    first = await adapter.complete(_request(model, user, tools=(ANSWER,)))
    _report("tool call", first)
    assert first.stop_reason == "tool_use"
    (call,) = first.message.tool_calls
    assert call.tool_name == "submit_answer"
    assert call.arguments_error is None
    assert str(call.arguments.get("answer", "")).lower() == "pong"

    result = Message(role="tool", parts=(ToolResultPart(call_id=call.call_id, content="accepted"),))
    second = await adapter.complete(_request(model, user, first.message, result, tools=(ANSWER,)))
    _report("round trip", second)
    assert second.stop_reason in {"end_turn", "tool_use"}
