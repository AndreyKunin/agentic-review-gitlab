"""Helpers for the configuration tests."""

import copy
import re
from pathlib import Path
from typing import Any

import yaml

from ai_review.adapters.config.loader import FieldPath, LoadedYaml, builtin_defaults, parse_yaml

REPO = Path(__file__).resolve().parents[3]
DESIGN = REPO / "docs" / "review-plugin-design.md"
PROPOSAL = REPO / "docs" / "review-plugin.md"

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


def yaml_block_after(markdown_file: Path, marker: str) -> str:
    """The first ```yaml block after ``marker`` in a document."""
    text = markdown_file.read_text(encoding="utf-8")
    start = text.index(marker)
    match = re.search(r"```yaml\n(.*?)```", text[start:], re.DOTALL)
    assert match, f"no yaml block after {marker!r} in {markdown_file.name}"
    return match.group(1)
