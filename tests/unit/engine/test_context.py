"""U-gather context (plan R3; design §4.3 step 3): exactly what triage asked for, from git objects at the
head, within the scope, capped and without repeats."""

from collections.abc import Callable
from pathlib import Path

import pytest

from ai_review.application.steps.context import gather, shown_lines
from ai_review.application.steps.filter import filter_and_compress
from ai_review.application.steps.model import (
    ComponentData,
    CompressedChange,
    ContextRequest,
    FocusData,
    GatheredContext,
    ScopeResult,
    TriageResult,
)
from ai_review.application.steps.prepare import prepare
from ai_review.domain.scope import ToolScope
from tests.fixtures.samples import PLANTED
from tests.support import git_commits
from tests.unit.engine.conftest import workspace

REPORT = "services/pipeline/report.py"
USERS = "services/pipeline/routes/users.py"
LONG = (
    "def build_report(rows):\n" + "".join(f"    total_{n} = {n}\n" for n in range(250)) + "    return rows\n"
)
CALLERS = "".join(
    f"def handler_{n}(conn, request):\n    return find_user(conn, request.id)\n\n\n" for n in range(12)
)


@pytest.fixture
def ctx_repo(repo: Path) -> Path:
    # web/caller.ts exists before the MR, which does not change it: outside the scope (changed files are in)
    git_commits.commit(
        repo, "main", {REPORT: LONG, "web/caller.ts": "export const u = find_user(conn, 1);\n"}
    )
    git_commits.branch_from(repo, "ctx", "refs/heads/main")
    git_commits.commit(
        repo,
        "ctx",
        {**PLANTED, REPORT: LONG.replace("total_150 = 150", "total_150 = 1500"), USERS: CALLERS},
    )
    return repo


def _same(text: str) -> str:
    return text


async def _gather(
    repo: Path, *requests: ContextRequest, redact: Callable[[str], str] = _same
) -> tuple[GatheredContext, CompressedChange]:
    ws = workspace(repo, "ctx")
    prepared = (
        await prepare(workspace=ws, ignore=(), full=False, state=None, threads=(), secret_report=None)
    ).review
    change = await filter_and_compress(ws, prepared, lambda s: s)
    scope = ScopeResult(
        affected=(ComponentData(component="data-pipeline", reason="r", paths=("services/pipeline/**",)),),
        excluded=(),
        changed_files=tuple(f.path for f in change.files),
    )
    triage = TriageResult(
        scope=scope,
        focus=(
            FocusData(file=REPORT, hunks=(1,), risk="correctness", why="w"),
            FocusData(file="services/pipeline/db.py", hunks=(1,), risk="security", why="w"),
        ),
        context=tuple(requests),
        trivial=(),
        summary="s",
    )
    return await gather(ws, change, triage, ToolScope(scope.scope(), 5), redact), change


async def test_a_long_enclosing_function_gives_its_header_and_the_lines_around(ctx_repo: Path) -> None:
    context, _ = await _gather(ctx_repo)
    (item,) = [i for i in context.items if i.kind == "function"]
    assert item.file == REPORT and item.title == "def build_report(rows):: around hunk 1"
    lines = item.text.splitlines()
    assert lines[0].startswith("  142 ") and lines[-1].startswith("  162 ")  # line 152 ± 10
    assert "total_150 = 1500" in item.text
    # db.py's hunk shows its whole two-line function already: nothing added for it
    assert not any(i.file == "services/pipeline/db.py" for i in context.items)


async def test_callers_within_the_scope_with_their_functions_capped_at_ten(ctx_repo: Path) -> None:
    context, _ = await _gather(ctx_repo, ContextRequest(need="callers", symbol="find_user", why="w"))
    callers = [i for i in context.items if i.kind == "callers"]
    assert len(callers) == 10 and all(i.file == USERS for i in callers)  # web/caller.ts is outside the scope
    assert callers[0].title == "call of find_user at line 2 in def handler_0(conn, request):"
    assert (
        callers[0].text == "    1 def handler_0(conn, request):\n    2     return find_user(conn, request.id)"
    )
    assert context.notes == ("callers of find_user: 12 found, the first 10 sent",)


async def test_the_definition_and_no_repeats(ctx_repo: Path) -> None:
    wanted = ContextRequest(need="definition", symbol="find_user", why="w")
    context, _ = await _gather(ctx_repo, wanted, wanted)
    (definition,) = [i for i in context.items if i.kind == "definition"]
    assert definition.file == "services/pipeline/db.py" and definition.text.startswith("    1 def find_user(")


async def test_an_outline_and_lines(ctx_repo: Path) -> None:
    context, _ = await _gather(
        ctx_repo,
        ContextRequest(need="outline", file=USERS, why="w"),
        ContextRequest(need="lines", file=REPORT, from_line=1, to_line=3, why="w"),
    )
    outline = next(i for i in context.items if i.kind == "outline")
    assert outline.text.splitlines()[:2] == [
        "    1 def handler_0(conn, request):",
        "    5 def handler_1(conn, request):",
    ]
    lines = next(i for i in context.items if i.kind == "lines")
    assert lines.title == f"{REPORT} lines 1-3" and len(lines.text.splitlines()) == 3


async def test_what_cannot_be_fetched_is_said_in_the_notes(ctx_repo: Path) -> None:
    context, _ = await _gather(
        ctx_repo,
        ContextRequest(need="outline", file="web/app.ts", why="w"),
        ContextRequest(need="definition", symbol="x;rm -rf", why="w"),
        ContextRequest(need="definition", symbol="no_such_function", why="w"),
        ContextRequest(need="callers", symbol="build_report", why="w"),
        ContextRequest(need="lines", file="services/pipeline/missing.py", from_line=1, to_line=2, why="w"),
        ContextRequest(need="lines", file=REPORT, from_line=1, to_line=1_000, why="w"),
    )
    assert context.notes == (
        "outline of web/app.ts: outside the review scope",
        "definition of 'x;rm -rf': not a name that can be searched",
        "definition of no_such_function: not found in the review scope",
        "callers of build_report: none found in the review scope",
        "lines of services/pipeline/missing.py: no such file at the head commit",
        f"lines of {REPORT}: cut at line 252",
    )


async def test_everything_is_redacted(ctx_repo: Path) -> None:
    context, _ = await _gather(
        ctx_repo,
        ContextRequest(need="callers", symbol="find_user", why="w"),
        redact=lambda s: s.replace("request.id", "[REDACTED]"),
    )
    assert all("request.id" not in i.text for i in context.items)
    assert any("[REDACTED]" in i.text for i in context.items)


def test_the_lines_a_hunk_shows() -> None:
    text = (
        "@@ 1 · def f():\n    1   def f():\n      - x = 1\n    2 + x = 2\n      (the same edit also at: a:3)"
    )
    assert shown_lines(text) == {1, 2}
