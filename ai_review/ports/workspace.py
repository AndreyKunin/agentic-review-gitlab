"""WorkspacePort interface (design §4.5): the review's private copy of the code, read via git objects."""

from collections.abc import Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from enum import StrEnum
from typing import Literal, Protocol

from ai_review.ports.gitlab import MrSnapshot


class WorkspaceErrorKind(StrEnum):
    LIMIT = "limit"  # the clone grew beyond max_bytes (failure kind workspace_limit)
    TIMEOUT = "timeout"  # a git command took longer than its time limit
    ACCESS = "access"  # GitLab refused the clone: token wrong, no access, project unknown
    UNAVAILABLE = "unavailable"  # GitLab could not be reached while cloning
    HEAD_MOVED = "head_moved"  # the MR's head is no longer the commit the review was asked for
    NO_MERGE_BASE = "no_merge_base"  # the MR and its target branch share no history
    GIT = "git"  # git failed for another reason


class WorkspaceError(Exception):
    """A workspace failure. The message is git's first error line, never a token."""

    def __init__(self, kind: WorkspaceErrorKind, message: str = "") -> None:
        super().__init__(f"{kind.value}: {message}" if message else kind.value)
        self.kind = kind
        self.message = message


ChangeType = Literal["added", "modified", "deleted", "renamed", "copied", "type_changed"]
EntryKind = Literal["file", "directory", "symlink", "submodule"]


@dataclass(frozen=True)
class ChangedFile:
    path: str  # the new path ("deleted": the removed path)
    old_path: str | None  # renamed / copied only
    change: ChangeType
    added_lines: int  # 0 for a binary file
    removed_lines: int
    binary: bool


@dataclass(frozen=True)
class Entry:
    """A path at a commit, as git stores it."""

    path: str
    kind: EntryKind
    object_id: str
    size: int | None  # files only


@dataclass(frozen=True)
class GitText:
    """Output of a git command, cut at the requested size."""

    text: str
    truncated: bool


class Workspace(Protocol):
    @property
    def head_sha(self) -> str: ...  # the MR head under review

    @property
    def target_sha(self) -> str: ...  # the target branch head when the clone was made

    @property
    def merge_base(self) -> str: ...

    async def is_ancestor(self, sha: str) -> bool: ...

    # Whether `sha` is in the head's history. A commit not fetched between the merge base and the head counts
    # as not an ancestor (a rebased branch); the review then covers merge_base..head, which is always safe.

    async def changed_files(self, base: str, head: str) -> list[ChangedFile]: ...
    async def diff(
        self, base: str, head: str, paths: Sequence[str], context_lines: int, max_bytes: int
    ) -> GitText: ...
    async def log(self, base: str, head: str, max_bytes: int) -> GitText: ...
    async def entry(self, ref: str, path: str) -> Entry | None: ...
    async def list_directory(self, ref: str, path: str) -> list[Entry]: ...
    async def list_paths(
        self, ref: str, max_bytes: int
    ) -> tuple[list[str], bool]: ...  # every file; truncated?
    async def read_blob(
        self, object_id: str, max_bytes: int
    ) -> tuple[bytes, bool]: ...  # (content, truncated)
    async def grep(self, ref: str, pattern: str, pathspecs: Sequence[str], max_bytes: int) -> GitText: ...

    # pathspecs carry their magic: ":(glob)…" or ":(literal)…". Output lines: "path\0line\0text".


class WorkspacePort(Protocol):
    def open(self, mr: MrSnapshot, max_bytes: int) -> AbstractAsyncContextManager[Workspace]: ...

    # A private shallow clone (bare, no working tree) under <work dir>/ai-review-<random>/, deleted on exit.
    # Fetches the MR head (refs/merge-requests/<iid>/head of the target project) and the target branch with
    # limited depth, deepening until the merge base is found.
