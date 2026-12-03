"""Adapter for the Anthropic Messages API (design §4.2): ``x-api-key`` and ``anthropic-version`` headers."""

from typing import Any

from ai_review.adapters.config.env import SecretSource
from ai_review.adapters.config.schema import AnthropicModel
from ai_review.adapters.llm.codecs import anthropic_messages as codec
from ai_review.adapters.llm.credentials import HeaderAuth
from ai_review.adapters.llm.registry import AdapterContext, AdapterInfo, register
from ai_review.adapters.llm.transport import JsonHttpAdapter, hosted_capabilities, join_url

NAME = "anthropic"
DEFAULT_BASE_URL = "https://api.anthropic.com"


def create(settings: Any, secrets: SecretSource, context: AdapterContext) -> JsonHttpAdapter:
    if not isinstance(settings, AnthropicModel):
        raise TypeError("anthropic adapter needs anthropic settings")
    url = join_url(settings.connection.base_url or DEFAULT_BASE_URL, "v1/messages")
    return JsonHttpAdapter(
        name=NAME,
        url=lambda request: url,
        encode=codec.encode_request,
        decode=lambda body, rid, ms: codec.decode_response(
            body, provider=NAME, request_id=rid, latency_ms=ms
        ),
        error=lambda status, headers, body, rid: codec.error_from_response(
            status, headers, body, provider=NAME, request_id=rid
        ),
        auth=context.auth or HeaderAuth("x-api-key", secrets.require(settings.connection.api_key_env)),
        http=context.http,
        clock=context.clock,
        model_capabilities=hosted_capabilities(settings, prompt_caching=True),
        headers={"anthropic-version": codec.API_VERSION},
        request_id_header="request-id",
    )


register(NAME, create, AdapterInfo(credentials="API key (env)", typical_hosts=("api.anthropic.com",)))
