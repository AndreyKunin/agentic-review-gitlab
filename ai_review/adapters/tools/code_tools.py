"""outline, find_definition and find_usages tools (design §4.3, *Tools given to the model*; plan R3).

They let the model find its way in code without reading whole files: the classes and functions of a file with
their lines, where a name is defined (with its function), and where it is used (each place with the function
it is in). The rules are those of ``domain/code.py``, the same that step 3 (gather context) uses; files are
read from git objects at the head commit (``outline`` also at the base), only within the scope.
"""

from typing import Literal

from pydantic import Field

from ai_review.adapters.tools import Arguments, ReadOnlyTool, cap
from ai_review.adapters.tools.file_tools import MAX_LINE_CHARS, _pathspecs, _refused
from ai_review.domain.code import enclosing, is_definition, outline, render, snippet, symbol_ok, usage_pattern
from ai_review.ports.llm import ToolSpec
from ai_review.ports.tools import Tool, ToolContext, ToolOutput

MAX_DEFINITIONS = 5
MAX_USAGES = 50
_BINARY_PROBE = 8000
_NOT_A_NAME = "Refused: symbol must be a name: letters, digits, _ or $, not starting with a digit."


class OutlineArguments(Arguments):
    path: str = Field(min_length=1, max_length=1000)
    ref: Literal["head", "base"] = "head"


class SymbolArguments(Arguments):
    symbol: str = Field(min_length=1, max_length=300)


OUTLINE = ToolSpec(
    name="outline",
    description=(
        "The classes and functions of one file in the review scope, each with its line number — to find "
        "what to read without reading the whole file."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "path": {"type": "string", "description": "Repository-relative file path."},
            "ref": {"type": "string", "enum": ["head", "base"], "description": "Which version to read."},
        },
        "required": ["path"],
    },
)
FIND_DEFINITION = ToolSpec(
    name="find_definition",
    description=(
        "Where a function, class or variable is defined in the review scope, with the code of its definition "
        "(the whole function when it is short)."
    ),
    input_schema={
        "type": "object",
        "properties": {"symbol": {"type": "string", "description": "The name, e.g. save_batch."}},
        "required": ["symbol"],
    },
)
FIND_USAGES = ToolSpec(
    name="find_usages",
    description=(
        "Every place in the review scope where a name is used (not defined): `path:line: text`, with the "
        "function each place is in."
    ),
    input_schema={
        "type": "object",
        "properties": {"symbol": {"type": "string", "description": "The name, e.g. save_batch."}},
        "required": ["symbol"],
    },
)


async def _lines(context: ToolContext, ref: str, path: str) -> list[str] | ToolOutput:
    entry = await context.workspace.entry(ref, path)
    if entry is None or entry.kind == "directory":
        side = "head" if ref == context.review_range.head else "base"
        return ToolOutput(f"{path} does not exist at {side}.", is_error=True)
    if entry.kind != "file":
        return ToolOutput(f"{path} is a {entry.kind}; it is not read.", is_error=True)
    content, _ = await context.workspace.read_blob(entry.object_id, 64 * context.output_cap)
    if b"\0" in content[:_BINARY_PROBE]:
        return ToolOutput(f"{path} is a binary file; not shown.", is_error=True)
    return content.decode("utf-8", errors="replace").splitlines()


async def outline_tool(context: ToolContext, args: OutlineArguments) -> ToolOutput:
    path = args.path.strip()
    if not context.scope.allows(path):
        return _refused(args.path)
    ref = context.review_range.head if args.ref == "head" else context.review_range.base
    lines = await _lines(context, ref, path)
    if isinstance(lines, ToolOutput):
        return lines
    headers = outline(path, lines)
    if not headers:
        return ToolOutput(f"{path} has no functions or classes.")
    body = "\n".join(f"{h.line:>5} {h.text[:MAX_LINE_CHARS]}" for h in headers)
    return ToolOutput(cap(body, context.output_cap, "read_file with start_line and end_line"))


async def _hits(context: ToolContext, symbol: str) -> list[tuple[str, int, str]]:
    specs = _pathspecs(context)
    if not specs:
        return []
    found = await context.workspace.grep(
        context.review_range.head, usage_pattern(symbol), specs, 4 * context.output_cap
    )
    hits = []
    for record in found.text.split("\n"):
        parts = record.split("\0", 2)
        if len(parts) == 3 and parts[1].isdigit() and context.scope.allows(parts[0]):
            hits.append((parts[0], int(parts[1]), parts[2]))
    return sorted(hits)


async def find_definition(context: ToolContext, args: SymbolArguments) -> ToolOutput:
    symbol = args.symbol.strip()
    if not symbol_ok(symbol):
        return ToolOutput(_NOT_A_NAME, is_error=True)
    found = [h for h in await _hits(context, symbol) if is_definition(h[0], h[2], symbol)]
    if not found:
        return ToolOutput(f"No definition of {symbol} found in the review scope.")
    blocks = []
    for path, line, _ in found[:MAX_DEFINITIONS]:
        lines = await _lines(context, context.review_range.head, path)
        if isinstance(lines, ToolOutput):
            continue
        first, last, _header = snippet(path, lines, line)
        blocks.append(f"{path}:{line}\n{render(lines, first, last)}")
    if len(found) > MAX_DEFINITIONS:
        blocks.append(f"[{len(found) - MAX_DEFINITIONS} more definitions not shown]")
    return ToolOutput(cap("\n\n".join(blocks), context.output_cap, "read_file around the line you need"))


async def find_usages(context: ToolContext, args: SymbolArguments) -> ToolOutput:
    symbol = args.symbol.strip()
    if not symbol_ok(symbol):
        return ToolOutput(_NOT_A_NAME, is_error=True)
    uses = [h for h in await _hits(context, symbol) if not is_definition(h[0], h[2], symbol)]
    if not uses:
        return ToolOutput(f"No uses of {symbol} found in the review scope.")
    shown = []
    files: dict[str, list[str]] = {}
    for path, line, text in uses[:MAX_USAGES]:
        if path not in files:
            lines = await _lines(context, context.review_range.head, path)
            files[path] = [] if isinstance(lines, ToolOutput) else lines
        header = enclosing(outline(path, files[path]), line)
        where = f" (in {header.text})" if header else ""
        shown.append(f"{path}:{line}: {text.strip()[:MAX_LINE_CHARS]}{where}")
    if len(uses) > MAX_USAGES:
        shown.append(f"[{len(uses) - MAX_USAGES} more uses not shown; search a narrower name with grep]")
    return ToolOutput(cap("\n".join(shown), context.output_cap, "use grep with a path_glob"))


def tools(context: ToolContext) -> list[Tool]:
    return [
        ReadOnlyTool(OUTLINE, OutlineArguments, outline_tool, context),
        ReadOnlyTool(FIND_DEFINITION, SymbolArguments, find_definition, context),
        ReadOnlyTool(FIND_USAGES, SymbolArguments, find_usages, context),
    ]
