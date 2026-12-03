"""Credentials (design §4.2; decision Q33): headers, cached tokens, SigV4 — with fakes, no cloud access."""

import asyncio
import datetime
from typing import Any

import httpx
import pytest
from botocore.credentials import Credentials

from ai_review.adapters.llm import credentials as creds
from ai_review.adapters.llm.credentials import (
    AzureTokenSource,
    BearerAuth,
    GoogleTokenSource,
    HeaderAuth,
    NoAuth,
    SigV4Auth,
    Token,
    sign_aws_request,
)
from ai_review.domain.secrets import SecretValue
from ai_review.ports.llm import LlmError, LlmErrorKind
from tests.support.fakes import FakeClock


def _request() -> httpx.Request:
    return httpx.Request(
        "POST",
        "https://bedrock-runtime.eu-central-1.amazonaws.com/model/arn%3Aaws%3Ax/converse",
        content=b'{"messages": []}',
        headers={"Content-Type": "application/json"},
    )


async def test_no_auth_adds_nothing() -> None:
    request = _request()
    await NoAuth().apply(request)
    assert "authorization" not in request.headers


async def test_header_auth_with_and_without_prefix() -> None:
    request = _request()
    await HeaderAuth("x-api-key", SecretValue("k1")).apply(request)
    await HeaderAuth("Authorization", SecretValue("k2"), prefix="Bearer ").apply(request)
    assert (request.headers["x-api-key"], request.headers["authorization"]) == ("k1", "Bearer k2")


class CountingSource:
    def __init__(self, clock: FakeClock, lifetime_s: float = 3600, fail: bool = False) -> None:
        self.clock, self.lifetime_s, self.fail, self.calls = clock, lifetime_s, fail, 0

    def fetch(self) -> Token:
        self.calls += 1
        if self.fail:
            raise RuntimeError("no credentials: SECRET-DETAIL")
        return Token(
            value=f"token-{self.calls}", expires_at_s=self.clock.monotonic_ms() / 1000 + self.lifetime_s
        )


async def test_bearer_token_is_cached_until_shortly_before_expiry() -> None:
    clock = FakeClock()
    source = CountingSource(clock)
    auth = BearerAuth(source=source, clock=clock, provider="vertex")
    for _ in range(3):
        request = _request()
        await auth.apply(request)
        assert request.headers["authorization"] == "Bearer token-1"
    clock.advance((3600 - creds.REFRESH_MARGIN_S - 1) * 1000)
    await auth.apply(_request())
    assert source.calls == 1
    clock.advance(2000)  # now inside the refresh margin
    request = _request()
    await auth.apply(request)
    assert (source.calls, request.headers["authorization"]) == (2, "Bearer token-2")


async def test_concurrent_requests_fetch_one_token() -> None:
    clock = FakeClock()
    source = CountingSource(clock)
    auth = BearerAuth(source=source, clock=clock, provider="vertex")
    await asyncio.gather(*(auth.apply(_request()) for _ in range(5)))
    assert source.calls == 1


async def test_a_credential_failure_is_an_auth_error_without_details() -> None:
    clock = FakeClock()
    auth = BearerAuth(source=CountingSource(clock, fail=True), clock=clock, provider="azure_openai")
    with pytest.raises(LlmError) as caught:
        await auth.apply(_request())
    assert (caught.value.kind, caught.value.provider) == (LlmErrorKind.AUTH, "azure_openai")
    assert "SECRET-DETAIL" not in str(caught.value)


# ── Google ───────────────────────────────────────────────────────────────────


class FakeGoogleCredentials:
    def __init__(self) -> None:
        self.token: str | None = None
        self.expiry: datetime.datetime | None = None
        self.refreshes = 0

    def refresh(self, request: Any) -> None:
        self.refreshes += 1
        self.token = f"ya29.fake-{self.refreshes}"
        self.expiry = datetime.datetime.now(datetime.UTC).replace(tzinfo=None) + datetime.timedelta(
            seconds=1800
        )


def test_google_source_uses_the_default_chain_with_the_cloud_platform_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import google.auth

    fake = FakeGoogleCredentials()
    seen: dict[str, Any] = {}

    def default(scopes: list[str]) -> tuple[FakeGoogleCredentials, str]:
        seen["scopes"] = scopes
        return fake, "project"

    monkeypatch.setattr(google.auth, "default", default)
    clock = FakeClock(start_ms=10_000)
    token = GoogleTokenSource(clock=clock).fetch()
    assert seen["scopes"] == ["https://www.googleapis.com/auth/cloud-platform"]
    assert token.value == "ya29.fake-1"
    assert 10 + 1790 <= token.expires_at_s <= 10 + 1800


def test_google_source_without_expiry_assumes_an_hour(monkeypatch: pytest.MonkeyPatch) -> None:
    import google.auth

    class NoExpiry(FakeGoogleCredentials):
        def refresh(self, request: Any) -> None:
            self.token = "ya29.x"
            self.expiry = None

    monkeypatch.setattr(google.auth, "default", lambda scopes: (NoExpiry(), "p"))
    assert GoogleTokenSource(clock=FakeClock()).fetch().expires_at_s == 3600


# ── Azure ────────────────────────────────────────────────────────────────────


def test_azure_source_uses_default_azure_credential(monkeypatch: pytest.MonkeyPatch) -> None:
    import time

    import azure.identity

    asked: list[str] = []

    class FakeCredential:
        def get_token(self, scope: str) -> Any:
            asked.append(scope)
            return type("AccessToken", (), {"token": "eyJ.fake", "expires_on": int(time.time()) + 3000})()

    monkeypatch.setattr(azure.identity, "DefaultAzureCredential", FakeCredential)
    token = AzureTokenSource(scope="https://cognitiveservices.azure.com/.default", clock=FakeClock()).fetch()
    assert asked == ["https://cognitiveservices.azure.com/.default"]
    assert token.value == "eyJ.fake"
    assert 2990 <= token.expires_at_s <= 3001


# ── AWS ──────────────────────────────────────────────────────────────────────


async def test_sigv4_signs_with_the_bedrock_service_and_region() -> None:
    credentials = Credentials(
        "AKIDEXAMPLE", "wJalrXUtnFEMI/K7MDENG", "session-token-marker"
    ).get_frozen_credentials()
    auth = SigV4Auth(region="eu-central-1", provider="bedrock", load_credentials=lambda: credentials)
    request = _request()
    await auth.apply(request)
    authorization = request.headers["authorization"]
    assert authorization.startswith("AWS4-HMAC-SHA256 Credential=AKIDEXAMPLE/")
    assert "/eu-central-1/bedrock/aws4_request" in authorization
    assert "SignedHeaders=" in authorization and "Signature=" in authorization
    assert request.headers["x-amz-security-token"] == "session-token-marker"
    assert request.headers["x-amz-date"]
    assert request.headers["content-type"] == "application/json"  # unchanged


def test_sigv4_signature_depends_on_the_body() -> None:
    credentials = Credentials("AKID", "SECRET").get_frozen_credentials()
    first = sign_aws_request(_request(), credentials, region="eu-central-1", service="bedrock")
    other = httpx.Request(
        "POST",
        str(_request().url),
        content=b'{"messages": [1]}',
        headers={"Content-Type": "application/json"},
    )
    second = sign_aws_request(other, credentials, region="eu-central-1", service="bedrock")
    if first["X-Amz-Date"] == second["X-Amz-Date"]:
        assert first["Authorization"] != second["Authorization"]


async def test_sigv4_without_credentials_is_an_auth_error() -> None:
    def missing() -> Any:
        raise RuntimeError("no AWS credentials")

    with pytest.raises(LlmError) as caught:
        await SigV4Auth(region="eu-central-1", provider="bedrock", load_credentials=missing).apply(_request())
    assert caught.value.kind is LlmErrorKind.AUTH


def test_default_aws_chain_without_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    import botocore.session

    class Session:
        def get_credentials(self) -> None:
            return None

    monkeypatch.setattr(botocore.session, "get_session", lambda: Session())
    with pytest.raises(RuntimeError, match="no AWS credentials"):
        creds.default_aws_credentials()


def test_default_aws_chain_returns_frozen_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    import botocore.session

    class Session:
        def get_credentials(self) -> Credentials:
            return Credentials("AKID", "SECRET", "TOKEN")

    monkeypatch.setattr(botocore.session, "get_session", lambda: Session())
    frozen = creds.default_aws_credentials()
    assert (frozen.access_key, frozen.token) == ("AKID", "TOKEN")
