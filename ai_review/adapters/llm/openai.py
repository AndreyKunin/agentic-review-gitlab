"""Adapter for the OpenAI Responses API (design §1.3, §4.2): bearer API key, ``store: false``."""

from typing import Any

from ai_review.adapters.config.env import SecretSource
from ai_review.adapters.config.schema import OpenAIModel
from ai_review.adapters.llm.codecs import openai_responses as codec
from ai_review.adapters.llm.credentials import HeaderAuth
from ai_review.adapters.llm.registry import AdapterContext, AdapterInfo, register
from ai_review.adapters.llm.transport import JsonHttpAdapter, hosted_capabilities, join_url

NAME = "openai"
DEFAULT_BASE_URL = "https://api.openai.com/v1"


def create(settings: Any, secrets: SecretSource, context: AdapterContext) -> JsonHttpAdapter:
    if not isinstance(settings, OpenAIModel):
        raise TypeError("openai adapter needs openai settings")
    url = join_url(settings.connection.base_url or DEFAULT_BASE_URL, "responses")
    key = secrets.require(settings.connection.api_key_env)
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
        auth=context.auth or HeaderAuth("Authorization", key, prefix="Bearer "),
        http=context.http,
        clock=context.clock,
        model_capabilities=hosted_capabilities(settings, prompt_caching=True),
        request_id_header="x-request-id",
    )


register(
    NAME,
    create,
    AdapterInfo(
        credentials="API key (env)", typical_hosts=("api.openai.com", "eu.api.openai.com (EU data residency)")
    ),
)
