"""The emulator's state: users, projects (bare git repositories), MRs, notes, threads, drafts, hooks."""

import itertools
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

GUEST, REPORTER, DEVELOPER, MAINTAINER, OWNER = 10, 20, 30, 40, 50

TIME = "2026-11-27T10:00:00.000Z"  # fixed: the emulator is deterministic


def git(repo: Path, *args: str, input_bytes: bytes | None = None) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, input=input_bytes, check=True
    )
    return result.stdout.decode("utf-8", errors="replace")


@dataclass
class User:
    id: int
    username: str
    token: str
    admin: bool = False

    def as_json(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "username": self.username,
            "name": self.username,
            "state": "active",
            "avatar_url": None,
            "web_url": f"http://gitlab-emu/{self.username}",
        }


@dataclass
class Hook:
    id: int
    url: str
    token: str | None
    note_events: bool
    merge_requests_events: bool
    push_events: bool


@dataclass
class OAuthApp:
    """A group's OAuth application (the Tier 3 setup scripts' oauth_app.py; recorded on GitLab 19.6.2)."""

    id: int
    application_id: str  # the client id: 64 hexadecimal characters
    name: str
    callback_url: str  # the redirect URIs, one per line
    scopes: list[str]
    confidential: bool


@dataclass
class Project:
    id: int
    path: str  # namespace/name
    repo: Path  # bare repository
    default_branch: str = "main"
    members: dict[int, int] = field(default_factory=dict)  # user id → access level
    hooks: list[Hook] = field(default_factory=list)
    forked_from: int | None = None
    # scheduled for deletion, itself or with a group above it: GitLab refuses a webhook, and `active=true`
    # leaves it out
    pending_delete: bool = False


@dataclass
class Note:
    id: int
    body: str
    author: User
    system: bool = False
    position: dict[str, Any] | None = None
    resolvable: bool = True
    resolved: bool = False
    resolved_by: User | None = None
    individual: bool = False  # an ordinary MR note (not a thread)
    created_at: str = TIME

    def as_json(self, mr: MergeRequest, discussion: Discussion | None) -> dict[str, Any]:
        note_type = None if self.individual else ("DiffNote" if self.position else "DiscussionNote")
        return {
            "id": self.id,
            "type": note_type,
            "body": self.body,
            "author": self.author.as_json(),
            "created_at": self.created_at,
            "updated_at": self.created_at,
            "system": self.system,
            "noteable_id": mr.id,
            "noteable_type": "MergeRequest",
            "noteable_iid": mr.iid,
            "project_id": mr.project_id,
            "resolvable": self.resolvable and not self.individual,
            "resolved": self.resolved,
            "resolved_by": self.resolved_by.as_json() if self.resolved_by else None,
            "resolved_at": TIME if self.resolved else None,
            "position": self.position,
            "confidential": False,
            "internal": False,
            "suggestions": [],
            "commit_id": None,
            "discussion_id": discussion.id if discussion else None,
        }


@dataclass
class Discussion:
    id: str
    notes: list[Note]
    individual: bool = False

    def as_json(self, mr: MergeRequest) -> dict[str, Any]:
        resolvable = [n for n in self.notes if n.resolvable and not n.individual]
        data: dict[str, Any] = {
            "id": self.id,
            "individual_note": self.individual,
            "resolvable": bool(resolvable),
            "notes": [n.as_json(mr, self) for n in self.notes],
        }
        if resolvable:  # as GitLab 19.6: a discussion that cannot be resolved has no "resolved" (recording)
            data["resolved"] = all(n.resolved for n in resolvable)
        return data

    def set_resolved(self, resolved: bool, by: User) -> None:
        for note in self.notes:
            if note.resolvable and not note.individual:
                note.resolved = resolved
                note.resolved_by = by if resolved else None


@dataclass
class Draft:
    id: int
    author: User
    note: str
    position: dict[str, Any] | None
    in_reply_to: str | None
    resolve: bool

    def as_json(self, mr: MergeRequest) -> dict[str, Any]:
        return {
            "id": self.id,
            "author_id": self.author.id,
            "merge_request_id": mr.id,
            "resolve_discussion": self.resolve,
            "discussion_id": self.in_reply_to,
            "note": self.note,
            "commit_id": None,
            "line_code": None,
            "position": self.position,
        }


@dataclass
class MergeRequest:
    id: int
    iid: int
    project_id: int  # the target project
    source_project_id: int
    source_branch: str
    target_branch: str
    title: str
    author: User
    draft: bool = False
    description: str | None = None  # GitLab sends null when there is none
    labels: list[str] = field(default_factory=list)
    state: str = "opened"
    detailed_merge_status: str = "mergeable"  # "preparing" while GitLab writes the MR's diff
    discussions: list[Discussion] = field(default_factory=list)
    drafts: list[Draft] = field(default_factory=list)

    def head_ref(self) -> str:
        return f"refs/merge-requests/{self.iid}/head"


@dataclass
class Job:
    """A finished CI job and its report artifacts (``artifacts:reports``): file_type → content."""

    id: int
    name: str
    reports: dict[str, bytes] = field(default_factory=dict)


@dataclass
class Pipeline:
    id: int
    project_id: int  # where it ran: the fork, for a fork MR's own pipeline
    sha: str
    mr: tuple[int, int] | None  # (target project id, iid) of the MR it ran for
    jobs: list[Job] = field(default_factory=list)

    def as_ref(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "iid": self.id,
            "project_id": self.project_id,
            "sha": self.sha,
            "status": "success",
        }


@dataclass
class OAuthToken:
    """An OAuth access token GitLab issued to a user for an application (design §5.9)."""

    token: str
    user_id: int
    application_uid: str
    scopes: tuple[str, ...]
    expires_in_seconds: int = 7200
    revoked: bool = False

    @property
    def valid(self) -> bool:
        return not self.revoked and self.expires_in_seconds > 0


class Ids:
    def __init__(self) -> None:
        self._counters: dict[str, itertools.count[int]] = {}

    def next(self, kind: str) -> int:
        return next(self._counters.setdefault(kind, itertools.count(1)))


def discussion_id(number: int) -> str:
    """40 hex characters, as GitLab's; from a counter, so runs are repeatable."""
    return f"{number:040x}"


_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def commentable_lines(repo: Path, base: str, head: str, path: str) -> tuple[set[int], set[int]]:
    """(new-side lines, old-side lines) a diff note may be placed on: the lines the diff shows."""
    new: set[int] = set()
    old: set[int] = set()
    diff = git(repo, "diff", "--unified=3", base, head, "--", path)
    old_line = new_line = 0
    for line in diff.splitlines():
        match = _HUNK.match(line)
        if match:
            old_line, new_line = int(match.group(1)), int(match.group(3))
            continue
        if (not old_line and not new_line) or line.startswith(("---", "+++", "diff ", "index ")):
            continue
        if line.startswith("+"):
            new.add(new_line)
            new_line += 1
        elif line.startswith("-"):
            old.add(old_line)
            old_line += 1
        elif line.startswith(" "):
            new.add(new_line)
            old.add(old_line)
            new_line += 1
            old_line += 1
    return new, old
