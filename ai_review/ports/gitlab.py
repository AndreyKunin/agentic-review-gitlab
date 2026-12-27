"""GitLabPort interface (design §4.5): everything the reviewer needs from GitLab, behind one interface.

Shapes follow GitLab 19.6 as recorded from a real instance (tests/unit/gitlab/recordings, decision Q36).
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Literal, Protocol

from ai_review.domain.fingerprints import FindingId
from ai_review.domain.review_state import ACCEPTED_MARKER, Requester, ReviewState, StateBlockResult
from ai_review.domain.secrets import SecretValue

# Access levels as GitLab reports them (recorded: Developer 30, Owner 50).
GUEST, PLANNER, REPORTER, DEVELOPER, MAINTAINER, OWNER = 10, 15, 20, 30, 40, 50


@dataclass(frozen=True)
class MrRef:
    project_id: int
    mr_iid: int


@dataclass(frozen=True)
class DiffRefs:
    base_sha: str
    start_sha: str
    head_sha: str


@dataclass(frozen=True)
class PipelineRef:
    """A CI pipeline: the project it ran in (a fork MR's pipeline may run in the fork) and its id."""

    project_id: int
    pipeline_id: int


@dataclass(frozen=True)
class PipelineJob:
    """A job of a pipeline and the report artifacts it uploaded (``artifacts[].file_type``)."""

    id: int
    name: str
    report_types: tuple[str, ...]


@dataclass(frozen=True)
class TokenInfo:
    """What GitLab says about a person's OAuth token (``GET /oauth/token/info``; design §5.9)."""

    user_id: int  # resource_owner_id
    application_uid: str  # the client id of the OAuth application the token was issued to
    scopes: tuple[str, ...]
    expires_in_seconds: int | None


@dataclass(frozen=True)
class MrNote:
    """One comment of an MR as GitLab holds it now."""

    note_id: int
    body: str
    author_id: int
    author_username: str
    system: bool
    created_at: datetime | None = None  # None: GitLab did not say (never in a recorded answer)
    updated_at: str = ""  # as GitLab writes it; an edit changes it (the discussion fingerprint, design §4.7)
    resolved: bool = False
    resolved_by_id: int | None = None


@dataclass(frozen=True)
class MrDiscussion:
    """A discussion of an MR with all its notes, oldest first. A plain comment is an ``individual``
    discussion of one note until someone replies to it (recorded: GitLab lists both)."""

    discussion_id: str
    individual: bool
    notes: tuple[MrNote, ...]


@dataclass(frozen=True)
class MrSnapshot:
    ref: MrRef
    title: str
    source_project_id: int
    target_project_id: int
    source_branch: str
    target_branch: str
    head_sha: str
    diff_refs: DiffRefs | None  # None until GitLab has prepared the diff (asynchronously)
    state: str
    author_username: str
    web_url: str
    target_project_path: str  # "group/project", from references.full; the workspace clones it
    head_pipeline: PipelineRef | None = None  # the MR's latest pipeline, when it ran for ``head_sha``
    description: str = ""  # the MR's description, written by its author: data for triage, never instructions

    @property
    def from_fork(self) -> bool:
        return self.source_project_id != self.target_project_id


@dataclass(frozen=True)
class ProjectInfo:
    """A project as a clone needs it (``GET /projects/:id``; design §4.10)."""

    id: int
    path: str  # path_with_namespace
    http_url: str  # http_url_to_repo
    ssh_url: str  # ssh_url_to_repo
    default_branch: str


@dataclass(frozen=True)
class TreeEntry:
    path: str
    kind: Literal["blob", "tree"]


@dataclass(frozen=True)
class GitLabUser:
    id: int
    username: str
    bot: bool = False  # a bot user (GitLab's ``bot``): never a person who asks for a review
    state: str = "active"  # GitLab's ``state``: active, blocked, …


@dataclass(frozen=True)
class NoteRef:
    note_id: int
    discussion_id: str | None = None


@dataclass(frozen=True)
class ThreadNote:
    """A reply in one of the reviewer's threads (not the first note, not a system note)."""

    author: str  # username
    body: str
    by_bot: bool
    requested_by: Requester | None = None  # Tier 3: from a valid attribution marker in the bot's note


@dataclass(frozen=True)
class BotThread:
    """A thread the reviewer started, recognised by the author being the bot and the finding marker."""

    discussion_id: str
    first_note_id: int
    finding_id: FindingId
    resolved: bool
    resolved_by: str | None  # username of whoever resolved it, when resolved
    has_position: bool
    resolved_by_bot: bool = False  # the reviewer resolved it itself (fixed or obsolete)
    body: str = ""  # the first note: the finding as posted, with its hidden details
    replies: tuple[ThreadNote, ...] = ()  # the notes after the first, oldest first
    requested_by: Requester | None = None  # Tier 3: from a valid attribution marker in the first note

    @property
    def accepted(self) -> bool:
        """The reviewer accepted a person's reason in this thread (its own reply carries the marker)."""
        return any(note.by_bot and ACCEPTED_MARKER in note.body for note in self.replies)


@dataclass(frozen=True)
class SummaryNote:
    note_id: int
    body: str
    state: StateBlockResult
    hidden: bool = False  # kept in the bot's draft note: nothing is open, so people see no note


@dataclass(frozen=True)
class LinePosition:
    """Where an inline thread goes: a line on the new side (added or unchanged) or the old side (removed)."""

    new_path: str
    old_path: str
    new_line: int | None
    old_line: int | None = None

    def __post_init__(self) -> None:
        if self.new_line is None and self.old_line is None:
            raise ValueError("a line position needs new_line or old_line")


@dataclass(frozen=True)
class NewThread:
    finding_id: FindingId
    body: str
    position: LinePosition | None  # None: a thread on the MR itself (design §3.6)


@dataclass(frozen=True)
class Reply:
    discussion_id: str
    body: str
    resolve: bool = False
    reopen: bool = False  # done right after the batch: drafts cannot reopen a thread (decision Q37)

    def __post_init__(self) -> None:
        if self.resolve and self.reopen:
            raise ValueError("a reply cannot both resolve and reopen its thread")


type ReviewItem = NewThread | Reply


@dataclass(frozen=True)
class PublishedReview:
    threads: int
    replies: int
    reopened: tuple[str, ...]  # discussion ids
    moved_to_mr: tuple[FindingId, ...]  # line threads GitLab would not place, posted on the MR instead


class GitLabErrorKind(StrEnum):
    AUTH = "auth"  # 401: the token is wrong or expired
    FORBIDDEN = "forbidden"  # 403: the token may not do this
    NOT_FOUND = "not_found"  # 404
    INVALID = "invalid"  # 400 / 409 / 422: the request is wrong
    RATE_LIMITED = "rate_limited"  # 429
    UNAVAILABLE = "unavailable"  # 5xx, network, timeout
    PUBLISH_INCOMPLETE = "publish_incomplete"  # GitLab reported success but drafts were left behind
    NOT_ALLOWED = "not_allowed"  # refused by this client: a write, or another project, in read-only mode


class GitLabError(Exception):
    """A failed GitLab call. Carries the status and GitLab's short message — never a token or a note body."""

    def __init__(
        self, kind: GitLabErrorKind, *, status: int | None = None, retry_after_ms: int | None = None
    ) -> None:
        self.kind = kind
        self.status = status
        self.retry_after_ms = retry_after_ms
        super().__init__(f"GitLab: {kind.value}" + (f" (HTTP {status})" if status else ""))


class ReportTooLarge(Exception):
    """An analyser report larger than the reviewer accepts."""

    def __init__(self, max_bytes: int) -> None:
        self.max_bytes = max_bytes
        super().__init__(f"the report is larger than {max_bytes} bytes")


class GitLabPort(Protocol):
    async def get_merge_request(self, mr: MrRef) -> MrSnapshot: ...
    async def project_id(self, path_or_id: str) -> int: ...
    async def read_repository_file(self, project_id: int, path: str, ref: str) -> bytes | None: ...
    async def get_repository_tree(self, project_id: int, ref: str, depth: int) -> list[TreeEntry]: ...
    async def get_member_access_level(self, project_id: int, user_id: int) -> int: ...
    async def get_user(self, token: SecretValue, *, bearer: bool = False) -> GitLabUser: ...
    async def find_summary_note(self, mr: MrRef) -> SummaryNote | None: ...
    async def list_bot_threads(self, mr: MrRef) -> list[BotThread]: ...
    async def upsert_summary_note(
        self, mr: MrRef, body_md: str, state: ReviewState, *, shown: bool = True
    ) -> NoteRef: ...
    async def publish_review(
        self, mr: MrRef, diff_refs: DiffRefs, items: Sequence[ReviewItem]
    ) -> PublishedReview: ...
    async def reply_in_discussion(self, mr: MrRef, discussion_id: str, body_md: str) -> NoteRef: ...
    async def create_note(self, mr: MrRef, body_md: str) -> NoteRef: ...
    async def resolve_discussion(self, mr: MrRef, discussion_id: str) -> None: ...
    async def get_note(self, mr: MrRef, note_id: int) -> MrNote | None: ...
    async def list_discussions(self, mr: MrRef) -> list[MrDiscussion]: ...
    async def bot(self) -> GitLabUser: ...
    async def list_pipeline_jobs(self, pipeline: PipelineRef) -> list[PipelineJob]: ...
    async def download_job_report(self, project_id: int, job_id: int, report_type: str) -> bytes | None: ...
    async def token_info(self, token: SecretValue) -> TokenInfo | None: ...
    async def get_project(self, project_id: int) -> ProjectInfo: ...
