"""Adapter for the Gemini API, paid tier (design §4.2): ``generateContent`` on v1beta, ``x-goog-api-key``."""

from typing import Any
from urllib.parse import quote

from ai_review.adapters.config.env import SecretSource
from ai_review.adapters.config.schema import GeminiModel
from ai_review.adapters.llm.codecs import gemini as codec
from ai_review.adapters.llm.credentials import HeaderAuth
from ai_review.adapters.llm.registry import AdapterContext, AdapterInfo, register
from ai_review.adapters.llm.transport import JsonHttpAdapter, hosted_capabilities, join_url

NAME = "gemini"
DEFAULT_BASE_URL = "https://generativelanguage.googleapis.com"


def create(settings: Any, secrets: SecretSource, context: AdapterContext) -> JsonHttpAdapter:
    if not isinstance(settings, GeminiModel):
        raise TypeError("gemini adapter needs gemini settings")
    base = settings.connection.base_url or DEFAULT_BASE_URL
    return JsonHttpAdapter(
        name=NAME,
        url=lambda request: join_url(base, f"v1beta/models/{quote(request.model, safe='')}:generateContent"),
        encode=lambda request: codec.encode_request(request, with_ids=True, provider=NAME),
        decode=lambda body, rid, ms: codec.decode_response(
            body, provider=NAME, request_id=rid, latency_ms=ms
        ),
        error=lambda status, headers, body, rid: codec.error_from_response(
            status, headers, body, provider=NAME, request_id=rid
        ),
        auth=context.auth or HeaderAuth("x-goog-api-key", secrets.require(settings.connection.api_key_env)),
        http=context.http,
        clock=context.clock,
        model_capabilities=hosted_capabilities(settings, prompt_caching=True),
    )


register(
    NAME,
    create,
    AdapterInfo(credentials="API key (env)", typical_hosts=("generativelanguage.googleapis.com",)),
)
