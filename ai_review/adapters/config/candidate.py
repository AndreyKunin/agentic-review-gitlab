"""Checking a new defaults.yaml before it is applied, Tier 2 (design §5.4; plan step 16 part A).

``check`` is the dry run of ``PUT /v1/configuration``: the schema with lines and fields, then what starting
with the file needs — its secrets from the provider it names (``secrets``), the model adapter's variables,
and building the adapter itself. A problem names the setting or the variable and what is wrong, never a value.
``summary`` writes the changed settings in one line for the revision's history.
"""

from collections.abc import Callable, Mapping
from typing import Any

import httpx

from ai_review.adapters.config.env import EnvironmentInvalid, SecretSource, check_model_environment
from ai_review.adapters.config.loader import ConfigInvalid, parse_text
from ai_review.adapters.config.schema import DefaultsFile, validate_defaults
from ai_review.adapters.llm import registry as llm_registry
from ai_review.adapters.secrets.registry import load_service_secrets, with_secrets
from ai_review.ports.clock import Clock
from ai_review.ports.config import ConfigProblem
from ai_review.ports.secrets import SecretsUnavailable

SOURCE = "defaults.yaml"
SUMMARY_CHARS = 500


class ConfigCandidateChecker:
    def __init__(
        self,
        environ: Mapping[str, str],
        *,
        http: httpx.AsyncClient,
        clock: Clock,
        load_secrets: Callable[..., Any] = load_service_secrets,
    ) -> None:
        self._environ = environ  # the process's own environment, without secrets read from a store
        self._http = http
        self._clock = clock
        self._load_secrets = load_secrets

    async def check(self, content: bytes) -> list[ConfigProblem]:
        try:
            defaults = validate_defaults(parse_text(content, SOURCE))
        except ConfigInvalid as error:
            return [ConfigProblem(e.field, e.line, e.message) for e in error.errors]
        try:
            secrets = await self._load_secrets(defaults, self._environ)
        except SecretsUnavailable as error:
            return [
                ConfigProblem("secrets", None, f"secrets ({error.provider}): {p}") for p in error.problems
            ]
        environment = SecretSource(with_secrets(self._environ, secrets))
        problems = [
            ConfigProblem("model", None, str(e)) for e in check_model_environment(defaults, environment)
        ]
        if not problems:
            problems = self._build_adapter(defaults, environment)
        return problems

    def _build_adapter(self, defaults: DefaultsFile, secrets: SecretSource) -> list[ConfigProblem]:
        context = llm_registry.AdapterContext(http=self._http, clock=self._clock)
        try:
            llm_registry.create(defaults.model, secrets, context)
        except (EnvironmentInvalid, LookupError, ValueError) as error:
            return [
                ConfigProblem("model", None, f"the {defaults.model.adapter} adapter cannot be built: {error}")
            ]
        return []

    def summary(self, old: bytes, new: bytes) -> str:
        before, after = _flatten(_data(old)), _flatten(_data(new))
        changes = []
        for key in sorted(before.keys() | after.keys()):
            if before.get(key, _ABSENT) != after.get(key, _ABSENT):
                changes.append(f"{key}: {_show(before.get(key, _ABSENT))} → {_show(after.get(key, _ABSENT))}")
        text = "; ".join(changes) or "no setting changed"
        return text if len(text) <= SUMMARY_CHARS else text[: SUMMARY_CHARS - 1] + "…"


_ABSENT = object()


def _data(content: bytes) -> Any:
    try:
        return parse_text(content, SOURCE).data
    except ConfigInvalid:
        return {}


def _flatten(node: Any, prefix: str = "") -> dict[str, Any]:
    if isinstance(node, dict):
        found: dict[str, Any] = {}
        for key, value in node.items():
            found.update(_flatten(value, f"{prefix}.{key}" if prefix else str(key)))
        return found
    return {prefix: node}


def _show(value: Any) -> str:
    if value is _ABSENT:
        return "(not set)"
    return str(value) if not isinstance(value, list | tuple) else "[" + ", ".join(map(str, value)) + "]"
