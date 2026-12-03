"""Helpers every codec shares: strict field reading, tool-call arguments, usage, Retry-After, wording."""

import json
import re
from collections.abc import Mapping
from typing import Any

from ai_review.ports.llm import ARGUMENTS_ERROR, LlmError, LlmErrorKind, ToolCallPart, Usage

ERROR_PREFIX = "Error: "  # for protocols whose tool results have no error flag

# How providers word an over-long prompt when they send no specific code.
CONTEXT_MESSAGE = re.compile(
    r"context length|context window|too many tokens|prompt is too long|input is too long"
    r"|maximum number of tokens|exceeds the maximum.*tokens|token limit",
    re.IGNORECASE,
)


class Malformed(Exception):
    """The response is not the provider's documented format."""


def require(value: Any, kind: type | tuple[type, ...], what: str) -> Any:
    """``value`` if it has type ``kind`` (a bool is never an int), else Malformed."""
    if not isinstance(value, kind) or (isinstance(value, bool) and kind is int):
        raise Malformed(what)
    return value


def malformed(provider: str, request_id: str | None) -> LlmError:
    return LlmError(LlmErrorKind.MALFORMED_RESPONSE, provider=provider, provider_request_id=request_id)


def arguments_part(
    call_id: str, name: str, arguments: Any, *, metadata: Mapping[str, Any] | None = None
) -> ToolCallPart:
    """A tool call from arguments sent as an object, a JSON string, or nothing."""
    if not call_id or not name:
        raise Malformed("tool call id or name")
    meta = dict(metadata or {})
    if arguments is None or (isinstance(arguments, str) and not arguments.strip()):
        return ToolCallPart(call_id=call_id, tool_name=name, arguments={}, provider_metadata=meta)
    if isinstance(arguments, str):
        try:
            arguments = json.loads(arguments)
        except ValueError:
            arguments = None
    if not isinstance(arguments, dict):
        return ToolCallPart(
            call_id=call_id,
            tool_name=name,
            arguments={},
            arguments_error=ARGUMENTS_ERROR,
            provider_metadata=meta,
        )
    return ToolCallPart(call_id=call_id, tool_name=name, arguments=arguments, provider_metadata=meta)


def usage_of(*, input_tokens: int, output_tokens: int, cached_input_tokens: int) -> Usage:
    try:
        return Usage(
            input_tokens=input_tokens, output_tokens=output_tokens, cached_input_tokens=cached_input_tokens
        )
    except ValueError:
        raise Malformed("usage values") from None


def parse_retry_after(headers: Mapping[str, str]) -> int | None:
    """Milliseconds from ``retry-after-ms`` or ``retry-after`` (seconds). HTTP dates are not used."""
    lowered = {key.lower(): value for key, value in headers.items()}
    for name, factor in (("retry-after-ms", 1.0), ("retry-after", 1000.0)):
        raw = lowered.get(name)
        if raw is None:
            continue
        try:
            value = float(raw.strip())
        except ValueError:
            continue
        if value >= 0:
            return int(value * factor)
    return None


def text_field(data: Mapping[str, Any], key: str, default: str = "") -> str:
    """``data[key]`` if it is a string, else ``default``."""
    value = data.get(key)
    return value if isinstance(value, str) else default


def json_object(body: bytes) -> dict[str, Any]:
    """The body as a JSON object, or {} — for error bodies, which may be anything."""
    try:
        data = json.loads(body)
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}
