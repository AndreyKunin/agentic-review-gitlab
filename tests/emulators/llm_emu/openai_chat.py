"""OpenAI Chat Completions protocol of llm-emu (the openai_compatible adapter)."""

import json
from collections.abc import Mapping
from typing import Any

from starlette.responses import JSONResponse, Response

from tests.emulators.llm_emu.engine import EmuRequest, Fault, Reply, token_count
from tests.emulators.llm_emu.protocol import Protocol, call_id, calls_of, output_characters, text_of

NAME = "openai_chat"


def parse(body: Any, index: int, params: Mapping[str, str]) -> EmuRequest:
    messages = [
        m for m in (body.get("messages", []) if isinstance(body, dict) else []) if isinstance(m, dict)
    ]
    system = "\n".join(text_of(m.get("content")) for m in messages if m.get("role") == "system")
    last = next(
        (text_of(m.get("content")) for m in reversed(messages) if m.get("role") in {"user", "tool"}), ""
    )
    tools = body.get("tools", []) if isinstance(body, dict) else []
    names = tuple(t.get("function", {}).get("name", "") for t in tools if isinstance(t, dict))
    characters = sum(len(text_of(m.get("content"))) for m in messages) + (
        len(json.dumps(tools)) if tools else 0
    )
    return EmuRequest(
        protocol=NAME,
        index=index,
        system=system,
        last_message=last,
        tool_names=names,
        body=body,
        input_characters=characters,
    )


def openai_error(
    status: int, code: str, message: str, headers: Mapping[str, str] | None = None
) -> JSONResponse:
    return JSONResponse(
        {"error": {"message": message, "type": code, "code": code}},
        status_code=status,
        headers=dict(headers or {}),
    )


ERRORS: dict[str, tuple[int, str, str]] = {
    "quota_exhausted": (429, "insufficient_quota", "You exceeded your current quota."),
    "auth": (401, "invalid_api_key", "Incorrect API key provided."),
    "permission": (403, "model_not_found", "The model does not exist or you do not have access to it."),
    "server_error": (500, "server_error", "The server had an error while processing your request."),
    "overloaded": (503, "overloaded", "The engine is currently overloaded."),
    "context_too_long": (
        400,
        "context_length_exceeded",
        "This model's maximum context length is 32768 tokens.",
    ),
    "invalid_request": (400, "invalid_request_error", "Invalid request."),
}


def error(kind: str, fault: Fault) -> Response:
    """The OpenAI error body, shared with the Responses protocol."""
    if kind == "rate_limited":
        retry = fault.retry_after_s if fault.retry_after_s is not None else 1
        return openai_error(429, "rate_limit_exceeded", "Rate limit reached.", {"retry-after": f"{retry:g}"})
    status, code, message = ERRORS[kind]
    return openai_error(status, code, message)


def render(reply: Reply, request: EmuRequest, broken: bool) -> Response:
    calls = [
        (name, args if isinstance(args, str) else json.dumps(args))
        for name, args in calls_of(reply, request, broken)
    ]
    tool_calls = [
        {"id": call_id(request, n), "type": "function", "function": {"name": name, "arguments": args}}
        for n, (name, args) in enumerate(calls, start=1)
    ]
    message: dict[str, Any] = {"role": "assistant", "content": reply.text}
    if tool_calls:
        message["tool_calls"] = tool_calls
    finish = reply.finish or ("tool_calls" if tool_calls else "stop")
    prompt, completion = token_count(request.input_characters), token_count(output_characters(reply, calls))
    body = {
        "id": f"chatcmpl-emu-{request.index}",
        "object": "chat.completion",
        "model": request.body.get("model", "") if isinstance(request.body, dict) else "",
        "choices": [{"index": 0, "message": message, "finish_reason": finish}],
        "usage": {
            "prompt_tokens": prompt,
            "completion_tokens": completion,
            "total_tokens": prompt + completion,
        },
    }
    return JSONResponse(body, headers={"x-request-id": f"emu-req-{request.index}"})


PROTOCOL = Protocol(name=NAME, paths=("/v1/chat/completions",), parse=parse, render=render, error=error)
