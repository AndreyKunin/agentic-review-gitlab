"""Tier 1 state kept in the MR summary note (design §4.5).

The state block in the reviewer's summary note is the MR's memory between pipelines. When the note has no
block, or an unreadable one, the state is rebuilt from the reviewer's threads (their hidden finding details);
an MR with neither note nor threads has never been reviewed. Saving posts the note anew at the end of the MR
and deletes the one before (user decision 2026-12-25).
"""

from ai_review.domain.review_state import (
    ReviewState,
    StateBlockFound,
    StateBlockUnreadable,
    ThreadFacts,
    rebuild_state,
)
from ai_review.ports.gitlab import BotThread, GitLabPort, MrRef
from ai_review.ports.state import LoadedState


class SummaryNoteStore:
    def __init__(self, gitlab: GitLabPort) -> None:
        self.gitlab = gitlab

    async def load(self, mr: MrRef, threads: list[BotThread]) -> LoadedState:
        note = await self.gitlab.find_summary_note(mr)
        if note is not None and isinstance(note.state, StateBlockFound):
            return LoadedState(state=note.state.state, origin="stored")
        if note is None and not threads:
            return LoadedState(state=None, origin="none")
        if note is None:
            reason = "the summary note is missing"
        elif isinstance(note.state, StateBlockUnreadable):
            reason = f"the state block is unreadable: {note.state.reason}"
        else:
            reason = "the summary note has no state block"
        facts = [
            ThreadFacts(
                finding_id=t.finding_id,
                body=t.body,
                resolved=t.resolved,
                resolved_by_bot=t.resolved_by_bot,
                accepted=t.accepted,
            )
            for t in threads
        ]
        return LoadedState(state=rebuild_state(facts), origin="rebuilt", reason=reason)

    async def save(self, mr: MrRef, summary_md: str, state: ReviewState, *, shown: bool = True) -> None:
        await self.gitlab.upsert_summary_note(mr, summary_md, state, shown=shown)
