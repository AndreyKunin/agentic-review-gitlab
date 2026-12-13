"""Races on real GitLab (test plan §5.5, I-RACE): many MRs at once, pushes seconds apart, people acting while
a review runs, one delivery twice, two pipelines of one MR. The small profile: 2 reviews at once in the
service (``concurrency.max_reviews``), 2 jobs at once on the runner (``limit``)."""

import concurrent.futures
import functools
import json
import threading
import time
from collections.abc import Iterator
from typing import Any

import pytest

from tests.integration.harness import FINISHED, It, Mr
from tests.integration.provision import defaults_file
from tests.unit.engine.test_engine_with_emu import SCENARIO, rule, tool

MAX_REVIEWS = 2  # provision.defaults_file()'s concurrency.max_reviews: the small profile
RUNNER_LIMIT = 2  # runner-values.yaml: limit
SQL = "SQL built by concatenation"


@pytest.fixture
def llm(it: It) -> Iterator[It]:
    yield it
    it.llm_reset()


class Peak:
    """Samples a count in the background; the highest value seen."""

    def __init__(self, count: Any) -> None:
        self.count, self.peak, self._stop = count, 0, threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self) -> None:
        while not self._stop.is_set():
            self.peak = max(self.peak, self.count())
            time.sleep(1)

    def stop(self) -> int:
        self._stop.set()
        self._thread.join()
        return self.peak


def _reviewed(it: It, mr: Mr) -> bool:
    return len(it.threads(mr)) == 2


def test_the_profile_is_what_the_limits_say() -> None:
    assert f"max_reviews: {MAX_REVIEWS}" in defaults_file()


def test_i_race_01_seven_mrs_at_once_stay_within_the_limits(it: It, llm: It) -> None:
    it.scenario({"rules": SCENARIO["rules"] * 7})
    # the service: seven comments at once (no runner in the way)
    # the MRs one after another: seven branches made at once overload the local GitLab's Gitaly ("Deadline
    # Exceeded", seen 2026-12-06); what races is the reviews, below
    mrs = [it.mr("tier2", labels=["ai-review::skip"]) for _ in range(7)]
    for mr in mrs:
        it.wait_pipeline(mr)
    peak = Peak(lambda: len(it.running_reviews()))
    try:
        with concurrent.futures.ThreadPoolExecutor(7) as pool:
            list(pool.map(lambda mr: it.comment(mr, "/ai-review"), mrs))
        for mr in mrs:
            it.until(functools.partial(_reviewed, it, mr), 900, f"!{mr.iid} was never reviewed")
    finally:
        most = peak.stop()
    assert 1 <= most <= MAX_REVIEWS, most
    for mr in mrs:
        (review,) = it.reviews(mr)
        assert review["status"] == "succeeded", review

    # the runner: seven Tier 1 pipelines at once
    project = it.projects["tier1"]["sample-monorepo"]
    running = Peak(
        lambda: len(
            it._ok(it.dev.get(f"/projects/{project}/jobs", params={"scope[]": "running", "per_page": 100}))
        )
    )
    try:
        tier1 = [it.mr("tier1") for _ in range(7)]  # seven pipelines within seconds
        for mr in tier1:
            job = it.jobs(mr, it.wait_pipeline(mr, timeout_s=1800))["ai-review"]
            assert job["status"] == "failed", it.job_log(mr, job)[-3000:]  # blocked: each was reviewed
            assert len(it.threads(mr)) == 2
    finally:
        most = running.stop()
    assert 1 <= most <= RUNNER_LIMIT, most
    assert it.service_log_errors("40m") == []


def test_i_race_02_an_older_pipeline_is_superseded_by_a_push(it: It, llm: It) -> None:
    it.scenario({"rules": SCENARIO["rules"] * 2})
    mr = it.mr("tier2")
    first = it.until(lambda: it.pipelines(mr), 60, "no pipeline for the new MR")[0]
    newer = it.commit(mr, {"services/pipeline/later.txt": "later\n"}, "a push seconds later")
    older = it.wait_pipeline(mr, first["sha"])
    old_job = it.jobs(mr, older)["ai-review"]
    log = it.job_log(mr, old_job)
    # either the job ran and the service called it superseded, or — when the runner was busy and the job had
    # not started — GitLab's "auto-cancel redundant pipelines" cancelled it (seen in M5's first full run)
    cancelled = old_job["status"] == "canceled" and old_job["started_at"] is None
    print(f"I-RACE-02: the older pipeline's job was {'cancelled by GitLab' if cancelled else 'superseded'}")
    assert cancelled or "superseded" in log, (old_job["status"], log[-3000:])
    pipeline = it.wait_pipeline(mr, newer)
    job = it.jobs(mr, pipeline)["ai-review"]
    assert job["status"] == "failed", it.job_log(mr, job)[-3000:]
    assert it.state_block(mr)["gate_sha"] == newer  # the gate is the newer commit's
    assert len(it.threads(mr)) == 2  # one set of threads


def test_i_race_03_a_thread_resolved_while_a_review_runs_stays_resolved(it: It, llm: It) -> None:
    it.scenario(SCENARIO)
    mr = it.mr("tier2")
    assert it.jobs(mr, it.wait_pipeline(mr))["ai-review"]["status"] == "failed"
    sql = next(t for t in it.threads(mr) if SQL in t["notes"][0]["body"])
    it.scenario(SCENARIO)
    it.llm_faults(
        {"kind": "slow", "delay_s": 20, "match": {"system_contains": "Review step: verify"}, "times": 1}
    )
    it.comment(mr, "/ai-review full")
    it.until(lambda: any(r["kind"] == "on_demand_full" for r in it.running_reviews()), 300, "no review ran")
    thread = f"/projects/{mr.project_id}/merge_requests/{mr.iid}/discussions/{sql['id']}"
    # a person disputes the blocker while the review runs: a reason, then resolved
    it._ok(it.dev.post(f"{thread}/notes", json={"body": "The id is validated as an integer by the router."}))
    it._ok(it.dev.put(thread, params={"resolved": True}))
    it.until(lambda: not it.running_reviews(), 600, "the review never finished")
    sql = next(t for t in it.threads(mr) if SQL in t["notes"][0]["body"])
    assert sql["notes"][0]["resolved"], sql  # left resolved, and nothing said: that review did not judge it
    assert sql["notes"][-1]["body"] == "The id is validated as an integer by the router."
    assert len(it.threads(mr)) == 2
    judged = tool("submit_judgments", judgments=[{"id": "R1", "verdict": "valid", "reason": "Validated."}])
    it.scenario({"rules": [rule("replies", judged)]})
    calls = len(it.llm_requests())
    pipeline = it.new_pipeline(mr)
    job = it.jobs(mr, it.wait_pipeline(mr, pipeline["sha"]))["ai-review"]
    assert job["status"] == "success", it.job_log(mr, job)[-3000:]  # the next review accepted the reason
    assert len(it.llm_requests()) == calls + 1  # the one judgment (since 2026-12-09)


def test_i_race_04_an_on_demand_review_and_a_gate_check_run_one_after_the_other(it: It, llm: It) -> None:
    it.scenario({"rules": SCENARIO["rules"] * 2})
    mr = it.mr("tier2")
    it.comment(mr, "/ai-review")  # while the MR's first pipeline asks for its gate
    peak = Peak(lambda: sum(r["merge_request_iid"] == mr.iid for r in it.running_reviews()))
    try:
        it.wait_pipeline(mr)
        it.until(
            lambda: (
                len(it.reviews(mr)) >= 1
                and all(r["status"] not in ("queued", "running") for r in it.reviews(mr))
            ),
            600,
            "the reviews never finished",
        )
    finally:
        most = peak.stop()
    assert most == 1, most  # never two reviews of one MR at once
    assert len(it.threads(mr)) == 2  # no duplicates


def test_i_race_05_a_delivery_replayed_with_its_uuid_is_processed_once(it: It, llm: It) -> None:
    it.scenario({"rules": SCENARIO["rules"] * 2})
    mr = it.mr("tier2", labels=["ai-review::skip"])
    it.wait_pipeline(mr)
    asked = it.comment(mr, "/ai-review")
    it.until(lambda: len(it.threads(mr)) == 2, 600, "the comment was not handled")
    (hook,) = it._ok(it.ops.get(f"/projects/{mr.project_id}/hooks"))
    events = it._ok(
        it.ops.get(f"/projects/{mr.project_id}/hooks/{hook['id']}/events", params={"per_page": 20})
    )
    (event,) = [
        e
        for e in events
        if (e["request_data"].get("object_attributes") or {}).get("id") == asked["notes"][0]["id"]
    ]
    headers = {k: v for k, v in event["request_headers"].items() if k.lower() != "x-gitlab-token"}
    headers["X-Gitlab-Token"] = it.webhook_secret
    replayed = it.service.post(
        "/v1/gitlab-events", content=json.dumps(event["request_data"]), headers=headers
    )
    assert replayed.status_code == 202, replayed.text  # a repeat is acknowledged and does nothing
    time.sleep(30)
    (review,) = it.reviews(mr)
    assert review["status"] == "succeeded" and len(it.threads(mr)) == 2


def test_i_race_06_two_tier_1_pipelines_of_one_mr_run_one_after_the_other(it: It, llm: It) -> None:
    it.scenario({"rules": SCENARIO["rules"] * 2})
    mr = it.mr("tier1")
    first = it.until(lambda: it.pipelines(mr), 60, "no pipeline for the new MR")[0]
    second = it.new_pipeline(mr)
    jobs = []
    for pipeline in (first, second):

        def done(pipeline: dict[str, Any] = pipeline) -> dict[str, Any] | None:
            found = it._ok(it.dev.get(f"/projects/{mr.project_id}/pipelines/{pipeline['id']}"))
            return found if found["status"] in FINISHED else None

        it.until(done, 900, f"pipeline {pipeline['id']} never finished")
        jobs.append(it.jobs(mr, pipeline)["ai-review"])
    a, b = sorted(jobs, key=lambda j: j["started_at"])
    assert a["finished_at"] <= b["started_at"], (a, b)  # resource_group: one after the other
    logs = [it.job_log(mr, j) for j in (a, b)]
    assert a["status"] == b["status"] == "failed", logs
    assert "re_review" in logs[1], logs[1][-3000:]  # the second reviewed the commit again (2026-12-13)
    assert len(it.threads(mr)) == 2
