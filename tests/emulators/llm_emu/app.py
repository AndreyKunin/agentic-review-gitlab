"""The two ASGI apps of llm-emu: the provider API (every protocol) and the test-only control API, sharing one
state."""

from dataclasses import dataclass

from fastapi import FastAPI
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from tests.emulators.llm_emu import anthropic, bedrock, gemini, openai_chat, openai_responses
from tests.emulators.llm_emu.engine import EmulatorState, Fault, Scenario
from tests.emulators.llm_emu.protocol import Protocol, handle

PROTOCOLS: tuple[Protocol, ...] = (
    openai_chat.PROTOCOL,
    openai_responses.PROTOCOL,
    anthropic.PROTOCOL,
    gemini.PROTOCOL,
    bedrock.PROTOCOL,
)


@dataclass(frozen=True)
class Emulator:
    api: FastAPI
    control: FastAPI
    state: EmulatorState


def _route(protocol: Protocol, state: EmulatorState):  # type: ignore[no-untyped-def]
    async def endpoint(request: Request) -> Response:
        return await handle(request, state, protocol)

    return endpoint


def create_emulator() -> Emulator:
    state = EmulatorState()
    api = FastAPI(title="llm-emu", openapi_url=None, docs_url=None, redoc_url=None)
    control = FastAPI(title="llm-emu control", openapi_url=None, docs_url=None, redoc_url=None)
    for protocol in PROTOCOLS:
        for path in protocol.paths:
            api.add_api_route(path, _route(protocol, state), methods=["POST"], include_in_schema=False)

    @api.post("/token", include_in_schema=False)
    async def google_token(request: Request) -> Response:
        """Google's OAuth token endpoint, for a service-account key whose token_uri points here (Vertex in the
        functional tests): any signed JWT-bearer grant gets a short-lived access token."""
        form = (await request.body()).decode()
        if (
            "grant_type=urn%3Aietf%3Aparams%3Aoauth%3Agrant-type%3Ajwt-bearer" not in form
            or "assertion=" not in form
        ):
            return JSONResponse({"error": "invalid_grant"}, status_code=400)
        return JSONResponse({"access_token": "emu-google-token", "expires_in": 3600, "token_type": "Bearer"})

    @control.post("/_emu/scenarios")
    async def load_scenario(scenario: Scenario) -> dict[str, int]:
        state.load_scenario(scenario)
        return {"rules": len(scenario.rules)}

    @control.post("/_emu/faults")
    async def add_faults(faults: list[Fault]) -> dict[str, int]:
        state.add_faults(faults)
        return {"faults": len(state.faults)}

    @control.get("/_emu/requests")
    async def requests(after: int | None = None) -> dict[str, object]:
        """The request log; with ``after``, once it has more than that many requests."""
        log = state.log if after is None else await state.requests_after(after)
        return {"requests": log, "max_in_flight": state.max_in_flight}

    @control.post("/_emu/release")
    async def release() -> dict[str, bool]:
        """The requests a ``hang`` fault holds answer now."""
        state.release()
        return {"released": True}

    @control.post("/_emu/reset")
    async def reset() -> dict[str, bool]:
        state.reset()
        return {"reset": True}

    return Emulator(api=api, control=control, state=state)
