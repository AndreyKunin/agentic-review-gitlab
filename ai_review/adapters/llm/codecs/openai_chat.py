"""OpenAI Chat Completions codec (design §4.2): used by openai_compatible (vLLM and compatible servers).

Translates a provider-neutral CompletionRequest into a Chat Completions body, the response back into a
CompletionResult, and HTTP errors into LlmErrorKind. The OpenAI error helpers here are shared with the
Responses codec (same error body). Only short error codes are kept from error bodies — provider messages can
echo the prompt.
"""

import json
from collections.abc import Mapping
from typing import Any

from ai_review.adapters.llm.codecs.common import (
    CONTEXT_MESSAGE,
    ERROR_PREFIX,
    Malformed,
    arguments_part,
    json_object,
    malformed,
    parse_retry_after,
    require,
    usage_of,
)
from ai_review.ports.llm import (
    CompletionRequest,
    CompletionResult,
    LlmError,
    LlmErrorKind,
    Message,
    Part,
    StopReason,
    TextPart,
    ToolCallPart,
    ToolResultPart,
    Usage,
)

# ── request ──────────────────────────────────────────────────────────────────


def _encode_message(message: Message) -> list[dict[str, Any]]:
    if message.role == "user":
        return [{"role": "user", "content": message.text}]
    if message.role == "tool":
        return [
            {
                "role": "tool",
                "tool_call_id": part.call_id,
                "content": (ERROR_PREFIX + part.content) if part.is_error else part.content,
            }
            for part in message.parts
            if isinstance(part, ToolResultPart)
        ]
    entry: dict[str, Any] = {"role": "assistant", "content": message.text or None}
    calls = message.tool_calls
    if calls:
        entry["tool_calls"] = [
            {
                "id": call.call_id,
                "type": "function",
                "function": {"name": call.tool_name, "arguments": encode_arguments(call)},
            }
            for call in calls
        ]
    return [entry]


def encode_arguments(call: ToolCallPart) -> str:
    return json.dumps(dict(call.arguments), ensure_ascii=False, separators=(",", ":"))


def encode_request(request: CompletionRequest) -> dict[str, Any]:
    messages: list[dict[str, Any]] = []
    if request.system:
        messages.append({"role": "system", "content": request.system})
    for message in request.messages:
        messages.extend(_encode_message(message))
    body: dict[str, Any] = {
        "model": request.model,
        "messages": messages,
        "max_tokens": request.max_output_tokens,
    }
    if request.temperature is not None:
        body["temperature"] = request.temperature
    if request.tools:
        body["tools"] = [
            {
                "type": "function",
                "function": {
                    "name": t.name,
                    "description": t.description,
                    "parameters": dict(t.input_schema),
                },
            }
            for t in request.tools
        ]
    return body


# ── response ─────────────────────────────────────────────────────────────────


def _tool_call(raw: Any) -> ToolCallPart:
    call = require(raw, dict, "tool call")
    function = require(call.get("function"), dict, "tool call function")
    arguments = function.get("arguments", "")
    if not isinstance(arguments, str | dict):
        raise Malformed("tool call arguments")
    return arguments_part(
        require(call.get("id"), str, "id"), require(function.get("name"), str, "name"), arguments
    )


def _usage(raw: Any) -> Usage:
    usage = require(raw, dict, "usage")
    details = usage.get("prompt_tokens_details")
    cached = 0
    if isinstance(details, dict) and details.get("cached_tokens") is not None:
        cached = require(details["cached_tokens"], int, "usage cached tokens")
    return usage_of(
        input_tokens=require(usage.get("prompt_tokens"), int, "usage.prompt_tokens"),
        output_tokens=require(usage.get("completion_tokens"), int, "usage.completion_tokens"),
        cached_input_tokens=cached,
    )


def _stop_reason(finish: Any, has_calls: bool) -> StopReason:
    if finish == "length":
        return "max_tokens"
    if finish == "content_filter":
        return "refused"
    if finish == "tool_calls" or has_calls:
        if not has_calls:
            raise Malformed("finish_reason tool_calls without tool calls")
        return "tool_use"
    return "end_turn"


def decode_response(
    body: bytes, *, provider: str, request_id: str | None, latency_ms: int
) -> CompletionResult:
    """Parse a 200 response. Raises LlmError(MALFORMED_RESPONSE) when it is not the documented format."""
    try:
        root = require(json.loads(body), dict, "body")
        choices = require(root.get("choices"), list, "choices")
        if not choices:
            raise Malformed("choices")
        choice = require(choices[0], dict, "choice")
        message = require(choice.get("message"), dict, "message")
        content = message.get("content")
        if content is not None and not isinstance(content, str):
            raise Malformed("content")
        calls = [_tool_call(raw) for raw in require(message.get("tool_calls") or [], list, "tool_calls")]
        stop = _stop_reason(choice.get("finish_reason"), bool(calls))
        usage = _usage(root.get("usage"))
    except ValueError, Malformed:
        raise malformed(provider, request_id) from None
    parts: list[Part] = []
    if stop == "refused":
        parts.append(TextPart(""))
    else:
        if content or not calls:
            parts.append(TextPart(content or ""))
        parts.extend(calls)
    body_id = root.get("id")
    return CompletionResult(
        message=Message(role="assistant", parts=tuple(parts)),
        stop_reason=stop,
        usage=usage,
        provider_request_id=request_id or (body_id if isinstance(body_id, str) else None),
        latency_ms=latency_ms,
    )


# ── errors (shared with the Responses codec) ─────────────────────────────────

# 429 codes that mean "spend or quota exhausted": retrying will not help (OpenAI error-codes guide).
QUOTA_CODES = frozenset(
    {
        "insufficient_quota",
        "credit_balance_exhausted",
        "organization_spend_limit_exceeded",
        "project_spend_limit_exceeded",
        "organization_usage_limit_exceeded",
    }
)


def _error_fields(body: bytes) -> tuple[str | None, str | None, str]:
    """(code, type, message) from an OpenAI-style error body; message is only used for classification."""
    data = json_object(body)
    if not data:
        return None, None, ""
    error = data.get("error")
    if isinstance(error, str):
        return None, None, error
    if not isinstance(error, dict):
        # vLLM puts the error at the top level: {"object": "error", "message": ..., "type": ..., "code": 400}
        error = data
    raw_code, raw_type, raw_message = error.get("code"), error.get("type"), error.get("message")
    return (
        raw_code if isinstance(raw_code, str) else None,
        raw_type if isinstance(raw_type, str) else None,
        raw_message if isinstance(raw_message, str) else "",
    )


def error_from_response(
    status: int, headers: Mapping[str, str], body: bytes, *, provider: str, request_id: str | None
) -> LlmError:
    code, error_type, message = _error_fields(body)
    if status == 401:
        kind = LlmErrorKind.AUTH
    elif status in {403, 404}:
        kind = LlmErrorKind.PERMISSION
    elif status == 408:
        kind = LlmErrorKind.TIMEOUT
    elif status == 413:
        kind = LlmErrorKind.CONTEXT_TOO_LONG
    elif status == 429:
        quota = bool({code, error_type} & QUOTA_CODES)
        kind = LlmErrorKind.QUOTA_EXHAUSTED if quota else LlmErrorKind.RATE_LIMITED
    elif status in {400, 422}:
        context = code == "context_length_exceeded" or bool(CONTEXT_MESSAGE.search(message))
        kind = LlmErrorKind.CONTEXT_TOO_LONG if context else LlmErrorKind.INVALID_REQUEST
    elif status in {503, 529}:
        kind = LlmErrorKind.OVERLOADED
    elif status >= 500:
        kind = LlmErrorKind.UNAVAILABLE
    else:
        kind = LlmErrorKind.INVALID_REQUEST
    return LlmError(
        kind,
        provider=provider,
        retry_after_ms=parse_retry_after(headers) if kind.retryable else None,
        provider_request_id=request_id,
        status_code=status,
        detail=code or error_type,
    )


__all__ = [
    "decode_response",
    "encode_arguments",
    "encode_request",
    "error_from_response",
    "parse_retry_after",
]
