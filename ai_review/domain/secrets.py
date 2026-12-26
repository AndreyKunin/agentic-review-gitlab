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
# extent of a key reported by its BEGIN line comes from this format, never from words). Between them only
# header fields (RFC 1421, RFC 4880: before the body), blank lines and base64 lines; a row of code ends it
# (F-28009368: the rest of a file was taken, and its common lines were hidden in every file)
ARMOR = re.compile(r"-----BEGIN ([^\r\n-]+)-----")
ROW_BREAK = re.compile(r"\r?\n|\\r\\n|\\n")  # a line break, also one escaped in a string literal
HEADER_FIELD = re.compile(r"[A-Za-z][A-Za-z0-9-]*: .*")
BASE64_ROW = re.compile(r"[A-Za-z0-9+/]+={0,2}")
BODY_ROW_CHARS = 16  # a shorter base64 row (a word of code) is the body's only as its last row, before END


def opens_block(value: str) -> bool:
    """``value`` holds a BEGIN line whose END line it lacks."""
    begin = ARMOR.search(value)
    return begin is not None and f"-----END {begin.group(1)}-----" not in value[begin.end() :]


def _rows(text: str, at: int) -> list[tuple[str, int]]:
    """The rows of ``text`` from ``at``, without the spaces and string quotes around them, with where each
    ends."""
    rows = []
    while True:
        found = ROW_BREAK.search(text, at)
        stop = found.start() if found else len(text)
        rows.append((text[at:stop].strip().strip("\"'").strip(), stop))
        if found is None:
            return rows
        at = found.end()


def armored(value: str, text: str, line: int | None) -> str:
    """``value`` extended over the rest of its armored block in ``text`` when it opens one without closing it
    (Secret Detection reports a private key by its BEGIN line): from its occurrence nearest ``line``, over
    the rows the format allows, to the END line its BEGIN line names, else to its last base64 row. Else
    ``value`` itself: a BEGIN line in code (a check for one, a list of markers) opens no block."""
    begin = ARMOR.search(value)
    if begin is None or not opens_block(value):
        return value
    end_line = f"-----END {begin.group(1)}-----"
    starts = [m.start() for m in re.finditer(re.escape(value), text)]
    if not starts:
        return value
    near = sum(len(row) for row in text.splitlines(keepends=True)[: max((line or 1) - 1, 0)])
    start = min(starts, key=lambda at: abs(at - near))
    rows = _rows(text, start + len(value))
    if rows[0][0]:  # more on the BEGIN line: code around it
        return value
    last, body = None, False
    for index, (row, stop) in enumerate(rows[1:], 1):
        if row.startswith(end_line):  # up to the END line, not what follows it on its row
            return text[start : text.rfind(end_line, start, stop) + len(end_line)]
        following = rows[index + 1][0] if index + 1 < len(rows) else ""
        if not row or (HEADER_FIELD.fullmatch(row) and not body):
            continue
        if BASE64_ROW.fullmatch(row) and (len(row) >= BODY_ROW_CHARS or following.startswith(end_line)):
            last, body = stop, True
            continue
        break
    return value if last is None else text[start:last].rstrip("\"' \t")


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
