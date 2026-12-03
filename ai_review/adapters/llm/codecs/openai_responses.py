"""OpenAI Responses codec (design §4.2): the openai adapter, and azure_openai on Azure's v1 API (decision
Q35).

Checked against developers.openai.com (2026-11-26): ``instructions``, ``input`` items (user messages,
``function_call``, ``function_call_output``), function tools (``type, name, description, parameters``),
``max_output_tokens`` (at least 16), ``store``, response ``status`` / ``incomplete_details.reason``, output
items ``message`` (``output_text`` / ``refusal``) and ``function_call``, and the usage fields. Not found in
the docs, so assumed as for Chat Completions: ``input_tokens`` includes ``cached_tokens``, the
``x-request-id`` header, and the ``context_length_exceeded`` code. Errors share the Chat Completions error
helpers (same error body).
"""

import json
from typing import Any

from ai_review.adapters.llm.codecs.common import (
    ERROR_PREFIX,
    Malformed,
    arguments_part,
    malformed,
    require,
    usage_of,
)
from ai_review.adapters.llm.codecs.openai_chat import encode_arguments, error_from_response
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
)

MIN_OUTPUT_TOKENS = 16  # the API's minimum for max_output_tokens


def _items(message: Message) -> list[dict[str, Any]]:
    if message.role == "user":
        return [{"role": "user", "content": message.text}]
    if message.role == "tool":
        return [
            {
                "type": "function_call_output",
                "call_id": part.call_id,
                "output": (ERROR_PREFIX + part.content) if part.is_error else part.content,
            }
            for part in message.parts
            if isinstance(part, ToolResultPart)
        ]
    items: list[dict[str, Any]] = []
    if message.text:
        items.append({"role": "assistant", "content": message.text})
    items.extend(
        {"type": "function_call", "call_id": c.call_id, "name": c.tool_name, "arguments": encode_arguments(c)}
        for c in message.tool_calls
    )
    return items


def encode_request(request: CompletionRequest) -> dict[str, Any]:
    body: dict[str, Any] = {
        "model": request.model,
        "input": [item for message in request.messages for item in _items(message)],
        "max_output_tokens": max(MIN_OUTPUT_TOKENS, request.max_output_tokens),
        "store": False,  # nothing of a review is kept by the provider beyond the call
    }
    if request.system:
        body["instructions"] = request.system
    if request.tools:
        body["tools"] = [
            {
                "type": "function",
                "name": t.name,
                "description": t.description,
                "parameters": dict(t.input_schema),
            }
            for t in request.tools
        ]
    if request.temperature is not None:
        body["temperature"] = request.temperature
    return body


def decode_response(
    body: bytes, *, provider: str, request_id: str | None, latency_ms: int
) -> CompletionResult:
    try:
        root = require(json.loads(body), dict, "body")
        status = root.get("status")
        if status == "failed":
            error = root.get("error") if isinstance(root.get("error"), dict) else {}
            code = error.get("code") if isinstance(error.get("code"), str) else None
            raise LlmError(
                LlmErrorKind.UNAVAILABLE, provider=provider, provider_request_id=request_id, detail=code
            )
        if status not in {"completed", "incomplete"}:
            raise Malformed("status")
        parts: list[Part] = []
        refused = False
        for raw in require(root.get("output"), list, "output"):
            item = require(raw, dict, "output item")
            if item.get("type") == "message":
                for content in require(item.get("content"), list, "message content"):
                    block = require(content, dict, "content part")
                    if block.get("type") == "output_text":
                        parts.append(TextPart(require(block.get("text"), str, "output_text")))
                    elif block.get("type") == "refusal":
                        refused = True
            elif item.get("type") == "function_call":
                arguments = item.get("arguments", "")
                if not isinstance(arguments, str | dict):
                    raise Malformed("function_call arguments")
                parts.append(
                    arguments_part(
                        require(item.get("call_id"), str, "call_id"),
                        require(item.get("name"), str, "name"),
                        arguments,
                    )
                )
            # reasoning and other item types are not used by the reviewer
        calls = [p for p in parts if isinstance(p, ToolCallPart)]
        stop: StopReason
        reason = (root.get("incomplete_details") or {}).get("reason") if status == "incomplete" else None
        if refused or reason == "content_filter":
            stop = "refused"
        elif reason == "max_output_tokens":
            stop = "max_tokens"
        elif calls:
            stop = "tool_use"
        else:
            stop = "end_turn"
        usage = require(root.get("usage"), dict, "usage")
        details = usage.get("input_tokens_details")
        cached = details.get("cached_tokens", 0) if isinstance(details, dict) else 0
        tokens = usage_of(
            input_tokens=require(usage.get("input_tokens"), int, "input_tokens"),
            output_tokens=require(usage.get("output_tokens"), int, "output_tokens"),
            cached_input_tokens=require(cached or 0, int, "cached_tokens"),
        )
    except ValueError, Malformed, AttributeError:
        raise malformed(provider, request_id) from None
    if stop == "refused" or not parts:
        parts = [TextPart("")]
    text_parts = [p for p in parts if isinstance(p, TextPart)]
    if len(text_parts) > 1:  # several output_text parts form one answer
        joined = TextPart("".join(p.text for p in text_parts))
        parts = [joined, *(p for p in parts if not isinstance(p, TextPart))]
    body_id = root.get("id")
    return CompletionResult(
        message=Message(role="assistant", parts=tuple(parts)),
        stop_reason=stop,
        usage=tokens,
        provider_request_id=request_id or (body_id if isinstance(body_id, str) else None),
        latency_ms=latency_ms,
    )


__all__ = ["decode_response", "encode_request", "error_from_response"]
