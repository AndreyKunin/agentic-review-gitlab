"""gitlab-emu itself: parity with recordings, git over HTTP, ID tokens, webhooks, control, faults."""

import asyncio
import json
import subprocess
from pathlib import Path
from typing import Any

import httpx
import jwt
import pytest

from tests.emulators.gitlab_emu.__main__ import build_configs
from tests.emulators.gitlab_emu.app import create_emulator
from tests.emulators.gitlab_emu.model import commentable_lines
from tests.support.gitlab_world import BASE, TOKENS, World
from tests.unit.gitlab.replay import EXCHANGES, recorded

BOT = {"PRIVATE-TOKEN": TOKENS["bot"]}


def _api(world: World) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=world.emu.api), base_url=BASE)


def _ctl(world: World) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=world.emu.control), base_url="http://ctl")


def _mr_path(world: World, suffix: str = "") -> str:
    return f"/api/v4/projects/{world.monorepo.id}/merge_requests/{world.mr.iid}{suffix}"


# ── parity with the recordings ───────────────────────────────────────────────


def _keys(value: Any) -> set[str]:
    return set(value) if isinstance(value, dict) else set()


async def test_the_merge_request_has_the_keys_gitlab_sends(world: World) -> None:
    async with _api(world) as api:
        emu = (await api.get(_mr_path(world), headers=BOT)).json()
    gitlab = recorded("get_merge_request")["response"]["body"]
    read = {
        "id",
        "iid",
        "diff_refs",
        "labels",
        "draft",
        "source_project_id",
        "target_project_id",
        "source_branch",
        "target_branch",
        "sha",
        "state",
        "author",
        "web_url",
        "title",
    }
    assert read <= _keys(gitlab) & _keys(emu)
    assert _keys(emu["diff_refs"]) == _keys(gitlab["diff_refs"])


async def test_discussions_and_notes_have_the_keys_gitlab_sends(world: World) -> None:
    async with _api(world) as api:
        await api.post(_mr_path(world, "/notes"), headers=BOT, json={"body": "hello"})
        await api.post(_mr_path(world, "/draft_notes"), headers=BOT, json={"note": "thread"})
        await api.post(_mr_path(world, "/draft_notes/bulk_publish"), headers=BOT)
        discussions = (await api.get(_mr_path(world, "/discussions"), headers=BOT)).json()
        notes = (await api.get(_mr_path(world, "/notes"), headers=BOT)).json()
    recorded_discussions = recorded("discussions_after_first_publish")["response"]["body"]
    # GitLab leaves "resolved" out of a discussion that cannot be resolved (a plain comment)
    gitlab_thread = next(d for d in recorded_discussions if not d["individual_note"])
    gitlab_comment = recorded("plain_comment_discussion")["response"]["body"]
    gitlab_note = next(n for n in recorded("notes_list")["response"]["body"] if not n["system"])
    comment = next(d for d in discussions if d["individual_note"])
    thread = next(d for d in discussions if not d["individual_note"])
    assert _keys(thread) == _keys(gitlab_thread)
    assert _keys(comment) == _keys(gitlab_comment)
    assert _keys(thread["notes"][0]) <= _keys(gitlab_thread["notes"][0]) | {"discussion_id"}
    read = {"id", "body", "author", "system", "resolvable", "resolved", "resolved_by", "position", "type"}
    assert read <= _keys(notes[0]) & _keys(gitlab_note)
    assert {"id", "username"} <= _keys(gitlab_note["author"]) & _keys(notes[0]["author"])


@pytest.mark.parametrize(("token", "status"), [(None, 401), ("wrong", 401)])
async def test_unauthenticated_answers_as_gitlab(world: World, token: str | None, status: int) -> None:
    headers = {"PRIVATE-TOKEN": token} if token else {}
    async with _api(world) as api:
        response = await api.get("/api/v4/user", headers=headers)
    assert (response.status_code, response.json()) == (status, recorded("bad_token")["response"]["body"])


async def test_bearer_tokens_work_too(world: World) -> None:
    async with _api(world) as api:
        response = await api.get("/api/v4/user", headers={"Authorization": f"Bearer {TOKENS['dev']}"})
    assert response.json()["username"] == "dev"


async def test_project_unknown_or_invisible_is_404(world: World) -> None:
    async with _api(world) as api:
        missing = await api.get("/api/v4/projects/999", headers=BOT)
        hidden = await api.get(
            f"/api/v4/projects/{world.monorepo.id}", headers={"PRIVATE-TOKEN": TOKENS["outsider"]}
        )
        by_path = await api.get("/api/v4/projects/grp%2Fsample-monorepo", headers=BOT)
    assert missing.status_code == hidden.status_code == 404
    assert missing.json() == {"message": "404 Project Not Found"}
    assert by_path.json()["id"] == world.monorepo.id


async def test_unknown_route_is_404(world: World) -> None:
    async with _api(world) as api:
        response = await api.get("/api/v4/nothing/here", headers=BOT)
    assert response.status_code == 404


async def test_pagination_headers(world: World) -> None:
    async with _api(world) as api:
        for n in range(3):
            await api.post(_mr_path(world, "/notes"), headers=BOT, json={"body": f"n{n}"})
        first = await api.get(_mr_path(world, "/notes"), headers=BOT, params={"per_page": 2, "sort": "asc"})
        last = await api.get(
            _mr_path(world, "/notes"), headers=BOT, params={"per_page": 2, "page": 2, "sort": "asc"}
        )
    assert (first.headers["x-next-page"], first.headers["x-total"], first.headers["x-total-pages"]) == (
        "2",
        "3",
        "2",
    )
    assert last.headers["x-next-page"] == ""
    assert [n["body"] for n in first.json() + last.json()] == ["n0", "n1", "n2"]


async def test_a_reporter_may_comment_but_nobody_edits_anothers_note(world: World) -> None:
    async with _api(world) as api:
        comment = await api.post(
            _mr_path(world, "/draft_notes"), headers={"PRIVATE-TOKEN": TOKENS["reporter"]}, json={"note": "x"}
        )
        own = (await api.post(_mr_path(world, "/notes"), headers=BOT, json={"body": "bot"})).json()
        edit = await api.put(
            _mr_path(world, f"/notes/{own['id']}"),
            headers={"PRIVATE-TOKEN": TOKENS["dev"]},
            json={"body": "x"},
        )
        missing = await api.put(_mr_path(world, "/notes/999"), headers=BOT, json={"body": "x"})
    assert (comment.status_code, edit.status_code, missing.status_code) == (201, 403, 404)


async def test_drafts_are_private_to_their_author_and_deletable_once(world: World) -> None:
    async with _api(world) as api:
        draft = (await api.post(_mr_path(world, "/draft_notes"), headers=BOT, json={"note": "x"})).json()
        others = await api.get(_mr_path(world, "/draft_notes"), headers={"PRIVATE-TOKEN": TOKENS["dev"]})
        first = await api.delete(_mr_path(world, f"/draft_notes/{draft['id']}"), headers=BOT)
        second = await api.delete(_mr_path(world, f"/draft_notes/{draft['id']}"), headers=BOT)
    assert others.json() == []
    assert (first.status_code, second.status_code) == (204, 404)


async def test_reply_to_unknown_discussion_is_404(world: World) -> None:
    async with _api(world) as api:
        response = await api.post(
            _mr_path(world, "/draft_notes"),
            headers=BOT,
            json={"note": "x", "in_reply_to_discussion_id": "0" * 40},
        )
    assert response.status_code == 404


async def test_file_and_tree_errors(world: World) -> None:
    async with _api(world) as api:
        file = await api.get(
            f"/api/v4/projects/{world.monorepo.id}/repository/files/nope.py/raw",
            headers=BOT,
            params={"ref": "main"},
        )
        tree = await api.get(
            f"/api/v4/projects/{world.monorepo.id}/repository/tree",
            headers=BOT,
            params={"ref": "no-such-branch"},
        )
    assert (file.status_code, file.json()) == (404, {"message": "404 File Not Found"})
    assert tree.status_code == 404


async def test_hooks_need_a_maintainer(world: World) -> None:
    path = f"/api/v4/projects/{world.monorepo.id}/hooks"
    async with _api(world) as api:
        denied = await api.get(path, headers=BOT)
        created = await api.post(
            path,
            headers={"PRIVATE-TOKEN": TOKENS["maintainer"]},
            json={"url": "http://bot/hook", "token": "s", "note_events": True},
        )
        listed = await api.get(path, headers={"PRIVATE-TOKEN": TOKENS["maintainer"]})
    assert denied.status_code == 403 and created.status_code == 201
    assert listed.json()[0] | {"id": 0} == {
        "id": 0,
        "url": "http://bot/hook",
        "project_id": world.monorepo.id,
        "note_events": True,
        "merge_requests_events": False,
        "push_events": True,
        "enable_ssl_verification": True,
        "token_present": True,
    }


async def test_group_applications_as_gitlab_19_6_answers_them(world: World) -> None:
    """Recorded on GitLab 19.6.2 (2026-12-25): only the group's Owners; the secret once, at creation; a PUT
    answers 200 and changes nothing; a second DELETE is 404."""
    path = "/api/v4/groups/grp/applications"
    owner = {"PRIVATE-TOKEN": TOKENS["maintainer"]}
    body = {"name": "AI Review", "redirect_uri": "http://localhost:1/callback", "scopes": "read_user",
            "confidential": False}  # fmt: skip
    async with _api(world) as api:
        denied = await api.post(path, headers=owner, json=body)  # a Maintainer of its project is no Owner
        async with _ctl(world) as ctl:
            await ctl.post("/_emu/group-owners", json={"group": "grp", "username": "maintainer"})
        incomplete = await api.post(path, headers=owner, json={})
        created = await api.post(path, headers=owner, json=body)
        app = created.json()
        changed = await api.put(
            f"{path}/{app['id']}", headers=owner, json={"redirect_uri": "http://x/callback"}
        )
        listed = await api.get(path, headers=owner)
        removed = await api.delete(f"{path}/{app['id']}", headers=owner)
        again = await api.delete(f"{path}/{app['id']}", headers=owner)
        unknown = await api.get("/api/v4/groups/nowhere/applications", headers=owner)
    assert denied.status_code == 403 and incomplete.status_code == 400 and created.status_code == 201
    assert set(app) == {
        "id",
        "application_id",
        "application_name",
        "callback_url",
        "confidential",
        "scopes",
        "secret",
    }
    assert (
        len(app["application_id"]) == 64 and app["scopes"] == ["read_user"] and app["confidential"] is False
    )
    assert changed.status_code == 200 and changed.json()["callback_url"] == "http://localhost:1/callback"
    assert [a["id"] for a in listed.json()] == [app["id"]] and "secret" not in listed.json()[0]
    assert removed.status_code == 204 and again.json() == {"message": "404 Application Not Found"}
    assert unknown.status_code == 404


async def test_merge_request_versions_and_version(world: World) -> None:
    async with _api(world) as api:
        versions = (await api.get(_mr_path(world, "/versions"), headers=BOT)).json()
        version = (await api.get("/api/v4/version", headers=BOT)).json()
        users = (await api.get("/api/v4/users", headers=BOT, params={"username": "dev"})).json()
    assert versions[0]["head_commit_sha"] == world.emu.state.shas(world.mr)[2]
    assert version["version"].startswith("19.6")
    assert [u["username"] for u in users] == ["dev"]


# ── diff lines a note may sit on ─────────────────────────────────────────────


def test_commentable_lines_cover_added_and_context_lines(world: World) -> None:
    base, _, head = world.emu.state.shas(world.mr)
    new, old = commentable_lines(world.monorepo.repo, base, head, "services/pipeline/routes/exports.py")
    assert new == {1, 2, 3} and old == {1, 2, 3}
    added, removed = commentable_lines(
        world.monorepo.repo, base, head, "services/pipeline/migrations/0002_exports.py"
    )
    assert (added, removed) == ({1}, set())
    assert commentable_lines(world.monorepo.repo, base, head, "README.md") == (set(), set())  # unchanged file


@pytest.mark.parametrize(
    ("position", "placeable"),
    [
        ({"new_line": 2}, True),
        ({"old_line": 2}, True),
        ({"new_line": 999}, False),
        ({}, False),
        ({"new_line": 2, "head_sha": "0" * 40}, False),
    ],
)
def test_positions_gitlab_places(world: World, position: dict[str, Any], placeable: bool) -> None:
    base, start, head = world.emu.state.shas(world.mr)
    full = {
        "base_sha": base,
        "start_sha": start,
        "head_sha": head,
        "new_path": "services/pipeline/routes/exports.py",
        **position,
    }
    assert world.emu.state.position_is_placeable(world.mr, full) is placeable


# ── control API ──────────────────────────────────────────────────────────────


async def test_set_up_everything_through_the_control_api(
    sample_repos: dict[str, Path], tmp_path: Path
) -> None:
    emu = create_emulator(base_url=BASE)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=emu.control), base_url="http://ctl"
    ) as ctl:
        await ctl.post("/_emu/users", json={"username": "bot", "token": "t"})
        await ctl.post("/_emu/users", json={"username": "dev", "token": "d"})
        repo = Path(__import__("shutil").copytree(sample_repos["sample-small"], tmp_path / "small.git"))
        project = (
            await ctl.post(
                "/_emu/projects",
                json={"path": "g/small", "repo": str(repo), "members": {"bot": 30, "dev": 30}},
            )
        ).json()
        fork = (
            await ctl.post(
                "/_emu/projects",
                json={
                    "path": "d/small",
                    "repo": str(repo),
                    "members": {"dev": 50, "bot": 20},
                    "forked_from": "g/small",
                },
            )
        ).json()
        mr = (
            await ctl.post(
                "/_emu/merge_requests",
                json={
                    "project": "g/small",
                    "source_branch": "change",
                    "author": "dev",
                    "source_project": "d/small",
                    "labels": ["b", "a"],
                },
            )
        ).json()
        updated = (
            await ctl.post(
                f"/_emu/merge_requests/g/small/{mr['iid']}/update",
                json={"draft": True, "labels": ["ai-review::skip"]},
            )
        ).json()
        seen = (await ctl.get(f"/_emu/merge_requests/g/small/{mr['iid']}")).json()
        missing = await ctl.get("/_emu/merge_requests/g/small/99")
        bad_user = await ctl.post(
            "/_emu/projects", json={"path": "x/y", "repo": str(repo), "members": {"ghost": 30}}
        )
        bad_action = await ctl.post(
            "/_emu/threads",
            json={
                "project": "g/small",
                "iid": 1,
                "discussion_id": "0" * 40,
                "username": "dev",
                "action": "x",
            },
        )
        health = (await ctl.get("/_emu/health")).json()
        await ctl.post("/_emu/reset")
        after = (await ctl.get("/_emu/health")).json()
    assert (project["id"], fork["id"], mr["iid"]) == (1, 2, 1)
    assert updated["head_sha"] == mr["head_sha"]
    assert (seen["mr"]["draft"], seen["mr"]["labels"], seen["mr"]["source_project_id"]) == (
        True,
        ["ai-review::skip"],
        2,
    )
    assert missing.status_code == bad_user.status_code == 404 and bad_action.status_code == 404
    assert (health["projects"], after["projects"]) == (3, 0)


def _push_a_commit(repo: Path, tmp_path: Path) -> None:
    work = tmp_path / "work"
    subprocess.run(
        ["git", "clone", "-q", "-b", "planted", str(repo), str(work)], check=True, capture_output=True
    )
    (work / "new.py").write_bytes(b"x = 1\n")
    env = ["-c", "user.name=a", "-c", "user.email=a@example.invalid"]
    subprocess.run(["git", "-C", str(work), *env, "add", "-A"], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(work), *env, "commit", "-q", "-m", "more"], check=True, capture_output=True
    )
    subprocess.run(
        ["git", "-C", str(work), "push", "-q", "origin", "planted"], check=True, capture_output=True
    )


async def test_a_new_commit_moves_the_mr_head(world: World, tmp_path: Path) -> None:
    before = world.emu.state.shas(world.mr)[2]
    await asyncio.to_thread(_push_a_commit, world.monorepo.repo, tmp_path)
    async with _ctl(world) as ctl:
        after = (
            await ctl.post(f"/_emu/merge_requests/{world.monorepo.path}/{world.mr.iid}/update", json={})
        ).json()["head_sha"]
    assert after != before


async def test_faults_answer_then_wear_off_and_calls_are_logged(world: World) -> None:
    async with _ctl(world) as ctl, _api(world) as api:
        await ctl.post("/_emu/faults", json={"method": "get", "path": "/user$", "status": 429, "times": 2})
        statuses = [(await api.get("/api/v4/user", headers=BOT)) for _ in range(3)]
        calls = (await ctl.get("/_emu/calls")).json()
    assert [r.status_code for r in statuses] == [429, 429, 200]
    assert statuses[0].headers["retry-after"] == "1"
    assert [(c["path"], c["status"]) for c in calls] == [("/api/v4/user", 429)] * 2 + [("/api/v4/user", 200)]
    assert calls[-1]["user"] == "ai-review-bot"


async def test_a_delayed_fault_waits_first(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    waited: list[float] = []

    async def sleep(seconds: float) -> None:
        waited.append(seconds)

    monkeypatch.setattr("tests.emulators.gitlab_emu.api.asyncio.sleep", sleep)
    async with _ctl(world) as ctl, _api(world) as api:
        await ctl.post("/_emu/faults", json={"path": "/version", "status": 503, "delay_s": 2.5})
        response = await api.get("/api/v4/version", headers=BOT)
    assert (response.status_code, waited) == (503, [2.5])


# ── webhooks ─────────────────────────────────────────────────────────────────


async def test_a_comment_delivers_a_note_hook_like_gitlab(
    sample_repos: dict[str, Path], tmp_path: Path
) -> None:
    received: list[httpx.Request] = []

    def receiver(request: httpx.Request) -> httpx.Response:
        received.append(request)
        return httpx.Response(202)

    sender = httpx.AsyncClient(transport=httpx.MockTransport(receiver))
    emu = create_emulator(base_url=BASE, webhook_http=sender)
    bot = emu.state.add_user("bot", "t")
    dev = emu.state.add_user("dev", "d")
    repo = Path(__import__("shutil").copytree(sample_repos["sample-small"], tmp_path / "small.git"))
    project = emu.state.add_project("g/small", repo)
    project.members.update({bot.id: 40, dev.id: 30})
    emu.state.add_merge_request(project, source_branch="change", target_branch="main", author=dev)
    emu.state.add_hook(project, {"url": "http://bot/hook", "token": "hook-secret", "note_events": True})
    emu.state.add_hook(project, {"url": "http://other/hook", "note_events": False})
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=emu.control), base_url="http://ctl"
    ) as ctl:
        result = (
            await ctl.post(
                "/_emu/comments",
                json={"project": "g/small", "iid": 1, "username": "dev", "body": "/ai-review", "repeat": 2},
            )
        ).json()
    assert [str(r.url) for r in received] == ["http://bot/hook", "http://bot/hook"]
    assert [d["status"] for d in result["deliveries"]] == [202, 202]
    first, second = received
    events = EXCHANGES["hook_events"]["response"]["body"]
    gitlab = next(e for e in events if (e.get("request_data") or {}).get("object_kind") == "note")
    assert {k.lower() for k in gitlab["request_headers"]} == set(first.headers.keys()) - {
        "host",
        "accept",
        "accept-encoding",
        "connection",
        "content-length",
    }
    assert first.headers["x-gitlab-token"] == "hook-secret" and first.headers["x-gitlab-event"] == "Note Hook"
    assert (
        first.headers["x-gitlab-event-uuid"] == second.headers["x-gitlab-event-uuid"]
    )  # a repeated delivery
    assert first.headers["idempotency-key"] != second.headers["idempotency-key"]
    payload = json.loads(first.content)
    assert set(gitlab["request_data"]) == set(payload)
    for part in ("object_attributes", "merge_request", "project", "user"):
        assert set(payload[part]) <= set(gitlab["request_data"][part]), part
    assert (payload["object_attributes"]["discussion_id"], payload["object_attributes"]["note"]) == (
        result["discussion_id"],
        "/ai-review",
    )
    assert payload["merge_request"]["iid"] == 1


async def test_a_comment_to_a_given_url_and_an_unreachable_receiver(world: World) -> None:
    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    world.emu.state.add_hook(world.monorepo, {"url": "http://ignored/hook", "note_events": True})
    emu_sender = httpx.AsyncClient(transport=httpx.MockTransport(down))
    from tests.emulators.gitlab_emu import webhooks

    delivery = await webhooks.deliver(emu_sender, "http://down/hook", {"a": 1}, token=None)
    assert delivery.status is None
    async with _ctl(world) as ctl:
        silent = (
            await ctl.post(
                "/_emu/comments",
                json={
                    "project": world.monorepo.path,
                    "iid": world.mr.iid,
                    "username": "dev",
                    "body": "hi",
                    "webhook": False,
                },
            )
        ).json()
    assert silent["deliveries"] == []


# ── CI ID tokens ─────────────────────────────────────────────────────────────


async def test_id_tokens_verify_against_the_published_keys(world: World) -> None:
    async with _api(world) as api, _ctl(world) as ctl:
        discovery = (await api.get("/.well-known/openid-configuration")).json()
        keys = (await api.get("/oauth/discovery/keys")).json()
        token = (
            await ctl.post(
                "/_emu/id-tokens",
                json={"project": world.monorepo.path, "sha": "abc", "audience": "ai-review"},
            )
        ).json()["token"]
    assert discovery["jwks_uri"] == f"{BASE}/oauth/discovery/keys" and discovery["issuer"] == BASE
    key = jwt.PyJWKSet.from_dict(keys).keys[0]
    claims = jwt.decode(token, key=key.key, algorithms=["RS256"], audience="ai-review", issuer=BASE)
    assert jwt.get_unverified_header(token)["kid"] == key.key_id
    assert (claims["project_id"], claims["project_path"], claims["sha"]) == (
        str(world.monorepo.id),
        world.monorepo.path,
        "abc",
    )
    assert claims["exp"] - claims["iat"] == 300


@pytest.mark.parametrize(
    ("change", "error"),
    [
        ({"audience": "someone-else"}, jwt.InvalidAudienceError),
        ({"now": 1_000_000.0}, jwt.ExpiredSignatureError),
        ({"signing": "stranger"}, jwt.InvalidSignatureError),
        ({"signing": "none"}, jwt.InvalidAlgorithmError),
    ],
)
def test_wrong_id_tokens_fail_verification(
    world: World, change: dict[str, Any], error: type[Exception]
) -> None:
    issuer = world.emu.issuer
    token = issuer.mint(
        **{"project_id": 1, "project_path": "g/p", "audience": "ai-review", "sha": "s", **change}
    )
    key = jwt.PyJWKSet.from_dict(issuer.jwks()).keys[0].key
    with pytest.raises(error):
        jwt.decode(token, key=key, algorithms=["RS256"], audience="ai-review")


# ── git over HTTP, through a real server and the git CLI ─────────────────────


def _git(*args: str, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    env_args = ["-c", "credential.helper=", "-c", "user.name=a", "-c", "user.email=a@example.invalid"]
    return subprocess.run(
        ["git", *env_args, *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=60,
        env={**__import__("os").environ, "GIT_TERMINAL_PROMPT": "0"},
    )


def test_clone_with_a_token_then_push_needs_developer(served: str, world: World, tmp_path: Path) -> None:
    url = f"http://oauth2:{TOKENS['bot']}@{served}/grp/sample-monorepo.git"
    clone = _git("clone", "-q", "--depth", "1", "-b", "planted", url, str(tmp_path / "c"))
    assert clone.returncode == 0, clone.stderr
    assert b"+ user_id +" in (tmp_path / "c" / "services/pipeline/db.py").read_bytes()
    reporter = f"http://x:{TOKENS['reporter']}@{served}/grp/sample-monorepo.git"
    assert _git("ls-remote", reporter).returncode == 0
    (tmp_path / "c" / "n.txt").write_bytes(b"n\n")
    _git("add", "-A", cwd=tmp_path / "c")
    _git("commit", "-q", "-m", "n", cwd=tmp_path / "c")
    denied = _git("push", "-q", reporter, "HEAD:refs/heads/from-reporter", cwd=tmp_path / "c")
    assert denied.returncode != 0
    pushed = _git("push", "-q", url, "HEAD:refs/heads/from-bot", cwd=tmp_path / "c")
    assert pushed.returncode == 0, pushed.stderr


@pytest.mark.parametrize(("user", "expect"), [("outsider", "403"), (None, "401"), ("bad", "401")])
def test_git_without_access(served: str, user: str | None, expect: str) -> None:
    auth = f"x:{TOKENS.get(user, 'wrong') if user else ''}@" if user else ""
    result = httpx.get(f"http://{auth}{served}/grp/sample-monorepo.git/info/refs?service=git-upload-pack")
    assert str(result.status_code) == expect
    assert httpx.get(f"http://x:{TOKENS['bot']}@{served}/grp/none.git/info/refs").status_code == 404


def test_main_builds_two_servers() -> None:
    api, control = build_configs(
        ["--port", "9001", "--control-port", "9002", "--base-url", "http://emu:9001"]
    )
    assert (api.port, control.port) == (9001, 9002)
    with pytest.raises(SystemExit):
        build_configs(["--port", "9001", "--control-port", "9001"])


async def test_a_reply_to_a_plain_comment_makes_an_unresolved_thread_as_gitlab(world: World) -> None:
    """Checked on GitLab 19.6.2 (2026-11-30): the discussion is no longer individual, both notes become
    DiscussionNotes that can be resolved, and it is not resolved."""
    async with _api(world) as api:
        await api.post(_mr_path(world, "/notes"), headers=BOT, json={"body": "plain"})
        (plain,) = (await api.get(_mr_path(world, "/discussions"), headers=BOT)).json()
        assert plain["individual_note"] is True and plain["notes"][0]["type"] is None
        await api.post(_mr_path(world, f"/discussions/{plain['id']}/notes"), headers=BOT, json={"body": "re"})
        after = (await api.get(_mr_path(world, f"/discussions/{plain['id']}"), headers=BOT)).json()
    assert (after["individual_note"], after["resolvable"], after["resolved"]) == (False, True, False)
    assert [(n["type"], n["resolvable"]) for n in after["notes"]] == [("DiscussionNote", True)] * 2


def _flags(discussion: dict[str, object]) -> tuple[object, ...]:
    notes = discussion["notes"]
    assert isinstance(notes, list)
    return (
        discussion["individual_note"],
        discussion.get("resolvable"),
        discussion.get("resolved"),
        tuple((n["type"], n["resolvable"]) for n in notes),
    )


async def test_a_reply_to_a_plain_comment_matches_the_recording(world: World) -> None:
    """gitlab-emu against GitLab 19.6.2's own answers (recorder: plain_comment_* exchanges)."""
    before = recorded("plain_comment_discussion")["response"]["body"]
    after = recorded("plain_comment_after_reply")["response"]["body"]
    resolved = recorded("resolve_reply_thread")["response"]["body"]
    async with _api(world) as api:
        await api.post(_mr_path(world, "/notes"), headers=BOT, json={"body": "/ai-review ask x"})
        (plain,) = (await api.get(_mr_path(world, "/discussions"), headers=BOT)).json()
        path = _mr_path(world, f"/discussions/{plain['id']}")
        assert _flags(plain) == _flags(before)
        await api.post(path + "/notes", headers=BOT, json={"body": "An answer."})
        assert _flags((await api.get(path, headers=BOT)).json()) == _flags(after)
        await api.put(path, headers=BOT, params={"resolved": "true"})
        assert _flags((await api.get(path, headers=BOT)).json()) == _flags(resolved)


async def test_project_listings_carry_what_webhooks_sync_reads_as_gitlab(world: World) -> None:
    """``ai-review admin webhooks sync`` reads id, path, default branch and archived (recorder:
    projects_maintained, group_projects)."""
    used = {"id", "path_with_namespace", "default_branch", "archived"}
    for name in ("projects_maintained", "group_projects"):
        (first, *_) = recorded(name)["response"]["body"]
        assert used <= set(first), name
    async with _api(world) as api:
        mine = (await api.get("/api/v4/projects?min_access_level=40", headers=BOT)).json()
        group = (await api.get("/api/v4/groups/grp/projects?include_subgroups=true", headers=BOT)).json()
        missing = await api.get("/api/v4/groups/nobody/projects", headers=BOT)
    assert mine == [] and used <= set(group[0])  # the bot is a Developer: it maintains nothing
    assert missing.status_code == 404
