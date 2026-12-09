"""End to end on real GitLab (test plan §5.4, I-E2E): MR pipelines on the cluster's runner, the AI review jobs
from the platform project, the installed service (Tier 2) or the job alone (Tier 1)."""

import json
import time
from typing import Any

import pytest

from tests.fixtures.samples import BASE_FILES, reference_files
from tests.functional.test_tier2 import ANSWER, ANSWER_RULE
from tests.integration.harness import It, Mr
from tests.unit.engine.test_engine_with_emu import FIX_SCENARIO, SCENARIO

TIERS = pytest.mark.parametrize("tier", ["tier2", "tier1"])
DB = "services/pipeline/db.py"
BLOCKED = "**Verdict:** ❌ 1 blocking issue"
FORBIDDEN = "AI review is not allowed for this project."


def blocked(it: It, tier: str) -> tuple[Mr, dict[str, dict[str, Any]]]:
    """A planted MR whose first pipeline the review blocked; the MR and that pipeline's jobs."""
    it.scenario(SCENARIO)
    mr = it.mr(tier)
    jobs = it.jobs(mr, it.wait_pipeline(mr))
    log = it.job_log(mr, jobs["ai-review"])
    assert jobs["ai-review"]["status"] == "failed", log[-3000:]
    return mr, jobs


@pytest.mark.parametrize("tier", ["tier2", "tier1"], ids=["I-E2E-01", "I-E2E-06"])
def test_a_planted_mr_is_blocked_with_threads_on_its_lines(it: It, tier: str) -> None:
    mr, jobs = blocked(it, tier)
    assert jobs["ai-review: review now"]["status"] == "manual"
    threads = it.threads(mr)
    assert len(threads) == 2, it.job_log(mr, jobs["ai-review"])[-3000:]  # critical SQL; the lowered finding
    paths = {t["notes"][0]["position"]["new_path"] for t in threads}
    assert DB in paths
    assert BLOCKED in (it.summary(mr) or "")


@TIERS
def test_i_e2e_02_03_a_fix_unblocks_and_later_pushes_need_no_model(it: It, tier: str) -> None:
    mr, _ = blocked(it, tier)
    it.scenario(FIX_SCENARIO)
    fix = it.commit(mr, {DB: BASE_FILES[DB]}, "parameterise the query")
    pipeline = it.wait_pipeline(mr, fix)
    job = it.jobs(mr, pipeline)["ai-review"]
    assert job["status"] == "success" and pipeline["status"] == "success", it.job_log(mr, job)[-3000:]
    sql = next(t for t in it.threads(mr) if "SQL built by concatenation" in t["notes"][0]["body"])
    assert sql["notes"][0]["resolved"] and sql["notes"][-1]["body"].startswith("✅ Fixed in")

    calls = len(it.llm_requests())
    later = it.commit(mr, {"services/pipeline/later.txt": "later\n"}, "more")
    job = it.jobs(mr, it.wait_pipeline(mr, later))["ai-review"]
    log = it.job_log(mr, job)
    assert job["status"] == "success" and "not_needed" in log, log[-3000:]
    assert len(it.llm_requests()) == calls  # the model got nothing
    assert job["duration"] < 60, job["duration"]  # "in seconds": no review, only the gate


@pytest.mark.parametrize("tier", ["tier2", "tier1"], ids=["I-E2E-05-tier2", "I-E2E-05-tier1"])
def test_i_e2e_05_the_manual_job_reviews_and_never_fails_the_pipeline(it: It, tier: str) -> None:
    mr, jobs = blocked(it, tier)
    it.scenario(SCENARIO)
    job = it.play(mr, jobs["ai-review: review now"])
    assert job["status"] == "success", it.job_log(mr, job)[-3000:]
    assert len(it.threads(mr)) == 2  # the same findings: no duplicate threads


def test_i_e2e_04_a_comment_reviews_and_a_question_is_answered(it: It) -> None:
    it.scenario({"rules": [ANSWER_RULE, *SCENARIO["rules"]]})
    mr = it.mr("tier2", labels=["ai-review::skip"])  # its pipeline is not reviewed: only the comment is
    job = it.jobs(mr, it.wait_pipeline(mr))["ai-review"]
    assert job["status"] == "success" and "ai-review::skip" in it.job_log(mr, job)
    assert it.threads(mr) == []

    it.comment(mr, "/ai-review")  # a real note webhook to the service
    it.until(lambda: len(it.threads(mr)) == 2, 600, "the on-demand review left no threads")

    asked = it.comment(mr, "/ai-review ask is the SQL in db.py safe?")
    reply = it.until(lambda: it.bot_replies(mr, asked["id"]), 300, "the question got no answer")
    assert len(reply) == 1 and reply[0]["body"].startswith(ANSWER), reply


@pytest.mark.parametrize("tier", ["tier2", "tier1"], ids=["I-E2E-08-tier2", "I-E2E-08-tier1"])
def test_i_e2e_08_a_project_forbidding_external_processing_is_never_reviewed(it: It, tier: str) -> None:
    it.scenario(SCENARIO)
    calls = len(it.llm_requests())
    mr = it.mr(tier, sample="sample-forbidden", branch="change")
    job = it.jobs(mr, it.wait_pipeline(mr))["ai-review"]
    log = it.job_log(mr, job)
    assert job["status"] == "success" and FORBIDDEN in log, log[-3000:]
    assert len(it.llm_requests()) == calls and it.summary(mr) is None


def test_i_e2e_07_a_large_mr_is_reviewed_whole_within_its_limits(it: It) -> None:
    it.scenario(FIX_SCENARIO)  # the review finds nothing: what is measured is the reading
    before = len(it.llm_requests())
    started = time.monotonic()
    mr = it.mr("tier2", branch="reference")  # 120 files of 100 changed lines
    pipeline = it.wait_pipeline(mr, timeout_s=1800)
    job = it.jobs(mr, pipeline)["ai-review"]
    assert job["status"] == "success", it.job_log(mr, job)[-3000:]
    assert time.monotonic() - started < 1800  # the review time limit (design §2)
    requests = it.llm_requests()[before:]
    firsts = [
        json.dumps(r["body"]["messages"][1])
        for r in requests
        if len(r["body"].get("messages", [])) == 2
        and "Review step: review" in json.dumps(r["body"]["messages"][0])
    ]
    assert len(firsts) == 1  # one review conversation, never a batch
    assert all(path in firsts[0] for path in reference_files())
    (review,) = it.reviews(mr)
    usage = review["usage"]
    assert review["status"] == "succeeded" and 0 < usage["input_tokens"] <= 300_000, (
        review
    )  # budget.per_review
    assert usage["output_tokens"] <= 30_000
    print(f"I-E2E-07 usage (design §7): {usage}, {time.monotonic() - started:.0f} s")


FORK = "MRs from forks are reviewed on request"


def test_i_e2e_09_a_forks_mr_is_reviewed_on_a_developers_request(it: It) -> None:
    it.scenario(SCENARIO)
    calls = len(it.llm_requests())
    mr = it.fork_mr()
    pipeline = it.wait_pipeline(mr)
    # the MR's author is a Developer of the original, so GitLab 19.6 ran the MR's pipeline in the original
    # (seen 2026-12-05); a contributor without access gets it in the fork, with the fork's ID token (F-SEC-09,
    # F-SEC-12). Either way the job knows the MR comes from a fork.
    assert pipeline["project_id"] in (mr.project_id, mr.source_project_id)
    job = it.jobs(mr, pipeline)["ai-review"]
    log = it.job_log(mr, job)
    assert job["status"] == "success" and FORK in log, log[-3000:]
    assert len(it.llm_requests()) == calls and it.threads(mr) == []

    it.comment(mr, "/ai-review")  # a Developer of the original project asks
    it.until(lambda: len(it.threads(mr)) == 2, 600, "the fork's MR was not reviewed on request")
    (review,) = it.reviews(mr)
    assert review["status"] == "succeeded" and review["kind"] == "on_demand", review
