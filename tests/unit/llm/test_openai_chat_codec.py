"""Details of the Chat Completions codec that the contract cases do not reach."""

import json

import pytest

from ai_review.adapters.llm.codecs.openai_chat import (
    decode_response,
    encode_request,
    error_from_response,
    parse_retry_after,
)
from ai_review.ports.llm import (
    CompletionRequest,
    LlmError,
    LlmErrorKind,
    Message,
    TextPart,
    ToolCallPart,
)

USER = Message(role="user", parts=(TextPart("a"), TextPart("b")))


def _request(**overrides: object) -> CompletionRequest:
    fields: dict[str, object] = {
        "model": "m",
        "system": "",
        "messages": (USER,),
        "tools": (),
        "max_output_tokens": 10,
    }
    fields.update(overrides)
    return CompletionRequest(**fields)  # type: ignore[arg-type]


# ── encoding ─────────────────────────────────────────────────────────────────


def test_minimal_body_omits_optional_fields() -> None:
    assert encode_request(_request()) == {
        "model": "m",
        "messages": [{"role": "user", "content": "a\n\nb"}],
        "max_tokens": 10,
    }


def test_assistant_message_with_only_tool_calls_has_null_content() -> None:
    call = ToolCallPart(call_id="c", tool_name="t", arguments={"ä": "ü"})
    body = encode_request(_request(messages=(USER, Message(role="assistant", parts=(call,)))))
    assert body["messages"][1] == {
        "role": "assistant",
        "content": None,
        "tool_calls": [{"id": "c", "type": "function", "function": {"name": "t", "arguments": '{"ä":"ü"}'}}],
    }


def test_a_call_whose_arguments_were_invalid_is_sent_back_as_an_empty_object() -> None:
    call = ToolCallPart(
        call_id="c", tool_name="t", arguments={}, arguments_error="arguments are not a JSON object"
    )
    body = encode_request(_request(messages=(USER, Message(role="assistant", parts=(call,)))))
    assert body["messages"][1]["tool_calls"][0]["function"]["arguments"] == "{}"


# ── decoding edge cases ──────────────────────────────────────────────────────


def _decode(payload: object) -> object:
    return decode_response(json.dumps(payload).encode(), provider="p", request_id=None, latency_ms=0)


def _choice(message: dict[str, object], finish: object = "stop") -> dict[str, object]:
    return {
        "id": "body-id",
        "choices": [{"message": message, "finish_reason": finish}],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1},
    }


def test_request_id_falls_back_to_the_body_id() -> None:
    result = _decode(_choice({"content": "x"}))
    assert result.provider_request_id == "body-id"  # type: ignore[attr-defined]


def test_arguments_as_object_and_empty_string_are_accepted() -> None:
    calls = [
        {"id": "a", "function": {"name": "t", "arguments": {"k": 1}}},
        {"id": "b", "function": {"name": "t", "arguments": ""}},
    ]
    result = _decode(_choice({"content": None, "tool_calls": calls}, "tool_calls"))
    assert [c.arguments for c in result.message.tool_calls] == [{"k": 1}, {}]  # type: ignore[attr-defined]


def test_arguments_that_are_json_but_not_an_object() -> None:
    calls = [{"id": "a", "function": {"name": "t", "arguments": "[1, 2]"}}]
    (call,) = _decode(_choice({"content": None, "tool_calls": calls}, "tool_calls")).message.tool_calls  # type: ignore[attr-defined]
    assert call.arguments_error == "arguments are not a JSON object"


def test_tool_calls_with_finish_stop_still_mean_tool_use() -> None:
    calls = [{"id": "a", "function": {"name": "t", "arguments": "{}"}}]
    assert _decode(_choice({"content": None, "tool_calls": calls}, "stop")).stop_reason == "tool_use"  # type: ignore[attr-defined]


def test_unknown_finish_reason_is_an_ordinary_end() -> None:
    assert _decode(_choice({"content": "x"}, None)).stop_reason == "end_turn"  # type: ignore[attr-defined]


@pytest.mark.parametrize(
    "payload",
    [
        [],
        {"choices": []},
        {"choices": "x", "usage": {}},
        {"choices": [{"message": "x"}], "usage": {"prompt_tokens": 1, "completion_tokens": 1}},
        _choice({"content": 5}),
        _choice({"content": None}, "tool_calls"),  # tool_calls finish without calls
        _choice({"content": None, "tool_calls": [{"id": "", "function": {"name": "t"}}]}),
        _choice({"content": None, "tool_calls": [{"id": "a", "function": {"name": "t", "arguments": 5}}]}),
        _choice({"content": None, "tool_calls": "x"}),
        {**_choice({"content": "x"}), "usage": {"prompt_tokens": "1", "completion_tokens": 1}},
        {**_choice({"content": "x"}), "usage": {"prompt_tokens": True, "completion_tokens": 1}},
        {**_choice({"content": "x"}), "usage": {"prompt_tokens": 1, "completion_tokens": -1}},
        {
            **_choice({"content": "x"}),
            "usage": {
                "prompt_tokens": 1,
                "completion_tokens": 1,
                "prompt_tokens_details": {"cached_tokens": 5},
            },
        },
    ],
)
def test_malformed_responses(payload: object) -> None:
    with pytest.raises(LlmError) as caught:
        _decode(payload)
    assert caught.value.kind is LlmErrorKind.MALFORMED_RESPONSE


# ── error mapping ────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("status", "body", "kind"),
    [
        (401, {}, LlmErrorKind.AUTH),
        (403, {}, LlmErrorKind.PERMISSION),
        (404, {}, LlmErrorKind.PERMISSION),
        (408, {}, LlmErrorKind.TIMEOUT),
        (413, {}, LlmErrorKind.CONTEXT_TOO_LONG),
        (429, {"error": {"code": "insufficient_quota"}}, LlmErrorKind.QUOTA_EXHAUSTED),
        (429, {"error": {"type": "insufficient_quota"}}, LlmErrorKind.QUOTA_EXHAUSTED),
        (429, {"error": "Too many requests"}, LlmErrorKind.RATE_LIMITED),
        (400, {"error": {"code": "context_length_exceeded"}}, LlmErrorKind.CONTEXT_TOO_LONG),
        (
            400,
            {"error": {"message": "Prompt is too long for the context window"}},
            LlmErrorKind.CONTEXT_TOO_LONG,
        ),
        (422, {"detail": "bad"}, LlmErrorKind.INVALID_REQUEST),
        (409, {}, LlmErrorKind.INVALID_REQUEST),
        (418, {}, LlmErrorKind.INVALID_REQUEST),
        (500, {}, LlmErrorKind.UNAVAILABLE),
        (504, {}, LlmErrorKind.UNAVAILABLE),
        (503, {}, LlmErrorKind.OVERLOADED),
        (529, {}, LlmErrorKind.OVERLOADED),
    ],
)
def test_every_status_maps_to_a_kind(status: int, body: object, kind: LlmErrorKind) -> None:
    error = error_from_response(status, {}, json.dumps(body).encode(), provider="p", request_id="r")
    assert error.kind is kind
    assert (error.status_code, error.provider_request_id) == (status, "r")


def test_non_json_error_body() -> None:
    assert (
        error_from_response(500, {}, b"<html>oops</html>", provider="p", request_id=None).kind
        is LlmErrorKind.UNAVAILABLE
    )


def test_retry_after_is_kept_only_for_retryable_errors() -> None:
    headers = {"Retry-After": "3"}
    assert error_from_response(429, headers, b"{}", provider="p", request_id=None).retry_after_ms == 3000
    assert error_from_response(401, headers, b"{}", provider="p", request_id=None).retry_after_ms is None


@pytest.mark.parametrize(
    ("headers", "expected"),
    [
        ({"retry-after": "2"}, 2000),
        ({"Retry-After": "0.5"}, 500),
        ({"retry-after-ms": "750", "retry-after": "9"}, 750),  # the more precise header wins
        ({"retry-after": "Wed, 21 Oct 2026 07:28:00 GMT"}, None),  # HTTP dates are not used
        ({"retry-after": "-1"}, None),
        ({}, None),
        ({"retry-after-ms": "soon", "retry-after": "4"}, 4000),
    ],
)
def test_parse_retry_after(headers: dict[str, str], expected: int | None) -> None:
    assert parse_retry_after(headers) == expected


def test_assistant_message_with_only_text() -> None:
    body = encode_request(_request(messages=(USER, Message(role="assistant", parts=(TextPart("done"),)))))
    assert body["messages"][1] == {"role": "assistant", "content": "done"}


def test_error_body_that_is_json_but_not_an_object() -> None:
    error = error_from_response(400, {}, b'["context length"]', provider="p", request_id=None)
    assert error.kind is LlmErrorKind.INVALID_REQUEST
