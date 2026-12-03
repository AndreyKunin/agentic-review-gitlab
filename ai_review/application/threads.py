"""Thread lifecycle: open, fixed, obsolete, accepted, reopened (design §3.6) — pure decisions, no I/O.

``plan_threads`` takes what the MR remembers (the state), what it shows (the reviewer's threads, read again
just before publishing) and what this review found (confirmed findings, rechecks), and decides every finding's
new state, which findings get a new thread, and which threads get a reply. Every decision is "create if
missing" or "set to a state", so planning again after a crash mid-publish posts nothing twice (design §4.7):

- a thread already resolved is not resolved again; a reappeared finding's thread is reopened only if resolved;
- a finding whose thread already exists (its marker is in the MR) gets no new thread;
- a thread the reviewer resolved itself is never mistaken for one a person resolved;
- a thread the state does not know is adopted from its hidden details.

People may reopen a thread the reviewer resolved, or one they accepted; the reviewer leaves it as they set it.
"""

from collections.abc import Sequence
from dataclasses import dataclass, replace
from typing import Literal

from ai_review.application.steps.model import FindingData, Recheck
from ai_review.domain.findings import FindingState, Severity
from ai_review.domain.fingerprints import FindingId
from ai_review.domain.review_state import ReviewState, TrackedFinding, decode_finding_details
from ai_review.ports.gitlab import BotThread

type Change = Literal["new", "reappeared", "still_open", "fixed", "obsolete", "accepted", "unchanged"]
type ReplyKind = Literal["fixed", "obsolete", "reappeared"]


@dataclass(frozen=True)
class ThreadRules:
    severity_threshold: Severity  # review.severity_threshold: below it, a summary row only
    fail_on: Severity  # gate.fail_on: at or above it, a finding blocks and always gets a thread
    max_inline_comments: int  # review.max_inline_comments
    focus: tuple[str, ...]  # review.focus: category order for ties


@dataclass(frozen=True)
class ThreadReply:
    discussion_id: str
    finding_id: FindingId
    kind: ReplyKind  # fixed / obsolete: reply and resolve; reappeared: reply and reopen


@dataclass(frozen=True)
class ThreadPlan:
    findings: dict[FindingId, TrackedFinding]  # every finding's new state, for the state block
    new_threads: tuple[FindingData, ...]  # in the §3.6 order
    replies: tuple[ThreadReply, ...]
    changes: dict[str, Change]
    rows: tuple[FindingId, ...]  # summary table order


def selection_key(finding: FindingData, focus: Sequence[str]) -> tuple[int, int, int, str, float, str]:
    """Design §3.6: severity, project rule first, category in review.focus order, file, line, id."""
    category = focus.index(finding.category) if finding.category in focus else len(focus)
    return (
        -Severity(finding.severity).rank,
        0 if finding.rule_id else 1,
        category,
        finding.file,
        finding.line if finding.line is not None else float("inf"),
        finding.id,
    )


_STATE_ORDER = {
    FindingState.OPEN: 0,
    FindingState.FIXED: 1,
    FindingState.OBSOLETE: 2,
    FindingState.ACCEPTED: 3,
}


def row_key(
    finding_id: str, finding: TrackedFinding, focus: Sequence[str]
) -> tuple[int, int, int, str, float, str]:
    """Summary table: open findings first, then fixed, obsolete, accepted; within a state the §3.6 order (the
    state block keeps the rule or category as one key, so a project rule cannot be told from a category)."""
    category = focus.index(finding.key) if finding.key in focus else len(focus)
    return (
        _STATE_ORDER[finding.state],
        -finding.severity.rank,
        category,
        finding.file,
        finding.line if finding.line is not None else float("inf"),
        finding_id,
    )


def _tracked(finding: FindingData, *, has_thread: bool, state_changed_sha: str | None) -> TrackedFinding:
    return TrackedFinding(
        severity=Severity(finding.severity),
        state=FindingState.OPEN,
        file=finding.file,
        line=finding.line,
        title=finding.title,
        key=finding.rule_id or finding.category,
        evidence=finding.evidence,
        has_thread=has_thread,
        state_changed_sha=state_changed_sha,
    )


def _accepted_by_person(thread: BotThread | None) -> bool:
    """A thread a person resolved, or deleted (no thread with the marker any more)."""
    return thread is None or (thread.resolved and not thread.resolved_by_bot)


def plan_threads(
    *,
    state: ReviewState | None,
    threads: Sequence[BotThread],
    confirmed: Sequence[FindingData],
    rechecked: Sequence[Recheck],
    rules: ThreadRules,
    head_sha: str,
) -> ThreadPlan:
    by_thread = {t.finding_id: t for t in threads}
    rechecks = {r.id: r for r in rechecked}
    result: dict[FindingId, TrackedFinding] = {}
    changes: dict[str, Change] = {}
    replies: list[ThreadReply] = []

    # 1. findings the MR already tracks — and threads the state does not know (posted by a review that crashed
    #    before saving the state), taken from their hidden details
    known = dict(state.findings) if state is not None else {}
    for posted in threads:
        if posted.finding_id not in known:
            if not posted.resolved:
                status = FindingState.OPEN
            else:
                status = FindingState.FIXED if posted.resolved_by_bot else FindingState.ACCEPTED
            adopted = decode_finding_details(posted.body, posted.finding_id, status)
            if adopted is not None:
                known[posted.finding_id] = adopted
    for finding_id, tracked in known.items():
        thread = by_thread.get(finding_id)
        if tracked.state is not FindingState.OPEN:
            result[finding_id], changes[finding_id] = tracked, "unchanged"
            continue
        if tracked.has_thread and _accepted_by_person(thread):
            result[finding_id], changes[finding_id] = (
                replace(tracked, state=FindingState.ACCEPTED),
                "accepted",
            )
            continue
        recheck = rechecks.get(finding_id)
        if recheck is not None and recheck.status in ("fixed", "obsolete"):
            new_state = FindingState.FIXED if recheck.status == "fixed" else FindingState.OBSOLETE
            result[finding_id] = replace(tracked, state=new_state, state_changed_sha=head_sha)
            changes[finding_id] = recheck.status
            if thread is not None and not thread.resolved:
                replies.append(ThreadReply(thread.discussion_id, finding_id, recheck.status))
            continue
        line = recheck.line if recheck is not None and recheck.line is not None else tracked.line
        if recheck is not None and thread is not None and thread.resolved_by_bot:
            # resolved as fixed by a review that crashed before saving, yet still in the code: reopen
            result[finding_id] = replace(tracked, line=line, state_changed_sha=head_sha)
            changes[finding_id] = "reappeared"
            replies.append(ThreadReply(thread.discussion_id, finding_id, "reappeared"))
            continue
        result[finding_id] = replace(tracked, line=line)
        changes[finding_id] = "still_open" if recheck is not None else "unchanged"

    # 2. what this review found
    needing: list[tuple[FindingData, Change]] = []
    for finding in confirmed:
        finding_id = FindingId(finding.id)
        previous = result.get(finding_id)
        thread = by_thread.get(finding_id)
        if previous is not None and previous.state in (FindingState.OPEN, FindingState.ACCEPTED):
            continue  # already reported, or accepted: never raised again
        reappeared = previous is not None
        # its thread exists already: reappeared, or posted by a publish that crashed before the note
        if thread is not None:
            if thread.resolved and not thread.resolved_by_bot and not reappeared:
                result[finding_id] = replace(
                    _tracked(finding, has_thread=True, state_changed_sha=None), state=FindingState.ACCEPTED
                )
                changes[finding_id] = "accepted"
                continue
            result[finding_id] = _tracked(
                finding, has_thread=True, state_changed_sha=head_sha if reappeared else None
            )
            changes[finding_id] = "reappeared" if reappeared else "new"
            if reappeared and thread.resolved:
                replies.append(ThreadReply(thread.discussion_id, finding_id, "reappeared"))
            continue
        needing.append((finding, "reappeared" if reappeared else "new"))

    # 3. which of the rest get a thread (design §3.6)
    open_threads = sum(1 for f in result.values() if f.state is FindingState.OPEN and f.has_thread)
    blocking = sorted(
        (f for f, _ in needing if Severity(f.severity).at_or_above(rules.fail_on)),
        key=lambda f: selection_key(f, rules.focus),
    )
    others = sorted(
        (
            f
            for f, _ in needing
            if not Severity(f.severity).at_or_above(rules.fail_on)
            and Severity(f.severity).at_or_above(rules.severity_threshold)
        ),
        key=lambda f: selection_key(f, rules.focus),
    )
    places = max(0, rules.max_inline_comments - open_threads - len(blocking))
    threaded = [*blocking, *others[:places]]
    with_thread = {f.id for f in threaded}
    for finding, change in needing:
        finding_id = FindingId(finding.id)
        sha = head_sha if change == "reappeared" else None
        result[finding_id] = _tracked(finding, has_thread=finding.id in with_thread, state_changed_sha=sha)
        changes[finding_id] = change

    rows = tuple(sorted(result, key=lambda i: row_key(i, result[i], rules.focus)))
    return ThreadPlan(
        findings=result, new_threads=tuple(threaded), replies=tuple(replies), changes=changes, rows=rows
    )
