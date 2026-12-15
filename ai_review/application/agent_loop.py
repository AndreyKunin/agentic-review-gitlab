"""Bounded tool-use loop ending in a `submit_*` call (design §4.3).

The model gets the step's first message and its tools, and works in rounds: it asks for tools, gets their
results, and ends the step by calling the step's ``submit_*`` tool with output that passes the step's schema.

Every tool call is answered with a tool result — also when it is not run — so user and assistant turns always
alternate, which every provider requires. The loop is bounded:

- **Turns, tokens, time.** When the step's tool rounds (``max_turns``) are used up, the next call would cross
  the step's token share (projected from the last call: the next input is at least as long, the next reply
  about as long), or the step's deadline has
  passed, the model is told to submit now: calls of that turn are not run, and at most ``FINAL_CALLS`` more
  calls follow. They offer the same tools as before, so the provider's prompt cache still serves the request
  (a changed tool list starts the cache anew); tool calls in them are not run. The last of them offers only
  the submit tool.
- **Schema.** A submit that fails the schema is returned to the model with the problems, at most
  ``max_corrections`` times; one more invalid submit ends the step.
- **Output limit.** A reply cut off at the output limit (``max_tokens``) stays in the conversation, and the
  model is asked to answer more briefly ("compaction"); the ``MAX_CUT_OFFS + 1``-th cut-off ends the step.
- **Budget.** ``CallBudget.before_call`` runs before every LLM call and may stop the review (the per-review
  limit, plan step 10); ``record`` gets every call's usage.
- **Log.** Every call is logged at INFO on ``ai_review.progress``: the step (``STEP_LABEL``), its number,
  its tokens and which tools the model asked for (names only) — ``call_line``.

A step that cannot end with valid output raises ``AgentLoopError`` (failure kind ``invalid_model_output``).
``LlmError`` (after the adapter's own retries) and errors of the budget pass through unchanged.
"""

import asyncio
import json
import logging
from collections import Counter
from collections.abc import Sequence
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from enum import StrEnum
from typing import Protocol

from ai_review.application.budget_guard import counted_input
from ai_review.domain.failures import FailureKind
from ai_review.ports.clock import Clock
from ai_review.ports.llm import (
    CacheHint,
    CompletionRequest,
    CompletionResult,
    LlmAdapter,
    LlmError,
    LlmErrorKind,
    Message,
    TextPart,
    ToolCallPart,
    ToolResultPart,
    Usage,
)
from ai_review.ports.tools import Submission, Tool

FINAL_CALLS = 3  # calls allowed after "submit now"
MAX_CUT_OFFS = 2  # replies cut off at the output limit that are answered with "be brief"
MAX_CALLS_PER_TURN = 8  # tool calls run from one reply; further ones are answered "not run"

# the step a call belongs to, for its log line ("review", "investigate 2", …); set by the orchestrator
STEP_LABEL: ContextVar[str | None] = ContextVar("ai_review_step_label", default=None)
progress_log = logging.getLogger("ai_review.progress")


def _tokens(count: int) -> str:
    return f"{count / 1000:.1f}k" if count >= 1000 else str(count)


def call_line(
    label: str | None, number: int, usage: Usage, calls: Sequence[ToolCallPart], submit: str
) -> str:
    """One model call for the log: its tokens, the cached part, and what the model asked for (tool names
    only, never their arguments)."""
    cached = f" ({_tokens(usage.cached_input_tokens)} cached)" if usage.cached_input_tokens else ""
    line = (
        f"{label or 'model'} call {number} — {_tokens(usage.input_tokens)} input{cached}, "
        f"{_tokens(usage.output_tokens)} output"
    )
    names = Counter(c.tool_name for c in calls)
    if submit in names:
        return line + "; submits"
    if names:
        asked = ", ".join(f"{name} x{n}" if n > 1 else name for name, n in names.items())
        return f"{line}; asks for {asked}"
    return line + "; no tool call"


class AgentLoopErrorKind(StrEnum):
    INVALID_OUTPUT = "invalid_output"  # the submit kept failing the schema
    NO_SUBMISSION = "no_submission"  # the model did not submit, even when told to
    OUTPUT_TOO_LONG = "output_too_long"  # replies kept being cut off at the output limit
    REFUSED = "refused"  # the provider refused to answer (content filter)


class AgentLoopError(Exception):
    def __init__(self, kind: AgentLoopErrorKind, *, calls: int, usage: Usage) -> None:
        super().__init__(f"agent loop: {kind.value} after {calls} calls")
        self.kind = kind
        self.calls = calls
        self.usage = usage

    @property
    def failure_kind(self) -> FailureKind:
        return FailureKind.INVALID_MODEL_OUTPUT


class CallBudget(Protocol):
    """The per-review budget (design §4.4): may stop the review before a call; told what each call used."""

    def before_call(self) -> None: ...

    def record(self, usage: Usage) -> None: ...

    def headroom(self) -> tuple[int, int] | None:
        """Input and output tokens left before the review's limit of the current phase; None: no limit."""
        ...


class NoBudget:
    def before_call(self) -> None:
        pass

    def record(self, usage: Usage) -> None:
        pass

    def headroom(self) -> tuple[int, int] | None:
        return None


@dataclass(frozen=True)
class LoopLimits:
    max_turns: int  # tool rounds (review.max_turns; a child agent's: review.investigations.max_turns)
    max_input_tokens: int  # the step's share of the review's input tokens
    max_output_tokens: int  # the step's share of the review's output tokens
    max_output_tokens_per_call: int  # the model's output limit for one reply
    deadline_ms: int | None = None  # Clock.monotonic_ms() at which the step must submit
    max_corrections: int = 2  # schema-invalid submits returned to the model
    # redesigned engine (plan R4): a tool result followed by this many replies of the model is sent as a short
    # note; context_too_long is then answered by shortening every result and asking once more. None: never.
    shorten_after: int | None = None

    def __post_init__(self) -> None:
        if self.max_turns < 0 or self.max_corrections < 0:
            raise ValueError("max_turns and max_corrections must not be negative")
        if min(self.max_input_tokens, self.max_output_tokens, self.max_output_tokens_per_call) < 1:
            raise ValueError("token limits must be 1 or more")
        if self.shorten_after is not None and self.shorten_after < 1:
            raise ValueError("shorten_after must be 1 or more")

    def with_shortening(self, after: int) -> LoopLimits:
        return replace(self, shorten_after=after)


@dataclass(frozen=True)
class AgentResult[T]:
    output: T
    usage: Usage  # all calls of the step
    calls: int  # LLM calls
    tool_rounds: int  # replies that asked for tools
    forced: bool  # submitted after "submit now"
    messages: tuple[Message, ...] = field(repr=False)  # the conversation, ending with the submitting reply
    forced_by: str | None = None  # turns | input_tokens | output_tokens | time: why, when forced


def _add(total: Usage, usage: Usage) -> Usage:
    return Usage(
        input_tokens=total.input_tokens + usage.input_tokens,
        output_tokens=total.output_tokens + usage.output_tokens,
        cached_input_tokens=total.cached_input_tokens + usage.cached_input_tokens,
    )


SHORTEN_ABOVE_CHARS = 300  # shorter results stay: a note would not be shorter
_REPLIES = ("", "one reply", "two replies")


def _call_label(call: ToolCallPart | None) -> str:
    if call is None:
        return "a tool"
    arguments = json.dumps(dict(call.arguments), separators=(", ", ": "), ensure_ascii=False)
    if len(arguments) > 120:
        arguments = arguments[:117] + "..."
    return f"{call.tool_name}({arguments})"


def shortened(messages: Sequence[Message], after: int, everything: bool = False) -> tuple[Message, ...]:
    """The conversation as sent (design §4.3, context management): a long tool result followed by ``after`` or
    more replies of the model becomes a one-line note naming the call, so the model can repeat it; with
    ``everything``, every long result. The first message is never changed."""
    calls = {c.call_id: c for m in messages if m.role == "assistant" for c in m.tool_calls}
    sent = []
    for index, message in enumerate(messages):
        replies = sum(1 for later in messages[index + 1 :] if later.role == "assistant")
        if message.role != "tool" or not (everything or replies >= after):
            sent.append(message)
            continue
        parts = list(message.parts)
        for position, part in enumerate(message.parts):
            if isinstance(part, ToolResultPart) and len(part.content) > SHORTEN_ABOVE_CHARS:
                ago = _REPLIES[replies] if replies < len(_REPLIES) else f"{replies} replies"
                note = (
                    f"[shortened: the result of {_call_label(calls.get(part.call_id))} was used {ago} ago; "
                    "call it again if needed]"
                )
                parts[position] = ToolResultPart(part.call_id, note, is_error=part.is_error)
        sent.append(Message(role=message.role, parts=tuple(parts)))
    return tuple(sent)


def _sendable(message: Message) -> Message:
    """The reply without empty text parts, which some providers reject when it is sent back."""
    parts = tuple(p for p in message.parts if not (isinstance(p, TextPart) and not p.text.strip()))
    return Message(role="assistant", parts=parts or (TextPart("(empty reply)"),))


class _Loop[T]:
    def __init__(
        self,
        *,
        adapter: LlmAdapter,
        model: str,
        system: str,
        tools: Sequence[Tool],
        submission: Submission[T],
        limits: LoopLimits,
        clock: Clock,
        budget: CallBudget,
        temperature: float | None,
    ) -> None:
        self.adapter, self.model, self.system = adapter, model, system
        self.tools = {tool.spec.name: tool for tool in tools}
        if submission.spec.name in self.tools:
            raise ValueError(f"{submission.spec.name} is both a tool and the submission")
        self.submission, self.limits, self.clock, self.budget = submission, limits, clock, budget
        self.temperature = temperature
        self.submit_name = submission.spec.name
        self.messages: list[Message] = []
        self.usage = Usage(0, 0)
        self.counted_input = 0  # the step's input tokens as the limits count them (cached at a tenth)
        self.last_input = self.last_output = 0
        self.calls = self.rounds = self.corrections = self.cut_offs = self.final_calls = 0
        self.forced_by: str | None = None
        self.final = False

    # ── texts sent to the model ──────────────────────────────────────────────

    def _submit_now(self, reason: str) -> str:
        return f"{reason} Call {self.submit_name} now with what you have found so far."

    def _limit_reason(self) -> str | None:
        limits = self.limits
        found: tuple[str, str] | None = None
        headroom = getattr(self.budget, "headroom", lambda: None)()
        if self.rounds >= limits.max_turns:
            found = ("turns", f"This step has used all {limits.max_turns} tool rounds.")
        elif self.counted_input + self.last_input > limits.max_input_tokens:
            found = ("input_tokens", "This step has used its share of input tokens.")
        elif self.usage.output_tokens + self.last_output > limits.max_output_tokens:
            found = ("output_tokens", "This step has used its share of output tokens.")
        elif limits.deadline_ms is not None and self.clock.monotonic_ms() >= limits.deadline_ms:
            found = ("time", "This step has used its time.")
        elif headroom is not None and headroom[0] < 2 * self.last_input:
            # the review's own limit, with room for the call that submits (plan R6)
            found = ("input_tokens", "The review has nearly used its input tokens.")
        elif headroom is not None and headroom[1] < 2 * self.last_output:
            found = ("output_tokens", "The review has nearly used its output tokens.")
        if found is None:
            return None
        self.forced_by = self.forced_by or found[0]
        return found[1]

    def _error(self, kind: AgentLoopErrorKind) -> AgentLoopError:
        return AgentLoopError(kind, calls=self.calls, usage=self.usage)

    # ── one call ─────────────────────────────────────────────────────────────

    async def _complete(self) -> CompletionResult:
        # the same tools on every call keep the provider's prompt cache valid; only the last call allowed
        # after "submit now" narrows them to the submit tool
        last = self.final and self.final_calls >= FINAL_CALLS - 1
        offered = (
            [self.submission.spec] if last else [*(t.spec for t in self.tools.values()), self.submission.spec]
        )
        after = self.limits.shorten_after
        messages = tuple(self.messages) if after is None else shortened(self.messages, after)
        request = CompletionRequest(
            model=self.model,
            system=self.system,
            messages=messages,
            tools=tuple(offered),
            max_output_tokens=self.limits.max_output_tokens_per_call,
            temperature=self.temperature,
            cache_hint=CacheHint.PREFIX,
        )
        self.budget.before_call()
        try:
            result = await self.adapter.complete(request)
        except LlmError as error:
            if after is None or error.kind is not LlmErrorKind.CONTEXT_TOO_LONG:
                raise
            # once: every long result shortened, the same question again; a second refusal ends the step
            request = replace(request, messages=shortened(self.messages, after, everything=True))
            self.budget.before_call()
            result = await self.adapter.complete(request)
        self.calls += 1
        if self.final:
            self.final_calls += 1
        self.usage = _add(self.usage, result.usage)
        self.counted_input += counted_input(result.usage)
        self.last_input = counted_input(result.usage)
        self.last_output = result.usage.output_tokens
        self.budget.record(result.usage)
        progress_log.info(
            "%s",
            call_line(
                STEP_LABEL.get(), self.calls, result.usage, result.message.tool_calls, self.submit_name
            ),
        )
        return result

    async def _run_tool(self, call: ToolCallPart) -> ToolResultPart:
        if call.arguments_error is not None:
            return ToolResultPart(call.call_id, f"Invalid arguments: {call.arguments_error}.", is_error=True)
        tool = self.tools.get(call.tool_name)
        if tool is None or self.final:
            offered = self.submit_name if self.final else ", ".join([*self.tools, self.submit_name])
            return ToolResultPart(
                call.call_id, f"No tool {call.tool_name!r} here. Tools: {offered}.", is_error=True
            )
        output = await tool.run(call.arguments)
        return ToolResultPart(call.call_id, output.content, is_error=output.is_error)

    # ── the loop ─────────────────────────────────────────────────────────────

    async def run(self, first_message: str) -> AgentResult[T]:
        parts = [TextPart(first_message)]
        if reason := self._limit_reason():  # e.g. no time left at all
            self.final = True
            parts.append(TextPart(self._submit_now(reason)))
        self.messages.append(Message(role="user", parts=tuple(parts)))
        while True:
            if self.final and self.final_calls >= FINAL_CALLS:
                raise self._error(AgentLoopErrorKind.NO_SUBMISSION)
            result = await self._complete()
            reply = result.message
            self.messages.append(_sendable(reply))
            if result.stop_reason == "refused":
                raise self._error(AgentLoopErrorKind.REFUSED)
            calls = reply.tool_calls
            if result.stop_reason == "max_tokens":
                self.cut_offs += 1
                if self.cut_offs > MAX_CUT_OFFS:
                    raise self._error(AgentLoopErrorKind.OUTPUT_TOO_LONG)
                note = (
                    "Your reply was cut off at the output limit and was not used. Reply more briefly: fewer, "
                    f"shorter items; then call {self.submit_name}."
                )
                self._answer(calls, note, note)
                continue
            submits = [c for c in calls if c.tool_name == self.submit_name]
            if submits:
                outcome = self._submission(submits[0])
                if outcome is not None:
                    return outcome
                continue
            if not calls:
                self.messages.append(Message(role="user", parts=(TextPart(self._reminder()),)))
                continue
            await self._tool_round(calls)

    def _reminder(self) -> str:
        """What to say to a reply without tool calls; such a reply uses a tool round too."""
        if self.final:
            return self._submit_now("Only submitting is possible now.")
        self.rounds += 1
        reason = self._limit_reason()
        if reason:
            self.final = True
            return self._submit_now(reason)
        return f"Use the tools if you need more information, then call {self.submit_name}."

    def _answer(self, calls: Sequence[ToolCallPart], tool_text: str, user_text: str) -> None:
        """Answer every call with ``tool_text`` (not run), or — when there were none — say ``user_text``."""
        if calls:
            results = tuple(ToolResultPart(c.call_id, tool_text, is_error=True) for c in calls)
            self.messages.append(Message(role="tool", parts=results))
        else:
            self.messages.append(Message(role="user", parts=(TextPart(user_text),)))

    def _submission(self, call: ToolCallPart) -> AgentResult[T] | None:
        reply = self.messages[-1]
        parsed = (
            [f"(top level): {call.arguments_error}"]
            if call.arguments_error is not None
            else self.submission.parse(call.arguments)
        )
        if not isinstance(parsed, list):
            return AgentResult(
                output=parsed,
                usage=self.usage,
                calls=self.calls,
                tool_rounds=self.rounds,
                forced=self.final,
                forced_by=self.forced_by if self.final else None,
                messages=tuple(self.messages),
            )
        self.corrections += 1
        if self.corrections > self.limits.max_corrections:
            raise self._error(AgentLoopErrorKind.INVALID_OUTPUT)
        problems = "\n".join(f"- {p}" for p in parsed)
        results = []
        for other in reply.tool_calls:
            if other is call:
                text = (
                    f"Not accepted: the submission does not match the schema.\n{problems}\n"
                    f"Fix these and call {self.submit_name} again."
                )
            else:
                text = f"Not run: {self.submit_name} was called in the same reply."
            results.append(ToolResultPart(other.call_id, text, is_error=True))
        self.messages.append(Message(role="tool", parts=tuple(results)))
        return None

    async def _tool_round(self, calls: Sequence[ToolCallPart]) -> None:
        reason = None if self.final else self._limit_reason()
        if reason or self.final:
            self.final = True
            self._answer(
                calls, f"Not run. {self._submit_now(reason or 'Only submitting is possible now.')}", ""
            )
            return
        self.rounds += 1
        run, extra = calls[:MAX_CALLS_PER_TURN], calls[MAX_CALLS_PER_TURN:]
        results = list(await asyncio.gather(*(self._run_tool(call) for call in run)))
        results += [
            ToolResultPart(
                c.call_id, f"Not run: at most {MAX_CALLS_PER_TURN} tool calls per reply.", is_error=True
            )
            for c in extra
        ]
        self.messages.append(Message(role="tool", parts=tuple(results)))


async def run_agent_loop[T](
    *,
    adapter: LlmAdapter,
    model: str,
    system: str,
    first_message: str,
    tools: Sequence[Tool],
    submission: Submission[T],
    limits: LoopLimits,
    clock: Clock,
    budget: CallBudget | None = None,
    temperature: float | None = None,
) -> AgentResult[T]:
    """Run one step's conversation until it submits valid output (design §4.3)."""
    loop = _Loop(
        adapter=adapter,
        model=model,
        system=system,
        tools=tools,
        submission=submission,
        limits=limits,
        clock=clock,
        budget=budget or NoBudget(),
        temperature=temperature,
    )
    return await loop.run(first_message)
