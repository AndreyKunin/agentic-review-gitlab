"""Which categories name a secret, and the credential shapes found in a text (tier-3 §4.7)."""

import pytest

from ai_review.domain.credentials import credential_kinds, names_a_secret

# real-looking values, built here so that the repository's own scan finds none of them literally
SHAPES = {
    "a GitLab token": "glpat-" + "x9Y8z7W6v5U4t3S2r1Q0",
    "a GitHub token": "ghp_" + "5z74VfqWktkOfwLq" + "OaACYA7fpLWW9TmMmrzS",
    "an AWS access key id": "AKIA" + "Q2W3E4R5T6Y7U2I3",
    "an Anthropic API key": "sk-ant-api03-" + "wCmDX94aLlYCp8K8" + "56sS327FIGsl2a",
    "an OpenAI API key": "sk-proj-" + "EedTvKtoHZhvVTti" + "wZ71FtZWZqkj6e",
    "a Google API key": "AIza" + "Sy" + "06TLtG45crCJJVV4" + "JR2Xx8nAqUn1WHlSK",
    "a Slack token": "xoxb-" + "7302945816-" + "3KTbBqOh4Pk",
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
     "leaked-token-validation-secret", "hardcoded-password-policy",
     # F-bcd39e4e: a word next to "key" cancelled it, even after api or private, or with an exposure word
     "hardcoded-api-key-list", "leaked-api-key-list", "hardcoded-api-key-map", "api-key-cache",
     "private-key-index", "leaked-primary-key", "password-in-reset-script"],
)  # fmt: skip
def test_a_category_that_names_a_secret(category: str) -> None:
    assert names_a_secret(category)


@pytest.mark.parametrize(
    "category",
    ["security", "correctness", "password-hashing", "token-validation", "api-compatibility",
     "key-rotation-logic", "SEC-3", "", "foreign-keys", "primary-key", "connection-pooling",
     "password-policy", "token-refresh", "password-reset", "token-expiry", "dictionary-keys", "sort-key",
     "missing-key", "cache key", "unique-keys",
     # the review of the Tier 3 MR, 2026-12-25: a model's tokens are no secret
     "token-budget", "llm-token-usage", "max-tokens", "output-tokens", "prompt-token-limit", "token-count",
     "context-window-tokens", "token-cost"],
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
    value = (
        "github_pat_"
        + "11"
        + "HVy1ttNFVgzkjXfThSit"
        + "_"
        + "YGeJpVXDh4KdPvvvYuWzMm0IYK4bpNDy"
        + "uHwTA3oyX1YSAnNKO3D0HwQglyi"
    )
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
     "postgres://app:$DB_PASSWORD@db/orders", "mysql://app:%s@db/orders", "mysql://app:%(password)s@db/orders",
     # the review of the Tier 3 MR, 2026-12-25: whole placeholders that were taken for passwords
     "postgres://app:$password@db/orders", "postgres://app:$(DB_PASSWORD)@db/orders",
     'fmt.Sprintf("postgres://%s:%v@%s/orders", user, pass, host)', "postgres://app:${{ secrets.DB }}@db/x"],
)  # fmt: skip
def test_a_url_whose_password_is_a_placeholder_or_absent_is_not(url: str) -> None:
    assert credential_kinds(url) == []


@pytest.mark.parametrize(
    "text",
    ['aws_key = "' + "AKIA" + "IOSFODNN7" + "EXAMPLE" + '"',  # AWS's documented example key id
     'token = "' + "glpat-" + "ABCDEFGHIJKLMNOPQRST" + '"',  # a run of sequential characters
     'TOKEN = "' + "ghp_" + "x" * 36 + '"',  # one character repeated
     'key = "' + "sk-proj-" + "FAKEFAKEFAKE" + "1234abcd9876" + '"',  # says FAKE
     'url = "postgres://app:' + "changeme" + '@db/orders"',
     'DEMO_KEY = "' + "AIza" + "Sy" + "Qk2Lp9Vt7Wd3Nb8Hc4Xf6Rj1Gm5Zs0Ty2" + '"  # a fake key for the demo'],
)  # fmt: skip
def test_an_obvious_placeholder_of_a_credential_shape_is_no_credential(text: str) -> None:
    """The review of the Tier 3 MR, 2026-12-25: an example value in a test, quoted in a finding, refused the
    whole review and the agent was told to report it as a leaked secret. Tier 2's placeholder rule
    (``domain/placeholders.py``) decides, as for Secret Detection's matches."""
    assert credential_kinds(text) == []
