"""``ai-review config init``: the service's defaults.yaml, written from a built-in template.

The template chooses no model (decided by the user 2026-12-08: no default adapter). This adds the one the
operator names — the adapter, its models, the connection under the same variable names Tier 1 uses
(``AI_REVIEW_MODEL_API_KEY`` …) — and the hosts that adapter calls to ``network.allowed_hosts``; everything
else, comments included, stays as the template has it. The result is validated before it is returned, so a
file this writes is one ``serve`` accepts (it still checks, at start, that the named variables are set).

A Tier 3 installation (design §9.1) has no model: its template is filled in with the GitLab OAuth client id
only.
"""

from typing import Any

import yaml
from pydantic import TypeAdapter

from ai_review.adapters.config.loader import (
    BUILTIN_DEFAULTS_SOURCE,
    BUILTIN_LOCAL_DEFAULTS_SOURCE,
    builtin_defaults_text,
    builtin_local_defaults_text,
    parse_text,
)
from ai_review.adapters.config.schema import (
    ADAPTERS,
    ModelSettings,
    static_endpoint_host,
    validate_defaults,
    validate_installation,
)
from ai_review.adapters.config.variables import API_KEY, AUTH_HOSTS, BASE_URL, PROJECT

# the variable names Tier 1 uses too; an operator may rename them in the file afterwards
CONNECTIONS: dict[str, dict[str, Any]] = {
    "anthropic": {"api_key_env": API_KEY},
    "openai": {"api_key_env": API_KEY},
    "gemini": {"api_key_env": API_KEY},
    "bedrock": {},
    "azure_openai": {"endpoint_env": BASE_URL, "api_key_env": API_KEY},
    "vertex": {"project_env": PROJECT},
    "openai_compatible": {"base_url_env": BASE_URL, "api_key_env": API_KEY},
}

# what each adapter needs beyond its models (option → why)
NEEDS: dict[str, dict[str, str]] = {
    "bedrock": {"region": "the AWS region of Bedrock"},
    "vertex": {"region": "the Vertex AI location, e.g. europe-west4, or global"},
    "azure_openai": {"endpoint_host": f"the host of {BASE_URL}, e.g. myresource.openai.azure.com"},
    "openai_compatible": {
        "endpoint_host": f"the host of {BASE_URL}",
        "context_window": "the served model's context window, in tokens",
    },
}

OPTION_NAMES = {
    "region": "--region",
    "endpoint_host": "--endpoint-host",
    "context_window": "--context-window",
}

MODEL_MARKER = "# ── Outbound hosts besides GitLab"
CLIENT_ID_LINE = "    gitlab_client_id:  "
HOSTS_LINE = "  allowed_hosts: []\n"


class InitProblem(ValueError):
    """The options do not describe a usable model section; the message says which option and why."""


def model_section(
    adapter: str,
    model: str,
    verifier_model: str | None = None,
    *,
    region: str | None = None,
    endpoint_host: str | None = None,
    context_window: int | None = None,
) -> tuple[dict[str, Any], list[str]]:
    """The ``model`` section, and the hosts besides the one the section itself implies."""
    if adapter not in ADAPTERS:
        raise InitProblem(f"--adapter must be one of: {', '.join(ADAPTERS)}")
    given: dict[str, object] = {
        "region": region,
        "endpoint_host": endpoint_host,
        "context_window": context_window,
    }
    needed = NEEDS.get(adapter, {})
    for name, why in needed.items():
        if given[name] is None:
            raise InitProblem(f"{OPTION_NAMES[name]} is required for the {adapter} adapter: {why}")
    for name, value in given.items():
        if value is not None and name not in needed:
            raise InitProblem(f"{OPTION_NAMES[name]} does not apply to the {adapter} adapter")
    connection = dict(CONNECTIONS[adapter])
    if region is not None:  # Vertex AI calls its region a location
        connection["location" if adapter == "vertex" else "region"] = region
    if context_window is not None:
        connection["capabilities"] = {"tool_calling": True, "context_window_tokens": context_window}
    section: dict[str, Any] = {
        "adapter": adapter,
        "model": model,
        "verifier_model": verifier_model or model,
        "connection": connection,
        "max_concurrency_per_review": 4,
    }
    hosts = [endpoint_host] if endpoint_host else []
    hosts += [host.format(region=region) for host in AUTH_HOSTS.get(adapter, ())]
    return section, hosts


def installation_file(
    adapter: str,
    model: str,
    verifier_model: str | None = None,
    *,
    region: str | None = None,
    endpoint_host: str | None = None,
    context_window: int | None = None,
) -> str:
    """The template with the model section and its hosts; validated (raises ConfigInvalid otherwise)."""
    section, extra_hosts = model_section(
        adapter,
        model,
        verifier_model,
        region=region,
        endpoint_host=endpoint_host,
        context_window=context_window,
    )
    template = builtin_defaults_text()
    if template.count(MODEL_MARKER) != 1 or template.count(HOSTS_LINE) != 1:
        raise RuntimeError(f"the {BUILTIN_DEFAULTS_SOURCE} has changed: config init cannot fill it in")
    # the endpoint as the validator computes it from the section, then the ones the options gave
    endpoint = static_endpoint_host(TypeAdapter(ModelSettings).validate_python(section))
    hosts = list(dict.fromkeys(host for host in (endpoint, *extra_hosts) if host))
    block = yaml.safe_dump({"model": section}, sort_keys=False, default_flow_style=False)
    listed = "".join(f"    - {host}\n" for host in hosts)
    text = template.replace(MODEL_MARKER, f"{block}\n{MODEL_MARKER}")
    text = text.replace(HOSTS_LINE, f"  allowed_hosts:\n{listed}")
    validate_defaults(parse_text(text.encode(), "defaults.yaml"))
    return text


def local_installation_file(gitlab_client_id: str) -> str:
    """The Tier 3 template with the GitLab OAuth client id; validated (raises ConfigInvalid otherwise)."""
    template = builtin_local_defaults_text()
    if template.count(CLIENT_ID_LINE) != 1:
        raise RuntimeError(f"the {BUILTIN_LOCAL_DEFAULTS_SOURCE} has changed: config init cannot fill it in")
    value = yaml.safe_dump(gitlab_client_id, default_style='"').strip().removesuffix("...").strip()
    text = template.replace(CLIENT_ID_LINE, f"    gitlab_client_id: {value}  ", 1)
    validate_installation(parse_text(text.encode(), "defaults.yaml"))
    return text
