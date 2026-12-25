"""Secrets in what a Tier 3 agent reports (tier-3 §4.7): which categories name a secret, and the well-known
credential shapes in a text.

The category of a finding is free text, and many agents and models write it. A category names a secret when
each of its words is a secret word or a word that qualifies one ("hardcoded password", "leaked-credentials",
"api-key"), and one of them is a secret word. A category about something done with secrets keeps its text:
"password-hashing", "token-validation".

The shapes are those of well-known credentials, each with a fixed prefix or header, so ordinary code does not
match them. Only the kind of a match is returned, never the value. Fixed in code (tier-3 §4.7 names them).
"""

import re

SECRET_WORDS = frozenset(
    {"secret", "secrets", "credential", "credentials", "password", "passwords", "passwd", "token", "tokens",
     "key", "keys", "apikey", "apikeys"}
)  # fmt: skip
QUALIFIERS = frozenset(
    {"hardcoded", "hard", "coded", "leaked", "leak", "exposed", "committed", "plaintext", "plain", "text",
     "embedded", "in", "code", "api", "private", "access", "auth", "cloud"}
)  # fmt: skip

SHAPES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("an Anthropic API key", re.compile(r"sk-ant-[A-Za-z0-9_-]{20,}")),
    ("an OpenAI API key", re.compile(r"\bsk-(?!ant-)(?:proj-|svcacct-|admin-)?[A-Za-z0-9_-]{20,}")),
    ("an AWS access key id", re.compile(r"\b(?:AKIA|ASIA|ABIA|ACCA)[0-9A-Z]{16}\b")),
    ("a Google API key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b")),
    ("a private key", re.compile(r"-----BEGIN (?:[A-Z]+ )?PRIVATE KEY-----")),
    (
        "a GitLab token",
        re.compile(r"\bgl(?:pat|dt|ptt|rt|cbt|oas|ft|imt|agent|wt|soat|ffct)-[0-9A-Za-z_-]{20,}"),
    ),
    ("a GitHub token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{36}\b")),
    ("a Slack token", re.compile(r"\bxox[abposr]-[0-9A-Za-z-]{10,}")),
)


def names_a_secret(category: str) -> bool:
    words = re.findall(r"[a-z0-9]+", category.casefold())
    return (
        bool(words)
        and all(w in SECRET_WORDS or w in QUALIFIERS for w in words)
        and any(w in SECRET_WORDS for w in words)
    )


def credential_kinds(text: str) -> list[str]:
    """The kinds of credential that ``text`` holds, each once, in a fixed order; never the values."""
    return [kind for kind, pattern in SHAPES if pattern.search(text)]
