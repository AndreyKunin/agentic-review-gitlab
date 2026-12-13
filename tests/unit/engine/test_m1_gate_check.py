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

from ai_review.adapters.config.layering import MrOverrides, effective_config, gate_config, review_config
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
from tests.unit.engine.test_engine_with_emu import FIX_SCENARIO, SCENARIO, rule, tool
from tests.unit.llm.test_adapters_with_emu import _adapter


def configs(rules: str = MONOREPO_RULES, **labels: Any) -> tuple[ReviewConfig, GateConfig]:
    project = validate_project(parse_text(rules.encode(), "ai-review-rules.yaml"))
    effective = effective_config(
        validate_defaults(complete_defaults()), project, MrOverrides.from_mr(labels.get("labels", []))
    )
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
    review, gate = configs(labels=options.pop("labels", []))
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

    # pipeline 2: job Retry on the same commit — the outcome is reused, no model call
    calls = len(llm.state.log)
    again = await gate_check(world, http, llm_http, served, tmp_path)
    assert (again.decision, again.outcome) == (GateDecision.REUSED, GateOutcome.BLOCK) and len(
        llm.state.log
    ) == calls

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


async def test_skip_label_draft_and_older_pipeline(
    world: World,
    http: httpx.AsyncClient,
    llm: Emulator,
    llm_http: httpx.AsyncClient,
    served: str,
    tmp_path: Path,
) -> None:
    skipped = await gate_check(world, http, llm_http, served, tmp_path, labels=["ai-review::skip"])
    assert (skipped.decision, skipped.outcome, skipped.message.text) == (
        GateDecision.SKIPPED,
        GateOutcome.PASS,
        "AI review skipped: this MR has the label ai-review::skip.",
    )
    world.mr.draft = True
    draft = await gate_check(world, http, llm_http, served, tmp_path)
    assert (draft.decision, draft.outcome) == (GateDecision.DRAFT, GateOutcome.BLOCK)
    world.mr.draft = False
    older = await gate_check(world, http, llm_http, served, tmp_path, pipeline_sha="0" * 40)
    assert (older.decision, older.outcome) == (GateDecision.SUPERSEDED, GateOutcome.PASS)
    assert llm.state.log == []  # none of them needed the model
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


async def test_an_on_demand_review_never_blocks(
    world: World,
    http: httpx.AsyncClient,
    llm: Emulator,
    llm_http: httpx.AsyncClient,
    served: str,
    tmp_path: Path,
) -> None:
    result = await gate_check(world, http, llm_http, served, tmp_path, on_demand=True)
    assert (result.outcome, result.verdict) == (GateOutcome.PASS, Verdict.COMMENTED)
    assert result.message.id == "verdict.advisory"
    assert result.published is not None and result.published.state.gate is GateState.NONE  # gate untouched


async def test_review_now_on_a_reviewed_commit_reviews_the_same_range_again(
    world: World,
    http: httpx.AsyncClient,
    llm: Emulator,
    llm_http: httpx.AsyncClient,
    served: str,
    tmp_path: Path,
) -> None:
    """UAT 2026-12-12: "review now" right after the pipeline's review had no diff, and the model rechecked the
    open findings blind. It reviews the range of the review before again (user decision 2026-12-12)."""
    first = await gate_check(world, http, llm_http, served, tmp_path / "1")
    assert first.engine is not None and first.published is not None
    reviewed_from = first.engine.prepared.base_sha
    assert first.published.state.last_reviewed_base == reviewed_from  # kept for the next review
    again = await gate_check(world, http, llm_http, served, tmp_path / "2", on_demand=True)
    assert again.engine is not None and again.published is not None
    assert (again.engine.prepared.kind, again.engine.prepared.base_sha) == ("repeat", reviewed_from)
    assert again.engine.prepared.changed_files == first.engine.prepared.changed_files
    assert again.published.state.last_reviewed_base == reviewed_from
    rerun = await gate_check(world, http, llm_http, served, tmp_path / "3")  # a pipeline rerun: nothing new
    if rerun.engine is not None:  # a gate check may also decide from the state alone
        assert rerun.engine.prepared.kind == "recheck_only"
        assert rerun.published is not None and rerun.published.state.last_reviewed_base == reviewed_from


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


@pytest.mark.parametrize("switch", [{"external_processing_allowed": False}, {"enabled": False}])
async def test_an_on_demand_review_respects_the_project_switches(
    world: World,
    http: httpx.AsyncClient,
    llm: Emulator,
    llm_http: httpx.AsyncClient,
    served: str,
    tmp_path: Path,
    switch: dict[str, bool],
) -> None:
    # test plan F-PROJ-04: a project that forbids external processing is never reviewed, not even by the
    # manual job
    _, gate = configs()
    changed = dataclasses.replace(
        gate,
        enabled=switch.get("enabled", gate.enabled),
        external_processing_allowed=switch.get(
            "external_processing_allowed", gate.external_processing_allowed
        ),
    )
    result = await gate_check(world, http, llm_http, served, tmp_path, on_demand=True, gate=changed)
    assert (result.decision, result.outcome) == (GateDecision.DISABLED, GateOutcome.PASS)
    assert llm.state.log == []  # the code never reached the model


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


def _judging(llm: Emulator, verdict: str, reason: str) -> None:
    """From now on the model judges one resolved thread (R1)."""
    answer = tool("submit_judgments", judgments=[{"id": "R1", "verdict": verdict, "reason": reason}])
    llm.state.load_scenario(Scenario.model_validate({"rules": [rule("replies", answer)]}))


async def test_f_gate_05_a_blocker_resolved_without_a_reason_is_reopened_and_still_blocks(
    world: World, http: httpx.AsyncClient, llm: Emulator, llm_http: httpx.AsyncClient, served: str, tmp_path:
    Path
) -> None:  # fmt: skip
    """User decision 2026-12-09: resolving is no longer accepting; the reviewer asks why (no model call)."""
    first = await gate_check(world, http, llm_http, served, tmp_path)
    assert first.outcome is GateOutcome.BLOCK
    discussion = await _resolve_blocker(world, http, first)
    calls = len(llm.state.log)
    rerun = await gate_check(world, http, llm_http, served, tmp_path)  # same commit
    assert (rerun.outcome, rerun.decision) == (GateOutcome.BLOCK, GateDecision.RE_REVIEW)
    assert len(llm.state.log) == calls  # decided by code
    thread = world.emu.state.discussion(world.mr, discussion)
    assert not thread.notes[0].resolved and ASKED_MARKER in thread.notes[-1].body  # reopened, with a question
    again = await gate_check(world, http, llm_http, served, tmp_path)  # nothing changed since: reused
    assert again.decision is GateDecision.REUSED and again.outcome is GateOutcome.BLOCK


async def test_f_gate_05_a_reason_that_holds_clears_the_gate(
    world: World, http: httpx.AsyncClient, llm: Emulator, llm_http: httpx.AsyncClient, served: str, tmp_path:
    Path
) -> None:  # fmt: skip
    first = await gate_check(world, http, llm_http, served, tmp_path)
    discussion = await _resolve_blocker(world, http, first, "Only an admin script calls this, never a user.")
    _judging(llm, "valid", "An admin-only script is an accepted risk.")
    rerun = await gate_check(world, http, llm_http, served, tmp_path)  # same commit
    assert (rerun.outcome, rerun.decision) == (GateOutcome.PASS, GateDecision.RE_REVIEW)
    judged = [e for e in llm.state.log if "Review step: replies" in str(e["body"])]
    assert len(judged) == 1 and "Only an admin script calls this" in str(judged[0]["body"])
    assert rerun.published is not None and rerun.published.state.gate is GateState.CLEAR
    thread = world.emu.state.discussion(world.mr, discussion)
    assert thread.notes[0].resolved and thread.notes[-1].body.startswith(
        "👍 Accepted: An admin-only script is an accepted risk."
    )
    untouched = await gate_check(world, http, llm_http, served, tmp_path)  # F-GATE-12 still holds
    assert untouched.decision is GateDecision.REUSED and untouched.outcome is GateOutcome.PASS


async def test_a_reply_in_an_open_blocking_thread_is_judged_when_the_same_commit_is_rerun(
    world: World, http: httpx.AsyncClient, llm: Emulator, llm_http: httpx.AsyncClient, served: str, tmp_path:
    Path
) -> None:  # fmt: skip
    """UAT 2026-12-13: a person replied in the open thread of a blocker without resolving it and reran the
    pipeline; the rerun reused *blocked* and never read the reply. A comment is a change like a commit."""
    first = await gate_check(world, http, llm_http, served, tmp_path)
    assert first.outcome is GateOutcome.BLOCK
    reason = "It is a planted fake for the tests."
    discussion = await _resolve_blocker(world, http, first, reason, resolve=False)
    _judging(llm, "valid", "The value is a documented test fake.")
    rerun = await gate_check(world, http, llm_http, served, tmp_path)  # same commit
    assert (rerun.outcome, rerun.decision) == (GateOutcome.PASS, GateDecision.RE_REVIEW)
    judged = [e for e in llm.state.log if "Review step: replies" in str(e["body"])]
    assert len(judged) == 1 and "It is a planted fake for the tests." in str(judged[0]["body"])
    thread = world.emu.state.discussion(world.mr, discussion)
    assert thread.notes[0].resolved and thread.notes[-1].body.startswith("👍 Accepted:")
    calls = len(llm.state.log)
    again = await gate_check(world, http, llm_http, served, tmp_path)  # answered: nothing new
    assert again.decision is GateDecision.REUSED and len(llm.state.log) == calls


async def test_f_gate_05_a_reason_that_does_not_hold_blocks_once_then_the_person_decides(
    world: World, http: httpx.AsyncClient, llm: Emulator, llm_http: httpx.AsyncClient, served: str, tmp_path:
    Path
) -> None:  # fmt: skip
    first = await gate_check(world, http, llm_http, served, tmp_path)
    discussion = await _resolve_blocker(world, http, first, "Not important.")
    _judging(llm, "invalid", "The query still concatenates user input.")
    disputed = await gate_check(world, http, llm_http, served, tmp_path)
    assert disputed.outcome is GateOutcome.BLOCK
    thread = world.emu.state.discussion(world.mr, discussion)
    assert not thread.notes[0].resolved and OBJECTION_MARKER in thread.notes[-1].body
    await _resolve_blocker(world, http, first)  # again, without a word: the person has the last word
    calls = len(llm.state.log)
    final = await gate_check(world, http, llm_http, served, tmp_path)
    assert (final.outcome, final.decision) == (GateOutcome.PASS, GateDecision.RE_REVIEW)
    assert len(llm.state.log) == calls  # not judged again
