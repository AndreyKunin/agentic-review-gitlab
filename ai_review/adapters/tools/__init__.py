"""Read-only tools given to the model (design §4.3).

Every tool checks its arguments, reads only through the workspace's git objects, refuses paths outside the
repository or the scope, caps its output at ``ToolContext.output_cap`` characters, and passes all text
through the secret redaction (design §3.7). Git timeouts and git errors become tool errors the model can act
on; anything else is a bug and propagates.
"""

from collections.abc import Awaitable, Callable, Mapping
from typing import Any

from pydantic import BaseModel, ConfigDict, ValidationError

from ai_review.ports.llm import ToolSpec
from ai_review.ports.tools import Tool, ToolContext, ToolOutput
from ai_review.ports.workspace import WorkspaceError, WorkspaceErrorKind


class Arguments(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


def cap(text: str, limit: int, hint: str) -> str:
    """Cut ``text`` at a line boundary to fit ``limit`` characters, saying what was cut and how to narrow."""
    if len(text) <= limit:
        return text
    note_room = 200
    kept = text[: max(limit - note_room, 0)]
    if "\n" in kept:
        kept = kept[: kept.rindex("\n") + 1]
    omitted = text[len(kept) :].count("\n") + 1
    return f"{kept}[output truncated: about {omitted} more lines not shown; {hint}]"


class ReadOnlyTool:
    """A tool built from a spec, an argument model and an async function over the context."""

    def __init__(
        self,
        spec: ToolSpec,
        arguments: type[Arguments],
        function: Callable[[ToolContext, Any], Awaitable[ToolOutput]],
        context: ToolContext,
    ) -> None:
        self._spec, self._arguments, self._function, self._context = spec, arguments, function, context

    @property
    def spec(self) -> ToolSpec:
        return self._spec

    async def run(self, arguments: Mapping[str, Any]) -> ToolOutput:
        try:
            parsed = self._arguments.model_validate(dict(arguments))
        except ValidationError as error:
            problems = "; ".join(
                f"{'.'.join(str(p) for p in e['loc']) or 'arguments'}: {e['msg']}" for e in error.errors()
            )
            return ToolOutput(f"Invalid arguments for {self._spec.name}: {problems}", is_error=True)
        try:
            output = await self._function(self._context, parsed)
        except WorkspaceError as error:
            if error.kind is WorkspaceErrorKind.TIMEOUT:
                output = ToolOutput(
                    "The repository took too long to answer; narrow the request.", is_error=True
                )
            else:
                output = ToolOutput("The repository could not answer this request.", is_error=True)
        return ToolOutput(self._context.redact(output.content), output.is_error)


def read_only_tools(context: ToolContext) -> list[Tool]:
    """The read-only tools of design §4.3, bound to one review's context (submit_* tools come per step)."""
    from ai_review.adapters.tools import code_tools, file_tools, git_tools, report_tools

    return [
        *git_tools.tools(context),
        *file_tools.tools(context),
        *code_tools.tools(context),
        *report_tools.tools(context),
    ]
