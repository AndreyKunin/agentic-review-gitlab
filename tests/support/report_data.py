"""Known reviews, gate checks, findings and usage for the admin report (plan step 17; test plan F-API-09).

``insert(db_path)`` writes them into a Tier 2 database that already has its schema and configuration
revision 1 (a store opened once creates both). The summary-note states the report reads from GitLab are in
``NOTE_STATES``. ``EXPECTED`` and ``EXPECTED_4211`` are the report for October 2026, worked out by hand from
the rows below (all projects, and project 4211 only).
"""

import json
import sqlite3
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from ai_review.domain.findings import FindingState, Severity
from ai_review.domain.fingerprints import FindingId, fingerprint
from ai_review.domain.review_state import (
    SUMMARY_MARKER,
    GateState,
    ReviewState,
    TrackedFinding,
    encode_state_block,
)

PROJECT, OTHER = 4211, 99


def source(name: str) -> tuple[str, str, str]:
    """The file, key and evidence of the test finding ``name``; its id is their fingerprint."""
    return "a.py", f"rule-{name}", f"value = compute_{name}()"


ID = {name: fingerprint(*source(name)) for name in "abcdexz"}
SOURCE = {ID[name]: source(name) for name in ID}
SHA = "9f3c2a1e5b7d0000000000000000000000000000"

# id, project, mr, kind, status, failure kind, created
REVIEWS = [
    ("rev_r1", PROJECT, 1, "full_review", "succeeded", None, "2026-10-02T10:00:00.000Z"),
    ("rev_r2", PROJECT, 1, "re_review", "succeeded", None, "2026-10-03T10:00:00.000Z"),
    ("rev_r3", PROJECT, 2, "on_demand", "partial", None, "2026-10-04T09:00:00.000Z"),
    ("rev_r4", PROJECT, 3, "full_review", "failed", "provider_unavailable", "2026-10-05T10:00:00.000Z"),
    ("rev_r5", OTHER, 1, "full_review", "failed", "daily_budget", "2026-10-06T10:00:00.000Z"),
    ("rev_r6", PROJECT, 2, "on_demand_full", "superseded", None, "2026-10-07T10:00:00.000Z"),
    ("rev_r7", PROJECT, 1, "full_review", "succeeded", None, "2026-09-30T10:00:00.000Z"),  # before October
]

# id, project, mr, decision, review, status, outcome, created, finished
CHECKS = [
    ("gc_c1", PROJECT, 1, "full_review", "rev_r1", "finished", "block",
     "2026-10-02T10:00:00.000Z", "2026-10-02T10:09:00.000Z"),
    ("gc_c2", PROJECT, 1, "re_review", "rev_r2", "finished", "pass",
     "2026-10-03T10:00:00.000Z", "2026-10-03T10:21:00.000Z"),  # cleared after c1 blocked
    ("gc_c3", PROJECT, 1, "not_needed", None, "finished", "pass",
     "2026-10-04T10:00:00.000Z", "2026-10-04T10:00:01.000Z"),
    ("gc_c4", PROJECT, 3, "full_review", "rev_r4", "finished", "error",
     "2026-10-05T10:00:00.000Z", "2026-10-05T10:05:00.000Z"),
    ("gc_c5", OTHER, 1, "reused", None, "finished", "block",
     "2026-10-06T10:00:00.000Z", "2026-10-06T10:00:02.000Z"),
    ("gc_c6", PROJECT, 3, None, None, "waiting", None, "2026-10-08T10:00:00.000Z", None),  # not counted
]  # fmt: skip

# review, finding, severity, state (only "published" is counted)
FINDINGS = [
    ("rev_r1", ID["a"], "critical", "published"),
    ("rev_r1", ID["b"], "high", "published"),
    ("rev_r1", ID["c"], "medium", "published"),
    ("rev_r2", ID["a"], "critical", "published"),  # the same finding again: counted once
    ("rev_r3", ID["d"], "low", "published"),
    ("rev_r3", ID["x"], "high", "rejected"),
    ("rev_r5", ID["e"], "high", "published"),
    ("rev_r7", ID["z"], "critical", "published"),  # before October
]

# What each MR's summary note says today (read from GitLab, design §4.5)
NOTE_STATES = {
    (PROJECT, 1): {ID["a"]: "fixed", ID["b"]: "accepted", ID["c"]: "open"},
    (PROJECT, 2): {ID["d"]: "obsolete"},
    (OTHER, 1): {ID["e"]: "fixed"},
}

# kind, job, call, input, output, day
USAGE = [
    ("review", "rev_r1", 1, 1000, 100, "2026-10-02"),
    ("review", "rev_r1", 2, 500, 50, "2026-10-02"),
    ("review", "rev_r3", 1, 300, 30, "2026-10-04"),
    ("review", "rev_r5", 1, 2000, 200, "2026-10-06"),
    ("question", "q_1", 1, 50, 5, "2026-10-09"),
    ("review", "rev_r7", 1, 1, 1, "2026-09-30"),  # before October
]
DAILY = [("2026-10-01", 10_000, 1_000)]  # usage folded into daily totals (no project)


def _severity(raised: int, **states: int) -> dict[str, int]:
    return {"raised": raised, "fixed": 0, "accepted": 0, "obsolete": 0, "open": 0} | states


EXPECTED: dict[str, Any] = {
    "period": {"from": "2026-10-01", "to": "2026-10-31"},
    "project_id": None,
    "reviews": {"total": 6, "full": 3, "re_review": 1, "on_demand": 2, "partial": 1, "failed": 2},
    "failures_by_kind": {"daily_budget": 1, "provider_unavailable": 1},
    "gate_checks": {"total": 5, "blocked": 2, "cleared_after_block": 1},
    "findings": {
        "critical": _severity(1, fixed=1),
        "high": _severity(2, fixed=1, accepted=1),
        "medium": _severity(1, open=1),
        "low": _severity(1, obsolete=1),
    },
    "fixed_share_critical_high": 0.67,  # 2 fixed / (2 fixed + 1 accepted)
    "time_to_review_minutes": {"p50": 9, "p90": 21},  # c4 5, c1 9, c2 21
    "tokens_per_review": {"input_p50": 1500, "input_p90": 2000, "output_p50": 150, "output_p90": 200},
    "tokens_total": {"input": 13_850, "output": 1_385},
    "incomplete": [],
}

EXPECTED_4211: dict[str, Any] = EXPECTED | {
    "project_id": PROJECT,
    "reviews": {"total": 5, "full": 2, "re_review": 1, "on_demand": 2, "partial": 1, "failed": 1},
    "failures_by_kind": {"provider_unavailable": 1},
    "gate_checks": {"total": 4, "blocked": 1, "cleared_after_block": 1},
    "findings": {
        "critical": _severity(1, fixed=1),
        "high": _severity(1, accepted=1),
        "medium": _severity(1, open=1),
        "low": _severity(1, obsolete=1),
    },
    "fixed_share_critical_high": 0.5,
    "tokens_per_review": {"input_p50": 300, "input_p90": 1500, "output_p50": 30, "output_p90": 150},
    "tokens_total": {"input": 1_850, "output": 185},  # daily totals have no project: not counted
}


def note_state(found: Mapping[FindingId, str]) -> ReviewState:
    """The state block of a summary note whose findings are in these states."""
    findings = {}
    for finding_id, state in found.items():
        file, key, evidence = SOURCE[finding_id]
        findings[finding_id] = TrackedFinding(
            severity=Severity.HIGH, state=FindingState(state), file=file, line=1, title="t", key=key,
            evidence=evidence, has_thread=True, state_changed_sha=None,
        )  # fmt: skip
    return ReviewState(gate=GateState.NONE, gate_sha=None, last_reviewed_sha=None, findings=findings)


def summary_body(mr: tuple[int, int]) -> str:
    """The bot's summary note for a prepared MR, as the reviewer writes it."""
    return f"{SUMMARY_MARKER}\n{encode_state_block(note_state(NOTE_STATES[mr]))}\nReport test data."


def insert(db_path: Path, real: Mapping[tuple[int, int], tuple[int, int]] | None = None) -> None:
    """The rows above; ``real`` maps a prepared MR (project, iid) to an MR that exists, e.g. in gitlab-emu."""

    def at(project: int, mr: int) -> tuple[int, int]:
        return (real or {}).get((project, mr), (project, mr))

    db = sqlite3.connect(db_path, timeout=10)
    try:
        with db:
            for rid, project, mr, kind, status, failure, created in REVIEWS:
                project, mr = at(project, mr)
                db.execute(
                    "INSERT INTO reviews (id, project_id, project_path, mr_iid, head_sha, kind, "
                    "requested_by, adapter, model, config_revision, effective_config_json, status, "
                    "failure_json, attempt_count, created_at, updated_at, finished_at) "
                    "VALUES (?, ?, 'grp/app', ?, ?, ?, 'dev', 'anthropic', 'm', 1, '{}', ?, ?, 1, ?, ?, ?)",
                    (rid, project, mr, SHA, kind, status, json.dumps({"kind": failure}) if failure else None,
                     created, created, created),
                )  # fmt: skip
            for cid, project, mr, decision, review, status, outcome, created, finished in CHECKS:
                project, mr = at(project, mr)
                db.execute(
                    "INSERT INTO gate_checks (id, project_id, mr_iid, head_sha, pipeline_id, "
                    "pipeline_project_id, job_id, decision, review_id, status, outcome, created_at, "
                    "finished_at) VALUES (?, ?, ?, ?, 1, ?, 1, ?, ?, ?, ?, ?, ?)",
                    (cid, project, mr, SHA, project, decision, review, status, outcome, created, finished),
                )
            for review, finding, severity, state in FINDINGS:
                db.execute(
                    "INSERT INTO review_findings (review_id, finding_id, severity, category, "
                    "file_path, title, state, body_json) "
                    "VALUES (?, ?, ?, 'correctness', 'a.py', 't', ?, '{}')",
                    (review, finding, severity, state),
                )
            db.execute(
                "INSERT INTO questions (id, project_id, mr_iid, discussion_id, note_id, asked_by, status, "
                "created_at) VALUES ('q_1', ?, ?, 'd1', 1, 'dev', 'answered', '2026-10-09T10:00:00.000Z')",
                at(PROJECT, 1),
            )
            for kind, job, call, tokens_in, tokens_out, day in USAGE:
                db.execute(
                    "INSERT INTO llm_usage (job_kind, job_id, call_no, step, provider, model, input_tokens, "
                    "output_tokens, usage_day, recorded_at) VALUES (?, ?, ?, 'scope', 'p', 'm', ?, ?, ?, ?)",
                    (kind, job, call, tokens_in, tokens_out, day, f"{day}T12:00:00.000Z"),
                )
            for day, tokens_in, tokens_out in DAILY:
                db.execute(
                    "INSERT INTO usage_daily (usage_day, provider, model, calls, input_tokens, "
                    "cached_input_tokens, output_tokens) VALUES (?, 'p', 'm', 1, ?, 0, ?)",
                    (day, tokens_in, tokens_out),
                )
    finally:
        db.close()
