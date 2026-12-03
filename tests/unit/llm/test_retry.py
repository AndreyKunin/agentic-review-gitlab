"""Shared retry (design §1.4, §4.2): 4 attempts, jittered backoff, Retry-After honoured; no real waiting."""

import random

import pytest
from hypothesis import given
from hypothesis import strategies as st

from ai_review.adapters.llm.retry import RetryingAdapter, RetryPolicy, backoff_delay_ms
from ai_review.ports.llm import (
    CompletionRequest,
    CompletionResult,
    LlmError,
    LlmErrorKind,
    Message,
    ModelCapabilities,
    TextPart,
    Usage,
)
from tests.support.fakes import FakeClock

REQUEST = CompletionRequest(
    model="m",
    system="s",
    messages=(Message(role="user", parts=(TextPart("x"),)),),
    tools=(),
    max_output_tokens=10,
)
RESULT = CompletionResult(
    message=Message(role="assistant", parts=(TextPart("ok"),)),
    stop_reason="end_turn",
    usage=Usage(1, 1),
    provider_request_id=None,
    latency_ms=0,
)
CAPABILITIES = ModelCapabilities(
    tool_calling=True, context_window_tokens=1000, max_output_tokens=100, prompt_caching=False
)


class ScriptedAdapter:
    """Answers each call with the next outcome: an LlmError to raise, or the result."""

    name = "scripted"

    def __init__(self, *outcomes: LlmError | CompletionResult) -> None:
        self.outcomes = list(outcomes)
        self.calls = 0

    def capabilities(self, model: str) -> ModelCapabilities:
        return CAPABILITIES

    async def complete(self, request: CompletionRequest) -> CompletionResult:
        self.calls += 1
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, LlmError):
            raise outcome
        return outcome


def _error(kind: LlmErrorKind, retry_after_ms: int | None = None) -> LlmError:
    return LlmError(kind, provider="scripted", retry_after_ms=retry_after_ms)


def _retrying(inner: ScriptedAdapter, clock: FakeClock, seed: int = 7) -> RetryingAdapter:
    return RetryingAdapter(inner, clock=clock, rng=random.Random(seed))


@pytest.mark.parametrize(
    "kind",
    [
        LlmErrorKind.RATE_LIMITED,
        LlmErrorKind.OVERLOADED,
        LlmErrorKind.TIMEOUT,
        LlmErrorKind.UNAVAILABLE,
        LlmErrorKind.MALFORMED_RESPONSE,
    ],
)
async def test_retryable_errors_are_retried_until_success(kind: LlmErrorKind) -> None:
    inner, clock = ScriptedAdapter(_error(kind), _error(kind), RESULT), FakeClock()
    assert await _retrying(inner, clock).complete(REQUEST) == RESULT
    assert inner.calls == 3
    assert len(clock.sleeps) == 2


async def test_gives_up_after_four_attempts() -> None:
    inner, clock = ScriptedAdapter(*[_error(LlmErrorKind.UNAVAILABLE)] * 5), FakeClock()
    with pytest.raises(LlmError) as caught:
        await _retrying(inner, clock).complete(REQUEST)
    assert caught.value.kind is LlmErrorKind.UNAVAILABLE
    assert inner.calls == 4  # design §1.4: up to 4 attempts
    assert len(clock.sleeps) == 3


@pytest.mark.parametrize(
    "kind",
    [
        LlmErrorKind.AUTH,
        LlmErrorKind.PERMISSION,
        LlmErrorKind.QUOTA_EXHAUSTED,
        LlmErrorKind.CONTEXT_TOO_LONG,
        LlmErrorKind.INVALID_REQUEST,
    ],
)
async def test_non_retryable_errors_fail_at_once(kind: LlmErrorKind) -> None:
    inner, clock = ScriptedAdapter(_error(kind), RESULT), FakeClock()
    with pytest.raises(LlmError):
        await _retrying(inner, clock).complete(REQUEST)
    assert inner.calls == 1
    assert clock.sleeps == []


async def test_retry_after_is_honoured_exactly() -> None:
    inner, clock = (
        ScriptedAdapter(_error(LlmErrorKind.RATE_LIMITED, retry_after_ms=2500), RESULT),
        FakeClock(),
    )
    await _retrying(inner, clock).complete(REQUEST)
    assert clock.sleeps == [2.5]


async def test_retry_after_longer_than_the_window_ends_retries() -> None:
    # design §6.1: "rate limited longer than the retry window"
    inner, clock = (
        ScriptedAdapter(_error(LlmErrorKind.RATE_LIMITED, retry_after_ms=61_000), RESULT),
        FakeClock(),
    )
    with pytest.raises(LlmError) as caught:
        await _retrying(inner, clock).complete(REQUEST)
    assert caught.value.kind is LlmErrorKind.RATE_LIMITED
    assert (inner.calls, clock.sleeps) == (1, [])


async def test_backoff_waits_grow_and_are_deterministic_for_a_seed() -> None:
    inner, clock = ScriptedAdapter(*[_error(LlmErrorKind.OVERLOADED)] * 3, RESULT), FakeClock()
    await _retrying(inner, clock, seed=1).complete(REQUEST)
    first = list(clock.sleeps)
    again_inner, again_clock = ScriptedAdapter(*[_error(LlmErrorKind.OVERLOADED)] * 3, RESULT), FakeClock()
    await _retrying(again_inner, again_clock, seed=1).complete(REQUEST)
    assert again_clock.sleeps == first
    assert 0.5 <= first[0] <= 1.0 and 1.0 <= first[1] <= 2.0 and 2.0 <= first[2] <= 4.0


async def test_name_and_capabilities_pass_through() -> None:
    retrying = _retrying(ScriptedAdapter(), FakeClock())
    assert retrying.name == "scripted"
    assert retrying.capabilities("m") == CAPABILITIES


@given(attempt=st.integers(min_value=1, max_value=30), seed=st.integers(min_value=0, max_value=2**32))
def test_backoff_is_between_half_and_all_of_the_capped_exponential(attempt: int, seed: int) -> None:
    policy = RetryPolicy()
    ceiling = min(policy.max_delay_ms, policy.base_delay_ms * 2 ** (attempt - 1))
    delay = backoff_delay_ms(attempt, policy, random.Random(seed))
    assert ceiling // 2 <= delay <= ceiling <= policy.max_delay_ms


@pytest.mark.parametrize(
    "fields",
    [{"max_attempts": 0}, {"base_delay_ms": -1}, {"base_delay_ms": 10, "max_delay_ms": 5}],
)
def test_invalid_policy(fields: dict[str, int]) -> None:
    with pytest.raises(ValueError):
        RetryPolicy(**fields)
