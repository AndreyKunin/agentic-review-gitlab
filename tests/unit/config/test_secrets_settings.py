"""The ``secrets`` section of defaults.yaml (plan step 16 part B; design §8.8): exact, checked, for
operators only."""

from typing import Any

import pytest

from ai_review.adapters.config.loader import ConfigInvalid
from ai_review.adapters.config.schema import validate_defaults, validate_project
from tests.unit.config.helpers import complete_defaults, defaults_data, to_doc

VAULT = {
    "address": "https://vault.example.com:8200",
    "auth_method": "kubernetes",
    "auth_mount": "kubernetes",
    "role": "ai-review",
    "token_file": "/var/run/secrets/vault/token",
    "mount": "secret",
    "path": "ai-review",
}
AWS = {"region": "eu-central-1", "secret_id": "ai-review/production"}
VPCE = "vpce-1.secretsmanager.eu-central-1.vpce.amazonaws.com"


def _with(secrets: dict[str, Any], hosts: tuple[str, ...] = ()) -> dict[str, Any]:
    data = defaults_data()
    data["secrets"] = secrets
    data["network"]["allowed_hosts"] = [*data["network"]["allowed_hosts"], *hosts]
    return data


def _errors(data: dict[str, Any]) -> list[tuple[str, str]]:
    with pytest.raises(ConfigInvalid) as caught:
        validate_defaults(to_doc(data))
    return [(e.field, e.message) for e in caught.value.errors]


def test_the_built_in_defaults_read_the_environment() -> None:
    secrets = validate_defaults(complete_defaults()).secrets
    assert (secrets.provider, secrets.kubernetes, secrets.vault, secrets.aws) == (
        "environment",
        None,
        None,
        None,
    )


@pytest.mark.parametrize(
    ("secrets", "hosts"),
    [
        ({"provider": "kubernetes", "kubernetes": {"directory": "/var/run/secrets/ai-review"}}, ()),
        ({"provider": "vault", "vault": VAULT}, ("vault.example.com",)),
        ({"provider": "vault", "vault": {**VAULT, "auth_method": "jwt", "auth_mount": "jwt/k8s",
                                         "namespace": "team-a", "ca_file": "/etc/vault/ca.pem"}},
         ("vault.example.com",)),
        ({"provider": "aws", "aws": AWS}, ("secretsmanager.eu-central-1.amazonaws.com",)),
        ({"provider": "aws", "aws": {**AWS, "endpoint": "https://" + VPCE}},
         (VPCE,)),
    ],
)  # fmt: skip
def test_each_provider_is_accepted(secrets: dict[str, Any], hosts: tuple[str, ...]) -> None:
    assert validate_defaults(to_doc(_with(secrets, hosts))).secrets.provider == secrets["provider"]


@pytest.mark.parametrize(
    ("secrets", "field", "message"),
    [
        ({"provider": "keychain"}, "secrets.provider",
         "must be 'environment', 'kubernetes', 'vault' or 'aws'"),
        ({"provider": "vault"}, "secrets.vault", "is required when secrets.provider is vault"),
        ({"provider": "environment", "aws": AWS}, "secrets.aws",
         "must not be set: secrets.provider is environment"),
        ({"provider": "kubernetes", "kubernetes": {"directory": "secrets"}}, "secrets.kubernetes.directory",
         "must be an absolute path inside the container"),
        ({"provider": "kubernetes", "kubernetes": {"directory": "/run/../etc"}},
         "secrets.kubernetes.directory",
         "must be an absolute path inside the container"),
        ({"provider": "vault", "vault": {**VAULT, "path": "/ai-review"}}, "secrets.vault.path",
         "must be a path such as ai-review/production"),
        ({"provider": "vault", "vault": {**VAULT, "auth_method": "approle"}}, "secrets.vault.auth_method",
         "must be 'kubernetes' or 'jwt'"),
        ({"provider": "vault", "vault": {**VAULT, "address": "vault.example.com"}}, "secrets.vault.address",
         "must be an http(s):// URL"),
        ({"provider": "vault", "vault": {**VAULT, "token": "hvs.x"}}, "secrets.vault.token",
         "is not a known setting"),
        ({"provider": "aws", "aws": {**AWS, "region": "Frankfurt"}}, "secrets.aws.region",
         "must be an AWS region"),
        ({"provider": "aws", "aws": {"region": "eu-central-1"}}, "secrets.aws.secret_id", "is required"),
    ],
)  # fmt: skip
def test_each_mistake_names_its_setting(secrets: dict[str, Any], field: str, message: str) -> None:
    hosts = ("vault.example.com", "secretsmanager.eu-central-1.amazonaws.com")
    errors = _errors(_with(secrets, hosts))
    assert any(f == field and message in m for f, m in errors), errors


@pytest.mark.parametrize(
    ("secrets", "host"),
    [
        ({"provider": "vault", "vault": VAULT}, "vault.example.com"),
        ({"provider": "aws", "aws": AWS}, "secretsmanager.eu-central-1.amazonaws.com"),
    ],
)
def test_the_providers_host_must_be_an_allowed_host(secrets: dict[str, Any], host: str) -> None:
    assert ("network.allowed_hosts", f"must contain {host}, the secret provider's host") in _errors(
        _with(secrets)
    )


def test_a_section_is_required_in_a_complete_defaults_file() -> None:
    data = defaults_data()
    del data["secrets"]
    assert ("secrets", "is required") in _errors(data)


def test_a_project_cannot_choose_the_secrets() -> None:
    with pytest.raises(ConfigInvalid) as caught:
        validate_project(
            to_doc({"version": 1, "secrets": {"provider": "environment"}}, "ai-review-rules.yaml")
        )
    (error,) = caught.value.errors
    assert (error.field, error.message) == (
        "secrets",
        "may only be set in defaults.yaml by the operators, not in a project file",
    )
