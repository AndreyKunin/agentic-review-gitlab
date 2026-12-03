"""U-secrets (plan step 16 part B; design §8.8): one contract every provider keeps — environment, Kubernetes
files, Vault/OpenBao, AWS Secrets Manager — then each provider's own failures."""

import os
import sys
from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path
from typing import Any

import pytest

from ai_review.adapters.secrets.aws import AwsSecretProvider
from ai_review.adapters.secrets.environment import EnvironmentSecretProvider
from ai_review.adapters.secrets.kubernetes import KubernetesSecretProvider
from ai_review.adapters.secrets.vault import VaultSecretProvider
from ai_review.domain.secrets import SecretValue
from ai_review.ports.secrets import SecretProvider, SecretsUnavailable
from tests.unit.secrets.fakes import AWS, JWT, VAULT, FakeCredentials, FakeSecretsManager, FakeVault

TOKEN = "glpat-" + "contract0value0001"  # built, so the scan finds no literal
KEY = "sk-ant-" + "contract-value-0002-abcdefgh"
HOOK = "webhook secret with spaces"

Make = Callable[[Mapping[str, Any], Path], SecretProvider]


def _environment(store: Mapping[str, Any], tmp: Path) -> SecretProvider:
    return EnvironmentSecretProvider({k: str(v) for k, v in store.items()})


def _kubernetes(store: Mapping[str, Any], tmp: Path) -> SecretProvider:
    directory = tmp / "mounted"
    directory.mkdir()
    for name, value in store.items():
        (directory / name).write_bytes(str(value).encode())
    return KubernetesSecretProvider(directory)


def _vault(store: Mapping[str, Any], tmp: Path) -> SecretProvider:
    token = tmp / "token"
    token.write_bytes(JWT.encode() + b"\n")
    fake = FakeVault(fields=dict(store))
    return VaultSecretProvider(
        address=VAULT,
        auth_mount="kubernetes",
        role="ai-review",
        token_file=token,
        mount="secret",
        path="ai-review",
        client=fake.client,
    )


def _aws(store: Mapping[str, Any], tmp: Path) -> SecretProvider:
    fake = FakeSecretsManager.holding(dict(store))
    return AwsSecretProvider(
        url=AWS,
        region="eu-central-1",
        secret_id="ai-review/production",
        client=fake.client,
        load_credentials=FakeCredentials,
    )


PROVIDERS: dict[str, Make] = {
    "environment": _environment,
    "kubernetes": _kubernetes,
    "vault": _vault,
    "aws": _aws,
}


@pytest.fixture(params=list(PROVIDERS))
def make(request: pytest.FixtureRequest, tmp_path: Path) -> Callable[[Mapping[str, Any]], SecretProvider]:
    build = PROVIDERS[request.param]
    return lambda store: build(store, tmp_path)


async def _problems(load: Awaitable[Mapping[str, SecretValue]]) -> SecretsUnavailable:
    with pytest.raises(SecretsUnavailable) as caught:
        await load
    return caught.value


# ── the contract ─────────────────────────────────────────────────────────────


async def test_every_required_and_present_optional_secret_is_given(
    make: Callable[[Mapping[str, Any]], SecretProvider],
) -> None:
    provider = make({"GITLAB_API_TOKEN": TOKEN, "GITLAB_WEBHOOK_SECRET": HOOK, "ANTHROPIC_API_KEY": KEY})
    found = await provider.load(
        ["GITLAB_API_TOKEN", "GITLAB_WEBHOOK_SECRET"], ["ANTHROPIC_API_KEY", "GITLAB_READ_TOKEN"]
    )
    assert {k: v.reveal() for k, v in found.items()} == {
        "GITLAB_API_TOKEN": TOKEN,
        "GITLAB_WEBHOOK_SECRET": HOOK,  # spaces inside are kept
        "ANTHROPIC_API_KEY": KEY,
    }
    assert all(isinstance(v, SecretValue) for v in found.values())
    assert provider.kind in PROVIDERS


async def test_every_problem_is_listed_at_once_and_no_value_shown(
    make: Callable[[Mapping[str, Any]], SecretProvider],
) -> None:
    provider = make({"GITLAB_API_TOKEN": TOKEN, "GITLAB_WEBHOOK_SECRET": "", "OPTIONAL_EMPTY": ""})
    error = await _problems(
        provider.load(["GITLAB_API_TOKEN", "GITLAB_WEBHOOK_SECRET", "ANTHROPIC_API_KEY"], ["OPTIONAL_EMPTY"])
    )
    assert [(p.name, p.problem) for p in error.problems] == [
        ("GITLAB_WEBHOOK_SECRET", "is empty"),
        ("ANTHROPIC_API_KEY", "is missing"),
    ]
    assert not error.transient
    assert TOKEN not in str(error) and TOKEN not in repr(error)
    assert str(error).startswith(f"secrets ({provider.kind}): GITLAB_WEBHOOK_SECRET is empty")


async def test_nothing_required_nothing_given(make: Callable[[Mapping[str, Any]], SecretProvider]) -> None:
    assert await make({}).load([], ["GITLAB_READ_TOKEN"]) == {}


# ── environment ──────────────────────────────────────────────────────────────


async def test_the_environment_provider_reads_only_the_names_asked_for() -> None:
    provider = EnvironmentSecretProvider({"GITLAB_API_TOKEN": TOKEN, "PATH": "/bin"})
    assert set(await provider.load(["GITLAB_API_TOKEN"], [])) == {"GITLAB_API_TOKEN"}


# ── kubernetes ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("raw", "value"), [(b"abc\n", "abc"), (b"abc\r\n", "abc"), (b"abc\n\n", "abc\n"), (b" abc ", " abc ")]
)
async def test_one_trailing_newline_is_removed_and_nothing_else(
    tmp_path: Path, raw: bytes, value: str
) -> None:
    (tmp_path / "GITLAB_API_TOKEN").write_bytes(raw)
    found = await KubernetesSecretProvider(tmp_path).load(["GITLAB_API_TOKEN"], [])
    assert found["GITLAB_API_TOKEN"].reveal() == value


async def test_a_missing_directory_is_named(tmp_path: Path) -> None:
    error = await _problems(KubernetesSecretProvider(tmp_path / "absent").load(["GITLAB_API_TOKEN"], []))
    assert error.problems[0].name == "provider" and "does not exist" in error.problems[0].problem


@pytest.mark.skipif(sys.platform == "win32", reason="symbolic links need privileges on Windows")
async def test_kubernetes_style_links_inside_the_directory_are_followed(tmp_path: Path) -> None:
    data = tmp_path / "..2026_12_01"
    data.mkdir()
    (data / "GITLAB_API_TOKEN").write_bytes(TOKEN.encode())
    (tmp_path / "..data").symlink_to(data.name)
    (tmp_path / "GITLAB_API_TOKEN").symlink_to("..data/GITLAB_API_TOKEN")
    assert (await KubernetesSecretProvider(tmp_path).load(["GITLAB_API_TOKEN"], []))[
        "GITLAB_API_TOKEN"
    ].reveal() == TOKEN


@pytest.mark.skipif(sys.platform == "win32", reason="symbolic links need privileges on Windows")
async def test_a_link_out_of_the_directory_is_refused(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.write_bytes(b"/etc/shadow-like")
    mounted = tmp_path / "mounted"
    mounted.mkdir()
    (mounted / "GITLAB_API_TOKEN").symlink_to(outside)
    error = await _problems(KubernetesSecretProvider(mounted).load(["GITLAB_API_TOKEN"], []))
    assert error.problems[0].problem == "is a link that leads out of the directory"


@pytest.mark.parametrize(
    ("raw", "problem"), [(b"\xff\xfe", "is not UTF-8 text"), (b"x" * 70_000, "is larger than 65536 bytes")]
)
async def test_a_file_that_is_not_a_secret_is_refused(tmp_path: Path, raw: bytes, problem: str) -> None:
    (tmp_path / "GITLAB_API_TOKEN").write_bytes(raw)
    error = await _problems(KubernetesSecretProvider(tmp_path).load(["GITLAB_API_TOKEN"], []))
    assert error.problems[0].problem == problem


@pytest.mark.skipif(
    sys.platform == "win32" or getattr(os, "geteuid", lambda: 0)() == 0,
    reason="file modes are not enforced here",
)
async def test_an_unreadable_file_is_named(tmp_path: Path) -> None:
    secret = tmp_path / "GITLAB_API_TOKEN"
    secret.write_bytes(TOKEN.encode())
    secret.chmod(0o000)
    try:
        error = await _problems(KubernetesSecretProvider(tmp_path).load(["GITLAB_API_TOKEN"], []))
    finally:
        secret.chmod(0o600)
    assert "cannot be read" in error.problems[0].problem


# ── vault / openbao ──────────────────────────────────────────────────────────


def _vault_with(
    tmp_path: Path, fake: FakeVault, *, token: bytes = JWT.encode(), namespace: str | None = None
) -> VaultSecretProvider:
    token_file = tmp_path / "token"
    token_file.write_bytes(token)
    return VaultSecretProvider(
        address=VAULT + "/",
        auth_mount=fake.auth_mount,
        role="ai-review",
        token_file=token_file,
        mount=fake.mount,
        path=fake.path,
        namespace=namespace,
        client=fake.client,
    )


async def test_vault_logs_in_reads_and_revokes_its_token(tmp_path: Path) -> None:
    fake = FakeVault(fields={"GITLAB_API_TOKEN": TOKEN}, auth_mount="jwt")
    found = await _vault_with(tmp_path, fake, namespace="team-a").load(["GITLAB_API_TOKEN"], [])
    assert found["GITLAB_API_TOKEN"].reveal() == TOKEN
    login, read, revoke = fake.seen
    assert (login.method, login.url.path) == ("POST", "/v1/auth/jwt/login")
    assert login.content == b'{"role":"ai-review","jwt":"' + JWT.encode() + b'"}'
    assert (read.method, read.url.path) == ("GET", "/v1/secret/data/ai-review")
    assert read.headers["x-vault-token"] == fake.token and revoke.url.path == "/v1/auth/token/revoke-self"
    assert fake.revoked == [fake.token]
    assert all(r.headers["x-vault-namespace"] == "team-a" for r in fake.seen)


@pytest.mark.parametrize(
    ("change", "problem", "transient"),
    [
        ({"login_status": 400}, "login refused (400): check the role 'ai-review'", False),
        ({"login_status": 503}, "login failed: Vault answered 503 (sealed?)", True),
        ({"read_status": 404}, "secret secret/data/ai-review does not exist", False),
        ({"read_status": 403}, "access denied to secret/data/ai-review", False),
        ({"read_status": 500}, "reading secret/data/ai-review failed: Vault answered 500", True),
        ({"unreachable": True}, "https://vault.test:8200 is unreachable", True),
        ({"kv1": True}, "secret/data/ai-review is not a KV version 2 secret", False),
    ],
)
async def test_vault_problems_name_what_to_check(
    tmp_path: Path, change: dict[str, Any], problem: str, transient: bool
) -> None:
    fake = FakeVault(fields={"GITLAB_API_TOKEN": TOKEN}, **change)
    error = await _problems(_vault_with(tmp_path, fake).load(["GITLAB_API_TOKEN"], []))
    (found,) = error.problems
    assert found.name == "provider" and found.problem.startswith(problem) and error.transient is transient
    assert fake.token not in str(error) and JWT not in str(error)


async def test_vault_still_revokes_its_token_when_the_read_fails(tmp_path: Path) -> None:
    fake = FakeVault(read_status=403)
    await _problems(_vault_with(tmp_path, fake).load(["GITLAB_API_TOKEN"], []))
    assert fake.revoked == [fake.token]


@pytest.mark.parametrize(("token", "problem"), [(b"", "is empty"), (None, "cannot be read")])
async def test_a_missing_or_empty_service_account_token(
    tmp_path: Path, token: bytes | None, problem: str
) -> None:
    fake = FakeVault()
    provider = _vault_with(tmp_path, fake, token=token or b"")
    if token is None:
        (tmp_path / "token").unlink()
    error = await _problems(provider.load(["GITLAB_API_TOKEN"], []))
    assert problem in error.problems[0].problem and fake.seen == []  # Vault was never called


async def test_a_vault_field_that_is_not_text(tmp_path: Path) -> None:
    error = await _problems(
        _vault_with(tmp_path, FakeVault(fields={"GITLAB_API_TOKEN": 42})).load(["GITLAB_API_TOKEN"], [])
    )
    assert [(p.name, p.problem) for p in error.problems] == [("GITLAB_API_TOKEN", "is not text")]


# ── aws secrets manager ──────────────────────────────────────────────────────


def _aws_with(fake: FakeSecretsManager, credentials: Any = FakeCredentials) -> AwsSecretProvider:
    return AwsSecretProvider(
        url=AWS,
        region="eu-central-1",
        secret_id="ai-review/production",
        client=fake.client,
        load_credentials=credentials,
    )


async def test_aws_asks_once_signed_for_secrets_manager(tmp_path: Path) -> None:
    fake = FakeSecretsManager.holding({"GITLAB_API_TOKEN": TOKEN})
    found = await _aws_with(fake).load(["GITLAB_API_TOKEN"], [])
    assert found["GITLAB_API_TOKEN"].reveal() == TOKEN
    (request,) = fake.seen
    assert (request.method, str(request.url)) == ("POST", AWS + "/")
    assert request.headers["content-type"] == "application/x-amz-json-1.1"
    authorization = request.headers["authorization"]
    assert authorization.startswith("AWS4-HMAC-SHA256 Credential=AKIAIOSFODNN7EXAMPLE/")
    assert "/eu-central-1/secretsmanager/aws4_request" in authorization


@pytest.mark.parametrize(
    ("fake", "problem", "transient"),
    [
        (
            FakeSecretsManager(error=(400, "ResourceNotFoundException")),
            "does not exist (check secret_id and region)",
            False,
        ),
        (
            FakeSecretsManager(error=(400, "AccessDeniedException")),
            "access denied: the pod's role needs",
            False,
        ),
        (FakeSecretsManager(error=(400, "DecryptionFailure")), "cannot be decrypted", False),
        (
            FakeSecretsManager(error=(400, "ThrottlingException")),
            "AWS answered 400 ThrottlingException",
            True,
        ),
        (FakeSecretsManager(error=(503, "ServiceUnavailable")), "AWS answered 503 ServiceUnavailable", True),
        (FakeSecretsManager(unreachable=True), "is unreachable", True),
        (FakeSecretsManager(secret_string="not json"), "is not a JSON object of secret names", False),
        (FakeSecretsManager(secret_string="[1, 2]"), "is not a JSON object of secret names", False),
        (FakeSecretsManager(secret_string=None), "has no SecretString", False),
    ],
)
async def test_aws_problems_name_what_to_check(
    fake: FakeSecretsManager, problem: str, transient: bool
) -> None:
    error = await _problems(_aws_with(fake).load(["GITLAB_API_TOKEN"], []))
    assert problem in error.problems[0].problem and error.transient is transient


async def test_no_aws_credentials_is_named() -> None:
    def none() -> Any:
        raise RuntimeError("no credentials")

    fake = FakeSecretsManager.holding({})
    error = await _problems(_aws_with(fake, none).load(["GITLAB_API_TOKEN"], []))
    assert "no AWS credentials" in error.problems[0].problem and fake.seen == []
