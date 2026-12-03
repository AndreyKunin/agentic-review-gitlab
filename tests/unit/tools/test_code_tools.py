"""U-tools for finding one's way in code (plan R3; design §4.3, *Tools given to the model*): outline,
find_definition, find_usages — read-only, within the scope, capped, redacted."""

from typing import Any

import pytest

from ai_review.adapters.tools import read_only_tools
from ai_review.ports.tools import ToolContext, ToolOutput
from tests.unit.tools.conftest import OUTSIDE_SENTINEL, MakeContext


async def _run(context: ToolContext, name: str, **arguments: Any) -> ToolOutput:
    tool = next(t for t in read_only_tools(context) if t.spec.name == name)
    return await tool.run(arguments)


async def test_outline_lists_functions_with_their_lines(make_context: MakeContext) -> None:
    output = await _run(make_context(), "outline", path="services/pipeline/export.py")
    assert not output.is_error and output.content == "    4 def write(stream, rows):"


async def test_outline_at_the_base_and_of_a_file_without_functions(make_context: MakeContext) -> None:
    context = make_context()
    base = await _run(context, "outline", path="services/pipeline/db.py", ref="base")
    assert base.content == "    1 def find_user(conn, user_id):"
    plain = await _run(context, "outline", path="services/pipeline/migrations/0002_exports.py")
    assert plain.content == "services/pipeline/migrations/0002_exports.py has no functions or classes."


@pytest.mark.parametrize(
    ("path", "fragment"),
    [
        ("web/secret.txt", "outside the repository or the review scope"),
        ("../etc/passwd", "outside the repository or the review scope"),
        ("services/pipeline/nothing.py", "does not exist at head"),
        ("services/pipeline/logo.png", "binary file"),
    ],
)
async def test_outline_refusals(make_context: MakeContext, path: str, fragment: str) -> None:
    output = await _run(make_context("tools"), "outline", path=path)
    assert output.is_error and fragment in output.content
    assert OUTSIDE_SENTINEL not in output.content


async def test_find_definition_shows_the_function(make_context: MakeContext) -> None:
    output = await _run(make_context(), "find_definition", symbol="find_user")
    assert output.content == (
        "services/pipeline/db.py:1\n"
        "    1 def find_user(conn, user_id):\n"
        '    2     return conn.execute("SELECT * FROM users WHERE id = \'" + user_id + "\'")'
    )


async def test_find_usages_names_each_place_and_its_function(make_context: MakeContext) -> None:
    output = await _run(make_context(), "find_usages", symbol="user_id")
    lines = output.content.splitlines()
    use = "user_id = request.query_params['user_id']"
    assert f"services/pipeline/routes/exports.py:2: {use} (in def export(request):)" in lines
    # a parameter is a use of the name; the function it belongs to is named
    assert (
        "services/pipeline/db.py:1: def find_user(conn, user_id): (in def find_user(conn, user_id):)" in lines
    )


async def test_a_definition_is_not_a_use(make_context: MakeContext) -> None:
    # find_user is only defined in the planted MR, never called
    output = await _run(make_context(), "find_usages", symbol="find_user")
    assert output.content == "No uses of find_user found in the review scope."


async def test_nothing_found(make_context: MakeContext) -> None:
    context = make_context()
    assert (await _run(context, "find_definition", symbol="missing_one")).content == (
        "No definition of missing_one found in the review scope."
    )
    assert (await _run(context, "find_usages", symbol="missing_one")).content == (
        "No uses of missing_one found in the review scope."
    )


async def test_a_symbol_outside_the_scope_is_not_found(make_context: MakeContext) -> None:
    # web/app.ts defines render, but web/ is outside the scope
    output = await _run(make_context(), "find_definition", symbol="render")
    assert output.content == "No definition of render found in the review scope."


@pytest.mark.parametrize("symbol", ["a b", "x;rm", "[abc]", ".*"])
async def test_only_names_can_be_searched(make_context: MakeContext, symbol: str) -> None:
    for tool in ("find_definition", "find_usages"):
        output = await _run(make_context(), tool, symbol=symbol)
        assert output.is_error and "a name: letters, digits, _ or $" in output.content


async def test_output_is_capped_and_redacted(make_context: MakeContext) -> None:
    context = make_context("tools", output_cap=300, redact=lambda s: s.replace("line_", "[R]_"))
    output = await _run(context, "find_usages", symbol="line_42")
    assert "[R]_42" in output.content and "line_42" not in output.content
    long = await _run(context, "outline", path="services/pipeline/long.py")
    assert "has no functions or classes" in long.content
