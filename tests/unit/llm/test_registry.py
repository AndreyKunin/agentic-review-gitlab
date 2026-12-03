"""Adapter registry (design §4.2): creating the installation's adapter from defaults.yaml and its env vars."""

import json

import httpx
import pytest

from ai_review.adapters.config.env import EnvironmentInvalid, SecretSource
from ai_review.adapters.config.schema import ADAPTERS, validate_defaults
from ai_review.adapters.llm import registry
from ai_review.adapters.llm.openai_compatible import create as create_openai_compatible
from ai_review.ports.llm import CompletionRequest, Message, TextPart
from tests.support.fakes import FakeClock
from tests.unit.config.helpers import defaults_data, to_doc


def _vllm_settings(api_key_env: str | None = "VLLM_API_KEY"):  # type: ignore[no-untyped-def]
    data = defaults_data()
    connection: dict[str, object] = {
        "base_url_env": "VLLM_BASE_URL",
        "capabilities": {"tool_calling": True, "context_window_tokens": 32768},
    }
    if api_key_env:
        connection["api_key_env"] = api_key_env
    data["model"] = {**data["model"], "adapter": "openai_compatible", "connection": connection}
    data["network"]["allowed_hosts"] = ["vllm.internal"]
    return validate_defaults(to_doc(data)).model


def _context(seen: list[httpx.Request]) -> registry.AdapterContext:
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        body = {
            "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1},
        }
        return httpx.Response(200, json=body)

    return registry.AdapterContext(
        http=httpx.AsyncClient(transport=httpx.MockTransport(handler)), clock=FakeClock()
    )


REQUEST = CompletionRequest(
    model="qwen",
    system="",
    messages=(Message(role="user", parts=(TextPart("x"),)),),
    tools=(),
    max_output_tokens=5,
)


async def test_create_the_openai_compatible_adapter_from_settings() -> None:
    seen: list[httpx.Request] = []
    secrets = SecretSource({"VLLM_BASE_URL": "http://vllm.internal:8000/v1/", "VLLM_API_KEY": "key-marker"})
    adapter = registry.create(_vllm_settings(), secrets, _context(seen))
    assert adapter.name == "openai_compatible"
    capabilities = adapter.capabilities("qwen")
    assert (capabilities.tool_calling, capabilities.context_window_tokens, capabilities.prompt_caching) == (
        True,
        32768,
        False,
    )
    await adapter.complete(REQUEST)
    (request,) = seen
    assert str(request.url) == "http://vllm.internal:8000/v1/chat/completions"  # trailing slash handled
    assert request.headers["authorization"] == "Bearer key-marker"
    assert json.loads(request.content)["model"] == "qwen"


async def test_without_an_api_key_no_authorization_header_is_sent() -> None:
    seen: list[httpx.Request] = []
    adapter = registry.create(
        _vllm_settings(api_key_env=None),
        SecretSource({"VLLM_BASE_URL": "http://vllm.internal/v1"}),
        _context(seen),
    )
    await adapter.complete(REQUEST)
    assert "authorization" not in seen[0].headers


def test_an_optional_key_that_is_unset_is_simply_absent() -> None:
    adapter = registry.create(
        _vllm_settings(), SecretSource({"VLLM_BASE_URL": "http://vllm.internal/v1"}), _context([])
    )
    assert adapter.name == "openai_compatible"


def test_missing_base_url_is_a_start_up_error() -> None:
    with pytest.raises(EnvironmentInvalid, match="VLLM_BASE_URL is not set"):
        registry.create(_vllm_settings(), SecretSource({}), _context([]))


def test_an_adapter_type_without_an_implementation(monkeypatch: pytest.MonkeyPatch) -> None:
    registry.registered()  # load the built-ins first
    monkeypatch.delitem(registry._FACTORIES, "anthropic")
    monkeypatch.setattr(registry, "_load_builtins", lambda: None)
    settings = validate_defaults(to_doc(defaults_data())).model
    with pytest.raises(LookupError, match="anthropic"):
        registry.create(settings, SecretSource({}), _context([]))


def test_every_adapter_type_of_the_schema_is_registered() -> None:
    # plan step 4, "done when": all seven access routes are available
    assert registry.registered() == tuple(sorted(ADAPTERS))


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_every_adapter_has_its_readme_metadata(adapter: str) -> None:
    info = registry.info(adapter)
    assert info.credentials.strip()
    assert info.typical_hosts


def test_metadata_matches_the_hosts_of_design_8_1() -> None:
    assert registry.info("anthropic").typical_hosts == ("api.anthropic.com",)
    assert registry.info("gemini").typical_hosts == ("generativelanguage.googleapis.com",)
    assert "sts.googleapis.com" in registry.info("vertex").auth_hosts
    assert registry.info("bedrock").typical_hosts == ("bedrock-runtime.<region>.amazonaws.com",)


def test_registration_rules() -> None:
    info = registry.info("openai_compatible")
    with pytest.raises(ValueError, match="not an adapter type"):
        registry.register("watson", create_openai_compatible, info)
    with pytest.raises(ValueError, match="already registered"):
        registry.register(
            "openai_compatible",
            lambda settings, secrets, context: create_openai_compatible(settings, secrets, context),
            info,
        )
    registry.register(
        "openai_compatible", create_openai_compatible, info
    )  # re-importing a module is harmless


def test_the_factory_checks_its_settings_type() -> None:
    anthropic = validate_defaults(to_doc(defaults_data())).model
    with pytest.raises(TypeError):
        create_openai_compatible(anthropic, SecretSource({}), _context([]))
