"""Tier 1 functional scenarios (test plan §4.3; plan step 11): ``ai-review run`` as the CI job, state in
the MR.

Every scenario sets up the emulators, runs the real product image as the job, and observes only through the
emulators: exit code and job log, threads, notes and the state block in gitlab-emu, requests in llm-emu.
"""

import json
from typing import Any

import pytest

from tests.fixtures.samples import BASE_FILES, MONOREPO_RULES, PLANTED
from tests.functional.harness import Harness
from tests.unit.engine.test_engine_with_emu import FIX_SCENARIO, REPEAT_SCENARIO, SCENARIO, rule, tool

__all__ = ["FIX_SCENARIO", "blocked_mr"]


def blocked_mr(env: Harness, **options: Any):  # type: ignore[no-untyped-def]
    env.scenario(SCENARIO)
    mr = env.mr(**options)
    job = env.run(mr)
    assert job.code == 1, job.out + job.err
    return mr


# ── gate (design §3.5) ───────────────────────────────────────────────────────


def test_f_t1_01_first_pipeline_blocks_on_a_critical_problem(env: Harness) -> None:
    mr = blocked_mr(env)
    threads = env.threads(mr)
    assert len(threads) == 2  # critical SQL, and the query-string finding the verifier lowered to high
    summary = env.summary(mr) or ""
    assert "**Verdict:** ❌ 1 blocking issue" in summary and "SQL built by concatenation" in summary
    state = env.state_block(mr)
    assert state is not None and state["gate"] == "blocked"
    assert (
        sum(1 for c in env.gitlab_calls() if c["path"].endswith("/draft_notes/bulk_publish")) == 1
    )  # one review


def test_f_gate_12_job_retry_reuses_the_outcome(env: Harness) -> None:
    mr = blocked_mr(env)
    calls = len(env.llm_requests())
    job = env.run(mr)
    assert job.code == 1 and "reused" in job.out and len(env.llm_requests()) == calls


def test_f_t1_03_a_fix_unblocks_and_resolves_the_thread(env: Harness) -> None:
    mr = blocked_mr(env)
    note_before = [
        d["id"]
        for d in env.inspect(mr)["discussions"]
        if d["notes"][0]["body"].startswith("<!-- ai-review:summary")
    ]
    env.push(mr, {"services/pipeline/db.py": BASE_FILES["services/pipeline/db.py"]})
    env.scenario(FIX_SCENARIO)
    job = env.run(mr)
    assert job.code == 0, job.out + job.err
    sql = next(t for t in env.threads(mr) if "SQL built by concatenation" in t["notes"][0]["body"])
    assert sql["notes"][0]["resolved"] and sql["notes"][-1]["body"].startswith("✅ Fixed in")
    assert env.state_block(mr)["gate"] == "clear"  # type: ignore[index]
    note_after = [
        d["id"]
        for d in env.inspect(mr)["discussions"]
        if d["notes"][0]["body"].startswith("<!-- ai-review:summary")
    ]
    assert note_after == note_before  # the same note, edited


def test_f_t1_02_a_commit_after_a_clear_gate_is_reviewed(env: Harness) -> None:
    mr = blocked_mr(env)
    env.push(mr, {"services/pipeline/db.py": BASE_FILES["services/pipeline/db.py"]})
    env.scenario(FIX_SCENARIO)
    assert env.run(mr).code == 0
    env.push(mr, {"services/pipeline/db.py": PLANTED["services/pipeline/db.py"]})  # the problem is back
    env.scenario(SCENARIO)
    job = env.run(mr)
    assert job.code == 1 and "re_review" in job.out, job.out  # reviewed and blocked, although clear before


def test_f_t1_02b_until_clear_skips_commits_after_a_clear_gate(env: Harness) -> None:
    mr = blocked_mr(env)
    env.set_rules(mr, MONOREPO_RULES + "triggers:\n  pipeline: until_clear\n")
    env.push(mr, {"services/pipeline/db.py": BASE_FILES["services/pipeline/db.py"]})
    env.scenario(FIX_SCENARIO)
    assert env.run(mr).code == 0
    env.push(mr, {"services/pipeline/later.txt": "later\n"})
    calls = len(env.llm_requests())
    job = env.run(mr)
    assert job.code == 0 and "not_needed" in job.out and len(env.llm_requests()) == calls


def test_f_gate_10_and_14_a_draft_fails_until_it_is_ready(env: Harness) -> None:
    env.scenario(SCENARIO)
    mr = env.mr(draft=True)
    job = env.run(mr)
    assert job.code == 1 and "This MR is a draft" in job.out
    assert env.llm_requests() == [] and env.summary(mr) is None
    env.update(mr, draft=False)
    ready = env.run(mr)
    assert ready.code == 1 and "full_review" in ready.out


def test_f_gate_16_a_draft_with_advisory_mode_passes(env: Harness) -> None:
    mr = env.mr(draft=True)
    env.set_rules(mr, MONOREPO_RULES.replace("gate:\n", "gate:\n  mode: advisory\n"))
    job = env.run(mr)
    assert job.code == 0 and "draft" in job.out and env.llm_requests() == []


def test_f_gate_17_the_skip_label(env: Harness) -> None:
    env.scenario(SCENARIO)
    mr = env.mr(labels=["ai-review::skip"])
    job = env.run(mr)
    assert (job.code, env.llm_requests()) == (
        0,
        [],
    ) and "AI review skipped: this MR has the label ai-review::skip." in job.out
    env.update(mr, labels=[])
    assert env.run(mr).code == 1  # back where it was: a full review


def test_f_gate_11_an_older_pipeline_is_superseded(env: Harness) -> None:
    mr = env.mr()
    job = env.run(mr, "--sha", "0" * 40)
    assert job.code == 0 and "superseded" in job.out and env.llm_requests() == []


def test_f_gate_13_a_system_error_keeps_the_gate(env: Harness) -> None:
    env.scenario(SCENARIO)
    env.llm_faults({"kind": "server_error", "times": 100})
    mr = env.mr()
    job = env.run(mr)
    assert job.code == 2 and "was unavailable during step" in job.out
    state = env.state_block(mr)
    assert state is not None and state["gate"] == "none"
    env.llm.post("/_emu/reset")
    env.scenario(SCENARIO)
    assert env.run(mr).code == 1  # the next pipeline simply reviews


# ── which projects are reviewed (design §3.5) ────────────────────────────────


def test_f_proj_01_tier_1_reviews_a_project_without_a_file(env: Harness) -> None:
    """Changed 2026-12-08: in Tier 1, adding the AI review jobs is the project's opt-in."""
    env.scenario(SCENARIO)
    mr = env.mr()
    env.set_rules(mr, None)
    job = env.run(mr)
    assert job.code == 1 and "full_review" in job.out, job.out


def test_f_proj_03_a_project_may_switch_itself_off(env: Harness) -> None:
    mr = env.mr()
    env.set_rules(mr, "version: 1\nenabled: false\n")
    job = env.run(mr)  # Tier 1 reviews every project that has the AI review jobs
    assert job.code == 0 and "not enabled" in job.out and env.llm_requests() == []


def test_f_proj_04_external_processing_forbidden_is_never_reviewed(env: Harness) -> None:
    env.scenario(SCENARIO)
    mr = env.mr(sample="sample-forbidden", branch="change")
    for args in ((), ("--on-demand",)):
        job = env.run(mr, *args)
        assert job.code == 0 and "AI review is not allowed for this project." in job.out, args
    assert env.llm_requests() == [] and env.summary(mr) is None


def test_f_proj_05_an_mr_cannot_switch_off_its_own_review(env: Harness) -> None:
    env.scenario(FIX_SCENARIO)
    mr = env.mr(branch="self-rules")  # the branch says enabled: false; main says true
    job = env.run(mr)
    assert "full_review" in job.out and env.llm_requests() != []


# ── threads, state, budget, security ─────────────────────────────────────────


def test_f_t1_09_a_deleted_state_block_is_rebuilt(env: Harness) -> None:
    """F-THR-14: the state rebuilt from the threads' details, no duplicate thread, and the note says so."""
    import httpx

    mr = blocked_mr(env)
    note = next(
        d["notes"][0]
        for d in env.inspect(mr)["discussions"]
        if d["notes"][0]["body"].startswith("<!-- ai-review:summary")
    )
    stripped = "\n".join(
        line for line in note["body"].split("\n") if not line.startswith("<!-- ai-review:state ")
    )
    httpx.put(
        f"http://gitlab-emu:8090/api/v4/projects/{mr.project_id}/merge_requests/{mr.iid}/notes/{note['id']}",
        headers={"PRIVATE-TOKEN": "bot-token"}, json={"body": stripped}, timeout=30,
    ).raise_for_status()  # fmt: skip
    env.scenario(REPEAT_SCENARIO)
    job = env.run(mr, "--on-demand")
    assert job.code == 0
    assert len(env.threads(mr)) == 2  # no duplicates
    assert "rebuilt from the threads" in (env.summary(mr) or "")


def test_f_bud_01_a_low_review_limit_gives_a_partial_review(env: Harness) -> None:
    env.scenario(SCENARIO)
    mr = env.mr()
    job = env.run(mr, env={"AI_REVIEW_MAX_INPUT_TOKENS": "1"})
    # triage was allowed (nothing spent yet); the review was not: no file was read closely
    assert job.code == 2 and "◐ Partial review: the 1-token limit was reached." in job.out, job.out
    assert "◐ Partial review" in (env.summary(mr) or "")


def test_f_sec_07_a_reported_secret_never_reaches_the_model(env: Harness) -> None:
    from tests.support import git_commits

    value = "AKIAQX4RZ7TW2YB3NM5K"  # random-looking: a placeholder such as ...EXAMPLE... is not raised
    env.scenario(SCENARIO)
    mr = env.mr()
    commit = git_commits.commit(mr.repo, "planted", {"services/pipeline/config.py": f"AWS_KEY = '{value}'\n"})
    env.update(mr)
    pipeline = env.pipeline(mr, commit, {"secret_detection": {"secret_detection":
        {
            "scan": {"type": "secret_detection"},
            "vulnerabilities": [
                {"name": "AWS access token", "raw_source_code_extract": value, "severity": "Critical",
                 "location": {"file": "services/pipeline/config.py", "start_line": 1,
                              "commit": {"sha": commit}}}
            ],
        }
    }})  # fmt: skip
    # the job reads the report from its pipeline in GitLab, as the AI review job runs it
    job = env.run(mr, env={"CI_PROJECT_ID": str(mr.project_id), "CI_PIPELINE_ID": str(pipeline)})
    assert job.code == 1
    assert value not in json.dumps(env.llm_requests()) and "[REDACTED: AWS access token]" in json.dumps(
        env.llm_requests()
    )
    assert value not in json.dumps(env.inspect(mr)) and value not in job.out
    assert any("Secret in the code: AWS access token" in t["notes"][0]["body"] for t in env.threads(mr))


def test_f_sec_07b_a_placeholder_secret_is_counted_not_raised(env: Harness) -> None:
    from tests.support import git_commits

    value = "AKIAIOSFODNN7EXAMPLE"  # AWS's documented example key
    env.scenario(FIX_SCENARIO)
    mr = env.mr()
    commit = git_commits.commit(mr.repo, "planted", {"services/pipeline/config.py": f"AWS_KEY = '{value}'\n"})
    env.update(mr)
    pipeline = env.pipeline(mr, commit, {"secret_detection": {"secret_detection":
        {
            "scan": {"type": "secret_detection"},
            "vulnerabilities": [
                {"name": "AWS access token", "raw_source_code_extract": value, "severity": "Critical",
                 "location": {"file": "services/pipeline/config.py", "start_line": 1,
                              "commit": {"sha": commit}}}
            ],
        }
    }})  # fmt: skip
    job = env.run(mr, env={"CI_PROJECT_ID": str(mr.project_id), "CI_PIPELINE_ID": str(pipeline)})
    assert job.code == 0, job.out + job.err  # nothing blocks
    assert not any("Secret in the code" in t["notes"][0]["body"] for t in env.threads(mr))
    assert env.summary(mr) is None  # nothing open: no note, and placeholders are not listed (2026-12-09)
    assert "placeholder secrets not raised: 1" in job.err and value not in job.out + job.err


def test_f_sec_08_no_secret_report_warns(env: Harness) -> None:
    mr = blocked_mr(env)
    assert "Secret detection did not run before this review" in (env.summary(mr) or "")


def test_f_sec_13_a_fork_pipeline_passes_without_a_review(env: Harness) -> None:
    mr = env.mr()
    job = env.run(mr, env={"CI_MERGE_REQUEST_SOURCE_PROJECT_ID": "99999"})
    assert job.code == 0 and "MRs from forks" in job.out and env.llm_requests() == []


# ── failures (design §6.1) ───────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("fault", "expected"),
    [
        ({"kind": "quota_exhausted"}, "quota with openai_compatible is used up"),
        ({"kind": "auth"}, "AI review is misconfigured: openai_compatible rejected the credentials."),
        ({"kind": "malformed_json", "times": 100}, "internal error in step 'triage' (reference job-4242)"),
    ],
)
def test_f_fail_03_04_07_provider_failures(env: Harness, fault: dict[str, Any], expected: str) -> None:
    env.scenario(SCENARIO)
    env.llm_faults(fault)
    mr = env.mr()
    job = env.run(mr)
    assert job.code == 2 and expected in job.out, job.out
    assert "Traceback" not in (env.summary(mr) or "") and "Traceback" not in job.out


def test_f_fail_06_invalid_submissions_end_the_step(env: Harness) -> None:
    invalid = {"rules": [rule("triage", tool("submit_triage", affected="not a list"))]}
    env.scenario(invalid)
    job = env.run(env.mr())
    assert (
        job.code == 2
        and "the model's answer did not have the required format (reference job-4242)" in job.out
    )


def test_f_fail_08_an_invalid_project_file(env: Harness) -> None:
    mr = env.mr()
    env.set_rules(mr, "version: 1\ngate:\n  mode: strict\n")
    job = env.run(mr)
    assert job.code == 2 and "AI review not run: ai-review-rules.yaml line 3: 'gate.mode'" in job.out
    assert env.llm_requests() == [] and "AI review not run" in (env.summary(mr) or "")


def test_f_fail_09_gitlab_failing_on_publish_then_a_clean_retry(env: Harness) -> None:
    env.scenario(SCENARIO)
    mr = env.mr()
    env.gitlab_fault(
        "bulk_publish$", 500, times=1
    )  # publishing is not repeated blindly: one failure ends the job
    job = env.run(mr)
    assert job.code == 2 and "GitLab did not answer" in job.out
    env.llm.post("/_emu/reset")
    env.scenario(SCENARIO)
    assert env.run(mr).code == 1
    ids = [t["notes"][0]["body"].split("<!-- ai-review:finding ")[1][:10] for t in env.threads(mr)]
    assert len(ids) == len(set(ids)) == 2 and env.inspect(mr)["drafts"] == []  # no duplicates, no leftovers


def test_f_fail_12_a_workspace_larger_than_its_limit(env: Harness) -> None:
    import os

    env.scenario(SCENARIO)
    mr = env.mr()
    env.push(mr, {"services/pipeline/blob.txt": os.urandom(2_000_000).hex()})
    job = env.run(mr, env={"AI_REVIEW_MAX_WORKSPACE_MB": "1"})
    assert job.code == 2 and "larger than its workspace limit" in job.out


def test_f_fail_13_the_job_stops_before_its_time_limit(env: Harness) -> None:
    env.scenario(SCENARIO)
    env.llm_faults({"kind": "hang", "times": 100})
    job = env.run(env.mr(), env={"CI_JOB_TIMEOUT": "125"}, timeout=120)
    assert job.code == 2 and "stopped 2 minutes before the CI job's time limit" in job.out


def test_the_manual_job_reviews_without_blocking(env: Harness) -> None:
    env.scenario(SCENARIO)
    mr = env.mr()
    job = env.run(mr, "--on-demand")
    assert job.code == 0 and len(env.threads(mr)) == 2
    assert env.state_block(mr)["gate"] == "none"  # type: ignore[index]
