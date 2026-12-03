"""How adapters authenticate a request (design §4.2): API-key headers, bearer tokens, AWS SigV4.

Cloud credentials come from the vendors' own default chains (decision Q33): botocore for AWS (env keys, IRSA,
EKS Pod Identity, instance role) and SigV4 signing; google-auth for Google (Workload Identity Federation,
service account, ADC); azure-identity for Entra ID (workload / managed identity, env). Only their credential
parts are used — requests still go through our own HTTP client. Their blocking calls run in a thread, and
tokens are cached until shortly before they expire. A credential failure is an ``auth`` error.
"""

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Protocol

import httpx

from ai_review.domain.secrets import SecretValue
from ai_review.ports.clock import Clock
from ai_review.ports.llm import LlmError, LlmErrorKind

REFRESH_MARGIN_S = 300  # refresh a token five minutes before it expires


class RequestAuth(Protocol):
    async def apply(self, request: httpx.Request) -> None:
        """Add credentials to ``request``; raises LlmError(auth) when none can be obtained."""
        ...


class NoAuth:
    async def apply(self, request: httpx.Request) -> None:
        return None


@dataclass(frozen=True)
class HeaderAuth:
    """A static secret in a header: ``x-api-key``, ``api-key``, ``x-goog-api-key`` or ``Authorization``."""

    header: str
    secret: SecretValue
    prefix: str = ""

    async def apply(self, request: httpx.Request) -> None:
        request.headers[self.header] = self.prefix + self.secret.reveal()


@dataclass(frozen=True)
class Token:
    value: str
    expires_at_s: float  # on the clock's monotonic scale


class TokenSource(Protocol):
    def fetch(self) -> Token:
        """Get a fresh token (blocking; called in a thread)."""
        ...


@dataclass
class BearerAuth:
    """``Authorization: Bearer <token>`` from a TokenSource, cached until shortly before it expires."""

    source: TokenSource
    clock: Clock
    provider: str
    _token: Token | None = field(default=None, init=False)
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock, init=False)

    async def apply(self, request: httpx.Request) -> None:
        async with self._lock:
            now = self.clock.monotonic_ms() / 1000
            if self._token is None or self._token.expires_at_s - REFRESH_MARGIN_S <= now:
                try:
                    self._token = await asyncio.to_thread(self.source.fetch)
                except Exception:
                    raise LlmError(LlmErrorKind.AUTH, provider=self.provider) from None
            token = self._token
        request.headers["Authorization"] = f"Bearer {token.value}"


# ── Google ───────────────────────────────────────────────────────────────────

GOOGLE_SCOPE = "https://www.googleapis.com/auth/cloud-platform"


@dataclass
class GoogleTokenSource:
    """google.auth.default(): WIF, service account key, metadata server, gcloud ADC."""

    clock: Clock
    _credentials: Any = field(default=None, init=False)

    def fetch(self) -> Token:
        import google.auth
        import google.auth.transport.requests

        if self._credentials is None:
            self._credentials, _ = google.auth.default(scopes=[GOOGLE_SCOPE])
        self._credentials.refresh(google.auth.transport.requests.Request())
        expiry = self._credentials.expiry  # naive UTC datetime, or None
        lifetime = 3600.0
        if expiry is not None:
            import datetime

            lifetime = (expiry - datetime.datetime.now(datetime.UTC).replace(tzinfo=None)).total_seconds()
        return Token(value=self._credentials.token, expires_at_s=self.clock.monotonic_ms() / 1000 + lifetime)


# ── Azure ────────────────────────────────────────────────────────────────────

AZURE_DEFAULT_SCOPE = "https://cognitiveservices.azure.com/.default"


@dataclass
class AzureTokenSource:
    """azure.identity.DefaultAzureCredential: workload identity, managed identity, environment, CLI."""

    scope: str
    clock: Clock
    _credential: Any = field(default=None, init=False)

    def fetch(self) -> Token:
        import time

        from azure.identity import DefaultAzureCredential

        if self._credential is None:
            self._credential = DefaultAzureCredential()
        access = self._credential.get_token(self.scope)
        lifetime = access.expires_on - time.time()  # expires_on is Unix time
        return Token(value=access.token, expires_at_s=self.clock.monotonic_ms() / 1000 + lifetime)


# ── AWS ──────────────────────────────────────────────────────────────────────

type AwsCredentialLoader = Callable[[], Any]


def default_aws_credentials() -> Any:
    import botocore.session

    credentials = botocore.session.get_session().get_credentials()
    if credentials is None:
        raise RuntimeError("no AWS credentials")
    return credentials.get_frozen_credentials()


@dataclass(frozen=True)
class SigV4Auth:
    """AWS Signature Version 4, signed by botocore over the exact bytes we send."""

    region: str
    provider: str
    service: str = "bedrock"  # the signing name of bedrock-runtime in botocore's service model
    load_credentials: AwsCredentialLoader = default_aws_credentials

    async def apply(self, request: httpx.Request) -> None:
        try:
            credentials = await asyncio.to_thread(self.load_credentials)
        except Exception:
            raise LlmError(LlmErrorKind.AUTH, provider=self.provider) from None
        signed = sign_aws_request(request, credentials, region=self.region, service=self.service)
        request.headers.update(signed)


def sign_aws_request(
    request: httpx.Request, credentials: Any, *, region: str, service: str
) -> dict[str, str]:
    """The SigV4 headers for ``request`` (Authorization, X-Amz-Date, X-Amz-Security-Token if any)."""
    from botocore.auth import SigV4Auth as BotocoreSigV4
    from botocore.awsrequest import AWSRequest

    aws = AWSRequest(
        method=request.method,
        url=str(request.url),
        data=request.content,
        headers={"Content-Type": request.headers.get("content-type", "application/json")},
    )
    BotocoreSigV4(credentials, service, region).add_auth(aws)
    return {key: value for key, value in aws.headers.items() if key.lower() != "content-type"}
