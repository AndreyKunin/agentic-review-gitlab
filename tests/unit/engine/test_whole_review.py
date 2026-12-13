"""U-review agent and the redesigned engine end to end (plan R4; design §4.3): the planted MR reviewed as
a whole — filter, triage, context, one review conversation, verify — against the real adapter and llm-emu,
and the review step's first message, too-large handling and estimate in detail."""

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from ai_review.adapters.tools import read_only_tools
from ai_review.adapters.tools.submit_tools import SubmitTool
from ai_review.application.review_orchestrator import MemoryStepCache, run_whole_review
from ai_review.application.steps.model import (
    CompressedChange,
    CompressedHunk,
    ContextItem,
    EngineResult,
    FileSummary,
    FocusData,
    GatheredContext,
    ScopeResult,
    TokenEstimate,
    TriageResult,
)
from ai_review.application.steps.review import estimate, first_message
from ai_review.ports.tools import AnalyserReport
from tests.emulators.llm_emu.app import Emulator, create_emulator
from tests.emulators.llm_emu.engine import Scenario
from tests.support.fakes import FakeClock
from tests.unit.engine.test_engine_with_emu import (
    QUERY_LINE,
    SQL_LINE,
    _config,
    _workspace,
    finding,
    rule,
    tool,
    verdict,
    verdicts,
)
from tests.unit.llm.test_adapters_with_emu import _adapter

DB, ROUTES = "services/pipeline/db.py", "services/pipeline/routes/exports.py"
EXPORT, MIGRATION = "services/pipeline/export.py", "services/pipeline/migrations/0002_exports.py"
PLANTED_FINDINGS = [
    finding("critical", DB, 2, "SQL built by concatenation", SQL_LINE),
    finding("critical", ROUTES, 2, "User id from the query string", QUERY_LINE),
    finding(
        "high", MIGRATION, 1, "NOT NULL column without a default", "ADD COLUMN status TEXT NOT NULL", "data"
    ),
    finding("medium", EXPORT, 9, "Swallowed exception", "pass", "correctness"),
]
WHOLE = {
    "rules": [
        rule(
            "triage",
            tool(
                "submit_triage",
                affected=[],
                excluded=[{"component": "frontend", "reason": "does not read the pipeline"}],
                focus=[
                    {"file": DB, "risk": "security", "why": "SQL from input"},
                    {"file": ROUTES, "risk": "security", "why": "identity from the query"},
                    {"file": MIGRATION, "risk": "correctness", "why": "existing rows"},
                    {"file": EXPORT, "risk": "correctness", "why": "error handling"},
                ],
                context=[{"need": "definition", "symbol": "find_user", "why": "its query"}],
                trivial=[],
                summary="Exports by user, a status column, stream writing.",
            ),
        ),
        rule(
            "review",
            tool("find_usages", symbol="find_user"),
            tool("git_diff", path=MIGRATION),
            tool(
                "submit_review",
                findings=PLANTED_FINDINGS,
            ),
        ),
        rule(
            "verify",
            verdicts(
                *(
                    verdict(f"C{n}", "confirmed", str(f["severity"]), "Real.")
                    for n, f in enumerate(PLANTED_FINDINGS, 1)
                )
            ),
        ),
    ]
}


@pytest.fixture
def emulator() -> Emulator:
    emu = create_emulator()
    emu.state.load_scenario(Scenario.model_validate(WHOLE))
    return emu


@pytest.fixture
async def http(emulator: Emulator) -> Any:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=emulator.api)) as client:
        yield client


async def _whole(http: httpx.AsyncClient, repo: Path, head: str = "planted", **options: Any) -> EngineResult:
    return await run_whole_review(
        config=options.pop("config", _config()),
        adapter=_adapter("openai_compatible", http),
        workspace=_workspace(repo, head),
        clock=FakeClock(),
        tool_factory=read_only_tools,
        submission_factory=SubmitTool,
        cache=options.pop("cache", MemoryStepCache()),
        **options,
    )


def _steps(emulator: Emulator) -> list[str]:
    found = []
    for entry in emulator.state.log:
        system = json.dumps(entry["body"])
        step = system.split("Review step: ", 1)[1].split("\\n", 1)[0] if "Review step: " in system else "?"
        found.append(step)
    return found


async def test_the_planted_mr_is_reviewed_in_one_conversation(
    http: httpx.AsyncClient, emulator: Emulator, repo: Path
) -> None:
    """Plan R4 *done when*: one review conversation, and every planted problem a candidate."""
    result = await _whole(http, repo, mr_text="Export by user id")
    steps = _steps(emulator)
    assert steps[0] == "triage" and steps.count("triage") == 1
    assert steps.count("review") == 3  # find_usages, git_diff, submit: one conversation over the whole MR
    assert "batch_review" not in steps and "scope" not in steps and "summarise" not in steps
    assert result.review is not None and {c.file for c in result.review.candidates} == {
        DB,
        ROUTES,
        MIGRATION,
        EXPORT,
    }
    assert {f.title for f in result.verify.confirmed} == {str(f["title"]) for f in PLANTED_FINDINGS}
    assert result.scope is not None and [c.component for c in result.scope.affected] == ["data-pipeline"]
    assert result.partial is None


async def test_the_review_reads_the_compressed_change_and_the_context(
    http: httpx.AsyncClient, emulator: Emulator, repo: Path
) -> None:
    await _whole(http, repo)
    review_requests = [
        e["body"] for e in emulator.state.log if "Review step: review" in json.dumps(e["body"])
    ]
    first = json.dumps(review_requests[0])
    assert "## What the merge request does" in first and "## Every change of the merge request" in first
    assert "def find_user(conn, user_id):" in first  # the context: find_user's definition
    assert "never spend attention on them" in json.dumps(review_requests[0])  # no linting
    tools = {t["function"]["name"] for t in review_requests[0]["tools"]}
    assert {"git_diff", "outline", "find_definition", "find_usages", "submit_review"} <= tools
    third = json.dumps(review_requests[2])  # git_diff answered with the numbered, compressed hunks
    assert "ALTER TABLE exports ADD COLUMN status TEXT NOT NULL" in third and "@@ 1" in third


async def test_the_daily_reservation_comes_after_triage_and_before_the_review(
    http: httpx.AsyncClient, emulator: Emulator, repo: Path
) -> None:
    asked: list[tuple[TokenEstimate, list[str]]] = []

    async def reserve(estimate_: TokenEstimate) -> None:
        asked.append((estimate_, _steps(emulator)))

    await _whole(http, repo, reserve=reserve)
    ((wanted, before),) = asked
    assert before == ["triage"]  # triage spent; the review had not started
    assert wanted.input_tokens > 10_000 and wanted.output_tokens == 5_000


async def test_a_refused_reservation_stops_before_the_review(
    http: httpx.AsyncClient, emulator: Emulator, repo: Path
) -> None:
    class Refused(Exception):
        pass

    async def reserve(estimate_: TokenEstimate) -> None:
        raise Refused

    with pytest.raises(Refused):
        await _whole(http, repo, reserve=reserve)
    assert _steps(emulator) == ["triage"]


async def test_a_resumed_review_reuses_its_saved_steps(
    http: httpx.AsyncClient, emulator: Emulator, repo: Path
) -> None:
    cache = MemoryStepCache()
    await _whole(http, repo, cache=cache)
    calls = len(emulator.state.log)
    await _whole(http, repo, cache=cache)
    assert len(emulator.state.log) == calls  # filter, triage, context, review and verify all reused
    assert {step for step, _ in cache.rows} >= {"filter", "triage", "context", "review", "verify"}


async def test_analyser_findings_are_told_to_triage_and_the_review(
    http: httpx.AsyncClient, emulator: Emulator, repo: Path
) -> None:
    sast = AnalyserReport(
        kind="sast",
        format="gitlab-sast",
        content={
            "vulnerabilities": [
                {
                    "name": "B608",
                    "severity": "High",
                    "message": "SQL injection",
                    "location": {"file": DB, "start_line": 2},
                }
            ]
        },
    )
    await _whole(http, repo, reports=[sast])
    triage_request = json.dumps(emulator.state.log[0]["body"], ensure_ascii=False)
    assert "services/pipeline/db.py:2 [high] B608 — SQL injection" in triage_request


async def test_a_reviewed_commit_is_reviewed_again_with_triage_and_review(
    http: httpx.AsyncClient, emulator: Emulator, repo: Path
) -> None:
    """A rerun on a commit already reviewed reviews its range again (user decision 2026-12-13): before, it
    only rechecked, without the diff, and asked the model for no triage or review."""
    from ai_review.domain.review_state import GateState, ReviewState

    head = _workspace(repo).head_sha
    state = ReviewState(gate=GateState.NONE, gate_sha=None, last_reviewed_sha=head, findings={})
    result = await _whole(http, repo, state=state)
    assert result.prepared.kind == "repeat" and result.prepared.changed_files
    assert "triage" in _steps(emulator) and result.triage is not None


# ── the first message, too-large MRs, the estimate ───────────────────────────


def _change(*files: tuple[str, int]) -> CompressedChange:
    summaries = []
    for path, lines in files:
        body = "\n".join(f"{n:>5} + line {n} of {path}" for n in range(1, lines + 1))
        hunk = CompressedHunk(number=1, text=f"@@ 1 · def f():\n{body}", first_changed_line=1)
        summaries.append(
            FileSummary(
                path=path,
                old_path=None,
                change="modified",
                added_lines=lines,
                removed_lines=0,
                language="Python",
                test=False,
                functions=("def f():",),
                shown="diff",
                hunks=(hunk,),
            )
        )
    return CompressedChange(files=tuple(summaries), filtered=())


def _triage(*focus: tuple[str, str]) -> TriageResult:
    return TriageResult(
        scope=ScopeResult(affected=(), excluded=(), changed_files=()),
        focus=tuple(FocusData(file=f, hunks=(1,), risk=r, why=f"why {f}") for f, r in focus),
        context=(),
        trivial=(),
        summary="It changes things.",
    )


GATHERED = GatheredContext(
    items=(ContextItem(kind="definition", file="lib.py", title="definition of f", text="    1 def f():"),),
    notes=("callers of g: none found in the review scope",),
)


def test_the_first_message_is_in_a_fixed_order() -> None:
    change = _change(("a.py", 3), ("b.py", 2))
    message, not_read = first_message(
        _triage(("a.py", "security"), ("b.py", "other")), change, GATHERED, 10_000
    )
    titles = [line for line in message.splitlines() if line.startswith("## ")]
    assert titles == [
        "## What the merge request does",
        "## Changes to read closely, riskiest first",
        "## Code these changes depend on",
        "## Not found",
        "## Every change of the merge request",
    ]
    assert message.index("### a.py  (security: why a.py)") < message.index("### b.py  (other: why b.py)")
    assert "    1 + line 1 of a.py" in message and "### definition of f — lib.py" in message
    assert not_read == ()


def test_too_large_to_read_whole_keeps_the_riskiest_and_names_the_rest() -> None:
    change = _change(("risky.py", 40), ("huge.py", 400), ("small.py", 2))
    triage = _triage(("risky.py", "security"), ("huge.py", "correctness"), ("small.py", "other"))
    message, not_read = first_message(triage, change, GATHERED, budget=800)
    assert not_read == ("huge.py",)  # whole files, riskiest first; the next one that fits still goes in
    assert (
        "line 40 of risky.py" in message and "line 1 of small.py" in message and "of huge.py" not in message
    )
    assert "## Not read closely: the merge request is too large to read whole\n- huge.py" in message
    assert "M huge.py" in message  # still in the change map, fetchable with git_diff


def test_a_file_over_the_diff_line_limit_is_only_its_map_line() -> None:
    """Test plan F-CMP-04: a file whose diff is over ``max_file_diff_lines`` is its change-map line in the
    first message; the model fetches its hunks with git_diff. A red test found its hunks sent anyway
    (plan R6)."""
    change = _change(("big.py", 5), ("a.py", 2))
    big = change.files[0].model_copy(update={"shown": "map_only", "note": "diff of 3000 lines not shown"})
    change = change.model_copy(update={"files": (big, change.files[1])})
    message, not_read = first_message(
        _triage(("big.py", "security"), ("a.py", "other")), change, GATHERED, 10_000
    )
    assert "of big.py" not in message and "line 1 of a.py" in message
    assert "big.py" in message.split("## Every change of the merge request")[1]  # its map line
    assert not_read == ()  # nothing left out for size: it is never sent whole


async def test_a_too_large_mr_is_a_partial_review(
    http: httpx.AsyncClient, emulator: Emulator, repo: Path
) -> None:
    import dataclasses

    result = await _whole(http, repo, config=dataclasses.replace(_config(), max_review_diff_tokens=60))
    assert result.review is not None and result.review.not_read
    assert result.partial is not None and result.partial.step == "review" and result.partial.limit == "size"
    assert set(result.partial.not_reviewed) == set(result.review.not_read)


def test_the_estimate() -> None:
    assert estimate(5_000) == TokenEstimate(input_tokens=30_000, output_tokens=5_000)


async def test_the_reservation_counts_the_whole_request_each_turn_resends(
    http: httpx.AsyncClient, emulator: Emulator, repo: Path
) -> None:
    """Design §4.4: the review's request is sent again on each of about four turns — its system prompt and
    tool specs as well as its first message. A red test found only the first message counted (~0.4 k of a
    ~2.9 k request), so the grant, the review's hard cap, cut ordinary reviews short in Tier 2 (plan R6)."""
    asked: list[TokenEstimate] = []

    async def reserve(estimate: TokenEstimate) -> None:
        asked.append(estimate)

    await _whole(http, repo, reserve=reserve)
    (first_review,) = [
        e
        for e in emulator.state.log
        if "Review step: review" in json.dumps(e["body"]) and len(e["body"]["messages"]) == 2
    ]
    sent = (
        len(json.dumps(first_review["body"]["messages"])) // 4
        + len(json.dumps(first_review["body"]["tools"])) // 4
    )
    (reserved,) = asked
    assert reserved.input_tokens >= 4 * sent * 0.9 + 10_000  # within the chars/4 rounding of both counts


async def test_running_out_while_reading_submits_in_time_and_verifies_what_was_found(
    http: httpx.AsyncClient, emulator: Emulator, repo: Path
) -> None:
    """The review's loop sees the review's whole budget (triage included): it is told to submit while there is
    room, so what it found is verified; the review is partial (plan R6)."""
    from ai_review.application.budget_guard import ReviewBudget

    first = await _whole(http, repo)  # how much the full review takes under llm-emu
    emulator.state.load_scenario(Scenario.model_validate(WHOLE))  # rewind the scripted answers
    spent = first.usage.input_tokens
    budget = ReviewBudget(
        max_input_tokens=spent, max_output_tokens=1_000_000, timeout_ms=10**9, clock=FakeClock()
    )
    result = await _whole(http, repo, budget=budget)
    assert result.review is not None and result.review.candidates  # submitted, not lost
    assert result.verify.confirmed  # and verified with the rest of the limit
    assert result.partial is not None and (result.partial.step, result.partial.limit) == (
        "review",
        "input_tokens",
    )
