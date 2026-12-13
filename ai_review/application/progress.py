"""What a review is doing, one line per step, for people watching it: the CI job log (Tier 1) and the
service's log (Tier 2). Counts and names only: never code, a finding's text, a secret or a model's answer.
Each model call has its own line too (``agent_loop.call_line``): its tokens and the tools the model asked for.

The lines are INFO records of the logger ``ai_review.progress``; the CI job shows them as
``ai-review: <line>`` (``ai_review/logs.py``). Each ``*_line`` function builds a line from a step's result
and is pure, so the wording is tested without a review.
"""

import logging
from collections import Counter

from ai_review.application.steps.model import (
    CompressedChange,
    PreparedReview,
    RepliesResult,
    ReviewResult,
    TriageResult,
    UsageData,
    VerifyResult,
)
from ai_review.application.threads import ThreadPlan

LOGGER = "ai_review.progress"
log = logging.getLogger(LOGGER)

_EARLY = {
    "input_tokens": "the input token limit",
    "output_tokens": "the output token limit",
    "time": "the time limit",
    "turns": "the turn limit",
}


def _plural(count: int, one: str, many: str | None = None) -> str:
    return f"{count} {one if count == 1 else (many or one + 's')}"


def _tokens(count: int) -> str:
    return f"{count / 1000:.1f}k" if count >= 1000 else str(count)


def _amounts(usage: UsageData) -> str:
    cached = f" ({_tokens(usage.cached_input_tokens)} cached)" if usage.cached_input_tokens else ""
    return f"{_tokens(usage.input_tokens)} input{cached}, {_tokens(usage.output_tokens)} output tokens"


def _spent(usage: UsageData) -> str:
    return f"; {_amounts(usage)}"


def start_line(*, mr_iid: int, head_sha: str, model: str, timeout_min: int, on_demand: bool) -> str:
    kind = "on-demand review" if on_demand else "reviewing"
    return f"{kind} !{mr_iid} at {head_sha[:8]} with {model} (time limit {timeout_min}m)"


def prepare_line(prepared: PreparedReview) -> str:
    opened = len(prepared.open_findings)
    recheck = f"; {_plural(opened, 'open finding')} to recheck" if opened else ""
    placeholders = sum(1 for s in prepared.secrets if s.placeholder)
    if placeholders:  # never raised, and the summary note does not list them (user decision 2026-12-09)
        recheck += f"; placeholder secrets not raised: {placeholders}"
    if prepared.kind == "recheck_only":
        return f"prepare — no new changes since the last review{recheck}"
    files = prepared.changed_files
    added = sum(f.added_lines for f in files)
    removed = sum(f.removed_lines for f in files)
    since = {"re_review": " since the last review", "repeat": " of the last review's range, again"}.get(
        prepared.kind, ""
    )
    ignored = f", {len(prepared.ignored_files)} ignored" if prepared.ignored_files else ""
    if prepared.from_target:
        ignored += f", {len(prepared.from_target)} only from the target branch left out"
    if prepared.carried:
        ignored += f", {_plural(len(prepared.carried), 'file')} the last review could not read"
    return (
        f"prepare — {_plural(len(files), 'changed file')}{since}, +{added} -{removed} lines{ignored}{recheck}"
    )


def filter_line(change: CompressedChange) -> str:
    left_out = Counter(f.reason for f in change.filtered)
    why = ", ".join(f"{count} {reason.replace('_', ' ')}" for reason, count in sorted(left_out.items()))
    out = f"; left out: {why}" if why else ""
    return f"filter — {_plural(len(change.files), 'file')} for the model{out}"


def triage_line(triaged: TriageResult) -> str:
    focus = len({f.file for f in triaged.focus})
    trivial = len(triaged.trivial)
    return f"triage — {_plural(focus, 'file')} to read closely, {trivial} trivial{_spent(triaged.usage)}"


def review_line(reviewed: ReviewResult) -> str:
    asked = len(reviewed.investigations)
    line = (
        f"review — {_plural(len(reviewed.candidates), 'possible finding')} "
        f"({_plural(reviewed.calls, 'model call')}, {_plural(asked, 'investigation')})"
    )
    if reviewed.forced_by in _EARLY:
        line += f"; stopped early at {_EARLY[reviewed.forced_by]}"
    if reviewed.not_read:
        line += f"; {_plural(len(reviewed.not_read), 'file')} not read: the MR is too large"
    return line + _spent(reviewed.usage)


def verify_line(verified: VerifyResult) -> str:
    line = f"verify — {len(verified.confirmed)} confirmed, {len(verified.rejected)} rejected"
    statuses = Counter(r.status for r in verified.rechecked)
    if statuses:
        parts = [
            f"{statuses[s]} {s.replace('_', ' ')}"
            for s in ("still_present", "fixed", "obsolete", "placeholder")
            if statuses[s]
        ]
        line += f"; earlier findings: {', '.join(parts)}"
    if verified.unverified:
        line += f"; {len(verified.unverified)} not checked: limit reached"
    return line + _spent(verified.usage)


def replies_line(judged: RepliesResult) -> str:
    """Threads people resolved or replied in: whether their reasons hold (only when there were some)."""
    outcomes: Counter[str] = Counter(j.outcome for j in judged.judgments)
    parts = [
        f"{outcomes[o]} {text}"
        for o, text in (
            ("accepted", "accepted"),
            ("disputed", "disputed"),
            ("no_reason", "resolved without a reason"),
            ("no_claim", "no reason given"),
        )
        if outcomes[o]
    ]
    spent = _spent(judged.usage) if judged.calls else ""
    return f"replies — {_plural(len(judged.judgments), 'thread')} judged: {', '.join(parts)}{spent}"


_REPLY_WORDS = {
    "fixed": "fixed",
    "obsolete": "obsolete",
    "reappeared": "reappeared",
    "placeholder": "placeholder",
    "accepted": "accepted",
    "disputed": "reopened (reason disputed)",
    "ask_reason": "reopened (reason asked)",
    "rebutted": "answered (reason does not hold)",
}


def publish_line(plan: ThreadPlan, shown: bool = True) -> str:
    replies: Counter[str] = Counter(r.kind for r in plan.replies)
    parts = [_plural(len(plan.new_threads), "new thread")]
    parts += [f"{replies[k]} {word}" for k, word in _REPLY_WORDS.items() if replies[k]]
    note = "summary updated" if shown else "nothing open, so no summary note"
    return f"publish — {', '.join(parts)}, {note}"


def done_line(*, elapsed_ms: int, usage: UsageData) -> str:
    seconds = max(0, elapsed_ms) // 1000
    took = f"{seconds // 60}m{seconds % 60:02d}s"
    spent = f"{_amounts(usage)} in all"
    return f"done in {took} — {spent}"


def say(line: str) -> None:
    log.info("%s", line)
