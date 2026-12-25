"""Tier 1 scenarios completing the catalogue (test plan §4.3; plan step 20): the gate's other modes and
triggers, the project switch, threads and the summary note over several reviews, a partial review that already
found a blocker."""

from tests.fixtures.samples import BASE_FILES, MONOREPO_RULES
from tests.functional.harness import Harness, Mr
from tests.functional.test_engine import GOOD_QUOTE, _investigating
from tests.functional.test_tier1 import FIX_SCENARIO, blocked_mr
from tests.unit.engine.test_engine_with_emu import (
    QUERY_LINE,
    SCENARIO,
    SQL_LINE,
    finding,
    rule,
    tool,
    verdict,
    verdicts,
)

ROUTES = "services/pipeline/routes/exports.py"
MIGRATION_FILE = "services/pipeline/migrations/0002_exports.py"
NOTHING_NEW = {
    "rules": [
        FIX_SCENARIO["rules"][0],
        rule("review", tool("submit_review", findings=[])),
    ]
}


def _summary_ids(env: Harness, mr: Mr) -> list[int]:
    return [
        d["notes"][0]["id"]
        for d in env.inspect(mr)["discussions"]
        if d["notes"][0]["body"].startswith("<!-- ai-review:summary")
    ]


# ── the gate (F-GATE-06…09) ──────────────────────────────────────────────────


def test_f_gate_06_a_push_that_does_not_fix_the_blocker_keeps_blocking(env: Harness) -> None:
    mr = blocked_mr(env)
    note = _summary_ids(env, mr)
    env.push(mr, {"services/pipeline/notes.py": "NOTE = 'unrelated'\n"})
    env.scenario(NOTHING_NEW)
    job = env.run(mr)
    assert job.code == 1 and "re_review" in job.out, job.out
    assert len(env.threads(mr)) == 2  # no duplicate thread
    after = _summary_ids(env, mr)  # one summary note, posted again at the end of the MR (2026-12-25)
    assert len(note) == len(after) == 1 and after != note


def test_f_gate_07_advisory_mode_posts_the_critical_finding_and_passes(env: Harness) -> None:
    env.scenario(SCENARIO)
    mr = env.mr()
    env.set_rules(mr, MONOREPO_RULES.replace("gate:\n", "gate:\n  mode: advisory\n"))
    job = env.run(mr)
    assert job.code == 0, job.out
    assert any("SQL built by concatenation" in t["notes"][0]["body"] for t in env.threads(mr))
    assert env.state_block(mr)["gate"] == "clear"  # type: ignore[index]


def test_f_gate_08_every_push_reviews_new_commits_while_clear(env: Harness) -> None:
    env.scenario(FIX_SCENARIO)
    mr = env.mr(branch="small")
    env.set_rules(mr, MONOREPO_RULES)  # every pipeline reviews: triggers.pipeline is gone (2026-12-13)
    assert env.run(mr).code == 0
    assert env.state_block(mr)["gate"] == "clear"  # type: ignore[index]
    env.push(mr, {"web/later.ts": "export const later = 1;\n"}, branch="small")
    calls = len(env.llm_requests())
    job = env.run(mr)
    assert job.code == 0 and "re_review" in job.out, job.out
    assert len(env.llm_requests()) > calls  # reviewed again, although the gate was clear


# ── projects (F-PROJ-02) ─────────────────────────────────────────────────────


def test_f_proj_02_a_project_that_enables_itself_is_reviewed(env: Harness) -> None:
    env.scenario(SCENARIO)
    mr = env.mr()
    env.set_rules(mr, MONOREPO_RULES)  # enabled: true
    job = env.run(mr)
    assert job.code == 1 and "full_review" in job.out, job.out


# ── threads and the summary note (F-THR-01, F-THR-06) ────────────────────────


def test_f_thr_01_three_findings_three_threads_one_publish(env: Harness) -> None:
    migration = "SQL = 'ALTER TABLE exports ADD COLUMN status TEXT NOT NULL'"
    three = [
        finding("critical", "services/pipeline/db.py", 2, "SQL built by concatenation", SQL_LINE),
        finding("high", ROUTES, 2, "User id from the query string", QUERY_LINE),
        finding("high", MIGRATION_FILE, 1, "NOT NULL without default", migration, "correctness"),
    ]  # fmt: skip
    triage, _, _ = SCENARIO["rules"]
    env.scenario({"rules": [
        triage,
        rule("review", tool("submit_review", findings=three)),
        rule("verify", verdicts(*(verdict(f"C{n}", "confirmed", f["severity"], "Real.") for n, f in
                                  enumerate(three, start=1)))),
    ]})  # fmt: skip
    mr = env.mr()
    assert env.run(mr).code == 1
    threads = env.threads(mr)
    assert len(threads) == 3
    markers = {t["notes"][0]["body"].split("<!-- ai-review:finding ")[1][:10] for t in threads}
    assert len(markers) == 3  # each thread carries its own finding's marker
    publishes = [c for c in env.gitlab_calls() if c["path"].endswith("/draft_notes/bulk_publish")]
    assert len(publishes) == 1  # one review batch


def test_f_thr_06_one_summary_note_across_three_reviews(env: Harness) -> None:
    # every review posts the note again at the end of the MR and deletes the one before (user decision
    # 2026-12-25: it was edited in place, and GitLab's pagination hid it among many threads)
    mr = blocked_mr(env)  # review 1
    notes = [_summary_ids(env, mr)]
    env.push(mr, {"services/pipeline/notes.py": "NOTE = 'unrelated'\n"})
    env.scenario(NOTHING_NEW)
    assert env.run(mr).code == 1  # review 2: still blocked
    notes.append(_summary_ids(env, mr))
    env.push(mr, {"services/pipeline/db.py": BASE_FILES["services/pipeline/db.py"]})
    env.scenario(FIX_SCENARIO)
    assert env.run(mr).code == 0  # review 3: fixed
    notes.append(_summary_ids(env, mr))
    assert [len(ids) for ids in notes] == [1, 1, 1] and len({ids[0] for ids in notes}) == 3
    last = env.inspect(mr)["discussions"][-1]["notes"][0]
    assert last["id"] == notes[-1][0]  # the MR's newest discussion
    summary = env.summary(mr) or ""  # kept: these jobs run without Secret Detection, and the note warns
    rows = [row for row in summary.splitlines() if row.startswith("|")]
    assert not any(
        "SQL built by concatenation" in row for row in rows
    )  # fixed: no longer listed (2026-12-09)
    states = {f["title"]: f["state"] for f in env.state_block(mr)["findings"].values()}  # type: ignore[index]
    assert states["SQL built by concatenation"] == "fixed"


# ── budget (F-BUD-05) ────────────────────────────────────────────────────────


def test_f_bud_05_a_partial_review_that_found_a_blocker_fails_the_pipeline(env: Harness) -> None:
    # the review is told to submit early (20 k input tokens; measured in plan R6, see F-BUD-02) — partial —
    # but the SQL problem it found is confirmed and blocks
    env.scenario(_investigating(GOOD_QUOTE))
    mr = env.mr()
    job = env.run(mr, env={"AI_REVIEW_MAX_INPUT_TOKENS": "20000"})
    assert job.code == 1, job.out
    summary = env.summary(mr) or ""
    assert "◐ Partial review" in summary and "SQL built by concatenation" in summary
