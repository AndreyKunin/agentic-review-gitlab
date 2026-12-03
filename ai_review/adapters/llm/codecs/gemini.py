"""Gemini generateContent codec (design §4.2): the gemini adapter, and Gemini models on Vertex AI.

Checked against the Gemini API and Vertex AI references (2026-11-26): ``contents`` with roles ``user`` /
``model``, parts ``text`` / ``functionCall {name, args}`` / ``functionResponse {name, response}``,
``systemInstruction``, ``tools[].functionDeclarations``, ``generationConfig``, ``finishReason`` (Vertex spells
it with a ``FINISH_REASON_`` prefix), ``usageMetadata`` — ``promptTokenCount`` *includes* cached tokens — and
``responseId``. Vertex's stable v1 API has no ``id`` on function calls, so ids are made up (``call_<n>``) and
results are matched by name; the Gemini API (v1beta) has ids. ``thoughtSignature`` must be sent back with a
call on the next turn and travels in ``provider_metadata``. Not verified (the errors page was not read): the
error status table, the quota-versus-rate-limit wording, and ``RetryInfo.retryDelay``.
"""

import json
import re
from collections.abc import Mapping
from typing import Any

from ai_review.adapters.llm.codecs.common import (
    CONTEXT_MESSAGE,
    Malformed,
    arguments_part,
    json_object,
    malformed,
    parse_retry_after,
    require,
    text_field,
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
)

SIGNATURE = "thoughtSignature"


def _call_names(request: CompletionRequest) -> dict[str, str]:
    return {call.call_id: call.tool_name for message in request.messages for call in message.tool_calls}


def _parts(message: Message, names: Mapping[str, str], with_ids: bool, provider: str) -> list[dict[str, Any]]:
    parts: list[dict[str, Any]] = []
    for part in message.parts:
        if isinstance(part, TextPart):
            if part.text:
                parts.append({"text": part.text})
        elif isinstance(part, ToolCallPart):
            call: dict[str, Any] = {"name": part.tool_name, "args": dict(part.arguments)}
            if with_ids:
                call["id"] = part.call_id
            entry: dict[str, Any] = {"functionCall": call}
            if SIGNATURE in part.provider_metadata:
                entry[SIGNATURE] = part.provider_metadata[SIGNATURE]
            parts.append(entry)
        elif isinstance(part, ToolResultPart):
            name = names.get(part.call_id)
            if name is None:  # Gemini matches results to calls by name: the call must be in the conversation
                raise LlmError(
                    LlmErrorKind.INVALID_REQUEST, provider=provider, detail="tool_result_without_call"
                )
            response: dict[str, Any] = {
                "name": name,
                "response": {"error" if part.is_error else "output": part.content},
            }
            if with_ids:
                response["id"] = part.call_id
            parts.append({"functionResponse": response})
    return parts


def encode_request(request: CompletionRequest, *, with_ids: bool, provider: str) -> dict[str, Any]:
    names = _call_names(request)
    contents = []
    for message in request.messages:
        parts = _parts(message, names, with_ids, provider)
        if parts:
            contents.append({"role": "model" if message.role == "assistant" else "user", "parts": parts})
    body: dict[str, Any] = {"contents": contents}
    if request.system:
        body["systemInstruction"] = {"parts": [{"text": request.system}]}
    if request.tools:
        body["tools"] = [
            {
                "functionDeclarations": [
                    {"name": t.name, "description": t.description, "parameters": dict(t.input_schema)}
                    for t in request.tools
                ]
            }
        ]
    config: dict[str, Any] = {"maxOutputTokens": request.max_output_tokens}
    if request.temperature is not None:
        config["temperature"] = request.temperature
    body["generationConfig"] = config
    return body


_REFUSED = frozenset(
    {
        "SAFETY",
        "RECITATION",
        "BLOCKLIST",
        "PROHIBITED_CONTENT",
        "SPII",
        "IMAGE_SAFETY",
        "IMAGE_PROHIBITED_CONTENT",
        "LANGUAGE",
    }
)
# The model produced something unusable; a new attempt usually works.
_BROKEN = frozenset(
    {
        "MALFORMED_FUNCTION_CALL",
        "MALFORMED_RESPONSE",
        "UNEXPECTED_TOOL_CALL",
        "TOO_MANY_TOOL_CALLS",
        "MISSING_THOUGHT_SIGNATURE",
    }
)


def decode_response(
    body: bytes, *, provider: str, request_id: str | None, latency_ms: int
) -> CompletionResult:
    try:
        root = require(json.loads(body), dict, "body")
        usage = require(root.get("usageMetadata"), dict, "usageMetadata")
        tokens = usage_of(
            input_tokens=require(usage.get("promptTokenCount"), int, "promptTokenCount"),
            output_tokens=require(usage.get("candidatesTokenCount", 0), int, "candidatesTokenCount")
            + require(usage.get("thoughtsTokenCount", 0), int, "thoughtsTokenCount"),
            cached_input_tokens=require(
                usage.get("cachedContentTokenCount", 0), int, "cachedContentTokenCount"
            ),
        )
        candidates = root.get("candidates") or []
        response_id = root.get("responseId") if isinstance(root.get("responseId"), str) else None
        if not candidates:
            if isinstance(root.get("promptFeedback"), dict) and root["promptFeedback"].get("blockReason"):
                return _result([TextPart("")], "refused", tokens, request_id or response_id, latency_ms)
            raise Malformed("candidates")
        candidate = require(require(candidates, list, "candidates")[0], dict, "candidate")
        finish = str(candidate.get("finishReason") or "").removeprefix("FINISH_REASON_")
        if finish in _BROKEN:
            raise Malformed(f"finishReason {finish}")
        parts: list[Part] = []
        number = 0
        content = candidate.get("content") or {}
        for raw in require(content, dict, "content").get("parts") or []:
            item = require(raw, dict, "part")
            if item.get("thought") is True:
                continue  # the model's thinking is not part of the answer
            if "functionCall" in item:
                call = require(item["functionCall"], dict, "functionCall")
                number += 1
                call_id = (
                    call.get("id") if isinstance(call.get("id"), str) and call.get("id") else f"call_{number}"
                )
                metadata = {SIGNATURE: item[SIGNATURE]} if isinstance(item.get(SIGNATURE), str) else {}
                parts.append(
                    arguments_part(
                        call_id, require(call.get("name"), str, "name"), call.get("args"), metadata=metadata
                    )
                )
            elif "text" in item:
                parts.append(TextPart(require(item["text"], str, "text")))
        calls = [p for p in parts if isinstance(p, ToolCallPart)]
        stop: StopReason
        if finish in _REFUSED:
            stop, parts = "refused", [TextPart("")]
        elif finish in {"MAX_TOKENS", "CONTINUATION"}:
            stop = "max_tokens"
        elif calls:
            stop = "tool_use"
        else:
            stop = "end_turn"
    except ValueError, Malformed:
        raise malformed(provider, request_id) from None
    texts = [p for p in parts if isinstance(p, TextPart)]
    if len(texts) > 1:
        parts = [TextPart("".join(p.text for p in texts)), *(p for p in parts if not isinstance(p, TextPart))]
    if not parts:
        parts = [TextPart("")]
    return _result(parts, stop, tokens, request_id or response_id, latency_ms)


def _result(
    parts: list[Part], stop: StopReason, tokens: Any, request_id: str | None, latency_ms: int
) -> CompletionResult:
    return CompletionResult(
        message=Message(role="assistant", parts=tuple(parts)),
        stop_reason=stop,
        usage=tokens,
        provider_request_id=request_id,
        latency_ms=latency_ms,
    )


_DELAY = re.compile(r"^([0-9]+(?:\.[0-9]+)?)s$")


def _retry_delay_ms(details: Any) -> int | None:
    """RetryInfo.retryDelay ("30s") from google.rpc error details."""
    for detail in details if isinstance(details, list) else []:
        if isinstance(detail, dict) and str(detail.get("@type", "")).endswith("RetryInfo"):
            match = _DELAY.match(str(detail.get("retryDelay", "")))
            if match:
                return int(float(match.group(1)) * 1000)
    return None


def error_from_response(
    status: int, headers: Mapping[str, str], body: bytes, *, provider: str, request_id: str | None
) -> LlmError:
    error = json_object(body).get("error")
    error = error if isinstance(error, dict) else {}
    message = text_field(error, "message")
    code = text_field(error, "status") or None
    retry_ms = _retry_delay_ms(error.get("details"))
    if status == 400 and "api key" in message.lower():
        kind = LlmErrorKind.AUTH  # an invalid key is reported as 400 INVALID_ARGUMENT
    elif status in {400, 413}:
        kind = (
            LlmErrorKind.CONTEXT_TOO_LONG
            if status == 413 or CONTEXT_MESSAGE.search(message)
            else LlmErrorKind.INVALID_REQUEST
        )
    elif status == 401:
        kind = LlmErrorKind.AUTH
    elif status in {403, 404}:
        kind = LlmErrorKind.PERMISSION
    elif status == 429:
        # One status for rate limits and exhausted quotas: no retry hint plus billing wording means a quota.
        billing = "billing" in message.lower() or "plan" in message.lower()
        kind = LlmErrorKind.QUOTA_EXHAUSTED if retry_ms is None and billing else LlmErrorKind.RATE_LIMITED
    elif status == 503:
        kind = LlmErrorKind.OVERLOADED
    elif status in {408, 504}:
        kind = LlmErrorKind.TIMEOUT
    elif status >= 500:
        kind = LlmErrorKind.UNAVAILABLE
    else:
        kind = LlmErrorKind.INVALID_REQUEST
    if kind.retryable and retry_ms is None:
        retry_ms = parse_retry_after(headers)
    return LlmError(
        kind,
        provider=provider,
        retry_after_ms=retry_ms if kind.retryable else None,
        provider_request_id=request_id,
        status_code=status,
        detail=code.lower() if code else None,
    )
