"""read_file, grep and request_scope_expansion tools (design §4.3): reading code within the scope.

Files are read from git objects (``git ls-tree`` + ``git cat-file``), never from a working tree. Symbolic
links
and submodules are reported, not followed, so a link in the repository cannot point a tool at a file outside
it. ``grep`` limits git to the scope with pathspecs and checks every result path again.
"""

from pathlib import PurePosixPath
from typing import Literal

from pydantic import Field

from ai_review.adapters.tools import Arguments, ReadOnlyTool, cap
from ai_review.domain.scope import is_clean_repository_path
from ai_review.ports.llm import ToolSpec
from ai_review.ports.tools import Tool, ToolContext, ToolOutput

MAX_LINE_CHARS = 500  # one grep result line
_BINARY_PROBE = 8000


def _refused(path: str) -> ToolOutput:
    return ToolOutput(f"Refused: {path} is outside the repository or the review scope.", is_error=True)


class ReadArguments(Arguments):
    path: str = Field(min_length=1, max_length=1000)
    ref: Literal["head", "base"] = "head"
    start_line: int | None = Field(default=None, ge=1)
    end_line: int | None = Field(default=None, ge=1)


READ = ToolSpec(
    name="read_file",
    description=(
        "Content of one file with line numbers, at the MR head (`ref`: head, default) or at the start of the "
        "review range (`ref`: base). `start_line` and `end_line` (1-based, inclusive) select a part. "
        "Only files "
        "in the review scope can be read; symbolic links are not followed."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "path": {"type": "string", "description": "Repository-relative file path."},
            "ref": {"type": "string", "enum": ["head", "base"], "description": "Which version to read."},
            "start_line": {"type": "integer", "description": "First line to show (1-based)."},
            "end_line": {"type": "integer", "description": "Last line to show (inclusive)."},
        },
        "required": ["path"],
    },
)


async def read_file(context: ToolContext, args: ReadArguments) -> ToolOutput:
    path = args.path.strip()
    if not context.scope.allows(path):
        return _refused(args.path)
    if args.start_line and args.end_line and args.end_line < args.start_line:
        return ToolOutput("end_line must not be before start_line.", is_error=True)
    ref = context.review_range.head if args.ref == "head" else context.review_range.base
    entry = await context.workspace.entry(ref, path)
    if entry is None:
        return ToolOutput(f"{path} does not exist at {args.ref}.", is_error=True)
    if entry.kind == "symlink":
        return ToolOutput(f"{path} is a symbolic link; links are not followed.", is_error=True)
    if entry.kind == "submodule":
        return ToolOutput(
            f"{path} is a submodule; its content is not part of this repository.", is_error=True
        )
    if entry.kind == "directory":
        names = [
            f"{e.path}{'/' if e.kind == 'directory' else ''}"
            for e in await context.workspace.list_directory(ref, path)
            if context.scope.allows(e.path)
        ]
        listing = "\n".join(names) if names else "(nothing in scope)"
        return ToolOutput(
            cap(f"{path} is a directory. Entries in scope:\n{listing}", context.output_cap, "use grep")
        )
    content, truncated = await context.workspace.read_blob(entry.object_id, 64 * context.output_cap)
    if b"\0" in content[:_BINARY_PROBE]:
        return ToolOutput(f"{path} is a binary file ({entry.size} bytes); not shown.")
    lines = content.decode("utf-8", errors="replace").splitlines()
    first = args.start_line or 1
    last = min(args.end_line or len(lines), len(lines))
    if first > len(lines) and lines:
        return ToolOutput(
            f"{path} has {len(lines)} lines; start_line {first} is beyond its end.", is_error=True
        )
    shown: list[str] = []
    size = 0
    for number in range(first, last + 1):
        line = f"{number:>6}| {lines[number - 1]}"
        if size + len(line) + 1 > context.output_cap - 200:
            more = "" if truncated else f" of {len(lines)}"
            shown.append(
                f"[showing lines {first}-{number - 1}{more}; ask for start_line={number} to continue]"
            )
            break
        shown.append(line)
        size += len(line) + 1
    else:
        if truncated:
            shown.append(f"[the file is longer; ask for start_line={last + 1} to continue]")
    return ToolOutput("\n".join(shown) if shown else f"{path} is empty.")


class GrepArguments(Arguments):
    pattern: str = Field(min_length=1, max_length=300)
    path_glob: str | None = Field(default=None, max_length=300)
    ref: Literal["head", "base"] = "head"


GREP = ToolSpec(
    name="grep",
    description=(
        "Search files in the review scope for a regular expression (POSIX extended syntax). `path_glob` "
        "narrows the files, e.g. `services/**/*.py`. Returns `path:line: text` lines."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "pattern": {"type": "string", "description": "Extended regular expression."},
            "path_glob": {"type": "string", "description": "Only files matching this glob."},
            "ref": {"type": "string", "enum": ["head", "base"], "description": "Which version to search."},
        },
        "required": ["pattern"],
    },
)


def _matches(path: str, glob: str | None) -> bool:
    return glob is None or PurePosixPath(path).full_match(glob)


def _pathspecs(context: ToolContext) -> list[str]:
    scope = context.scope
    specs = [f":(glob){pattern}" for component in scope.scope.affected for pattern in component.paths]
    specs += [f":(literal){path}" for path in sorted(scope.scope.changed_files)]
    specs += [f":(literal){path}" for path in scope.granted]
    return specs


async def grep(context: ToolContext, args: GrepArguments) -> ToolOutput:
    glob = args.path_glob.strip() if args.path_glob else None
    if glob is not None and not is_clean_repository_path(glob):
        return ToolOutput(
            "Refused: path_glob must be relative to the repository root, without '..'.", is_error=True
        )
    specs = _pathspecs(context)
    if not specs:
        return ToolOutput("Nothing is in scope to search.")
    ref = context.review_range.head if args.ref == "head" else context.review_range.base
    found = await context.workspace.grep(ref, args.pattern, specs, 4 * context.output_cap)
    lines = []
    for record in found.text.split("\n"):
        parts = record.split("\0", 2)
        if len(parts) != 3:
            continue
        path, number, text = parts
        if not context.scope.allows(path) or not _matches(path, glob):
            continue
        lines.append(f"{path}:{number}: {text[:MAX_LINE_CHARS]}")
    if not lines:
        return ToolOutput("No matches.")
    body = "\n".join(lines) + ("\n[more matches not shown]" if found.truncated else "")
    return ToolOutput(cap(body, context.output_cap, "use a narrower pattern or path_glob"))


class ExpansionArguments(Arguments):
    path: str = Field(min_length=1, max_length=1000)
    reason: str = Field(min_length=1, max_length=1000)


EXPANSION = ToolSpec(
    name="request_scope_expansion",
    description=(
        "Ask to read a file or directory outside the review scope, with the reason. "
        "Granted a limited number of "
        "times per review; every request is listed in the review summary."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "path": {"type": "string", "description": "Repository-relative file or directory path."},
            "reason": {"type": "string", "description": "Why this path is needed for the review."},
        },
        "required": ["path", "reason"],
    },
)


async def request_scope_expansion(context: ToolContext, args: ExpansionArguments) -> ToolOutput:
    allowed, answer = context.scope.expand(args.path, args.reason)
    return ToolOutput(answer, is_error=not allowed)


def tools(context: ToolContext) -> list[Tool]:
    return [
        ReadOnlyTool(READ, ReadArguments, read_file, context),
        ReadOnlyTool(GREP, GrepArguments, grep, context),
        ReadOnlyTool(EXPANSION, ExpansionArguments, request_scope_expansion, context),
    ]
