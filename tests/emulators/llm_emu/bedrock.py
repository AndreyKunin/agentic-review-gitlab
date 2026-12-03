"""Bedrock Converse protocol of llm-emu (the bedrock adapter). Any request signature is accepted."""

import json
from collections.abc import Mapping
from typing import Any

from starlette.responses import JSONResponse, Response

from tests.emulators.llm_emu.engine import EmuRequest, Fault, Reply, token_count
from tests.emulators.llm_emu.protocol import Protocol, call_id, calls_of, output_characters

NAME = "bedrock"


def _block_text(block: Any) -> str:
    if not isinstance(block, dict):
        return ""
    text = block.get("text")
    if isinstance(text, str):
        return text
    result = block.get("toolResult")
    if isinstance(result, dict):
        return "".join(c.get("text", "") for c in result.get("content", []) if isinstance(c, dict))
    return ""


def _message_text(message: dict[str, Any]) -> str:
    return "".join(_block_text(b) for b in message.get("content", []))


def parse(body: Any, index: int, params: Mapping[str, str]) -> EmuRequest:
    root = body if isinstance(body, dict) else {}
    system = "".join(_block_text(b) for b in root.get("system", []))
    messages = [m for m in root.get("messages", []) if isinstance(m, dict)]
    last = next((_message_text(m) for m in reversed(messages) if m.get("role") == "user"), "")
    tools = (root.get("toolConfig") or {}).get("tools", [])
    names = tuple(t.get("toolSpec", {}).get("name", "") for t in tools if isinstance(t, dict))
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


_STOP = {"length": "max_tokens", "content_filter": "content_filtered", "stop": "end_turn"}


def render(reply: Reply, request: EmuRequest, broken: bool) -> Response:
    calls = calls_of(reply, request, broken)
    content: list[dict[str, Any]] = []
    if reply.text is not None and reply.finish != "content_filter":
        content.append({"text": reply.text})
    content.extend(
        {"toolUse": {"toolUseId": call_id(request, n), "name": name, "input": args}}
        for n, (name, args) in enumerate(calls, start=1)
    )
    stop = _STOP[reply.finish] if reply.finish else ("tool_use" if calls else "end_turn")
    prompt, output = token_count(request.input_characters), token_count(output_characters(reply, calls))
    body = {
        "output": {"message": {"role": "assistant", "content": content}},
        "stopReason": stop,
        "usage": {"inputTokens": prompt, "outputTokens": output, "totalTokens": prompt + output},
        "metrics": {"latencyMs": 1},
    }
    return JSONResponse(body, headers={"x-amzn-requestid": f"emu-req-{request.index}"})


_ERRORS: dict[str, tuple[int, str, str]] = {
    "quota_exhausted": (
        400,
        "ServiceQuotaExceededException",
        "Your request exceeds the service quota for your account.",
    ),
    "auth": (403, "UnrecognizedClientException", "The security token included in the request is invalid."),
    "permission": (
        403,
        "AccessDeniedException",
        "You don't have access to the model with the specified model ID.",
    ),
    "server_error": (500, "InternalServerException", "The server encountered an internal error."),
    "overloaded": (
        503,
        "ServiceUnavailableException",
        "The service is temporarily unable to handle the request.",
    ),
    "context_too_long": (400, "ValidationException", "Input is too long for requested model."),
    "invalid_request": (400, "ValidationException", "Malformed input request."),
    "rate_limited": (429, "ThrottlingException", "Too many requests, please wait before trying again."),
}


def error(kind: str, fault: Fault) -> Response:
    status, exception, message = _ERRORS[kind]
    headers = {"x-amzn-errortype": f"{exception}:http://internal.amazon.com/coral/com.amazon.bedrock/"}
    if kind == "rate_limited":
        headers["retry-after"] = f"{fault.retry_after_s if fault.retry_after_s is not None else 1:g}"
    return JSONResponse({"message": message}, status_code=status, headers=headers)


PROTOCOL = Protocol(
    name=NAME, paths=("/model/{model_id:path}/converse",), parse=parse, render=render, error=error
)
