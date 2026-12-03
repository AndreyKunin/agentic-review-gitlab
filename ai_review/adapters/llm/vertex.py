"""Adapter for Google Vertex AI (design §4.2): Gemini models and Claude models, by model family.

Gemini: ``…/publishers/google/models/{model}:generateContent`` on the stable v1 API (no function-call ids).
Claude: ``…/publishers/anthropic/models/{model}:rawPredict`` with the Anthropic body (``anthropic_version`` in
the body, no model). The family is decided per request, so the main model and the verifier model may differ.
Credentials: an OAuth token from Google's default chain (decision Q33).
"""

from typing import Any
from urllib.parse import quote

from ai_review.adapters.config.env import SecretSource
from ai_review.adapters.config.schema import VertexModel
from ai_review.adapters.llm.codecs import anthropic_messages, gemini
from ai_review.adapters.llm.credentials import BearerAuth, GoogleTokenSource
from ai_review.adapters.llm.registry import AdapterContext, AdapterInfo, register
from ai_review.adapters.llm.transport import JsonHttpAdapter, hosted_capabilities, join_url
from ai_review.ports.llm import CompletionRequest, CompletionResult, ModelCapabilities

NAME = "vertex"


def is_claude(model: str) -> bool:
    return model.startswith("claude")


class VertexAdapter:
    def __init__(self, gemini_adapter: JsonHttpAdapter, claude_adapter: JsonHttpAdapter) -> None:
        self._gemini = gemini_adapter
        self._claude = claude_adapter

    @property
    def name(self) -> str:
        return NAME

    def capabilities(self, model: str) -> ModelCapabilities:
        return self._gemini.capabilities(model)

    async def complete(self, request: CompletionRequest) -> CompletionResult:
        return await (self._claude if is_claude(request.model) else self._gemini).complete(request)


def create(settings: Any, secrets: SecretSource, context: AdapterContext) -> VertexAdapter:
    if not isinstance(settings, VertexModel):
        raise TypeError("vertex adapter needs vertex settings")
    connection = settings.connection
    project = quote(secrets.require(connection.project_env).reveal(), safe="")
    location = connection.location
    host = "aiplatform.googleapis.com" if location == "global" else f"{location}-aiplatform.googleapis.com"
    base = connection.base_url or f"https://{host}"
    prefix = f"v1/projects/{project}/locations/{location}/publishers"
    auth = context.auth or BearerAuth(
        source=GoogleTokenSource(clock=context.clock), clock=context.clock, provider=NAME
    )
    capabilities = hosted_capabilities(settings, prompt_caching=True)

    def model_url(publisher: str, method: str) -> Any:
        return lambda request: join_url(
            base, f"{prefix}/{publisher}/models/{quote(request.model, safe='')}:{method}"
        )

    common: dict[str, Any] = {
        "name": NAME,
        "auth": auth,
        "http": context.http,
        "clock": context.clock,
        "model_capabilities": capabilities,
    }
    gemini_adapter = JsonHttpAdapter(
        url=model_url("google", "generateContent"),
        encode=lambda request: gemini.encode_request(request, with_ids=False, provider=NAME),
        decode=lambda body, rid, ms: gemini.decode_response(
            body, provider=NAME, request_id=rid, latency_ms=ms
        ),
        error=lambda status, headers, body, rid: gemini.error_from_response(
            status, headers, body, provider=NAME, request_id=rid
        ),
        **common,
    )
    claude_adapter = JsonHttpAdapter(
        url=model_url("anthropic", "rawPredict"),
        encode=lambda request: anthropic_messages.encode_request(request, vertex=True),
        decode=lambda body, rid, ms: anthropic_messages.decode_response(
            body, provider=NAME, request_id=rid, latency_ms=ms
        ),
        error=lambda status, headers, body, rid: anthropic_messages.error_from_response(
            status, headers, body, provider=NAME, request_id=rid
        ),
        **common,
    )
    return VertexAdapter(gemini_adapter, claude_adapter)


register(
    NAME,
    create,
    AdapterInfo(
        credentials="Google default chain: Workload Identity Federation, service account, ADC",
        typical_hosts=("<region>-aiplatform.googleapis.com", "aiplatform.googleapis.com (global)"),
        auth_hosts=("oauth2.googleapis.com", "sts.googleapis.com", "iamcredentials.googleapis.com"),
    ),
)
