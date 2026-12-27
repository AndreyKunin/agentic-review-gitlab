"""Helpers for the configuration tests."""

import copy
from pathlib import Path
from typing import Any

import yaml

from ai_review.adapters.config.loader import (
    FieldPath,
    LoadedYaml,
    builtin_defaults,
    builtin_local_defaults,
    parse_yaml,
)

REPO = Path(__file__).resolve().parents[3]

DELETE = object()


# The built-in defaults.yaml is a template that chooses no model: every installation adds its own. The tests
# add this one (any adapter would do; most tests never call a model).
TEST_MODEL: dict[str, Any] = {
    "adapter": "anthropic",
    "model": "claude-sonnet-5-5",
    "verifier_model": "claude-sonnet-5-5",
    "connection": {"api_key_env": "ANTHROPIC_API_KEY"},
    "max_concurrency_per_review": 4,
}
TEST_MODEL_HOST = "api.anthropic.com"


def template_data() -> dict[str, Any]:
    """A fresh, editable copy of the built-in template, without a model."""
    return copy.deepcopy(builtin_defaults().data)


def defaults_data() -> dict[str, Any]:
    """A complete installation file: the built-in template plus the test model and its host."""
    template = template_data()
    data = {"version": template.pop("version"), "model": copy.deepcopy(TEST_MODEL), **template}
    data["network"]["allowed_hosts"] = [TEST_MODEL_HOST]
    return data


# A GitLab OAuth application's client id: 64 hexadecimal characters, public (design §5.9)
TEST_CLIENT_ID = "3f6b0c2d" * 8


def local_defaults_data() -> dict[str, Any]:
    """A complete Tier 3 installation file: the built-in Tier 3 template with the test client id."""
    data = copy.deepcopy(builtin_local_defaults().data)
    data["local_reviews"]["mcp"]["gitlab_client_id"] = TEST_CLIENT_ID
    return data


def complete_defaults() -> LoadedYaml:
    """``defaults_data()`` as a loaded file, ready for validate_defaults."""
    return to_doc(defaults_data())


def to_doc(data: dict[str, Any], source: str = "defaults.yaml") -> LoadedYaml:
    """Write ``data`` as YAML and read it back, so errors carry real line numbers."""
    return parse_yaml(yaml.safe_dump(data, sort_keys=False), source)


def changed(data: dict[str, Any], path: FieldPath, value: object) -> dict[str, Any]:
    """A copy of ``data`` with ``path`` set to ``value`` (or removed when value is DELETE)."""
    result = copy.deepcopy(data)
    target: Any = result
    for key in path[:-1]:
        target = target[key]
    if value is DELETE:
        del target[path[-1]]
    else:
        target[path[-1]] = value
    return result
