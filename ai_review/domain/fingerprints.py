"""Finding fingerprints (design §5.6): a problem keeps its id when lines move or whitespace changes.

The id is ``F-`` + the first 8 hex characters of SHA-256 over the file path, the key (``rule_id``, or the
category when there is none) and the evidence with all whitespace removed, joined by NUL characters.
Threads are recognised by this id across reviews (design §3.6): changing the algorithm orphans every
existing thread.
"""

import hashlib
import re
from typing import NewType

from ai_review.domain.scope import is_clean_repository_path

FindingId = NewType("FindingId", str)

FINGERPRINT_HEX_LENGTH = 8
MAX_EVIDENCE_CHARS = 2000

_ID_PATTERN = re.compile(rf"F-[0-9a-f]{{{FINGERPRINT_HEX_LENGTH}}}")


def parse_finding_id(text: str) -> FindingId:
    """Return ``text`` as a FindingId, or raise ValueError if it is not one."""
    if not _ID_PATTERN.fullmatch(text):
        raise ValueError(f"not a finding id: {text!r}")
    return FindingId(text)


def normalise_evidence(evidence: str) -> str:
    """Evidence with all whitespace removed, so re-indenting or re-spacing code keeps the id."""
    return "".join(evidence.split())


def normalise_key(key: str) -> str:
    return key.strip().lower()


def check_evidence(evidence: str) -> None:
    if len(evidence) > MAX_EVIDENCE_CHARS:
        raise ValueError(f"evidence is longer than {MAX_EVIDENCE_CHARS} characters")
    if not normalise_evidence(evidence):
        raise ValueError("evidence must contain more than whitespace")


def fingerprint(file: str, key: str, evidence: str) -> FindingId:
    """The finding id for a problem in ``file``, of kind ``key``, shown by ``evidence``."""
    if not is_clean_repository_path(file):
        raise ValueError(f"file path {file!r} is not a clean repository path")
    if not normalise_key(key):
        raise ValueError("key must not be empty")
    check_evidence(evidence)
    data = "\x00".join((file, normalise_key(key), normalise_evidence(evidence))).encode("utf-8")
    return FindingId("F-" + hashlib.sha256(data).hexdigest()[:FINGERPRINT_HEX_LENGTH])
