"""U-configuration, loading (design §4.6): YAML 1.2 values, rejected constructs, line numbers, file limits."""

from pathlib import Path

import pytest

from ai_review.adapters.config.loader import (
    BUILTIN_DEFAULTS_SOURCE,
    MAX_DEPTH,
    MAX_FILE_BYTES,
    ConfigError,
    ConfigInvalid,
    builtin_defaults,
    format_field,
    parse_text,
    parse_yaml,
    read_yaml_file,
)


def _errors(text: str) -> tuple[ConfigError, ...]:
    with pytest.raises(ConfigInvalid) as caught:
        parse_yaml(text, "f.yaml")
    return caught.value.errors


# ── YAML 1.2 values ──────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("v: off", "off"),  # YAML 1.1 would give False — `forks: off`
        ("v: on", "on"),
        ("v: yes", "yes"),
        ("v: no", "no"),
        ("v: 12:30", "12:30"),  # YAML 1.1 would give 750
        ("v: 2026-10-01", "2026-10-01"),  # YAML 1.1 would give a date
        ("v: 012", "012"),  # YAML 1.1 would give octal 10
        ("v: true", True),
        ("v: False", False),
        ("v: 25000000", 25_000_000),
        ("v: 25_000_000", 25_000_000),
        ("v: -3", -3),
        ("v: 0", 0),
        ("v: 1.5", 1.5),
        ("v: ~", None),
        ("v: null", None),
        ("v:", None),
        ('v: "00:00Z"', "00:00Z"),
        ("v: '<<'", "<<"),
    ],
)
def test_yaml_1_2_scalars(text: str, expected: object) -> None:
    assert parse_yaml(text, "f.yaml").data == {"v": expected}


# ── rejected constructs ──────────────────────────────────────────────────────


def test_duplicate_key_is_rejected_with_its_line() -> None:
    (error,) = _errors("gate:\n  mode: blocking\n  mode: advisory\n")
    assert (error.field, error.line, error.message) == ("gate.mode", 3, "is set more than once")


def test_duplicate_top_level_key() -> None:
    (error,) = _errors("a: 1\nb: 2\na: 3\n")
    assert (error.field, error.line) == ("a", 3)


def test_anchors_and_aliases_are_rejected() -> None:
    (error,) = _errors("a: &x [1, 2]\nb: *x\n")
    assert "anchors and aliases" in error.message


@pytest.mark.parametrize("text", ["1: a\n", "true: a\n", "? [a]\n: b\n", "null: a\n"])
def test_keys_must_be_plain_text(text: str) -> None:
    (error,) = _errors(text)
    assert "not plain text" in error.message


@pytest.mark.parametrize("text", ["- a\n- b\n", "just text\n", "42\n"])
def test_top_level_must_be_a_mapping(text: str) -> None:
    (error,) = _errors(text)
    assert "must be a mapping" in error.message


@pytest.mark.parametrize("text", ["", "# only a comment\n", "   \n"])
def test_empty_file(text: str) -> None:
    (error,) = _errors(text)
    assert error.message == "is empty"


def test_syntax_error_names_the_line() -> None:
    (error,) = _errors("a: 1\nb: [1, 2\nc: 3\n")
    assert error.message == "is not valid YAML"
    assert error.line is not None and error.line >= 2


def test_syntax_error_does_not_repeat_file_content() -> None:
    secret = "sk-ant-api03-SECRETSECRETSECRETSECRET"
    (error,) = _errors(f'token: "{secret}\nnext: [\n')
    assert secret not in str(error)


def test_python_object_tags_are_refused() -> None:
    (error,) = _errors("a: !!python/object/apply:os.system ['echo hacked']\n")
    assert error.message == "is not valid YAML"


def test_nesting_is_limited() -> None:
    text = (
        "".join(f"{'  ' * level}k{level}:\n" for level in range(MAX_DEPTH + 2))
        + f"{'  ' * (MAX_DEPTH + 2)}v: 1\n"
    )
    (error,) = _errors(text)
    assert "nested" in error.message


def test_deeply_nested_flow_collections_do_not_crash() -> None:
    (error,) = _errors("a: " + "[" * 5000 + "]" * 5000 + "\n")
    assert error.message in {"is not valid YAML", f"is nested more than {MAX_DEPTH} levels deep"}


# ── line numbers ─────────────────────────────────────────────────────────────


def test_lines_of_keys_and_list_items() -> None:
    doc = parse_yaml("version: 1\ngate:\n  mode: blocking\nignore:\n  - a/**\n  - b/**\n", "f.yaml")
    assert doc.line_of(("gate", "mode")) == 3
    assert doc.line_of(("ignore", 1)) == 6


def test_line_of_a_missing_field_is_its_nearest_parent() -> None:
    doc = parse_yaml("version: 1\ngate:\n  mode: blocking\n", "f.yaml")
    assert doc.line_of(("gate", "fail_on")) == 2
    assert doc.line_of(("nothing", "here")) is None


@pytest.mark.parametrize(
    ("path", "text"),
    [(("gate", "mode"), "gate.mode"), (("review", "focus", 2), "review.focus[2]"), ((), ""), (("a",), "a")],
)
def test_format_field(path: tuple[str | int, ...], text: str) -> None:
    assert format_field(path) == text


@pytest.mark.parametrize(
    ("error", "text"),
    [
        (ConfigError("f.yaml", "gate.mode", 12, "must be x"), "f.yaml line 12: 'gate.mode' must be x"),
        (ConfigError("f.yaml", "", 3, "is not valid YAML"), "f.yaml line 3: is not valid YAML"),
        (ConfigError("f.yaml", "gate", None, "is required"), "f.yaml: 'gate' is required"),
        (ConfigError("f.yaml", "", None, "does not exist"), "f.yaml: does not exist"),
    ],
)
def test_error_text(error: ConfigError, text: str) -> None:
    assert str(error) == text


# ── files ────────────────────────────────────────────────────────────────────


def test_missing_file(tmp_path: Path) -> None:
    with pytest.raises(ConfigInvalid, match="does not exist"):
        read_yaml_file(tmp_path / "none.yaml")


def test_directory_cannot_be_read(tmp_path: Path) -> None:
    with pytest.raises(ConfigInvalid, match="cannot be read"):
        read_yaml_file(tmp_path)


def test_file_size_is_limited(tmp_path: Path) -> None:
    path = tmp_path / "big.yaml"
    path.write_text("a: " + "x" * MAX_FILE_BYTES, encoding="utf-8")
    with pytest.raises(ConfigInvalid, match="larger than"):
        read_yaml_file(path)


def test_bytes_size_is_limited() -> None:
    with pytest.raises(ConfigInvalid, match="larger than"):
        parse_text(b"a: " + b"x" * MAX_FILE_BYTES, "f.yaml")


def test_non_utf8_file(tmp_path: Path) -> None:
    path = tmp_path / "latin1.yaml"
    path.write_bytes("a: caf\xe9\n".encode("latin-1"))
    with pytest.raises(ConfigInvalid, match="not UTF-8"):
        read_yaml_file(path)


def test_utf8_bom_is_accepted(tmp_path: Path) -> None:
    path = tmp_path / "bom.yaml"
    path.write_bytes(b"\xef\xbb\xbfa: 1\n")
    assert read_yaml_file(path).data == {"a": 1}


def test_source_name_defaults_to_the_file_name(tmp_path: Path) -> None:
    path = tmp_path / "x.yaml"
    path.write_text("a: 1\n", encoding="utf-8")
    assert read_yaml_file(path).source == "x.yaml"
    assert read_yaml_file(path, source="shown.yaml").source == "shown.yaml"


def test_builtin_defaults_load() -> None:
    doc = builtin_defaults()
    assert doc.source == BUILTIN_DEFAULTS_SOURCE
    assert doc.data["version"] == 1
    assert doc.data["triggers"] == {"forks": "on_request"}  # pipeline and review_drafts removed 2026-12-13
