"""submit_* tools that end a step (design §4.3): the step's output schema, checked before it is accepted.

A step's output is a pydantic model (``extra="forbid"``). The schema sent to the model is the model's JSON
schema made portable: every provider's tool format accepts it (Gemini takes only a subset of JSON Schema),
so references are inlined and ``title``, ``default``, ``additionalProperties``, ``examples`` and ``$defs`` are
dropped, ``const`` becomes a one-value ``enum``, and an optional field (``X | None``) is described by ``X``
alone — it is simply not listed in ``required``. The model's arguments are then validated against the model
itself, which still forbids unknown fields.
"""

from collections.abc import Mapping
from typing import Any

from pydantic import BaseModel, ValidationError

from ai_review.ports.llm import ToolSpec

_DROPPED = frozenset({"title", "default", "additionalProperties", "examples", "$defs"})


class SchemaNotPortable(ValueError):
    """The output model cannot be written as a portable schema (e.g. it refers to itself)."""


def portable_schema(model: type[BaseModel]) -> dict[str, Any]:
    raw = model.model_json_schema()
    definitions: dict[str, Any] = raw.get("$defs", {})

    def convert(node: Any, seen: frozenset[str]) -> Any:
        if isinstance(node, list):
            return [convert(item, seen) for item in node]
        if not isinstance(node, dict):
            return node
        out: dict[str, Any] = {}
        if "$ref" in node:
            name = str(node["$ref"]).rsplit("/", 1)[-1]
            if name in seen:
                raise SchemaNotPortable(f"{model.__name__}: {name} refers to itself")
            out.update(convert(definitions[name], seen | {name}))
        for key, value in node.items():
            if key in _DROPPED or key == "$ref":
                continue
            if key == "anyOf":
                branches = [branch for branch in value if branch != {"type": "null"}]
                if len(branches) == 1:
                    out.update(convert(branches[0], seen))
                else:
                    out["anyOf"] = convert(branches, seen)
            elif key == "allOf" and len(value) == 1:
                out.update(convert(value[0], seen))
            elif key == "const":
                out["enum"] = [value]
            elif key == "properties":
                out[key] = {name: convert(prop, seen) for name, prop in value.items()}
            else:
                out[key] = convert(value, seen)
        return out

    schema: dict[str, Any] = convert(raw, frozenset())
    return schema


class SubmitTool[T: BaseModel]:
    """The tool a step ends with: its spec for the model, and the check of what the model submitted."""

    def __init__(self, name: str, description: str, output: type[T]) -> None:
        self.output = output
        self.spec = ToolSpec(name=name, description=description, input_schema=portable_schema(output))

    def parse(self, arguments: Mapping[str, Any]) -> T | list[str]:
        """The validated output, or the problems to send back to the model (field path: message)."""
        try:
            return self.output.model_validate(dict(arguments))
        except ValidationError as error:
            return [
                f"{'.'.join(str(p) for p in item['loc']) or '(top level)'}: {item['msg']}"
                for item in error.errors()
            ]
