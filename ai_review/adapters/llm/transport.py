"""Sending one model call (design §4.2): deadline, latency, network errors — the same for every adapter."""

import asyncio
import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

import httpx

from ai_review.adapters.llm.credentials import RequestAuth
from ai_review.ports.clock import Clock
from ai_review.ports.llm import CompletionRequest, CompletionResult, LlmError, LlmErrorKind, ModelCapabilities


@dataclass(frozen=True)
class Sent:
    response: httpx.Response
    latency_ms: int


async def send(
    http: httpx.AsyncClient,
    request: httpx.Request,
    *,
    auth: RequestAuth,
    timeout_ms: int,
    clock: Clock,
    provider: str,
) -> Sent:
    """Authenticate and send ``request``; ``timeout_ms`` bounds the whole call, signing included."""
    seconds = timeout_ms / 1000
    request.extensions["timeout"] = httpx.Timeout(seconds).as_dict()
    started = clock.monotonic_ms()
    try:
        async with asyncio.timeout(seconds):
            await auth.apply(request)
            response = await http.send(request)
    except TimeoutError, httpx.TimeoutException:
        raise LlmError(LlmErrorKind.TIMEOUT, provider=provider) from None
    except httpx.TransportError:
        raise LlmError(LlmErrorKind.UNAVAILABLE, provider=provider) from None
    return Sent(response=response, latency_ms=clock.monotonic_ms() - started)


# ── the common adapter shape ─────────────────────────────────────────────────

DEFAULT_CONTEXT_WINDOW = 128_000  # hosted models when defaults.yaml gives none (conservative; not per model)
DEFAULT_MAX_OUTPUT = 16_384


type Encoder = Callable[[CompletionRequest], dict[str, Any]]
type Decoder = Callable[[bytes, str | None, int], CompletionResult]
type ErrorMapper = Callable[[int, httpx.Headers, bytes, str | None], LlmError]


@dataclass
class JsonHttpAdapter:
    """POST a JSON body, authenticate, map errors, decode: what every adapter does, with its own parts."""

    name: str
    url: Callable[[CompletionRequest], str]
    encode: Encoder
    decode: Decoder
    error: ErrorMapper
    auth: RequestAuth
    http: httpx.AsyncClient
    clock: Clock
    model_capabilities: ModelCapabilities
    headers: Mapping[str, str] = field(default_factory=dict)
    request_id_header: str | None = None

    def capabilities(self, model: str) -> ModelCapabilities:
        return self.model_capabilities

    async def complete(self, request: CompletionRequest) -> CompletionResult:
        body = json.dumps(self.encode(request), ensure_ascii=False).encode("utf-8")
        http_request = httpx.Request(
            "POST",
            self.url(request),
            content=body,
            headers={"Content-Type": "application/json", "Accept": "application/json", **self.headers},
        )
        sent = await send(
            self.http,
            http_request,
            auth=self.auth,
            timeout_ms=request.timeout_ms,
            clock=self.clock,
            provider=self.name,
        )
        request_id = sent.response.headers.get(self.request_id_header) if self.request_id_header else None
        if not 200 <= sent.response.status_code < 300:
            raise self.error(
                sent.response.status_code, sent.response.headers, sent.response.content, request_id
            )
        return self.decode(sent.response.content, request_id, sent.latency_ms)


def hosted_capabilities(settings: Any, *, prompt_caching: bool) -> ModelCapabilities:
    """Capabilities of a hosted model: from defaults.yaml where given, else the conservative defaults."""
    return ModelCapabilities(
        tool_calling=True,
        context_window_tokens=settings.context_window_tokens or DEFAULT_CONTEXT_WINDOW,
        max_output_tokens=settings.max_output_tokens or DEFAULT_MAX_OUTPUT,
        prompt_caching=prompt_caching,
    )


def join_url(base: str, path: str) -> str:
    return base.rstrip("/") + "/" + path.lstrip("/")
