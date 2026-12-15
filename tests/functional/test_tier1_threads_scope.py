"""Tier 1 functional scenarios, continued: people's actions on threads, the thread lifecycle, scope, provider
failures (test plan §4.3: F-T1, F-THR, F-SCP, F-FAIL)."""

import json
import re
from typing import Any

from tests.fixtures.samples import BASE_FILES, PLANTED
from tests.functional.harness import Harness, Mr
from tests.functional.test_tier1 import FIX_SCENARIO, blocked_mr
from tests.support import git_commits
from tests.unit.engine.test_engine_with_emu import (
    REPEAT_SCENARIO,
    SCENARIO,
    finding,
    rule,
    tool,
    verdict,
    verdicts,
)

NOTHING_TO_TRIAGE = tool(
    "submit_triage", affected=[], excluded=[], focus=[], context=[], trivial=[], summary="A change."
)


def _thread(env: Harness, mr: Mr, title: str) -> dict[str, Any]:
    return next(t for t in env.threads(mr) if title in t["notes"][0]["body"])


def _review_prompts(env: Harness) -> list[str]:
    """The first message of every review conversation llm-emu received."""
    prompts = []
    for request in env.llm_requests():
        messages = request["body"].get("messages", [])
        if messages and "Review step: review" in json.dumps(messages[0]) and len(messages) == 2:
            prompts.append(json.dumps(messages[1]))
    return prompts


STEP = re.compile(r"Review step: (triage|review|investigate|verify|replies)\b")


def _steps(env: Harness) -> list[str]:
    """The step of every request llm-emu received, in order (each system prompt starts with its step)."""
    return [m.group(1) if (m := STEP.search(json.dumps(r["body"]))) else "?" for r in env.llm_requests()]


# ── people's actions (F-T1-04 = F-GATE-05, F-THR-04, -07, -10, -13) ───────────


def _judging(env: Harness, verdict: str = "", reason: str = "") -> None:
    """The next run on the same commit reviews the last range again (REPEAT_SCENARIO: nothing new) and, with
    ``verdict``, judges one thread (R1). Every run reviews since 2026-12-13."""
    rules = list(REPEAT_SCENARIO["rules"])
    if verdict:
        answer = tool("submit_judgments", judgments=[{"id": "R1", "verdict": verdict, "reason": reason}])
        rules.append(rule("replies", answer))
    env.scenario({"rules": rules})


def test_f_t1_04_a_blocker_resolved_without_a_reason_is_reopened_without_a_judgment(env: Harness) -> None:
    mr = blocked_mr(env)
    blocker = _thread(env, mr, "SQL built by concatenation")["id"]
    env.person(mr, blocker, "resolve")
    _judging(env)
    calls = len(env.llm_requests())
    job = env.run(mr)  # rerun, no new commits: reviewed again
    assert job.code == 1, job.out  # still blocked
    assert "replies" not in _steps(env)[calls:]  # asked by code, not judged
    thread = _thread(env, mr, "SQL built by concatenation")
    assert not thread["notes"][0]["resolved"] and "please reply why" in thread["notes"][-1]["body"]


def test_f_t1_04_a_reason_that_holds_clears_the_gate(env: Harness) -> None:
    mr = blocked_mr(env)
    blocker = _thread(env, mr, "SQL built by concatenation")["id"]
    env.reply(mr, blocker, "The id is an integer checked by the router; no string reaches the query.")
    env.person(mr, blocker, "resolve")
    _judging(env, "valid", "The router only lets integers through.")
    calls = len(env.llm_requests())
    job = env.run(mr)  # rerun, no new commits
    assert job.code == 0, job.out + job.err
    assert _steps(env)[calls:].count("replies") == 1  # one judgment, beside the review of the range again
    assert env.state_block(mr)["gate"] == "clear"  # type: ignore[index]
    thread = _thread(env, mr, "SQL built by concatenation")
    assert thread["notes"][-1]["body"].startswith("👍 Accepted: The router only lets integers through.")
    assert thread["notes"][0]["resolved"]  # accepted: the thread stays resolved


def test_f_thr_10_a_person_deleting_the_blocking_thread_accepts_it(env: Harness) -> None:
    mr = blocked_mr(env)
    env.person(mr, _thread(env, mr, "SQL built by concatenation")["id"], "delete")
    _judging(env)
    calls = len(env.llm_requests())
    assert env.run(mr).code == 0
    assert "replies" not in _steps(env)[calls:]  # deleting accepts at once: nothing to judge
    accepted = [f for f in env.state_block(mr)["findings"].values() if f["state"] == "accepted"]  # type: ignore[index]
    assert [f["title"] for f in accepted] == ["SQL built by concatenation"]


def test_f_thr_04_an_accepted_thread_is_never_posted_again(env: Harness) -> None:
    mr = blocked_mr(env)
    high = _thread(env, mr, "User id from the query string")
    env.reply(mr, high["id"], "Internal endpoint behind the admin VPN.")
    env.person(mr, high["id"], "resolve")
    env.push(mr, {"services/pipeline/notes.txt": "x\n"})
    judged = tool("submit_judgments", judgments=[{"id": "R1", "verdict": "valid", "reason": "Admin-only."}])
    env.scenario({"rules": [*SCENARIO["rules"], rule("replies", judged)]})
    assert env.run(mr).code == 1  # the critical one is still open
    again = _thread(env, mr, "User id from the query string")
    assert again["notes"][0]["resolved"]
    added = [n["body"] for n in again["notes"][len(high["notes"]) :]]
    assert added[0] == "Internal endpoint behind the admin VPN." and added[1].startswith(
        "👍 Accepted: Admin-only."
    )
    assert len(added) == 2
    env.scenario(SCENARIO)
    env.push(mr, {"services/pipeline/notes.txt": "y\n"})
    assert env.run(mr).code == 1
    assert len(_thread(env, mr, "User id from the query string")["notes"]) == len(again["notes"])  # no more
    assert len(env.threads(mr)) == 2


def test_f_thr_07_a_persons_comment_is_never_touched(env: Harness) -> None:
    env.scenario(SCENARIO)
    mr = env.mr()
    discussion = env.comment(mr, "I think the export needs paging. <!-- ai-review:finding F-12345678 -->")
    env.run(mr)
    theirs = next(d for d in env.inspect(mr)["discussions"] if d["id"] == discussion)
    assert len(theirs["notes"]) == 1 and theirs["notes"][0]["body"].startswith(
        "I think the export needs paging."
    )
    assert "F-12345678" not in json.dumps(env.state_block(mr))  # a pasted marker is not a finding


def test_f_thr_13_reopened_threads_are_left_to_the_person(env: Harness) -> None:
    mr = blocked_mr(env)
    env.push(mr, {"services/pipeline/db.py": BASE_FILES["services/pipeline/db.py"]})
    env.scenario(FIX_SCENARIO)
    assert env.run(mr).code == 0
    sql = _thread(env, mr, "SQL built by concatenation")
    env.person(mr, sql["id"], "unresolve")
    env.push(mr, {"services/pipeline/notes.txt": "x\n"})
    env.scenario(FIX_SCENARIO)
    env.run(mr)
    after = _thread(env, mr, "SQL built by concatenation")
    assert not after["notes"][0]["resolved"] and len(after["notes"]) == len(
        sql["notes"]
    )  # left as the person set it
    states = {f["title"]: f["state"] for f in env.state_block(mr)["findings"].values()}  # type: ignore[index]
    assert states["SQL built by concatenation"] == "fixed"


# ── the lifecycle across commits (F-THR-02, -03, -08, -11; F-GATE-15) ────────


def test_f_thr_02_fixed_rewritten_away_and_new(env: Harness) -> None:
    mr = blocked_mr(env)
    env.push(
        mr,
        {
            "services/pipeline/db.py": BASE_FILES["services/pipeline/db.py"],  # fixed
            "services/pipeline/routes/exports.py": None,  # removed: the high finding no longer applies
            "services/pipeline/routes/report.py": "def report(request):\n    eval(request.body)\n",
        },
    )
    new = finding(
        "critical", "services/pipeline/routes/report.py", 2, "eval of the request body", "eval(request.body)"
    )
    # the SQL finding's code changed: the verifier rechecks it (O1); the query-string finding's file is gone
    env.scenario({"rules": [
        rule("triage", NOTHING_TO_TRIAGE),
        rule("review", tool("submit_review", findings=[new])),
        rule("verify", verdicts(verdict("C1", "confirmed", "critical", "Execution."),
                                rechecks=[{"id": "O1", "status": "fixed", "reason": "Parameterised."}])),
    ]})  # fmt: skip
    assert env.run(mr).code == 1  # the new problem is critical
    assert _thread(env, mr, "SQL built by concatenation")["notes"][-1]["body"].startswith("✅ Fixed in")
    assert _thread(env, mr, "User id from the query string")["notes"][-1]["body"].startswith(
        "No longer applies"
    )
    assert len(env.threads(mr)) == 3


def test_f_thr_03_a_reintroduced_problem_reopens_its_thread(env: Harness) -> None:
    mr = blocked_mr(env)
    env.push(mr, {"services/pipeline/db.py": BASE_FILES["services/pipeline/db.py"]})
    env.scenario(FIX_SCENARIO)
    assert env.run(mr).code == 0
    env.push(mr, {"services/pipeline/db.py": PLANTED["services/pipeline/db.py"]})
    env.scenario(SCENARIO)
    assert env.run(mr).code == 1  # every pipeline reviews: found again, and it blocks
    sql = _thread(env, mr, "SQL built by concatenation")
    assert not sql["notes"][0]["resolved"] and sql["notes"][-1]["body"].startswith("⚠️ Reappeared in")
    assert len(env.threads(mr)) == 2  # no duplicate


def test_f_gate_15_a_rebased_branch_gets_a_full_review_without_duplicates(env: Harness) -> None:
    mr = blocked_mr(env)
    main = git_commits.sha_of(mr.repo, "refs/heads/main")
    git_commits.commit(
        mr.repo, "planted", {**PLANTED, "services/pipeline/extra.txt": "rebased\n"}, parent=main
    )
    env.update(mr)  # force-pushed: the last reviewed commit is no longer an ancestor
    env.scenario(REPEAT_SCENARIO)
    job = env.run(mr)
    assert job.code == 1 and "re_review" in job.out
    assert len(env.threads(mr)) == 2


def test_f_thr_08_findings_below_the_threshold_are_summary_rows(env: Harness) -> None:
    medium = finding("medium", "services/pipeline/export.py", 9, "Swallowed exception", "pass", "correctness")
    env.scenario({"rules": [
        rule("triage", NOTHING_TO_TRIAGE),
        rule("review", tool("submit_review", findings=[medium])),
        rule("verify", verdicts(verdict("C1", "confirmed", "medium", "Real."),
                                rechecks=[{"id": "O1", "status": "fixed", "reason": "Rewritten."}])),
    ]})  # fmt: skip
    mr = env.mr()
    assert env.run(mr).code == 0  # F-GATE-02: only medium findings pass
    summary = env.summary(mr) or ""
    assert env.threads(mr) == [] and "| 🟡 Medium |" in summary and "Swallowed exception" in summary
    env.push(
        mr,
        {
            "services/pipeline/export.py": (
                "def write(stream, rows):\n    with stream:\n        stream.writelines(rows)\n"
            )
        },
    )
    assert env.run(mr).code == 0
    # fixed: no longer listed (user decision 2026-12-09); the note stays only for the missing Secret Detection
    assert (
        "Swallowed exception"
        not in (env.summary(mr) or "").split("<!-- ai-review:state ")[1].split(" -->", 1)[1]
    )
    assert [f["state"] for f in env.state_block(mr)["findings"].values()] == ["fixed"]  # type: ignore[index]


def test_f_thr_11_a_secret_outside_the_diff_gets_a_thread_on_the_mr(env: Harness) -> None:
    env.scenario(FIX_SCENARIO)
    mr = env.mr()
    added = git_commits.commit(
        mr.repo, "planted", {"services/pipeline/old.py": "TOKEN = 'ghp_Q7xR2mK9vT4wL8pZ3nB6'\n"}
    )
    git_commits.commit(
        mr.repo, "planted", {"services/pipeline/old.py": None}
    )  # removed again: not in the diff
    env.update(mr)
    report = {"scan": {"type": "secret_detection"}, "vulnerabilities": [
        {"name": "GitHub token", "raw_source_code_extract": "ghp_Q7xR2mK9vT4wL8pZ3nB6",
         "severity": "Critical",
         "location": {"file": "services/pipeline/old.py", "start_line": 1,
                      "commit": {"sha": added}}}]}  # fmt: skip
    head = env.inspect(mr)["mr"]["sha"]
    pipeline = env.pipeline(mr, head, {"secret_detection": {"secret_detection": report}})
    job = env.run(mr, env={"CI_PROJECT_ID": str(mr.project_id), "CI_PIPELINE_ID": str(pipeline)})
    assert job.code == 1, job.out + job.err
    secret = _thread(env, mr, "Secret in the code: GitHub token")
    assert secret["notes"][0]["position"] is None  # on the MR itself, not on a line


# ── provider failures (F-T1-07 = F-FAIL-01, F-FAIL-02, F-FAIL-05) ─────────────


def test_f_t1_07_a_provider_down_during_the_review_names_provider_and_step(env: Harness) -> None:
    env.scenario(SCENARIO)
    env.llm_faults(
        {"kind": "server_error", "match": {"system_contains": "Review step: review"}, "times": 100}
    )
    job = env.run(env.mr())
    assert (
        job.code == 2
        and "model provider (openai_compatible) was unavailable during step 'review'." in job.out
    )


def test_f_fail_02_rate_limited_then_answered(env: Harness) -> None:
    env.scenario(SCENARIO)
    env.llm_faults({"kind": "rate_limited", "retry_after_s": 1, "times": 1})
    assert env.run(env.mr()).code == 1


def test_f_fail_05_a_review_too_long_once_is_shortened_and_repeated(env: Harness) -> None:
    env.scenario(SCENARIO)
    env.llm_faults(
        {"kind": "context_too_long", "match": {"system_contains": "Review step: review"}, "times": 1}
    )
    mr = env.mr()
    assert env.run(mr).code == 1 and len(env.threads(mr)) == 2
    assert _steps(env).count("triage") == 1  # only the review call was repeated


# ── scope and the whole MR (F-SCP-01…05) ─────────────────────────────────────


def test_f_scp_01_unaffected_components_stay_out_of_the_prompts(env: Harness) -> None:
    blocked_mr(env)
    prompts = json.dumps(env.llm_requests())
    assert "web/app.ts" not in prompts
    assert "Excluded components:\\n- frontend:" in prompts  # the review is told (no longer in the note)


def test_f_scp_02_a_shared_schema_pulls_in_its_dependents(env: Harness) -> None:
    env.scenario(FIX_SCENARIO)
    mr = env.mr(branch="schemas")
    assert env.run(mr).code == 0
    review = next(json.dumps(r) for r in env.llm_requests() if "Review step: review" in json.dumps(r))
    scope = review.split("Affected components:")[1].split("Excluded components:")[0]
    assert all(f"- {name}:" in scope for name in ("shared-schemas", "data-pipeline", "frontend")), scope


def test_f_scp_03_reads_beyond_the_scope_are_limited(env: Harness) -> None:
    env.scenario({"rules": [
        rule("triage", NOTHING_TO_TRIAGE),
        rule("review",
             tool("request_scope_expansion", path="web", reason="the page shows exports"),
             tool("request_scope_expansion", path="libs", reason="the schema"),
             tool("submit_review", findings=[])),
    ]})  # fmt: skip
    mr = env.mr()
    env.set_rules(mr, "version: 1\nreview:\n  scope:\n    max_expansions: 1\n")  # the project's own limit
    env.run(mr)
    answers = json.dumps(env.llm_requests())  # the tool answers the review got
    assert "Allowed: web may now be read." in answers
    assert "Refused: this review may read at most 1 paths beyond its scope." in answers


WINDOW = 32_768  # the functional adapter's declared context window (harness.SMALL_WINDOW)


def _tokens(request: dict[str, Any]) -> int:
    return len(json.dumps(request["body"])) // 4  # llm-emu counts characters / 4


def test_f_scp_04_the_reference_mr_is_reviewed_as_a_whole(env: Harness) -> None:
    from tests.fixtures.samples import reference_files

    # 120 files of 100 changed lines: ~77 k tokens of focus hunks (measured in plan R6) fit in half of
    # a 200 k window
    large = 200_000
    env.scenario(FIX_SCENARIO)
    mr = env.mr(branch="reference")
    job = env.run(mr, env={"AI_REVIEW_MODEL_CONTEXT_WINDOW": str(large)})
    assert job.code == 0, job.out
    assert _steps(env) == ["triage", "review"]  # nothing to verify: the scenario's review finds nothing
    (first,) = _review_prompts(env)  # one review conversation, never a batch
    assert all(path in first for path in reference_files())  # every changed file is named and read
    assert "Not read closely" not in first and "Partial review" not in (env.summary(mr) or "")
    sizes = [_tokens(r) for r in env.llm_requests()]
    assert max(sizes) <= large // 2 and sum(sizes) <= 300_000  # budget.per_review


def test_f_scp_05_a_focus_too_large_for_the_window_is_a_partial_review(env: Harness) -> None:
    from tests.fixtures.samples import reference_files

    files = sorted(reference_files())
    focus = [
        {"file": f, "risk": "correctness", "why": "changed"} for f in files
    ]  # every file, riskiest first
    env.scenario({"rules": [
        rule("triage", tool("submit_triage", affected=[], excluded=[], context=[], trivial=[],
                            summary="Values.", focus=focus)),
        rule("review", tool("submit_review", findings=[])),
    ]})  # fmt: skip
    mr = env.mr(branch="reference")
    job = env.run(mr)
    assert job.code == 2, job.out  # partial without a blocker
    assert all(_tokens(r) < WINDOW for r in env.llm_requests())  # llm-emu never answered context_too_long
    summary = env.summary(mr) or ""
    assert "◐ Partial review: the merge request is too large to read whole." in summary
    assert "Not read closely:" in summary  # the riskiest files were read; the note names the rest
