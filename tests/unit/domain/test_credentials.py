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
     "private key", "committed token", "plaintext-password"],
)  # fmt: skip
def test_a_category_that_names_a_secret(category: str) -> None:
    assert names_a_secret(category)


@pytest.mark.parametrize(
    "category",
    ["security", "correctness", "password-hashing", "token-validation", "api-compatibility",
     "key-rotation-logic", "SEC-3", ""],
)  # fmt: skip
def test_a_category_about_something_else_does_not(category: str) -> None:
    """A finding about how passwords are hashed or tokens checked keeps its text."""
    assert not names_a_secret(category)


@pytest.mark.parametrize(("kind", "value"), SHAPES.items())
def test_each_credential_shape_is_found_by_its_kind(kind: str, value: str) -> None:
    assert credential_kinds(f'config = "{value}"') == [kind]


def test_ordinary_code_holds_no_credential() -> None:
    assert credential_kinds('password = request.form["password"]\ntoken = os.environ["GITLAB_TOKEN"]') == []
