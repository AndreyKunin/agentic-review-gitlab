"""The database schema is the one design §4.8 shows (plan step 12), and its SQL splits into statements."""

import re
import sqlite3
from pathlib import Path

import pytest

from ai_review.adapters.state.migrations import LATEST_VERSION, MIGRATIONS, V1_SCHEMA, split_statements

ROOT = Path(__file__).resolve().parents[3]
DESIGN = (ROOT / "docs" / "review-plugin-design.md").read_bytes().decode()


def _design_sql() -> str:
    section = DESIGN[DESIGN.index("### 4.8 Database schema") : DESIGN.index("#### Key transactions")]
    tables = section[section.index("#### Tables") :]
    return tables[tables.index("```sql") + len("```sql") : tables.index("```", tables.index("```sql") + 6)]


def _normal(sql: str) -> list[str]:
    """Statements without comments and with whitespace collapsed."""
    statements = []
    for statement in split_statements(sql):
        text = "\n".join(line.split("--")[0] for line in statement.splitlines())
        statements.append(re.sub(r"\s+", " ", text).replace("( ", "(").replace(" )", ")").strip())
    return statements


def _current_schema() -> str:
    """Version 1 with the review_steps table as migration 3 (plan R6) left it — what the design shows."""
    from ai_review.adapters.state.migrations import V3_PREVIOUS_ENGINE_REMOVED

    v3 = V3_PREVIOUS_ENGINE_REMOVED
    table = v3[v3.index("CREATE TABLE review_steps_v3") : v3.index(");", v3.index("CREATE TABLE")) + 2]
    start = V1_SCHEMA.index("CREATE TABLE review_steps")
    end = V1_SCHEMA.index(");", start) + 2
    return V1_SCHEMA[:start] + table.replace("review_steps_v3", "review_steps") + V1_SCHEMA[end:]


def test_the_current_schema_is_the_schema_of_the_design() -> None:
    assert _normal(_current_schema()) == _normal(_design_sql())


def test_the_current_schema_is_what_the_migrations_build() -> None:
    db = sqlite3.connect(":memory:")
    try:
        for migration in MIGRATIONS:
            db.executescript(migration.sql)
        built = db.execute("SELECT sql FROM sqlite_master WHERE name = 'review_steps'").fetchone()[0]
    finally:
        db.close()
    expected = next(s for s in _normal(_current_schema()) if s.startswith("CREATE TABLE review_steps "))
    stored = built.replace('"review_steps"', "review_steps").replace("review_steps_v3", "review_steps") + ";"
    assert _normal(stored) == [expected]  # SQLite keeps the CREATE statement as written, renamed


def test_the_design_lists_every_table_of_the_schema() -> None:
    created = re.findall(r"CREATE TABLE (\w+)", V1_SCHEMA)
    listed = re.findall(
        r"^\| `(\w+)` \| ",
        DESIGN[DESIGN.index("#### Overview") : DESIGN.index("#### Connection")],
        flags=re.MULTILINE,
    )
    assert sorted(created) == sorted(listed) and len(created) == 12


def test_the_schema_builds_in_sqlite() -> None:
    db = sqlite3.connect(":memory:")
    try:
        for statement in split_statements(V1_SCHEMA):
            db.execute(statement)
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    finally:
        db.close()
    assert "reviews" in tables and len(tables) == 12
    assert not {"mr_gates", "mr_findings"} & tables  # kept in the MR itself (design §4.5)


def test_migrations_are_numbered_from_one_without_gaps() -> None:
    assert [m.version for m in MIGRATIONS] == list(range(1, LATEST_VERSION + 1))


def test_statements_are_split_whole_with_their_comments() -> None:
    sql = "-- first\nCREATE TABLE a (x TEXT DEFAULT ';');\n\nCREATE INDEX b ON a (x);\n-- trailing comment\n"
    assert split_statements(sql) == [
        "-- first\nCREATE TABLE a (x TEXT DEFAULT ';');",
        "CREATE INDEX b ON a (x);",
    ]


def test_an_incomplete_statement_is_an_error() -> None:
    with pytest.raises(ValueError, match="incomplete SQL statement at the end: 'CREATE TABLE a"):
        split_statements("CREATE TABLE a (x TEXT")


def test_empty_sql_has_no_statements() -> None:
    assert split_statements("") == [] and split_statements("-- only a comment\n") == []
