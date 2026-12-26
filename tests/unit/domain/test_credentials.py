"""Which categories name a secret, and the credential shapes found in a text (tier-3 §4.7)."""

import pytest

from ai_review.domain.credentials import credential_kinds, names_a_secret

# real-looking values, built here so that the repository's own scan finds none of them literally
SHAPES = {
    "a GitLab token": "glpat-" + "x9Y8z7W6v5U4t3S2r1Q0",
    "a GitHub token": "ghp_" + "A1b2C3d4E5" * 3 + "F6g7H8",
    "an AWS access key id": "AKIA" + "Q2W3E4R5T6Y7U2I3",
    "an Anthropic API key": "sk-ant-api03-" + "Q7x" * 12,
    "an OpenAI API key": "sk-proj-" + "Zr4" * 10,
    "a Google API key": "AIza" + "Sy" + "B" * 33,
    "a Slack token": "xoxb-" + "1234567890-abcdefghijk",
    "a private key": "-----BEGIN " + "EC PRIVATE KEY-----",
}


@pytest.mark.parametrize(
    "category",
    ["secret", "Secrets", "hardcoded-secret", "Hardcoded password", "leaked_credentials", "api-key",
     "private key", "committed token", "plaintext-password",
     # the review of the Tier 3 MR, 2026-12-25: one unknown word let these through
     "connection-string", "database-password", "db-credentials", "secret-exposure", "secret-leakage",
     "security/secret", "dsn", "signing-key", "AWS access key",
     # F-833bf5c8: "key" only after a known word let these through
     "hardcoded-key", "leaked-key", "exposed-key", "committed key", "cloud-key", "auth-key", "license-key",
     "service-account-key", "jwt-key", "connection-strings",
     # F-69317355: an activity word anywhere switched masking off
     "refresh-token", "leaked-refresh-token", "password-reset-token", "password-hash", "hashed-password",
     "leaked-token-validation-secret", "hardcoded-password-policy"],
)  # fmt: skip
def test_a_category_that_names_a_secret(category: str) -> None:
    assert names_a_secret(category)


@pytest.mark.parametrize(
    "category",
    ["security", "correctness", "password-hashing", "token-validation", "api-compatibility",
     "key-rotation-logic", "SEC-3", "", "foreign-keys", "primary-key", "connection-pooling",
     "password-policy", "token-refresh", "password-reset", "token-expiry", "dictionary-keys", "sort-key",
     "missing-key", "cache key", "unique-keys"],
)  # fmt: skip
def test_a_category_about_something_else_does_not(category: str) -> None:
    """A finding about how passwords are hashed or tokens checked keeps its text."""
    assert not names_a_secret(category)


@pytest.mark.parametrize(("kind", "value"), SHAPES.items())
def test_each_credential_shape_is_found_by_its_kind(kind: str, value: str) -> None:
    assert credential_kinds(f'config = "{value}"') == [kind]


def test_ordinary_code_holds_no_credential() -> None:
    assert credential_kinds('password = request.form["password"]\ntoken = os.environ["GITLAB_TOKEN"]') == []


def test_a_github_fine_grained_token_is_found() -> None:
    """GitHub's fine-grained personal access tokens: github_pat_, 22 characters, _, 59 characters (the
    review of the Tier 3 MR, 2026-12-25: only ghp_, gho_, ghu_, ghs_ and ghr_ were found)."""
    value = "github_pat_" + "11ABCDEFG0" * 2 + "ab" + "_" + "Zq3" * 19 + "Zq"
    assert credential_kinds(f'GITHUB_TOKEN = "{value}"') == ["a GitHub token"]


@pytest.mark.parametrize(
    "url",
    ["postgres://app:" + "Zr4q9-real" + "@db.internal:5432/orders",
     "redis://:" + "s3cr3tvalue" + "@cache:6379", "https://deploy:" + "x9Y8z7W6" + "@registry.example.com",
     # the review of the Tier 3 MR: only the first character was looked at
     "postgres://app:" + "%23Zr4q9real" + "@db/orders", "postgres://app:" + "$3cr3t!x" + "@db/orders",
     "postgres://app:" + "*Zr4q9real" + "@db/orders", "postgres://app:" + "<Zr4q9" + "@db/orders"],
)  # fmt: skip
def test_a_url_with_a_password_is_found(url: str) -> None:
    assert credential_kinds(f'DATABASE_URL = "{url}"') == ["a URL with a password"]


@pytest.mark.parametrize(
    "url",
    ["postgres://app:${DB_PASSWORD}@db:5432/orders", "postgres://app:<password>@db/orders",
     "postgres://app:{{ password }}@db/orders", "postgres://app:****@db/orders", "https://user@example.com/x",
     "postgres://app:$DB_PASSWORD@db/orders", "mysql://app:%s@db/orders", "mysql://app:%(password)s@db/orders"],
)  # fmt: skip
def test_a_url_whose_password_is_a_placeholder_or_absent_is_not(url: str) -> None:
    assert credential_kinds(url) == []
