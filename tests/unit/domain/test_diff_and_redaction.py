"""Diff splitting and commentable lines (domain/diff.py); secret redaction (domain/secrets.py)."""

import pytest
from hypothesis import given
from hypothesis import strategies as st

from ai_review.domain.diff import estimate_tokens, split_diff
from ai_review.domain.secrets import FoundSecret, Redactor, SecretValue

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
