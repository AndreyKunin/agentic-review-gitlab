"""The ``vault`` provider: HashiCorp Vault or OpenBao — the same HTTP API (design §8.8).

At start the service logs in with its service-account token (``token_file``) and role —
``POST /v1/auth/<auth_mount>/login`` with ``{"role", "jwt"}``, the request of both the ``kubernetes`` and the
``jwt`` auth method — reads the KV version 2 secret ``GET /v1/<mount>/data/<path>`` (one field per secret
name), and revokes its Vault token (``POST /v1/auth/token/revoke-self``). The Vault token is never stored.
"""

import asyncio
import contextlib
from collections.abc import Callable, Collection, Mapping
from pathlib import Path
from typing import Any

import httpx

from ai_review.adapters.secrets import pick
from ai_review.domain.secrets import SecretValue
from ai_review.ports.secrets import SecretProblem, SecretsUnavailable

TIMEOUT_S = 10.0


class VaultSecretProvider:
    kind = "vault"

    def __init__(
        self,
        *,
        address: str,
        auth_mount: str,
        role: str,
        token_file: Path,
        mount: str,
        path: str,
        namespace: str | None = None,
        client: Callable[[], httpx.AsyncClient] = httpx.AsyncClient,
    ) -> None:
        self._client = client
        self._http: httpx.AsyncClient | None = None
        self._address = address.rstrip("/")
        self._auth_mount = auth_mount
        self._role = role
        self._token_file = token_file
        self._mount = mount
        self._path = path
        self._namespace = namespace

    def _fail(self, problem: str, *, transient: bool = False) -> SecretsUnavailable:
        return SecretsUnavailable(self.kind, [SecretProblem("provider", problem, transient)])

    def _headers(self, token: str | None = None) -> dict[str, str]:
        headers = {"X-Vault-Request": "true"}
        if self._namespace:
            headers["X-Vault-Namespace"] = self._namespace
        if token is not None:
            headers["X-Vault-Token"] = token
        return headers

    async def _call(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        assert self._http is not None
        try:
            return await self._http.request(method, f"{self._address}/v1/{path}", timeout=TIMEOUT_S, **kwargs)
        except httpx.HTTPError:
            raise self._fail(f"{self._address} is unreachable", transient=True) from None

    async def load(self, required: Collection[str], optional: Collection[str]) -> Mapping[str, SecretValue]:
        async with self._client() as http:  # one load at start: a client of its own (its CA, its TLS)
            self._http = http
            try:
                return await self._load(required, optional)
            finally:
                self._http = None

    async def _load(self, required: Collection[str], optional: Collection[str]) -> Mapping[str, SecretValue]:
        try:
            jwt = (await asyncio.to_thread(self._token_file.read_text, encoding="utf-8")).strip()
        except OSError:
            raise self._fail(f"token_file {self._token_file} cannot be read") from None
        if not jwt:
            raise self._fail(f"token_file {self._token_file} is empty")
        login = await self._call(
            "POST",
            f"auth/{self._auth_mount}/login",
            json={"role": self._role, "jwt": jwt},
            headers=self._headers(),
        )
        if login.status_code >= 500:
            raise self._fail(f"login failed: Vault answered {login.status_code} (sealed?)", transient=True)
        if login.status_code != 200:
            raise self._fail(
                f"login refused ({login.status_code}): check the role {self._role!r}, the auth mount "
                f"{self._auth_mount!r} and the service account bound to the role"
            )
        try:
            token = str(login.json()["auth"]["client_token"])
        except KeyError, TypeError, ValueError:
            raise self._fail("login answer has no auth.client_token") from None
        try:
            read = await self._call("GET", f"{self._mount}/data/{self._path}", headers=self._headers(token))
        finally:
            with contextlib.suppress(SecretsUnavailable):  # it expires by itself; it was never stored
                await self._call("POST", "auth/token/revoke-self", headers=self._headers(token))
        where = f"{self._mount}/data/{self._path}"
        if read.status_code == 404:
            raise self._fail(f"secret {where} does not exist")
        if read.status_code == 403:
            raise self._fail(f"access denied to {where}: the role's policy must allow read on it")
        if read.status_code >= 500:
            raise self._fail(f"reading {where} failed: Vault answered {read.status_code}", transient=True)
        if read.status_code != 200:
            raise self._fail(f"reading {where} failed: Vault answered {read.status_code}")
        try:
            fields = read.json()["data"]["data"]
        except KeyError, TypeError, ValueError:
            raise self._fail(f"{where} is not a KV version 2 secret") from None
        if not isinstance(fields, dict):
            raise self._fail(f"{where} holds no fields")
        return pick(self.kind, fields, required, optional)
