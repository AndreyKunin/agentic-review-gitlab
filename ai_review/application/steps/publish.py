"""Step 7: publish one batch review (design §3.6, §4.7).

1. Read the reviewer's threads again (the MR is the source of truth) and the MR's state (summary note, or
   rebuilt from the threads).
2. Plan every finding's new state and the thread actions (``application/threads.py``).
3. Post them as one batch review: new threads, replies that resolve fixed or obsolete threads, replies that
   reopen reappeared ones or ones resolved without a reason that holds, replies that accept a person's reason
   (the GitLab client deletes the bot's leftover drafts first).
4. Edit the one summary note: the open findings, each with its brief, and the hidden state block. With
   nothing open the note is deleted and the state kept in the bot's draft, which only the bot sees.

Repeating the step changes nothing that is already there. Text that comes from the model or the MR is escaped
before it reaches a note: a line starting with ``/`` would run a GitLab quick action as the bot, ``@name``
would notify people, and ``<!--`` could fake one of the reviewer's hidden markers. Recorded from GitLab 19.6:
``&#47;`` at a line start stops a quick action, but GitLab decodes ``&#64;`` and links the mention anyway, so
mentions get a zero-width space after the ``@`` instead.
"""

import re
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass

from ai_review.application.steps.model import ChangedFileData, EngineResult, FindingData
from ai_review.application.threads import (
    ASKED_MARKER,
    OBJECTION_MARKER,
    ThreadPlan,
    ThreadReply,
    ThreadRules,
    plan_threads,
)
from ai_review.domain.findings import FindingState, Severity, brief_of
from ai_review.domain.fingerprints import FindingId
from ai_review.domain.review_state import (
    ACCEPTED_MARKER,
    GateState,
    ReviewState,
    TrackedFinding,
    encode_finding_details,
    finding_marker,
)
from ai_review.ports.gitlab import (
    DiffRefs,
    GitLabPort,
    LinePosition,
    MrSnapshot,
    NewThread,
    Reply,
    ReviewItem,
)
from ai_review.ports.state import LoadedState, MrStateStore

ICONS = {Severity.CRITICAL: "🔴", Severity.HIGH: "🟠", Severity.MEDIUM: "🟡", Severity.LOW: "⚪"}
NO_SECRET_SCAN = (
    "⚠️ Secret detection did not run before this review: the code was sent to the model unscanned."
)
_MENTION = re.compile(r"@(?=[\w.-])")
NO_MENTION = "@\u200b"  # a zero-width space after "@": shown as "@", but GitLab sees no mention


def safe_text(text: str) -> str:
    """Model or MR text for a note: no quick actions, no mentions, no hidden comments."""
    lines = []
    for line in text.replace("<!--", "&lt;!--").split("\n"):
        stripped = line.lstrip()
        if stripped.startswith("/"):
            line = line[: len(line) - len(stripped)] + "&#47;" + stripped[1:]
        lines.append(_MENTION.sub(NO_MENTION, line))
    return "\n".join(lines)


def code_block(text: str, language: str = "") -> str:
    """A fenced block that the text cannot close (the fence is longer than any backtick run in it)."""
    longest = max((len(run) for run in re.findall(r"`+", text)), default=0)
    fence = "`" * max(3, longest + 1)
    return f"{fence}{language}\n{text.replace('<!--', '&lt;!--')}\n{fence}"


def cell(text: str) -> str:
    """Text for a Markdown table cell: one line, no column breaks."""
    return safe_text(" ".join(text.split())).replace("|", "\\|")


def _where(file: str, line: int | None) -> str:
    return f"`{file}:{line}`" if line else f"`{file}`"


def thread_body(finding: FindingData, *, placed: bool) -> str:
    severity = Severity(finding.severity)
    label = f"{severity.value.capitalize()} — {cell(finding.category)}"
    head = f"{ICONS[severity]} **{label}** · finding `{finding.id}`"
    if not placed:
        head += f" · {_where(finding.file, finding.line)}"
    parts = [head, f"**{cell(finding.title)}**", safe_text(finding.explanation_md.strip())]
    parts.append("Evidence:\n" + code_block(finding.evidence))
    if finding.suggestion:
        parts.append("Suggested fix:\n" + safe_text(finding.suggestion.strip()))
    if finding.rule_id:
        parts.append(f"Rule: `{cell(finding.rule_id)}`")
    tracked = TrackedFinding(
        severity=severity,
        state=FindingState.OPEN,
        file=finding.file,
        line=finding.line,
        title=finding.title,
        key=finding.rule_id or finding.category,
        evidence=finding.evidence,
        has_thread=True,
        state_changed_sha=None,
        brief=brief_of(finding.brief or finding.explanation_md),
        found_sha=finding.commit,
    )
    parts.append(f"{finding_marker(FindingId(finding.id))}\n{encode_finding_details(tracked)}")
    return "\n\n".join(parts)


AGAIN = "If you still disagree, resolve the thread again: the finding is then accepted."
DISAGREE = "If you still disagree, resolve the thread: the finding is then accepted."
ASK_REASON = (
    "↩️ Reopened: please reply why this finding needs no fix, then resolve the thread. The reviewer checks "
    "the "
    "reason at the next review."
)


def reply_body(kind: str, head_sha: str, reason: str = "") -> str:
    short = head_sha[:7]
    said = safe_text(" ".join(reason.split()))
    return {
        "fixed": f"✅ Fixed in `{short}`.",
        "obsolete": f"No longer applies: the code was changed or removed in `{short}`.",
        "reappeared": f"⚠️ Reappeared in `{short}`.",
        "placeholder": f"✅ Not raised any more: {said}.",
        "accepted": f"👍 Accepted: {said}\n\n{ACCEPTED_MARKER}",
        "disputed": f"↩️ Reopened: the reason given does not hold. {said}\n\n{AGAIN}\n\n{OBJECTION_MARKER}",
        "rebutted": f"↩️ The reason given does not hold. {said}\n\n{DISAGREE}\n\n{OBJECTION_MARKER}",
        "ask_reason": f"{ASK_REASON}\n\n{ASKED_MARKER}",
    }[kind]


def reply_item(reply: ThreadReply, head_sha: str) -> Reply:
    """The reply's note and what it does to its thread."""
    body = reply_body(reply.kind, head_sha, reply.reason)
    if reply.kind in ("reappeared", "disputed", "ask_reason"):
        return Reply(reply.discussion_id, body, reopen=True)
    if reply.kind == "rebutted":  # the person left the thread open: it stays so
        return Reply(reply.discussion_id, body)
    # accepted too: GitLab unresolves a thread when a reply without "resolve" is published, which reopened
    # threads people had resolved (UAT, 2026-12-10); resolved again, GitLab names the bot as the resolver
    return Reply(reply.discussion_id, body, resolve=True)


def position(finding: FindingData, files: Sequence[ChangedFileData]) -> LinePosition | None:
    if finding.line is None:
        return None
    old_path = next((f.old_path for f in files if f.path == finding.file and f.old_path), finding.file)
    if finding.side == "old":
        return LinePosition(new_path=finding.file, old_path=old_path, new_line=None, old_line=finding.line)
    return LinePosition(new_path=finding.file, old_path=old_path, new_line=finding.line)


def review_items(plan: ThreadPlan, result: EngineResult) -> list[ReviewItem]:
    items: list[ReviewItem] = []
    head = result.prepared.head_sha
    for finding in plan.new_threads:
        where = position(finding, result.prepared.changed_files)
        items.append(NewThread(FindingId(finding.id), thread_body(finding, placed=where is not None), where))
    items.extend(reply_item(reply, head) for reply in plan.replies)
    return items


@dataclass(frozen=True)
class SummaryExtras:
    verdict: str | None = None  # the gate's verdict line (plan step 10)
    notes: tuple[str, ...] = ()  # e.g. a partial review, a rebuilt state


NOT_REVIEWED_NAMED = 10  # files named in the summary note's not-reviewed line; the rest are counted


def not_reviewed_line(result: EngineResult) -> str:
    """Design §4.3 step 1: what the model never saw, counted by reason and named, so nothing disappears
    silently."""
    reasons = Counter(f.reason for f in result.filtered)
    paths = sorted(f.path for f in result.filtered)
    named = ", ".join(f"`{cell(p)}`" for p in paths[:NOT_REVIEWED_NAMED])
    more = f" and {len(paths) - NOT_REVIEWED_NAMED} more" if len(paths) > NOT_REVIEWED_NAMED else ""
    counts = ", ".join(f"{reason} {n}" for reason, n in sorted(reasons.items()))
    files = f"{len(paths)} file{'s' * (len(paths) != 1)}"
    return f"**Not reviewed:** {files} ({counts}): {named}{more}."


def open_rows(plan: ThreadPlan) -> list[FindingId]:
    """The summary table's rows: open findings only — fixed, obsolete and accepted ones leave it (user
    decision 2026-12-09)."""
    return [f for f in plan.rows if plan.findings[f].state is FindingState.OPEN]


def note_shown(result: EngineResult, plan: ThreadPlan) -> bool:
    """The summary note is shown while something is open or the review could not check everything (a partial
    review, no secret detection); otherwise the state is kept out of sight (user decision 2026-12-09)."""
    return bool(open_rows(plan)) or result.partial is not None or not result.prepared.secret_detection_ran


def explanation_in(thread_body_md: str) -> str:
    """The explanation of a finding thread's first note (``thread_body``: head, title, explanation, ...)."""
    parts = thread_body_md.split("\n\n")
    return parts[2] if len(parts) > 2 else ""  # the third paragraph


FOOTER = (
    "<sub>A finding needs no fix? Reply why in its thread, then resolve it: the reviewer checks the "
    "reason.</sub>"
)


def summary_note(
    result: EngineResult,
    plan: ThreadPlan,
    extras: SummaryExtras = SummaryExtras(),
    briefs: Mapping[FindingId, str] | None = None,
) -> str:
    """The note's text. ``briefs``: for findings posted before briefs existed, taken from their threads."""
    prepared = result.prepared
    head = prepared.head_sha
    files = len(prepared.changed_files)
    added = sum(f.added_lines for f in prepared.changed_files)
    removed = sum(f.removed_lines for f in prepared.changed_files)
    title = f"### 🤖 AI review — `{head[:7]}`"
    if prepared.kind != "recheck_only":
        title += f" ({files} file{'s' * (files != 1)}, +{added} / -{removed})"
    rows = open_rows(plan)
    if not note_shown(result, plan):
        return f"{title}\n\nNo open issues."  # kept out of sight: only the state needs it
    parts = [title]
    if rows:
        table = ["| Severity | Where | Issue |", "|---|---|---|"]
        explained = []
        for finding_id in rows:
            f = plan.findings[finding_id]
            severity = f"{ICONS[f.severity]} {f.severity.value.capitalize()}"
            table.append(f"| {severity} | {_where(f.file, f.line)} | {cell(f.title)} |")
            brief = f.brief or (briefs or {}).get(finding_id, "")
            if brief:
                explained.append(f"- **{cell(f.title)}** — {cell(brief)}")
        parts.append("**Open issues**\n\n" + "\n".join(table))
        if explained:
            parts.append("\n".join(explained))
    else:
        parts.append("**Open issues:** none.")
    if result.filtered:
        parts.append(not_reviewed_line(result))
    if result.investigations:
        asked = " · ".join(
            f"{cell(i.question)} → {cell(i.answer)} ({i.status}{', unverified' if i.unverified else ''})"
            for i in result.investigations
        )
        parts.append(f"**Investigations:** {asked}")
    if not prepared.secret_detection_ran:
        parts.append(NO_SECRET_SCAN)
    if extras.verdict:
        parts.append(f"**Verdict:** {extras.verdict}")
    parts.extend(extras.notes)
    if rows:
        parts.append(FOOTER)
    return "\n\n".join(parts)


type GateHook = Callable[[ThreadPlan, LoadedState], tuple[GateState, str | None, str | None]]


@dataclass(frozen=True)
class PublishOutcome:
    plan: ThreadPlan
    state: ReviewState
    loaded: LoadedState
    moved_to_mr: tuple[FindingId, ...]
    shown: bool = True  # False: nothing open, so the summary note was taken out of sight


async def publish(
    *,
    gitlab: GitLabPort,
    store: MrStateStore,
    mr: MrSnapshot,
    result: EngineResult,
    rules: ThreadRules,
    gate: GateState = GateState.NONE,
    gate_sha: str | None = None,
    extras: SummaryExtras = SummaryExtras(),
    decide: GateHook | None = None,
) -> PublishOutcome:
    """Post one review and save the MR's state. Safe to repeat after a crash at any point.

    ``decide`` (the gate check) sees the planned findings and returns the gate state, its commit and the
    verdict line for the summary note; without it, ``gate``, ``gate_sha`` and ``extras.verdict`` are used as
    given.
    """
    threads = await gitlab.list_bot_threads(mr.ref)
    loaded = await store.load(mr.ref, threads)
    plan = plan_threads(
        state=loaded.state,
        threads=threads,
        confirmed=result.verify.confirmed,
        rechecked=result.verify.rechecked,
        rules=rules,
        head_sha=result.prepared.head_sha,
        judgments=result.replies.judgments,
    )
    prepared = result.prepared
    diff_refs = mr.diff_refs or DiffRefs(
        base_sha=prepared.merge_base, start_sha=prepared.target_sha, head_sha=prepared.head_sha
    )
    published = await gitlab.publish_review(mr.ref, diff_refs, review_items(plan, result))
    verdict = extras.verdict
    if decide is not None:
        gate, gate_sha, verdict = decide(plan, loaded)
    state = ReviewState(
        gate=gate,
        gate_sha=gate_sha,
        last_reviewed_sha=prepared.head_sha,
        findings=plan.findings,
        unread=result.unread,  # read by the next review (user decision 2026-12-09)
        # where this review's diff began; a recheck read no diff and keeps the one before
        last_reviewed_base=(
            prepared.base_sha
            if prepared.kind != "recheck_only"
            else (loaded.state.last_reviewed_base if loaded.state is not None else None)
        ),
    )
    notes = extras.notes
    if loaded.origin == "rebuilt":
        notes = (
            *notes,
            f"<sub>The review state was rebuilt from the threads: {cell(loaded.reason or '')}.</sub>",
        )
    briefs = {t.finding_id: brief_of(explanation_in(t.body)) for t in threads}
    shown = note_shown(result, plan)
    body = summary_note(result, plan, SummaryExtras(verdict, notes), briefs)
    await store.save(mr.ref, body, state, shown=shown)
    return PublishOutcome(
        plan=plan, state=state, loaded=loaded, moved_to_mr=published.moved_to_mr, shown=shown
    )
