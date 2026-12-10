"""Binary files in the merge request are critical findings that block (user decision 2026-12-09): found by
code in the reviewed range, confirmed without the model, rechecked by code, and a blocker for the gate."""

from pathlib import Path

from ai_review.adapters.tools import read_only_tools
from ai_review.adapters.tools.submit_tools import SubmitTool
from ai_review.application.review_orchestrator import run_whole_review
from ai_review.application.steps.prepare import BINARY_KEY, binary_finding, prepare
from ai_review.domain.findings import FindingState, Severity
from ai_review.domain.fingerprints import FindingId
from ai_review.domain.review_state import GateState, ReviewState, TrackedFinding
from tests.support import git_commits
from tests.support.fakes import FakeClock
from tests.support.scripted import ScriptedAdapter
from tests.unit.engine.conftest import sample_config, workspace
from tests.unit.engine.test_review_steps import _routes

PNG = "\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x01"  # a NUL byte: git counts it as binary


async def _prepare(repo: Path, state: ReviewState | None = None):  # type: ignore[no-untyped-def]
    return await prepare(
        workspace=workspace(repo), ignore=(), full=False, state=state, threads=(), secret_report=None
    )


def test_a_binary_files_finding_is_critical_has_no_line_and_a_stable_id() -> None:
    finding = binary_finding("assets/logo.png")
    assert (finding.severity, finding.category, finding.file, finding.line) == (
        "critical", BINARY_KEY, "assets/logo.png", None
    )  # fmt: skip
    assert finding.title == "Binary file in the merge request: logo.png"
    assert finding.id == binary_finding("assets/logo.png").id != binary_finding("assets/other.png").id
    assert "reply why in this thread and resolve it" in (finding.suggestion or "")


async def test_binary_files_the_mr_adds_or_changes_are_found(repo: Path) -> None:
    git_commits.commit(
        repo, "planted", {"assets/logo.png": PNG, "tools/run.bin": PNG + "x", "notes.txt": "text\n"}
    )
    prepared = await _prepare(repo)
    assert [f.file for f in prepared.binary_findings] == ["assets/logo.png", "tools/run.bin"]


async def test_a_deleted_binary_and_text_files_are_not_findings(repo: Path) -> None:
    git_commits.commit(repo, "main", {"old.bin": PNG})  # on the target: the MR's base has it
    git_commits.branch_from(repo, "planted", "refs/heads/main")
    git_commits.commit(repo, "planted", {"old.bin": None, "a.py": "x = 1\n"})
    assert (await _prepare(repo)).binary_findings == ()


async def test_a_re_review_finds_only_binaries_of_the_new_commits(repo: Path) -> None:
    git_commits.commit(repo, "planted", {"assets/first.png": PNG})
    last = git_commits.sha_of(repo, "refs/heads/planted")
    git_commits.commit(repo, "planted", {"assets/second.png": PNG + "2"})
    state = ReviewState(gate=GateState.BLOCKED, gate_sha=last, last_reviewed_sha=last, findings={})
    assert [f.file for f in (await _prepare(repo, state)).binary_findings] == ["assets/second.png"]


async def _run(repo: Path, adapter: ScriptedAdapter, state: ReviewState | None = None):  # type: ignore[no-untyped-def]
    return await run_whole_review(
        config=sample_config(), adapter=adapter, workspace=workspace(repo), clock=FakeClock(),
        tool_factory=read_only_tools, submission_factory=SubmitTool, state=state,
    )  # fmt: skip


async def test_the_review_confirms_a_binary_without_asking_the_model(repo: Path) -> None:
    git_commits.commit(repo, "planted", {"assets/logo.png": PNG})
    adapter = ScriptedAdapter(routes=_routes())
    result = await _run(repo, adapter)
    binary = next(f for f in result.verify.confirmed if f.category == BINARY_KEY)
    assert (binary.file, binary.severity, binary.source) == ("assets/logo.png", "critical", "binary files")
    assert all(
        "Binary file in the merge request" not in str(r.messages) for r in adapter.step_requests("verify")
    )


def _tracked_binary(path: str) -> tuple[FindingId, TrackedFinding]:
    """An open binary finding, summary-only: a thread the state names but the MR lacks counts as deleted."""
    data = binary_finding(path)
    tracked = TrackedFinding(
        severity=Severity.CRITICAL, state=FindingState.OPEN, file=path, line=None, title=data.title,
        key=BINARY_KEY, evidence=data.evidence, has_thread=False, state_changed_sha=None,
    )  # fmt: skip
    return FindingId(data.id), tracked


async def test_an_open_binary_finding_is_rechecked_by_code(repo: Path) -> None:
    git_commits.commit(repo, "planted", {"assets/logo.png": PNG, "assets/gone.png": PNG + "g"})
    last = git_commits.sha_of(repo, "refs/heads/planted")
    git_commits.commit(repo, "planted", {"assets/gone.png": None, "notes.txt": "x\n"})
    findings = dict([_tracked_binary("assets/logo.png"), _tracked_binary("assets/gone.png")])
    state = ReviewState(gate=GateState.BLOCKED, gate_sha=last, last_reviewed_sha=last, findings=findings)
    adapter = ScriptedAdapter(routes=_routes())
    result = await _run(repo, adapter, state)
    statuses = {r.id: (r.status, r.reason) for r in result.verify.rechecked}
    assert statuses == {
        binary_finding("assets/logo.png").id: ("still_present", "the binary file is still here"),
        binary_finding("assets/gone.png").id: ("obsolete", "the file was removed"),
    }
    assert not any("binary file" in str(r.messages) for r in adapter.step_requests("verify"))
    assert not any(f.category == BINARY_KEY for f in result.verify.confirmed)  # tracked: not raised twice


def test_an_open_binary_finding_blocks_the_gate() -> None:
    from ai_review.application.gate import decide
    from tests.unit.engine.test_gate import CONFIG as GATE

    finding_id, tracked = _tracked_binary("assets/logo.png")
    verdict = decide(
        findings={finding_id: tracked}, config=GATE, previous=None, head_sha="abcdef1", partial=False,
        changes_gate=True,
    )  # fmt: skip
    assert verdict.gate is GateState.BLOCKED
