"""Tool interface for the agent loop (design §4.3): read-only tools the model may call, and what they see."""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

from ai_review.domain.scope import ToolScope
from ai_review.ports.llm import ToolSpec
from ai_review.ports.workspace import Workspace

# A tool result is at most this many characters (about 4 000 tokens): §4.3 sizes a batch for about six tool
# results of "a few thousand tokens" each.
OUTPUT_CAP_CHARS = 16_000


@dataclass(frozen=True)
class ToolOutput:
    content: str
    is_error: bool = False


class Tool(Protocol):
    @property
    def spec(self) -> ToolSpec: ...

    async def run(self, arguments: Mapping[str, Any]) -> ToolOutput: ...


@dataclass(frozen=True)
class ReviewRange:
    """The commits under review: ``base..head`` (merge base, or last reviewed commit on a re-review)."""

    base: str
    head: str


@dataclass(frozen=True)
class AnalyserReport:
    """A report file passed in by the CI job (design §5.3): kind, format and its parsed JSON content."""

    kind: str
    format: str
    content: Any


def _unchanged(text: str) -> str:
    return text


@dataclass
class ToolContext:
    """What the read-only tools of one review may use."""

    workspace: Workspace
    review_range: ReviewRange
    scope: ToolScope
    reports: Sequence[AnalyserReport] = ()
    redact: Callable[[str], str] = field(default=_unchanged)  # secret redaction (design §3.7), plan step 8
    output_cap: int = OUTPUT_CAP_CHARS
    # the review's compressed diff (step 1, plan R4): (paths, hunk numbers or None for all) -> text; None: the
    # previous engine, where git_diff shows git's own unified diff
    compressed_diff: Callable[[Sequence[str], Sequence[int] | None], str] | None = None


class Submission[T](Protocol):
    """The submit_* tool a step ends with: its spec, and the check of what the model submitted."""

    @property
    def spec(self) -> ToolSpec: ...

    def parse(self, arguments: Mapping[str, Any]) -> T | list[str]: ...  # output, or problems to send back
