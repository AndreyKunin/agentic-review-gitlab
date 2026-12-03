"""Tier 2 with each secret provider (plan step 16 part B; design §8.8; F-SEC-15…18): the service in its
container gets the bot token and the webhook secret from a mounted Kubernetes Secret directory, a real
OpenBao server, or Secrets Manager (Moto) — never from its environment — and reviews as usual. A missing
secret keeps it from starting, naming the provider and the name."""

import datetime
import json
import uuid
from typing import Any

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from tests.functional.harness import BOT_TOKEN, HOOK_SECRET, REPOS, Harness
from tests.functional.test_tier2 import blocked

OPENBAO = "http://openbao:8200"
ROOT = {"X-Vault-Token": "functional-root"}
MOTO = "http://moto:5000"
SECRETS = {"GITLAB_API_TOKEN": BOT_TOKEN, "GITLAB_WEBHOOK_SECRET": HOOK_SECRET}


def _directory(name: str) -> str:
    path = REPOS / "secrets" / f"{name}-{uuid.uuid4().hex[:8]}"
    path.mkdir(parents=True)
    return str(path)


def _gate_works(service: Harness, defaults: tuple[str, dict[str, str]]) -> None:
    service.start_service(defaults, secrets_in_environment=False)
    blocked(service)  # the gate check blocks: the service reached GitLab with the token from the store


def test_f_sec_15_a_mounted_kubernetes_secret(service: Harness) -> None:
    directory = _directory("k8s")
    for name, value in SECRETS.items():
        (REPOS / directory / name).write_bytes(value.encode() + b"\n")  # as kubectl --from-file leaves it
    path, env = service.defaults(secrets={"provider": "kubernetes", "kubernetes": {"directory": directory}})
    _gate_works(service, (path, env))


def _openbao(fields: dict[str, str]) -> str:
    """OpenBao as an operator sets it up: the KV secret, a read-only policy, the jwt auth method with the
    public key of the 'service account', and the role; returns the token file the pod would have."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public = (
        key.public_key()
        .public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
        .decode()
    )
    with httpx.Client(base_url=OPENBAO, headers=ROOT, timeout=10) as bao:
        bao.post("/v1/secret/data/ai-review", json={"data": fields}).raise_for_status()
        policy = 'path "secret/data/ai-review" { capabilities = ["read"] }'
        bao.post("/v1/sys/policies/acl/ai-review", json={"policy": policy}).raise_for_status()
        if "jwt/" not in bao.get("/v1/sys/auth").json()["data"]:
            bao.post("/v1/sys/auth/jwt", json={"type": "jwt"}).raise_for_status()
        bao.post("/v1/auth/jwt/config", json={"jwt_validation_pubkeys": [public]}).raise_for_status()
        role = {"role_type": "jwt", "bound_audiences": ["vault"], "user_claim": "sub",
                "policies": ["ai-review"], "token_ttl": "5m"}  # fmt: skip
        bao.post("/v1/auth/jwt/role/ai-review", json=role).raise_for_status()
    now = datetime.datetime.now(datetime.UTC)
    claims = {"sub": "system:serviceaccount:ai-review:ai-review", "aud": "vault",
              "iat": now, "exp": now + datetime.timedelta(hours=1)}  # fmt: skip
    token_file = REPOS / _directory("vault") / "token"
    token_file.write_bytes(jwt.encode(claims, key, algorithm="RS256").encode())
    return str(token_file)


def _vault(token_file: str) -> dict[str, Any]:
    return {
        "provider": "vault",
        "vault": {
            "address": OPENBAO,
            "auth_method": "jwt",
            "auth_mount": "jwt",
            "role": "ai-review",
            "token_file": token_file,
            "mount": "secret",
            "path": "ai-review",
        },
    }


def test_f_sec_16_openbao(service: Harness) -> None:
    token_file = _openbao(SECRETS)
    path, env = service.defaults(secrets=_vault(token_file), network__allowed_hosts=["llm-emu", "openbao"])
    _gate_works(service, (path, env))


def _moto(fields: dict[str, str]) -> str:
    """Secrets Manager (Moto) holding the secret as a JSON object; returns its name."""
    import botocore.session

    name = f"ai-review/functional-{uuid.uuid4().hex[:8]}"
    client = botocore.session.get_session().create_client(
        "secretsmanager",
        region_name="eu-central-1",
        endpoint_url=MOTO,
        aws_access_key_id="functional",
        aws_secret_access_key="functional",
    )
    client.create_secret(Name=name, SecretString=json.dumps(fields))
    return name


def test_f_sec_17_aws_secrets_manager(service: Harness) -> None:
    name = _moto(SECRETS)
    path, env = service.defaults(
        secrets={"provider": "aws", "aws": {"region": "eu-central-1", "secret_id": name, "endpoint": MOTO}},
        network__allowed_hosts=["llm-emu", "moto"],
    )
    aws_identity = {"AWS_ACCESS_KEY_ID": "functional", "AWS_SECRET_ACCESS_KEY": "functional"}
    _gate_works(service, (path, {**env, **aws_identity}))


@pytest.mark.parametrize("provider", ["kubernetes", "vault"])
def test_f_sec_18_a_missing_secret_keeps_the_service_from_starting(service: Harness, provider: str) -> None:
    only_token = {"GITLAB_API_TOKEN": BOT_TOKEN}
    if provider == "kubernetes":
        directory = _directory("k8s-missing")
        (REPOS / directory / "GITLAB_API_TOKEN").write_bytes(BOT_TOKEN.encode())
        secrets: dict[str, Any] = {"provider": "kubernetes", "kubernetes": {"directory": directory}}
        hosts = ["llm-emu"]
    else:
        secrets, hosts = _vault(_openbao(only_token)), ["llm-emu", "openbao"]
    path, env = service.defaults(secrets=secrets, network__allowed_hosts=hosts)
    service.start_service((path, env), secrets_in_environment=False, wait=False)
    assert service.service_exit_code() == 2
    log = service.service_logs()
    assert f"secrets ({provider}): GITLAB_WEBHOOK_SECRET is missing" in log
    assert BOT_TOKEN not in log
