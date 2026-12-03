"""Adapter for OpenAI-compatible servers such as vLLM (design §4.2): Chat Completions over HTTP(S).

The base URL and an optional bearer key come from the env vars named in defaults.yaml; the model's
capabilities come from the file, because an on-premises server cannot be asked.
"""

from typing import Any

import httpx

from ai_review.adapters.config.env import SecretSource
from ai_review.adapters.config.schema import OpenAICompatibleModel
from ai_review.adapters.llm.codecs import openai_chat
from ai_review.adapters.llm.credentials import HeaderAuth, NoAuth, RequestAuth
from ai_review.adapters.llm.registry import AdapterContext, AdapterInfo, register
from ai_review.adapters.llm.transport import JsonHttpAdapter, join_url
from ai_review.domain.secrets import SecretValue
from ai_review.ports.clock import Clock
from ai_review.ports.llm import ModelCapabilities

NAME = "openai_compatible"


class OpenAICompatibleAdapter(JsonHttpAdapter):
    def __init__(
        self,
        *,
        base_url: str,
        api_key: SecretValue | None,
        capabilities: ModelCapabilities,
        http: httpx.AsyncClient,
        clock: Clock,
        auth: RequestAuth | None = None,
    ) -> None:
        url = join_url(base_url, "chat/completions")
        super().__init__(
            name=NAME,
            url=lambda request: url,
            encode=openai_chat.encode_request,
            decode=lambda body, rid, ms: openai_chat.decode_response(
                body, provider=NAME, request_id=rid, latency_ms=ms
            ),
            error=lambda status, headers, body, rid: openai_chat.error_from_response(
                status, headers, body, provider=NAME, request_id=rid
            ),
            auth=auth or (HeaderAuth("Authorization", api_key, prefix="Bearer ") if api_key else NoAuth()),
            http=http,
            clock=clock,
            model_capabilities=capabilities,
            request_id_header="x-request-id",
        )


def create(settings: Any, secrets: SecretSource, context: AdapterContext) -> OpenAICompatibleAdapter:
    if not isinstance(settings, OpenAICompatibleModel):
        raise TypeError("openai_compatible adapter needs openai_compatible settings")
    connection = settings.connection
    window = connection.capabilities.context_window_tokens
    return OpenAICompatibleAdapter(
        base_url=secrets.require(connection.base_url_env).reveal(),
        api_key=secrets.optional(connection.api_key_env) if connection.api_key_env else None,
        capabilities=ModelCapabilities(
            tool_calling=connection.capabilities.tool_calling,
            context_window_tokens=window,
            # The server shares the window between prompt and answer; the window is the honest upper bound.
            max_output_tokens=window,
            prompt_caching=False,
        ),
        http=context.http,
        clock=context.clock,
        auth=context.auth,
    )


register(
    NAME,
    create,
    AdapterInfo(credentials="optional bearer key (env)", typical_hosts=("<the vLLM server's host>",)),
)
