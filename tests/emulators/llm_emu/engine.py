"""Protocol-neutral core of llm-emu: scenarios, faults, request log, token rule."""

import asyncio
import math
from dataclasses import dataclass, field
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Match(_Model):
    """Which requests a rule or fault applies to. Every given condition must hold; none = every request."""

    protocol: str | None = None
    system_contains: str | None = None
    message_contains: str | None = None  # in the last user or tool message
    has_tool: str | None = None  # the request offers a tool of this name
    request_index: int | None = Field(default=None, ge=1)  # the n-th request since the last reset


class ToolCallSpec(_Model):
    name: str
    arguments: dict[str, Any] = Field(default_factory=dict)


class Reply(_Model):
    text: str | None = None
    tool_calls: list[ToolCallSpec] = Field(default_factory=list)
    finish: Literal["stop", "length", "content_filter"] | None = None


class Rule(_Model):
    match: Match = Field(default_factory=Match)
    replies: list[Reply] = Field(min_length=1)  # used in order; the last one repeats


class Scenario(_Model):
    rules: list[Rule] = Field(default_factory=list)


FaultKind = Literal[
    "rate_limited",
    "quota_exhausted",
    "auth",
    "permission",
    "server_error",
    "overloaded",
    "context_too_long",
    "invalid_request",
    "slow",
    "hang",
    "hang_body",  # the answer's body except its last byte, then held like hang
    "malformed_json",
    "invalid_tool_arguments",
]


class Fault(_Model):
    kind: FaultKind
    match: Match = Field(default_factory=Match)
    times: int = Field(default=1, ge=1)  # how many matching requests it affects
    retry_after_s: float | None = Field(default=None, ge=0)  # rate_limited only
    delay_s: float = Field(default=0.05, ge=0)  # slow only


@dataclass(frozen=True)
class EmuRequest:
    """What every protocol extracts from a request, so matching works the same for all of them."""

    protocol: str
    index: int
    system: str
    last_message: str
    tool_names: tuple[str, ...]
    body: Any
    input_characters: int
    variant: str = ""  # e.g. "vertex" when one protocol serves two APIs


def token_count(characters: int) -> int:
    """The fixed token rule: characters ÷ 4, rounded up."""
    return math.ceil(characters / 4)


def _matches(match: Match, request: EmuRequest) -> bool:
    return (
        (match.protocol is None or match.protocol == request.protocol)
        and (match.system_contains is None or match.system_contains in request.system)
        and (match.message_contains is None or match.message_contains in request.last_message)
        and (match.has_tool is None or match.has_tool in request.tool_names)
        and (match.request_index is None or match.request_index == request.index)
    )


@dataclass
class _ActiveFault:
    fault: Fault
    remaining: int


@dataclass
class EmulatorState:
    scenario: Scenario = field(default_factory=Scenario)
    cursors: dict[int, int] = field(default_factory=dict)
    faults: list[_ActiveFault] = field(default_factory=list)
    log: list[dict[str, Any]] = field(default_factory=list)
    counter: int = 0
    in_flight: int = 0
    max_in_flight: int = 0
    held: asyncio.Event = field(default_factory=asyncio.Event)  # set: the hanging requests answer
    arrived: asyncio.Event = field(default_factory=asyncio.Event)  # set and replaced at each request

    def release(self) -> None:
        """The requests a ``hang`` holds now answer; a later ``hang`` holds again."""
        self.held.set()
        self.held = asyncio.Event()

    async def requests_after(self, count: int) -> list[dict[str, Any]]:
        """The request log once it has more than ``count`` requests."""
        while len(self.log) <= count:
            await self.arrived.wait()
        return self.log

    def reset(self) -> None:
        self.release()
        self.scenario = Scenario()
        self.cursors.clear()
        self.faults.clear()
        self.log.clear()
        self.counter = 0
        self.in_flight = 0
        self.max_in_flight = 0

    def load_scenario(self, scenario: Scenario) -> None:
        self.scenario = scenario
        self.cursors.clear()

    def add_faults(self, faults: list[Fault]) -> None:
        self.faults.extend(_ActiveFault(fault, fault.times) for fault in faults)

    def next_index(self) -> int:
        self.counter += 1
        return self.counter

    def record(self, request: EmuRequest) -> None:
        entry = {"index": request.index, "protocol": request.protocol, "body": request.body}
        if request.variant:
            entry["variant"] = request.variant
        self.log.append(entry)
        self.arrived.set()
        self.arrived = asyncio.Event()

    def enter(self) -> None:
        self.in_flight += 1
        self.max_in_flight = max(self.max_in_flight, self.in_flight)

    def leave(self) -> None:
        self.in_flight -= 1

    def take_fault(self, request: EmuRequest) -> Fault | None:
        for active in self.faults:
            if active.remaining > 0 and _matches(active.fault.match, request):
                active.remaining -= 1
                return active.fault
        return None

    def take_reply(self, request: EmuRequest) -> Reply | None:
        for number, rule in enumerate(self.scenario.rules):
            if _matches(rule.match, request):
                position = self.cursors.get(number, 0)
                self.cursors[number] = position + 1
                return rule.replies[min(position, len(rule.replies) - 1)]
        return None
