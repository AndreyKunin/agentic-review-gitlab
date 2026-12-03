"""Provider-neutral types of the LLM interface (design §4.2): valid messages, requests and results."""

import pytest

from ai_review.ports.llm import (
    CompletionRequest,
    CompletionResult,
    LlmError,
    LlmErrorKind,
    Message,
    TextPart,
    ToolCallPart,
    ToolResultPart,
    ToolSpec,
    Usage,
)

USER = Message(role="user", parts=(TextPart("hi"),))
CALL = ToolCallPart(call_id="c1", tool_name="read_file", arguments={"path": "a.py"})


def _request(**overrides: object) -> CompletionRequest:
    fields: dict[str, object] = {
        "model": "m",
        "system": "s",
        "messages": (USER,),
        "tools": (),
        "max_output_tokens": 100,
    }
    fields.update(overrides)
    return CompletionRequest(**fields)  # type: ignore[arg-type]


# ── messages ─────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("role", "part"),
    [
        ("user", TextPart("x")),
        ("assistant", TextPart("x")),
        ("assistant", CALL),
        ("tool", ToolResultPart(call_id="c1", content="x")),
    ],
)
def test_allowed_parts(role: str, part: object) -> None:
    assert Message(role=role, parts=(part,)).parts == (part,)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("role", "part"),
    [
        ("user", CALL),
        ("user", ToolResultPart(call_id="c1", content="x")),
        ("assistant", ToolResultPart(call_id="c1", content="x")),
        ("tool", TextPart("x")),
        ("tool", CALL),
    ],
)
def test_parts_a_role_cannot_have(role: str, part: object) -> None:
    with pytest.raises(ValueError, match="cannot contain"):
        Message(role=role, parts=(part,))  # type: ignore[arg-type]


def test_message_needs_a_part_and_a_known_role() -> None:
    with pytest.raises(ValueError, match="at least one part"):
        Message(role="user", parts=())
    with pytest.raises(ValueError, match="role"):
        Message(role="system", parts=(TextPart("x"),))  # type: ignore[arg-type]


def test_message_text_and_tool_calls() -> None:
    message = Message(role="assistant", parts=[TextPart("a"), CALL, TextPart("b")])  # type: ignore[arg-type]
    assert message.parts == (TextPart("a"), CALL, TextPart("b"))  # lists become tuples
    assert message.text == "a\n\nb"
    assert message.tool_calls == (CALL,)


def test_tool_call_validation() -> None:
    with pytest.raises(ValueError, match="call_id"):
        ToolCallPart(call_id="", tool_name="t", arguments={})
    with pytest.raises(ValueError, match="no arguments"):
        ToolCallPart(call_id="c", tool_name="t", arguments={"a": 1}, arguments_error="bad")
    assert (
        ToolCallPart(call_id="c", tool_name="t", arguments={}, arguments_error="bad").arguments_error == "bad"
    )
    with pytest.raises(ValueError, match="call_id"):
        ToolResultPart(call_id="", content="x")


@pytest.mark.parametrize("name", ["", "read file", "x" * 65, "read.file", "читать"])
def test_tool_names_follow_the_common_provider_rule(name: str) -> None:
    with pytest.raises(ValueError, match="tool name"):
        ToolSpec(name=name, description="d", input_schema={})


# ── requests ─────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("overrides", "fragment"),
    [
        ({"model": ""}, "model"),
        ({"messages": ()}, "at least one message"),
        ({"max_output_tokens": 0}, "max_output_tokens"),
        ({"timeout_ms": 0}, "timeout_ms"),
        ({"temperature": 2.5}, "temperature"),
        ({"temperature": -0.1}, "temperature"),
        (
            {"tools": (ToolSpec("t", "d", {}), ToolSpec("t", "e", {}))},
            "unique",
        ),
    ],
)
def test_invalid_requests(overrides: dict[str, object], fragment: str) -> None:
    with pytest.raises(ValueError, match=fragment):
        _request(**overrides)


def test_request_defaults() -> None:
    request = _request(messages=[USER])
    assert request.messages == (USER,)
    assert request.timeout_ms == 120_000  # design §1.4
    assert request.temperature is None


# ── results ──────────────────────────────────────────────────────────────────


def test_usage_rules() -> None:
    assert Usage(10, 5, 4).cached_input_tokens == 4
    with pytest.raises(ValueError, match="negative"):
        Usage(-1, 0)
    with pytest.raises(ValueError, match="part of the input"):
        Usage(input_tokens=5, output_tokens=0, cached_input_tokens=6)


def test_result_rules() -> None:
    with pytest.raises(ValueError, match="assistant"):
        CompletionResult(
            message=USER, stop_reason="end_turn", usage=Usage(1, 1), provider_request_id=None, latency_ms=1
        )
    with pytest.raises(ValueError, match="tool call"):
        CompletionResult(
            message=Message(role="assistant", parts=(TextPart("x"),)),
            stop_reason="tool_use",
            usage=Usage(1, 1),
            provider_request_id=None,
            latency_ms=1,
        )


def test_latency_is_not_part_of_equality() -> None:
    message = Message(role="assistant", parts=(TextPart("x"),))
    a = CompletionResult(
        message=message, stop_reason="end_turn", usage=Usage(1, 1), provider_request_id="r", latency_ms=5
    )
    b = CompletionResult(
        message=message, stop_reason="end_turn", usage=Usage(1, 1), provider_request_id="r", latency_ms=9
    )
    assert a == b


# ── errors ───────────────────────────────────────────────────────────────────


def test_error_kinds_and_retry_rules() -> None:
    # design §4.2, plus malformed_response (decision Q31)
    retryable = {kind.value for kind in LlmErrorKind if kind.retryable}
    assert retryable == {"rate_limited", "overloaded", "timeout", "unavailable", "malformed_response"}
    assert {kind.value for kind in LlmErrorKind} - retryable == {
        "auth",
        "permission",
        "quota_exhausted",
        "context_too_long",
        "invalid_request",
    }


def test_error_text_keeps_only_short_codes() -> None:
    error = LlmError(
        LlmErrorKind.QUOTA_EXHAUSTED, provider="openai", status_code=429, detail="insufficient_quota"
    )
    assert str(error) == "openai: quota_exhausted (HTTP 429) [insufficient_quota]"
    assert error.retryable is False
    chatty = LlmError(
        LlmErrorKind.INVALID_REQUEST, provider="p", detail="Your prompt 'secret code here' is invalid"
    )
    assert chatty.detail is None
    assert "secret code" not in str(chatty)
