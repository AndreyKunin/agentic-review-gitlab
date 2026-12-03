"""A scripted model for unit tests: answers from a list, or per review step, and keeps every request."""

from collections.abc import Callable
from typing import Any

from ai_review.ports.llm import (
    CompletionRequest,
    CompletionResult,
    Message,
    ModelCapabilities,
    StopReason,
    TextPart,
    ToolCallPart,
    Usage,
)

USAGE = Usage(100, 10)

type Reply = CompletionResult | Exception | Callable[[CompletionRequest], CompletionResult]


def result(
    *parts: TextPart | ToolCallPart, stop: StopReason | None = None, usage: Usage = USAGE
) -> CompletionResult:
    calls = [p for p in parts if isinstance(p, ToolCallPart)]
    reason: StopReason = stop or ("tool_use" if calls else "end_turn")
    return CompletionResult(
        message=Message(role="assistant", parts=parts or (TextPart(""),)),
        stop_reason=reason,
        usage=usage,
        provider_request_id=None,
        latency_ms=1,
    )


def call(name: str, call_id: str = "c1", **arguments: Any) -> ToolCallPart:
    return ToolCallPart(call_id=call_id, tool_name=name, arguments=arguments)


def submitting(name: str, **arguments: Any) -> CompletionResult:
    """A reply that calls the submit tool ``name`` with ``arguments``."""
    return result(call(name, "s1", **arguments))


class ScriptedAdapter:
    """Answers with the next scripted reply; the last one repeats. Keeps every request.

    With ``routes``, the reply list is chosen by the review step named in the system prompt
    (``Review step: <name>``); each step's list is used in order, its last reply repeating.
    """

    def __init__(
        self, *replies: Reply, routes: dict[str, list[Reply]] | None = None, window: int = 100_000
    ) -> None:
        self.replies = list(replies)
        self.routes = {step: list(answers) for step, answers in (routes or {}).items()}
        self.requests: list[CompletionRequest] = []
        self.window = window

    @property
    def name(self) -> str:
        return "scripted"

    def capabilities(self, model: str) -> ModelCapabilities:
        return ModelCapabilities(
            tool_calling=True, context_window_tokens=self.window, max_output_tokens=4096, prompt_caching=False
        )

    def step_requests(self, step: str) -> list[CompletionRequest]:
        return [r for r in self.requests if r.system.startswith(f"Review step: {step}\n")]

    async def complete(self, request: CompletionRequest) -> CompletionResult:
        self.requests.append(request)
        replies = self.replies
        if self.routes:
            step = request.system.split("\n", 1)[0].removeprefix("Review step: ")
            if step not in self.routes:
                raise AssertionError(f"no scripted answer for step {step!r}")
            replies = self.routes[step]
        reply = replies.pop(0) if len(replies) > 1 else replies[0]
        if isinstance(reply, Exception):
            raise reply
        return reply(request) if callable(reply) else reply
