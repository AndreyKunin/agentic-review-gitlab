"""Secrets in what a Tier 3 agent reports (tier-3 §4.7): which categories name a secret, and the well-known
credential shapes in a text.

The category of a finding is free text, and many agents and models write it. The rule fails towards masking:
masking one finding too many costs its text, and one too few posts the value. A category names a secret when
it holds a secret word ("database-password", "secret-exposure", "db-credentials"), "connection string" or
"dsn", or "key" next to a word that makes it a secret's ("api-key", "private key", "signing-key"); but not
when it also holds a word for something done with secrets ("password-hashing", "token-validation",
"key-rotation-logic"). "key" alone is not a secret word: "foreign-keys" and "primary-key" keep their text.

The shapes are those of well-known credentials, each with a fixed prefix or header, and a URL with a user name
and a password, so ordinary code does not match them. Only the kind of a match is returned, never the value.
Fixed in code (tier-3 §4.7 names them). Revised 2026-12-25 (the review of the Tier 3 MR): every word of a
category had to be on a list, so one unknown word ("connection-string") let a secret through.
"""

import itertools
import re

SECRET_WORDS = frozenset(
    {"secret", "secrets", "credential", "credentials", "creds", "password", "passwords", "passwd",
     "passphrase", "token", "tokens", "apikey", "apikeys", "dsn", "connectionstring"}
)  # fmt: skip
KEY_WORDS = frozenset({"key", "keys"})  # a secret's only after one of KEY_MAKERS
KEY_MAKERS = frozenset({"api", "private", "access", "secret", "signing", "encryption", "ssh", "aws"})
ACTIVITIES = frozenset(
    {"hashing", "hash", "hashed", "validation", "validate", "verification", "verify", "rotation", "rotate",
     "expiry", "expiration", "refresh", "reset", "strength", "complexity", "policy", "generation", "entropy",
     "comparison", "length"}
)  # fmt: skip

_PLACEHOLDER = r"(?![$<{*%])"  # ${VAR}, $VAR, <password>, {{ password }}, ****, %s are no password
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
    # classic (ghp_, gho_, ghu_, ghs_, ghr_) and fine-grained personal access tokens (github_pat_)
    ("a GitHub token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{36}\b|\bgithub_pat_[A-Za-z0-9_]{36,}")),
    ("a Slack token", re.compile(r"\bxox[abposr]-[0-9A-Za-z-]{10,}")),
    # scheme://user:password@host, the user name may be empty (redis://:password@host)
    (
        "a URL with a password",
        re.compile(rf"\b[a-z][a-z0-9+.-]*://[^\s:/@]*:{_PLACEHOLDER}[^\s/@]+@[^\s/@]+"),
    ),
)


def names_a_secret(category: str) -> bool:
    words = re.findall(r"[a-z0-9]+", category.casefold())
    if any(w in ACTIVITIES for w in words):
        return False
    pairs = set(itertools.pairwise(words))
    return (
        any(w in SECRET_WORDS for w in words)
        or ("connection", "string") in pairs
        or any(maker in KEY_MAKERS and key in KEY_WORDS for maker, key in pairs)
    )


def credential_kinds(text: str) -> list[str]:
    """The kinds of credential that ``text`` holds, each once, in a fixed order; never the values."""
    return [kind for kind, pattern in SHAPES if pattern.search(text)]
