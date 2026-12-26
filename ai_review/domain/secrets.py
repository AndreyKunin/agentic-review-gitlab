"""Secrets (design §3.7): values that do not show themselves, and redaction of secrets found in the code."""

import hmac
import re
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


# RFC 7468's armor: a BEGIN line names the END line that closes its block (user decision 2026-12-26: the
# extent of a key reported by its BEGIN line comes from this format, never from words)
ARMOR = re.compile(r"-----BEGIN ([^\r\n-]+)-----")


def armored(value: str, text: str, line: int | None) -> str:
    """``value`` extended to the end of its armored block in ``text`` when it opens one without closing it
    (Secret Detection reports a private key by its BEGIN line): from its occurrence nearest ``line`` to the
    END line its BEGIN line names, or to the end of the text if there is none. Else ``value`` itself."""
    begin = ARMOR.search(value)
    if begin is None:
        return value
    end_line = f"-----END {begin.group(1)}-----"
    if end_line in value[begin.end() :]:
        return value
    starts = [m.start() for m in re.finditer(re.escape(value), text)]
    if not starts:
        return value
    near = sum(len(row) for row in text.splitlines(keepends=True)[: max((line or 1) - 1, 0)])
    start = min(starts, key=lambda at: abs(at - near))
    end = text.find(end_line, start + len(value))
    return text[start : len(text) if end < 0 else end + len(end_line)]


class Redactor:
    """Replaces every occurrence of the found secrets with ``[REDACTED: <rule>]`` (design §3.7).

    Applied to everything sent to the model — diffs, tool results, earlier findings. Longer values are
    replaced first, so a secret that contains another is replaced whole. A value of several lines (a
    private key) is replaced line by line: a diff or numbered code puts a prefix on each of its lines and
    never holds it whole, and the text keeps its lines.
    """

    def __init__(self, secrets: Iterable[FoundSecret] = ()) -> None:
        pairs = {
            (part, s.rule)
            for s in secrets
            for part in _parts(s.value.reveal())
            if len(part) >= MIN_SECRET_CHARS
        }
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


def _parts(value: str) -> list[str]:
    """A one-line value whole; each line of a longer one, without the spaces around it."""
    lines = value.splitlines()
    return [value] if len(lines) <= 1 else [line.strip() for line in lines]
