"""Everything gitlab-emu holds, and the operations the REST and control APIs perform on it."""

import re
import secrets
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from tests.emulators.gitlab_emu.model import (
    REPORTER,
    Discussion,
    Draft,
    Hook,
    Ids,
    Job,
    MergeRequest,
    Note,
    OAuthApp,
    OAuthToken,
    Pipeline,
    Project,
    User,
    commentable_lines,
    discussion_id,
    git,
)


@dataclass
class Fault:
    method: str
    path: re.Pattern[str]
    status: int
    remaining: int
    delay_s: float = 0.0


class EmuError(Exception):
    """An error answered the way GitLab answers it: a status and {"message": …}."""

    def __init__(self, status: int, message: str) -> None:
        self.status = status
        self.message = message


NOT_FOUND = "404 Not found"


@dataclass
class GitLabState:
    users: dict[int, User] = field(default_factory=dict)
    projects: dict[int, Project] = field(default_factory=dict)
    merge_requests: dict[tuple[int, int], MergeRequest] = field(default_factory=dict)
    ids: Ids = field(default_factory=Ids)
    calls: list[dict[str, Any]] = field(default_factory=list)
    faults: list[Fault] = field(default_factory=list)
    pipelines: dict[int, Pipeline] = field(default_factory=dict)
    redirect_artifacts: bool = False  # answer artifact downloads with a redirect to object storage
    objects: dict[str, bytes] = field(default_factory=dict)  # the object storage those redirects point to
    object_requests: list[dict[str, Any]] = field(default_factory=list)  # what reached the object storage
    # access token → what it is (design §5.9)
    oauth_tokens: dict[str, OAuthToken] = field(default_factory=dict)
    group_owners: dict[str, set[int]] = field(default_factory=dict)  # group path → its Owners' user ids
    group_apps: dict[str, list[OAuthApp]] = field(default_factory=dict)  # group path → its OAuth applications

    # ── setup ────────────────────────────────────────────────────────────────

    def add_user(self, username: str, token: str, *, admin: bool = False) -> User:
        user = User(id=self.ids.next("user"), username=username, token=token, admin=admin)
        self.users[user.id] = user
        return user

    def add_project(
        self, path: str, repo: Path, *, default_branch: str = "main", forked_from: int | None = None
    ) -> Project:
        project = Project(
            id=self.ids.next("project"),
            path=path,
            repo=repo,
            default_branch=default_branch,
            forked_from=forked_from,
        )
        self.projects[project.id] = project
        return project

    def add_merge_request(
        self,
        project: Project,
        *,
        source_branch: str,
        target_branch: str,
        author: User,
        title: str = "Change",
        description: str | None = None,
        draft: bool = False,
        labels: list[str] | None = None,
        source_project: Project | None = None,
    ) -> MergeRequest:
        source = source_project or project
        iid = 1 + max(
            (mr.iid for (pid, _), mr in self.merge_requests.items() if pid == project.id), default=0
        )
        mr = MergeRequest(
            id=self.ids.next("mr"),
            iid=iid,
            project_id=project.id,
            source_project_id=source.id,
            source_branch=source_branch,
            target_branch=target_branch,
            title=title,
            description=description,
            author=author,
            draft=draft,
            labels=sorted(labels or []),
        )
        self.merge_requests[(project.id, iid)] = mr
        self.refresh_head(mr)
        return mr

    def add_pipeline(
        self, project: Project, sha: str, jobs: dict[str, dict[str, bytes]], mr: MergeRequest | None = None
    ) -> Pipeline:
        """A finished pipeline: job name → its report artifacts (file_type → content)."""
        pipeline = Pipeline(
            id=self.ids.next("pipeline"),
            project_id=project.id,
            sha=sha,
            mr=(mr.project_id, mr.iid) if mr else None,
            jobs=[Job(id=self.ids.next("job"), name=name, reports=dict(r)) for name, r in jobs.items()],
        )
        self.pipelines[pipeline.id] = pipeline
        return pipeline

    def add_oauth_token(
        self, user: User, application_uid: str, scopes: tuple[str, ...], expires_in_seconds: int = 7200
    ) -> OAuthToken:
        """An OAuth access token, as GitLab issues one after a sign-in (design §5.9)."""
        found = OAuthToken(
            token=f"oauth-{self.ids.next('oauth'):08d}",
            user_id=user.id,
            application_uid=application_uid,
            scopes=scopes,
            expires_in_seconds=expires_in_seconds,
        )
        self.oauth_tokens[found.token] = found
        return found

    def job(self, project: Project, job_id: int) -> Job:
        for pipeline in self.pipelines.values():
            if pipeline.project_id == project.id:
                for job in pipeline.jobs:
                    if job.id == job_id:
                        return job
        raise EmuError(404, "404 Job Not Found")

    def refresh_head(self, mr: MergeRequest) -> None:
        """Copy the source branch to refs/merge-requests/<iid>/head in the target repository, like GitLab."""
        target = self.projects[mr.project_id]
        source = self.projects[mr.source_project_id]
        git(
            target.repo,
            "fetch",
            "--quiet",
            str(source.repo),
            f"+refs/heads/{mr.source_branch}:{mr.head_ref()}",
        )

    # ── lookups ──────────────────────────────────────────────────────────────

    def user_by_token(self, token: str | None) -> User:
        for user in self.users.values():
            if token and user.token == token:
                return user
        raise EmuError(401, "401 Unauthorized")

    def project(self, key: str, user: User) -> Project:
        project = None
        if key.isdigit():
            project = self.projects.get(int(key))
        else:
            project = next((p for p in self.projects.values() if p.path == key), None)
        if project is None or (not user.admin and project.members.get(user.id, 0) < REPORTER):
            raise EmuError(404, "404 Project Not Found")
        return project

    def merge_request(self, project: Project, iid: int) -> MergeRequest:
        mr = self.merge_requests.get((project.id, iid))
        if mr is None:
            raise EmuError(404, NOT_FOUND)
        return mr

    def discussion(self, mr: MergeRequest, discussion_id_: str) -> Discussion:
        for discussion in mr.discussions:
            if discussion.id == discussion_id_:
                return discussion
        raise EmuError(404, NOT_FOUND)

    # ── git facts of an MR ───────────────────────────────────────────────────

    def shas(self, mr: MergeRequest) -> tuple[str, str, str]:
        """(base, start, head): merge base, target branch head, MR head — GitLab's diff_refs."""
        repo = self.projects[mr.project_id].repo
        head = git(repo, "rev-parse", mr.head_ref()).strip()
        start = git(repo, "rev-parse", f"refs/heads/{mr.target_branch}").strip()
        try:
            base = git(repo, "merge-base", start, head).strip()
        except subprocess.CalledProcessError:
            base = ""  # no shared history: GitLab cannot build diff refs either
        return base, start, head

    def mr_json(self, mr: MergeRequest) -> dict[str, Any]:
        base, start, head = self.shas(mr)
        project = self.projects[mr.project_id]
        return {
            "id": mr.id,
            "iid": mr.iid,
            "project_id": mr.project_id,
            "title": mr.title,
            "description": mr.description,
            "state": mr.state,
            "draft": mr.draft,
            "work_in_progress": mr.draft,
            "labels": mr.labels,
            "source_branch": mr.source_branch,
            "target_branch": mr.target_branch,
            "source_project_id": mr.source_project_id,
            "target_project_id": mr.project_id,
            "author": mr.author.as_json(),
            "sha": head,
            "diff_refs": {"base_sha": base, "head_sha": head, "start_sha": start} if base else None,
            "web_url": f"http://gitlab-emu/{project.path}/-/merge_requests/{mr.iid}",
            "references": {
                "short": f"!{mr.iid}",
                "relative": f"!{mr.iid}",
                "full": f"{project.path}!{mr.iid}",
            },
            "detailed_merge_status": mr.detailed_merge_status,
            "head_pipeline": self._head_pipeline(mr),
        }

    def _head_pipeline(self, mr: MergeRequest) -> dict[str, Any] | None:
        mine = [p for p in self.pipelines.values() if p.mr == (mr.project_id, mr.iid)]
        return mine[-1].as_ref() if mine else None

    # ── notes, threads, drafts ───────────────────────────────────────────────

    def add_note(
        self,
        mr: MergeRequest,
        body: str,
        author: User,
        *,
        individual: bool,
        position: dict[str, Any] | None = None,
    ) -> tuple[Discussion, Note]:
        note = Note(
            id=self.ids.next("note"),
            body=body,
            author=author,
            position=position,
            individual=individual,
            resolvable=not individual,
        )
        discussion = Discussion(
            id=discussion_id(self.ids.next("discussion")), notes=[note], individual=individual
        )
        mr.discussions.append(discussion)
        return discussion, note

    def reply(self, discussion: Discussion, note: Note) -> None:
        """A reply in a discussion. As GitLab 19.6 (checked 2026-11-30): a reply to a plain comment turns it
        into a thread that can be resolved and is not resolved."""
        if discussion.individual:
            discussion.individual = False
            for earlier in discussion.notes:
                earlier.individual, earlier.resolvable = False, True
        discussion.notes.append(note)

    def position_is_placeable(self, mr: MergeRequest, position: dict[str, Any]) -> bool:
        base, _, head = self.shas(mr)
        if position.get("head_sha") != head or position.get("base_sha") != base:
            return False
        new, old = commentable_lines(
            self.projects[mr.project_id].repo, base, head, position.get("new_path", "")
        )
        new_line, old_line = position.get("new_line"), position.get("old_line")
        return (
            (new_line is None or new_line in new)
            and (old_line is None or old_line in old)
            and (new_line or old_line) is not None
        )

    def publish(self, mr: MergeRequest, author: User) -> None:
        """Publish the author's drafts. Like GitLab, a draft that cannot be placed stays behind, silently."""
        kept: list[Draft] = []
        for draft in mr.drafts:
            if draft.author.id != author.id:
                kept.append(draft)
                continue
            if draft.in_reply_to is not None:
                discussion = self.discussion(mr, draft.in_reply_to)
                discussion.notes.append(Note(id=self.ids.next("note"), body=draft.note, author=author))
                # as GitLab: a published reply resolves its thread, or else unresolves it — a reply without
                # resolve_discussion reopened threads people had resolved (GitLab 19.6.2, 2026-12-10)
                discussion.set_resolved(draft.resolve, author)
            elif draft.position is not None:
                if not self.position_is_placeable(mr, draft.position):
                    kept.append(draft)
                    continue
                self.add_note(mr, draft.note, author, individual=False, position=draft.position)
            else:
                self.add_note(mr, draft.note, author, individual=False)
        mr.drafts = kept

    def add_group_app(self, group: str, payload: dict[str, Any]) -> OAuthApp:
        app = OAuthApp(
            id=self.ids.next("oauth_app"),
            application_id=secrets.token_hex(32),
            name=str(payload.get("name", "")),
            callback_url=str(payload.get("redirect_uri", "")),
            scopes=str(payload.get("scopes", "")).split(),
            confidential=bool(payload.get("confidential", True)),
        )
        self.group_apps.setdefault(group, []).append(app)
        return app

    def add_hook(self, project: Project, payload: dict[str, Any]) -> Hook:
        hook = Hook(
            id=self.ids.next("hook"),
            url=str(payload.get("url", "")),
            token=payload.get("token"),
            note_events=bool(payload.get("note_events", False)),
            merge_requests_events=bool(payload.get("merge_requests_events", False)),
            push_events=bool(payload.get("push_events", True)),
        )
        project.hooks.append(hook)
        return hook

    # ── faults ───────────────────────────────────────────────────────────────

    def take_fault(self, method: str, path: str) -> Fault | None:
        for fault in self.faults:
            if fault.remaining > 0 and fault.method in {method, "*"} and fault.path.search(path):
                fault.remaining -= 1
                return fault
        return None
