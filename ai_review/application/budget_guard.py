"""Token estimates, reservations and limits (design §4.4) — the per-review part (the daily part is Tier 2).

``ReviewBudget`` is the agent loop's ``CallBudget``: before every LLM call it checks the review's token and
time limits (``budget.per_review``), and it counts what every call used. Crossing a limit raises
``ReviewLimitReached`` and the review ends **partial**: what is confirmed so far is published (design §6.1).

Confirming needs tokens too, so the limits are split in two phases. While reading the code (scope, batch
review, cross-component) the review may use up to ``READING_SHARE`` (80 %) of each limit; verification and the
summary may use the rest. A review that runs out while reading still verifies what it found.

Input tokens served from the provider's prompt cache count at ``CACHED_INPUT_WEIGHT`` (a tenth, what Anthropic
bills for a cache read): every turn of a step sends its first message again, and a cached repeat costs little.
The limits count them so (``counted_input``); the usage reported and the daily budget (Tier 2) count every
token.
"""

import math
from dataclasses import dataclass, field
from typing import Literal

from ai_review.ports.clock import Clock
from ai_review.ports.llm import Usage

READING_SHARE = 0.8
CACHED_INPUT_WEIGHT = 0.1  # a cached input token, as the per-review limit counts it
RESERVE_FACTOR = 1.3  # the daily reservation: the plan's estimate with 30 % headroom (design §4.4)
type Phase = Literal["reading", "confirming"]
type LimitKind = Literal["input_tokens", "output_tokens", "time"]


class DailyBudgetRefused(Exception):
    """Tier 2: the day's budget cannot hold this review's reservation (design §4.4); ``detail`` says when it
    resets."""

    def __init__(self, detail: str) -> None:
        super().__init__(f"the daily budget is used up; it resets at {detail}")
        self.detail = detail


def reservation(used: int, estimate: int, limit: int) -> int:
    """What an attempt reserves for one token kind: what it used so far plus the estimate with headroom,
    never more than its own limit (design §4.4)."""
    return min(limit, used + math.ceil(estimate * RESERVE_FACTOR))


def counted_input(usage: Usage) -> int:
    """A call's input tokens as the per-review limit counts them: cached ones at ``CACHED_INPUT_WEIGHT``."""
    cached = usage.cached_input_tokens
    return usage.input_tokens - cached + math.ceil(cached * CACHED_INPUT_WEIGHT)


class ReviewLimitReached(Exception):
    def __init__(self, kind: LimitKind, phase: Phase) -> None:
        super().__init__(f"per-review {kind} limit reached while {phase}")
        self.kind = kind
        self.phase = phase


@dataclass
class ReviewBudget:
    max_input_tokens: int
    max_output_tokens: int
    timeout_ms: int
    clock: Clock
    started_ms: int = field(default=-1)
    phase: Phase = "reading"
    input_tokens: int = 0  # as the limit counts them (counted_input)
    output_tokens: int = 0
    cached_input_tokens: int = 0
    calls: int = 0
    reached: ReviewLimitReached | None = None  # the first limit reached, for the partial-review message

    def __post_init__(self) -> None:
        if self.started_ms < 0:
            self.started_ms = self.clock.monotonic_ms()

    @property
    def deadline_ms(self) -> int:
        return self.started_ms + self.timeout_ms

    def _share(self) -> float:
        return READING_SHARE if self.phase == "reading" else 1.0

    def headroom(self) -> tuple[int, int]:
        """Tokens left before the limit of the current phase (the agent loop asks to submit in time)."""
        share = self._share()
        return (
            int(self.max_input_tokens * share) - self.input_tokens,
            int(self.max_output_tokens * share) - self.output_tokens,
        )

    def confirming(self) -> None:
        """From now on the whole limit is available (verification and summary)."""
        self.phase = "confirming"

    def check(self) -> None:
        share = self._share()
        kind: LimitKind | None = None
        if self.input_tokens >= self.max_input_tokens * share:
            kind = "input_tokens"
        elif self.output_tokens >= self.max_output_tokens * share:
            kind = "output_tokens"
        elif self.clock.monotonic_ms() - self.started_ms >= self.timeout_ms * share:
            kind = "time"
        if kind is not None:
            reached = ReviewLimitReached(kind, self.phase)
            self.reached = self.reached or reached
            raise reached

    def before_call(self) -> None:
        self.check()

    def record(self, usage: Usage) -> None:
        self.calls += 1
        self.input_tokens += counted_input(usage)
        self.output_tokens += usage.output_tokens
        self.cached_input_tokens += usage.cached_input_tokens
