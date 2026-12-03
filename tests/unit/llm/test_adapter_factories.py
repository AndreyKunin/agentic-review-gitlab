"""Each adapter's factory (design §4.2): settings → URL, credentials, capabilities; Vertex picks the model
family."""

import importlib
from typing import Any

import httpx
import pytest

from ai_review.adapters.config.env import EnvironmentInvalid, SecretSource
from ai_review.adapters.config.schema import ADAPTERS, validate_defaults
from ai_review.adapters.llm import registry
from ai_review.adapters.llm.credentials import (
    AzureTokenSource,
    BearerAuth,
    GoogleTokenSource,
    HeaderAuth,
    SigV4Auth,
)
from ai_review.adapters.llm.transport import DEFAULT_CONTEXT_WINDOW, DEFAULT_MAX_OUTPUT, JsonHttpAdapter
from ai_review.adapters.llm.vertex import VertexAdapter
from ai_review.domain.secrets import SecretValue
from ai_review.ports.llm import CompletionRequest, LlmError, Message, TextPart
from tests.support.fakes import FakeClock
from tests.unit.config.helpers import defaults_data, to_doc

CONNECTIONS: dict[str, tuple[dict[str, Any], list[str], dict[str, str]]] = {
    "anthropic": ({"api_key_env": "ANTHROPIC_API_KEY"}, ["api.anthropic.com"], {"ANTHROPIC_API_KEY": "k"}),
    "openai": ({"api_key_env": "OPENAI_API_KEY"}, ["api.openai.com"], {"OPENAI_API_KEY": "k"}),
    "gemini": (
        {"api_key_env": "GEMINI_API_KEY"},
        ["generativelanguage.googleapis.com"],
        {"GEMINI_API_KEY": "k"},
    ),
    "bedrock": ({"region": "eu-central-1"}, ["bedrock-runtime.eu-central-1.amazonaws.com"], {}),
    "azure_openai": (
        {"endpoint_env": "AZURE_OPENAI_ENDPOINT", "api_key_env": "AZURE_OPENAI_API_KEY"},
        ["r.openai.azure.com"],
        {"AZURE_OPENAI_ENDPOINT": "https://r.openai.azure.com", "AZURE_OPENAI_API_KEY": "k"},
    ),
    "vertex": (
        {"project_env": "GCP_PROJECT_ID", "location": "europe-west4"},
        ["europe-west4-aiplatform.googleapis.com"],
        {"GCP_PROJECT_ID": "p"},
    ),
    "openai_compatible": (
        {
            "base_url_env": "VLLM_BASE_URL",
            "capabilities": {"tool_calling": True, "context_window_tokens": 32768},
        },
        ["vllm.internal"],
        {"VLLM_BASE_URL": "http://vllm.internal/v1"},
    ),
}


def _settings(
    adapter: str, connection: dict[str, Any] | None = None, hosts: list[str] | None = None, **model: Any
) -> Any:
    default_connection, default_hosts, _ = CONNECTIONS[adapter]
    data = defaults_data()
    data["model"] = {
        **data["model"],
        "adapter": adapter,
        "connection": connection or default_connection,
        **model,
    }
    data["network"]["allowed_hosts"] = hosts or default_hosts
    return validate_defaults(to_doc(data)).model


def _create(adapter: str, env: dict[str, str] | None = None, handler: Any = None, **settings: Any) -> Any:
    transport = httpx.MockTransport(handler or (lambda request: httpx.Response(500)))
    context = registry.AdapterContext(http=httpx.AsyncClient(transport=transport), clock=FakeClock())
    return registry.create(
        _settings(adapter, **settings),
        SecretSource(env if env is not None else CONNECTIONS[adapter][2]),
        context,
    )


@pytest.mark.parametrize(
    ("adapter", "header", "prefix"),
    [
        ("anthropic", "x-api-key", ""),
        ("openai", "Authorization", "Bearer "),
        ("gemini", "x-goog-api-key", ""),
        ("azure_openai", "api-key", ""),
    ],
)
def test_api_key_adapters_use_their_documented_header(adapter: str, header: str, prefix: str) -> None:
    auth = _create(adapter).auth
    assert isinstance(auth, HeaderAuth)
    assert (auth.header, auth.prefix, auth.secret.reveal()) == (header, prefix, "k")


def test_bedrock_signs_with_sigv4_for_its_region() -> None:
    auth = _create("bedrock").auth
    assert isinstance(auth, SigV4Auth)
    assert (auth.region, auth.service) == ("eu-central-1", "bedrock")


def test_azure_without_a_key_uses_entra_id_with_the_default_or_given_scope() -> None:
    env = {"AZURE_OPENAI_ENDPOINT": "https://r.openai.azure.com"}
    auth = _create("azure_openai", env=env, connection={"endpoint_env": "AZURE_OPENAI_ENDPOINT"}).auth
    assert isinstance(auth, BearerAuth) and isinstance(auth.source, AzureTokenSource)
    assert auth.source.scope == "https://cognitiveservices.azure.com/.default"
    custom = _create(
        "azure_openai",
        env=env,
        connection={"endpoint_env": "AZURE_OPENAI_ENDPOINT", "entra_scope": "https://ai.azure.com/.default"},
    ).auth
    assert custom.source.scope == "https://ai.azure.com/.default"


def test_vertex_uses_a_google_token() -> None:
    adapter = _create("vertex")
    assert isinstance(adapter, VertexAdapter)
    assert adapter.name == "vertex"
    auth = adapter._gemini.auth
    assert isinstance(auth, BearerAuth) and isinstance(auth.source, GoogleTokenSource)
    assert adapter._claude.auth is auth  # one token for both families


@pytest.mark.parametrize(
    "adapter", ["anthropic", "openai", "gemini", "azure_openai", "vertex", "openai_compatible"]
)
def test_a_missing_variable_is_a_start_up_error(adapter: str) -> None:
    with pytest.raises(EnvironmentInvalid):
        _create(adapter, env={})


@pytest.mark.parametrize("adapter", [a for a in ADAPTERS if a != "openai_compatible"])
def test_hosted_capabilities_default_and_override(adapter: str) -> None:
    default = _create(adapter).capabilities("m")
    assert (default.tool_calling, default.context_window_tokens, default.max_output_tokens) == (
        True,
        DEFAULT_CONTEXT_WINDOW,
        DEFAULT_MAX_OUTPUT,
    )
    assert default.prompt_caching is True
    given = _create(adapter, context_window_tokens=200_000, max_output_tokens=32_000).capabilities("m")
    assert (given.context_window_tokens, given.max_output_tokens) == (200_000, 32_000)


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_each_factory_refuses_settings_of_another_adapter(adapter: str) -> None:
    module = importlib.import_module(f"ai_review.adapters.llm.{adapter}")
    other = _settings("bedrock" if adapter != "bedrock" else "anthropic")
    context = registry.AdapterContext(http=httpx.AsyncClient(), clock=FakeClock())
    with pytest.raises(TypeError):
        module.create(other, SecretSource({}), context)


REQUEST = CompletionRequest(
    model="m",
    system="",
    messages=(Message(role="user", parts=(TextPart("x"),)),),
    tools=(),
    max_output_tokens=5,
)


@pytest.mark.parametrize(
    ("adapter", "base_url", "expected"),
    [
        ("anthropic", "http://llm-emu:8080", "http://llm-emu:8080/v1/messages"),
        ("openai", "http://llm-emu:8080/v1", "http://llm-emu:8080/v1/responses"),
        ("gemini", "http://llm-emu:8080", "http://llm-emu:8080/v1beta/models/m:generateContent"),
        ("bedrock", "http://llm-emu:8080", "http://llm-emu:8080/model/m/converse"),
        (
            "vertex",
            "http://llm-emu:8080",
            "http://llm-emu:8080/v1/projects/p/locations/europe-west4/publishers/google/models/m:generateContent",
        ),
    ],
)
async def test_base_url_points_the_adapter_elsewhere(adapter: str, base_url: str, expected: str) -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(500)

    connection = {**CONNECTIONS[adapter][0], "base_url": base_url}
    created = _create(adapter, handler=handler, connection=connection, hosts=["llm-emu"])
    if isinstance(created, JsonHttpAdapter):
        created.auth = HeaderAuth("x-test", SecretValue("t"))
    else:
        created._gemini.auth = created._claude.auth = HeaderAuth("x-test", SecretValue("t"))
    with pytest.raises(LlmError):  # the fake answers 500
        await created.complete(REQUEST)
    assert seen == [expected]


async def test_vertex_sends_each_request_to_its_model_family() -> None:
    # The verifier model may be of the other family than the main model.
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        return httpx.Response(500)

    adapter = _create("vertex", handler=handler)
    adapter._gemini.auth = adapter._claude.auth = HeaderAuth("x-test", SecretValue("t"))
    import dataclasses

    for model in ("gemini-4-carbon", "claude-opus-5-5"):
        with pytest.raises(LlmError):
            await adapter.complete(dataclasses.replace(REQUEST, model=model))
    assert seen == [
        "/v1/projects/p/locations/europe-west4/publishers/google/models/gemini-4-carbon:generateContent",
        "/v1/projects/p/locations/europe-west4/publishers/anthropic/models/claude-opus-5-5:rawPredict",
    ]
    assert adapter.capabilities("claude-opus-5-5").context_window_tokens == DEFAULT_CONTEXT_WINDOW
