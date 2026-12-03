"""Adapter for Azure OpenAI on the v1 API with the Responses protocol (design §4.2; decision Q35).

``POST {endpoint}/openai/v1/responses`` with ``model`` = the deployment name and no api-version. The key goes
in the ``api-key`` header; without a key, an Entra ID token from the default chain (decision Q33).
"""

from typing import Any

from ai_review.adapters.config.env import SecretSource
from ai_review.adapters.config.schema import AzureOpenAIModel
from ai_review.adapters.llm.codecs import openai_responses as codec
from ai_review.adapters.llm.credentials import (
    AZURE_DEFAULT_SCOPE,
    AzureTokenSource,
    BearerAuth,
    HeaderAuth,
    RequestAuth,
)
from ai_review.adapters.llm.registry import AdapterContext, AdapterInfo, register
from ai_review.adapters.llm.transport import JsonHttpAdapter, hosted_capabilities, join_url

NAME = "azure_openai"


def create(settings: Any, secrets: SecretSource, context: AdapterContext) -> JsonHttpAdapter:
    if not isinstance(settings, AzureOpenAIModel):
        raise TypeError("azure_openai adapter needs azure_openai settings")
    connection = settings.connection
    url = join_url(secrets.require(connection.endpoint_env).reveal(), "openai/v1/responses")
    auth: RequestAuth
    if context.auth is not None:
        auth = context.auth
    elif connection.api_key_env:
        auth = HeaderAuth("api-key", secrets.require(connection.api_key_env))
    else:
        source = AzureTokenSource(scope=connection.entra_scope or AZURE_DEFAULT_SCOPE, clock=context.clock)
        auth = BearerAuth(source=source, clock=context.clock, provider=NAME)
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
        auth=auth,
        http=context.http,
        clock=context.clock,
        model_capabilities=hosted_capabilities(settings, prompt_caching=True),
        request_id_header="apim-request-id",
    )


register(
    NAME,
    create,
    AdapterInfo(
        credentials="API key (env), or Entra ID default chain",
        typical_hosts=("<resource>.openai.azure.com", "<resource>.services.ai.azure.com (Foundry)"),
        auth_hosts=("login.microsoftonline.com (Entra ID)",),
    ),
)
