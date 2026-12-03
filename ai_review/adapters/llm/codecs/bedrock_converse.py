"""Amazon Bedrock Converse codec (design §4.2): the bedrock adapter.

Checked against the Converse API reference and botocore's bedrock-runtime service model (2026-11-26): messages
with ``text`` / ``toolUse {toolUseId, name, input}`` / ``toolResult {toolUseId, content, status}`` blocks,
``system``, ``toolConfig.tools[].toolSpec`` with ``inputSchema.json``, ``inferenceConfig``, the ``stopReason``
values, the ``usage`` fields, the errors and their statuses, and the ``x-amzn-requestid`` /
``x-amzn-errortype`` headers. Not documented: whether ``inputTokens`` already contains the cache reads and
writes. They are added on top — if they are already included, the budget over-counts, which is the safe
direction.
"""

import json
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

REQUEST_ID_HEADER = "x-amzn-requestid"
ERROR_TYPE_HEADER = "x-amzn-errortype"


def _content(message: Message) -> list[dict[str, Any]]:
    blocks: list[dict[str, Any]] = []
    for part in message.parts:
        if isinstance(part, TextPart):
            if part.text:
                blocks.append({"text": part.text})
        elif isinstance(part, ToolCallPart):
            blocks.append(
                {
                    "toolUse": {
                        "toolUseId": part.call_id,
                        "name": part.tool_name,
                        "input": dict(part.arguments),
                    }
                }
            )
        elif isinstance(part, ToolResultPart):
            result: dict[str, Any] = {"toolUseId": part.call_id, "content": [{"text": part.content}]}
            if part.is_error:
                result["status"] = "error"
            blocks.append({"toolResult": result})
    return blocks


def encode_request(request: CompletionRequest) -> dict[str, Any]:
    messages = []
    for message in request.messages:
        content = _content(message)
        if content:
            messages.append(
                {"role": "assistant" if message.role == "assistant" else "user", "content": content}
            )
    config: dict[str, Any] = {"maxTokens": request.max_output_tokens}
    if request.temperature is not None:
        config["temperature"] = request.temperature
    body: dict[str, Any] = {"messages": messages, "inferenceConfig": config}
    if request.system:
        body["system"] = [{"text": request.system}]
    if request.tools:
        body["toolConfig"] = {
            "tools": [
                {
                    "toolSpec": {
                        "name": t.name,
                        "description": t.description,
                        "inputSchema": {"json": dict(t.input_schema)},
                    }
                }
                for t in request.tools
            ]
        }
    return body


_STOP: dict[str, StopReason] = {
    "end_turn": "end_turn",
    "stop_sequence": "end_turn",
    "tool_use": "tool_use",
    "max_tokens": "max_tokens",
    "model_context_window_exceeded": "max_tokens",
    "guardrail_intervened": "refused",
    "content_filtered": "refused",
}


def decode_response(
    body: bytes, *, provider: str, request_id: str | None, latency_ms: int
) -> CompletionResult:
    try:
        root = require(json.loads(body), dict, "body")
        reason = root.get("stopReason")
        if reason in {"malformed_model_output", "malformed_tool_use"}:
            raise Malformed(str(reason))
        message = require(require(root.get("output"), dict, "output").get("message"), dict, "message")
        parts: list[Part] = []
        for raw in require(message.get("content"), list, "content"):
            block = require(raw, dict, "block")
            if "text" in block:
                parts.append(TextPart(require(block["text"], str, "text")))
            elif "toolUse" in block:
                use = require(block["toolUse"], dict, "toolUse")
                parts.append(
                    arguments_part(
                        require(use.get("toolUseId"), str, "toolUseId"),
                        require(use.get("name"), str, "name"),
                        use.get("input"),
                    )
                )
        calls = [p for p in parts if isinstance(p, ToolCallPart)]
        stop = _STOP.get(str(reason), "end_turn")
        if stop == "tool_use" and not calls:
            raise Malformed("stopReason tool_use without toolUse")
        if calls and stop == "end_turn":
            stop = "tool_use"
        usage = require(root.get("usage"), dict, "usage")
        read = require(usage.get("cacheReadInputTokens", 0) or 0, int, "cacheReadInputTokens")
        write = require(usage.get("cacheWriteInputTokens", 0) or 0, int, "cacheWriteInputTokens")
        tokens = usage_of(
            input_tokens=require(usage.get("inputTokens"), int, "inputTokens") + read + write,
            output_tokens=require(usage.get("outputTokens"), int, "outputTokens"),
            cached_input_tokens=read,
        )
    except ValueError, Malformed:
        raise malformed(provider, request_id) from None
    if stop == "refused" or not parts:
        parts = [TextPart("")]
    return CompletionResult(
        message=Message(role="assistant", parts=tuple(parts)),
        stop_reason=stop,
        usage=tokens,
        provider_request_id=request_id,
        latency_ms=latency_ms,
    )


_BY_CODE: dict[str, LlmErrorKind] = {
    "UnrecognizedClientException": LlmErrorKind.AUTH,
    "InvalidSignatureException": LlmErrorKind.AUTH,
    "IncompleteSignature": LlmErrorKind.AUTH,
    "IncompleteSignatureException": LlmErrorKind.AUTH,
    "ExpiredTokenException": LlmErrorKind.AUTH,
    "MissingAuthenticationTokenException": LlmErrorKind.AUTH,
    "NotAuthorized": LlmErrorKind.AUTH,
    "AccessDeniedException": LlmErrorKind.PERMISSION,
    "ResourceNotFoundException": LlmErrorKind.PERMISSION,
    "ThrottlingException": LlmErrorKind.RATE_LIMITED,
    "ServiceQuotaExceededException": LlmErrorKind.QUOTA_EXHAUSTED,
    "ModelNotReadyException": LlmErrorKind.OVERLOADED,
    "ServiceUnavailableException": LlmErrorKind.OVERLOADED,
    "ModelTimeoutException": LlmErrorKind.TIMEOUT,
    "ModelErrorException": LlmErrorKind.UNAVAILABLE,
    "InternalServerException": LlmErrorKind.UNAVAILABLE,
    "RequestEntityTooLargeException": LlmErrorKind.CONTEXT_TOO_LONG,
    "ValidationException": LlmErrorKind.INVALID_REQUEST,
}

_BY_STATUS: dict[int, LlmErrorKind] = {
    401: LlmErrorKind.AUTH,
    403: LlmErrorKind.PERMISSION,
    404: LlmErrorKind.PERMISSION,
    408: LlmErrorKind.TIMEOUT,
    413: LlmErrorKind.CONTEXT_TOO_LONG,
    424: LlmErrorKind.UNAVAILABLE,
    429: LlmErrorKind.RATE_LIMITED,
    503: LlmErrorKind.OVERLOADED,
    529: LlmErrorKind.OVERLOADED,
}


def error_code(headers: Mapping[str, str], body: bytes) -> str | None:
    """The exception name as botocore reads it: x-amzn-errortype, else __type / code in the body."""
    lowered = {key.lower(): value for key, value in headers.items()}
    raw = lowered.get(ERROR_TYPE_HEADER)
    if not raw:
        data = json_object(body)
        raw = data.get("__type") or data.get("code")
    if not isinstance(raw, str) or not raw:
        return None
    return raw.split(":")[0].split("#")[-1]


def error_from_response(
    status: int, headers: Mapping[str, str], body: bytes, *, provider: str, request_id: str | None
) -> LlmError:
    code = error_code(headers, body)
    data = json_object(body)
    message = data.get("message") or data.get("Message") or ""
    if code in _BY_CODE:
        kind = _BY_CODE[code]
    elif status in _BY_STATUS:
        kind = _BY_STATUS[status]
    elif status >= 500:
        kind = LlmErrorKind.UNAVAILABLE
    else:
        kind = LlmErrorKind.INVALID_REQUEST
    if kind is LlmErrorKind.INVALID_REQUEST and isinstance(message, str) and CONTEXT_MESSAGE.search(message):
        kind = LlmErrorKind.CONTEXT_TOO_LONG
    return LlmError(
        kind,
        provider=provider,
        retry_after_ms=parse_retry_after(headers) if kind.retryable else None,
        provider_request_id=request_id,
        status_code=status,
        detail=code.lower() if code else None,
    )
