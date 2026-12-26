"""Secrets in what a Tier 3 agent reports (tier-3 §4.7): which categories name a secret, and the well-known
credential shapes in a text.

The category of a finding is free text, and many agents and models write it. The rule fails towards masking:
masking one finding too many costs its text, and one too few posts the value. A category names a secret when
it holds a secret word ("database-password", "secret-exposure", "db-credentials", "refresh-token"),
"connection string(s)" or "dsn", or "key(s)" without a word next to it that makes it a data structure's
("hardcoded-key" and "license-key" name a secret; "foreign-keys", "primary-key" and "cache key" do not). "key"
after a word that makes it a secret's ("api-key-list", "private-key-index") is one whatever follows. It does
not when a word for something done with secrets directly follows the last secret word ("password-hashing",
"token-validation", "token-refresh", "key-rotation-logic"; but "password-in-reset-script" does). A category
that says that a secret got out ("leaked", "hardcoded", "committed"...) and holds a secret word or "key"
always masks ("leaked-primary-key"). "token" next to a word of a model's or a parser's tokens
("token-budget", "max-tokens") is no secret word.

The shapes are those of well-known credentials, each with a fixed prefix or header, and a URL with a user name
and a password, so ordinary code does not match them. Only the kind of a match is returned, never the value.
Fixed in code (tier-3 §4.7 names them). Revised 2026-12-25 (the review of the Tier 3 MR): every word of a
category had to be on a list, so one unknown word ("connection-string") let a secret through; then "key"
counted only after a known word, and an activity word anywhere ("refresh-token") switched masking off; then a
word next to "key" cancelled it even after "api" or with "leaked" ("hardcoded-api-key-list").
"""

import re

from ai_review.domain.placeholders import placeholder_reason

SECRET_WORDS = frozenset(
    {"secret", "secrets", "credential", "credentials", "creds", "password", "passwords", "passwd",
     "passphrase", "token", "tokens", "apikey", "apikeys", "dsn", "connectionstring", "connectionstrings"}
)  # fmt: skip
# "key" is a secret's after one of KEY_MAKERS, else unless a word next to it is one of DATA_KEYS
KEY_WORDS = frozenset({"key", "keys"})
KEY_MAKERS = frozenset(
    {"api", "private", "access", "secret", "signing", "encryption", "ssh", "aws", "account", "master",
     "client"}
)  # fmt: skip
DATA_KEYS = frozenset(
    {"foreign", "primary", "unique", "composite", "compound", "partition", "sort", "cache", "dictionary",
     "dict", "map", "lookup", "index", "idempotency", "natural", "surrogate", "candidate", "shard", "routing",
     "duplicate", "missing", "translation", "i18n", "react", "list", "sorting", "order", "ordering"}
)  # fmt: skip
# "token" is a model's or a parser's, not a secret, when a word next to it is one of MODEL_TOKENS
TOKEN_WORDS = frozenset({"token", "tokens"})
MODEL_TOKENS = frozenset(
    {"budget", "budgets", "count", "counts", "counting", "limit", "limits", "usage", "cost", "costs",
     "window", "context", "max", "input", "output", "prompt", "completion", "quota", "estimate", "estimation",
     "llm",
     "accounting", "consumption", "parser", "lexer", "stream", "streaming"}
)  # fmt: skip
ACTIVITIES = frozenset(
    {"hashing", "validation", "validate", "verification", "verify", "rotation", "rotate", "expiry",
     "expiration", "refresh", "reset", "strength", "complexity", "policy", "generation", "entropy",
     "comparison", "length"}
)  # fmt: skip
EXPOSURES = frozenset(
    {"leak", "leaked", "leaks", "leakage", "exposed", "exposure", "hardcoded", "hard", "committed",
     "plaintext", "plain", "embedded", "unmasked", "unencrypted"}
)  # fmt: skip

# a whole placeholder up to the "@": ${VAR}, $VAR or $var, $(VAR), <password>, {{ password }}, ****, and
# format verbs: %s, %v, %(password)s. A "$" followed by anything else ("$3cr3t!x") is a password.
_PLACEHOLDER = (
    r"(?!(?:\$\{[^}@]*\}|\$[A-Za-z_][A-Za-z0-9_]*|\$\([^)@]*\)|<[^>@]*>|\{[^@]*\}|\*+|%[a-z]|%\([a-z_]+\)s)@)"
)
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
        re.compile(rf"\b[a-z][a-z0-9+.-]*://[^\s:/@]*:{_PLACEHOLDER}(?P<value>[^\s/@]+)@[^\s/@]+"),
    ),
)


def names_a_secret(category: str) -> bool:
    words = re.findall(r"[a-z0-9]+", category.casefold())
    if any(w in EXPOSURES for w in words) and any(w in SECRET_WORDS or w in KEY_WORDS for w in words):
        return True
    secret_at = [n for n in range(len(words)) if _is_secret_word(words, n)]
    if not secret_at:
        return False
    after = secret_at[-1] + 1
    return after == len(words) or words[after] not in ACTIVITIES


def _is_secret_word(words: list[str], n: int) -> bool:
    word, before, after = words[n], words[n - 1] if n else "", words[n + 1] if n + 1 < len(words) else ""
    if word in KEY_WORDS:
        return before in KEY_MAKERS or (before not in DATA_KEYS and after not in DATA_KEYS)
    if word in TOKEN_WORDS:
        return before not in MODEL_TOKENS and after not in MODEL_TOKENS
    return word in SECRET_WORDS or (before == "connection" and word in ("string", "strings"))


def credential_kinds(text: str) -> list[str]:
    """The kinds of credential that ``text`` holds, each once, in a fixed order; never the values. A match
    that looks like test data by Tier 2's rule for Secret Detection's matches (``placeholder_reason``:
    EXAMPLE, FAKE, a run or a repeat, "a fake key" on its line) is none (the review of the Tier 3 MR,
    2026-12-25: an example value quoted in a finding refused the whole review)."""
    return [kind for kind, pattern in SHAPES if any(_real(match, text) for match in pattern.finditer(text))]


def _real(match: re.Match[str], text: str) -> bool:
    value = match.groupdict().get("value") or match.group(0)
    start, end = text.rfind("\n", 0, match.start()) + 1, text.find("\n", match.end())
    return placeholder_reason(value, text[start : end if end >= 0 else len(text)]) is None
