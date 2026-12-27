"""The signing key (design §4.13, §4.7; plan T2): what the service hands out and later trusts again is signed.

One key, ``AI_REVIEW_SIGNING_KEY``, signs the discussion fingerprint of a brief, the attribution markers in
the bot's notes (user decision 2026-12-21, design §10 Q-19) and the tag that stands for a secret in a posted
finding (design §4.11). What keeps them apart is the purpose, which every signed text starts with: the client
gets a fingerprint signature in every brief, and without the purpose that signature could match the text of
an attribution marker.

The signed text is built so that two different inputs never give the same text: each item (the purpose, then
each part) is written as a type byte, its length as 8 bytes, and its bytes. So no part can run into the next,
a number is never its own digits as text, and no separator character can be forged. The signature is
HMAC-SHA256 as 64 lowercase hexadecimal characters; it is checked in constant time.
"""

import hashlib
import hmac
from enum import StrEnum

from ai_review.domain.secrets import SecretValue

MIN_KEY_CHARS = 32
_FORMAT = b"ai-review-signature/1"  # a new format gets a new name: an old signature never matches it


class Purpose(StrEnum):
    FINGERPRINT = "fingerprint"  # (MR, version, discussion fingerprint) in a brief (design §4.7)
    ATTRIBUTION = "attribution"  # (note kind, finding id, user id, version) in a bot note (design §4.13)
    SECRET = "secret"  # (file, evidence) of a secret the agent found: the tag standing for it (design §4.11)


def _item(kind: bytes, data: bytes) -> bytes:
    return kind + len(data).to_bytes(8, "big") + data


def _text(purpose: Purpose, parts: tuple[str | int, ...]) -> bytes:
    items = [_item(b"p", purpose.value.encode())]
    for part in parts:
        if isinstance(part, bool) or not isinstance(part, str | int):
            raise TypeError("a signed part is text or a whole number")
        items.append(_item(b"i", str(part).encode()) if isinstance(part, int) else _item(b"s", part.encode()))
    return _FORMAT + b"".join(items)


class Signer:
    """Signs and verifies with the installation's key; never shows the key."""

    __slots__ = ("_key",)

    def __init__(self, key: SecretValue) -> None:
        if len(key.reveal()) < MIN_KEY_CHARS:
            raise ValueError(f"the signing key must be at least {MIN_KEY_CHARS} characters")
        self._key = key.reveal().encode()

    def sign(self, purpose: Purpose, *parts: str | int) -> str:
        return hmac.new(self._key, _text(purpose, parts), hashlib.sha256).hexdigest()

    def verify(self, signature: str, purpose: Purpose, *parts: str | int) -> bool:
        """Whether ``signature`` is this key's signature of ``parts`` for ``purpose``, compared in constant
        time."""
        return hmac.compare_digest(self.sign(purpose, *parts).encode(), signature.encode())

    def __repr__(self) -> str:
        return "Signer(key='********')"
