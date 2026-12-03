"""OpenAI Responses protocol of llm-emu (the openai adapter, and azure_openai on Azure's v1 path)."""

import json
from collections.abc import Mapping
from typing import Any

from starlette.responses import JSONResponse, Response

from tests.emulators.llm_emu import openai_chat
from tests.emulators.llm_emu.engine import EmuRequest, Reply, token_count
from tests.emulators.llm_emu.protocol import Protocol, call_id, calls_of, output_characters, text_of

NAME = "openai_responses"


def parse(body: Any, index: int, params: Mapping[str, str]) -> EmuRequest:
    root = body if isinstance(body, dict) else {}
    items = (
        [i for i in root.get("input", []) if isinstance(i, dict)]
        if isinstance(root.get("input"), list)
        else []
    )
    instructions = root.get("instructions")
    system = instructions if isinstance(instructions, str) else ""

    def text(item: dict[str, Any]) -> str:
        return text_of(item.get("content")) if "role" in item else text_of(item.get("output", ""))

    last = next(
        (
            text(i)
            for i in reversed(items)
            if i.get("role") == "user" or i.get("type") == "function_call_output"
        ),
        "",
    )
    tools = root.get("tools", [])
    names = tuple(t.get("name", "") for t in tools if isinstance(t, dict))
    characters = len(system) + sum(len(text(i)) for i in items) + (len(json.dumps(tools)) if tools else 0)
    return EmuRequest(
        protocol=NAME,
        index=index,
        system=system,
        last_message=last,
        tool_names=names,
        body=body,
        input_characters=characters,
    )


def render(reply: Reply, request: EmuRequest, broken: bool) -> Response:
    calls = [
        (name, args if isinstance(args, str) else json.dumps(args))
        for name, args in calls_of(reply, request, broken)
    ]
    output: list[dict[str, Any]] = []
    if reply.finish == "content_filter":
        output.append(
            {"type": "message", "role": "assistant", "content": [{"type": "refusal", "refusal": "No."}]}
        )
    elif reply.text is not None:
        output.append(
            {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": reply.text}]}
        )
    output.extend(
        {
            "type": "function_call",
            "id": f"fc_{n}",
            "call_id": call_id(request, n),
            "name": name,
            "arguments": args,
        }
        for n, (name, args) in enumerate(calls, start=1)
    )
    body: dict[str, Any] = {
        "id": f"resp_emu_{request.index}",
        "object": "response",
        "status": "incomplete" if reply.finish == "length" else "completed",
        "output": output,
        "usage": {
            "input_tokens": token_count(request.input_characters),
            "input_tokens_details": {"cached_tokens": 0},
            "output_tokens": token_count(output_characters(reply, calls)),
        },
    }
    if reply.finish == "length":
        body["incomplete_details"] = {"reason": "max_output_tokens"}
    request_id = f"emu-req-{request.index}"
    return JSONResponse(body, headers={"x-request-id": request_id, "apim-request-id": request_id})


PROTOCOL = Protocol(
    name=NAME,
    paths=("/v1/responses", "/openai/v1/responses"),
    parse=parse,
    render=render,
    error=openai_chat.error,  # the same OpenAI error body
)
