"""Tier 1: the installation's settings from GitLab CI/CD variables (decided by the user 2026-12-08).

A Tier 1 job has no settings file. It starts from the built-in settings (``defaults.yaml``, the template that
chooses no model), adds the model the variables choose and applies the few other installation settings a CI
job uses. Projects still change the review and gate settings in their own ``ai-review-rules.yaml``.

Variables (all ``AI_REVIEW_``):

- ``MODEL_ADAPTER``, ``MODEL`` — required; ``VERIFIER_MODEL``, ``TRIAGE_MODEL`` — default ``MODEL``.
- The connection, by adapter (``CONNECTION_VARIABLES``): ``MODEL_API_KEY``, ``MODEL_BASE_URL``,
  ``MODEL_REGION``, ``MODEL_PROJECT``, ``MODEL_CONTEXT_WINDOW``. A variable the adapter needs and is not set,
  or one that does not apply to it, is an error that names the variable.
- ``MAX_CONCURRENCY``, ``MAX_INPUT_TOKENS``, ``MAX_OUTPUT_TOKENS``, ``MAX_WORKSPACE_MB`` — optional limits.

The model endpoint's host and the hosts a keyless sign-in calls go into ``network.allowed_hosts`` by
themselves. Adding the AI review jobs is the project's choice to be reviewed: ``projects.enabled_by_default``
is true, and a project may still switch itself off with ``enabled: false``.
"""

import contextlib
import copy
import dataclasses
from collections.abc import Mapping
from typing import Any
from urllib.parse import urlsplit

from pydantic import TypeAdapter

from ai_review.adapters.config.env import EnvError, EnvironmentInvalid
from ai_review.adapters.config.loader import ConfigInvalid, builtin_defaults
from ai_review.adapters.config.schema import (
    DefaultsFile,
    ModelSettings,
    static_endpoint_host,
    validate_defaults,
)

API_KEY = "AI_REVIEW_MODEL_API_KEY"
BASE_URL = "AI_REVIEW_MODEL_BASE_URL"
REGION = "AI_REVIEW_MODEL_REGION"
PROJECT = "AI_REVIEW_MODEL_PROJECT"
CONTEXT_WINDOW = "AI_REVIEW_MODEL_CONTEXT_WINDOW"

# adapter → (required, optional) connection variables
CONNECTION_VARIABLES: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "anthropic": ((API_KEY,), (BASE_URL,)),
    "openai": ((API_KEY,), (BASE_URL,)),
    "gemini": ((API_KEY,), (BASE_URL,)),
    "bedrock": ((REGION,), (BASE_URL,)),
    "azure_openai": ((BASE_URL,), (API_KEY,)),
    "vertex": ((PROJECT, REGION), (BASE_URL,)),
    "openai_compatible": ((BASE_URL, CONTEXT_WINDOW), (API_KEY,)),
}

# keyless sign-ins call these hosts besides the model endpoint
AUTH_HOSTS: dict[str, tuple[str, ...]] = {
    "bedrock": ("sts.{region}.amazonaws.com",),
    "vertex": ("oauth2.googleapis.com", "sts.googleapis.com", "iamcredentials.googleapis.com"),
}

# a setting the variables fill → the variable to name when the setting's value is refused
SOURCES = {
    "model.model": "AI_REVIEW_MODEL",
    "model.verifier_model": "AI_REVIEW_VERIFIER_MODEL",
    "model.triage_model": "AI_REVIEW_TRIAGE_MODEL",
    "model.connection.base_url": BASE_URL,
    "model.connection.region": REGION,
    "model.connection.location": REGION,
}

LIMITS = (  # variable → (section, key) of the settings
    ("AI_REVIEW_MAX_CONCURRENCY", ("model", "max_concurrency_per_review")),
    ("AI_REVIEW_MAX_INPUT_TOKENS", ("budget", "per_review", "max_input_tokens")),
    ("AI_REVIEW_MAX_OUTPUT_TOKENS", ("budget", "per_review", "max_output_tokens")),
    ("AI_REVIEW_MAX_WORKSPACE_MB", ("review_process", "max_workspace_mb")),
)


def _connection(adapter: str, values: Mapping[str, str]) -> dict[str, Any]:
    """The ``model.connection`` section: values that are settings, names of the variables that hold secrets
    or the endpoint (the adapter reads those itself)."""
    connection: dict[str, Any] = {}
    if adapter in {"anthropic", "openai", "gemini"}:
        connection["api_key_env"] = API_KEY
    if adapter == "bedrock":
        connection["region"] = values[REGION]
    if adapter == "vertex":
        connection["project_env"] = PROJECT
        connection["location"] = values[REGION]
    if adapter == "azure_openai":
        connection["endpoint_env"] = BASE_URL
    if adapter == "openai_compatible":
        connection["base_url_env"] = BASE_URL
        window = int(values[CONTEXT_WINDOW])
        connection["capabilities"] = {"tool_calling": True, "context_window_tokens": window}
    if adapter in {"azure_openai", "openai_compatible"} and values.get(API_KEY):
        connection["api_key_env"] = API_KEY
    if adapter in {"anthropic", "openai", "gemini", "bedrock", "vertex"} and values.get(BASE_URL):
        connection["base_url"] = values[BASE_URL]
    return connection


def settings_from_variables(environ: Mapping[str, str], *, need_key: bool = True) -> DefaultsFile:
    """The Tier 1 installation's settings; EnvironmentInvalid names every variable that is wrong.
    ``need_key=False`` (``config show``): the API key may be absent, as it is no setting."""
    values = {name: value for name, value in environ.items() if value != ""}
    errors = [
        EnvError(name, "is not set")
        for name in ("AI_REVIEW_MODEL_ADAPTER", "AI_REVIEW_MODEL")
        if name not in values
    ]
    numbers = (CONTEXT_WINDOW, *(name for name, _ in LIMITS))
    errors += [
        EnvError(name, "must be a whole number above 0")
        for name in numbers
        if name in values and not (values[name].isdigit() and int(values[name]) > 0)
    ]
    adapter = values.get("AI_REVIEW_MODEL_ADAPTER", "")
    if adapter and adapter not in CONNECTION_VARIABLES:
        choices = ", ".join(CONNECTION_VARIABLES)
        errors.append(EnvError("AI_REVIEW_MODEL_ADAPTER", f"must be one of: {choices}"))
    if errors:
        raise EnvironmentInvalid(errors)
    model = values["AI_REVIEW_MODEL"]
    required, optional = CONNECTION_VARIABLES[adapter]
    errors = [
        EnvError(name, f"is not set (needed by the {adapter} adapter)")
        for name in required
        if name not in values and (need_key or name != API_KEY)
    ]
    every = {name for needed, extra in CONNECTION_VARIABLES.values() for name in (*needed, *extra)}
    errors += [
        EnvError(name, f"does not apply to the {adapter} adapter")
        for name in sorted(every - {*required, *optional})
        if name in values
    ]
    if errors:
        raise EnvironmentInvalid(errors)
    section: dict[str, Any] = {
        "adapter": adapter,
        "model": model,
        "verifier_model": values.get("AI_REVIEW_VERIFIER_MODEL", model),
        "connection": _connection(adapter, values),
        "max_concurrency_per_review": 4,
    }
    if "AI_REVIEW_TRIAGE_MODEL" in values:
        section["triage_model"] = values["AI_REVIEW_TRIAGE_MODEL"]
    template = builtin_defaults()
    data = copy.deepcopy(template.data)
    data["model"] = section
    for name, path in LIMITS:
        if name in values:
            node = data
            for key in path[:-1]:
                node = node[key]
            node[path[-1]] = int(values[name])
    data["projects"]["enabled_by_default"] = True
    data["network"]["allowed_hosts"] = _hosts(adapter, values, section)
    try:
        return validate_defaults(dataclasses.replace(template, data=data))
    except ConfigInvalid as invalid:  # a value the settings refuse, e.g. a region that is not one
        # a host made from a refused value is refused too: name the value only
        named = [
            error for error in invalid.errors if not error.field.startswith("network.")
        ] or invalid.errors
        sources = dict(SOURCES)
        if "AI_REVIEW_VERIFIER_MODEL" not in values:  # it took the review model's id
            sources["model.verifier_model"] = "AI_REVIEW_MODEL"
        found = [EnvError(sources.get(error.field, error.field), error.message) for error in named]
        raise EnvironmentInvalid(list(dict.fromkeys(found))) from None


def _hosts(adapter: str, values: Mapping[str, str], section: dict[str, Any]) -> list[str]:
    hosts: list[str | None] = []
    with contextlib.suppress(ValueError):  # validate_defaults reports it
        hosts.append(static_endpoint_host(TypeAdapter(ModelSettings).validate_python(section)))
    if BASE_URL in values:
        hosts.append(urlsplit(values[BASE_URL]).hostname)
    region = values.get(REGION, "")
    hosts += [host.format(region=region) for host in AUTH_HOSTS.get(adapter, ())]
    return list(dict.fromkeys(host for host in hosts if host))
