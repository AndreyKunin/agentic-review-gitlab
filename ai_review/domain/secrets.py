"""Secrets (design §3.7): values that do not show themselves, and redaction of secrets found in the code."""

import hmac
from collections.abc import Iterable
from dataclasses import dataclass


class SecretValue:
    """A secret that does not show itself: str(), repr() and f-strings print asterisks."""

    __slots__ = ("_value",)

    def __init__(self, value: str) -> None:
        self._value = value

    def reveal(self) -> str:
        """The actual value — only at the point of use (an HTTP header, a client)."""
        return self._value

    def matches(self, candidate: str) -> bool:
        """Constant-time comparison, e.g. for a webhook secret."""
        return hmac.compare_digest(self._value.encode(), candidate.encode())

    def __repr__(self) -> str:
        return "SecretValue('********')"

    def __str__(self) -> str:
        return "********"

    def __format__(self, spec: str) -> str:
        return "********"

    def __reduce__(self) -> tuple[object, ...]:
        raise TypeError("secrets are not pickled")


MIN_SECRET_CHARS = 6  # shorter "secrets" are not replaced: they would break ordinary text


@dataclass(frozen=True)
class FoundSecret:
    """A secret GitLab Secret Detection found: where, which rule — and, in memory only, the value."""

    rule: str
    file: str
    line: int | None
    commit: str | None
    value: SecretValue


class Redactor:
    """Replaces every occurrence of the found secrets with ``[REDACTED: <rule>]`` (design §3.7).

    Applied to everything sent to the model — diffs, tool results, earlier findings. Longer values are
    replaced first, so a secret that contains another is replaced whole.
    """

    def __init__(self, secrets: Iterable[FoundSecret] = ()) -> None:
        pairs = {(s.value.reveal(), s.rule) for s in secrets if len(s.value.reveal()) >= MIN_SECRET_CHARS}
        self._pairs = sorted(pairs, key=lambda pair: (-len(pair[0]), pair[0]))

    def __bool__(self) -> bool:
        return bool(self._pairs)

    def __call__(self, text: str) -> str:
        for value, rule in self._pairs:
            if value in text:
                text = text.replace(value, f"[REDACTED: {rule}]")
        return text

    def __repr__(self) -> str:
        return f"Redactor({len(self._pairs)} secrets)"
