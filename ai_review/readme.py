"""The root README's generated and included parts (design §11).

The README is hand-written except between marker pairs::

    <!-- generated:env-vars start -->
    …replaced on every run…
    <!-- generated:env-vars end -->

``render`` fills every region from the code (settings schema, environment variables, adapter metadata, the
CLI, the message catalogue, the OpenAPI document) or from a repository file shipped with the product (the
component, the chart's values, the Compose bundle, the built-in ``defaults.yaml``). Text outside the
markers is never touched; running it twice gives the same file. Every region must be in the README exactly
once, and anything that has no description — a setting, a variable, a command, an option, a message, an
endpoint — stops the generator with its name, so nothing can be added without documentation.

No network, no secrets: only the code and files of the repository are read; never an environment value.
``openapi.json`` (the service's full OpenAPI document) is written beside the README.
"""

import argparse
import functools
import json
import re
import types
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any, Literal, Union, get_args, get_origin

import annotated_types
import yaml
from pydantic import AfterValidator, BaseModel, PlainValidator
from pydantic.fields import FieldInfo

from ai_review.adapters.config import schema
from ai_review.adapters.config.env import ENV_VARS, Role, Tier
from ai_review.adapters.config.loader import builtin_defaults
from ai_review.adapters.llm import registry
from ai_review.application.user_messages import CATALOGUE, MESSAGE_HELP

README = "README.md"
OPENAPI = "openapi.json"

INCLUDED = {  # region → (repository file, code block language)
    "file-component": ("templates/ai-review.yml", "yaml"),
    "file-helm-values": ("deploy/helm/ai-review/values.yaml", "yaml"),
    "file-compose": ("deploy/compose/compose.yaml", "yaml"),
    "file-env-example": ("deploy/compose/.env.example", "sh"),
    "file-defaults": ("ai_review/adapters/config/defaults.yaml", "yaml"),
}

_MARKER = re.compile(r"<!-- generated:([a-z0-9-]+) (start|end) -->")


class DocsError(Exception):
    """Something the README cannot be generated without; the message names it."""


# ── text helpers ─────────────────────────────────────────────────────────────


def _cell(text: str) -> str:
    """Text for one Markdown table cell: one line, no column break, no HTML. Inside `code` only the column
    separator is escaped: a code span shows entities as they are written."""
    parts = " ".join(text.split()).replace("|", "\\|").split("`")
    for index in range(0, len(parts), 2):  # outside code spans
        parts[index] = parts[index].replace("<", "&lt;").replace(">", "&gt;")
    return "`".join(parts)


def _table(header: Sequence[str], rows: Sequence[Sequence[str]]) -> str:
    lines = ["| " + " | ".join(header) + " |", "|" + "---|" * len(header)]
    lines += ["| " + " | ".join(row) + " |" for row in rows]
    return "\n".join(lines)


def _code(text: str) -> str:
    return f"`{text}`"


# ── settings (schema.py) ─────────────────────────────────────────────────────

_VALIDATED_TEXT: dict[Callable[..., Any], str] = {
    schema._text: "text",
    schema._token: "word (no spaces)",
    schema._env_name: "environment variable name",
    schema._hostname: "host name",
    schema._pattern: "path pattern",
    schema._base_url: "URL",
    schema._absolute_path: "absolute path",
    schema._store_path: "path",
    schema._region: "AWS region",
    schema._location: "Google Cloud location",
    schema._resets_at: 'UTC time, quoted: "HH:MMZ"',
    schema._instructions: f"text, at most {schema.MAX_INSTRUCTIONS_CHARS} characters",
    schema._diff_tokens: "`auto` or a whole number > 0",
}


def _flat(metadata: Sequence[Any]) -> Iterator[Any]:
    """Constraints, also those of a ``Field(...)`` nested in ``Annotated`` (pydantic keeps it whole there)."""
    for item in metadata:
        if isinstance(item, FieldInfo):
            yield from _flat(item.metadata)
        else:
            yield item


def _number(metadata: Sequence[Any]) -> str:
    low = high = None
    for item in _flat(metadata):
        if isinstance(item, annotated_types.Gt):
            low = f"> {item.gt}"
        elif isinstance(item, annotated_types.Ge):
            low = f"≥ {item.ge}"
        elif isinstance(item, annotated_types.Le):
            high = f"≤ {item.le}"
    bounds = ", ".join(bound for bound in (low, high) if bound)
    return f"whole number {bounds}".strip()


def _type(annotation: Any, metadata: Sequence[Any] = ()) -> str:
    """How a setting's value is written, from its annotation; unknown validators are an error."""
    origin = get_origin(annotation)
    if origin is Annotated:
        base, *more = get_args(annotation)
        return _type(base, [*metadata, *more])
    for item in metadata:
        if isinstance(item, AfterValidator | PlainValidator):
            if item.func not in _VALIDATED_TEXT:
                raise DocsError(
                    f"settings: no README wording for the value type checked by {item.func.__name__}"
                )
            return _VALIDATED_TEXT[item.func]
    if origin in (Union, types.UnionType):
        options = [arg for arg in get_args(annotation) if arg is not type(None)]
        if len(options) == 1:
            return _type(options[0], metadata)
        if all(isinstance(o, type) and issubclass(o, BaseModel) for o in options):
            return "section"
        return " or ".join(_type(option) for option in options)
    if origin is Literal:
        return "one of " + ", ".join(_code(json.dumps(value)) for value in get_args(annotation))
    if origin is tuple:
        return "list of " + _type(get_args(annotation)[0])
    if annotation is bool:
        return "`true` or `false`"
    if annotation is int:
        return _number(metadata)
    if annotation is str:
        return "text"
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return "section"
    raise DocsError(f"settings: no README wording for the type {annotation!r}")


def _model_of(annotation: Any) -> type[BaseModel] | None:
    """The settings section an annotation holds (also inside Optional and a list), if any."""
    origin = get_origin(annotation)
    if origin is Annotated:
        return _model_of(get_args(annotation)[0])
    if origin in (Union, types.UnionType):
        found = [m for arg in get_args(annotation) if (m := _model_of(arg)) is not None]
        return found[0] if len(found) == 1 else None
    if origin is tuple:  # a list of sections: components[]
        return _model_of(get_args(annotation)[0])
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return annotation
    return None


def _is_list(annotation: Any) -> bool:
    origin = get_origin(annotation)
    if origin in (Union, types.UnionType):
        return any(_is_list(arg) for arg in get_args(annotation) if arg is not type(None))
    return origin is tuple


@dataclass(frozen=True)
class Setting:
    path: str
    field: FieldInfo

    @property
    def description(self) -> str:
        return self.field.description or ""


def settings(model: type[BaseModel], prefix: str = "", *, where: str) -> Iterator[Setting]:
    """Every setting of a section, depth first; a setting without a description is an error."""
    for name, field in model.model_fields.items():
        path = f"{prefix}{name}"
        if not (field.description or "").strip():
            raise DocsError(f"{where}: the setting {path} has no description")
        yield Setting(path, field)
        section = _model_of(field.annotation)
        if section is not None:
            child = f"{path}[]." if _is_list(field.annotation) else f"{path}."
            yield from settings(section, child, where=where)


def _default_of(data: Any, path: str) -> str:
    for part in path.split("."):
        if not isinstance(data, dict) or part not in data:
            return "—"
        data = data[part]
    if isinstance(data, dict):
        return ""
    return _cell(_code(json.dumps(data, ensure_ascii=False) if not isinstance(data, str) else data))


def _project_paths() -> set[str]:
    return {setting.path for setting in settings(schema.ProjectFile, where="ai-review-rules.yaml")}


def defaults_reference() -> str:
    """defaults.yaml: every setting except the model connection (per adapter, below)."""
    data = builtin_defaults().data
    project = _project_paths()
    rows = []
    for setting in settings(schema.DefaultsFile, where="defaults.yaml"):
        if setting.path == "model":
            rows.append(_row(setting, "section", data, project))
            rows += _model_rows(data, project)
            continue
        rows.append(_row(setting, _type(setting.field.annotation, setting.field.metadata), data, project))
    return _table(["Setting", "Value", "Built-in default", "Project may set", "Description"], rows)


def _row(setting: Setting, kind: str, data: Any, project: set[str]) -> list[str]:
    return [
        _code(setting.path),
        _cell(kind),
        _default_of(data, setting.path) if kind != "section" else "",
        "yes" if setting.path in project else "—",
        _cell(setting.description),
    ]


def _model_rows(data: Any, project: set[str]) -> list[list[str]]:
    """The model section's settings shared by every adapter; ``connection`` is per adapter."""
    base = schema.AnthropicModel
    rows = []
    for name, field in base.model_fields.items():
        setting = Setting(f"model.{name}", field)
        if not setting.description.strip():
            raise DocsError(f"defaults.yaml: the setting {setting.path} has no description")
        if name == "adapter":
            kind = "one of " + ", ".join(_code(json.dumps(a)) for a in schema.ADAPTERS)
            rows.append(_row(setting, kind, data, project))
        elif name == "connection":
            rows.append(
                [_code("model.connection"), "section", "", "—", "The chosen adapter's settings: see below."]
            )
        else:
            rows.append(_row(setting, _type(field.annotation, field.metadata), data, project))
    return rows


def project_reference() -> str:
    rows = [
        [_code(s.path), _cell(_type(s.field.annotation, s.field.metadata)), _cell(s.description)]
        for s in settings(schema.ProjectFile, where="ai-review-rules.yaml")
    ]
    return _table(["Setting", "Value", "Description"], rows)


# ── model adapters (schema.py, adapters/llm) ─────────────────────────────────

_MODELS: dict[str, type[BaseModel]] = {
    get_args(model.model_fields["adapter"].annotation)[0]: model
    for model in (
        schema.AnthropicModel,
        schema.OpenAIModel,
        schema.GeminiModel,
        schema.BedrockModel,
        schema.AzureOpenAIModel,
        schema.VertexModel,
        schema.OpenAICompatibleModel,
    )
}


def adapter_settings() -> str:
    """Per adapter: credentials, then its ``model.connection`` settings."""
    parts = []
    for adapter in schema.ADAPTERS:
        info = registry.info(adapter)
        connection = _model_of(_MODELS[adapter].model_fields["connection"].annotation)
        assert connection is not None
        rows = [
            [
                _code(s.path),
                _cell(_type(s.field.annotation, s.field.metadata)),
                "no" if not s.field.is_required() else "yes",
                _cell(s.description),
            ]
            for s in settings(connection, "model.connection.", where=f"defaults.yaml ({adapter})")
        ]
        parts.append(
            f"#### `{adapter}`\n\nCredentials: {_cell(info.credentials)}.\n\n"
            + _table(["Setting", "Value", "Required", "Description"], rows)
        )
    return "\n\n".join(parts)


def adapter_hosts() -> str:
    rows = []
    for adapter in schema.ADAPTERS:
        info = registry.info(adapter)
        if not info.typical_hosts:
            raise DocsError(f"adapter {adapter}: no typical hosts")
        rows.append(
            [
                _code(adapter),
                " · ".join(_cell(host) for host in info.typical_hosts),
                " · ".join(_cell(host) for host in info.auth_hosts) or "—",
            ]
        )
    return _table(["Adapter", "Model API", "Also, for keyless authentication"], rows)


# ── environment variables (env.py) ───────────────────────────────────────────

_TIERS = {Tier.ONE: "1", Tier.TWO: "2", Tier.BOTH: "1 and 2", Tier.LOCAL: "developer machines"}
_ROLES = {
    Role.RUN: "`run`",
    Role.SUBMIT: "`submit`",
    Role.SERVE: "`serve`",
    Role.ADMIN: "`admin`",
    Role.OFFLINE: "`config`",
}


def env_vars() -> str:
    rows = []
    for var in ENV_VARS:
        if not var.description.strip():
            raise DocsError(f"environment variable {var.name} has no description")
        rows.append(
            [
                _code(var.name),
                _TIERS[var.tier],
                ", ".join(_ROLES[role] for role in sorted(var.required_for)) or "—",
                "yes" if var.secret else "—",
                _code(var.default) if var.default is not None else "—",
                _cell(var.description),
            ]
        )
    return _table(["Variable", "Tier", "Required by", "Secret", "Default", "Description"], rows)


# ── commands (cli.py) ────────────────────────────────────────────────────────

INTERNAL_COMMANDS = ("review-process", "question-process")
HELP_WIDTH = 100


def _subcommands(parser: argparse.ArgumentParser) -> dict[str, argparse.ArgumentParser]:
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            return {n: p for n, p in action.choices.items() if n not in INTERNAL_COMMANDS}
    return {}


def _fixed_help(parser: argparse.ArgumentParser) -> str:
    """The help text, independent of the terminal (width, colour)."""
    parser.formatter_class = lambda prog: argparse.HelpFormatter(prog, width=HELP_WIDTH)
    if hasattr(parser, "color"):
        parser.color = False
    return parser.format_help().rstrip()


def _check_documented(parser: argparse.ArgumentParser, name: str, top: bool) -> None:
    if not (parser.description or "").strip():
        raise DocsError(f"command `{name}` has no description")
    if top and "Exit codes:" not in (parser.epilog or ""):
        raise DocsError(f"command `{name}` does not list its exit codes (epilog 'Exit codes: …')")
    for action in parser._actions:
        if isinstance(action, argparse._HelpAction | argparse._VersionAction | argparse._SubParsersAction):
            continue
        if not (action.help or "").strip() or action.help == argparse.SUPPRESS:
            raise DocsError(
                f"command `{name}`: the option {'/'.join(action.option_strings) or action.dest} has no help"
            )


def commands(parser: argparse.ArgumentParser) -> str:
    """Every command's help text, as ``ai-review … --help`` prints it."""
    parts = [f"```text\n{_fixed_help(parser)}\n```"]

    def walk(node: argparse.ArgumentParser, name: str, top: bool) -> None:
        _check_documented(node, name, top)
        parts.append(f"#### `{name}`\n\n```text\n{_fixed_help(node)}\n```")
        for child_name, child in _subcommands(node).items():
            walk(child, f"{name} {child_name}", False)

    for name, sub in _subcommands(parser).items():
        walk(sub, f"ai-review {name}", True)
    return "\n\n".join(parts)


# ── API (http/app.py) ────────────────────────────────────────────────────────


def api(document: dict[str, Any]) -> str:
    rows = []
    for path, operations in document["paths"].items():
        for method, operation in operations.items():
            where = f"{method.upper()} {path}"
            purpose = (operation.get("description") or "").strip().split("\n\n")[0]
            if not purpose:
                raise DocsError(f"API {where} has no description")
            auth = operation.get("x-authentication")
            if not auth:
                raise DocsError(f"API {where} does not say how it is authenticated (x-authentication)")
            rows.append([method.upper(), _code(path), _cell(purpose), _cell(auth)])
    return _table(["Method", "Path", "What it does", "Authentication"], rows)


# ── messages (application/user_messages.py) ──────────────────────────────────

_PLACEHOLDER = re.compile(r"\{(\w+)\}")


def messages() -> str:
    rows = []
    for message_id, text in CATALOGUE.items():
        if message_id not in MESSAGE_HELP:
            raise DocsError(f"message {message_id} has no explanation in MESSAGE_HELP")
        meaning, action = MESSAGE_HELP[message_id]
        shown = _PLACEHOLDER.sub(lambda match: f"<{match.group(1)}>", text)  # escaped by _cell
        rows.append([_code(message_id), _cell(shown), _cell(meaning), _cell(action)])
    unknown = sorted(set(MESSAGE_HELP) - set(CATALOGUE))
    if unknown:
        raise DocsError(f"MESSAGE_HELP explains messages that do not exist: {', '.join(unknown)}")
    return _table(["Id", "Message", "What it means", "What to do"], rows)


# ── the CI component's inputs (templates/ai-review.yml) ─────────────────────


def component_inputs(root: Path) -> str:
    spec = next(yaml.safe_load_all(_read(root, "templates/ai-review.yml")))
    rows = []
    for name, field in spec["spec"]["inputs"].items():
        if not str(field.get("description", "")).strip():
            raise DocsError(f"component input {name} has no description")
        default = field.get("default")
        shown = _code(json.dumps(default) if not isinstance(default, str) else default)
        rows.append([_code(name), _cell(shown), _cell(field["description"])])
    return _table(["Input", "Default", "Description"], rows)


# ── putting it together ─────────────────────────────────────────────────────


def _read(root: Path, relative: str) -> str:
    path = root / relative
    try:
        return path.read_bytes().decode("utf-8")
    except FileNotFoundError:
        raise DocsError(f"{relative} not found in {root}") from None


def openapi_document() -> dict[str, Any]:
    from ai_review.http.app import openapi_document as build  # the web stack only when asked

    return build()


def openapi_text() -> str:
    return json.dumps(openapi_document(), indent=2, ensure_ascii=False) + "\n"


def regions(root: Path, parser: argparse.ArgumentParser) -> dict[str, Callable[[], str]]:
    found: dict[str, Callable[[], str]] = {
        "env-vars": env_vars,
        "settings-defaults": defaults_reference,
        "settings-project": project_reference,
        "adapter-settings": adapter_settings,
        "adapter-hosts": adapter_hosts,
        "component-inputs": lambda: component_inputs(root),
        "commands": lambda: commands(parser),
        "api": lambda: api(openapi_document()),
        "messages": messages,
    }
    for name, (relative, language) in INCLUDED.items():
        found[name] = functools.partial(_included, root, relative, language)
    return found


def _included(root: Path, relative: str, language: str) -> str:
    return f"```{language}\n{_read(root, relative).rstrip()}\n```"


def render(text: str, root: Path, parser: argparse.ArgumentParser) -> str:
    """The README with every region regenerated; raises DocsError naming what is wrong."""
    makers = regions(root, parser)
    out: list[str] = []
    position = 0
    seen: list[str] = []
    markers = list(_MARKER.finditer(text))
    if len(markers) % 2:
        raise DocsError("README: a region marker has no partner")
    for start, end in zip(markers[::2], markers[1::2], strict=True):
        name = start.group(1)
        if start.group(2) != "start" or end.group(2) != "end" or end.group(1) != name:
            raise DocsError(f"README: region {name} is not closed by its own end marker")
        if name not in makers:
            raise DocsError(f"README: unknown region {name}")
        if name in seen:
            raise DocsError(f"README: region {name} appears twice")
        seen.append(name)
        out += [text[position : start.end()], "\n", makers[name](), "\n"]
        position = end.start()
    out.append(text[position:])
    missing = [name for name in makers if name not in seen]
    if missing:
        raise DocsError(f"README: missing region(s) {', '.join(missing)}")
    return "".join(out)


@dataclass(frozen=True)
class Outcome:
    stale: tuple[str, ...]  # files that differ from what the code gives


def readme(root: Path, parser: argparse.ArgumentParser, *, check: bool) -> Outcome:
    """Regenerate README.md and openapi.json in ``root``; with ``check`` only compare them."""
    wanted = {
        README: render(_read(root, README), root, parser),
        OPENAPI: openapi_text(),
    }
    stale = []
    for name, content in wanted.items():
        path = root / name
        current = path.read_bytes().decode("utf-8") if path.exists() else None
        if current != content:
            stale.append(name)
            if not check:
                path.write_bytes(content.encode("utf-8"))
    return Outcome(tuple(stale))


def add_parser(commands_action: Any) -> None:
    docs = commands_action.add_parser(
        "docs",
        help="Regenerate the README's reference parts (developers).",
        description="Documentation generated from the code. Run it in a checkout of the repository.",
        epilog="Exit codes: 0 up to date (or written), 1 out of date (--check), 2 a problem, e.g. a setting "
        "without a description.",
    )
    actions = docs.add_subparsers(dest="docs_command", required=True, metavar="SUBCOMMAND")
    readme_parser = actions.add_parser(
        "readme",
        help="Regenerate README.md and openapi.json.",
        description="Replace every generated region of README.md and write openapi.json; text outside the "
        "region markers is never changed. Reads only the repository: no network, no environment values.",
    )
    readme_parser.add_argument(
        "--check", action="store_true", help="Only compare: exit 1 and name the files that are out of date."
    )
    readme_parser.add_argument(
        "--root", type=Path, default=Path(), help="The repository checkout; default: the current directory."
    )
