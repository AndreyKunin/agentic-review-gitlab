"""Sign-in and access of the Tier 3 service (design §5.9; plan T3). GitLab is the sign-in server; the service
is only the protected resource.

- **Where to sign in.** ``/.well-known/oauth-protected-resource`` (RFC 9728; also with the ``/mcp`` suffix the
  MCP specification tries first) names GitLab and the one scope, ``read_user``. A request without a valid
  token gets ``401`` with a ``WWW-Authenticate`` header that points there and names the scope itself, because
  some agent apps (Cline) cannot set one.
- **The token check.** GitLab is asked about the person's token with that token (``GET /oauth/token/info``):
  it must have been issued to the installation's OAuth application, with exactly ``read_user``. Then
  ``GET /user``, as a bearer token, says who the person is; bot users and blocked users are refused. GitLab's
  answer is kept for one minute under a SHA-256 hash of the token. The token itself is never stored, logged
  or passed on: every other GitLab call uses the bot's token.
- **Access.** The person's level in the project, asked with the bot's token, must reach
  ``local_reviews.min_access_level`` (Developer by default).
- **Limits.** ``local_reviews.per_person_per_hour`` requests per person.
- **HTTPS only in production.** Plain HTTP is accepted only from this machine (a reverse proxy on it), or, for
  tests, from anywhere with ``AI_REVIEW_ALLOW_PLAIN_HTTP=1``.

GitLab unavailable is ``503``, never ``401``: a ``401`` would make the agent's app start a new sign-in.
"""

import hashlib
import ipaddress
from collections import deque
from dataclasses import dataclass
from typing import Any, Protocol

from starlette.requests import Request

from ai_review.domain.secrets import SecretValue
from ai_review.http.problem import Problem
from ai_review.ports.clock import Clock
from ai_review.ports.gitlab import GitLabError, GitLabErrorKind, GitLabUser, TokenInfo

SCOPE = "read_user"
CACHE_MS = 60_000
HOUR_MS = 3_600_000
METADATA_PATH = "/.well-known/oauth-protected-resource"
MCP_PATH = "/mcp"

NOT_FOR_US = "The token was not issued for the AI Review Service. Sign in again through your agent's app."
GITLAB_UNAVAILABLE = "GitLab could not be asked who you are. Try again in a moment."


@dataclass(frozen=True)
class Person:
    """The signed-in person, as GitLab names them."""

    id: int
    username: str


class SignInGitLab(Protocol):
    """What the sign-in and the access check ask GitLab (``GitLabPort``)."""

    async def token_info(self, token: SecretValue) -> TokenInfo | None: ...
    async def get_user(self, token: SecretValue, *, bearer: bool = False) -> GitLabUser: ...
    async def get_member_access_level(self, project_id: int, user_id: int) -> int: ...


class GitLabSignIn:
    """Who a token belongs to, checked with GitLab; the answer kept for a minute by a hash of the token."""

    def __init__(self, gitlab: SignInGitLab, *, client_id: str, clock: Clock) -> None:
        self._gitlab = gitlab
        self._client_id = client_id
        self._clock = clock
        self._cache: dict[str, tuple[int, Person | Problem]] = {}

    def cached(self) -> tuple[str, ...]:
        """The hashes the cache holds (for tests: never a token)."""
        return tuple(self._cache)

    async def person(self, token: SecretValue) -> Person:
        """The token's owner, or a ``Problem``: 401 for a token GitLab or this installation does not take,
        403 for a bot or blocked user, 503 when GitLab cannot be asked (not kept)."""
        now = self._clock.monotonic_ms()
        key = hashlib.sha256(token.reveal().encode()).hexdigest()
        kept = self._cache.get(key)
        if kept is not None and kept[0] > now:
            if isinstance(kept[1], Problem):
                raise kept[1]
            return kept[1]
        try:
            outcome: Person | Problem = await self._ask(token)
        except Problem as problem:
            if problem.status == 503:
                raise
            outcome = problem
        self._cache = {k: v for k, v in self._cache.items() if v[0] > now}
        self._cache[key] = (now + CACHE_MS, outcome)
        if isinstance(outcome, Problem):
            raise outcome
        return outcome

    async def _ask(self, token: SecretValue) -> Person:
        try:
            info = await self._gitlab.token_info(token)
        except GitLabError:
            raise Problem(503, "gitlab-unavailable", GITLAB_UNAVAILABLE) from None
        if info is None or info.application_uid != self._client_id or set(info.scopes) != {SCOPE}:
            raise Problem(401, "invalid-token", NOT_FOR_US)
        try:
            user = await self._gitlab.get_user(token, bearer=True)
        except GitLabError as error:
            if error.kind is GitLabErrorKind.FORBIDDEN:  # e.g. a blocked account
                raise Problem(403, "account-refused", "GitLab refuses your account.") from None
            if error.kind is GitLabErrorKind.AUTH:
                raise Problem(401, "invalid-token", NOT_FOR_US) from None
            raise Problem(503, "gitlab-unavailable", GITLAB_UNAVAILABLE) from None
        if user.id != info.user_id:
            raise Problem(401, "invalid-token", NOT_FOR_US)
        if user.bot:
            raise Problem(403, "account-refused", "A bot user may not use the AI Review Service.")
        if user.state != "active":
            raise Problem(403, "account-refused", "Your GitLab account is not active.")
        return Person(id=user.id, username=user.username)


def project_not_found() -> Problem:
    """For a project that does not exist and for one the person is no member of alike, so the answer does not
    tell whether a private project exists (GitLab hides it too; the review of the Tier 3 MR, 2026-12-25)."""
    return Problem(404, "project-not-found", "There is no such project, or you cannot see it.")


class AccessCheck:
    """The person's access level in a project, asked with the bot's token (design §5.9, step 5). Not a member:
    ``404``, as for a missing project; a member below the minimum, who can see the project: ``403``."""

    def __init__(self, gitlab: SignInGitLab, *, minimum: int) -> None:
        self._gitlab = gitlab
        self._minimum = minimum

    async def require(self, person: Person, project_id: int) -> int:
        try:
            level = await self._gitlab.get_member_access_level(project_id, person.id)
        except GitLabError:
            raise Problem(503, "gitlab-unavailable", "GitLab could not be asked about your access.") from None
        if level == 0:
            raise project_not_found()
        if level < self._minimum:
            raise Problem(
                403, "access-denied", f"You need access level {self._minimum} or higher in this project."
            )
        return level


class PerPersonLimit:
    """At most ``per_hour`` requests of one person in any hour (one replica: kept in memory)."""

    def __init__(self, per_hour: int, *, clock: Clock) -> None:
        self._per_hour = per_hour
        self._clock = clock
        self._seen: dict[int, deque[int]] = {}

    def take(self, person: Person) -> None:
        now = self._clock.monotonic_ms()
        seen = self._seen.setdefault(person.id, deque())
        while seen and seen[0] <= now - HOUR_MS:
            seen.popleft()
        if len(seen) >= self._per_hour:
            raise Problem(
                429,
                "too-many-requests",
                f"You sent more than {self._per_hour} requests in an hour. Try again later.",
                headers={"Retry-After": str((seen[0] + HOUR_MS - now + 999) // 1000)},
            )
        seen.append(now)


# ── HTTP: the metadata, the challenge, the token, the transport ─────────────


def _base(request: Request) -> str:
    return str(request.base_url).rstrip("/")


def protected_resource_metadata(request: Request, authorization_server: str) -> dict[str, Any]:
    """RFC 9728: this service is the resource at ``/mcp``; GitLab signs people in."""
    return {
        "resource": _base(request) + MCP_PATH,
        "authorization_servers": [authorization_server.rstrip("/")],
        "scopes_supported": [SCOPE],
        "bearer_methods_supported": ["header"],
    }


def challenge(request: Request, *, invalid: bool) -> str:
    """The ``WWW-Authenticate`` value of a ``401``: where to sign in, and the scope (design §5.9, step 1)."""
    value = f'Bearer resource_metadata="{_base(request)}{METADATA_PATH}{MCP_PATH}", scope="{SCOPE}"'
    return value + ', error="invalid_token"' if invalid else value


def bearer_token(request: Request) -> SecretValue | None:
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    return SecretValue(token.strip()) if scheme.lower() == "bearer" and token.strip() else None


def transport_allowed(request: Request, *, allow_plain_http: bool = False) -> bool:
    """Production is HTTPS only (design §5.9, step 7; user decision 2026-12-21): TLS, or plain HTTP from this
    machine, which is a reverse proxy on it — its forwarded headers give the scheme it was reached with.
    ``allow_plain_http`` (``AI_REVIEW_ALLOW_PLAIN_HTTP=1``) is for tests: plain HTTP from anywhere."""
    if allow_plain_http or request.url.scheme == "https":
        return True
    host = request.client.host if request.client else ""
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False
