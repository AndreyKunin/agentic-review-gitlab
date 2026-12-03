"""Child agents — the review agent's ``investigate`` tool (design §4.3 step 4, D5; plan R5).

A question that needs much reading ("do all callers of save_batch now pass a list?") would put 20 to 40 k
tokens of file reads into the review's conversation for a yes or a no. ``investigate`` answers it in a **child
agent**: the same agent loop with a fresh conversation holding only the child's rules, the triage summary and
the question; the review's read-only tools, but not ``investigate`` (one level only) and not
``submit_review``; it ends with ``submit_answer``. Only the answer — a few sentences and at most five quotes —
goes back to the review.

Rules: at most ``review.investigations.max_per_review`` children, ``parallel`` at once, ``max_turns`` rounds
each; one child may use 15 % of the per-review token limit, all children together 40 %. Every quote is
looked up in the file at the head commit; one that is not there is removed and the answer marked unverified.
A child that runs out answers ``partly``; one whose model fails answers ``unknown`` — the review goes on. The
per-review limit itself (``ReviewLimitReached``) is the review's: it passes through. Answers are saved by the
digest of the question, the commit and the settings, so a resumed review does not ask twice; a child's calls
are recorded as step ``investigate``, part = its number.
"""

import asyncio
import re
from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractContextManager
from typing import Any, Protocol

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from ai_review.application import prompts
from ai_review.application.agent_loop import AgentLoopError
from ai_review.application.budget_guard import ReviewLimitReached
from ai_review.application.steps import EngineContext, Shares
from ai_review.application.steps.model import (
    AnswerSubmission,
    EvidenceData,
    InvestigationData,
    UsageData,
)
from ai_review.ports.llm import LlmError, ToolSpec
from ai_review.ports.tools import ReviewRange, ToolOutput

CHILD_SHARE = 0.15  # of the per-review token limit, for one child
ALL_CHILDREN_SHARE = 0.40  # for all children of one review
BLOB_BYTES = 2_000_000

INVESTIGATE = ToolSpec(
    name="investigate",
    description=(
        "Ask a helper agent one question about the code that needs much reading — e.g. 'Do all callers of "
        "save_batch now pass a list?'. It reads with the same tools in its own conversation and returns a "
        "short answer with quotes. Several questions in one reply run side by side."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "question": {"type": "string", "description": "One self-contained question."},
            "hint_paths": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Files or directories to start from, if you know them.",
            },
        },
        "required": ["question"],
    },
)


class _Arguments(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    question: str = Field(min_length=1, max_length=1_000)
    hint_paths: list[str] = Field(default_factory=list, max_length=10)


class AnswerCache(Protocol):
    """Where answers are saved for a resumed review (the orchestrator's step cache)."""

    def get(self, step: str, part: int) -> tuple[str, dict[str, Any]] | None: ...

    def put(self, step: str, part: int, digest: str, output: dict[str, Any]) -> None: ...


def _squeeze(text: str) -> str:
    return re.sub(r"\s+", "", text)


def render_answer(found: InvestigationData) -> str:
    """What the review agent reads as the tool result."""
    lines = [f"Answer ({found.status}): {found.answer}"]
    for e in found.evidence:
        span = f"{e.first_line}" if e.first_line == e.last_line else f"{e.first_line}-{e.last_line}"
        lines.append(f"- {e.file}:{span}: {e.quote}")
    if found.unverified:
        lines.append("(unverified: a quoted line was not found in the code and was removed)")
    return "\n".join(lines)


class Investigations:
    """The ``investigate`` tool of one review, with its limits and its answers."""

    def __init__(
        self,
        context: EngineContext,
        review_range: ReviewRange,
        summary: str,
        *,
        key: Callable[[str, Sequence[str]], str],
        cache: AnswerCache,
        step_scope: Callable[[int], AbstractContextManager[None]],
    ) -> None:
        self.context, self.review_range, self.summary = context, review_range, summary
        self.limits = context.config.investigations
        self.key, self.cache, self.step_scope = key, cache, step_scope
        self.slots = asyncio.Semaphore(max(1, self.limits.parallel))
        self.started = 0
        self.used = UsageData()
        self.found: list[InvestigationData] = []

    @property
    def spec(self) -> ToolSpec:
        return INVESTIGATE

    def _all_children_left(self) -> bool:
        config = self.context.config
        return (
            self.used.input_tokens < ALL_CHILDREN_SHARE * config.max_input_tokens
            and self.used.output_tokens < ALL_CHILDREN_SHARE * config.max_output_tokens
        )

    async def run(self, arguments: Mapping[str, Any]) -> ToolOutput:
        try:
            args = _Arguments.model_validate(dict(arguments))
        except ValidationError as error:
            problems = "; ".join(
                f"{'.'.join(map(str, e['loc'])) or 'arguments'}: {e['msg']}" for e in error.errors()
            )
            return ToolOutput(f"Invalid arguments for investigate: {problems}", is_error=True)
        question = args.question.strip()
        key = self.key(question, args.hint_paths)
        part = int(key[:7], 16)  # a resumed review finds its answer by the question, not by order
        saved = self.cache.get("investigate", part)
        if saved is not None and saved[0] == key:
            found = InvestigationData.model_validate(saved[1])
            self.found.append(found)
            return ToolOutput(render_answer(found))
        if self.started >= self.limits.max_per_review:
            return ToolOutput(
                f"No more investigations in this review (at most {self.limits.max_per_review}); read it "
                "yourself or report what you know.",
                is_error=True,
            )
        if not self._all_children_left():
            return ToolOutput(
                "No budget left for investigations; read it yourself or report what you know.", is_error=True
            )
        self.started += 1
        number = self.started
        async with self.slots:
            with self.step_scope(number):
                found = await self._child(number, question, args.hint_paths)
        self.used = self.used + found.usage
        self.found.append(found)
        self.cache.put("investigate", part, key, found.model_dump(mode="json"))
        return ToolOutput(render_answer(found))

    async def _child(self, number: int, question: str, hint_paths: Sequence[str]) -> InvestigationData:
        config = self.context.config
        shares = Shares(
            int(CHILD_SHARE * config.max_input_tokens), int(CHILD_SHARE * config.max_output_tokens)
        )
        try:
            result = await self.context.converse(
                system=prompts.investigate_system(),
                message=prompts.investigate_message(self.summary, question, hint_paths),
                submission=self.context.submission(
                    "submit_answer",
                    "Submit the answer, its status and the quotes that show it.",
                    AnswerSubmission,
                ),
                limits=self.context.limits(max_turns=self.limits.max_turns, shares=shares).with_shortening(2),
                tools=self.context.tools(self.review_range),  # never investigate: one level only
            )
        except ReviewLimitReached:
            raise
        except (AgentLoopError, LlmError) as error:
            reason = getattr(error, "kind", type(error).__name__)
            return InvestigationData(
                number=number, question=question, status="unknown",
                answer=f"The investigation could not finish ({getattr(reason, 'value', reason)}).",
                usage=UsageData.of(error.usage) if isinstance(error, AgentLoopError) else UsageData(),
            )  # fmt: skip
        submitted = result.output
        evidence, unverified = await self._checked(submitted)
        status = "partly" if result.forced and submitted.status == "answered" else submitted.status
        return InvestigationData(
            number=number, question=question, answer=submitted.answer.strip(), status=status,
            evidence=evidence, unverified=unverified, usage=UsageData.of(result.usage), calls=result.calls,
        )  # fmt: skip

    async def _checked(self, submitted: AnswerSubmission) -> tuple[tuple[EvidenceData, ...], bool]:
        """Quotes found in the file at the head commit (whitespace ignored), and whether one was removed."""
        kept, removed = [], False
        files: dict[str, list[str]] = {}
        workspace = self.context.workspace
        for item in submitted.evidence:
            first, last = min(item.lines), max(item.lines)
            if item.file not in files:
                entry = await workspace.entry(workspace.head_sha, item.file)
                lines: list[str] = []
                if (
                    entry is not None
                    and entry.kind == "file"
                    and self.context.tool_scope is not None
                    and (self.context.tool_scope.allows(item.file))
                ):
                    content, _ = await workspace.read_blob(entry.object_id, BLOB_BYTES)
                    lines = content.decode("utf-8", "replace").splitlines()
                files[item.file] = lines
            shown = "\n".join(files[item.file][first - 1 : last])
            if shown and _squeeze(item.quote) and _squeeze(item.quote) in _squeeze(shown):
                kept.append(
                    EvidenceData(
                        file=item.file,
                        first_line=first,
                        last_line=last,
                        quote=self.context.redact(item.quote),
                    )
                )
            else:
                removed = True
        return tuple(kept), removed


def investigations_of(tool: Investigations | None) -> tuple[InvestigationData, ...]:
    return tuple(sorted(tool.found, key=lambda f: f.number)) if tool is not None else ()


StepScope = Callable[[int], AbstractContextManager[None]]
