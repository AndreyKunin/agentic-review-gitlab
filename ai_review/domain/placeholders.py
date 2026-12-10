"""Secret-detection matches that look like placeholders, not real secrets — decided by code, no model call.

GitLab Secret Detection matches the *shape* of a key, so test data — AWS's documented example key id, which
ends in ``EXAMPLE``, or a GitLab token whose body is the alphabet — is reported like a leaked key. (No whole
key shape is written here: this file ships in the reviewer image, whose scan reports any.) A match counts as a
placeholder when:

- the value contains a word that marks test data (``EXAMPLE``, ``FAKE``, ``DUMMY``, ``TEST`` …);
- the value has a run of at least ``RUN`` sequential characters (``ABCDEF``, ``123456``), one character
  repeated ``RUN`` times (``XXXXXX``), or a short pattern repeated three times in a row
  (``SECRETSECRETSECRET``) — a generated key almost never has one;
- the line it is on says so outside the value (``# a fake token``, ``placeholder``, ``not a real key``).

A placeholder gets no thread and never blocks; the summary note still names it with the reason, so a real key
hidden behind such a word stays visible to people.
"""

import itertools
import re

RUN = 6  # sequential or repeated characters that a generated key does not have
VALUE_WORDS = ("example", "fake", "dummy", "placeholder", "sample", "redacted", "changeme", "test", "xxxx")
_LINE_WORDS = re.compile(r"\b(fake|dummy|placeholder|not a real|not real)\b", re.IGNORECASE)
_REPEATED = re.compile(r"(.{3,10}?)\1\1")


def _sequential_run(text: str) -> bool:
    run = 1
    for before, after in itertools.pairwise(text):
        same_kind = (before.isdigit() and after.isdigit()) or (before.isalpha() and after.isalpha())
        if same_kind and ord(after) == ord(before) + 1:
            run += 1
            if run >= RUN:
                return True
        else:
            run = 1
    return False


def _repeated_character(text: str) -> bool:
    return re.search(rf"(.)\1{{{RUN - 1}}}", text) is not None


def placeholder_reason(value: str, line: str = "") -> str | None:
    """Why ``value`` (found on ``line``) looks like a placeholder, in a few words; None when it may be real.
    The reason never quotes the value."""
    if not value.strip():
        return None
    lowered = value.lower()
    for word in VALUE_WORDS:
        if word in lowered:
            return f"the value contains {word.upper()!r}"
    if _sequential_run(value):
        return "the value is a run of sequential characters"
    if _repeated_character(value) or _REPEATED.search(value):
        return "the value repeats a pattern"
    rest = line.replace(value, " ")
    if match := _LINE_WORDS.search(rest):
        return f"its line says {match.group(1).lower()!r}"
    return None
