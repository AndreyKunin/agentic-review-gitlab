"""Shared retry with backoff and jitter (design §1.4, §4.2) — one place for every adapter.

Retryable errors (rate limited, overloaded, timeout, unavailable, malformed response) are tried again, up to
4 attempts in all. A ``Retry-After`` from the provider is honoured exactly; one longer than the retry window
ends the retries at once ("rate limited longer than the retry window", §6.1). Otherwise the wait doubles
from 1 s up to 30 s, with equal jitter: half the delay is fixed, half random — so concurrent reviews do not
retry in lockstep. Clock and randomness are injected, so tests never wait.
"""

import random
from dataclasses import dataclass

from ai_review.ports.clock import Clock
from ai_review.ports.llm import CompletionRequest, CompletionResult, LlmAdapter, LlmError, ModelCapabilities


@dataclass(frozen=True)
class RetryPolicy:
    max_attempts: int = 4
    base_delay_ms: int = 1_000
    max_delay_ms: int = 30_000
    max_retry_after_ms: int = 60_000

    def __post_init__(self) -> None:
        if self.max_attempts < 1 or self.base_delay_ms < 0 or self.max_delay_ms < self.base_delay_ms:
            raise ValueError("invalid retry policy")


def backoff_delay_ms(attempt: int, policy: RetryPolicy, rng: random.Random) -> int:
    """Wait after failed attempt ``attempt`` (1-based): equal jitter over an exponential, capped delay."""
    ceiling = min(policy.max_delay_ms, policy.base_delay_ms << min(attempt - 1, 32))
    return ceiling // 2 + rng.randint(0, ceiling - ceiling // 2)


class RetryingAdapter:
    """Wraps any adapter; the review engine talks to this one."""

    def __init__(
        self, inner: LlmAdapter, *, clock: Clock, rng: random.Random, policy: RetryPolicy | None = None
    ):
        self._inner = inner
        self._clock = clock
        self._rng = rng
        self._policy = policy or RetryPolicy()

    @property
    def name(self) -> str:
        return self._inner.name

    def capabilities(self, model: str) -> ModelCapabilities:
        return self._inner.capabilities(model)

    async def complete(self, request: CompletionRequest) -> CompletionResult:
        attempt = 1
        while True:
            try:
                return await self._inner.complete(request)
            except LlmError as error:
                if not error.retryable or attempt >= self._policy.max_attempts:
                    raise
                if error.retry_after_ms is not None:
                    if error.retry_after_ms > self._policy.max_retry_after_ms:
                        raise
                    delay_ms = error.retry_after_ms
                else:
                    delay_ms = backoff_delay_ms(attempt, self._policy, self._rng)
                await self._clock.sleep(delay_ms / 1000)
                attempt += 1
