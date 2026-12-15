"""A re-review reads only what changed since the last review, plus the open findings with the MR's change
around them (user decision 2026-12-09): the target branch merged into the MR is left out, each open finding
brings its hunk (or the code at the head), and the review's first message says it is a re-review."""

from pathlib import Path

from ai_review.application.steps.context import FINDING_LINES, finding_context, gather
from ai_review.application.steps.model import ContextItem, GatheredContext, OpenFinding, PreparedReview
from ai_review.application.steps.prepare import prepare
from ai_review.application.steps.review import first_message
from ai_review.domain.scope import Scope, ToolScope
from ai_review.domain.secrets import Redactor
from tests.support import git_commits
from tests.unit.engine.conftest import workspace
from tests.unit.engine.test_prepare import review_state
from tests.unit.engine.test_whole_review import GATHERED, _change, _triage


async def _re_review(repo: Path, head: str = "planted") -> PreparedReview:
    last = git_commits.sha_of(repo, "refs/heads/planted")
    git_commits.commit(repo, "planted", {"services/pipeline/later.py": "x = 1\n"})
    prepared = await prepare(
        workspace=workspace(repo, head), ignore=(), full=False, state=review_state(last), threads=(),
        secret_report=None,
    )  # fmt: skip
    assert prepared.review.kind == "re_review"
    return prepared.review


def _open(file: str, line: int | None, n: int = 1) -> OpenFinding:
    return OpenFinding(
        id=f"F-0000000{n}", severity="critical", file=file, line=line, title=f"Problem {n}", key="security",
        evidence="x", has_thread=True,
    )  # fmt: skip


# ── the range: the MR's own changes since the last review ────────────────────


async def test_a_merged_target_branch_is_not_reviewed_again(repo: Path) -> None:
    last = git_commits.sha_of(repo, "refs/heads/planted")
    git_commits.commit(repo, "main", {"docs/from_main.md": "news\n", "services/web/app.py": "y = 2\n"})
    git_commits.merge(
        repo, "planted", "main", {"docs/from_main.md": "news\n", "services/web/app.py": "y = 2\n"}
    )
    git_commits.commit(repo, "planted", {"services/pipeline/later.py": "x = 1\n"})
    prepared = (
        await prepare(
            workspace=workspace(repo),
            ignore=(),
            full=False,
            state=review_state(last),
            threads=(),
            secret_report=None,
        )
    ).review
    assert prepared.kind == "re_review" and prepared.base_sha == last
    assert [f.path for f in prepared.changed_files] == ["services/pipeline/later.py"]  # the MR's own commit
    assert prepared.from_target == ("docs/from_main.md", "services/web/app.py")


async def test_a_first_review_has_nothing_from_the_target(repo: Path) -> None:
    prepared = (
        await prepare(
            workspace=workspace(repo), ignore=(), full=False, state=None, threads=(), secret_report=None
        )
    ).review
    assert prepared.kind == "full" and prepared.from_target == ()


# ── the open findings' code ──────────────────────────────────────────────────


async def test_an_open_finding_comes_with_the_mrs_change_around_it(repo: Path) -> None:
    prepared = await _re_review(repo)
    prepared = prepared.model_copy(update={"open_findings": (_open("services/pipeline/db.py", 2),)})
    (item,) = await finding_context(workspace(repo), prepared, Redactor())
    assert item.kind == "finding" and item.file == "services/pipeline/db.py"
    assert item.title == "open finding F-00000001 [critical] Problem 1 — services/pipeline/db.py:2"
    assert item.text.startswith("The merge request's change here:\n@@ ")
    assert "    2 + " in item.text and "user_id" in item.text  # the planted line, from merge_base..head
    assert "later.py" not in item.text  # the new commit is the review's, not the finding's


async def test_an_unchanged_line_comes_as_the_code_at_the_head(repo: Path) -> None:
    prepared = await _re_review(repo)
    readme = _open("README.md", 1, 2)  # a file the MR does not change
    gone = _open("services/pipeline/removed.py", 3, 3)
    prepared = prepared.model_copy(update={"open_findings": (readme, gone)})
    first, second = await finding_context(workspace(repo), prepared, Redactor())
    assert first.text.startswith("The code at the head (the MR did not change this line):\n    1 ")
    assert second.text == "(the file is not in the head commit)"


async def test_a_finding_without_a_line_brings_all_its_hunks_cut_to_the_limit(repo: Path) -> None:
    git_commits.commit(
        repo, "planted", {"services/pipeline/long.py": "".join(f"v{n} = {n}\n" for n in range(400))}
    )
    prepared = await _re_review(repo)
    prepared = prepared.model_copy(update={"open_findings": (_open("services/pipeline/long.py", None),)})
    (item,) = await finding_context(workspace(repo), prepared, Redactor())
    assert item.title.endswith("— services/pipeline/long.py") and item.text.endswith("\n(cut)")
    assert len(item.text.splitlines()) == 1 + FINDING_LINES + 1  # the heading, the limit, "(cut)"


async def test_secrets_in_a_findings_code_are_redacted(repo: Path) -> None:
    from ai_review.domain.secrets import FoundSecret, SecretValue

    secret = FoundSecret(rule="Q", file="x", line=1, commit=None, value=SecretValue("user_id + "))
    prepared = await _re_review(repo)
    prepared = prepared.model_copy(update={"open_findings": (_open("services/pipeline/db.py", 2),)})
    (item,) = await finding_context(workspace(repo), prepared, Redactor([secret]))
    assert "user_id + " not in item.text and "[REDACTED: Q]" in item.text


async def test_a_full_review_and_one_without_open_findings_bring_none(repo: Path) -> None:
    prepared = await _re_review(repo)
    assert await finding_context(workspace(repo), prepared, Redactor()) == ()  # nothing open
    full = prepared.model_copy(
        update={"kind": "full", "open_findings": (_open("services/pipeline/db.py", 2),)}
    )
    assert await finding_context(workspace(repo), full, Redactor()) == ()  # the whole MR is read anyway


async def test_gather_returns_the_findings_apart_from_the_context(repo: Path) -> None:
    prepared = await _re_review(repo)
    prepared = prepared.model_copy(update={"open_findings": (_open("services/pipeline/db.py", 2),)})
    change = _change(("services/pipeline/later.py", 1))
    scope = ToolScope(Scope(affected=(), excluded=(), changed_files=frozenset()), 0)
    gathered = await gather(workspace(repo), change, _triage(), scope, Redactor(), prepared)
    assert [f.kind for f in gathered.findings] == ["finding"]
    assert all(i.kind != "finding" for i in gathered.items)


# ── the first message ────────────────────────────────────────────────────────


def _finding_item(text: str = "The merge request's change here:\n    2 + bad()") -> ContextItem:
    return ContextItem(kind="finding", file="db.py", title="open finding F-00000001 [critical] SQL — db.py:2",
                       text=text)  # fmt: skip


async def test_a_re_reviews_first_message_says_so_and_shows_the_findings(repo: Path) -> None:
    prepared = await _re_review(repo)
    gathered = GATHERED.model_copy(update={"findings": (_finding_item(),)})
    message, _ = first_message(_triage(("a.py", "other")), _change(("a.py", 2)), gathered, 10_000, prepared)
    titles = [line for line in message.splitlines() if line.startswith("## ")]
    assert titles == [
        "## Re-review",
        "## What the merge request does",
        "## Changes to read closely, riskiest first",
        "## Open findings of earlier reviews, with the merge request's change around them",
        "## Code these changes depend on",
        "## Not found",
        "## Every change since the last review",
    ]
    assert f"only those since the last review (commit {prepared.base_sha[:8]})" in message
    assert "do not report them again" in message and "Fetch any other code you need with the tools" in message
    assert "### open finding F-00000001 [critical] SQL — db.py:2\nThe merge request's change here:" in message


def test_a_full_reviews_first_message_is_unchanged() -> None:
    message, _ = first_message(_triage(("a.py", "other")), _change(("a.py", 2)), GATHERED, 10_000)
    assert "## Re-review" not in message and "## Every change of the merge request" in message


async def test_findings_count_against_the_budget_before_other_context(repo: Path) -> None:
    prepared = await _re_review(repo)
    big = _finding_item("x" * 4_000)  # ~1 000 tokens
    gathered = GatheredContext(items=GATHERED.items, findings=(_finding_item(), big))
    message, _ = first_message(_triage(("a.py", "other")), _change(("a.py", 2)), gathered, 300, prepared)
    assert "    2 + bad()" in message and "x" * 4_000 not in message  # the one that fits
    assert "### definition of f — lib.py" in message  # smaller context still fills the room left


# ── files a partial review left unread (user decision 2026-12-09) ────────────


def _state_with_unread(last: str, *unread: str):  # type: ignore[no-untyped-def]
    from ai_review.domain.review_state import GateState, ReviewState

    return ReviewState(
        gate=GateState.BLOCKED, gate_sha=last, last_reviewed_sha=last, findings={}, unread=unread
    )


async def _prepared(repo: Path, state):  # type: ignore[no-untyped-def]
    return await prepare(
        workspace=workspace(repo), ignore=(), full=False, state=state, threads=(), secret_report=None
    )


async def test_unread_files_come_back_with_their_whole_mr_diff(repo: Path) -> None:
    from ai_review.application.steps.filter import filter_and_compress

    last = git_commits.sha_of(repo, "refs/heads/planted")
    git_commits.commit(repo, "planted", {"services/pipeline/later.py": "x = 1\n"})
    unread = ("services/pipeline/export.py", "services/pipeline/gone.py")  # the second is not in the MR
    prepared = (await _prepared(repo, _state_with_unread(last, *unread))).review
    assert prepared.kind == "re_review" and prepared.carried == ("services/pipeline/export.py",)
    assert sorted(f.path for f in prepared.changed_files) == [
        "services/pipeline/export.py", "services/pipeline/later.py"
    ]  # fmt: skip
    assert prepared.base_of("services/pipeline/export.py") == prepared.merge_base
    assert prepared.base_of("services/pipeline/later.py") == last
    change = await filter_and_compress(workspace(repo), prepared, Redactor())
    export = next(f for f in change.files if f.path == "services/pipeline/export.py")
    assert export.hunks and "+" in export.hunks[0].text  # the MR's change of it, from the merge base


async def test_unread_files_are_read_on_the_same_commit_too(repo: Path) -> None:
    head = git_commits.sha_of(repo, "refs/heads/planted")
    prepared = (await _prepared(repo, _state_with_unread(head, "services/pipeline/export.py"))).review
    assert prepared.kind == "re_review"  # the files left to read, not the last range again
    assert [f.path for f in prepared.changed_files] == ["services/pipeline/export.py"]
    nothing = (await _prepared(repo, _state_with_unread(head))).review
    assert nothing.kind == "repeat"  # nothing left: the last range again (2026-12-13)


async def test_a_partial_review_records_what_it_could_not_read_and_the_next_one_reads_it(repo: Path) -> None:
    from ai_review.adapters.tools import read_only_tools
    from ai_review.adapters.tools.submit_tools import SubmitTool
    from ai_review.application.review_orchestrator import run_whole_review
    from tests.support.fakes import FakeClock
    from tests.support.scripted import ScriptedAdapter
    from tests.unit.engine.conftest import sample_config
    from tests.unit.engine.test_review_steps import _routes

    async def run(state, budget: int):  # type: ignore[no-untyped-def]
        return await run_whole_review(
            config=sample_config(max_review_diff_tokens=budget), adapter=ScriptedAdapter(routes=_routes()),
            workspace=workspace(repo), clock=FakeClock(), tool_factory=read_only_tools,
            submission_factory=SubmitTool, state=state,
        )  # fmt: skip

    first = await run(None, 1)  # nothing fits: every file is left unread
    assert first.review is not None and first.unread == first.review.not_read and len(first.unread) == 4
    head = first.prepared.head_sha
    second = await run(_state_with_unread(head, *first.unread), 100_000)
    assert second.prepared.kind == "re_review" and set(second.prepared.carried) == set(first.unread)
    assert second.unread == ()  # all read this time: nothing left for the next review
