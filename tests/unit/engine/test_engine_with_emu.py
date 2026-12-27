"""The review engine end to end (plan step 8; the redesigned engine since plan R6): sample-monorepo's
planted MR, the real adapter and llm-emu.

The model is scripted: triage names data-pipeline and the four changed files; the review reads a file, then
reports four findings — two real problems, a doubtful one and one outside the diff; one verification call
confirms one, lowers one and rejects the doubtful one. The engine must turn that into verified findings and a
summary, the same on every run. ``SCENARIO`` is shared by the supervisor, Tier 1 and Tier 2 tests.
"""

import dataclasses
import json
import shutil
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from ai_review.adapters.config.layering import effective_config, review_config
from ai_review.adapters.config.loader import parse_text
from ai_review.adapters.config.schema import validate_defaults, validate_project
from ai_review.adapters.tools import read_only_tools
from ai_review.adapters.tools.submit_tools import SubmitTool
from ai_review.adapters.workspace.git_workspace import GitRepository, GitRunner
from ai_review.application.review_orchestrator import MemoryStepCache, run_whole_review
from ai_review.application.steps.model import EngineResult
from ai_review.ports.config import ReviewConfig
from ai_review.ports.tools import AnalyserReport
from tests.emulators.llm_emu.app import Emulator, create_emulator
from tests.emulators.llm_emu.engine import Scenario
from tests.fixtures.samples import MONOREPO_RULES
from tests.support import git_commits
from tests.support.fakes import FakeClock
from tests.unit.config.helpers import complete_defaults
from tests.unit.llm.test_adapters_with_emu import _adapter

SQL_LINE = '    return conn.execute("SELECT * FROM users WHERE id = \'" + user_id + "\'")'
QUERY_LINE = "    user_id = request.query_params['user_id']"


def finding(
    severity: str, file: str, line: int, title: str, evidence: str, category: str = "security"
) -> dict[str, Any]:
    return {
        "severity": severity,
        "category": category,
        "file": file,
        "line": line,
        "title": title,
        "explanation_md": f"{title}: explained.",
        "evidence": evidence,
    }


def rule(step: str, *replies: dict[str, Any], message: str | None = None) -> dict[str, Any]:
    match: dict[str, Any] = {"system_contains": f"Review step: {step}"}
    if message:
        match["message_contains"] = message
    return {"match": match, "replies": list(replies)}


def tool(name: str, **arguments: Any) -> dict[str, Any]:
    return {"tool_calls": [{"name": name, "arguments": arguments}]}


def verdict(label: str, verdict: str, severity: str, reason: str) -> dict[str, Any]:
    return {"id": label, "verdict": verdict, "severity": severity, "reason": reason}


def verdicts(*items: dict[str, Any], rechecks: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """One verification call's answer (design §4.3 step 5): C1… new findings, O1… earlier ones."""
    return tool("submit_verdicts", verdicts=list(items), rechecks=rechecks or [])


FINDINGS = [
    finding("critical", "services/pipeline/db.py", 2, "SQL built by concatenation", SQL_LINE),
    finding("high", "services/pipeline/routes/exports.py", 2, "User id from the query string", QUERY_LINE),
    finding("low", "services/pipeline/export.py", 9, "Swallowed exception", "pass", "correctness"),
    finding("high", "README.md", 1, "Readme title", "# sample-monorepo", "docs"),
]
PLANTED_FILES = [
    "services/pipeline/db.py",
    "services/pipeline/export.py",
    "services/pipeline/migrations/0002_exports.py",
    "services/pipeline/routes/exports.py",
]
SCENARIO = {
    "rules": [
        rule(
            "triage",
            tool(
                "submit_triage",
                affected=[{"component": "data-pipeline", "reason": "pipeline code changed"}],
                excluded=[{"component": "frontend", "reason": "does not read the pipeline"}],
                focus=[{"file": f, "risk": "correctness", "why": "changed code"} for f in PLANTED_FILES],
                context=[],
                trivial=[],
                summary="Adds exports, a migration and stream writing.",
            ),
        ),
        rule(
            "review",
            tool("read_file", path="services/pipeline/db.py"),
            tool(
                "submit_review",
                findings=FINDINGS,
            ),
        ),
        rule(
            "verify",
            verdicts(
                verdict("C1", "confirmed", "critical", "Concatenated input."),
                verdict("C2", "confirmed", "high", "Real, internal only."),
                verdict("C3", "rejected", "low", "Intended."),
            ),
        ),
    ]
}

# SCENARIO again on an MR that already has its threads: the SQL and query-string findings are tracked and the
# README one is outside the diff: all three are filtered before the verifier; the swallowed exception is C1.
# (The verifier may raise a severity since 2026-12-11, so its verdicts must match what it is asked.)
REPEAT_SCENARIO = {
    "rules": [
        SCENARIO["rules"][0],
        SCENARIO["rules"][1],
        rule("verify", verdicts(verdict("C1", "rejected", "low", "Intended."))),
    ]
}

# SCENARIO for each review of an MR, its first and any after it (a retry, a second pipeline, a comment): a
# later review's one new candidate is the swallowed exception (C1, low — on a first review C1 is the critical
# SQL), which it rejects as REPEAT_SCENARIO does; any other verification is SCENARIO's
SCENARIO_AGAIN = {
    "rules": [
        SCENARIO["rules"][0],
        SCENARIO["rules"][1],
        {**REPEAT_SCENARIO["rules"][2], "match": {**REPEAT_SCENARIO["rules"][2]["match"],
                                                   "message_contains": "### C1\nSeverity: low"}},
        SCENARIO["rules"][2],
    ]
}  # fmt: skip


# the next pipeline after the fix: nothing new; the SQL finding's code changed, so it is rechecked (O1)
FIX_SCENARIO = {
    "rules": [
        rule(
            "triage",
            tool("submit_triage", affected=[], excluded=[], focus=[], context=[], trivial=[],
                 summary="Parameterised the query."),
        ),
        rule("review", tool("submit_review", findings=[])),
        rule(
            "verify",
            tool("submit_verdicts", verdicts=[],
                 rechecks=[{"id": "O1", "status": "fixed", "reason": "The query is parameterised now."}]),
        ),
    ]
}  # fmt: skip


@pytest.fixture
def emulator() -> Emulator:
    emu = create_emulator()
    emu.state.load_scenario(Scenario.model_validate(SCENARIO))
    return emu


@pytest.fixture
async def http(emulator: Emulator) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=emulator.api)) as client:
        yield client


@pytest.fixture
def repo(sample_repos: dict[str, Path], tmp_path: Path) -> Path:
    return Path(shutil.copytree(sample_repos["sample-monorepo"], tmp_path / "repo.git"))


def _config() -> ReviewConfig:
    project = validate_project(parse_text(MONOREPO_RULES.encode(), "ai-review-rules.yaml"))
    config = review_config(effective_config(validate_defaults(complete_defaults()), project))
    return dataclasses.replace(config, model="qwen", verifier_model="qwen")


def _workspace(repo: Path, head: str = "planted") -> GitRepository:
    main = git_commits.sha_of(repo, "refs/heads/main")
    return GitRepository(
        GitRunner(repo),
        head_sha=git_commits.sha_of(repo, f"refs/heads/{head}"),
        target_sha=main,
        merge_base=main,
    )


async def _review(http: httpx.AsyncClient, repo: Path, head: str = "planted", **options: Any) -> EngineResult:
    return await run_whole_review(
        config=_config(),
        adapter=_adapter("openai_compatible", http),
        workspace=_workspace(repo, head),
        clock=FakeClock(),
        tool_factory=read_only_tools,
        submission_factory=SubmitTool,
        **options,
    )


async def test_the_planted_mr_becomes_verified_findings(
    emulator: Emulator, http: httpx.AsyncClient, repo: Path
) -> None:
    result = await _review(http, repo)
    assert result.prepared.kind == "full"
    assert [f.path for f in result.prepared.changed_files] == [
        "services/pipeline/db.py",
        "services/pipeline/export.py",
        "services/pipeline/migrations/0002_exports.py",
        "services/pipeline/routes/exports.py",
    ]
    assert result.scope is not None
    assert [c.component for c in result.scope.affected] == ["data-pipeline"]
    assert {c.component for c in result.scope.excluded} == {"frontend", "shared-schemas"}
    assert result.review is not None and len(result.review.candidates) == 4
    confirmed = {f.title: f.severity for f in result.verify.confirmed}
    assert confirmed == {"SQL built by concatenation": "critical", "User id from the query string": "high"}
    reasons = {r.reason for r in result.verify.rejected}
    assert reasons == {"Intended.", "outside the review range"}
    assert result.usage.input_tokens > 0 and result.usage.output_tokens > 0
    steps = [entry["body"]["messages"][0]["content"] for entry in emulator.state.log]
    assert sum("Review step: verify" in s for s in steps) == 1  # all three in one call (D3)
    (verify_call,) = [
        e for e in emulator.state.log if "Review step: verify" in e["body"]["messages"][0]["content"]
    ]
    assert "README.md" not in json.dumps(verify_call["body"])  # outside the diff: rejected without a call


async def test_the_same_mr_gives_the_same_result(
    emulator: Emulator, http: httpx.AsyncClient, repo: Path
) -> None:
    first = await _review(http, repo)
    emulator.state.load_scenario(Scenario.model_validate(SCENARIO))  # rewind the scripted answers
    second = await _review(http, repo)
    assert first == second


async def test_a_resumed_review_reuses_saved_steps(
    emulator: Emulator, http: httpx.AsyncClient, repo: Path
) -> None:
    cache = MemoryStepCache()
    first = await _review(http, repo, cache=cache)
    calls = len(emulator.state.log)
    again = await _review(http, repo, cache=cache)
    assert again == first and len(emulator.state.log) == calls  # nothing was asked again


async def test_a_secret_never_reaches_the_model(
    emulator: Emulator, http: httpx.AsyncClient, repo: Path
) -> None:
    value = "AKIAQX4RZ7TW2YB3NM5K"  # random-looking: a placeholder (EXAMPLE) is not raised
    git_commits.branch_from(repo, "with-secret", "refs/heads/planted")
    commit = git_commits.commit(
        repo, "with-secret", {"services/pipeline/config.py": f"AWS_KEY = '{value}'\n"}
    )
    report = AnalyserReport(
        kind="secret_detection",
        format="gitlab-secret-detection",
        content={
            "vulnerabilities": [
                {
                    "name": "AWS access token",
                    "raw_source_code_extract": value,
                    "severity": "Critical",
                    "location": {
                        "file": "services/pipeline/config.py",
                        "start_line": 1,
                        "commit": {"sha": commit},
                    },
                }
            ]
        },
    )
    result = await _review(http, repo, "with-secret", secret_report=report, reports=[report])
    sent = json.dumps([entry["body"] for entry in emulator.state.log])
    assert value not in sent
    assert "[REDACTED: AWS access token]" in sent  # the diff went out redacted
    secret = next(f for f in result.verify.confirmed if f.category == "secret")
    assert (secret.severity, secret.file, secret.line, secret.source) == (
        "critical",
        "services/pipeline/config.py",
        1,
        "secret detection",
    )
    assert value not in secret.model_dump_json()
    assert result.prepared.secrets[0].rule == "AWS access token" and result.prepared.secret_detection_ran
    assert value not in result.model_dump_json()
