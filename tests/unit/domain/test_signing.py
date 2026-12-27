"""U-T3-SIG: the signing key (design §4.13, §4.7; plan T2). One key, ``AI_REVIEW_SIGNING_KEY``, signs what the
service hands out and later trusts again; every signed text starts with its purpose, so a signature made for
one purpose is never accepted for the other."""

import hmac

import pytest
from hypothesis import given
from hypothesis import strategies as st

from ai_review.domain.secrets import SecretValue
from ai_review.domain.signing import Purpose, Signer

KEY = SecretValue("k" * 32)
OTHER_KEY = SecretValue("o" * 32)
FINGERPRINT_PARTS: tuple[str | int, ...] = (4211, 17, 3, "9f" * 32)  # project, MR, version, D

parts = st.lists(
    st.one_of(st.text(max_size=20), st.integers(min_value=-(2**63), max_value=2**63)), max_size=6
)


# ── U-T3-SIG-01: sign and verify ─────────────────────────────────────────────


def test_a_signature_verifies_for_the_same_purpose_and_parts() -> None:
    signer = Signer(KEY)
    signature = signer.sign(Purpose.FINGERPRINT, *FINGERPRINT_PARTS)
    assert signer.verify(signature, Purpose.FINGERPRINT, *FINGERPRINT_PARTS)


def test_a_signature_is_64_hexadecimal_characters_and_always_the_same() -> None:
    first = Signer(KEY).sign(Purpose.ATTRIBUTION, "thread", "F-1295bbfd", 42, 7)
    assert first == Signer(KEY).sign(Purpose.ATTRIBUTION, "thread", "F-1295bbfd", 42, 7)
    assert len(first) == 64 and all(c in "0123456789abcdef" for c in first)


# ── U-T3-SIG-02: purpose separation ──────────────────────────────────────────


@given(parts)
def test_a_signature_for_one_purpose_never_verifies_for_the_other(values: list[str | int]) -> None:
    signer = Signer(KEY)
    assert not signer.verify(signer.sign(Purpose.FINGERPRINT, *values), Purpose.ATTRIBUTION, *values)
    assert not signer.verify(signer.sign(Purpose.ATTRIBUTION, *values), Purpose.FINGERPRINT, *values)


# ── U-T3-SIG-03: one text for one input ──────────────────────────────────────


@given(parts, parts)
def test_different_parts_give_different_signatures(first: list[str | int], second: list[str | int]) -> None:
    signer = Signer(KEY)
    assert (signer.sign(Purpose.FINGERPRINT, *first) == signer.sign(Purpose.FINGERPRINT, *second)) == (
        [(type(v), v) for v in first] == [(type(v), v) for v in second]
    )


@pytest.mark.parametrize(
    ("first", "second"),
    [
        (("ab", "c"), ("a", "bc")),  # where one part ends and the next begins
        (("a", ""), ("a",)),  # an empty part is still a part
        ((1,), ("1",)),  # a number is not its text
        (("a\x00b",), ("a", "b")),  # no separator character can be forged
    ],
)
def test_parts_that_could_run_together_give_different_signatures(
    first: tuple[str | int, ...], second: tuple[str | int, ...]
) -> None:
    signer = Signer(KEY)
    assert signer.sign(Purpose.ATTRIBUTION, *first) != signer.sign(Purpose.ATTRIBUTION, *second)


# ── U-T3-SIG-04 and 05: tampering and another key ────────────────────────────


@pytest.mark.parametrize("index", range(len(FINGERPRINT_PARTS)))
def test_any_changed_part_fails(index: int) -> None:
    signer = Signer(KEY)
    signature = signer.sign(Purpose.FINGERPRINT, *FINGERPRINT_PARTS)
    changed = list(FINGERPRINT_PARTS)
    changed[index] = f"{changed[index]}x" if isinstance(changed[index], str) else int(changed[index]) + 1
    assert not signer.verify(signature, Purpose.FINGERPRINT, *changed)


@pytest.mark.parametrize("signature", ["", "0" * 64, "zz", "A" * 64])
def test_a_changed_or_malformed_signature_fails(signature: str) -> None:
    assert not Signer(KEY).verify(signature, Purpose.FINGERPRINT, *FINGERPRINT_PARTS)


def test_an_upper_case_signature_is_not_the_same_signature() -> None:
    signer = Signer(KEY)
    signature = signer.sign(Purpose.FINGERPRINT, *FINGERPRINT_PARTS)
    assert not signer.verify(signature.upper(), Purpose.FINGERPRINT, *FINGERPRINT_PARTS)


def test_a_signature_made_with_another_key_fails() -> None:
    signature = Signer(OTHER_KEY).sign(Purpose.FINGERPRINT, *FINGERPRINT_PARTS)
    assert not Signer(KEY).verify(signature, Purpose.FINGERPRINT, *FINGERPRINT_PARTS)


def test_a_short_key_is_refused_without_showing_it() -> None:
    with pytest.raises(ValueError) as caught:
        Signer(SecretValue("short-key"))
    assert "short-key" not in str(caught.value) and "32" in str(caught.value)


def test_the_signer_never_shows_its_key() -> None:
    signer = Signer(SecretValue("secret-signing-key-marker-0123456"))
    assert "secret-signing-key-marker" not in f"{signer!r} {signer}"


# ── U-T3-SIG-06: constant-time comparison ────────────────────────────────────


def test_verification_compares_in_constant_time(monkeypatch: pytest.MonkeyPatch) -> None:
    compared: list[tuple[bytes, bytes]] = []

    def compare(a: bytes, b: bytes) -> bool:
        compared.append((a, b))
        return a == b

    monkeypatch.setattr(hmac, "compare_digest", compare)  # looked up at each call by the module
    signer = Signer(KEY)
    signature = signer.sign(Purpose.FINGERPRINT, *FINGERPRINT_PARTS)
    assert signer.verify(signature, Purpose.FINGERPRINT, *FINGERPRINT_PARTS)
    assert len(compared) == 1
