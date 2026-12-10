"""Step 4: review — one agent, the whole MR (design §4.3 step 4; plan R4).

**The first message**, in a fixed order so its start is the same on every turn (providers' prompt caches serve
it): what the MR does (triage's summary), the changes to read closely — focus hunks, riskiest first, with
their numbered lines — then, in a re-review, the open findings with the MR's change around them, then the
code the changes depend on (step 3), then the change map of the reviewed range. A re-review says so first:
it shows only the changes since the last review (user decision 2026-12-09); the model fetches anything else
with its tools. The
rules are in the system prompt. Everything is redacted.

**Too large to read whole (D2).** The focus hunks and the context may take at most
``review.max_review_diff_tokens`` (``auto``: half the model's context window). Focus files are added whole,
riskiest first, while they fit; context items follow while room is left. Focus files that do not fit stay in
the change map, are named in a "not read closely" section, and make the review partial — the MR is never
reviewed as separate slices.

**The conversation**: the read-only tools over the review scope (``git_diff`` serves the compressed hunks of
step 1), at most ``review.max_turns`` rounds, used tool results shortened after two replies; it ends with
``submit_review`` — the candidate findings and the "what changed" text of the summary note.
"""

import json
from dataclasses import dataclass

from ai_review.application import prompts
from ai_review.application.steps import EngineContext
from ai_review.application.steps.filter import change_map
from ai_review.application.steps.investigate import Investigations, investigations_of
from ai_review.application.steps.model import (
    CompressedChange,
    FindingData,
    GatheredContext,
    PreparedReview,
    ReviewResult,
    ReviewSubmission,
    ScopeResult,
    TokenEstimate,
    TriageResult,
    UsageData,
)
from ai_review.domain.diff import estimate_tokens
from ai_review.ports.tools import ReviewRange, Submission, Tool

SHORTEN_AFTER = 2  # replies after which a used tool result is sent as a note (design §4.3)
REVIEW_SOURCE = "review"
VERIFY_INPUT, ESTIMATED_OUTPUT = 10_000, 5_000  # the estimate's fixed parts (design §4.4)


def scope_text(scope: ScopeResult) -> str:
    affected = "\n".join(f"- {c.component}: {c.reason}" for c in scope.affected) or "- (changed files only)"
    excluded = "\n".join(f"- {c.component}: {c.reason}" for c in scope.excluded) or "- (none)"
    return f"Affected components:\n{affected}\nExcluded components:\n{excluded}"


def diff_budget(context: EngineContext) -> int:
    """Tokens the focus hunks and the context may take (review.max_review_diff_tokens; auto: half the
    model's context window)."""
    configured = context.config.max_review_diff_tokens
    return configured if configured is not None else context.capabilities.context_window_tokens // 2


def re_review_note(prepared: PreparedReview) -> str:
    """What a re-review's first message says first."""
    return (
        f"This is a re-review. The changes below are only those since the last review (commit "
        f"{prepared.base_sha[:8]}): the merge request's earlier changes were reviewed then, and its open "
        "findings are tracked and rechecked separately — do not report them again. Each open finding is "
        "shown with the merge request's change around it, so you can tell whether the new commits touch "
        "it. Fetch any other code you need with the tools (git_diff, read_file, find_usages, ...)."
    )


def first_message(
    triage: TriageResult,
    change: CompressedChange,
    gathered: GatheredContext,
    budget: int,
    prepared: PreparedReview | None = None,
) -> tuple[str, tuple[str, ...]]:
    """The review's first message and the focus files it could not hold (D2)."""
    files = {f.path: f for f in change.files}
    focus_blocks: list[str] = []
    not_read: list[str] = []
    used = 0
    for focus in triage.focus:  # riskiest first
        summary = files.get(focus.file)
        if summary is None or summary.shown == "map_only":
            continue  # over max_file_diff_lines: its change-map line only; hunks are fetched with git_diff
        hunks = [summary.hunks[n - 1].text for n in focus.hunks if 1 <= n <= len(summary.hunks)]
        if not hunks and summary.shown in ("deleted", "renamed", "whitespace_only"):
            continue  # nothing to read closely beyond its change-map line
        title = f"### {focus.file}  ({focus.risk}: {focus.why})"
        block = "\n".join([title, *hunks])
        size = estimate_tokens(block)
        if used + size > budget:
            not_read.append(focus.file)
            continue
        focus_blocks.append(block)
        used += size
    finding_blocks: list[str] = []
    for item in gathered.findings:  # before other context: the review must see what is still open
        block = f"### {item.title}\n{item.text}"
        size = estimate_tokens(block)
        if used + size > budget:
            continue
        finding_blocks.append(block)
        used += size
    context_blocks: list[str] = []
    for item in gathered.items:
        block = f"### {item.title} — {item.file}\n{item.text}"
        size = estimate_tokens(block)
        if used + size > budget:
            continue
        context_blocks.append(block)
        used += size
    sections = []
    if prepared is not None and prepared.kind == "re_review":
        sections.append(f"## Re-review\n{re_review_note(prepared)}")
    sections.append(f"## What the merge request does\n{triage.summary}")
    sections.append("## Changes to read closely, riskiest first\n" + ("\n\n".join(focus_blocks) or "(none)"))
    if finding_blocks:
        sections.append(
            "## Open findings of earlier reviews, with the merge request's change around them\n"
            + "\n\n".join(finding_blocks)
        )
    if context_blocks:
        sections.append("## Code these changes depend on\n" + "\n\n".join(context_blocks))
    if gathered.notes:
        sections.append("## Not found\n" + "\n".join(f"- {n}" for n in gathered.notes))
    if not_read:
        sections.append(
            "## Not read closely: the merge request is too large to read whole\n"
            + "\n".join(f"- {p}" for p in not_read)
            + "\nTheir hunks are fetched with git_diff only if a change above depends on them."
        )
    re_review = prepared is not None and prepared.kind == "re_review"
    since = " since the last review" if re_review else " of the merge request"
    sections.append(f"## Every change{since}\n{change_map(change)}")
    return "\n\n".join(sections), tuple(not_read)


def estimate(first_message_tokens: int) -> TokenEstimate:
    """The review's expected tokens (design §4.4): its first request — system prompt, tool specs and first
    message — is sent again on each of about four turns, verification adds a fixed part; a judgment to
    recalibrate from llm_usage."""
    return TokenEstimate(input_tokens=4 * first_message_tokens + VERIFY_INPUT, output_tokens=ESTIMATED_OUTPUT)


@dataclass(frozen=True)
class ReviewRequest:
    """What the review sends on its first turn; every later turn sends it again, plus the conversation."""

    system: str
    message: str
    not_read: tuple[str, ...]
    submission: Submission[ReviewSubmission]
    tools: tuple[Tool, ...]

    def tokens(self) -> int:
        """Its size as the provider counts it, roughly: characters ÷ 4 of the texts and the tool specs."""
        specs = [self.submission.spec, *(t.spec for t in self.tools)]
        schemas = json.dumps([[s.name, s.description, dict(s.input_schema)] for s in specs])
        return estimate_tokens(self.system) + estimate_tokens(self.message) + estimate_tokens(schemas)


def review_request(
    context: EngineContext,
    prepared: PreparedReview,
    triage: TriageResult,
    change: CompressedChange,
    gathered: GatheredContext,
    investigations: Investigations | None = None,
) -> ReviewRequest:
    message, not_read = first_message(triage, change, gathered, diff_budget(context), prepared)
    review_range = ReviewRange(base=prepared.base_sha, head=prepared.head_sha)
    extra: list[Tool] = (
        [investigations]
        if investigations is not None and context.config.investigations.max_per_review > 0
        else []
    )
    return ReviewRequest(
        system=prompts.review_system(
            context.config.focus, context.config.instructions, scope_text(triage.scope)
        ),
        message=message,
        not_read=not_read,
        submission=context.submission(
            "submit_review",
            "Submit the problems found (an empty list if none) and what changed.",
            ReviewSubmission,
        ),
        tools=(*context.tools(review_range), *extra),
    )


async def review(
    context: EngineContext,
    prepared: PreparedReview,
    triage: TriageResult,
    change: CompressedChange,
    gathered: GatheredContext,
    investigations: Investigations | None = None,
) -> ReviewResult:
    request = review_request(context, prepared, triage, change, gathered, investigations)
    message, not_read = request.message, request.not_read
    limits = context.limits(max_turns=context.config.max_turns)
    result = await context.converse(
        system=request.system,
        message=message,
        submission=request.submission,
        limits=limits.with_shortening(SHORTEN_AFTER),
        tools=list(request.tools),
    )
    found: dict[str, FindingData] = {}
    for item in result.output.findings:
        data = FindingData.from_submission(item, REVIEW_SOURCE)
        found.setdefault(data.id, data)
    children = investigations_of(investigations)
    return ReviewResult(
        candidates=tuple(found.values()),
        what_changed=result.output.what_changed.strip(),
        first_message_tokens=estimate_tokens(context.redact(message)),
        not_read=not_read,
        usage=sum((c.usage for c in children), UsageData.of(result.usage)),
        calls=result.calls + sum(c.calls for c in children),
        investigations=children,
        forced_by=result.forced_by,
    )
