"""Diff splitting and commentable lines (domain/diff.py); secret redaction (domain/secrets.py)."""

import pytest
from hypothesis import given
from hypothesis import strategies as st

from ai_review.domain.diff import estimate_tokens, split_diff
from ai_review.domain.secrets import FoundSecret, Redactor, SecretValue, armored

DIFF = """diff --git a/app/db.py b/app/db.py
index 1111111..2222222 100644
--- a/app/db.py
+++ b/app/db.py
@@ -1,4 +1,5 @@
 import sqlite3
-def find(conn, uid):
+def find(conn, uid):  # changed
+    # new comment
     return conn.execute(q)

diff --git a/app/new.py b/app/new.py
new file mode 100644
index 0000000..3333333
--- /dev/null
+++ b/app/new.py
@@ -0,0 +1,2 @@
+x = 1
+y = 2
\\ No newline at end of file
diff --git a/app/gone.py b/app/gone.py
deleted file mode 100644
index 4444444..0000000
--- a/app/gone.py
+++ /dev/null
@@ -1,2 +0,0 @@
-a = 1
-b = 2
diff --git a/app/old name.py b/app/new name.py
similarity index 90%
rename from app/old name.py
rename to app/new name.py
index 5555555..6666666 100644
--- a/app/old name.py
+++ b/app/new name.py
@@ -10,3 +10,3 @@ def f():
     a
-    b
+    c
     d
diff --git a/logo.png b/logo.png
new file mode 100644
index 0000000..7777777
Binary files /dev/null and b/logo.png differ
"""


def test_files_are_split_with_their_text() -> None:
    files = split_diff(DIFF)
    assert list(files) == ["app/db.py", "app/new.py", "app/gone.py", "app/new name.py", "logo.png"]
    assert files["app/db.py"].text.startswith("diff --git a/app/db.py b/app/db.py\n")
    assert files["app/db.py"].text.endswith("conn.execute(q)\n\n")  # an empty context line (space stripped)
    assert "".join(f.text for f in files.values()) == DIFF


def test_commentable_lines() -> None:
    files = split_diff(DIFF)
    db = files["app/db.py"]
    assert (db.new_lines, db.old_lines) == ({1, 2, 3, 4, 5}, {1, 2, 3, 4})
    assert (files["app/new.py"].new_lines, files["app/new.py"].old_lines) == ({1, 2}, set())
    assert (files["app/gone.py"].new_lines, files["app/gone.py"].old_lines) == (set(), {1, 2})
    renamed = files["app/new name.py"]
    assert (renamed.old_path, renamed.new_lines, renamed.old_lines) == (
        "app/old name.py",
        {10, 11, 12},
        {10, 11, 12},
    )
    assert files["logo.png"].new_lines == set()


def test_a_finding_line_is_checked_on_its_side() -> None:
    db = split_diff(DIFF)["app/db.py"]
    assert db.allows(3, "new") and not db.allows(6, "new")
    assert db.allows(4, "old") and not db.allows(5, "old")
    assert db.allows(None, "new")  # a finding without a line (design §3.6)


def test_text_before_the_first_header_is_ignored() -> None:
    assert split_diff("warning: something\n") == {}
    assert split_diff("") == {}


def test_token_estimate() -> None:
    assert (estimate_tokens(""), estimate_tokens("abcd"), estimate_tokens("abcde")) == (0, 1, 2)


@given(st.lists(st.sampled_from([" same", "+added", "-removed"]), max_size=40))
def test_line_numbers_follow_the_hunk(body: list[str]) -> None:
    old_count = sum(1 for line in body if not line.startswith("+"))
    new_count = sum(1 for line in body if not line.startswith("-"))
    text = f"diff --git a/f b/f\n--- a/f\n+++ b/f\n@@ -5,{old_count} +7,{new_count} @@\n" + "".join(
        f"{line}\n" for line in body
    )
    file = split_diff(text)["f"]
    assert file.new_lines == set(range(7, 7 + new_count))
    assert file.old_lines == set(range(5, 5 + old_count))


# ── redaction ────────────────────────────────────────────────────────────────


def _secret(value: str, rule: str = "AWS access key") -> FoundSecret:
    return FoundSecret(rule=rule, file="a.py", line=1, commit="abc1234", value=SecretValue(value))


def test_every_occurrence_is_replaced() -> None:
    redact = Redactor([_secret("AKIAIOSFODNN7EXAMPLE")])
    assert redact("key = 'AKIAIOSFODNN7EXAMPLE' # AKIAIOSFODNN7EXAMPLE") == (
        "key = '[REDACTED: AWS access key]' # [REDACTED: AWS access key]"
    )
    assert redact("nothing here") == "nothing here"


def test_longer_secrets_first_and_short_values_ignored() -> None:
    redact = Redactor(
        [_secret("token123", "short"), _secret("prefix-token123-suffix", "long"), _secret("abc", "tiny")]
    )
    assert (
        redact("prefix-token123-suffix and token123 and abc")
        == "[REDACTED: long] and [REDACTED: short] and abc"
    )
    assert bool(redact) and not Redactor() and not Redactor([_secret("abc")])


def test_the_redactor_never_shows_values() -> None:
    secret = _secret("AKIAIOSFODNN7EXAMPLE")
    assert "AKIA" not in repr(Redactor([secret])) and "AKIA" not in repr(secret)


@pytest.mark.parametrize("value", ["supersecretvalue", "pass word with spaces"])
def test_redaction_is_complete(value: str) -> None:
    text = f"a {value} b {value}{value} c"
    assert value not in Redactor([_secret(value)])(text)


# a made-up armored block (RFC 7468); its label is no key type, so no scanner takes it for a real one
HEADER = "-----BEGIN " + "SAMPLE DATA-----"
FOOTER = "-----END " + "SAMPLE DATA-----"
BODY = ["TWFkZVVwRmlyc3RMaW5lT2ZUaGVCbG9jaw", "TWFkZVVwU2Vjb25kTGluZU9mVGhlQmxvY2s="]  # made-up base64
BLOCK = "\n".join([HEADER, *BODY, FOOTER])
FILE = f'x = 1\nKEY = """\n{BLOCK}\n"""\ny = 2\n'
CODE = "if not user.admin:\n    return None\nreturn False\n"


def test_a_value_of_several_lines_is_hidden_line_by_line_in_any_rendering() -> None:
    """F-a3b59c34: only the whole value was replaced, and numbered code or a diff (a prefix on each line)
    never contains it whole. Each of its lines is hidden, and the text keeps its lines."""
    redact = Redactor([_secret(BLOCK, "private key")])
    numbered = "\n".join(f"{n:>4} | {line}" for n, line in enumerate(BLOCK.splitlines(), 10))
    diff = "\n".join("+" + line for line in BLOCK.splitlines())
    for text in (numbered, diff, BLOCK, BLOCK.replace("\n", "\r\n")):
        shown = redact(text)
        assert not any(line in shown for line in BLOCK.splitlines()), shown
        assert shown.count("\n") == text.count("\n") and "[REDACTED: private key]" in shown


def test_a_value_that_opens_an_armored_block_is_extended_to_its_end() -> None:
    """F-a3b59c34: Secret Detection reports a key by its BEGIN line; the block runs to the END line its
    BEGIN line names (user decision 2026-12-26: the armor's format, not words, gives the extent)."""
    assert armored(HEADER, FILE, 3) == BLOCK
    escaped = BLOCK.replace("\n", "\\n")  # a key in a string, on one line
    assert armored(HEADER, f'K = "{escaped}"\n', 1) == escaped
    assert armored(f"{HEADER}\n{BODY[0]}", FILE, 3) == BLOCK  # a part of the block
    concatenated = f'K = ("{HEADER}\\n"\n     "{BODY[0]}\\n"\n     "{FOOTER}")\n'
    assert armored(HEADER, concatenated, 1).endswith(FOOTER)  # string literals, one per line
    fields = f"{HEADER}\nProc-Type: 4,ENCRYPTED\n\n{BODY[0]}\n{FOOTER}\n"
    assert armored(HEADER, fields, 1) == fields.rstrip("\n")  # header fields and a blank line
    two = f"{HEADER}\n{BODY[0]}\n{FOOTER}\n{HEADER}\n{BODY[1]}\n{FOOTER}\n"
    assert armored(HEADER, two, 4) == f"{HEADER}\n{BODY[1]}\n{FOOTER}"  # the reported one


def test_without_its_end_a_block_runs_only_over_what_the_format_allows() -> None:
    """F-28009368: without an END line the rest of the file was taken, and its common lines were hidden in
    every file. A truncated key runs over its base64 lines, never over code."""
    assert armored(HEADER, f"a = 1\n{HEADER}\n{BODY[0]}\n{CODE}", 2) == f"{HEADER}\n{BODY[0]}"
    assert armored(HEADER, f"{HEADER}\nProc-Type: 4,ENCRYPTED\n{CODE}", 1) == HEADER  # fields, no body
    assert armored(HEADER, f"{HEADER}\nreturn None\n{FOOTER}\n", 1) == HEADER  # code before its END


@pytest.mark.parametrize(
    "text",
    [
        f'if "{HEADER}" in text:\n{CODE}',  # code that looks for a key
        f'MARKERS = [\n    "{HEADER}",\n    "{BODY[0]}",\n]\n{CODE}',  # a list of strings
        f"{HEADER}\n{CODE}",
    ],
    ids=["a-check", "a-list", "code-below"],
)
def test_a_begin_line_that_opens_no_block_hides_nothing_else(text: str) -> None:
    """F-28009368: a BEGIN line that Secret Detection matches in code is no key; the code around it, and
    the same lines in another file, stay readable."""
    redact = Redactor([_secret(armored(HEADER, text, 1), "private key")])
    shown = redact(text) + redact(CODE)
    assert HEADER not in shown and shown.count("return None") == 2 and shown.count("if not user.admin:") == 2


@pytest.mark.parametrize(
    ("value", "text"),
    [(BLOCK, FILE), ("AKIAQX4RZ7TW2YB3NM5K", f"k = 'AKIAQX4RZ7TW2YB3NM5K'\n{FILE}"), (HEADER, "nothing")],
    ids=["whole-block", "no-armor", "not-in-the-text"],
)
def test_other_values_are_kept_as_they_are(value: str, text: str) -> None:
    assert armored(value, text, 1) == value
