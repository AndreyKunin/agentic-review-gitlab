"""Review steps 0-7 (design §4.3) and what they share while a review runs.

``EngineContext`` holds what the steps use but never save: the model adapter (limited to the review's
concurrent calls), the workspace, the clock and deadline, the secret redaction, the analyser reports, the
budget hook and the tool scope. Step outputs (``steps/model.py``) are plain data.
"""

import asyncio
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Protocol

from pydantic import BaseModel

from ai_review.application.agent_loop import AgentResult, CallBudget, LoopLimits, NoBudget, run_agent_loop
from ai_review.application.steps.model import CompressedChange
from ai_review.domain.scope import ToolScope
from ai_review.domain.secrets import Redactor
from ai_review.ports.clock import Clock
from ai_review.ports.config import ReviewConfig
from ai_review.ports.llm import CompletionRequest, CompletionResult, LlmAdapter, ModelCapabilities
from ai_review.ports.tools import AnalyserReport, ReviewRange, Submission, Tool, ToolContext
from ai_review.ports.workspace import Workspace


class SubmissionFactory(Protocol):
    """Builds a step's submit_* tool from its output model (adapters/tools/submit_tools.SubmitTool)."""

    def __call__[T: BaseModel](self, name: str, description: str, output: type[T]) -> Submission[T]: ...


type ToolFactory = Callable[[ToolContext], Sequence[Tool]]  # the read-only tools (adapters/tools)


class LimitedAdapter:
    """An adapter that lets at most ``limit`` calls of one review run at the same time."""

    def __init__(self, adapter: LlmAdapter, limit: int) -> None:
        self._adapter = adapter
        self._slots = asyncio.Semaphore(max(1, limit))

    @property
    def name(self) -> str:
        return self._adapter.name

    def capabilities(self, model: str) -> ModelCapabilities:
        return self._adapter.capabilities(model)

    async def complete(self, request: CompletionRequest) -> CompletionResult:
        async with self._slots:
            return await self._adapter.complete(request)


@dataclass(frozen=True)
class Shares:
    """A step's share of the review's tokens; the budget guard (plan step 10) enforces the review's limit."""

    input_tokens: int
    output_tokens: int


@dataclass
class EngineContext:
    config: ReviewConfig
    adapter: LlmAdapter
    workspace: Workspace
    clock: Clock
    deadline_ms: int
    redact: Redactor
    tool_factory: ToolFactory
    submission_factory: SubmissionFactory
    reports: Sequence[AnalyserReport] = ()
    budget: CallBudget | None = None
    tool_scope: ToolScope | None = None  # set after the scope step; expansions last the whole review
    compressed: CompressedChange | None = None  # step 1's output (redesigned engine): git_diff serves it

    @property
    def capabilities(self) -> ModelCapabilities:
        return self.adapter.capabilities(self.config.model)

    def submission[T: BaseModel](self, name: str, description: str, output: type[T]) -> Submission[T]:
        return self.submission_factory(name, description, output)

    def tools(self, review_range: ReviewRange) -> Sequence[Tool]:
        """The read-only tools over the review range, within the scope (and its expansions)."""
        return self.tool_factory(self.tools_context(review_range))

    def tools_context(self, review_range: ReviewRange) -> ToolContext:
        if self.tool_scope is None:
            raise RuntimeError("the scope step has not run")
        from ai_review.application.steps.filter import compressed_hunks

        change = self.compressed
        return ToolContext(
            workspace=self.workspace,
            review_range=review_range,
            scope=self.tool_scope,
            reports=self.reports,
            redact=self.redact,
            compressed_diff=None
            if change is None
            else (lambda paths, hunks: compressed_hunks(change, paths, hunks)),
        )

    def limits(self, *, max_turns: int, shares: Shares | None = None) -> LoopLimits:
        shares = shares or Shares(self.config.max_input_tokens, self.config.max_output_tokens)
        return LoopLimits(
            max_turns=max_turns,
            max_input_tokens=max(1, shares.input_tokens),
            max_output_tokens=max(1, shares.output_tokens),
            max_output_tokens_per_call=self.capabilities.max_output_tokens,
            deadline_ms=self.deadline_ms,
        )

    async def converse[T](
        self,
        *,
        system: str,
        message: str,
        submission: Submission[T],
        limits: LoopLimits,
        tools: Sequence[Tool] = (),
        model: str | None = None,
    ) -> AgentResult[T]:
        """One agent-loop conversation; the message is redacted before it is sent."""
        return await run_agent_loop(
            adapter=self.adapter,
            model=model or self.config.model,
            system=system,
            first_message=self.redact(message),
            tools=tools,
            submission=submission,
            limits=limits,
            clock=self.clock,
            budget=self.budget or NoBudget(),
        )
