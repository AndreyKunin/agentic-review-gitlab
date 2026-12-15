"""Adapter registration and creation (design §4.2).

Adding a route = one module that implements ``LlmAdapter`` and calls ``register(...)``, plus its ``adapter:``
value in the configuration schema. Factories receive the adapter's settings, the source of its credentials,
and an ``AdapterContext`` with the shared HTTP client and the clock (injected, so tests need no network).
"""

import importlib
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import httpx

from ai_review.adapters.config.env import SecretSource
from ai_review.adapters.config.schema import ADAPTERS, AnyModel
from ai_review.adapters.llm.credentials import RequestAuth
from ai_review.ports.clock import Clock
from ai_review.ports.llm import LlmAdapter


@dataclass(frozen=True)
class AdapterContext:
    http: httpx.AsyncClient
    clock: Clock
    auth: RequestAuth | None = None  # replaces the adapter's own credentials (tests only)


type AdapterFactory = Callable[[Any, SecretSource, AdapterContext], LlmAdapter]

_FACTORIES: dict[str, AdapterFactory] = {}

_BUILTIN_MODULES = tuple(f"ai_review.adapters.llm.{name}" for name in ADAPTERS)


def register(adapter_type: str, factory: AdapterFactory) -> None:
    if adapter_type not in ADAPTERS:
        raise ValueError(f"{adapter_type!r} is not an adapter type of the configuration schema")
    if adapter_type in _FACTORIES and _FACTORIES[adapter_type] is not factory:
        raise ValueError(f"an adapter is already registered for {adapter_type!r}")
    _FACTORIES[adapter_type] = factory


def _load_builtins() -> None:
    for module in _BUILTIN_MODULES:
        importlib.import_module(module)


def registered() -> tuple[str, ...]:
    _load_builtins()
    return tuple(sorted(_FACTORIES))


def create(settings: AnyModel, secrets: SecretSource, context: AdapterContext) -> LlmAdapter:
    """The adapter for ``model:`` of defaults.yaml. Raises LookupError for a type without an adapter."""
    _load_builtins()
    factory = _FACTORIES.get(settings.adapter)
    if factory is None:
        raise LookupError(f"no adapter is available for {settings.adapter!r}")
    return factory(settings, secrets, context)
