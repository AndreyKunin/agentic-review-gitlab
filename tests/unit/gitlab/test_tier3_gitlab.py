"""U-T3-GL: the GitLab calls of Tier 3 (tier-3 plan T1), against responses recorded from GitLab 19.6.2
(``recordings/gitlab-19-tier3.json``, made by ``tests/recording/record_gitlab_tier3.py``) and against
gitlab-emu.
"""

import json
import logging
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest

from ai_review.adapters.gitlab.client import GitLabClient
from ai_review.domain.secrets import SecretValue
from ai_review.ports.gitlab import (
    GitLabError,
    GitLabErrorKind,
    MrRef,
    TokenInfo,
)
from tests.support.fakes import FakeClock
from tests.support.gitlab_world import BASE, TOKENS, World

RECORDINGS = Path(__file__).parent / "recordings"
TIER3 = json.loads((RECORDINGS / "gitlab-19-tier3.json").read_text(encoding="utf-8"))
EXCHANGES: dict[str, Any] = TIER3["exchanges"]
FINDINGS: dict[str, Any] = TIER3["findings"]
PROJECT = FINDINGS["project_id"]
PERSON = SecretValue("person-oauth-token-marker")


def body(name: str) -> Any:
    return EXCHANGES[name]["response"]["body"]


def answer(name: str) -> httpx.Response:
    recorded = EXCHANGES[name]["response"]
    return httpx.Response(recorded["status"], json=recorded["body"], headers=recorded["headers"])


def client(
    handler: Callable[[httpx.Request], httpx.Response], seen: list[httpx.Request] | None = None
) -> GitLabClient:
    def record(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        return handler(request)

    return GitLabClient(
        base_url="http://localhost",
        token=SecretValue("bot-token-marker"),
        http=httpx.AsyncClient(transport=httpx.MockTransport(record)),
        clock=FakeClock(),
    )


def replay(name: str, seen: list[httpx.Request] | None = None) -> GitLabClient:
    return client(lambda _: answer(name), seen)


def test_the_recording_is_from_gitlab_19_6() -> None:
    assert FINDINGS["version"].startswith("19.6")


# ── U-T3-GL-01 and 02: the person's token ────────────────────────────────────


async def test_token_info_asks_with_the_persons_token_as_bearer_and_reads_the_answer() -> None:
    seen: list[httpx.Request] = []
    info = await replay("token_info", seen).token_info(PERSON)
    recorded = body("token_info")
    assert info == TokenInfo(
        user_id=recorded["resource_owner_id"],
        application_uid=recorded["application"]["uid"],
        scopes=("read_user",),
        expires_in_seconds=7200,
    )
    (request,) = seen
    assert (request.method, request.url.path) == ("GET", "/oauth/token/info")  # not under /api/v4
    assert request.headers["authorization"] == "Bearer person-oauth-token-marker"
    assert "private-token" not in request.headers  # never the bot's token, and never in PRIVATE-TOKEN


@pytest.mark.parametrize(
    "name", ["token_info_garbage", "token_info_personal_token", "token_info_without_token"]
)
async def test_a_token_gitlab_does_not_take_is_none(name: str) -> None:
    assert EXCHANGES[name]["response"]["status"] == 401
    assert await replay(name).token_info(PERSON) is None


async def test_gitlab_unavailable_during_the_token_check_is_an_error_not_an_unknown_token() -> None:
    seen: list[httpx.Request] = []
    gitlab = client(lambda _: httpx.Response(503, json={"message": "503"}), seen)
    with pytest.raises(GitLabError) as caught:
        await gitlab.token_info(PERSON)
    assert caught.value.kind is GitLabErrorKind.UNAVAILABLE and len(seen) == 3  # retried, then given up


async def test_the_persons_token_is_never_in_an_error_or_a_log_line(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)

    def broken(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    for gitlab in (client(lambda _: httpx.Response(403, json={"message": "403"})), client(broken)):
        with pytest.raises(GitLabError) as caught:
            await gitlab.token_info(PERSON)
        assert "person-oauth-token-marker" not in f"{caught.value!r} {caught.value}"
    assert "person-oauth-token-marker" not in caplog.text


# ── U-T3-GL-07: the recordings carry no credential ──────────────────────────


@pytest.mark.parametrize("name", ["gitlab-19.json", "gitlab-19-tier3.json"])
def test_the_recordings_carry_no_credential(name: str) -> None:
    text = (RECORDINGS / name).read_text(encoding="utf-8")
    assert "GR1348941" not in text  # a project's runner registration token
    for key in ("runners_token", "access_token", "refresh_token", "id_token"):
        values = re.findall(rf'"{key}": "([^"]*)"', text)
        assert all(value == "[scrubbed]" for value in values), key


def test_the_tier3_recording_holds_the_oauth_findings_it_was_made_for() -> None:
    assert FINDINGS["oauth_token_scope"] == "read_user" and FINDINGS["oauth_application_uid_matches"]
    assert FINDINGS["oauth_client_id_is_64_hex"] and FINDINGS["oauth_application_deleted"]
    assert (
        EXCHANGES["oauth_user_as_private_token"]["response"]["status"] == 401
    )  # an OAuth token is Bearer only


# ── U-T3-GL-08: gitlab-emu answers as GitLab does ────────────────────────────


def _api(world: World) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=world.emu.api), base_url=BASE)


def _ctl(world: World) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=world.emu.control), base_url="http://ctl")


def _emu_client(world: World) -> GitLabClient:
    http = httpx.AsyncClient(transport=httpx.ASGITransport(app=world.emu.api), base_url=BASE)
    return GitLabClient(base_url=BASE, token=SecretValue(TOKENS["bot"]), http=http, clock=FakeClock())


def _keys(item: Any) -> set[str]:
    return set(item) if isinstance(item, dict) else set()


async def test_oauth_tokens_answer_as_gitlab(world: World) -> None:
    uid = body("token_info")["application"]["uid"]
    async with _ctl(world) as ctl:
        token = (
            await ctl.post("/_emu/oauth-tokens", json={"username": "dev", "application_uid": uid})
        ).json()["token"]
    async with _api(world) as api:
        bearer = {"Authorization": f"Bearer {token}"}
        info = await api.get("/oauth/token/info", headers=bearer)
        me = await api.get("/api/v4/user", headers=bearer)
        as_private = await api.get("/api/v4/user", headers={"PRIVATE-TOKEN": token})
        projects = await api.get("/api/v4/projects", headers=bearer)
        personal = await api.get("/oauth/token/info", headers={"Authorization": f"Bearer {TOKENS['dev']}"})
        metadata = (await api.get("/.well-known/oauth-authorization-server")).json()
    assert _keys(info.json()) == _keys(body("token_info"))
    assert (info.json()["application"]["uid"], info.json()["scopes"]) == (uid, ["read_user"])
    assert (me.status_code, me.json()["username"]) == (200, "dev")
    assert (as_private.status_code, as_private.json()) == (401, body("oauth_user_as_private_token"))
    assert (projects.status_code, projects.json()) == (403, body("oauth_projects"))
    assert (personal.status_code, personal.json()) == (401, body("token_info_personal_token"))
    wanted = {
        "issuer",
        "authorization_endpoint",
        "token_endpoint",
        "scopes_supported",
        "code_challenge_methods_supported",
    }
    assert wanted <= _keys(metadata) & _keys(body("oauth_authorization_server"))
    assert (
        "read_user" in metadata["scopes_supported"] and "S256" in metadata["code_challenge_methods_supported"]
    )


@pytest.mark.parametrize("action", ["revoke", "expire"])
async def test_a_revoked_or_expired_oauth_token_is_refused(world: World, action: str) -> None:
    async with _ctl(world) as ctl:
        token = (
            await ctl.post("/_emu/oauth-tokens", json={"username": "dev", "application_uid": "app"})
        ).json()["token"]
        await ctl.post("/_emu/oauth-tokens/change", json={"token": token, "action": action})
    assert await _emu_client(world).token_info(SecretValue(token)) is None


async def test_the_client_reads_the_emulators_token_info(world: World) -> None:
    async with _ctl(world) as ctl:
        made = await ctl.post(
            "/_emu/oauth-tokens",
            json={"username": "dev", "application_uid": "app-uid", "scopes": ["read_user", "api"]},
        )
    info = await _emu_client(world).token_info(SecretValue(made.json()["token"]))
    assert info is not None and (info.application_uid, info.scopes) == ("app-uid", ("read_user", "api"))


# ── the brief's reads (plan T4): a project's clone addresses, and what a note says for the fingerprint ──


async def test_a_project_with_its_clone_addresses() -> None:
    from tests.unit.gitlab.replay import recorded

    listed = recorded("projects_maintained")["response"]["body"][0]  # GitLab's project, as listed
    project = await client(lambda _: httpx.Response(200, json=listed)).get_project(listed["id"])
    assert (project.path, project.http_url, project.ssh_url, project.default_branch) == (
        listed["path_with_namespace"],
        listed["http_url_to_repo"],
        listed["ssh_url_to_repo"],
        listed["default_branch"],
    )


async def test_a_notes_last_change_and_who_resolved_it_are_read() -> None:
    from tests.unit.gitlab.replay import recorded

    discussions = recorded("discussion_after_reply_and_resolve")["response"]["body"]
    gitlab = client(lambda _: httpx.Response(200, json=[discussions], headers={"x-next-page": ""}))
    (discussion,) = await gitlab.list_discussions(MrRef(project_id=PROJECT, mr_iid=1))  # answered by the mock
    first = discussions["notes"][0]
    note = discussion.notes[0]
    assert (note.updated_at, note.resolved, note.resolved_by_id) == (
        first["updated_at"],
        first["resolved"],
        first["resolved_by"]["id"],
    )
