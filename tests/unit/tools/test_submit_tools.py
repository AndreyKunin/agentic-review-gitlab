"""submit_* tools: a portable schema for every provider, and the check of what the model submitted."""

import json
from enum import StrEnum
from typing import Any, Literal

import pytest
from pydantic import BaseModel, ConfigDict, Field

from ai_review.adapters.tools.submit_tools import SchemaNotPortable, SubmitTool, portable_schema


class Severity(StrEnum):
    HIGH = "high"
    LOW = "low"


class Location(BaseModel):
    model_config = ConfigDict(extra="forbid")
    path: str = Field(description="Repository-relative path.")
    line: int = Field(ge=1)


class Item(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str = Field(min_length=1)
    severity: Severity
    kind: Literal["bug"] = "bug"
    where: Location = Field(description="Where the problem is.")
    also: list[Location] = Field(default_factory=list)
    note: str | None = None


class Output(BaseModel):
    model_config = ConfigDict(extra="forbid")
    items: list[Item] = Field(max_length=20)
    summary: str


def _keys(node: Any) -> set[str]:
    """Schema keywords used anywhere; the names under "properties" are field names, not keywords."""
    if isinstance(node, dict):
        found = set(node)
        for key, value in node.items():
            children = value.values() if key == "properties" and isinstance(value, dict) else [value]
            found |= {k for child in children for k in _keys(child)}
        return found
    if isinstance(node, list):
        return {k for value in node for k in _keys(value)}
    return set()


def test_the_schema_has_nothing_a_provider_may_reject() -> None:
    schema = portable_schema(Output)
    assert _keys(schema).isdisjoint(
        {"$ref", "$defs", "title", "default", "additionalProperties", "const", "examples"}
    )
    # "title" above is the JSON-schema keyword; a *property* called "title" must survive:
    item = schema["properties"]["items"]["items"]
    assert "title" in item["properties"] and item["properties"]["title"] == {"type": "string", "minLength": 1}


def test_nested_models_are_inlined_with_their_descriptions() -> None:
    item = portable_schema(Output)["properties"]["items"]["items"]
    assert item["properties"]["where"] == {
        "type": "object",
        "description": "Where the problem is.",
        "properties": {
            "path": {"type": "string", "description": "Repository-relative path."},
            "line": {"type": "integer", "minimum": 1},
        },
        "required": ["path", "line"],
    }
    assert item["properties"]["also"]["items"]["properties"]["line"] == {"type": "integer", "minimum": 1}
    assert item["properties"]["severity"] == {"type": "string", "enum": ["high", "low"]}
    assert item["properties"]["kind"] == {"type": "string", "enum": ["bug"]}
    assert item["properties"]["note"] == {"type": "string"}  # optional: not required, no null branch
    assert sorted(item["required"]) == ["severity", "title", "where"]
    assert portable_schema(Output)["properties"]["items"]["maxItems"] == 20


def test_unions_of_several_types_stay_unions() -> None:
    class Either(BaseModel):
        value: int | str | None = None

    assert portable_schema(Either)["properties"]["value"] == {
        "anyOf": [{"type": "integer"}, {"type": "string"}]
    }


def test_a_model_that_refers_to_itself_is_refused() -> None:
    class Node(BaseModel):
        children: list[Node] = []

    Node.model_rebuild()
    with pytest.raises(SchemaNotPortable, match="refers to itself"):
        portable_schema(Node)


def test_the_schema_is_plain_json() -> None:
    assert json.loads(json.dumps(portable_schema(Output))) == portable_schema(Output)


TOOL = SubmitTool("submit_findings", "Submit the findings of this batch.", Output)
VALID: dict[str, Any] = {
    "items": [
        {"title": "SQL built by concatenation", "severity": "high", "where": {"path": "a.py", "line": 2}}
    ],
    "summary": "One problem.",
}


def test_valid_output_is_returned_as_the_model() -> None:
    assert TOOL.spec.name == "submit_findings" and TOOL.spec.input_schema == portable_schema(Output)
    output = TOOL.parse(VALID)
    assert isinstance(output, Output) and output.items[0].where.line == 2


@pytest.mark.parametrize(
    ("arguments", "problem"),
    [
        ({"items": []}, "summary: Field required"),
        ({**VALID, "extra": 1}, "extra: Extra inputs are not permitted"),
        ({**VALID, "items": [{**VALID["items"][0], "severity": "urgent"}]}, "items.0.severity:"),
        (
            {**VALID, "items": [{**VALID["items"][0], "where": {"path": "a.py", "line": 0}}]},
            "items.0.where.line:",
        ),
        ({**VALID, "items": [VALID["items"][0]] * 21}, "items: List should have at most 20 items"),
    ],
)
def test_invalid_output_lists_each_problem(arguments: dict[str, Any], problem: str) -> None:
    problems = TOOL.parse(arguments)
    assert isinstance(problems, list) and any(p.startswith(problem) for p in problems), problems


def test_a_single_allof_wrapper_is_unwrapped() -> None:
    # Older JSON-schema generators wrap a described reference in allOf; the converter flattens it.
    class Wrapped(BaseModel):
        @classmethod
        def model_json_schema(cls, *args: Any, **kwargs: Any) -> dict[str, Any]:
            return {
                "type": "object",
                "properties": {"where": {"allOf": [{"$ref": "#/$defs/Location"}], "description": "Where."}},
                "$defs": {
                    "Location": {
                        "type": "object",
                        "title": "Location",
                        "properties": {"line": {"type": "integer"}},
                    }
                },
            }

    assert portable_schema(Wrapped)["properties"]["where"] == {
        "type": "object",
        "properties": {"line": {"type": "integer"}},
        "description": "Where.",
    }
