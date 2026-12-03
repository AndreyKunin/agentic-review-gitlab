"""Building blocks for contract harnesses."""

import json
from collections.abc import Callable
from typing import Any

import httpx

from ai_review.adapters.config.env import SecretSource
from ai_review.adapters.config.schema import validate_defaults
from ai_review.adapters.llm import registry
from ai_review.adapters.llm.credentials import NoAuth
from ai_review.ports.clock import Clock
from ai_review.ports.llm import LlmAdapter
from tests.unit.config.helpers import defaults_data, to_doc

type Responder = Callable[[httpx.Request], httpx.Response]


def make_adapter(
    adapter: str,
    connection: dict[str, Any],
    *,
    hosts: list[str],
    env: dict[str, str],
    transport: httpx.AsyncBaseTransport,
    clock: Clock,
) -> LlmAdapter:
    """The adapter as the application builds it: from a validated defaults.yaml, through the registry.

    Credentials are replaced by NoAuth: the contract is about the wire format; credentials have their own
    tests.
    """
    data = defaults_data()
    data["model"] = {**data["model"], "adapter": adapter, "connection": connection}
    data["network"]["allowed_hosts"] = hosts
    settings = validate_defaults(to_doc(data)).model
    context = registry.AdapterContext(http=httpx.AsyncClient(transport=transport), clock=clock, auth=NoAuth())
    return registry.create(settings, SecretSource(env), context)


def fixed(response: httpx.Response) -> Responder:
    return lambda request: response


def raising(error: Exception) -> Responder:
    def handler(request: httpx.Request) -> httpx.Response:
        raise error

    return handler


def reply(status: int, body: Any, headers: dict[str, str] | None = None) -> Responder:
    return fixed(httpx.Response(status, json=body, headers=headers or {}))


def broken(text: str) -> Responder:
    return fixed(httpx.Response(200, text=text, headers={"content-type": "application/json"}))


NETWORK_CASES: dict[str, Responder] = {
    "timeout": raising(httpx.ReadTimeout("timed out")),
    "network": raising(httpx.ConnectError("connection refused")),
}


def body_of(request: httpx.Request) -> Any:
    return json.loads(request.content)
