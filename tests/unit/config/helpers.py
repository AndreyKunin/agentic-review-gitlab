"""Helpers for the configuration tests."""

import copy
from pathlib import Path
from typing import Any

import yaml

from ai_review.adapters.config.loader import FieldPath, LoadedYaml, builtin_defaults, parse_yaml

REPO = Path(__file__).resolve().parents[3]

DELETE = object()


def defaults_data() -> dict[str, Any]:
    """A fresh, editable copy of the built-in defaults."""
    return copy.deepcopy(builtin_defaults().data)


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
