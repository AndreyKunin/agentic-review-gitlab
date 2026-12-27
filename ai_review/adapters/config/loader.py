"""Loads defaults.yaml and the project file (design §4.6) into plain data, with line numbers for errors.

YAML is read with YAML 1.2 rules: only ``true``/``false`` are booleans (YAML 1.1, PyYAML's default, would read
``forks: off`` as ``False``), ``12:30`` stays text, dates stay text. Duplicate keys,
anchors/aliases and non-text keys are rejected; files are limited in size. Errors name the file, the line
and the field — never a value, which could be a secret pasted by mistake.
"""

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from importlib import resources
from pathlib import Path
from types import MappingProxyType
from typing import Any

import yaml

MAX_FILE_BYTES = 256 * 1024
MAX_DEPTH = 32
BUILTIN_DEFAULTS_SOURCE = "built-in defaults.yaml"
BUILTIN_LOCAL_DEFAULTS_SOURCE = "built-in Tier 3 defaults.yaml"

type FieldPath = tuple[str | int, ...]


def format_field(path: FieldPath) -> str:
    """('review', 'focus', 2) → 'review.focus[2]'."""
    text = ""
    for part in path:
        if isinstance(part, int):
            text += f"[{part}]"
        else:
            text += f".{part}" if text else part
    return text


@dataclass(frozen=True)
class ConfigError:
    """One problem in one configuration file."""

    source: str  # file name shown to people
    field: str  # dotted path; '' when the problem is about the whole file
    line: int | None
    message: str

    def __str__(self) -> str:
        where = self.source if self.line is None else f"{self.source} line {self.line}"
        return f"{where}: '{self.field}' {self.message}" if self.field else f"{where}: {self.message}"


class ConfigInvalid(Exception):
    """A configuration file (or the combination of files) is not valid."""

    def __init__(self, errors: Sequence[ConfigError]) -> None:
        self.errors = tuple(errors)
        super().__init__("\n".join(str(error) for error in self.errors))


@dataclass(frozen=True)
class LoadedYaml:
    """A parsed file: its data and the line of every key and list item."""

    source: str
    data: dict[str, Any]
    lines: Mapping[FieldPath, int]

    def line_of(self, path: FieldPath) -> int | None:
        """Line of ``path``, or of its nearest parent that exists in the file."""
        for end in range(len(path), 0, -1):
            line = self.lines.get(path[:end])
            if line is not None:
                return line
        return None


class _Yaml12Loader(yaml.SafeLoader):
    """SafeLoader with YAML 1.2 core-schema scalars instead of YAML 1.1's."""

    # PyYAML keeps resolvers per loader class; an own, empty table drops YAML 1.1's (filled in below).
    yaml_implicit_resolvers = {}  # noqa: RUF012


for _tag, _pattern, _first in [
    ("tag:yaml.org,2002:bool", r"^(?:true|True|TRUE|false|False|FALSE)$", "tTfF"),
    ("tag:yaml.org,2002:int", r"^[-+]?(?:0|[1-9][0-9_]*)$", "-+0123456789"),
    ("tag:yaml.org,2002:float", r"^[-+]?(?:[0-9][0-9_]*)?\.[0-9]+(?:[eE][-+]?[0-9]+)?$", "-+0123456789."),
    ("tag:yaml.org,2002:null", r"^(?:~|null|Null|NULL|)$", ["~", "n", "N", ""]),
]:
    _Yaml12Loader.add_implicit_resolver(_tag, re.compile(_pattern), list(_first))


def _invalid(source: str, line: int | None, message: str, field: str = "") -> ConfigInvalid:
    return ConfigInvalid([ConfigError(source=source, field=field, line=line, message=message)])


def _index_nodes(node: yaml.Node, source: str) -> dict[FieldPath, int]:
    """Line of every key and list item; rejects duplicate keys, aliases and non-text keys."""
    lines: dict[FieldPath, int] = {}
    seen: set[int] = set()
    stack: list[tuple[yaml.Node, FieldPath]] = [(node, ())]
    while stack:
        current, path = stack.pop()
        line = current.start_mark.line + 1
        if len(path) > MAX_DEPTH:
            raise _invalid(source, line, f"is nested more than {MAX_DEPTH} levels deep")
        if id(current) in seen:
            raise _invalid(source, line, "uses YAML anchors and aliases, which are not supported")
        seen.add(id(current))
        if isinstance(current, yaml.MappingNode):
            keys: set[str] = set()
            for key_node, value_node in current.value:
                key_line = key_node.start_mark.line + 1
                if not isinstance(key_node, yaml.ScalarNode) or key_node.tag != "tag:yaml.org,2002:str":
                    raise _invalid(source, key_line, "has a key that is not plain text", format_field(path))
                key = key_node.value
                child = (*path, key)
                if key in keys:
                    raise _invalid(source, key_line, "is set more than once", format_field(child))
                keys.add(key)
                lines[child] = key_line
                stack.append((value_node, child))
        elif isinstance(current, yaml.SequenceNode):
            for index, item in enumerate(current.value):
                child = (*path, index)
                lines[child] = item.start_mark.line + 1
                stack.append((item, child))
    return lines


def parse_yaml(text: str, source: str) -> LoadedYaml:
    """Parse one configuration file's text. Raises ConfigInvalid."""
    loader = _Yaml12Loader(text)
    try:
        node = loader.get_single_node()
        if node is None:
            raise _invalid(source, None, "is empty")
        lines = _index_nodes(node, source)
        data = loader.construct_document(node)
    except yaml.MarkedYAMLError as error:
        mark = error.problem_mark or error.context_mark
        line = mark.line + 1 if mark is not None else None
        raise _invalid(source, line, "is not valid YAML") from None
    except yaml.YAMLError:
        raise _invalid(source, None, "is not valid YAML") from None
    except RecursionError:
        raise _invalid(source, None, f"is nested more than {MAX_DEPTH} levels deep") from None
    finally:
        loader.dispose()
    if not isinstance(data, dict):
        raise _invalid(source, 1, "must be a mapping of settings (key: value)")
    return LoadedYaml(source=source, data=data, lines=MappingProxyType(lines))


def read_yaml_file(path: Path, source: str | None = None) -> LoadedYaml:
    """Read and parse a configuration file. Raises ConfigInvalid, also for unreadable files."""
    shown = source or path.name
    try:
        size = path.stat().st_size
        if size > MAX_FILE_BYTES:
            raise _invalid(shown, None, f"is larger than {MAX_FILE_BYTES // 1024} KiB")
        raw = path.read_bytes()
    except FileNotFoundError:
        raise _invalid(shown, None, "does not exist") from None
    except OSError:
        raise _invalid(shown, None, "cannot be read") from None
    return parse_text(raw, shown)


def parse_text(raw: bytes, source: str) -> LoadedYaml:
    """Parse file contents received as bytes (from disk or from GitLab)."""
    if len(raw) > MAX_FILE_BYTES:
        raise _invalid(source, None, f"is larger than {MAX_FILE_BYTES // 1024} KiB")
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise _invalid(source, None, "is not UTF-8 text") from None
    return parse_yaml(text, source)


def builtin_defaults_text() -> str:
    """The defaults.yaml template shipped in the image, as text (comments included)."""
    return resources.files("ai_review.adapters.config").joinpath("defaults.yaml").read_bytes().decode()


def builtin_defaults() -> LoadedYaml:
    """The defaults.yaml template shipped in the image (design §4.6): it chooses no model."""
    return parse_text(builtin_defaults_text().encode(), BUILTIN_DEFAULTS_SOURCE)


def builtin_local_defaults_text() -> str:
    """The Tier 3 defaults.yaml template shipped in the image, as text (comments included)."""
    return resources.files("ai_review.adapters.config").joinpath("local-defaults.yaml").read_bytes().decode()


def builtin_local_defaults() -> LoadedYaml:
    """The Tier 3 defaults.yaml template (design §9.1): local_reviews without the GitLab client id."""
    return parse_text(builtin_local_defaults_text().encode(), BUILTIN_LOCAL_DEFAULTS_SOURCE)
