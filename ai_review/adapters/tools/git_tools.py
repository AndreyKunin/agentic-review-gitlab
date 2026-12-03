"""git_diff and git_log tools (design §4.3): the changes and commits of the review range."""

from pydantic import Field

from ai_review.adapters.tools import Arguments, ReadOnlyTool, cap
from ai_review.ports.llm import ToolSpec
from ai_review.ports.tools import Tool, ToolContext, ToolOutput


class DiffArguments(Arguments):
    path: str | None = Field(default=None, max_length=1000)
    context_lines: int = Field(default=3, ge=0, le=50)
    hunks: list[int] | None = Field(default=None, max_length=200)


DIFF = ToolSpec(
    name="git_diff",
    description=(
        "The changes of the review range, as the first message shows them (numbered hunks), also for files "
        "shown there only as a change-map line. Without `path`: every changed file in scope. With `path`: "
        "one changed file, or the changed files below a directory. `hunks`: only these hunk numbers of one "
        "file. "
        "`context_lines` (0-50) applies where no compressed diff exists."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "path": {"type": "string", "description": "Repository-relative file or directory path."},
            "context_lines": {"type": "integer", "description": "Context lines around each change (0-50)."},
            "hunks": {
                "type": "array",
                "items": {"type": "integer"},
                "description": "Hunk numbers (@@ n) of one file.",
            },
        },
    },
)


async def git_diff(context: ToolContext, args: DiffArguments) -> ToolOutput:
    changed = sorted(f for f in context.scope.scope.changed_files if context.scope.allows(f))
    if args.path is not None:
        path = args.path.strip().rstrip("/")
        if not context.scope.allows(path):
            return ToolOutput(
                f"Refused: {args.path} is outside the repository or the review scope.", is_error=True
            )
        changed = [f for f in changed if f == path or f.startswith(path + "/")]
        if not changed:
            return ToolOutput(f"No changes in {path} in the review range.")
    if not changed:
        return ToolOutput("No changed files in scope.")
    if args.hunks is not None and (args.path is None or changed != [args.path.strip().rstrip("/")]):
        return ToolOutput("Refused: hunks need the path of one changed file.", is_error=True)
    if context.compressed_diff is not None:
        return ToolOutput(
            cap(context.compressed_diff(changed, args.hunks), context.output_cap, "ask for one path")
        )
    if args.hunks is not None:
        return ToolOutput("Refused: hunks are not available in this step; ask for the path.", is_error=True)
    review = context.review_range
    text = await context.workspace.diff(
        review.base, review.head, changed, args.context_lines, 4 * context.output_cap
    )
    hint = "ask for one path, or fewer context lines"
    body = text.text + ("\n[diff cut]\n" if text.truncated else "")
    return ToolOutput(
        cap(body, context.output_cap, hint) or "No textual changes (binary or mode changes only)."
    )


class LogArguments(Arguments):
    pass


LOG = ToolSpec(
    name="git_log",
    description="Commits of the review range, newest first: SHA, author name, date, subject and body.",
    input_schema={"type": "object", "properties": {}},
)


async def git_log(context: ToolContext, args: LogArguments) -> ToolOutput:
    review = context.review_range
    text = await context.workspace.log(review.base, review.head, 4 * context.output_cap)
    body = text.text + ("\n[log cut]\n" if text.truncated else "")
    return ToolOutput(
        cap(body, context.output_cap, "the oldest commits are not shown") or "No commits in the range."
    )


def tools(context: ToolContext) -> list[Tool]:
    return [
        ReadOnlyTool(DIFF, DiffArguments, git_diff, context),
        ReadOnlyTool(LOG, LogArguments, git_log, context),
    ]
