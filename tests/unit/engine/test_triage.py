"""U-triage (plan R3; design §4.3 step 2): one call over the change map, and code's checks of the answer."""

import dataclasses
from pathlib import Path

import pytest

from ai_review.application.steps.filter import filter_and_compress
from ai_review.application.steps.model import (
    CompressedChange,
    CompressedHunk,
    FileSummary,
    PreparedReview,
    Shown,
    TriageSubmission,
    UsageData,
)
from ai_review.application.steps.prepare import prepare
from ai_review.application.steps.triage import check, may_be_trivial, triage
from tests.support.scripted import ScriptedAdapter, submitting
from tests.unit.engine.conftest import MakeContext, sample_config, workspace

DB = "services/pipeline/db.py"
ROUTES = "services/pipeline/routes/exports.py"
EXPORT = "services/pipeline/export.py"
MIGRATION = "services/pipeline/migrations/0002_exports.py"


async def _planted(repo: Path) -> tuple[PreparedReview, CompressedChange]:
    ws = workspace(repo)
    prepared = (
        await prepare(workspace=ws, ignore=(), full=False, state=None, threads=(), secret_report=None)
    ).review
    return prepared, await filter_and_compress(ws, prepared, lambda s: s)


ANSWER = {
    "affected": [],
    "excluded": [{"component": "frontend", "reason": "does not use the pipeline"}],
    "focus": [
        {"file": DB, "hunks": [1, 9], "risk": "correctness", "why": "query built from input"},
        {"file": ROUTES, "risk": "security", "why": "identity from the query string"},
        {"file": "services/pipeline/nowhere.py", "risk": "other", "why": "invented"},
    ],
    "context": [{"need": "callers", "symbol": "find_user", "why": "its input reaches SQL"}],
    "trivial": [{"file": EXPORT, "why": "just logging"}, {"file": "docs/**", "why": "no docs changed"}],
    "summary": "Adds exports with a migration; changes how users are looked up.",
}


async def test_triage_reads_the_change_map_not_the_code(make_context: MakeContext, repo: Path) -> None:
    prepared, change = await _planted(repo)
    adapter = ScriptedAdapter(submitting("submit_triage", **ANSWER))
    config = dataclasses.replace(sample_config(), triage_model="small-model")
    result = await triage(
        make_context(adapter, config=config), prepared, change, mr_text="Exports\n\nAdds CSV"
    )
    (request,) = adapter.requests
    assert request.system.startswith("Review step: triage\n") and request.model == "small-model"
    assert [t.name for t in request.tools] == ["submit_triage"]
    assert "linter rule" in request.system and "never spend attention on them" in request.system
    text = request.messages[0].text
    assert "## Merge request\nExports\n\nAdds CSV" in text
    assert f"M {DB}  +1 -1  Python · def find_user(conn, user_id):" in text  # the change map
    assert "SELECT" not in text  # no code
    assert "- data-pipeline: services/pipeline/**; depends on shared-schemas" in text
    assert result.usage == UsageData(input_tokens=100, output_tokens=10)
    assert result.summary == "Adds exports with a migration; changes how users are looked up."
    assert result.context[0].symbol == "find_user" and result.context[0].need == "callers"


async def test_code_checks_and_orders_the_answer(make_context: MakeContext, repo: Path) -> None:
    prepared, change = await _planted(repo)
    result = await triage(
        make_context(ScriptedAdapter(submitting("submit_triage", **ANSWER))), prepared, change
    )
    assert [(f.file, f.risk, f.hunks) for f in result.focus] == [
        (ROUTES, "security", (1,)),  # security first; no hunks named = all
        (DB, "correctness", (1,)),  # hunk 9 does not exist
        (EXPORT, "other", (1,)),  # marked trivial, but it changes code
        (MIGRATION, "other", (1,)),  # not classified
    ]
    assert result.trivial == ()
    assert result.corrections == (
        f"{EXPORT}: marked trivial but changes code — read closely",
        "docs/**: marked trivial but matches no changed file",
        f"{DB}: hunk numbers that do not exist were dropped",
        "services/pipeline/nowhere.py: in focus but not a changed file — left out",
        f"{MIGRATION}: not classified by triage — read closely",
    )
    assert [c.component for c in result.scope.affected] == ["data-pipeline"]  # the component map's rule
    assert {c.component for c in result.scope.excluded} >= {"frontend"}


async def test_no_changes_means_no_call(make_context: MakeContext, repo: Path) -> None:
    prepared, _ = await _planted(repo)
    adapter = ScriptedAdapter(submitting("submit_triage", **ANSWER))
    result = await triage(make_context(adapter), prepared, CompressedChange(files=(), filtered=()))
    assert adapter.requests == [] and result.focus == () and result.summary == "No changes to review."


async def test_an_invalid_context_request_goes_back_to_the_model(
    make_context: MakeContext, repo: Path
) -> None:
    prepared, change = await _planted(repo)
    bad = {**ANSWER, "context": [{"need": "callers", "why": "no symbol"}]}
    adapter = ScriptedAdapter(submitting("submit_triage", **bad), submitting("submit_triage", **ANSWER))
    result = await triage(make_context(adapter), prepared, change)
    assert len(adapter.requests) == 2 and "callers needs a symbol" in str(adapter.requests[1].messages[-1])
    assert result.context[0].symbol == "find_user"


def _summary(path: str, *lines: str, shown: Shown = "diff", test: bool = False) -> FileSummary:
    text = "\n".join(["@@ 1", *lines])
    hunk = CompressedHunk(number=1, text=text, first_changed_line=1)
    return FileSummary(
        path=path, old_path=None, change="modified", added_lines=1, removed_lines=1, language="", test=test,
        functions=(), shown=shown, hunks=(hunk,),
    )  # fmt: skip


@pytest.mark.parametrize(
    ("summary", "trivial"),
    [
        (_summary("docs/guide.md", "    1 + text"), True),
        (_summary("CHANGELOG", "    1 + text"), True),
        (_summary("web/Legacy.java", shown="whitespace_only"), True),
        (_summary("web/a.ts", shown="renamed"), True),
        (_summary("tests/test_db.py", "    1 + assert x", test=True), True),
        (_summary("app.py", "      - # old comment", "    1 + # new comment", "    2 + "), True),
        (_summary("app.py", "      - x = 1", "    1 + x = 2"), False),
        (_summary("app.py", "    1 + x = 2  # a comment after code"), False),
        (_summary("app.py", shown="map_only"), False),  # too big to judge: read closely
    ],
)
def test_what_may_be_trivial(summary: FileSummary, trivial: bool) -> None:
    assert may_be_trivial(summary) is trivial


def test_repeated_focus_entries_are_merged_with_the_higher_risk() -> None:
    hunks = tuple(
        CompressedHunk(number=n, text=f"@@ {n}\n    {n} + x = {n}", first_changed_line=n) for n in (1, 2)
    )
    change = CompressedChange(
        files=(
            FileSummary(
                path="a.py",
                old_path=None,
                change="modified",
                added_lines=2,
                removed_lines=0,
                language="Python",
                test=False,
                functions=(),
                shown="diff",
                hunks=hunks,
            ),
        ),
        filtered=(),
    )
    submitted = TriageSubmission.model_validate(
        {
            "affected": [], "excluded": [], "context": [], "trivial": [], "summary": "s",
            "focus": [
                {"file": "a.py", "hunks": [1], "risk": "other", "why": "first"},
                {"file": "a.py", "hunks": [2], "risk": "security", "why": "second"},
            ],
        }
    )  # fmt: skip
    ((merged,), trivial, corrections) = check(submitted, change)
    assert (merged.hunks, merged.risk, merged.why) == ((1, 2), "security", "first")
    assert trivial == () and corrections == ()


async def test_triage_then_context_on_the_planted_mr(make_context: MakeContext, repo: Path) -> None:
    """Plan R3 *done when*: the planted problems' hunks are focus, and context gathering returns what they
    need (here the definition of find_user and the outline of the route file)."""
    from ai_review.application.steps.context import gather
    from ai_review.domain.scope import ToolScope

    prepared, change = await _planted(repo)
    answer = {
        **ANSWER,
        "focus": [
            {"file": DB, "risk": "security", "why": "SQL built from input"},
            {"file": ROUTES, "risk": "security", "why": "identity from the query string"},
            {"file": MIGRATION, "risk": "correctness", "why": "NOT NULL without default"},
            {"file": EXPORT, "risk": "correctness", "why": "swallowed exception"},
        ],
        "context": [
            {"need": "definition", "symbol": "find_user", "why": "its query"},
            {"need": "outline", "file": ROUTES, "why": "the route"},
        ],
        "trivial": [],
    }
    context = make_context(ScriptedAdapter(submitting("submit_triage", **answer)))
    result = await triage(context, prepared, change)
    assert {f.file for f in result.focus} == {DB, ROUTES, MIGRATION, EXPORT} and result.corrections == ()
    gathered = await gather(
        context.workspace, change, result, ToolScope(result.scope.scope(), 5), lambda s: s
    )
    kinds = {(i.kind, i.file) for i in gathered.items}
    assert ("definition", DB) in kinds and ("outline", ROUTES) in kinds
    assert gathered.notes == ()
