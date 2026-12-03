"""U-secrets: which names are secrets, which provider ``defaults.yaml`` chooses, one source only, retries."""

import ssl
import sys
from pathlib import Path
from typing import Any

import pytest

from ai_review.adapters.config.loader import builtin_defaults
from ai_review.adapters.config.schema import DefaultsFile, validate_defaults
from ai_review.adapters.secrets import registry
from ai_review.adapters.secrets.aws import AwsSecretProvider
from ai_review.adapters.secrets.environment import EnvironmentSecretProvider
from ai_review.adapters.secrets.kubernetes import KubernetesSecretProvider
from ai_review.adapters.secrets.vault import VaultSecretProvider
from ai_review.domain.secrets import SecretValue
from ai_review.ports.secrets import SecretProblem, SecretsUnavailable
from tests.unit.config.helpers import changed, defaults_data, to_doc

VAULT = {
    "address": "https://vault.test:8200",
    "auth_method": "kubernetes",
    "auth_mount": "kubernetes",
    "role": "ai-review",
    "token_file": "/var/run/secrets/vault/token",
    "mount": "secret",
    "path": "ai-review",
}


def defaults(**secrets: Any) -> DefaultsFile:
    data = defaults_data()
    data["secrets"] = secrets or {"provider": "environment"}
    hosts = list(data["network"]["allowed_hosts"])
    data["network"]["allowed_hosts"] = [*hosts, "vault.test", "secretsmanager.eu-central-1.amazonaws.com"]
    return validate_defaults(to_doc(data))


def test_the_secrets_of_the_service() -> None:
    required, optional = registry.secret_names(validate_defaults(builtin_defaults()))
    assert required == ("GITLAB_API_TOKEN", "GITLAB_WEBHOOK_SECRET", "ANTHROPIC_API_KEY")
    assert optional == ("GITLAB_READ_TOKEN",)
    assert registry.child_secret_names(validate_defaults(builtin_defaults())) == (
        "GITLAB_API_TOKEN",
        "ANTHROPIC_API_KEY",
        "GITLAB_READ_TOKEN",
    )


@pytest.mark.parametrize(
    ("model", "required", "optional"),
    [
        ({"adapter": "bedrock", "model": "m", "verifier_model": "m", "connection": {"region": "eu-central-1"},
          "max_concurrency_per_review": 2}, (), ()),  # keyless: the pod's role
        ({"adapter": "openai_compatible", "model": "m", "verifier_model": "m",
          "connection": {"base_url_env": "VLLM_BASE_URL", "api_key_env": "VLLM_API_KEY",
                         "capabilities": {"tool_calling": True,
                                          "context_window_tokens": 32768}},
          "max_concurrency_per_review": 2}, (), ("VLLM_API_KEY",)),  # URL: no secret; the key is optional
    ],
)  # fmt: skip
def test_keyless_and_optional_model_keys(
    model: dict[str, Any], required: tuple[str, ...], optional: tuple[str, ...]
) -> None:
    data = changed(defaults_data(), ("model",), model)
    data["network"]["allowed_hosts"] = ["bedrock-runtime.eu-central-1.amazonaws.com", "vllm.internal"]
    names = registry.secret_names(validate_defaults(to_doc(data)))
    assert names == (
        ("GITLAB_API_TOKEN", "GITLAB_WEBHOOK_SECRET", *required),
        ("GITLAB_READ_TOKEN", *optional),
    )


def test_the_factory_builds_the_chosen_provider(tmp_path: Path) -> None:
    assert isinstance(registry.create(defaults().secrets, {}), EnvironmentSecretProvider)
    kube = registry.create(defaults(provider="kubernetes", kubernetes={"directory": "/run/s"}).secrets, {})
    assert isinstance(kube, KubernetesSecretProvider)
    vault = registry.create(defaults(provider="vault", vault=VAULT).secrets, {})
    assert isinstance(vault, VaultSecretProvider) and vault.kind == "vault"
    aws = registry.create(
        defaults(provider="aws", aws={"region": "eu-central-1", "secret_id": "ai-review/prod"}).secrets, {}
    )
    assert isinstance(aws, AwsSecretProvider)


@pytest.mark.skipif(sys.platform == "win32", reason="ca_file is a container (POSIX) path")
def test_vault_trusts_its_ca_file(tmp_path: Path) -> None:
    import datetime

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "test CA")])
    now = datetime.datetime.now(datetime.UTC)
    cert = (
        x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
        .serial_number(1).not_valid_before(now).not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )  # fmt: skip
    ca = tmp_path / "ca.pem"
    ca.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    seen: list[Any] = []

    def client(**kwargs: Any) -> Any:
        seen.append(kwargs)
        raise RuntimeError("only the arguments are checked")

    settings = defaults(provider="vault", vault={**VAULT, "ca_file": ca.as_posix()}).secrets
    provider = registry.create(settings, {}, client=client)
    with pytest.raises(RuntimeError):
        provider._client()  # type: ignore[attr-defined]
    assert isinstance(seen[0]["verify"], ssl.SSLContext)


class Scripted:
    """A provider that answers with a list of outcomes, one per call."""

    kind = "vault"

    def __init__(self, *outcomes: Any) -> None:
        self.outcomes = list(outcomes)
        self.calls = 0

    async def load(self, required: Any, optional: Any) -> dict[str, SecretValue]:
        self.calls += 1
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return dict(outcome)


UNREACHABLE = SecretsUnavailable("vault", [SecretProblem("provider", "is unreachable", transient=True)])
DENIED = SecretsUnavailable("vault", [SecretProblem("provider", "access denied")])
OK = {"GITLAB_API_TOKEN": SecretValue("t")}


async def test_a_briefly_unreachable_store_is_asked_again() -> None:
    waits: list[float] = []

    async def sleep(seconds: float) -> None:
        waits.append(seconds)

    provider = Scripted(UNREACHABLE, UNREACHABLE, OK)
    found = await registry.load_service_secrets(defaults(), {}, provider=provider, sleep=sleep)
    assert found == OK and provider.calls == 3 and waits == [3.0, 6.0]


async def test_a_store_still_unreachable_after_three_tries_stops_the_start() -> None:
    async def sleep(seconds: float) -> None:
        return None

    provider = Scripted(UNREACHABLE, UNREACHABLE, UNREACHABLE)
    with pytest.raises(SecretsUnavailable):
        await registry.load_service_secrets(defaults(), {}, provider=provider, sleep=sleep)
    assert provider.calls == 3


async def test_a_refusal_is_not_retried() -> None:
    provider = Scripted(DENIED)
    with pytest.raises(SecretsUnavailable) as caught:
        await registry.load_service_secrets(defaults(), {}, provider=provider)
    assert caught.value is DENIED and provider.calls == 1


async def test_one_source_only_a_secret_also_in_the_environment_is_refused() -> None:
    provider = Scripted(OK)
    environ = {"GITLAB_API_TOKEN": "left over", "GITLAB_URL": "https://gitlab.example"}
    with pytest.raises(SecretsUnavailable) as caught:
        await registry.load_service_secrets(defaults(), environ, provider=provider)
    assert [str(p) for p in caught.value.problems] == [
        "GITLAB_API_TOKEN is set in the environment too; remove it there"
    ]
    assert provider.calls == 0 and "left over" not in str(caught.value)


async def test_the_environment_provider_reads_the_environment() -> None:
    environ = {"GITLAB_API_TOKEN": "t", "GITLAB_WEBHOOK_SECRET": "w", "ANTHROPIC_API_KEY": "k"}
    found = await registry.load_service_secrets(defaults(), environ)
    assert {k: v.reveal() for k, v in found.items()} == environ
