"""Adapter registration and creation (design §4.2).

Adding a route = one module that implements ``LlmAdapter`` and calls ``register(...)``, plus its ``adapter:``
value in the configuration schema. Factories receive the adapter's settings, the source of its credentials,
and an ``AdapterContext`` with the shared HTTP client and the clock (injected, so tests need no network). Each
registration carries metadata — credentials and typical hosts — used by the README generator (design §11).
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


@dataclass(frozen=True)
class AdapterInfo:
    """What the README says about an adapter (design §8.1, §11)."""

    credentials: str
    typical_hosts: tuple[str, ...]  # for network.allowed_hosts; <placeholders> depend on the installation
    auth_hosts: tuple[str, ...] = ()  # also needed when the credential chain is used


type AdapterFactory = Callable[[Any, SecretSource, AdapterContext], LlmAdapter]

_FACTORIES: dict[str, AdapterFactory] = {}
_INFO: dict[str, AdapterInfo] = {}

_BUILTIN_MODULES = tuple(f"ai_review.adapters.llm.{name}" for name in ADAPTERS)


def register(adapter_type: str, factory: AdapterFactory, info: AdapterInfo) -> None:
    if adapter_type not in ADAPTERS:
        raise ValueError(f"{adapter_type!r} is not an adapter type of the configuration schema")
    if adapter_type in _FACTORIES and _FACTORIES[adapter_type] is not factory:
        raise ValueError(f"an adapter is already registered for {adapter_type!r}")
    _FACTORIES[adapter_type] = factory
    _INFO[adapter_type] = info


def _load_builtins() -> None:
    for module in _BUILTIN_MODULES:
        importlib.import_module(module)


def registered() -> tuple[str, ...]:
    _load_builtins()
    return tuple(sorted(_FACTORIES))


def info(adapter_type: str) -> AdapterInfo:
    _load_builtins()
    return _INFO[adapter_type]


def create(settings: AnyModel, secrets: SecretSource, context: AdapterContext) -> LlmAdapter:
    """The adapter for ``model:`` of defaults.yaml. Raises LookupError for a type without an adapter."""
    _load_builtins()
    factory = _FACTORIES.get(settings.adapter)
    if factory is None:
        raise LookupError(f"no adapter is available for {settings.adapter!r}")
    return factory(settings, secrets, context)
