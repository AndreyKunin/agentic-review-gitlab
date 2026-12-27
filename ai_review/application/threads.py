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

**A person resolves an open finding's thread** (user decision 2026-12-09). The reviewer judges why
(``steps/replies.py``) before it accepts the finding:

- the person replied with a reason that holds → accepted, with a reply saying so;
- the reason does not hold → the thread is reopened with the reviewer's reason, once: the reply carries
  ``OBJECTION_MARKER``, and a person who resolves the thread again has the last word (accepted);
- no reply → the thread is reopened with a request for the reason (``ASKED_MARKER``), each time;
- no judgment yet (resolved while the review ran) → the finding stays open; the next review judges it.

**A person replies in an open finding's thread without resolving it** (user decision 2026-12-12): the reviewer
judges the reply the same way, while it is the thread's last word:

- a reason that holds → accepted, the reply says so and resolves the thread;
- a reason that does not hold → the thread stays open with the reviewer's answer (``rebutted``), which carries
  ``OBJECTION_MARKER``: a person who then resolves the thread has the last word (accepted);
- a reply that gives no reason why the finding needs no fix (a question, "will fix") → no answer.

A deleted thread is accepted as before: there is nothing to reopen.
"""

import re
from collections.abc import Sequence
from dataclasses import dataclass, replace
from typing import Literal

from ai_review.application.steps.model import FindingData, Recheck, ReplyJudgment
from ai_review.domain.findings import FindingState, Severity, brief_of
from ai_review.domain.fingerprints import FindingId
from ai_review.domain.review_state import ReviewState, TrackedFinding, decode_finding_details
from ai_review.ports.gitlab import BotThread

type Change = Literal[
    "new", "reappeared", "still_open", "fixed", "obsolete", "accepted", "unchanged", "reopened"
]
# fixed / obsolete / placeholder / accepted: reply and resolve (accepted: resolved again — GitLab unresolves a
# thread when a reply without "resolve" is published); reappeared / disputed / ask_reason: reply and reopen;
# rebutted: reply only (an open thread's reply did not hold)
type ReplyKind = Literal[
    "fixed", "obsolete", "reappeared", "placeholder", "accepted", "disputed", "ask_reason", "rebutted"
]

OBJECTION_MARKER = "<!-- ai-review:objection -->"  # the reviewer disagreed with a person's reason, once
ASKED_MARKER = "<!-- ai-review:asked -->"  # the reviewer asked why a thread was resolved


@dataclass(frozen=True)
class ThreadRules:
    severity_threshold: Severity  # review.severity_threshold: below it, a summary row only
    fail_on: Severity  # gate.fail_on: at or above it, a finding blocks and always gets a thread
    max_inline_comments: int | None  # review.max_inline_comments; None: no limit (Tier 3, design §4.11)
    focus: tuple[str, ...]  # review.focus: category order for ties


@dataclass(frozen=True)
class ThreadReply:
    discussion_id: str
    finding_id: FindingId
    kind: ReplyKind
    reason: str = (
        ""  # the reviewer's reason (placeholder, accepted, disputed): model text, made safe when posted
    )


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
        brief=brief_of(finding.brief or finding.explanation_md),
        found_sha=finding.commit,
    )


def _accepted_by_person(thread: BotThread | None) -> bool:
    """A thread a person resolved, or deleted (no thread with the marker any more)."""
    return thread is None or (thread.resolved and not thread.resolved_by_bot)


def objected(thread: BotThread) -> bool:
    """The reviewer has already disagreed with a reason in this thread: a person's next resolve is final."""
    return any(note.by_bot and OBJECTION_MARKER in note.body for note in thread.replies)


_HIDDEN = re.compile(r"<!--.*?-->", re.DOTALL)


def awaits_answer(thread: BotThread) -> bool:
    """A person wrote the thread's last reply (hidden markers alone are no reply)."""
    said = [note for note in thread.replies if _HIDDEN.sub("", note.body).strip()]
    return bool(said) and not said[-1].by_bot


def needs_judgment(tracked: TrackedFinding, thread: BotThread | None) -> bool:
    """An open finding whose thread a person resolved, and the reviewer has not objected in it yet — or whose
    open thread ends with a person's reply (user decision 2026-12-12)."""
    if tracked.state is not FindingState.OPEN or not tracked.has_thread or thread is None:
        return False
    if thread.resolved:
        return not thread.resolved_by_bot and not objected(thread)
    return awaits_answer(thread)


def plan_threads(
    *,
    state: ReviewState | None,
    threads: Sequence[BotThread],
    confirmed: Sequence[FindingData],
    rechecked: Sequence[Recheck],
    rules: ThreadRules,
    head_sha: str,
    judgments: Sequence[ReplyJudgment] = (),
) -> ThreadPlan:
    by_thread = {t.finding_id: t for t in threads}
    rechecks = {r.id: r for r in rechecked}
    judged = {j.id: j for j in judgments}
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
            elif posted.resolved_by_bot and not posted.accepted:
                status = FindingState.FIXED
            else:
                status = FindingState.ACCEPTED
            adopted = decode_finding_details(posted.body, posted.finding_id, status)
            if adopted is not None:
                known[posted.finding_id] = adopted
    for finding_id, tracked in known.items():
        thread = by_thread.get(finding_id)
        if tracked.state is not FindingState.OPEN:
            result[finding_id], changes[finding_id] = tracked, "unchanged"
            continue
        judgment: ReplyJudgment | None = None
        if tracked.has_thread and _accepted_by_person(thread):
            if thread is None or not needs_judgment(
                tracked, thread
            ):  # deleted, or resolved after an objection
                result[finding_id], changes[finding_id] = (
                    replace(tracked, state=FindingState.ACCEPTED),
                    "accepted",
                )
                continue
            judgment = judged.get(finding_id)
        elif thread is not None and needs_judgment(tracked, thread):  # open, a person's reply unanswered
            judgment = judged.get(finding_id)
        if thread is not None and judgment is not None and judgment.outcome == "accepted":
            result[finding_id], changes[finding_id] = (
                replace(tracked, state=FindingState.ACCEPTED),
                "accepted",
            )
            replies.append(ThreadReply(thread.discussion_id, finding_id, "accepted", judgment.reason))
            continue
        recheck = rechecks.get(finding_id)
        if recheck is not None and recheck.status in ("fixed", "obsolete", "placeholder"):
            new_state = FindingState.FIXED if recheck.status == "fixed" else FindingState.OBSOLETE
            result[finding_id] = replace(tracked, state=new_state, state_changed_sha=head_sha)
            changes[finding_id] = "fixed" if recheck.status == "fixed" else "obsolete"
            if thread is not None and not thread.resolved:
                reason = recheck.reason if recheck.status == "placeholder" else ""
                replies.append(ThreadReply(thread.discussion_id, finding_id, recheck.status, reason))
            continue
        line = recheck.line if recheck is not None and recheck.line is not None else tracked.line
        if judgment is not None and thread is not None and not thread.resolved:  # an open thread's reply
            result[finding_id], changes[finding_id] = replace(tracked, line=line), "still_open"
            if judgment.outcome == "disputed":
                replies.append(ThreadReply(thread.discussion_id, finding_id, "rebutted", judgment.reason))
            continue
        if judgment is not None and thread is not None:  # disputed, or resolved without a reason: reopened
            result[finding_id], changes[finding_id] = replace(tracked, line=line), "reopened"
            kind: ReplyKind = "disputed" if judgment.outcome == "disputed" else "ask_reason"
            replies.append(ThreadReply(thread.discussion_id, finding_id, kind, judgment.reason))
            continue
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
    if rules.max_inline_comments is None:
        threaded = [*blocking, *others]
    else:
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
