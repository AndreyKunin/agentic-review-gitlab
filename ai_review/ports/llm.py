"""LlmAdapter interface and message types (design §4.2).

Every access route to a model implements ``LlmAdapter``: send one provider-neutral turn (conversation and
tools the model may use), get back the model's message, token usage and — on failure — a typed ``LlmError``.
Retry, failure messages and reporting live above the adapters, so they need to know only which of the error
kinds happened, not which provider said it.
"""

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Literal, Protocol

# ── message parts ────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class TextPart:
    text: str


ARGUMENTS_ERROR = "arguments are not a JSON object"  # the one wording, whatever the provider sent


@dataclass(frozen=True)
class ToolCallPart:
    """The model asks to use a tool."""

    call_id: str
    tool_name: str
    arguments: Mapping[str, Any]  # already parsed from JSON
    # Set when the model's arguments were not a JSON object (decision Q32); ``arguments`` is then empty; the
    # agent loop returns this text to the model as a tool error.
    arguments_error: str | None = None
    # Opaque data the provider needs back with this call on the next turn (Gemini's thoughtSignature).
    # Adapter-specific, so not part of equality: every adapter must produce equal results.
    provider_metadata: Mapping[str, Any] = field(default_factory=dict, compare=False)

    def __post_init__(self) -> None:
        if not self.call_id or not self.tool_name:
            raise ValueError("a tool call needs a call_id and a tool_name")
        if self.arguments_error is not None and self.arguments:
            raise ValueError("a tool call with an arguments_error has no arguments")


@dataclass(frozen=True)
class ToolResultPart:
    """What a tool returned, sent back to the model."""

    call_id: str
    content: str
    is_error: bool = False

    def __post_init__(self) -> None:
        if not self.call_id:
            raise ValueError("a tool result needs the call_id of its tool call")


type Part = TextPart | ToolCallPart | ToolResultPart
type Role = Literal["user", "assistant", "tool"]

_ALLOWED_PARTS: dict[str, tuple[type, ...]] = {
    "user": (TextPart,),
    "assistant": (TextPart, ToolCallPart),
    "tool": (ToolResultPart,),
}


@dataclass(frozen=True)
class Message:
    role: Role
    parts: tuple[Part, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "parts", tuple(self.parts))
        if self.role not in _ALLOWED_PARTS:
            raise ValueError(f"unknown message role {self.role!r}")
        if not self.parts:
            raise ValueError("a message needs at least one part")
        allowed = _ALLOWED_PARTS[self.role]
        for part in self.parts:
            if not isinstance(part, allowed):
                raise ValueError(f"a {self.role} message cannot contain a {type(part).__name__}")

    @property
    def text(self) -> str:
        return "\n\n".join(part.text for part in self.parts if isinstance(part, TextPart))

    @property
    def tool_calls(self) -> tuple[ToolCallPart, ...]:
        return tuple(part for part in self.parts if isinstance(part, ToolCallPart))


# ── request and result ───────────────────────────────────────────────────────

_TOOL_NAME = re.compile(r"[A-Za-z0-9_-]{1,64}")


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    input_schema: Mapping[str, Any]  # JSON schema of the tool's input

    def __post_init__(self) -> None:
        if not _TOOL_NAME.fullmatch(self.name):
            raise ValueError("a tool name is 1-64 characters of letters, digits, '_' and '-'")


class CacheHint(StrEnum):
    """Adapters with prompt caching use it, others ignore it."""

    NONE = "none"
    PREFIX = "prefix"  # system prompt, tools and the first message are stable: cache them


@dataclass(frozen=True)
class CompletionRequest:
    model: str  # provider-specific model id, from defaults.yaml
    system: str
    messages: tuple[Message, ...]
    tools: tuple[ToolSpec, ...]
    max_output_tokens: int
    temperature: float | None = None
    timeout_ms: int = 120_000
    cache_hint: CacheHint = CacheHint.NONE

    def __post_init__(self) -> None:
        object.__setattr__(self, "messages", tuple(self.messages))
        object.__setattr__(self, "tools", tuple(self.tools))
        if not self.model:
            raise ValueError("a request needs a model")
        if not self.messages:
            raise ValueError("a request needs at least one message")
        if self.max_output_tokens < 1:
            raise ValueError("max_output_tokens must be 1 or more")
        if self.timeout_ms < 1:
            raise ValueError("timeout_ms must be 1 or more")
        if self.temperature is not None and not 0 <= self.temperature <= 2:
            raise ValueError("temperature must be between 0 and 2")
        names = [tool.name for tool in self.tools]
        if len(names) != len(set(names)):
            raise ValueError("tool names must be unique")


type StopReason = Literal["end_turn", "tool_use", "max_tokens", "refused"]


@dataclass(frozen=True)
class Usage:
    input_tokens: int  # all input tokens, including cached ones
    output_tokens: int
    cached_input_tokens: int = 0  # the part of input_tokens served from the provider's prompt cache

    def __post_init__(self) -> None:
        if min(self.input_tokens, self.output_tokens, self.cached_input_tokens) < 0:
            raise ValueError("token counts cannot be negative")
        if self.cached_input_tokens > self.input_tokens:
            raise ValueError("cached input tokens are part of the input tokens")


@dataclass(frozen=True)
class CompletionResult:
    message: Message  # role = assistant
    stop_reason: StopReason
    usage: Usage
    provider_request_id: str | None  # for support tickets with the vendor
    latency_ms: int = field(compare=False)  # measured, so not part of equality

    def __post_init__(self) -> None:
        if self.message.role != "assistant":
            raise ValueError("a completion result is an assistant message")
        if self.stop_reason == "tool_use" and not self.message.tool_calls:
            raise ValueError("stop_reason tool_use needs at least one tool call")


@dataclass(frozen=True)
class ModelCapabilities:
    tool_calling: bool
    context_window_tokens: int
    max_output_tokens: int
    prompt_caching: bool


# ── errors ───────────────────────────────────────────────────────────────────


class LlmErrorKind(StrEnum):
    AUTH = "auth"  # bad or missing credentials — not retried
    PERMISSION = "permission"  # model not enabled for this account / region — not retried
    QUOTA_EXHAUSTED = "quota_exhausted"  # vendor quota or spend limit reached — not retried
    RATE_LIMITED = "rate_limited"  # retried, honours Retry-After
    OVERLOADED = "overloaded"  # retried
    CONTEXT_TOO_LONG = "context_too_long"  # not retried; the step splits its input and tries again
    INVALID_REQUEST = "invalid_request"  # not retried — a bug on our side
    TIMEOUT = "timeout"  # retried
    UNAVAILABLE = "unavailable"  # network / 5xx — retried
    MALFORMED_RESPONSE = "malformed_response"  # not the provider's documented format — retried (decision Q31)

    @property
    def retryable(self) -> bool:
        return self in _RETRYABLE


_RETRYABLE = frozenset(
    {
        LlmErrorKind.RATE_LIMITED,
        LlmErrorKind.OVERLOADED,
        LlmErrorKind.TIMEOUT,
        LlmErrorKind.UNAVAILABLE,
        LlmErrorKind.MALFORMED_RESPONSE,
    }
)

_DETAIL = re.compile(r"[a-z0-9_.-]{1,64}")


class LlmError(Exception):
    """A failed turn. Never carries prompt text, provider messages or credentials — only codes."""

    def __init__(
        self,
        kind: LlmErrorKind,
        *,
        provider: str,
        retry_after_ms: int | None = None,
        provider_request_id: str | None = None,
        status_code: int | None = None,
        detail: str | None = None,
    ) -> None:
        self.kind = kind
        self.provider = provider
        self.retry_after_ms = retry_after_ms
        self.provider_request_id = provider_request_id
        self.status_code = status_code
        # Only a short machine code (e.g. 'insufficient_quota') is kept; free text could echo the prompt.
        self.detail = detail if detail is not None and _DETAIL.fullmatch(detail) else None
        text = f"{provider}: {kind.value}"
        if status_code is not None:
            text += f" (HTTP {status_code})"
        if self.detail:
            text += f" [{self.detail}]"
        super().__init__(text)

    @property
    def retryable(self) -> bool:
        return self.kind.retryable


# ── the interface ────────────────────────────────────────────────────────────


class LlmAdapter(Protocol):
    """One access route to a model: a library object, created at start-up from `model:` in defaults.yaml."""

    @property
    def name(self) -> str:
        """The adapter type, e.g. "vertex"."""
        ...

    def capabilities(self, model: str) -> ModelCapabilities: ...

    async def complete(self, request: CompletionRequest) -> CompletionResult:
        """Send one turn. Raises LlmError; never returns a partial result."""
        ...
