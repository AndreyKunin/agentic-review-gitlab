"""In-process stand-ins for Vault/OpenBao and AWS Secrets Manager, shaped as their documented HTTP APIs
(Vault: ``POST /v1/auth/<mount>/login``, ``GET /v1/<mount>/data/<path>``, ``POST /v1/auth/token/revoke-self``;
AWS: ``POST /`` with ``X-Amz-Target: secretsmanager.GetSecretValue``). The real servers are exercised by the
functional suite (OpenBao and LocalStack containers)."""

import json
from dataclasses import dataclass, field
from typing import Any

import httpx

VAULT = "https://vault.test:8200"
AWS = "https://secretsmanager.eu-central-1.amazonaws.com"
JWT = "eyJ.service-account.token"


@dataclass
class FakeVault:
    fields: dict[str, Any] = field(default_factory=dict)
    role: str = "ai-review"
    auth_mount: str = "kubernetes"
    mount: str = "secret"
    path: str = "ai-review"
    login_status: int | None = None  # forced answer to the login
    read_status: int | None = None  # forced answer to the read
    unreachable: bool = False
    kv1: bool = False  # answer like a KV version 1 engine (no data.data)
    seen: list[httpx.Request] = field(default_factory=list)
    revoked: list[str] = field(default_factory=list)
    token: str = "hvs.issued-token"

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.seen.append(request)
        if self.unreachable:
            raise httpx.ConnectError("refused", request=request)
        path = request.url.path
        if path == f"/v1/auth/{self.auth_mount}/login" and request.method == "POST":
            if self.login_status is not None:
                return httpx.Response(self.login_status, json={"errors": ["forced"]})
            body = json.loads(request.content)
            if body.get("role") != self.role or body.get("jwt") != JWT:
                return httpx.Response(400, json={"errors": ["invalid role or token"]})
            return httpx.Response(200, json={"auth": {"client_token": self.token, "lease_duration": 3600}})
        if path == "/v1/auth/token/revoke-self" and request.method == "POST":
            self.revoked.append(request.headers.get("x-vault-token", ""))
            return httpx.Response(204)
        if path == f"/v1/{self.mount}/data/{self.path}" and request.method == "GET":
            if request.headers.get("x-vault-token") != self.token:
                return httpx.Response(403, json={"errors": ["permission denied"]})
            if self.read_status is not None:
                return httpx.Response(self.read_status, json={"errors": ["forced"]})
            if self.kv1:
                return httpx.Response(200, json={"data": self.fields})
            return httpx.Response(200, json={"data": {"data": self.fields, "metadata": {"version": 3}}})
        return httpx.Response(404, json={"errors": []})

    def client(self, **_: Any) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self.handler))


@dataclass
class FakeSecretsManager:
    secret_id: str = "ai-review/production"
    secret_string: str | None = "{}"
    error: tuple[int, str] | None = None  # (status, __type)
    unreachable: bool = False
    seen: list[httpx.Request] = field(default_factory=list)

    @classmethod
    def holding(cls, fields: dict[str, Any]) -> FakeSecretsManager:
        return cls(secret_string=json.dumps(fields))

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.seen.append(request)
        if self.unreachable:
            raise httpx.ConnectError("refused", request=request)
        if request.headers.get("x-amz-target") != "secretsmanager.GetSecretValue":
            return httpx.Response(400, json={"__type": "UnknownOperationException"})
        if self.error is not None:
            status, kind = self.error
            return httpx.Response(
                status, json={"__type": f"com.amazonaws.secretsmanager#{kind}", "message": "x"}
            )
        if json.loads(request.content).get("SecretId") != self.secret_id:
            return httpx.Response(400, json={"__type": "ResourceNotFoundException", "message": "x"})
        body: dict[str, Any] = {
            "ARN": "arn:aws:secretsmanager:eu-central-1:1:secret:x",
            "Name": self.secret_id,
        }
        if self.secret_string is not None:
            body["SecretString"] = self.secret_string
        else:
            body["SecretBinary"] = "AAAA"
        return httpx.Response(200, json=body)

    def client(self, **_: Any) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self.handler))


class FakeCredentials:
    """Frozen AWS credentials, as botocore's chain returns them (no real AWS account involved)."""

    access_key = "AKIAIOSFODNN7EXAMPLE"
    secret_key = "test-secret-key"
    token = None
