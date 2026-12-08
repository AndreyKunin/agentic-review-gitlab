"""CI ID-token, webhook-secret and admin authentication (design §5.2).

**CI ID token** — issued by GitLab to the job (``id_tokens`` with audience ``ai-review``). Checked: the RS256
signature against GitLab's published keys (``<GITLAB_URL>/oauth/discovery/keys``, cached, fetched again for an
unknown key id), the issuer (GitLab's URL), the audience, expiry and not-before. Then the project: the token's
``project_id`` must be the request's project — or, for a fork MR, GitLab must report the token's project as
the MR's source project and the token's commit as the MR's head (``authorize_project``).

**Admin** — ``Authorization: Bearer <personal access token>``: GitLab says whose token it is, and the username
must be in ``AI_REVIEW_ADMINS``.

**Webhook** — ``X-Gitlab-Token`` compared in constant time with ``GITLAB_WEBHOOK_SECRET``.

Missing or invalid credentials → 401; valid credentials without the right → 403.
"""

import hmac
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

import httpx
import jwt
from jwt.algorithms import RSAAlgorithm

from ai_review.domain.secrets import SecretValue
from ai_review.http.problem import Problem
from ai_review.ports.gitlab import GitLabError, GitLabErrorKind, GitLabPort, MrSnapshot

# How each endpoint is authenticated, as the OpenAPI document and the README say it (x-authentication)
CI_TOKEN = {"x-authentication": "A CI job's ID token (`Authorization: Bearer`, audience ai-review)."}
ADMIN_TOKEN = {
    "x-authentication": "An administrator's own GitLab token (`Authorization: Bearer`); the user must be in "
    "AI_REVIEW_ADMINS."
}
CI_OR_ADMIN = {"x-authentication": "A CI job's ID token for that MR, or an administrator's GitLab token."}
WEBHOOK_SECRET = {
    "x-authentication": "GitLab's `X-Gitlab-Token` header: the webhook secret, GITLAB_WEBHOOK_SECRET."
}

KEYS_TTL_S = 600
LEEWAY_S = 30


@dataclass(frozen=True)
class CiCaller:
    project_id: int
    project_path: str
    sha: str
    pipeline_id: int | None
    job_id: int | None

    @property
    def key(self) -> str:
        return f"project:{self.project_id}"


@dataclass(frozen=True)
class AdminCaller:
    username: str

    @property
    def key(self) -> str:
        return f"admin:{self.username}"


Caller = CiCaller | AdminCaller


def unauthorized(detail: str) -> Problem:
    return Problem(401, "unauthorized", detail, headers={"WWW-Authenticate": "Bearer"})


def forbidden(detail: str) -> Problem:
    return Problem(403, "forbidden", detail)


def bearer(headers: Mapping[str, str]) -> str:
    value = headers.get("authorization", "")
    scheme, _, token = value.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise unauthorized("An Authorization: Bearer header is required.")
    return token.strip()


def looks_like_jwt(token: str) -> bool:
    return token.count(".") == 2 and token.startswith("eyJ")


class IdTokenVerifier:
    """Verifies GitLab CI ID tokens; the signing keys come from GitLab and are cached."""

    def __init__(
        self,
        *,
        gitlab_url: str,
        audience: str,
        http: httpx.AsyncClient,
        now: Callable[[], float] = time.time,
        issuer: str | None = None,
    ) -> None:
        # the keys are read from where the service reaches GitLab; `iss` names GitLab's external URL, which
        # may differ (AI_REVIEW_OIDC_ISSUER, plan step 21)
        self.gitlab_url = gitlab_url.rstrip("/")
        self.issuer = (issuer or gitlab_url).rstrip("/")
        self.audience = audience
        self.http = http
        self.now = now
        self._keys: dict[str, Any] = {}
        self._fetched = 0.0

    async def _key(self, kid: str) -> Any:
        if kid not in self._keys or self.now() - self._fetched > KEYS_TTL_S:
            response = await self.http.get(f"{self.gitlab_url}/oauth/discovery/keys", timeout=10)
            response.raise_for_status()
            self._keys = {
                k["kid"]: RSAAlgorithm.from_jwk(k) for k in response.json().get("keys", []) if "kid" in k
            }
            self._fetched = self.now()
        if kid not in self._keys:
            raise unauthorized("The ID token is not signed by this GitLab.")
        return self._keys[kid]

    async def verify(self, token: str) -> CiCaller:
        try:
            header = jwt.get_unverified_header(token)
        except jwt.PyJWTError as error:
            raise unauthorized("The ID token is not a valid JWT.") from error
        if header.get("alg") != "RS256" or not header.get("kid"):
            raise unauthorized("The ID token must be signed with RS256 by GitLab.")
        try:
            key = await self._key(str(header["kid"]))
        except httpx.HTTPError as error:
            raise Problem(503, "gitlab-unavailable", "GitLab's signing keys could not be read.") from error
        try:
            claims = jwt.decode(
                token,
                key,
                algorithms=["RS256"],
                audience=self.audience,
                issuer=self.issuer,
                leeway=LEEWAY_S,
                options={"require": ["exp", "iat", "aud", "iss", "project_id", "sha"]},
            )
        except jwt.ExpiredSignatureError as error:
            raise unauthorized("The ID token has expired.") from error
        except jwt.InvalidAudienceError as error:
            raise unauthorized(f"The ID token's audience is not {self.audience!r}.") from error
        except jwt.InvalidIssuerError as error:
            raise unauthorized(f"The ID token was not issued by {self.issuer}.") from error
        except jwt.PyJWTError as error:
            raise unauthorized("The ID token is not valid.") from error
        try:
            return CiCaller(
                project_id=int(claims["project_id"]),
                project_path=str(claims.get("project_path", "")),
                sha=str(claims["sha"]),
                pipeline_id=int(claims["pipeline_id"]) if claims.get("pipeline_id") else None,
                job_id=int(claims["job_id"]) if claims.get("job_id") else None,
            )
        except (TypeError, ValueError) as error:
            raise unauthorized("The ID token's claims are not valid.") from error


class AdminVerifier:
    def __init__(self, *, gitlab: GitLabPort, admins: frozenset[str]) -> None:
        self.gitlab = gitlab
        self.admins = admins

    async def verify(self, token: str) -> AdminCaller:
        try:
            user = await self.gitlab.get_user(SecretValue(token))
        except GitLabError as error:
            if error.kind in (GitLabErrorKind.AUTH, GitLabErrorKind.FORBIDDEN):
                raise unauthorized("The GitLab token is not valid.") from error
            raise Problem(
                503, "gitlab-unavailable", "GitLab could not be asked who the caller is."
            ) from error
        if user.username not in self.admins:
            raise forbidden("This GitLab user is not an administrator of AI review.")
        return AdminCaller(username=user.username)


@dataclass(frozen=True)
class Authenticator:
    ci: IdTokenVerifier
    admin: AdminVerifier
    webhook_secret: SecretValue

    async def ci_caller(self, headers: Mapping[str, str]) -> CiCaller:
        token = bearer(headers)
        if not looks_like_jwt(token):
            raise unauthorized("A GitLab CI ID token is required.")
        return await self.ci.verify(token)

    async def admin_caller(self, headers: Mapping[str, str]) -> AdminCaller:
        token = bearer(headers)
        if looks_like_jwt(token):
            raise forbidden("This endpoint needs an administrator's GitLab token, not a CI ID token.")
        return await self.admin.verify(token)

    async def any_caller(self, headers: Mapping[str, str]) -> Caller:
        token = bearer(headers)
        return await (self.ci.verify(token) if looks_like_jwt(token) else self.admin.verify(token))

    def check_webhook(self, headers: Mapping[str, str]) -> None:
        given = headers.get("x-gitlab-token", "")
        if not hmac.compare_digest(given.encode(), self.webhook_secret.reveal().encode()):
            raise unauthorized("X-Gitlab-Token does not match.")


def authorize_project(caller: Caller, project_id: int, mr: MrSnapshot | None = None) -> None:
    """A CI caller may act on its own project, or — for a fork MR — on the target project when its token is
    the MR's source project at the MR's head commit (design §3.5, §5.2). Admins may act on any project."""
    if isinstance(caller, AdminCaller) or caller.project_id == project_id:
        return
    if (
        mr is not None
        and mr.from_fork
        and mr.source_project_id == caller.project_id
        and mr.head_sha == caller.sha
    ):
        return
    raise forbidden("The ID token is for another project.")
