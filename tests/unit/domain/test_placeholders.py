"""Secret-detection matches that look like placeholders (ai_review/domain/placeholders.py): the fakes this
repository's own tests use are recognised, random-looking keys are not, and a reason never quotes the
value."""

import pytest

from ai_review.domain.placeholders import placeholder_reason

# random-looking keys, built from parts so that no line of this file holds one (the repository's secret scan
# and GitLab Secret Detection would rightly report a whole one)
GITLAB = "glpat" + "-9xK2mQ7vLp3RtY8wZb1N"
GITHUB = "ghp" + "_q8Zr2Lk9Xw4Tn7Vb3Mc6Pj1Hd5Gf0Sa2Ye8Ru"
ANTHROPIC = "sk-ant" + "-api03-p4Qz8Rk2Wm7Xn1Tv6Lb9Hc3Jd"
AWS_REPEATED = "AKIA" + "000000Q7R2M9XK4T"


@pytest.mark.parametrize(
    ("value", "reason"),
    [
        ("AKIAIOSFODNN7EXAMPLE", "the value contains 'EXAMPLE'"),  # AWS's documented example key
        ("AKIAZZZZEXAMPLESECRET1", "the value contains 'EXAMPLE'"),
        ("glpat-ABCDEFGHIJKLMNOPQRST", "the value is a run of sequential characters"),
        ("ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789", "the value is a run of sequential characters"),
        ("sk-ant-api03-SECRETSECRETSECRETSECRET", "the value repeats a pattern"),
        (AWS_REPEATED, "the value repeats a pattern"),  # one character six times
        ("TEST232343", "the value contains 'TEST'"),
        ("sk-fake-0n3Tw0", "the value contains 'FAKE'"),
        ("token-012345-zq", "the value is a run of sequential characters"),
        ("xoxb" + "-xxxx-p9Qw2", "the value contains 'XXXX'"),
    ],
)
def test_test_data_shapes_are_placeholders(value: str, reason: str) -> None:
    assert placeholder_reason(value) == reason


@pytest.mark.parametrize(
    "value",
    [
        "AKIAQX4RZ7TW2YB3NM5K",  # a listed fake (tests/support/secret_scan.py) of a random shape
        GITLAB,
        GITHUB,
        ANTHROPIC,
        "ABCDE9",  # a run of five is not enough
    ],
)
def test_random_looking_keys_may_be_real(value: str) -> None:
    assert placeholder_reason(value) is None


@pytest.mark.parametrize(
    ("line", "reason"),
    [
        ('TOKEN = "{}"  # a fake token for the tests', "its line says 'fake'"),
        ('key = "{}"  # Placeholder', "its line says 'placeholder'"),
        ('key = "{}"  # not a real key', "its line says 'not a real'"),
        ('DUMMY_KEY = "{}"', None),  # DUMMY_KEY is one word: no word boundary
        ('dummy = "{}"', "its line says 'dummy'"),
        ('key = "{}"  # rotated monthly', None),
        ('tests/x.py: key = "{}"', None),  # "test" on the line is not a hint
    ],
)
def test_the_line_around_the_value_may_say_it_is_fake(line: str, reason: str | None) -> None:
    assert placeholder_reason(GITLAB, line.format(GITLAB)) == reason


def test_only_text_outside_the_value_counts_on_the_line() -> None:
    assert placeholder_reason(GITLAB, GITLAB) is None


@pytest.mark.parametrize("value", ["", "   "])
def test_an_empty_value_is_not_judged(value: str) -> None:
    assert placeholder_reason(value, "# fake") is None


def test_a_reason_never_quotes_the_value() -> None:
    for value in (
        "AKIAIOSFODNN7EXAMPLE",
        "glpat-ABCDEFGHIJKLMNOPQRST",
        "sk-ant-api03-SECRETSECRETSECRETSECRET",
    ):
        reason = placeholder_reason(value)
        assert reason is not None and value not in reason
