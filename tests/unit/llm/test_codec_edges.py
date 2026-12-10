"""Edge cases of the Anthropic, Responses, Gemini and Bedrock codecs that the contract cases do not reach."""

import json
from typing import Any

import pytest

from ai_review.adapters.llm.codecs import anthropic_messages, bedrock_converse, gemini, openai_responses
from ai_review.ports.llm import (
    CacheHint,
    CompletionRequest,
    LlmError,
    LlmErrorKind,
    Message,
    TextPart,
    ToolCallPart,
    ToolResultPart,
    ToolSpec,
)

USER = Message(role="user", parts=(TextPart("x"),))
TOOL = ToolSpec(name="t", description="d", input_schema={"type": "object"})


def _request(*messages: Message, **fields: Any) -> CompletionRequest:
    values: dict[str, Any] = {
        "model": "m",
        "system": "",
        "messages": messages or (USER,),
        "tools": (),
        "max_output_tokens": 10,
    }
    values.update(fields)
    return CompletionRequest(**values)


def _bytes(payload: object) -> bytes:
    return json.dumps(payload).encode()


# ── Anthropic ────────────────────────────────────────────────────────────────


def test_anthropic_minimal_body() -> None:
    assert anthropic_messages.encode_request(_request()) == {
        "max_tokens": 10,
        "model": "m",
        "messages": [{"role": "user", "content": [{"type": "text", "text": "x"}]}],
    }


def test_anthropic_prefix_cache_marks_system_and_last_tool() -> None:
    body = anthropic_messages.encode_request(
        _request(system="s", tools=(TOOL, ToolSpec("u", "d", {})), cache_hint=CacheHint.PREFIX)
    )
    assert body["system"] == [{"type": "text", "text": "s", "cache_control": {"type": "ephemeral"}}]
    assert "cache_control" not in body["tools"][0]
    assert body["tools"][1]["cache_control"] == {"type": "ephemeral"}


def test_anthropic_prefix_cache_marks_the_first_message_too() -> None:
    """The first message is the large, stable part of a step (the review sends ~70k tokens on every turn):
    it must end with a cache mark, or each turn pays for it in full (found on MR !5, 2026-12-09)."""
    first = Message(role="user", parts=(TextPart("the diff"), TextPart("submit now")))
    reply = Message(role="assistant", parts=(TextPart("ok"),))
    later = Message(role="user", parts=(TextPart("more"),))
    body = anthropic_messages.encode_request(_request(first, reply, later, cache_hint=CacheHint.PREFIX))
    blocks = body["messages"][0]["content"]
    assert "cache_control" not in blocks[0]
    assert blocks[1]["cache_control"] == {"type": "ephemeral"}  # the end of the first message
    assert "cache_control" not in json.dumps(body["messages"][1:])
    plain = anthropic_messages.encode_request(_request(first, reply, later))
    assert "cache_control" not in json.dumps(plain)  # no hint, no mark


def test_anthropic_skips_empty_text_and_empty_turns() -> None:
    refused = Message(role="assistant", parts=(TextPart(""),))
    body = anthropic_messages.encode_request(_request(USER, refused, USER))
    assert [m["role"] for m in body["messages"]] == [
        "user",
        "user",
    ]  # consecutive user turns are merged by the API


def _anthropic(content: list[Any], stop: str = "end_turn", **extra: Any) -> bytes:
    body = {
        "id": "msg_1",
        "content": content,
        "stop_reason": stop,
        "usage": {"input_tokens": 1, "output_tokens": 1},
    }
    body.update(extra)
    return _bytes(body)


def test_anthropic_decoding_details() -> None:
    decode = anthropic_messages.decode_response
    result = decode(
        _anthropic([{"type": "thinking", "thinking": "…"}]), provider="p", request_id=None, latency_ms=0
    )
    assert (result.message.text, result.provider_request_id) == (
        "",
        "msg_1",
    )  # thinking skipped, id from body
    calls = decode(
        _anthropic([{"type": "tool_use", "id": "a", "name": "t", "input": {}}], "end_turn"),
        provider="p",
        request_id=None,
        latency_ms=0,
    )
    assert calls.stop_reason == "tool_use"
    for stop, expected in [
        ("stop_sequence", "end_turn"),
        ("pause_turn", "end_turn"),
        ("model_context_window_exceeded", "max_tokens"),
        ("something_new", "end_turn"),
    ]:
        assert (
            decode(
                _anthropic([{"type": "text", "text": "x"}], stop), provider="p", request_id=None, latency_ms=0
            ).stop_reason
            == expected
        )


@pytest.mark.parametrize(
    "payload",
    [_anthropic([], "tool_use"), _bytes({"content": "x"}), _anthropic([{"type": "text", "text": 1}])],
)
def test_anthropic_malformed(payload: bytes) -> None:
    with pytest.raises(LlmError) as caught:
        anthropic_messages.decode_response(payload, provider="p", request_id=None, latency_ms=0)
    assert caught.value.kind is LlmErrorKind.MALFORMED_RESPONSE


@pytest.mark.parametrize(
    ("status", "body", "kind"),
    [
        (409, b"not json", LlmErrorKind.INVALID_REQUEST),
        (502, b"", LlmErrorKind.UNAVAILABLE),
        (504, b"{}", LlmErrorKind.TIMEOUT),
        (408, b"{}", LlmErrorKind.TIMEOUT),
        (413, b"{}", LlmErrorKind.CONTEXT_TOO_LONG),
        (
            400,
            _bytes({"error": {"type": "invalid_request_error", "message": "x"}}),
            LlmErrorKind.INVALID_REQUEST,
        ),
    ],
)
def test_anthropic_status_fallbacks(status: int, body: bytes, kind: LlmErrorKind) -> None:
    assert (
        anthropic_messages.error_from_response(status, {}, body, provider="p", request_id=None).kind is kind
    )


# ── OpenAI Responses ─────────────────────────────────────────────────────────


def test_responses_minimal_body_and_output_floor() -> None:
    body = openai_responses.encode_request(_request(max_output_tokens=5))
    assert body == {
        "model": "m",
        "input": [{"role": "user", "content": "x"}],
        "max_output_tokens": 16,
        "store": False,
    }


def _responses(output: list[Any], status: str = "completed", **extra: Any) -> bytes:
    return _bytes(
        {
            "id": "resp_1",
            "status": status,
            "output": output,
            "usage": {"input_tokens": 5, "output_tokens": 1},
            **extra,
        }
    )


def test_responses_decoding_details() -> None:
    decode = openai_responses.decode_response
    text = {
        "type": "message",
        "content": [{"type": "output_text", "text": "a"}, {"type": "output_text", "text": "b"}],
    }
    result = decode(
        _responses([{"type": "reasoning", "summary": []}, text]), provider="p", request_id=None, latency_ms=0
    )
    assert (result.message.parts, result.provider_request_id) == ((TextPart("ab"),), "resp_1")
    filtered = decode(
        _responses([], "incomplete", incomplete_details={"reason": "content_filter"}),
        provider="p",
        request_id=None,
        latency_ms=0,
    )
    assert filtered.stop_reason == "refused"
    empty = decode(_responses([]), provider="p", request_id=None, latency_ms=0)
    assert empty.message.parts == (TextPart(""),)


def test_responses_failed_status_is_a_retryable_error_with_its_code() -> None:
    with pytest.raises(LlmError) as caught:
        openai_responses.decode_response(
            _responses([], "failed", error={"code": "server_error", "message": "…"}),
            provider="p",
            request_id="r",
            latency_ms=0,
        )
    assert (caught.value.kind, caught.value.detail, caught.value.retryable) == (
        LlmErrorKind.UNAVAILABLE,
        "server_error",
        True,
    )


@pytest.mark.parametrize(
    "payload",
    [
        _responses([], "in_progress"),
        _responses([{"type": "message", "content": [{"type": "output_text", "text": 1}]}]),
        _responses([{"type": "function_call", "call_id": "c", "name": "t", "arguments": 5}]),
        _responses([], "incomplete", incomplete_details="x"),
    ],
)
def test_responses_malformed(payload: bytes) -> None:
    with pytest.raises(LlmError) as caught:
        openai_responses.decode_response(payload, provider="p", request_id=None, latency_ms=0)
    assert caught.value.kind is LlmErrorKind.MALFORMED_RESPONSE


# ── Gemini ───────────────────────────────────────────────────────────────────


def test_gemini_minimal_body() -> None:
    assert gemini.encode_request(_request(), with_ids=False, provider="p") == {
        "contents": [{"role": "user", "parts": [{"text": "x"}]}],
        "generationConfig": {"maxOutputTokens": 10},
    }


def test_gemini_sends_the_thought_signature_back_with_its_call() -> None:
    call = ToolCallPart(
        call_id="call_1", tool_name="t", arguments={}, provider_metadata={"thoughtSignature": "sig"}
    )
    body = gemini.encode_request(
        _request(USER, Message(role="assistant", parts=(call,))), with_ids=False, provider="p"
    )
    assert body["contents"][1]["parts"] == [
        {"functionCall": {"name": "t", "args": {}}, "thoughtSignature": "sig"}
    ]


def test_gemini_keeps_the_thought_signature_from_a_response() -> None:
    payload = {
        "candidates": [
            {
                "content": {
                    "parts": [{"functionCall": {"name": "t", "args": {}}, "thoughtSignature": "sig"}]
                },
                "finishReason": "STOP",
            }
        ],
        "usageMetadata": {"promptTokenCount": 1, "candidatesTokenCount": 1},
    }
    (call,) = gemini.decode_response(
        _bytes(payload), provider="p", request_id=None, latency_ms=0
    ).message.tool_calls
    assert call.provider_metadata == {"thoughtSignature": "sig"}


def test_gemini_result_without_its_call_cannot_be_sent() -> None:
    orphan = Message(role="tool", parts=(ToolResultPart(call_id="nope", content="x"),))
    with pytest.raises(LlmError) as caught:
        gemini.encode_request(_request(USER, orphan), with_ids=False, provider="p")
    assert caught.value.kind is LlmErrorKind.INVALID_REQUEST


def _gemini(parts: list[Any], finish: str = "STOP", **usage: int) -> bytes:
    tokens = {"promptTokenCount": 10, **usage}
    return _bytes(
        {"candidates": [{"content": {"parts": parts}, "finishReason": finish}], "usageMetadata": tokens}
    )


def test_gemini_decoding_details() -> None:
    decode = gemini.decode_response
    result = decode(
        _gemini(
            [{"text": "plan", "thought": True}, {"text": "a"}, {"text": "b"}],
            thoughtsTokenCount=7,
            candidatesTokenCount=2,
        ),
        provider="p",
        request_id=None,
        latency_ms=0,
    )
    assert result.message.parts == (TextPart("ab"),)  # thought skipped, texts joined
    assert result.usage.output_tokens == 9  # thinking tokens count as output
    blocked = _bytes({"promptFeedback": {"blockReason": "SAFETY"}, "usageMetadata": {"promptTokenCount": 3}})
    assert decode(blocked, provider="p", request_id=None, latency_ms=0).stop_reason == "refused"
    assert (
        decode(_gemini([], "CONTINUATION"), provider="p", request_id=None, latency_ms=0).stop_reason
        == "max_tokens"
    )
    assert decode(_gemini([]), provider="p", request_id=None, latency_ms=0).message.parts == (TextPart(""),)


@pytest.mark.parametrize(
    "payload",
    [
        _gemini([], "MALFORMED_FUNCTION_CALL"),
        _gemini([], "MISSING_THOUGHT_SIGNATURE"),
        _bytes({"candidates": [], "usageMetadata": {"promptTokenCount": 1}}),
        _gemini([{"functionCall": "x"}]),
    ],
)
def test_gemini_malformed(payload: bytes) -> None:
    with pytest.raises(LlmError) as caught:
        gemini.decode_response(payload, provider="p", request_id=None, latency_ms=0)
    assert caught.value.kind is LlmErrorKind.MALFORMED_RESPONSE


@pytest.mark.parametrize(
    ("status", "kind"),
    [
        (401, LlmErrorKind.AUTH),
        (404, LlmErrorKind.PERMISSION),
        (504, LlmErrorKind.TIMEOUT),
        (502, LlmErrorKind.UNAVAILABLE),
        (409, LlmErrorKind.INVALID_REQUEST),
        (413, LlmErrorKind.CONTEXT_TOO_LONG),
    ],
)
def test_gemini_status_fallbacks(status: int, kind: LlmErrorKind) -> None:
    assert gemini.error_from_response(status, {}, b"", provider="p", request_id=None).kind is kind


def test_gemini_retry_after_header_when_no_retry_info() -> None:
    error = gemini.error_from_response(503, {"retry-after": "4"}, b"{}", provider="p", request_id=None)
    assert error.retry_after_ms == 4000


# ── Bedrock ──────────────────────────────────────────────────────────────────


def test_bedrock_minimal_body() -> None:
    assert bedrock_converse.encode_request(_request()) == {
        "messages": [{"role": "user", "content": [{"text": "x"}]}],
        "inferenceConfig": {"maxTokens": 10},
    }


def _bedrock(content: list[Any], stop: str = "end_turn") -> bytes:
    return _bytes(
        {
            "output": {"message": {"content": content}},
            "stopReason": stop,
            "usage": {"inputTokens": 1, "outputTokens": 1},
        }
    )


def test_bedrock_decoding_details() -> None:
    decode = bedrock_converse.decode_response
    calls = decode(
        _bedrock([{"toolUse": {"toolUseId": "a", "name": "t", "input": {}}}]),
        provider="p",
        request_id=None,
        latency_ms=0,
    )
    assert calls.stop_reason == "tool_use"
    assert (
        decode(_bedrock([], "guardrail_intervened"), provider="p", request_id=None, latency_ms=0).stop_reason
        == "refused"
    )
    assert (
        decode(
            _bedrock([{"text": "x"}], "model_context_window_exceeded"),
            provider="p",
            request_id=None,
            latency_ms=0,
        ).stop_reason
        == "max_tokens"
    )


@pytest.mark.parametrize(
    "payload", [_bedrock([], "malformed_tool_use"), _bedrock([], "tool_use"), _bytes({"output": "x"})]
)
def test_bedrock_malformed(payload: bytes) -> None:
    with pytest.raises(LlmError) as caught:
        bedrock_converse.decode_response(payload, provider="p", request_id=None, latency_ms=0)
    assert caught.value.kind is LlmErrorKind.MALFORMED_RESPONSE


@pytest.mark.parametrize(
    ("headers", "body", "code"),
    [
        ({"x-amzn-ErrorType": "ThrottlingException:http://x/"}, b"{}", "ThrottlingException"),
        ({}, _bytes({"__type": "com.amazon.coral.validate#ValidationException"}), "ValidationException"),
        ({}, _bytes({"code": "AccessDeniedException"}), "AccessDeniedException"),
        ({}, b"not json", None),
    ],
)
def test_bedrock_error_code_like_botocore(headers: dict[str, str], body: bytes, code: str | None) -> None:
    assert bedrock_converse.error_code(headers, body) == code


@pytest.mark.parametrize(
    ("status", "kind"),
    [
        (401, LlmErrorKind.AUTH),
        (408, LlmErrorKind.TIMEOUT),
        (424, LlmErrorKind.UNAVAILABLE),
        (529, LlmErrorKind.OVERLOADED),
        (502, LlmErrorKind.UNAVAILABLE),
        (418, LlmErrorKind.INVALID_REQUEST),
    ],
)
def test_bedrock_status_fallbacks(status: int, kind: LlmErrorKind) -> None:
    assert bedrock_converse.error_from_response(status, {}, b"", provider="p", request_id=None).kind is kind


def test_bedrock_model_not_ready_is_retryable() -> None:
    error = bedrock_converse.error_from_response(
        429, {"x-amzn-errortype": "ModelNotReadyException"}, b"{}", provider="p", request_id=None
    )
    assert (error.kind, error.retryable) == (LlmErrorKind.OVERLOADED, True)
