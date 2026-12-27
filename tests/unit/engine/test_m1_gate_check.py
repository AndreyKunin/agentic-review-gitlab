"""Milestone M1 (plan step 10): a sample MR reviewed end to end, in process, against both emulators.

gitlab-emu serves the MR (REST in process, git over HTTP for the real clone); llm-emu answers as the model
through the real openai_compatible adapter. The gate check runs like the Tier 1 job: policy, clone, engine,
thread lifecycle, verdict, one batch review and the summary note.
"""

import dataclasses
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from ai_review.adapters.config.layering import effective_config, gate_config, review_config
from ai_review.adapters.config.loader import parse_text
from ai_review.adapters.config.schema import validate_defaults, validate_project
from ai_review.adapters.gitlab.client import GitLabClient
from ai_review.adapters.state.summary_note import SummaryNoteStore
from ai_review.adapters.tools import read_only_tools
from ai_review.adapters.tools.submit_tools import SubmitTool
from ai_review.adapters.workspace.git_workspace import GitWorkspaceFactory
from ai_review.application.review_orchestrator import GateCheckResult, run_gate_check
from ai_review.application.threads import ASKED_MARKER, OBJECTION_MARKER
from ai_review.domain.failures import ReviewStep
from ai_review.domain.findings import FindingState
from ai_review.domain.review_state import GateDecision, GateOutcome, GateState, StateBlockFound
from ai_review.domain.secrets import SecretValue
from ai_review.domain.verdict import Verdict
from ai_review.ports.config import GateConfig, ReviewConfig
from tests.emulators.gitlab_emu.model import Note
from tests.emulators.llm_emu.app import Emulator, create_emulator
from tests.emulators.llm_emu.engine import Scenario
from tests.fixtures.samples import BASE_FILES, MONOREPO_RULES, PLANTED
from tests.support import git_commits
from tests.support.fakes import FakeClock
from tests.support.gitlab_world import TOKENS, World, client_for
from tests.unit.config.helpers import complete_defaults
from tests.unit.engine.test_engine_with_emu import (
    FIX_SCENARIO,
    REPEAT_SCENARIO,
    SCENARIO,
    SCENARIO_AGAIN,
    rule,
    tool,
)
from tests.unit.llm.test_adapters_with_emu import _adapter


def configs(rules: str = MONOREPO_RULES) -> tuple[ReviewConfig, GateConfig]:
    project = validate_project(parse_text(rules.encode(), "ai-review-rules.yaml"))
    effective = effective_config(validate_defaults(complete_defaults()), project)
    return dataclasses.replace(
        review_config(effective), model="qwen", verifier_model="qwen", triage_model="qwen"
    ), gate_config(effective)


@pytest.fixture
def llm() -> Emulator:
    emu = create_emulator()
    emu.state.load_scenario(Scenario.model_validate(SCENARIO))
    return emu


@pytest.fixture
async def llm_http(llm: Emulator) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=llm.api)) as client:
        yield client


async def gate_check(
    world: World,
    http: httpx.AsyncClient,
    llm_http: httpx.AsyncClient,
    served: str,
    work: Path,
    **options: Any,
) -> GateCheckResult:
    gitlab = client_for(http)
    review, gate = configs()
    snapshot = await gitlab.get_merge_request(world.ref)
    return await run_gate_check(
        gitlab=gitlab,
        store=SummaryNoteStore(gitlab),
        workspaces=GitWorkspaceFactory(
            gitlab_url=f"http://{served}", token=SecretValue(TOKENS["bot"]), work_dir=work
        ),
        adapter=_adapter("openai_compatible", llm_http),
        clock=FakeClock(),
        review_config=options.pop("review", review),
        gate_config=options.pop("gate", gate),
        mr_ref=world.ref,
        pipeline_sha=options.pop("pipeline_sha", snapshot.head_sha),
        tool_factory=read_only_tools,
        submission_factory=SubmitTool,
        max_workspace_bytes=options.pop("max_workspace_bytes", 50_000_000),
        reference="job-1",
        **options,
    )


async def note_body(gitlab: GitLabClient, world: World) -> str:
    note = await gitlab.find_summary_note(world.ref)
    assert note is not None
    return note.body


async def test_scenario_again_scripts_a_first_review_and_every_one_after_it(
    world: World,
    http: httpx.AsyncClient,
    llm: Emulator,
    llm_http: httpx.AsyncClient,
    served: str,
    tmp_path: Path,
) -> None:
    # the integration tests that review one MR twice load one script for both (plan T12, 2026-12-24)
    llm.state.load_scenario(Scenario.model_validate(SCENARIO_AGAIN))
    gitlab = client_for(http)
    first = await gate_check(world, http, llm_http, served, tmp_path)
    assert (first.decision, first.outcome) == (GateDecision.FULL_REVIEW, GateOutcome.BLOCK)
    found = {t.finding_id for t in await gitlab.list_bot_threads(world.ref)}
    assert len(found) == 2  # the critical SQL and the high query-string finding
    again = await gate_check(world, http, llm_http, served, tmp_path)
    assert (again.decision, again.outcome) == (GateDecision.RE_REVIEW, GateOutcome.BLOCK)
    assert {t.finding_id for t in await gitlab.list_bot_threads(world.ref)} == found  # nothing new
    assert "**Verdict:** ❌ 1 blocking issue" in await note_body(gitlab, world)


async def test_the_life_of_an_mr(
    world: World,
    http: httpx.AsyncClient,
    llm: Emulator,
    llm_http: httpx.AsyncClient,
    served: str,
    tmp_path: Path,
) -> None:
    gitlab = client_for(http)

    # pipeline 1: first gate check — a full review finds the critical SQL problem
    first = await gate_check(world, http, llm_http, served, tmp_path)
    assert (first.decision, first.outcome, first.verdict) == (
        GateDecision.FULL_REVIEW,
        GateOutcome.BLOCK,
        Verdict.BLOCKED,
    )
    assert first.outcome.exit_code == 1
    assert (
        first.message.text
        == "❌ 1 blocking issue — pipeline failed (gate.mode: blocking, gate.fail_on: critical)"
    )
    threads = {t.finding_id: t for t in await gitlab.list_bot_threads(world.ref)}
    assert len(threads) == 2  # critical SQL + high query-string finding (below this project's fail_on)
    body = await note_body(gitlab, world)
    assert "**Verdict:** ❌ 1 blocking issue" in body and "SQL built by concatenation" in body
    state = (await SummaryNoteStore(gitlab).load(world.ref, list(threads.values()))).state
    assert state is not None and first.engine is not None
    assert (state.gate, state.gate_sha) == (GateState.BLOCKED, first.engine.prepared.head_sha)

    # pipeline 2: job Retry on the same commit — reviewed again, the same range (user decision 2026-12-13:
    # no outcome is reused without the model)
    llm.state.load_scenario(Scenario.model_validate(REPEAT_SCENARIO))
    calls = len(llm.state.log)
    again = await gate_check(world, http, llm_http, served, tmp_path)
    assert (again.decision, again.outcome) == (GateDecision.RE_REVIEW, GateOutcome.BLOCK)
    assert len(llm.state.log) > calls and again.engine is not None
    assert (again.engine.prepared.kind, again.engine.prepared.base_sha) == (
        "repeat",
        first.engine.prepared.base_sha,
    )

    # the developer fixes the query; pipeline 3 re-reviews: the recheck finds it fixed, nothing new is found
    git_commits.commit(
        world.monorepo.repo, "planted", {"services/pipeline/db.py": BASE_FILES["services/pipeline/db.py"]}
    )
    world.emu.state.refresh_head(world.mr)
    llm.state.load_scenario(Scenario.model_validate(FIX_SCENARIO))
    third = await gate_check(world, http, llm_http, served, tmp_path)
    assert (third.decision, third.outcome, third.verdict) == (
        GateDecision.RE_REVIEW,
        GateOutcome.PASS,
        Verdict.COMMENTED,
    )
    assert third.engine is not None and third.engine.prepared.kind == "re_review"
    assert third.published is not None
    saved = third.published.state
    sql = next(i for i, f in saved.findings.items() if f.title == "SQL built by concatenation")
    assert saved.findings[sql].state is FindingState.FIXED
    sql_thread = next(t for t in await gitlab.list_bot_threads(world.ref) if t.finding_id == sql)
    assert sql_thread.resolved and sql_thread.resolved_by_bot
    assert saved.gate is GateState.CLEAR

    # pipeline 4: a later commit brings the problem back. The gate is clear, but new commits are always
    # reviewed (every_push, user decision 2026-12-10) — only the commits since the last review
    assert third.engine is not None
    reviewed = third.engine.prepared.head_sha
    git_commits.commit(
        world.monorepo.repo, "planted", {"services/pipeline/db.py": PLANTED["services/pipeline/db.py"]}
    )
    world.emu.state.refresh_head(world.mr)
    llm.state.load_scenario(Scenario.model_validate(SCENARIO))
    fourth = await gate_check(world, http, llm_http, served, tmp_path)
    assert (fourth.decision, fourth.outcome, fourth.verdict) == (
        GateDecision.RE_REVIEW,
        GateOutcome.BLOCK,
        Verdict.BLOCKED,
    )
    assert fourth.engine is not None
    prepared = fourth.engine.prepared
    assert (prepared.kind, prepared.base_sha) == ("re_review", reviewed)
    assert [f.path for f in prepared.changed_files] == ["services/pipeline/db.py"]
    assert fourth.published is not None and fourth.published.state.gate is GateState.BLOCKED


async def test_a_high_finding_fails_the_pipeline_by_default(
    world: World,
    http: httpx.AsyncClient,
    llm_http: httpx.AsyncClient,
    served: str,
    tmp_path: Path,
) -> None:
    """defect (2026-12-11): the default gate.fail_on was critical, so a confirmed high finding, such as a
    rollback removed from a transaction, left the pipeline green. The same review with the default gate."""
    without_gate = MONOREPO_RULES[: MONOREPO_RULES.index("# the scenarios")]
    _, gate = configs(without_gate)
    result = await gate_check(world, http, llm_http, served, tmp_path, gate=gate)
    assert (result.outcome, result.verdict) == (GateOutcome.BLOCK, Verdict.BLOCKED)
    assert result.message.text == (
        "❌ 2 blocking issues — pipeline failed (gate.mode: blocking, gate.fail_on: high)"
    )


async def test_an_older_pipeline_is_superseded(
    world: World,
    http: httpx.AsyncClient,
    llm: Emulator,
    llm_http: httpx.AsyncClient,
    served: str,
    tmp_path: Path,
) -> None:
    older = await gate_check(world, http, llm_http, served, tmp_path, pipeline_sha="0" * 40)
    assert (older.decision, older.outcome) == (GateDecision.SUPERSEDED, GateOutcome.PASS)
    assert llm.state.log == []  # the newer pipeline reviews
    assert await client_for(http).find_summary_note(world.ref) is None


async def test_a_provider_outage_is_exit_2_and_keeps_the_gate(
    world: World,
    http: httpx.AsyncClient,
    llm: Emulator,
    llm_http: httpx.AsyncClient,
    served: str,
    tmp_path: Path,
) -> None:
    from tests.emulators.llm_emu.engine import Fault

    llm.state.add_faults([Fault.model_validate({"kind": "server_error", "times": 50})])
    result = await gate_check(world, http, llm_http, served, tmp_path)
    assert (result.outcome, result.outcome.exit_code, result.verdict) == (GateOutcome.ERROR, 2, Verdict.ERROR)
    assert result.failure is not None and result.failure.step is not None
    assert result.message.text.startswith(
        "⚠️ AI review could not finish: the model provider (openai_compatible) was unavailable "
        "during step 'triage'"
    )
    body = await note_body(client_for(http), world)
    assert body.splitlines()[-1] == result.message.text  # the MR says what happened
    note = await client_for(http).find_summary_note(world.ref)
    assert note is not None and isinstance(note.state, StateBlockFound)
    assert note.state.state.gate is GateState.NONE


async def test_a_draft_is_reviewed_like_any_mr(
    world: World,
    http: httpx.AsyncClient,
    llm: Emulator,
    llm_http: httpx.AsyncClient,
    served: str,
    tmp_path: Path,
) -> None:
    """User decision 2026-12-13: no special case for drafts (marking ready starts no pipeline)."""
    world.mr.draft = True
    result = await gate_check(world, http, llm_http, served, tmp_path)
    assert (result.decision, result.outcome) == (GateDecision.FULL_REVIEW, GateOutcome.BLOCK)


async def test_a_rerun_on_a_reviewed_commit_reviews_the_same_range_again(
    world: World,
    http: httpx.AsyncClient,
    llm: Emulator,
    llm_http: httpx.AsyncClient,
    served: str,
    tmp_path: Path,
) -> None:
    """UAT 2026-12-12/13: a rerun reused the outcome, or rechecked without the diff, so the model never read
    the code or the people's new replies again. It reviews the range of the review before again."""
    first = await gate_check(world, http, llm_http, served, tmp_path / "1")
    assert first.engine is not None and first.published is not None
    reviewed_from = first.engine.prepared.base_sha
    assert first.published.state.last_reviewed_base == reviewed_from  # kept for the next review
    again = await gate_check(world, http, llm_http, served, tmp_path / "2")
    assert again.engine is not None and again.published is not None
    assert (again.engine.prepared.kind, again.engine.prepared.base_sha) == ("repeat", reviewed_from)
    assert again.engine.prepared.changed_files == first.engine.prepared.changed_files
    assert again.published.state.last_reviewed_base == reviewed_from


# ── what the job does when things go wrong ───────────────────────────────────


async def test_a_partial_review_without_a_blocker_is_exit_2(
    world: World,
    http: httpx.AsyncClient,
    llm: Emulator,
    llm_http: httpx.AsyncClient,
    served: str,
    tmp_path: Path,
) -> None:
    review, _ = configs()
    tiny = dataclasses.replace(review, max_input_tokens=1)  # used up by the first call
    result = await gate_check(world, http, llm_http, served, tmp_path, review=tiny)
    assert (result.outcome, result.verdict) == (GateOutcome.ERROR, Verdict.PARTIAL)
    assert result.failure is not None and result.failure.kind.value == "review_limit"
    # triage was allowed (nothing spent yet); the review was not
    assert result.message.text.startswith("◐ Partial review: the 1-token limit was reached.")
    body = await note_body(client_for(http), world)
    assert "**Verdict:** ◐ Partial review" in body  # published with what it has
    note = await client_for(http).find_summary_note(world.ref)
    assert (
        note is not None
        and isinstance(note.state, StateBlockFound)
        and note.state.state.gate is GateState.NONE
    )


async def test_a_commit_pushed_while_cloning_supersedes_the_check(
    world: World, http: httpx.AsyncClient, llm_http: httpx.AsyncClient, served: str, tmp_path: Path
) -> None:
    from contextlib import asynccontextmanager

    from ai_review.ports.workspace import WorkspaceError, WorkspaceErrorKind

    class Moved:
        @asynccontextmanager
        async def open(self, mr: Any, max_bytes: int) -> AsyncIterator[Any]:
            if mr is not None:  # always: GitLab moved the head after the snapshot
                raise WorkspaceError(WorkspaceErrorKind.HEAD_MOVED, "the MR head is now 1234567")
            yield None  # pragma: no cover

    gitlab = client_for(http)
    review, gate = configs()
    snapshot = await gitlab.get_merge_request(world.ref)
    result = await run_gate_check(
        gitlab=gitlab, store=SummaryNoteStore(gitlab), workspaces=Moved(),
        adapter=_adapter("openai_compatible", llm_http), clock=FakeClock(), review_config=review,
        gate_config=gate, mr_ref=world.ref, pipeline_sha=snapshot.head_sha,
        tool_factory=read_only_tools, submission_factory=SubmitTool, max_workspace_bytes=1,
    )  # fmt: skip
    assert (result.decision, result.outcome) == (GateDecision.SUPERSEDED, GateOutcome.PASS)


async def test_a_failure_goes_on_top_of_the_summary_and_keeps_the_state(
    world: World,
    http: httpx.AsyncClient,
    llm: Emulator,
    llm_http: httpx.AsyncClient,
    served: str,
    tmp_path: Path,
) -> None:
    first = await gate_check(world, http, llm_http, served, tmp_path)
    assert first.outcome is GateOutcome.BLOCK
    git_commits.commit(world.monorepo.repo, "planted", {"services/pipeline/later.py": "x = 1\n"})
    world.emu.state.refresh_head(world.mr)
    failed = await gate_check(
        world, http, llm_http, served, tmp_path, max_workspace_bytes=10
    )  # repository too big
    assert (failed.outcome, failed.decision) == (GateOutcome.ERROR, GateDecision.RE_REVIEW)
    assert failed.failure is not None and failed.failure.kind.value == "workspace_limit"
    body = await note_body(client_for(http), world)
    visible = [line for line in body.splitlines() if not line.startswith("<!-- ai-review:")]
    assert visible[0] == failed.message.text and "---" in visible  # failure first, the last review below
    assert any("SQL built by concatenation" in line for line in visible)
    note = await client_for(http).find_summary_note(world.ref)
    assert (
        note is not None
        and isinstance(note.state, StateBlockFound)
        and note.state.state.gate is GateState.BLOCKED
    )


async def test_a_crashed_review_keeps_the_checkpoint_and_the_next_one_reviews_from_it(
    world: World,
    http: httpx.AsyncClient,
    llm: Emulator,
    llm_http: httpx.AsyncClient,
    served: str,
    tmp_path: Path,
) -> None:
    """The last reviewed commit moves only when a review finishes (it passes or blocks); a review that
    crashes — or a job that is cancelled, which never gets as far — leaves it, so the next review covers
    every commit since (user decision 2026-12-10)."""
    from tests.emulators.llm_emu.engine import Fault

    first = await gate_check(world, http, llm_http, served, tmp_path)
    assert first.outcome is GateOutcome.BLOCK and first.engine is not None
    checkpoint = first.engine.prepared.head_sha
    gitlab = client_for(http)

    async def last_reviewed() -> str | None:
        note = await gitlab.find_summary_note(world.ref)
        assert note is not None and isinstance(note.state, StateBlockFound)
        return note.state.state.last_reviewed_sha

    git_commits.commit(world.monorepo.repo, "planted", {"services/pipeline/later.py": "x = 1\n"})
    world.emu.state.refresh_head(world.mr)
    llm.state.add_faults([Fault.model_validate({"kind": "server_error", "times": 50})])
    crashed = await gate_check(world, http, llm_http, served, tmp_path)
    assert (crashed.decision, crashed.outcome) == (GateDecision.RE_REVIEW, GateOutcome.ERROR)
    assert await last_reviewed() == checkpoint  # not moved

    llm.state.faults.clear()
    head = git_commits.commit(world.monorepo.repo, "planted", {"services/pipeline/later2.py": "y = 2\n"})
    world.emu.state.refresh_head(world.mr)
    llm.state.load_scenario(Scenario.model_validate(SCENARIO))
    after = await gate_check(world, http, llm_http, served, tmp_path)
    assert after.engine is not None
    prepared = after.engine.prepared
    assert (prepared.kind, prepared.base_sha, prepared.head_sha) == ("re_review", checkpoint, head)
    assert {f.path for f in prepared.changed_files} == {
        "services/pipeline/later.py",  # the commit the crashed review did not finish
        "services/pipeline/later2.py",
    }
    assert after.outcome is GateOutcome.BLOCK and await last_reviewed() == head  # a finished review moves it


async def test_gitlab_failing_while_publishing(
    world: World,
    http: httpx.AsyncClient,
    llm: Emulator,
    llm_http: httpx.AsyncClient,
    served: str,
    tmp_path: Path,
) -> None:
    import re

    from tests.emulators.gitlab_emu.state import Fault as GitLabFault

    world.emu.state.faults.append(
        GitLabFault(method="POST", path=re.compile("draft_notes$"), status=503, remaining=50)
    )
    result = await gate_check(world, http, llm_http, served, tmp_path)
    assert (result.outcome, result.verdict) == (GateOutcome.ERROR, Verdict.ERROR)
    assert result.failure is not None and (result.failure.kind.value, result.failure.step) == (
        "gitlab_unavailable",
        ReviewStep.PUBLISH,
    )


async def test_a_failing_review_names_its_step(
    world: World,
    http: httpx.AsyncClient,
    llm: Emulator,
    llm_http: httpx.AsyncClient,
    served: str,
    tmp_path: Path,
) -> None:
    from tests.emulators.llm_emu.engine import Fault

    llm.state.add_faults(
        [
            Fault.model_validate(
                {"kind": "auth", "match": {"system_contains": "Review step: review"}, "times": 5}
            )
        ]
    )
    result = await gate_check(world, http, llm_http, served, tmp_path)
    assert result.failure is not None and result.failure.kind.value == "misconfigured"
    assert result.failure.step is ReviewStep.REVIEW and result.failure.batch is None  # one conversation
    assert result.message.text == "⚠️ AI review is misconfigured: openai_compatible rejected the credentials."


async def _resolve_blocker(
    world: World, http: httpx.AsyncClient, first: GateCheckResult, reason: str = "", *, resolve: bool = True
) -> str:
    """A person (dev) resolves the critical finding's thread (unless ``resolve`` is false), replying
    ``reason`` first when given; returns its discussion id."""
    assert first.published is not None
    criticals = {i for i, f in first.published.state.findings.items() if f.severity.value == "critical"}
    critical = next(
        t for t in await client_for(http).list_bot_threads(world.ref) if t.finding_id in criticals
    )
    dev = next(u for u in world.emu.state.users.values() if u.username == "dev")
    discussion = world.emu.state.discussion(world.mr, critical.discussion_id)
    if reason:
        world.emu.state.reply(discussion, Note(id=world.emu.state.ids.next("note"), body=reason, author=dev))
    if resolve:
        discussion.set_resolved(True, dev)
    return critical.discussion_id


def _rerun_script(llm: Emulator, verdict: str = "", reason: str = "") -> None:
    """The next run reviews the same range again (REPEAT_SCENARIO: nothing new) and, with ``verdict``, judges
    one thread (R1)."""
    rules = list(REPEAT_SCENARIO["rules"])
    if verdict:
        answer = tool("submit_judgments", judgments=[{"id": "R1", "verdict": verdict, "reason": reason}])
        rules.append(rule("replies", answer))
    llm.state.load_scenario(Scenario.model_validate({"rules": rules}))


def _judged(llm: Emulator, since: int = 0) -> list[Any]:
    return [e for e in llm.state.log[since:] if "Review step: replies" in str(e["body"])]


async def test_f_gate_05_a_blocker_resolved_without_a_reason_is_reopened_and_still_blocks(
    world: World, http: httpx.AsyncClient, llm: Emulator, llm_http: httpx.AsyncClient, served: str, tmp_path:
    Path
) -> None:  # fmt: skip
    """User decision 2026-12-09: resolving is no longer accepting; the reviewer asks why (no judging call)."""
    first = await gate_check(world, http, llm_http, served, tmp_path)
    assert first.outcome is GateOutcome.BLOCK
    discussion = await _resolve_blocker(world, http, first)
    _rerun_script(llm)
    calls = len(llm.state.log)
    rerun = await gate_check(world, http, llm_http, served, tmp_path)  # same commit
    assert (rerun.outcome, rerun.decision) == (GateOutcome.BLOCK, GateDecision.RE_REVIEW)
    assert _judged(llm, calls) == []  # asked by code
    thread = world.emu.state.discussion(world.mr, discussion)
    assert not thread.notes[0].resolved and ASKED_MARKER in thread.notes[-1].body  # reopened, with a question
    notes = len(thread.notes)
    again = await gate_check(world, http, llm_http, served, tmp_path)  # reviewed again, still blocked
    assert again.decision is GateDecision.RE_REVIEW and again.outcome is GateOutcome.BLOCK
    assert len(world.emu.state.discussion(world.mr, discussion).notes) == notes  # not asked twice


async def test_f_gate_05_a_reason_that_holds_clears_the_gate(
    world: World, http: httpx.AsyncClient, llm: Emulator, llm_http: httpx.AsyncClient, served: str, tmp_path:
    Path
) -> None:  # fmt: skip
    first = await gate_check(world, http, llm_http, served, tmp_path)
    discussion = await _resolve_blocker(world, http, first, "Only an admin script calls this, never a user.")
    _rerun_script(llm, "valid", "An admin-only script is an accepted risk.")
    rerun = await gate_check(world, http, llm_http, served, tmp_path)  # same commit
    assert (rerun.outcome, rerun.decision) == (GateOutcome.PASS, GateDecision.RE_REVIEW)
    judged = _judged(llm)
    assert len(judged) == 1 and "Only an admin script calls this" in str(judged[0]["body"])
    assert rerun.published is not None and rerun.published.state.gate is GateState.CLEAR
    thread = world.emu.state.discussion(world.mr, discussion)
    assert thread.notes[0].resolved and thread.notes[-1].body.startswith(
        "👍 Accepted: An admin-only script is an accepted risk."
    )
    calls = len(llm.state.log)
    untouched = await gate_check(world, http, llm_http, served, tmp_path)  # answered: not judged again
    assert untouched.outcome is GateOutcome.PASS and _judged(llm, calls) == []


async def test_a_reply_in_an_open_blocking_thread_is_judged_when_the_same_commit_is_rerun(
    world: World, http: httpx.AsyncClient, llm: Emulator, llm_http: httpx.AsyncClient, served: str, tmp_path:
    Path
) -> None:  # fmt: skip
    """UAT 2026-12-13: a person replied in the open thread of a blocker without resolving it and reran the
    pipeline; the rerun reused *blocked* and never read the reply."""
    first = await gate_check(world, http, llm_http, served, tmp_path)
    assert first.outcome is GateOutcome.BLOCK
    reason = "It is a planted fake for the tests."
    discussion = await _resolve_blocker(world, http, first, reason, resolve=False)
    _rerun_script(llm, "valid", "The value is a documented test fake.")
    rerun = await gate_check(world, http, llm_http, served, tmp_path)  # same commit
    assert (rerun.outcome, rerun.decision) == (GateOutcome.PASS, GateDecision.RE_REVIEW)
    judged = _judged(llm)
    assert len(judged) == 1 and "It is a planted fake for the tests." in str(judged[0]["body"])
    thread = world.emu.state.discussion(world.mr, discussion)
    assert thread.notes[0].resolved and thread.notes[-1].body.startswith("👍 Accepted:")
    calls = len(llm.state.log)
    again = await gate_check(world, http, llm_http, served, tmp_path)  # answered: nothing new to judge
    assert again.outcome is GateOutcome.PASS and _judged(llm, calls) == []


async def test_f_gate_05_a_reason_that_does_not_hold_blocks_once_then_the_person_decides(
    world: World, http: httpx.AsyncClient, llm: Emulator, llm_http: httpx.AsyncClient, served: str, tmp_path:
    Path
) -> None:  # fmt: skip
    first = await gate_check(world, http, llm_http, served, tmp_path)
    discussion = await _resolve_blocker(world, http, first, "Not important.")
    _rerun_script(llm, "invalid", "The query still concatenates user input.")
    disputed = await gate_check(world, http, llm_http, served, tmp_path)
    assert disputed.outcome is GateOutcome.BLOCK
    thread = world.emu.state.discussion(world.mr, discussion)
    assert not thread.notes[0].resolved and OBJECTION_MARKER in thread.notes[-1].body
    await _resolve_blocker(world, http, first)  # again, without a word: the person has the last word
    calls = len(llm.state.log)
    final = await gate_check(world, http, llm_http, served, tmp_path)
    assert (final.outcome, final.decision) == (GateOutcome.PASS, GateDecision.RE_REVIEW)
    assert _judged(llm, calls) == []  # not judged again
