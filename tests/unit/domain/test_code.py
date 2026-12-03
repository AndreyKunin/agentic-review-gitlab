"""U-gather context, the pure part (plan R3; design §4.3 step 3): headers of functions and classes, the
function a line is in, and where a function ends — by language family, without parsers."""

import re

import pytest

from ai_review.domain.code import (
    Header,
    enclosing,
    function_extent,
    is_definition,
    outline,
    render,
    snippet,
    symbol_ok,
    usage_pattern,
)

PYTHON = """import os


class Store:
    def save(self, rows):
        if rows:
            for row in rows:
                self.write(row)
        return True

    async def load(self):
        return []


def helper():
    return 1
""".splitlines()

TYPESCRIPT = """export class Store {
  async save(rows: Row[]): Promise<void> {
    if (rows.length > 0) {
      for (const row of rows) {
        this.write(row);
      }
    }
  }
}

export function render(): string {
  return 'ok';
}

const handler = async (event) => {
  return event;
};
""".splitlines()

GO = """package store

type Store struct {
	db *sql.DB
}

func (s *Store) Save(rows []Row) error {
	for _, r := range rows {
		s.write(r)
	}
	return nil
}
""".splitlines()

JAVA = """public class Store {
    private final Db db;

    public void save(List<Row> rows) throws IOException {
        if (rows.isEmpty()) {
            return;
        }
        db.write(rows);
    }
}
""".splitlines()

RUBY = """class Store
  def save(rows)
    rows.each do |row|
      write(row)
    end
  end
end
""".splitlines()


def test_python_outline() -> None:
    assert outline("app/store.py", PYTHON) == [
        Header(4, "class Store:"),
        Header(5, "def save(self, rows):"),
        Header(11, "async def load(self):"),
        Header(15, "def helper():"),
    ]


def test_typescript_outline_skips_control_flow() -> None:
    assert [h.line for h in outline("web/store.ts", TYPESCRIPT)] == [1, 2, 11, 15]


@pytest.mark.parametrize(
    ("path", "lines", "expected"),
    [
        ("pkg/store.go", GO, [3, 7]),
        ("src/Store.java", JAVA, [1, 4]),
        ("lib/store.rb", RUBY, [1, 2]),
    ],
)
def test_outlines_of_other_languages(path: str, lines: list[str], expected: list[int]) -> None:
    assert [h.line for h in outline(path, lines)] == expected


def test_an_unknown_language_falls_back_to_unindented_lines() -> None:
    lines = ["section one", "  detail", "section two", "", "  more"]
    assert [h.line for h in outline("notes.unknown", lines)] == [1, 3]


def test_the_function_a_line_is_in() -> None:
    headers = outline("app/store.py", PYTHON)
    assert enclosing(headers, 8) == Header(5, "def save(self, rows):")
    assert enclosing(headers, 12) == Header(11, "async def load(self):")
    assert enclosing(headers, 1) is None


@pytest.mark.parametrize(
    ("path", "lines", "start", "end"),
    [
        ("app/store.py", PYTHON, 5, 9),  # ends before the blank line and the next method
        ("app/store.py", PYTHON, 15, 16),  # the last function runs to the end of the file
        ("app/store.py", PYTHON, 4, 12),  # a class: everything indented below it
        ("web/store.ts", TYPESCRIPT, 2, 8),  # braces: the closing brace is included
        ("web/store.ts", TYPESCRIPT, 11, 13),
        ("pkg/store.go", GO, 7, 12),
        ("src/Store.java", JAVA, 4, 9),
        ("lib/store.rb", RUBY, 2, 6),  # Ruby: up to its "end"
    ],
)
def test_where_a_function_ends(path: str, lines: list[str], start: int, end: int) -> None:
    assert function_extent(lines, start) == end


def test_a_function_without_an_end_runs_to_the_end_of_the_file() -> None:
    assert function_extent(["def f():", "    x = 1", "    y = 2"], 1) == 3


# ── definitions, usages and snippets ─────────────────────────────────────────


@pytest.mark.parametrize(
    ("path", "line", "symbol", "found"),
    [
        ("a.py", "def save(self, rows: Store):", "save", True),
        ("a.py", "def save(self, rows: Store):", "Store", False),  # only used in the signature
        ("a.py", "class Store(Base):", "Store", True),
        ("a.py", "    store.save(rows)", "save", False),  # a call
        ("w.ts", "  async save(rows: Row[]): Promise<void> {", "save", True),
        ("w.ts", "const handler = async (event) => {", "handler", True),
        ("p.go", "func (s *Store) Save(rows []Row) error {", "Save", True),  # the receiver is skipped
        ("p.go", "func (s *Store) Save(rows []Row) error {", "Store", False),
        ("S.java", "    public void save(List<Row> rows) {", "save", True),
        ("S.java", "    if (save(rows)) {", "save", False),
    ],
)
def test_what_is_a_definition(path: str, line: str, symbol: str, found: bool) -> None:
    assert is_definition(path, line, symbol) is found


@pytest.mark.parametrize("symbol", ["save", "Store", "_private", "$el", "find_user2"])
def test_symbols_that_may_be_searched(symbol: str) -> None:
    assert symbol_ok(symbol)
    pattern = usage_pattern(symbol)
    assert re.search(pattern, f"x = {symbol}(1)") and not re.search(pattern, f"x = {symbol}_more(1)")


@pytest.mark.parametrize("symbol", ["", "a b", "x;rm", "..", "a" * 201, "[a]"])
def test_symbols_that_are_refused(symbol: str) -> None:
    assert not symbol_ok(symbol)


def test_a_snippet_is_the_whole_function_when_short() -> None:
    assert snippet("app/store.py", PYTHON, 8) == (5, 9, "def save(self, rows):")


def test_a_long_function_gives_its_header_and_the_lines_around() -> None:
    long = ["def big():", *[f"    x{n} = {n}" for n in range(300)]]
    start, end, header = snippet("big.py", long, 150, max_lines=200, margin=10)
    assert (start, end, header) == (140, 160, "def big():")


def test_a_line_outside_any_function_gives_the_lines_around() -> None:
    assert snippet("app/store.py", PYTHON, 1, margin=2) == (1, 3, None)


def test_rendering_numbers_each_line() -> None:
    assert render(PYTHON, 5, 6) == "    5     def save(self, rows):\n    6         if rows:"
