"""U-filter and compress, the pure part (plan R1; design §4.3 step 1): a file's diff parsed into hunks."""

from hypothesis import given
from hypothesis import strategies as st

from ai_review.domain.diff import Hunk, HunkLine, parse_hunks, similarity

FILE = """diff --git a/app.py b/app.py
index 1111111..2222222 100644
--- a/app.py
+++ b/app.py
@@ -10,4 +10,5 @@ def save_batch(rows, conn):
     with conn.cursor() as cur:
-        cur.execute(query, rows)
+        query = build(rows)
+        cur.execute(query)
     return True
@@ -40,3 +41,0 @@ class Store:
-    def old(self):
-        pass
-
"""


def test_hunks_carry_both_line_numbers_and_the_section() -> None:
    first, second = parse_hunks(FILE)
    assert first == Hunk(
        old_start=10, old_count=4, new_start=10, new_count=5, section="def save_batch(rows, conn):",
        lines=(
            HunkLine(" ", 10, 10, "    with conn.cursor() as cur:"),
            HunkLine("-", 11, None, "        cur.execute(query, rows)"),
            HunkLine("+", None, 11, "        query = build(rows)"),
            HunkLine("+", None, 12, "        cur.execute(query)"),
            HunkLine(" ", 12, 13, "    return True"),
        ),
    )  # fmt: skip
    assert second.section == "class Store:" and second.new_count == 0
    assert [line.old for line in second.lines] == [40, 41, 42]


def test_a_hunk_knows_what_it_changes() -> None:
    first, second = parse_hunks(FILE)
    assert first.removed == ("        cur.execute(query, rows)",)
    assert first.added == ("        query = build(rows)", "        cur.execute(query)")
    assert not first.deletion_only and second.deletion_only
    assert first.first_changed_line == 11 and second.first_changed_line is None


def test_no_newline_markers_and_headers_are_not_lines() -> None:
    text = (
        "diff --git a/a b/a\n--- a/a\n+++ b/a\n@@ -1 +1 @@\n-x\n\\ No newline at end of file\n+y\n"
        "\\ No newline at end of file\n"
    )
    (hunk,) = parse_hunks(text)
    assert [(line.tag, line.text) for line in hunk.lines] == [("-", "x"), ("+", "y")]
    assert hunk.section == "" and (hunk.old_count, hunk.new_count) == (1, 1)


def test_a_file_without_hunks() -> None:
    assert parse_hunks("diff --git a/x b/y\nsimilarity index 100%\nrename from x\nrename to y\n") == []


def test_similarity_of_a_rename() -> None:
    assert similarity("diff --git a/x b/y\nsimilarity index 87%\nrename from x\nrename to y\n") == 87
    assert similarity(FILE) is None


@given(st.lists(st.sampled_from([" ", "-", "+"]), min_size=1, max_size=40))
def test_line_numbers_follow_the_tags(tags: list[str]) -> None:
    old_count = sum(t != "+" for t in tags)
    new_count = sum(t != "-" for t in tags)
    body = "".join(f"{t}line {i}\n" for i, t in enumerate(tags))
    text = f"diff --git a/f b/f\n--- a/f\n+++ b/f\n@@ -5,{old_count} +7,{new_count} @@\n{body}"
    (hunk,) = parse_hunks(text)
    old = [line.old for line in hunk.lines if line.old is not None]
    new = [line.new for line in hunk.lines if line.new is not None]
    assert old == list(range(5, 5 + old_count)) and new == list(range(7, 7 + new_count))
    assert [line.tag for line in hunk.lines] == tags
