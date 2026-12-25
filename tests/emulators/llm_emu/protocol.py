"""What a provider protocol supplies to llm-emu, and the request handling every protocol shares."""

import asyncio
import json
from collections.abc import AsyncIterator, Callable, Mapping
from dataclasses import dataclass
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse

from tests.emulators.llm_emu.engine import EmulatorState, EmuRequest, Fault, Reply

# Faults the shared handler implements itself; every other kind is an error the protocol renders.
_HANDLED_HERE = frozenset({"slow", "hang", "hang_body", "malformed_json", "invalid_tool_arguments"})

ERROR_KINDS = (
    "rate_limited",
    "quota_exhausted",
    "auth",
    "permission",
    "server_error",
    "overloaded",
    "context_too_long",
    "invalid_request",
)


@dataclass(frozen=True)
class Protocol:
    name: str
    paths: tuple[str, ...]  # Starlette routes; path parameters reach ``parse``
    parse: Callable[[Any, int, Mapping[str, str]], EmuRequest]  # body, request number, path parameters
    render: Callable[[Reply, EmuRequest, bool], Response]  # reply, request, broken tool arguments
    error: Callable[[str, Fault], Response]  # one of ERROR_KINDS → the provider's error response


def text_of(content: Any) -> str:
    """Text of a content value: a string, or a list of parts with "text" fields."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(text_of(part.get("text", "")) for part in content if isinstance(part, dict))
    return ""


def call_id(request: EmuRequest, number: int) -> str:
    return f"call_{request.index}_{number}"


def calls_of(reply: Reply, request: EmuRequest, broken: bool) -> list[tuple[str, Any]]:
    """(name, arguments) of the reply's tool calls; ``broken``: one call whose arguments are no object."""
    calls: list[tuple[str, Any]] = [(call.name, call.arguments) for call in reply.tool_calls]
    if broken:
        name = calls[0][0] if calls else (request.tool_names[0] if request.tool_names else "tool")
        calls = [(name, "{not json")]
    return calls


def output_characters(reply: Reply, calls: list[tuple[str, Any]]) -> int:
    return len(reply.text or "") + sum(len(a if isinstance(a, str) else json.dumps(a)) for _, a in calls)


def generic_error(status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse({"error": {"type": code, "code": code, "message": message}}, status_code=status)


async def handle(http_request: Request, state: EmulatorState, protocol: Protocol) -> Response:
    try:
        body = json.loads(await http_request.body())
    except ValueError:
        return generic_error(400, "invalid_json", "The request body is not valid JSON.")
    request = protocol.parse(body, state.next_index(), dict(http_request.path_params))
    state.record(request)
    state.enter()
    try:
        fault = state.take_fault(request)
        if fault is not None and fault.kind not in _HANDLED_HERE:
            return protocol.error(fault.kind, fault)
        if fault is not None and fault.kind == "hang":
            await state.held.wait()  # answers once released (``/_emu/release``, a reset), else never
        if fault is not None and fault.kind == "malformed_json":
            return Response('{"broken": [', media_type="application/json")
        if fault is not None and fault.kind == "slow":
            await asyncio.sleep(fault.delay_s)
        reply = state.take_reply(request)
        if reply is None:
            return generic_error(
                409, "llm_emu_unmatched", f"llm-emu: no scenario rule matched request {request.index}"
            )
        response = protocol.render(
            reply, request, fault is not None and fault.kind == "invalid_tool_arguments"
        )
        if fault is not None and fault.kind == "hang_body":
            return _held_tail(response, state.held)
        return response
    finally:
        state.leave()


def _held_tail(response: Response, held: asyncio.Event) -> StreamingResponse:
    """``response`` with its body sent but for the last byte, which waits for ``held`` (``/_emu/release``, a
    reset). The client then holds the received part in its memory for as long as a test needs (F-FAIL-11).
    The request counts as finished once the first part is sent."""
    body = bytes(response.body)

    async def parts() -> AsyncIterator[bytes]:
        yield body[:-1]
        await held.wait()
        yield body[-1:]

    headers = {k: v for k, v in response.headers.items() if k.lower() != "content-length"}
    return StreamingResponse(parts(), status_code=response.status_code, headers=headers)
