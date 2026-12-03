"""Gemini generateContent protocol of llm-emu (the gemini adapter on v1beta, and Vertex on v1).

Function calls carry ids on the Gemini API path (v1beta) and none on Vertex's v1 path, as the references say.
"""

import json
from collections.abc import Mapping
from typing import Any

from starlette.responses import JSONResponse, Response

from tests.emulators.llm_emu.engine import EmuRequest, Fault, Reply, token_count
from tests.emulators.llm_emu.protocol import Protocol, call_id, calls_of, output_characters

NAME = "gemini"


def _part_text(part: Any) -> str:
    if not isinstance(part, dict):
        return ""
    text = part.get("text")
    if isinstance(text, str):
        return text
    response = part.get("functionResponse")
    if isinstance(response, dict):
        return json.dumps(response.get("response", {}))
    return ""


def _content_text(content: Any) -> str:
    return "".join(_part_text(p) for p in content.get("parts", [])) if isinstance(content, dict) else ""


def parse(body: Any, index: int, params: Mapping[str, str]) -> EmuRequest:
    root = body if isinstance(body, dict) else {}
    system = _content_text(root.get("systemInstruction"))
    contents = [c for c in root.get("contents", []) if isinstance(c, dict)]
    last = next((_content_text(c) for c in reversed(contents) if c.get("role") == "user"), "")
    tools = root.get("tools", [])
    names = tuple(
        d.get("name", "")
        for t in tools
        if isinstance(t, dict)
        for d in t.get("functionDeclarations", [])
        if isinstance(d, dict)
    )
    characters = (
        len(system) + sum(len(_content_text(c)) for c in contents) + (len(json.dumps(tools)) if tools else 0)
    )
    return EmuRequest(
        protocol=NAME,
        index=index,
        system=system,
        last_message=last,
        tool_names=names,
        body=body,
        input_characters=characters,
        variant="vertex" if "project" in params else "",
    )


_FINISH = {"length": "MAX_TOKENS", "content_filter": "SAFETY", "stop": "STOP"}


def render(reply: Reply, request: EmuRequest, broken: bool) -> Response:
    vertex = request.variant == "vertex"
    calls = calls_of(reply, request, broken)
    parts: list[dict[str, Any]] = []
    if reply.text is not None and reply.finish != "content_filter":
        parts.append({"text": reply.text})
    for n, (name, args) in enumerate(calls, start=1):
        call: dict[str, Any] = {"name": name, "args": args}
        if not vertex:
            call["id"] = call_id(request, n)
        parts.append({"functionCall": call})
    finish = _FINISH[reply.finish] if reply.finish else "STOP"
    body = {
        "candidates": [
            {
                "content": {"role": "model", "parts": parts},
                "finishReason": ("FINISH_REASON_" if vertex else "") + finish,
            }
        ],
        "usageMetadata": {
            "promptTokenCount": token_count(request.input_characters),
            "candidatesTokenCount": token_count(output_characters(reply, calls)),
        },
        "responseId": f"emu-req-{request.index}",
    }
    return JSONResponse(body)


_ERRORS: dict[str, tuple[int, str, str]] = {
    "quota_exhausted": (
        429,
        "RESOURCE_EXHAUSTED",
        "You exceeded your current quota, please check your plan and billing details.",
    ),
    "auth": (401, "UNAUTHENTICATED", "Request had invalid authentication credentials."),
    "permission": (403, "PERMISSION_DENIED", "Permission denied on resource project."),
    "server_error": (500, "INTERNAL", "An internal error has occurred."),
    "overloaded": (503, "UNAVAILABLE", "The model is overloaded. Please try again later."),
    "context_too_long": (
        400,
        "INVALID_ARGUMENT",
        "The input token count (1200000) exceeds the maximum number of tokens allowed (1048576).",
    ),
    "invalid_request": (400, "INVALID_ARGUMENT", "Invalid JSON payload received."),
    "rate_limited": (429, "RESOURCE_EXHAUSTED", "Resource has been exhausted."),
}


def error(kind: str, fault: Fault) -> Response:
    status, code, message = _ERRORS[kind]
    error_body: dict[str, Any] = {"code": status, "message": message, "status": code}
    if kind == "rate_limited":
        seconds = fault.retry_after_s if fault.retry_after_s is not None else 1
        error_body["details"] = [
            {"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": f"{seconds:g}s"}
        ]
    return JSONResponse({"error": error_body}, status_code=status)


PROTOCOL = Protocol(
    name=NAME,
    paths=(
        "/v1beta/models/{model}:generateContent",
        "/v1/projects/{project}/locations/{location}/publishers/google/models/{model}:generateContent",
    ),
    parse=parse,
    render=render,
    error=error,
)
