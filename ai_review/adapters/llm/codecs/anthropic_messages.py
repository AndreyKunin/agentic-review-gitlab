"""Anthropic Messages codec (design §4.2): the anthropic adapter, and Claude models on Vertex AI.

Checked against platform.claude.com (2026-11-26): content blocks text / tool_use / tool_result, tools with
``input_schema``, ``cache_control`` on blocks, stop reasons, the ``request-id`` header, the error body
``{"type": "error", "error": {"type", "message"}}`` with its status table, and that ``input_tokens`` does
**not** include cached tokens (total input = input + cache_creation + cache_read). Not found in the docs: the
wording of a too-long prompt; it is recognised by its message.
"""

import json
from collections.abc import Mapping
from typing import Any

from ai_review.adapters.llm.codecs.common import (
    CONTEXT_MESSAGE,
    Malformed,
    arguments_part,
    malformed,
    parse_retry_after,
    require,
    text_field,
    usage_of,
)
from ai_review.ports.llm import (
    CacheHint,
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
)

API_VERSION = "2026-10-21"  # anthropic-version header (example on the Messages reference)
VERTEX_VERSION = "vertex-2023-10-16"  # anthropic_version in the body on Vertex AI

_CACHE = {"type": "ephemeral"}


def _blocks(message: Message) -> list[dict[str, Any]]:
    blocks: list[dict[str, Any]] = []
    for part in message.parts:
        if isinstance(part, TextPart):
            if part.text:  # the API rejects empty text blocks
                blocks.append({"type": "text", "text": part.text})
        elif isinstance(part, ToolCallPart):
            blocks.append(
                {
                    "type": "tool_use",
                    "id": part.call_id,
                    "name": part.tool_name,
                    "input": dict(part.arguments),
                }
            )
        elif isinstance(part, ToolResultPart):
            block: dict[str, Any] = {
                "type": "tool_result",
                "tool_use_id": part.call_id,
                "content": part.content,
            }
            if part.is_error:
                block["is_error"] = True
            blocks.append(block)
    return blocks


def encode_request(request: CompletionRequest, *, vertex: bool = False) -> dict[str, Any]:
    """The Messages body; on Vertex the model goes into the URL and ``anthropic_version`` into the body."""
    cache = request.cache_hint is CacheHint.PREFIX
    body: dict[str, Any] = {"max_tokens": request.max_output_tokens}
    if vertex:
        body["anthropic_version"] = VERTEX_VERSION
    else:
        body["model"] = request.model
    if request.system:
        body["system"] = (
            [{"type": "text", "text": request.system, "cache_control": _CACHE}] if cache else request.system
        )
    messages: list[dict[str, Any]] = []
    for message in request.messages:
        blocks = _blocks(message)
        if blocks:  # an assistant turn that was only an empty refusal has nothing to send
            messages.append(
                {"role": "assistant" if message.role == "assistant" else "user", "content": blocks}
            )
    if cache and messages and messages[0]["role"] == "user":
        # the first message is the stable bulk of a step (the review's diff): cached with the prefix
        messages[0]["content"][-1]["cache_control"] = _CACHE
    body["messages"] = messages
    if request.tools:
        tools = [
            {"name": t.name, "description": t.description, "input_schema": dict(t.input_schema)}
            for t in request.tools
        ]
        if cache:
            tools[-1]["cache_control"] = _CACHE
        body["tools"] = tools
    if request.temperature is not None:
        body["temperature"] = request.temperature
    return body


_STOP: dict[str, StopReason] = {
    "end_turn": "end_turn",
    "stop_sequence": "end_turn",
    "pause_turn": "end_turn",  # only with server tools, which the reviewer does not use
    "tool_use": "tool_use",
    "max_tokens": "max_tokens",
    "model_context_window_exceeded": "max_tokens",  # the answer was cut off by the window
    "refusal": "refused",
}


def decode_response(
    body: bytes, *, provider: str, request_id: str | None, latency_ms: int
) -> CompletionResult:
    try:
        root = require(json.loads(body), dict, "body")
        content = require(root.get("content"), list, "content")
        parts: list[Part] = []
        for raw in content:
            block = require(raw, dict, "content block")
            if block.get("type") == "text":
                parts.append(TextPart(require(block.get("text"), str, "text")))
            elif block.get("type") == "tool_use":
                parts.append(
                    arguments_part(
                        require(block.get("id"), str, "tool_use id"),
                        require(block.get("name"), str, "name"),
                        block.get("input"),
                    )
                )
            # thinking and other blocks are not used by the reviewer
        stop = _STOP.get(str(root.get("stop_reason")), "end_turn")
        calls = [p for p in parts if isinstance(p, ToolCallPart)]
        if stop == "tool_use" and not calls:
            raise Malformed("stop_reason tool_use without tool_use blocks")
        if calls and stop == "end_turn":
            stop = "tool_use"
        usage = require(root.get("usage"), dict, "usage")
        cache_read = usage.get("cache_read_input_tokens") or 0
        cache_write = usage.get("cache_creation_input_tokens") or 0
        tokens = usage_of(
            input_tokens=require(usage.get("input_tokens"), int, "input_tokens")
            + require(cache_read, int, "cache_read_input_tokens")
            + require(cache_write, int, "cache_creation_input_tokens"),
            output_tokens=require(usage.get("output_tokens"), int, "output_tokens"),
            cached_input_tokens=cache_read,
        )
    except ValueError, Malformed:
        raise malformed(provider, request_id) from None
    if stop == "refused":
        parts = [TextPart("")]
    elif not any(isinstance(p, TextPart) for p in parts) and not calls:
        parts.insert(0, TextPart(""))
    body_id = root.get("id")
    return CompletionResult(
        message=Message(role="assistant", parts=tuple(parts)),
        stop_reason=stop,
        usage=tokens,
        provider_request_id=request_id or (body_id if isinstance(body_id, str) else None),
        latency_ms=latency_ms,
    )


_BY_TYPE: dict[str, LlmErrorKind] = {
    "authentication_error": LlmErrorKind.AUTH,
    "permission_error": LlmErrorKind.PERMISSION,
    "not_found_error": LlmErrorKind.PERMISSION,
    "billing_error": LlmErrorKind.QUOTA_EXHAUSTED,
    "rate_limit_error": LlmErrorKind.RATE_LIMITED,
    "request_too_large": LlmErrorKind.CONTEXT_TOO_LONG,
    "api_error": LlmErrorKind.UNAVAILABLE,
    "timeout_error": LlmErrorKind.TIMEOUT,
    "overloaded_error": LlmErrorKind.OVERLOADED,
}

_BY_STATUS: dict[int, LlmErrorKind] = {
    401: LlmErrorKind.AUTH,
    402: LlmErrorKind.QUOTA_EXHAUSTED,
    403: LlmErrorKind.PERMISSION,
    404: LlmErrorKind.PERMISSION,
    408: LlmErrorKind.TIMEOUT,
    413: LlmErrorKind.CONTEXT_TOO_LONG,
    429: LlmErrorKind.RATE_LIMITED,
    503: LlmErrorKind.OVERLOADED,
    504: LlmErrorKind.TIMEOUT,
    529: LlmErrorKind.OVERLOADED,
}


def error_from_response(
    status: int, headers: Mapping[str, str], body: bytes, *, provider: str, request_id: str | None
) -> LlmError:
    error_type, message = None, ""
    try:
        data = json.loads(body)
        error = data.get("error") if isinstance(data, dict) else None
        if isinstance(error, dict):
            error_type = text_field(error, "type") or None
            message = text_field(error, "message")
    except ValueError:
        pass
    if error_type in _BY_TYPE:
        kind = _BY_TYPE[error_type]
    elif status in _BY_STATUS:
        kind = _BY_STATUS[status]
    elif status >= 500:
        kind = LlmErrorKind.UNAVAILABLE
    else:
        kind = LlmErrorKind.INVALID_REQUEST
    if kind is LlmErrorKind.INVALID_REQUEST and CONTEXT_MESSAGE.search(message):
        kind = LlmErrorKind.CONTEXT_TOO_LONG
    return LlmError(
        kind,
        provider=provider,
        retry_after_ms=parse_retry_after(headers) if kind.retryable else None,
        provider_request_id=request_id,
        status_code=status,
        detail=error_type,
    )
