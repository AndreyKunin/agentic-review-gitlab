"""The integration suite's GitLab cleanup (``tests/integration/provision.py remove``) against a fake GitLab
that answers group deletion the way GitLab 19.6.2 did (checked 2026-12-12 with throwaway groups):

- ``DELETE /groups/:id`` schedules the group: GitLab renames it ``<path>-deletion_scheduled-<id>`` and keeps
  it, with its subgroups and projects, until its deletion date;
- ``permanently_remove=true`` with ``full_path`` (the renamed path) removes a scheduled **subgroup** at once,
  projects included; for a top-level group it answers 400 "`permanently_remove` option is only available for
  subgroups";
- a subgroup under a scheduled group cannot be scheduled itself: its permanent removal answers 400 "Group must
  be marked for deletion first".

Each run left its whole group behind, still listed for weeks (``webhooks sync`` printed a 403 for every
project).
"""

import re
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import unquote

import httpx
import pytest

from tests.integration.provision import GitLab, _remove_group


@dataclass
class Group:
    id: int
    full_path: str
    parent: int | None
    scheduled: bool = False
    projects: list[str] = field(default_factory=list)


class FakeGitLab:
    def __init__(self) -> None:
        self.groups: dict[int, Group] = {}

    def add(self, full_path: str, parent: int | None = None, projects: tuple[str, ...] = ()) -> int:
        gid = len(self.groups) + 1
        self.groups[gid] = Group(gid, full_path, parent, projects=list(projects))
        return gid

    def find(self, ref: str) -> Group | None:
        ref = unquote(ref)
        if ref.isdigit():
            return self.groups.get(int(ref))
        return next((g for g in self.groups.values() if g.full_path == ref), None)

    def ancestors_scheduled(self, group: Group) -> bool:
        parent = self.groups.get(group.parent) if group.parent else None
        return parent is not None and (parent.scheduled or self.ancestors_scheduled(parent))

    def descendants(self, gid: int) -> list[int]:
        children = [g.id for g in self.groups.values() if g.parent == gid]
        return children + [d for c in children for d in self.descendants(c)]

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/api/v4")
        found = re.fullmatch(r"/groups/([^/]+)(/subgroups)?", request.url.raw_path.decode().split("?")[0]
                             .removeprefix("/api/v4"))  # fmt: skip
        assert found, path
        group = self.find(found.group(1))
        if group is None:
            return httpx.Response(404, json={"message": "404 Group Not Found"})
        if request.method == "GET" and found.group(2):
            return httpx.Response(
                200, json=[self.json(g) for g in self.groups.values() if g.parent == group.id]
            )
        if request.method == "GET":
            return httpx.Response(200, json=self.json(group))
        assert request.method == "DELETE"
        params = request.url.params
        if params.get("permanently_remove") != "true":
            if not self.ancestors_scheduled(group):
                group.scheduled = True
                head, _, last = group.full_path.rpartition("/")
                group.full_path = f"{head}/{last}" if head else last
                group.full_path += f"-deletion_scheduled-{group.id}"
            return httpx.Response(202, json={"message": "202 Accepted"})
        if group.parent is None:
            return httpx.Response(
                400, json={"message": "`permanently_remove` option is only available for subgroups."}
            )
        if not group.scheduled:
            return httpx.Response(400, json={"message": "Group must be marked for deletion first."})
        if params.get("full_path") != group.full_path:
            return httpx.Response(400, json={"message": "400 Bad request"})  # its exact text was not observed
        for gid in [group.id, *self.descendants(group.id)]:
            del self.groups[gid]
        return httpx.Response(202, json={"message": "202 Accepted"})

    def json(self, group: Group) -> dict[str, Any]:
        return {
            "id": group.id,
            "full_path": group.full_path,
            "marked_for_deletion_on": "2026-12-12" if group.scheduled else None,
        }


def _gitlab(fake: FakeGitLab) -> GitLab:
    gl = GitLab("http://gitlab.test", "not-a-token")
    gl.http = httpx.Client(base_url="http://gitlab.test/api/v4", transport=httpx.MockTransport(fake.handle))
    return gl


def _run_group(fake: FakeGitLab) -> int:
    top = fake.add("ai-review-it")
    for name in ("tier1", "tier2", "platform"):
        sub = fake.add(f"ai-review-it/{name}", top, projects=("sample-small", "sample-monorepo"))
        if name == "tier2":
            fake.add("ai-review-it/tier2/forks", sub)
    return top


def test_the_cleanup_removes_every_subgroup_and_its_projects_at_once() -> None:
    fake = FakeGitLab()
    top = _run_group(fake)
    _remove_group(_gitlab(fake), "ai-review-it")
    assert list(fake.groups) == [top]  # no subgroup, so no project, is left waiting for its deletion date
    assert fake.groups[top].scheduled  # the top-level group cannot go at once: empty, it waits for its date


def test_the_cleanup_of_a_missing_group_does_nothing() -> None:
    fake = FakeGitLab()
    _remove_group(_gitlab(fake), "ai-review-it")
    assert fake.groups == {}


def test_a_refused_removal_stops_the_cleanup() -> None:
    fake = FakeGitLab()
    top = _run_group(fake)
    # a leftover of an earlier run: its subgroups cannot be removed any more
    fake.groups[top].scheduled = True
    with pytest.raises(SystemExit, match="Group must be marked for deletion first"):
        _remove_group(_gitlab(fake), "ai-review-it")
