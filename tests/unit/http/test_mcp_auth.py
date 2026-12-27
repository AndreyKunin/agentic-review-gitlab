"""U-T3-AUTH: sign-in and access of the Tier 3 service (design §5.9; plan T3). GitLab is the sign-in server;
the service only checks the person's token with GitLab, never stores, logs or passes it on."""

import logging
from dataclasses import dataclass, field

import httpx
import pytest
from starlette.requests import Request

from ai_review.adapters.gitlab.client import GitLabClient
from ai_review.domain.secrets import SecretValue
from ai_review.http.app import create_local_app
from ai_review.http.mcp_auth import (
    AccessCheck,
    GitLabSignIn,
    PerPersonLimit,
    Person,
    bearer_token,
    challenge,
    transport_allowed,
)
from ai_review.http.problem import Problem
from ai_review.ports.gitlab import GitLabError, GitLabErrorKind, GitLabUser, TokenInfo
from tests.support.fakes import FakeClock
from tests.support.gitlab_world import BASE, TOKENS, World

CLIENT_ID = "3f6b0c2d" * 8
TOKEN = SecretValue("person-oauth-token-marker")


# ── a GitLab that answers what a test needs ──────────────────────────────────


@dataclass
class FakeGitLab:
    info: TokenInfo | None = field(default_factory=lambda: TokenInfo(7, CLIENT_ID, ("read_user",), 7200))
    user: GitLabUser = field(default_factory=lambda: GitLabUser(7, "alice"))
    levels: dict[int, int] = field(default_factory=dict)
    failure: GitLabError | None = None
    user_failure: GitLabError | None = None
    asked: list[str] = field(default_factory=list)

    async def token_info(self, token: SecretValue) -> TokenInfo | None:
        self.asked.append("token_info")
        if self.failure is not None:
            raise self.failure
        return self.info

    async def get_user(self, token: SecretValue, *, bearer: bool = False) -> GitLabUser:
        self.asked.append(f"user bearer={bearer}")
        if self.user_failure is not None:
            raise self.user_failure
        return self.user

    async def get_member_access_level(self, project_id: int, user_id: int) -> int:
        self.asked.append("access")
        if self.failure is not None:
            raise self.failure
        return self.levels.get(project_id, 0)


def sign_in(gitlab: FakeGitLab, clock: FakeClock | None = None) -> GitLabSignIn:
    clock = clock or FakeClock()
    return GitLabSignIn(gitlab, client_id=CLIENT_ID, clock=clock)


async def refused(sign: GitLabSignIn, token: SecretValue = TOKEN) -> Problem:
    with pytest.raises(Problem) as caught:
        await sign.person(token)
    return caught.value


def request(
    *, scheme: str = "https", client: str = "10.0.0.5", headers: dict[str, str] | None = None
) -> Request:
    return Request(
        {
            "type": "http",
            "method": "POST",
            "scheme": scheme,
            "server": ("service.example", 443 if scheme == "https" else 80),
            "client": (client, 50000),
            "path": "/mcp",
            "root_path": "",
            "query_string": b"",
            "headers": [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()],
        }
    )


# ── U-T3-AUTH-01 and 02: where to sign in ────────────────────────────────────


async def test_u_t3_auth_01_the_metadata_names_gitlab_and_the_scope() -> None:
    app = create_local_app(authorization_server="https://gitlab.example")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://service.example"
    ) as c:
        for path in ("/.well-known/oauth-protected-resource/mcp", "/.well-known/oauth-protected-resource"):
            answer = await c.get(path)
            assert answer.status_code == 200, path
            assert answer.json() == {
                "resource": "https://service.example/mcp",
                "authorization_servers": ["https://gitlab.example"],
                "scopes_supported": ["read_user"],
                "bearer_methods_supported": ["header"],
            }


def test_u_t3_auth_02_the_challenge_points_at_the_metadata_and_names_the_scope() -> None:
    plain = challenge(request(), invalid=False)
    assert plain == (
        'Bearer resource_metadata="https://service.example/.well-known/oauth-protected-resource/mcp", '
        'scope="read_user"'
    )
    assert challenge(request(), invalid=True) == plain + ', error="invalid_token"'


@pytest.mark.parametrize(
    ("header", "token"),
    [("Bearer abc", "abc"), ("bearer abc", "abc"), ("Basic abc", None), ("Bearer ", None), (None, None)],
)
def test_the_bearer_token_is_read_from_the_authorization_header(
    header: str | None, token: str | None
) -> None:
    found = bearer_token(request(headers={"Authorization": header} if header else None))
    assert (found.reveal() if found else None) == token


# ── U-T3-AUTH-03 to 07: the token kinds, through the real client and gitlab-emu ─


async def _emu_token(
    world: World, uid: str = CLIENT_ID, scopes: tuple[str, ...] = ("read_user",)
) -> SecretValue:
    token = world.emu.state.add_oauth_token(world.emu.state.users[2], uid, scopes)  # "dev"
    return SecretValue(token.token)


def _emu_sign_in(world: World) -> GitLabSignIn:
    http = httpx.AsyncClient(transport=httpx.ASGITransport(app=world.emu.api), base_url=BASE)
    gitlab = GitLabClient(base_url=BASE, token=SecretValue(TOKENS["bot"]), http=http, clock=FakeClock())
    return GitLabSignIn(gitlab, client_id=CLIENT_ID, clock=FakeClock())


async def test_u_t3_auth_03_a_token_of_the_installations_application_with_read_user_is_accepted(
    world: World,
) -> None:
    person = await _emu_sign_in(world).person(await _emu_token(world))
    assert person == Person(id=2, username="dev")
    calls = [c["path"] for c in world.emu.state.calls]
    assert calls == ["/oauth/token/info", "/api/v4/user"]  # asked with the person's token, as Bearer


@pytest.mark.parametrize(
    ("uid", "scopes"),
    [
        ("another-application", ("read_user",)),  # U-T3-AUTH-04
        (CLIENT_ID, ("read_user", "api")),  # U-T3-AUTH-05
        (CLIENT_ID, ()),
    ],
)
async def test_u_t3_auth_04_05_a_token_made_for_something_else_is_refused(
    world: World, uid: str, scopes: tuple[str, ...]
) -> None:
    problem = await refused(_emu_sign_in(world), await _emu_token(world, uid, scopes))
    assert (problem.status, problem.name) == (401, "invalid-token")


async def test_u_t3_auth_06_a_personal_access_token_is_refused(world: World) -> None:
    problem = await refused(_emu_sign_in(world), SecretValue(TOKENS["dev"]))
    assert problem.status == 401


@pytest.mark.parametrize("action", ["revoked", "expires_in_seconds"])
async def test_u_t3_auth_07_an_expired_or_revoked_token_is_refused(world: World, action: str) -> None:
    token = await _emu_token(world)
    found = world.emu.state.oauth_tokens[token.reveal()]
    if action == "revoked":
        found.revoked = True
    else:
        found.expires_in_seconds = 0
    assert (await refused(_emu_sign_in(world), token)).status == 401


# ── U-T3-AUTH-08: who the person is ──────────────────────────────────────────


@pytest.mark.parametrize(
    ("user", "status"),
    [(GitLabUser(7, "helper-bot", bot=True), 403), (GitLabUser(7, "alice", state="blocked"), 403)],
)
async def test_u_t3_auth_08_bot_users_and_blocked_users_are_refused(user: GitLabUser, status: int) -> None:
    assert (await refused(sign_in(FakeGitLab(user=user)))).status == status


async def test_a_user_gitlab_refuses_to_show_is_refused() -> None:
    gitlab = FakeGitLab(user_failure=GitLabError(GitLabErrorKind.FORBIDDEN, status=403))
    assert (await refused(sign_in(gitlab))).status == 403


async def test_a_user_other_than_the_tokens_owner_is_refused() -> None:
    assert (await refused(sign_in(FakeGitLab(user=GitLabUser(8, "mallory"))))).status == 401


async def test_the_user_is_asked_with_the_persons_token_as_bearer() -> None:
    gitlab = FakeGitLab()
    await sign_in(gitlab).person(TOKEN)
    assert gitlab.asked == ["token_info", "user bearer=True"]


# ── U-T3-AUTH-09 and 10: the cache, and GitLab unavailable ───────────────────


async def test_u_t3_auth_09_gitlabs_answer_is_kept_for_a_minute_by_a_hash_of_the_token() -> None:
    gitlab, clock = FakeGitLab(), FakeClock()
    sign = sign_in(gitlab, clock)
    await sign.person(TOKEN)
    clock.advance(59_000)
    await sign.person(TOKEN)
    assert len(gitlab.asked) == 2  # asked once
    clock.advance(2_000)
    await sign.person(TOKEN)
    assert len(gitlab.asked) == 4  # asked again after a minute
    assert "person-oauth-token-marker" not in repr(vars(sign)) and all(len(k) == 64 for k in sign.cached())


async def test_a_refusal_is_kept_for_a_minute_too() -> None:
    gitlab = FakeGitLab(info=None)
    sign = sign_in(gitlab)
    await refused(sign)
    await refused(sign)
    assert gitlab.asked == ["token_info"]


async def test_u_t3_auth_10_gitlab_unavailable_is_503_and_never_401_nor_kept() -> None:
    gitlab = FakeGitLab(failure=GitLabError(GitLabErrorKind.UNAVAILABLE))
    sign = sign_in(gitlab)
    assert (await refused(sign)).status == 503  # not 401: the agent's app would start a new sign-in
    await refused(sign)
    assert gitlab.asked == ["token_info", "token_info"]  # not kept


# ── U-T3-AUTH-11: the access level ───────────────────────────────────────────


@pytest.mark.parametrize(
    ("level", "minimum", "allowed"),
    [
        (30, 30, True),
        (40, 30, True),
        (50, 40, True),
        (20, 30, False),
        (10, 30, False),
        (0, 30, False),
        (30, 40, False),
    ],
)
async def test_u_t3_auth_11_the_access_level_is_checked_with_the_bots_token(
    level: int, minimum: int, allowed: bool
) -> None:
    check = AccessCheck(FakeGitLab(levels={42: level}), minimum=minimum)
    if allowed:
        assert await check.require(Person(7, "alice"), 42) == level
    else:
        with pytest.raises(Problem) as caught:
            await check.require(Person(7, "alice"), 42)
        # not a member: as for a missing project, so a private one's existence is not told (2026-12-25)
        expected = (404, "project-not-found") if level == 0 else (403, "access-denied")
        assert (caught.value.status, caught.value.name) == expected


async def test_the_access_check_with_gitlab_unavailable_is_503() -> None:
    check = AccessCheck(FakeGitLab(failure=GitLabError(GitLabErrorKind.UNAVAILABLE)), minimum=30)
    with pytest.raises(Problem) as caught:
        await check.require(Person(7, "alice"), 42)
    assert caught.value.status == 503


# ── U-T3-AUTH-12: the rate limit per person ──────────────────────────────────


def test_u_t3_auth_12_one_person_is_limited_per_hour_and_others_are_not() -> None:
    clock = FakeClock()
    limit = PerPersonLimit(3, clock=clock)
    for _ in range(3):
        limit.take(Person(7, "alice"))
    with pytest.raises(Problem) as caught:
        limit.take(Person(7, "alice"))
    assert (caught.value.status, caught.value.name) == (429, "too-many-requests")
    assert caught.value.headers["Retry-After"] == "3600"
    limit.take(Person(8, "bob"))
    clock.advance(3_601_000)
    limit.take(Person(7, "alice"))


# ── U-T3-AUTH-13: HTTPS in production, plain HTTP only for tests ─────────────


@pytest.mark.parametrize(
    ("scheme", "client", "allowed"),
    [
        ("https", "10.0.0.5", True),
        ("http", "127.0.0.1", True),
        ("http", "::1", True),
        ("http", "10.0.0.5", False),
        ("http", "not-an-address", False),
    ],
)
def test_u_t3_auth_13_plain_http_is_refused_except_from_localhost(
    scheme: str, client: str, allowed: bool
) -> None:
    assert transport_allowed(request(scheme=scheme, client=client)) is allowed


def test_u_t3_auth_13_the_test_switch_allows_plain_http_from_anywhere() -> None:
    assert transport_allowed(request(scheme="http", client="172.20.223.1"), allow_plain_http=True)


async def _get(app_kwargs: dict[str, object], path: str, *, scheme: str, client: str) -> httpx.Response:
    app = create_local_app(authorization_server="https://gitlab.example", **app_kwargs)  # type: ignore[arg-type]
    transport = httpx.ASGITransport(app=app, client=(client, 50000))
    async with httpx.AsyncClient(transport=transport, base_url=f"{scheme}://service.example") as c:
        return await c.get(path)


async def test_u_t3_auth_13_the_app_refuses_plain_http_from_another_machine() -> None:
    metadata = "/.well-known/oauth-protected-resource/mcp"
    refused = await _get({}, metadata, scheme="http", client="172.20.223.1")
    assert (refused.status_code, refused.json()["type"]) == (403, "/v1/problems/https-required")
    assert (await _get({}, metadata, scheme="https", client="172.20.223.1")).status_code == 200
    assert (await _get({}, metadata, scheme="http", client="127.0.0.1")).status_code == 200


@pytest.mark.parametrize("path", ["/healthz", "/readyz"])
async def test_the_probes_answer_over_plain_http(path: str) -> None:
    assert (await _get({}, path, scheme="http", client="10.0.0.5")).status_code == 200


async def test_with_the_test_switch_the_app_accepts_plain_http() -> None:
    metadata = "/.well-known/oauth-protected-resource/mcp"
    answer = await _get({"allow_plain_http": True}, metadata, scheme="http", client="172.20.223.1")
    assert answer.status_code == 200


# ── U-T3-AUTH-14: no token anywhere ──────────────────────────────────────────


async def test_u_t3_auth_14_the_token_is_never_in_a_refusal_or_a_log_line(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    cases = [
        sign_in(FakeGitLab(info=None)),
        sign_in(FakeGitLab(failure=GitLabError(GitLabErrorKind.UNAVAILABLE))),
        sign_in(FakeGitLab(user=GitLabUser(7, "helper-bot", bot=True))),
        sign_in(FakeGitLab(info=TokenInfo(7, "another-application", ("read_user",), 7200))),
    ]
    for sign in cases:
        problem = await refused(sign)
        assert "person-oauth-token-marker" not in f"{problem!r} {problem} {problem.detail} {problem.headers}"
    await _emu_sign_in(world).person(await _emu_token(world))
    assert "person-oauth-token-marker" not in caplog.text and "oauth-0" not in caplog.text
