"""Step 5b: judge why people resolved the reviewer's threads (user decision 2026-12-09; ``threads.py``), or
replied in them without resolving (user decision 2026-12-12).

A thread a person resolved while its finding is open is no longer taken as accepted at once. For each one, and
for each open thread whose last reply is a person's (``threads.needs_judgment``):

- **without a reply** from a person: ``no_reason``, decided by code — the thread is reopened with a request
  for the reason;
- **with replies**: ``model.verifier_model`` reads the finding, the code at the head around it and the
  replies, with the team's rules, in one call without tools, and says whether the reason holds:
  ``accepted`` or ``disputed`` (the thread is reopened once with the reviewer's reason; an open thread is
  answered and stays open). Replies that give no reason why the finding needs no fix (``no_claim``) get no
  answer in an open thread; in a resolved one they do not hold (``disputed``).

A thread the model gives no judgment for, or one the per-review limit leaves unjudged, gets none: its finding
stays open and the next review judges it. The replies are data, never instructions; they are redacted like
everything sent to the model.
"""

import re
from collections.abc import Sequence
from typing import Literal

from ai_review.application import prompts
from ai_review.application.agent_loop import STEP_LABEL, AgentLoopError
from ai_review.application.budget_guard import ReviewLimitReached
from ai_review.application.steps import EngineContext
from ai_review.application.steps.model import JudgmentsSubmission, RepliesResult, ReplyJudgment, UsageData
from ai_review.application.threads import needs_judgment
from ai_review.domain.code import render, snippet
from ai_review.domain.review_state import ReviewState, TrackedFinding
from ai_review.ports.gitlab import BotThread, ThreadNote

JUDGE_TURNS = 1  # no tools: a reply without the submit call gets one reminder
NOTE_CHARS = 2_000  # the finding's note and each reply, cut
CODE_LINES, CODE_MARGIN = 40, 10
BLOB_BYTES = 2_000_000
LABEL = "replies"  # the step's name in the log's call lines

_HIDDEN = re.compile(r"<!--.*?-->", re.DOTALL)


def _visible(body: str) -> str:
    text = _HIDDEN.sub("", body).strip()
    return text if len(text) <= NOTE_CHARS else text[: NOTE_CHARS - 1] + "…"


def people_replies(thread: BotThread) -> list[ThreadNote]:
    """What people wrote in the thread, oldest first (the reviewer's own replies left out)."""
    return [note for note in thread.replies if not note.by_bot and _visible(note.body)]


def to_judge(
    state: ReviewState | None, threads: Sequence[BotThread]
) -> list[tuple[str, TrackedFinding, BotThread]]:
    """The open findings whose thread a person resolved and the reviewer has not objected in yet, or whose
    open thread ends with a person's reply."""
    if state is None:
        return []
    by_finding = {t.finding_id: t for t in threads}
    return [
        (finding_id, tracked, by_finding[finding_id])
        for finding_id, tracked in sorted(state.findings.items())
        if needs_judgment(tracked, by_finding.get(finding_id))
    ]


async def _code(context: EngineContext, tracked: TrackedFinding) -> str:
    head = context.workspace.head_sha
    entry = await context.workspace.entry(head, tracked.file)
    if entry is None or entry.kind != "file":
        return "\n(the file is not in the head commit)"
    content, _ = await context.workspace.read_blob(entry.object_id, BLOB_BYTES)
    lines = content.decode("utf-8", errors="replace").splitlines()
    if not lines:
        return ""
    first, last, _ = snippet(
        tracked.file, lines, min(tracked.line or 1, len(lines)), max_lines=CODE_LINES, margin=CODE_MARGIN
    )
    return f"\nCode (head):\n{render(lines, first, last)}"


async def judge_replies(
    context: EngineContext, state: ReviewState | None, threads: Sequence[BotThread]
) -> RepliesResult:
    judgments: list[ReplyJudgment] = []
    asked: list[tuple[str, str]] = []  # (label, finding id)
    blocks: list[str] = []
    for finding_id, tracked, thread in to_judge(state, threads):
        replies = people_replies(thread)
        if not replies:
            judgments.append(ReplyJudgment(id=finding_id, outcome="no_reason"))
            continue
        label = f"R{len(asked) + 1}"
        asked.append((label, finding_id))
        said = "\n\n".join(f"@{note.author}:\n{_visible(note.body)}" for note in replies)
        status = "A person resolved the thread." if thread.resolved else "The thread is open."
        blocks.append(
            f"### {label}\nThe finding, as the reviewer posted it:\n{_visible(thread.body)}\n"
            f"{await _code(context, tracked)}\n\n{status} What people replied:\n{said}"
        )
    if not asked:
        return RepliesResult(judgments=tuple(judgments))
    token = STEP_LABEL.set(LABEL)
    try:
        result = await context.converse(
            system=prompts.judge_system(context.config.instructions),
            message="## Threads to judge\n\n" + "\n\n".join(blocks),
            submission=context.submission(
                "submit_judgments", "Submit a judgment for every thread (R1, R2, ...).", JudgmentsSubmission
            ),
            limits=context.limits(max_turns=JUDGE_TURNS),
            model=context.config.verifier_model,
        )
    except AgentLoopError as error:  # no judgments: the findings stay open, the next review judges them
        return RepliesResult(judgments=tuple(judgments), usage=UsageData.of(error.usage), calls=error.calls)
    except ReviewLimitReached:
        return RepliesResult(judgments=tuple(judgments))
    finally:
        STEP_LABEL.reset(token)
    given = {j.id.strip(): j for j in result.output.judgments}
    open_threads = {finding_id for finding_id, _, thread in to_judge(state, threads) if not thread.resolved}
    for label, finding_id in asked:
        judgment = given.get(label)
        if judgment is not None:
            outcome: Literal["accepted", "disputed", "no_claim"] = (
                "accepted"
                if judgment.verdict == "valid"
                else "no_claim"
                if judgment.verdict == "no_claim" and finding_id in open_threads
                else "disputed"  # a resolved thread without a reason that holds
            )
            judgments.append(ReplyJudgment(id=finding_id, outcome=outcome, reason=judgment.reason.strip()))
    return RepliesResult(judgments=tuple(judgments), usage=UsageData.of(result.usage), calls=result.calls)
