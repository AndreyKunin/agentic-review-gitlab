"""Anthropic Messages protocol of llm-emu (the anthropic adapter, and Claude on Vertex via rawPredict)."""

import json
from collections.abc import Mapping
from typing import Any

from starlette.responses import JSONResponse, Response

from tests.emulators.llm_emu.engine import EmuRequest, Fault, Reply, token_count
from tests.emulators.llm_emu.protocol import Protocol, call_id, calls_of, output_characters, text_of

NAME = "anthropic"


def _block_text(block: Any) -> str:
    if not isinstance(block, dict):
        return ""
    if block.get("type") == "tool_result":
        return text_of(block.get("content"))
    return block.get("text", "") if isinstance(block.get("text"), str) else ""


def _message_text(message: dict[str, Any]) -> str:
    content = message.get("content")
    return content if isinstance(content, str) else "".join(_block_text(b) for b in content or [])


def parse(body: Any, index: int, params: Mapping[str, str]) -> EmuRequest:
    root = body if isinstance(body, dict) else {}
    system = text_of(root.get("system", ""))
    messages = [m for m in root.get("messages", []) if isinstance(m, dict)]
    last = next((_message_text(m) for m in reversed(messages) if m.get("role") == "user"), "")
    tools = root.get("tools", [])
    names = tuple(t.get("name", "") for t in tools if isinstance(t, dict))
    characters = (
        len(system) + sum(len(_message_text(m)) for m in messages) + (len(json.dumps(tools)) if tools else 0)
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


_STOP = {"length": "max_tokens", "content_filter": "refusal", "stop": "end_turn"}


def render(reply: Reply, request: EmuRequest, broken: bool) -> Response:
    calls = calls_of(reply, request, broken)
    content: list[dict[str, Any]] = []
    if reply.text is not None and reply.finish != "content_filter":
        content.append({"type": "text", "text": reply.text})
    content.extend(
        {"type": "tool_use", "id": call_id(request, n), "name": name, "input": args}
        for n, (name, args) in enumerate(calls, start=1)
    )
    stop = _STOP[reply.finish] if reply.finish else ("tool_use" if calls else "end_turn")
    body = {
        "id": f"msg_emu_{request.index}",
        "type": "message",
        "role": "assistant",
        "content": content,
        "stop_reason": stop,
        "usage": {
            "input_tokens": token_count(request.input_characters),
            "output_tokens": token_count(output_characters(reply, calls)),
            "cache_read_input_tokens": 0,
            "cache_creation_input_tokens": 0,
        },
    }
    return JSONResponse(body, headers={"request-id": f"emu-req-{request.index}"})


_ERRORS: dict[str, tuple[int, str, str]] = {
    "quota_exhausted": (402, "billing_error", "Your credit balance is too low."),
    "auth": (401, "authentication_error", "invalid x-api-key"),
    "permission": (403, "permission_error", "Your API key does not have permission to use this resource."),
    "server_error": (500, "api_error", "Internal server error"),
    "overloaded": (529, "overloaded_error", "Overloaded"),
    "context_too_long": (400, "invalid_request_error", "prompt is too long: 250000 tokens > 200000 maximum"),
    "invalid_request": (400, "invalid_request_error", "messages: field required"),
    "rate_limited": (429, "rate_limit_error", "Number of requests has exceeded your rate limit."),
}


def error(kind: str, fault: Fault) -> Response:
    status, error_type, message = _ERRORS[kind]
    headers = {}
    if kind == "rate_limited":
        headers["retry-after"] = f"{fault.retry_after_s if fault.retry_after_s is not None else 1:g}"
    body = {"type": "error", "error": {"type": error_type, "message": message}, "request_id": "req_emu"}
    return JSONResponse(body, status_code=status, headers=headers)


PROTOCOL = Protocol(
    name=NAME,
    paths=(
        "/v1/messages",
        "/v1/projects/{project}/locations/{location}/publishers/anthropic/models/{model}:rawPredict",
    ),
    parse=parse,
    render=render,
    error=error,
)
