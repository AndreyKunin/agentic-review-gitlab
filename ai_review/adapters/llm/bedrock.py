"""Adapter for AWS Bedrock Converse (design §4.2): SigV4 with the AWS default credential chain (Q33)."""

from typing import Any
from urllib.parse import quote

from ai_review.adapters.config.env import SecretSource
from ai_review.adapters.config.schema import BedrockModel
from ai_review.adapters.llm.codecs import bedrock_converse as codec
from ai_review.adapters.llm.credentials import SigV4Auth
from ai_review.adapters.llm.registry import AdapterContext, AdapterInfo, register
from ai_review.adapters.llm.transport import JsonHttpAdapter, hosted_capabilities, join_url

NAME = "bedrock"


def create(settings: Any, secrets: SecretSource, context: AdapterContext) -> JsonHttpAdapter:
    if not isinstance(settings, BedrockModel):
        raise TypeError("bedrock adapter needs bedrock settings")
    region = settings.connection.region
    base = settings.connection.base_url or f"https://bedrock-runtime.{region}.amazonaws.com"
    return JsonHttpAdapter(
        name=NAME,
        # model ids can be ARNs with ':' and '/': the whole id is one path segment
        url=lambda request: join_url(base, f"model/{quote(request.model, safe='')}/converse"),
        encode=codec.encode_request,
        decode=lambda body, rid, ms: codec.decode_response(
            body, provider=NAME, request_id=rid, latency_ms=ms
        ),
        error=lambda status, headers, body, rid: codec.error_from_response(
            status, headers, body, provider=NAME, request_id=rid
        ),
        auth=context.auth or SigV4Auth(region=region, provider=NAME),
        http=context.http,
        clock=context.clock,
        model_capabilities=hosted_capabilities(settings, prompt_caching=True),
        request_id_header=codec.REQUEST_ID_HEADER,
    )


register(
    NAME,
    create,
    AdapterInfo(
        credentials="AWS default chain: IRSA / EKS Pod Identity, instance role, env keys",
        typical_hosts=("bedrock-runtime.<region>.amazonaws.com",),
        auth_hosts=("sts.<region>.amazonaws.com (IRSA / Pod Identity)",),
    ),
)
