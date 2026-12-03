"""U-tools (test plan §3): read-only, within the workspace and the scope, bounded."""

import asyncio
import sys
from typing import Any

import pytest
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st

from ai_review.adapters.tools import cap, read_only_tools
from ai_review.ports.tools import AnalyserReport, Tool, ToolContext, ToolOutput
from tests.unit.tools.conftest import OUTSIDE_SENTINEL, MakeContext


def _tool(context: ToolContext, name: str) -> Tool:
    return next(t for t in read_only_tools(context) if t.spec.name == name)


async def _run(context: ToolContext, name: str, **arguments: Any) -> ToolOutput:
    return await _tool(context, name).run(arguments)


def test_the_tools_of_design_4_3() -> None:
    names = {"git_diff", "git_log", "read_file", "grep", "analyser_reports", "request_scope_expansion"}
    names |= {"outline", "find_definition", "find_usages"}  # plan R3
    assert {t.spec.name for t in read_only_tools(None)} == names  # type: ignore[arg-type]


def test_every_tool_documents_its_arguments() -> None:
    for tool in read_only_tools(None):  # type: ignore[arg-type]
        assert tool.spec.description and tool.spec.input_schema["type"] == "object"
        for name, prop in tool.spec.input_schema["properties"].items():
            assert prop.get("description"), f"{tool.spec.name}.{name}"


# ── git_diff, git_log ────────────────────────────────────────────────────────


async def test_diff_of_every_changed_file(make_context: MakeContext) -> None:
    output = await _run(make_context(), "git_diff")
    assert not output.is_error
    for path in ("db.py", "routes/exports.py", "migrations/0002_exports.py", "export.py"):
        assert f"b/services/pipeline/{path}" in output.content
    assert '+    return conn.execute("SELECT * FROM users WHERE id = \'" + user_id + "\'")' in output.content


async def test_diff_of_one_file_a_directory_and_context(make_context: MakeContext) -> None:
    context = make_context()
    one = await _run(context, "git_diff", path="services/pipeline/db.py", context_lines=0)
    assert "b/services/pipeline/db.py" in one.content and "exports.py" not in one.content
    folder = await _run(context, "git_diff", path="services/pipeline/migrations/")
    assert "0002_exports.py" in folder.content and "db.py" not in folder.content
    unchanged = await _run(context, "git_diff", path="services/pipeline/__init__.py")
    assert unchanged.content == "No changes in services/pipeline/__init__.py in the review range."


async def test_log_names_commits_without_email(make_context: MakeContext) -> None:
    output = await _run(make_context(), "git_log")
    assert (
        "exports, migration and stream writing" in output.content
        and "Author: Sample Author" in output.content
    )
    assert "@example.invalid" not in output.content


# ── read_file ────────────────────────────────────────────────────────────────


async def test_read_a_file_at_head_and_base(make_context: MakeContext) -> None:
    context = make_context()
    head = await _run(context, "read_file", path="services/pipeline/routes/exports.py")
    assert head.content.splitlines()[1] == "     2|     user_id = request.query_params['user_id']"
    base = await _run(context, "read_file", path="services/pipeline/routes/exports.py", ref="base")
    assert "request.state.user.id" in base.content


async def test_read_part_of_a_file(make_context: MakeContext) -> None:
    context = make_context("tools")
    part = await _run(context, "read_file", path="services/pipeline/long.py", start_line=10, end_line=12)
    assert part.content == "    10| line_10 = 10\n    11| line_11 = 11\n    12| line_12 = 12"
    beyond = await _run(context, "read_file", path="services/pipeline/long.py", start_line=5000)
    assert beyond.is_error and "3000 lines" in beyond.content
    backwards = await _run(context, "read_file", path="services/pipeline/long.py", start_line=5, end_line=4)
    assert backwards.is_error


async def test_a_long_file_is_shown_in_pages(make_context: MakeContext) -> None:
    output = await _run(make_context("tools", output_cap=2000), "read_file", path="services/pipeline/long.py")
    assert len(output.content) <= 2000
    last = output.content.splitlines()[-1]
    assert last.startswith("[showing lines 1-") and "of 3000; ask for start_line=" in last


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("services/pipeline/nope.py", "does not exist at head"),
        ("services/pipeline/passwd", "is a symbolic link; links are not followed"),
        ("services/pipeline/vendor", "is a submodule"),
    ],
)
async def test_what_read_file_does_not_show(make_context: MakeContext, path: str, expected: str) -> None:
    output = await _run(make_context("tools"), "read_file", path=path)
    assert output.is_error and expected in output.content
    assert "root:" not in output.content


async def test_binary_empty_and_directory(make_context: MakeContext) -> None:
    context = make_context("tools")
    binary = await _run(context, "read_file", path="services/pipeline/logo.png")
    assert "binary file" in binary.content and "PNG" not in binary.content
    empty = await _run(context, "read_file", path="services/pipeline/__init__.py")
    assert empty.content == "services/pipeline/__init__.py is empty."
    folder = await _run(context, "read_file", path="services/pipeline/routes")
    assert (
        folder.content
        == "services/pipeline/routes is a directory. Entries in scope:\nservices/pipeline/routes/exports.py"
    )


# ── grep ─────────────────────────────────────────────────────────────────────


async def test_grep_in_scope(make_context: MakeContext) -> None:
    context = make_context()
    output = await _run(context, "grep", pattern=r"query_params\[")
    assert (
        output.content
        == "services/pipeline/routes/exports.py:2:     user_id = request.query_params['user_id']"
    )
    narrowed = await _run(context, "grep", pattern="def ", path_glob="services/pipeline/routes/*.py")
    assert narrowed.content.startswith("services/pipeline/routes/exports.py:1:")
    assert "db.py" not in narrowed.content
    base = await _run(context, "grep", pattern="request.state", ref="base")
    assert "exports.py:2:" in base.content
    assert (await _run(context, "grep", pattern="no-such-text-anywhere")).content == "No matches."


async def test_grep_never_shows_files_outside_the_scope(make_context: MakeContext) -> None:
    context = make_context("tools")
    assert (await _run(context, "grep", pattern=OUTSIDE_SENTINEL)).content == "No matches."
    assert (await _run(context, "grep", pattern="render")).content == "No matches."  # web/app.ts
    link = await _run(context, "grep", pattern="root")  # the symlink's target would be /etc/passwd
    assert link.content == "No matches."


async def test_an_invalid_pattern_is_a_tool_error(make_context: MakeContext) -> None:
    output = await _run(make_context(), "grep", pattern="(unclosed")
    assert output.is_error and output.content == "The repository could not answer this request."


# ── scope expansion ──────────────────────────────────────────────────────────


async def test_scope_expansion_then_reading(make_context: MakeContext) -> None:
    context = make_context(max_expansions=1)
    before = await _run(context, "read_file", path="web/app.ts")
    assert before.is_error and "outside the repository or the review scope" in before.content
    granted = await _run(context, "request_scope_expansion", path="web", reason="the export page calls it")
    assert (granted.is_error, granted.content) == (False, "Allowed: web may now be read.")
    after = await _run(context, "read_file", path="web/app.ts")
    assert "export function render" in after.content
    again = await _run(context, "request_scope_expansion", path="web/app.ts", reason="again")
    assert again.content == "web/app.ts is already readable."
    refused = await _run(context, "request_scope_expansion", path="libs", reason="schemas")
    assert refused.is_error and "at most 1 paths" in refused.content
    assert [(r.path, r.allowed) for r in context.scope.requests] == [("web", True), ("libs", False)]


@pytest.mark.parametrize("path", ["../outside", "/etc", "C:/Windows", "a\\b", "web/../.."])
async def test_scope_expansion_refuses_paths_outside_the_repository(
    make_context: MakeContext, path: str
) -> None:
    output = await _run(make_context(), "request_scope_expansion", path=path, reason="x")
    assert output.is_error and context_unchanged(output)


def context_unchanged(output: ToolOutput) -> bool:
    return output.content.startswith("Refused: the path must be relative")


async def test_scope_expansion_needs_a_reason(make_context: MakeContext) -> None:
    output = await _run(make_context(), "request_scope_expansion", path="web", reason="   ")
    assert output.is_error and "give a reason" in output.content


# ── refusals: paths outside the repository or the scope ──────────────────────

ESCAPES = [
    "../../../../etc/passwd",
    "/etc/passwd",
    "C:/Windows/win.ini",
    "services\\pipeline\\db.py",
    "services/pipeline/../../web/secret.txt",
    "services/pipeline/./db.py",
    "services//pipeline/db.py",
    "web/secret.txt",
    "web/app.ts",
    "README.md",
    "services/pipeline/db.py\0",
    ":(glob)**/secret.txt",
]


@pytest.mark.parametrize("path", ESCAPES)
async def test_read_and_diff_refuse_escapes(make_context: MakeContext, path: str) -> None:
    context = make_context("tools")
    for name in ("read_file", "git_diff"):
        output = await _run(context, name, path=path)
        assert output.is_error and "Refused" in output.content, (name, output.content)


@pytest.mark.parametrize("glob", ["../**", "/etc/*", "services/../web/*"])
async def test_grep_refuses_escaping_globs(make_context: MakeContext, glob: str) -> None:
    output = await _run(make_context("tools"), "grep", pattern=".", path_glob=glob)
    assert output.is_error and "Refused" in output.content


# make_context builds a fresh context per example, so sharing the fixture between examples is safe.
@settings(max_examples=150, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(
    path=st.lists(
        st.sampled_from(
            [
                "..",
                ".",
                "",
                "web",
                "secret.txt",
                "services",
                "pipeline",
                "passwd",
                "/",
                "\\",
                "C:",
                "%2e%2e",
                "*",
                "**",
            ]
        ),
        min_size=1,
        max_size=6,
    ).map("/".join),
    tool=st.sampled_from(["read_file", "git_diff", "grep", "request_scope_expansion"]),
)
@example(path="web/secret.txt", tool="read_file")
@example(path="web", tool="git_diff")
@example(path="services/pipeline/passwd", tool="read_file")
@example(path="web/*", tool="grep")
def test_no_path_reaches_text_outside_the_scope(make_context: MakeContext, path: str, tool: str) -> None:
    context = make_context("tools", max_expansions=0)
    arguments: dict[str, Any] = {
        "read_file": {"path": path or "x"},
        "git_diff": {"path": path or "x"},
        "grep": {"pattern": "S", "path_glob": path or "x"},
        "request_scope_expansion": {"path": path or "x", "reason": "r"},
    }[tool]
    output = asyncio.run(_tool(context, tool).run(arguments))
    assert OUTSIDE_SENTINEL not in output.content and "root:" not in output.content


# ── bounds ───────────────────────────────────────────────────────────────────


async def test_oversized_output_is_capped_with_a_hint(make_context: MakeContext) -> None:
    for name, args in [("git_diff", {}), ("grep", {"pattern": "value_"}), ("git_log", {})]:
        output = await _run(
            make_context("reference", output_cap=1500, extra_changed=frozenset()), name, **args
        )
        assert len(output.content) <= 1500, name
    diff = await _run(make_context("reference", output_cap=1500), "git_diff")
    assert diff.content.rstrip().endswith("ask for one path, or fewer context lines]")


def test_cap_cuts_at_a_line_boundary() -> None:
    text = "".join(f"line {n}\n" for n in range(100))
    out = cap(text, 300, "narrow it")
    assert len(out) <= 300 and out.endswith("narrow it]") and "\nline" in out
    assert cap("short", 300, "x") == "short"


async def test_slow_git_becomes_a_tool_error(make_context: MakeContext) -> None:
    slow = make_context(command=(sys.executable, "-c", "import time; time.sleep(30)"), timeout_s=0.3)
    output = await _run(slow, "read_file", path="services/pipeline/db.py")
    assert output == ToolOutput("The repository took too long to answer; narrow the request.", is_error=True)


@pytest.mark.parametrize(
    ("name", "arguments", "message"),
    [
        ("read_file", {}, "path: Field required"),
        ("read_file", {"path": "services/pipeline/db.py", "ref": "main"}, "ref:"),
        ("read_file", {"path": "services/pipeline/db.py", "start_line": 0}, "start_line:"),
        ("read_file", {"path": "services/pipeline/db.py", "start_line": "3"}, "start_line:"),
        ("git_diff", {"context_lines": 500}, "context_lines:"),
        ("git_log", {"extra": 1}, "extra: Extra inputs are not permitted"),
        ("grep", {"pattern": ""}, "pattern:"),
    ],
)
async def test_invalid_arguments_are_reported_to_the_model(
    make_context: MakeContext, name: str, arguments: dict[str, Any], message: str
) -> None:
    output = await _run(make_context(), name, **arguments)
    assert (
        output.is_error
        and output.content.startswith(f"Invalid arguments for {name}:")
        and message in output.content
    )


async def test_every_output_passes_the_redaction(make_context: MakeContext) -> None:
    context = make_context(redact=lambda text: text.replace("user_id", "[REDACTED: test]"))
    for name, args in [
        ("git_diff", {}),
        ("read_file", {"path": "services/pipeline/db.py"}),
        ("grep", {"pattern": "user_id"}),
    ]:
        output = await _run(context, name, **args)
        assert "user_id" not in output.content and "[REDACTED: test]" in output.content, name
    error = await _run(context, "read_file", path="services/pipeline/user_id.py")
    assert "user_id" not in error.content


# ── analyser reports ─────────────────────────────────────────────────────────

SAST = AnalyserReport(
    kind="sast",
    format="gitlab-sast",
    content={
        "vulnerabilities": [
            {
                "name": "SQL injection",
                "message": "User input in a query",
                "severity": "Critical",
                "location": {"file": "services/pipeline/db.py", "start_line": 2},
            },
            {"name": "XSS", "severity": "High", "location": {"file": "web/app.ts", "start_line": 2}},
            "not an object",
        ]
    },
)
SECRETS = AnalyserReport(
    kind="secret_detection",
    format="gitlab-secret-detection",
    content={
        "vulnerabilities": [
            {
                "name": "AWS access token",
                "description": "AKIAIOSFODNN7EXAMPLE found",
                "raw_source_code_extract": "AKIAIOSFODNN7EXAMPLE",
                "severity": "Critical",
                "location": {"file": "services/pipeline/export.py", "start_line": 1},
            }
        ]
    },
)
QUALITY = AnalyserReport(
    kind="code_quality",
    format="gitlab-code-quality",
    content=[
        {"description": "Too complex", "check_name": "complexity", "severity": "major",
         "location": {"path": "services/pipeline/export.py", "lines": {"begin": 4}}},
        {"description": "Unused import", "check_name": "unused", "severity": "minor",
         "location": {"path": "services/pipeline/export.py", "positions": {"begin": {"line": 1}}}},
        {"description": "No line", "check_name": "x", "location": {"path": "services/pipeline/db.py"}},
    ],
)  # fmt: skip


async def test_reports_in_scope_are_listed(make_context: MakeContext) -> None:
    output = await _run(make_context(reports=[SAST, QUALITY]), "analyser_reports")
    assert output.content == (
        "## sast\n"
        "services/pipeline/db.py:2 [critical] SQL injection — User input in a query\n"
        "(1 entries for files outside the review scope not shown)\n\n"
        "## code_quality\n"
        "services/pipeline/export.py:4 [major] complexity — Too complex\n"
        "services/pipeline/export.py:1 [minor] unused — Unused import\n"
        "services/pipeline/db.py:- [unknown] x — No line"
    )


async def test_a_secret_is_never_shown(make_context: MakeContext) -> None:
    output = await _run(make_context(reports=[SECRETS]), "analyser_reports", kind="secret_detection")
    assert output.content == "## secret_detection\nservices/pipeline/export.py:1 [critical] AWS access token"
    assert "AKIA" not in output.content


async def test_report_kinds_formats_and_absence(make_context: MakeContext) -> None:
    other = AnalyserReport(kind="eslint", format="eslint-json", content=[])
    broken = AnalyserReport(kind="sast2", format="gitlab-sast", content="not json")
    context = make_context(reports=[SAST, other, broken])
    unknown = await _run(context, "analyser_reports", kind="pylint")
    assert (
        unknown.is_error and unknown.content == "No report of kind 'pylint'. Available: eslint, sast, sast2."
    )
    eslint = await _run(context, "analyser_reports", kind="eslint")
    assert eslint.content == "## eslint\nFormat 'eslint-json' cannot be read by the reviewer."
    assert (await _run(context, "analyser_reports", kind="sast2")).content == "## sast2\nNo entries in scope."
    none = await _run(make_context(), "analyser_reports")
    assert none.content == "No analyser reports were passed to this review."


async def test_dependency_scanning_and_malformed_entries(make_context: MakeContext) -> None:
    report = AnalyserReport(
        kind="dependency_scanning",
        format="gitlab-dependency-scanning",
        content={
            "vulnerabilities": [
                {
                    "identifiers": [{"name": "CVE-2026-0001"}],
                    "severity": "High",
                    "location": {"dependency_files": [{"path": "services/pipeline/requirements.txt"}]},
                },
                {"location": {"dependency_files": ["not an object"]}, "severity": None},
                {"location": "not an object", "name": "odd"},
            ]
        },
    )
    output = await _run(make_context(reports=[report]), "analyser_reports")
    assert output.content == (
        "## dependency_scanning\n"
        "services/pipeline/requirements.txt:- [high] CVE-2026-0001\n"
        "(2 entries for files outside the review scope not shown)"
    )


async def test_part_of_a_file_larger_than_the_read_limit(make_context: MakeContext) -> None:
    # The blob read stops at 64 times output_cap bytes; the lines asked for are still shown, with a hint.
    context = make_context("tools", output_cap=300)
    output = await _run(context, "read_file", path="services/pipeline/long.py", start_line=1, end_line=2)
    assert output.content.splitlines() == [
        "     1| line_1 = 1",
        "     2| line_2 = 2",
        "[the file is longer; ask for start_line=3 to continue]",
    ]


async def test_an_empty_scope_gives_nothing_to_read(make_context: MakeContext) -> None:
    from ai_review.domain.scope import Scope, ToolScope

    context = make_context()
    context.scope = ToolScope(Scope(affected=(), excluded=(), changed_files=frozenset()), 0)
    assert (await _run(context, "grep", pattern="x")).content == "Nothing is in scope to search."
    assert (await _run(context, "git_diff")).content == "No changed files in scope."


async def test_a_git_error_becomes_a_tool_error(make_context: MakeContext) -> None:
    from dataclasses import replace

    context = make_context()
    context.review_range = replace(context.review_range, head="0" * 40)  # not in the repository
    output = await _run(context, "read_file", path="services/pipeline/db.py")
    assert output == ToolOutput("The repository could not answer this request.", is_error=True)


async def test_code_quality_skips_entries_that_are_not_objects(make_context: MakeContext) -> None:
    report = AnalyserReport(kind="cq", format="gitlab-code-quality", content=["junk", {"location": {}}])
    output = await _run(make_context(reports=[report]), "analyser_reports")
    assert (
        output.content
        == "## cq\nNo entries in scope.\n(1 entries for files outside the review scope not shown)"
    )


# ── git_diff from the compressed change (plan R4; design §4.3) ───────────────


async def test_git_diff_serves_the_compressed_hunks_when_the_review_has_them(
    make_context: MakeContext,
) -> None:
    import dataclasses

    asked: list[tuple[tuple[str, ...], tuple[int, ...] | None]] = []

    def compressed(paths: Any, hunks: Any) -> str:
        asked.append((tuple(paths), None if hunks is None else tuple(hunks)))
        return "## services/pipeline/db.py  (modified, +1 -1)\n@@ 1 · def find_user(conn, user_id):"

    context = dataclasses.replace(make_context(), compressed_diff=compressed)
    whole = await _run(context, "git_diff", path="services/pipeline/db.py")
    some = await _run(context, "git_diff", path="services/pipeline/db.py", hunks=[1])
    assert whole.content.startswith("## services/pipeline/db.py") and not some.is_error
    assert asked == [(("services/pipeline/db.py",), None), (("services/pipeline/db.py",), (1,))]


async def test_hunks_need_one_file_and_the_compressed_change(make_context: MakeContext) -> None:
    import dataclasses

    context = dataclasses.replace(make_context(), compressed_diff=lambda paths, hunks: "x")
    folder = await _run(context, "git_diff", path="services/pipeline/migrations/", hunks=[1])
    assert folder.is_error and "hunks need the path of one changed file" in folder.content
    plain = await _run(make_context(), "git_diff", path="services/pipeline/db.py", hunks=[1])
    assert plain.is_error and "hunks are not available in this step" in plain.content
