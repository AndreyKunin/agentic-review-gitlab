"""``ai-review run --dry-run`` (design §3.3): GitLab is read as usual, but nothing is written.

The review, thread replies and summary note the run would post are kept and printed instead. Reads see the MR
as it is, so a dry run shows exactly what a real run would post next.
"""

from collections.abc import Sequence
from dataclasses import dataclass, field

from ai_review.domain.review_state import ReviewState
from ai_review.domain.secrets import SecretValue
from ai_review.ports.gitlab import (
    BotThread,
    DiffRefs,
    GitLabPort,
    GitLabUser,
    MrDiscussion,
    MrNote,
    MrRef,
    MrSnapshot,
    NewThread,
    NoteRef,
    PipelineJob,
    PipelineRef,
    ProjectInfo,
    PublishedReview,
    Reply,
    ReviewItem,
    SummaryNote,
    TokenInfo,
    TreeEntry,
)


@dataclass
class DryRunGitLab:
    """A GitLabPort that delegates reads and records writes."""

    inner: GitLabPort
    items: list[ReviewItem] = field(default_factory=list)
    summary: str | None = None
    state: ReviewState | None = None
    shown: bool = True
    replies: list[tuple[str, str]] = field(default_factory=list)
    resolved: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    async def get_merge_request(self, mr: MrRef) -> MrSnapshot:
        return await self.inner.get_merge_request(mr)

    async def project_id(self, path_or_id: str) -> int:
        return await self.inner.project_id(path_or_id)

    async def read_repository_file(self, project_id: int, path: str, ref: str) -> bytes | None:
        return await self.inner.read_repository_file(project_id, path, ref)

    async def get_repository_tree(self, project_id: int, ref: str, depth: int) -> list[TreeEntry]:
        return await self.inner.get_repository_tree(project_id, ref, depth)

    async def get_member_access_level(self, project_id: int, user_id: int) -> int:
        return await self.inner.get_member_access_level(project_id, user_id)

    async def get_user(self, token: SecretValue, *, bearer: bool = False) -> GitLabUser:
        return await self.inner.get_user(token, bearer=bearer)

    async def find_summary_note(self, mr: MrRef) -> SummaryNote | None:
        return await self.inner.find_summary_note(mr)

    async def list_bot_threads(self, mr: MrRef) -> list[BotThread]:
        return await self.inner.list_bot_threads(mr)

    async def upsert_summary_note(
        self, mr: MrRef, body_md: str, state: ReviewState, *, shown: bool = True
    ) -> NoteRef:
        self.summary, self.state, self.shown = body_md, state, shown
        return NoteRef(note_id=0)

    async def publish_review(
        self, mr: MrRef, diff_refs: DiffRefs, items: Sequence[ReviewItem]
    ) -> PublishedReview:
        self.items.extend(items)
        threads = sum(1 for item in items if isinstance(item, NewThread))
        return PublishedReview(
            threads=threads,
            replies=len(items) - threads,
            reopened=tuple(i.discussion_id for i in items if isinstance(i, Reply) and i.reopen),
            moved_to_mr=(),
        )

    async def reply_in_discussion(self, mr: MrRef, discussion_id: str, body_md: str) -> NoteRef:
        self.replies.append((discussion_id, body_md))
        return NoteRef(note_id=0, discussion_id=discussion_id)

    async def create_note(self, mr: MrRef, body_md: str) -> NoteRef:
        self.notes.append(body_md)
        return NoteRef(note_id=0)

    async def resolve_discussion(self, mr: MrRef, discussion_id: str) -> None:
        self.resolved.append(discussion_id)

    async def get_note(self, mr: MrRef, note_id: int) -> MrNote | None:
        return await self.inner.get_note(mr, note_id)

    async def list_discussions(self, mr: MrRef) -> list[MrDiscussion]:
        return await self.inner.list_discussions(mr)

    async def bot(self) -> GitLabUser:
        return await self.inner.bot()

    async def list_pipeline_jobs(self, pipeline: PipelineRef) -> list[PipelineJob]:
        return await self.inner.list_pipeline_jobs(pipeline)

    async def download_job_report(self, project_id: int, job_id: int, report_type: str) -> bytes | None:
        return await self.inner.download_job_report(project_id, job_id, report_type)

    async def token_info(self, token: SecretValue) -> TokenInfo | None:
        return await self.inner.token_info(token)

    async def get_project(self, project_id: int) -> ProjectInfo:
        return await self.inner.get_project(project_id)

    def report(self) -> str:
        """What the run would have posted, for the job log."""
        lines = ["--- dry run: nothing was posted ---"]
        for item in self.items:
            if isinstance(item, NewThread):
                where = (
                    f"{item.position.new_path}:{item.position.new_line or item.position.old_line}"
                    if item.position
                    else "the MR"
                )
                lines.append(f"new thread on {where} ({item.finding_id}):\n{item.body}")
            else:
                action = "reopen" if item.reopen else "resolve" if item.resolve else "reply"
                lines.append(f"{action} thread {item.discussion_id}: {item.body}")
        if self.summary is not None:
            label = "summary note" if self.shown else "no summary note (nothing open; state kept hidden)"
            lines.append(f"{label}:\n{self.summary}")
        return "\n\n".join(lines)
