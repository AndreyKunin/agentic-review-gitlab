"""Failures on real GitLab (test plan §5.6, I-FAIL): the service's pod deleted, the model or GitLab gone, a
job's time limit, a NetworkPolicy, a configuration change and a ``helm upgrade`` while reviews run. Tier 2:
the service is what these scenarios put under stress.

GitLab is the developer's own, so I-FAIL-03 does not restart it: GitLab becomes unreachable for the service
(its NetworkPolicy) while the review publishes — what the service sees of a GitLab restart."""

import json
import os
import subprocess
import threading
import time
from collections.abc import Iterator
from typing import Any

import pytest
import yaml

from tests.integration.harness import It, Mr
from tests.integration.provision import LLM_HOST
from tests.unit.engine.test_engine_with_emu import SCENARIO

SQL = "SQL built by concatenation"
UNAVAILABLE = "⚠️ AI review could not finish"
STILL_RUNNING = "AI review is still running"
BLOCKED = "❌ 1 blocking issue"


@pytest.fixture
def llm(it: It) -> Iterator[It]:
    """llm-emu to this test alone: faults match requests, not MRs, so a review still finishing from an earlier
    test (seen in a full run: it used up I-FAIL-01's slow verify) must be over before the faults are set."""
    it.until(lambda: not it.running_reviews(), 900, "earlier reviews never finished")
    it.llm_reset()
    yield it
    it.llm_reset()


@pytest.fixture
def egress(it: It) -> Iterator[list[dict[str, Any]]]:
    """The service's NetworkPolicy egress as installed — put back after the test, whatever it changed."""
    installed = it.service_egress()
    yield installed
    it.patch_service_egress(installed)


def _review_requests(it: It) -> int:
    return sum("Review step: review" in json.dumps(r) for r in it.llm_requests())


def _slow_on_demand(it: It, delay_s: float) -> Mr:
    """An MR (skip label: its pipeline does not review) whose on-demand review is held in its verify step."""
    it.scenario({"rules": SCENARIO["rules"] * 3})
    it.llm_faults(
        {"kind": "slow", "delay_s": delay_s, "match": {"system_contains": "Review step: verify"}, "times": 1}
    )
    mr = it.mr("tier2", labels=["ai-review::skip"])
    it.wait_pipeline(mr)
    it.comment(mr, "/ai-review")
    it.wait_for_step("verify")
    return mr


def _done(it: It, mr: Mr, timeout_s: float = 900) -> dict[str, Any]:
    def finished() -> dict[str, Any] | None:
        try:
            reviews = it.reviews(mr)
        except Exception:  # the service restarting
            return None
        return reviews[0] if reviews and reviews[0]["status"] not in ("queued", "running") else None

    found: dict[str, Any] = it.until(finished, timeout_s, f"the review of !{mr.iid} never finished")
    return found


def test_i_fail_01_a_deleted_pod_and_the_new_one_resumes_the_review(it: It, llm: It) -> None:
    mr = _slow_on_demand(it, 60)
    reviews = _review_requests(it)
    it.kubectl("-n", "ai-review", "delete", "pod", "-l", "app.kubernetes.io/name=ai-review", "--wait=false")
    it.service_ready()
    review = _done(it, mr)
    assert review["status"] == "succeeded" and review["attempts"] == 2, review
    assert _review_requests(it) == reviews  # resumed from its saved steps: the review step was not redone
    assert len(it.threads(mr)) == 2  # no duplicates


def test_i_fail_02_a_model_outage_is_a_warning_and_the_retry_resumes(it: It, llm: It) -> None:
    it.scenario(SCENARIO)
    it.llm_faults(
        {"kind": "server_error", "match": {"system_contains": "Review step: verify"}, "times": 1000}
    )
    mr = it.mr("tier2")
    pipeline = it.wait_pipeline(mr)
    job = it.jobs(mr, pipeline)["ai-review"]
    log = it.job_log(mr, job)
    assert job["status"] == "failed" and job["allow_failure"] is True, log[-3000:]  # exit 2
    assert pipeline["status"] == "success"  # passed with warnings
    assert UNAVAILABLE in (it.summary(mr) or "")
    it.llm_reset()  # the model is back
    it.scenario(SCENARIO)
    retried = it._ok(it.dev.post(f"/projects/{job['pipeline']['project_id']}/jobs/{job['id']}/retry"))
    done = it.until(lambda: _finished_job(it, retried), 900, "the retried job never finished")
    log = it.job_log(mr, done)
    assert done["status"] == "failed" and "exit code 1" in log, log[-3000:]  # blocked
    assert BLOCKED in (it.summary(mr) or ""), log[-3000:]
    assert _review_requests(it) == 0  # the triage and review steps were reused: only verify was asked again
    assert len(it.threads(mr)) == 2


def _finished_pipeline(it: It, pipeline: dict[str, Any]) -> dict[str, Any]:
    path = f"/projects/{pipeline['project_id']}/pipelines/{pipeline['id']}"

    def finished() -> dict[str, Any] | None:
        found: dict[str, Any] = it._ok(it.dev.get(path))
        return found if found["status"] in ("success", "failed", "canceled", "skipped", "manual") else None

    done: dict[str, Any] = it.until(finished, 900, f"pipeline {pipeline['id']} never finished")
    return done


def _finished_job(it: It, job: dict[str, Any]) -> dict[str, Any] | None:
    found: dict[str, Any] = it._ok(it.dev.get(f"/projects/{job['pipeline']['project_id']}/jobs/{job['id']}"))
    return found if found["status"] in ("success", "failed", "canceled") else None


def test_i_fail_03_gitlab_gone_while_the_review_publishes_then_a_clean_retry(
    it: It, llm: It, egress: list[dict[str, Any]]
) -> None:
    it.scenario({"rules": SCENARIO["rules"] * 2})
    it.llm_faults(
        {"kind": "slow", "delay_s": 60, "match": {"system_contains": "Review step: verify"}, "times": 1}
    )
    mr = it.mr("tier2")
    it.wait_for_step("verify")
    it.patch_service_egress([rule for rule in egress if not any("ipBlock" in p for p in rule.get("to", []))])
    it.until(lambda: not it.service_reaches_gitlab(), 120, "the NetworkPolicy never blocked GitLab")
    pipeline = it.wait_pipeline(mr)  # the verify step ends; publishing finds no GitLab
    job = it.jobs(mr, pipeline)["ai-review"]
    log = it.job_log(mr, job)
    assert job["status"] == "failed" and job["allow_failure"] is True, log[-3000:]  # a warning, exit 2
    it.patch_service_egress(egress)
    it.until(it.service_reaches_gitlab, 120, "GitLab never came back for the service")
    retried = it._ok(it.dev.post(f"/projects/{job['pipeline']['project_id']}/jobs/{job['id']}/retry"))
    done = it.until(lambda: _finished_job(it, retried), 900, "the retried job never finished")
    log = it.job_log(mr, done)
    assert done["status"] == "failed" and "exit code 1" in log, log[-3000:]  # blocked
    ids = [t["notes"][0]["body"].split("<!-- ai-review:finding ")[1][:10] for t in it.threads(mr)]
    assert len(ids) == len(set(ids)) == 2  # no duplicates
    bot = it.users["bot"]["token"]
    drafts = it.dev.get(
        f"/projects/{mr.project_id}/merge_requests/{mr.iid}/draft_notes", headers={"PRIVATE-TOKEN": bot}
    )
    assert drafts.status_code == 200 and drafts.json() == []  # no leftover drafts


def test_i_fail_04_the_job_stops_before_its_time_limit_and_the_retry_gets_the_outcome(
    it: It, llm: It
) -> None:
    project = it.project(
        "tier2",
        {"include": [it.component_include({"timeout": "3m"})],
         "workflow": {"rules": [{"if": '$CI_PIPELINE_SOURCE == "merge_request_event"'}]}},
    )  # fmt: skip
    it.scenario(SCENARIO)
    it.llm_faults(
        {"kind": "slow", "delay_s": 100, "match": {"system_contains": "Review step: verify"}, "times": 1}
    )
    mr = it.mr("tier2", project=project)
    it.wait_pipeline(mr)
    # GitLab may start two MR pipelines for a new project's first MR (seen in batch 2): the second waits for
    # the MR's resource_group and then reuses the outcome — the job that stopped itself is the first one's
    pipelines = [_finished_pipeline(it, p) for p in it.pipelines(mr)]
    jobs = [(p, it.jobs(mr, p)["ai-review"]) for p in pipelines]
    stopped = [(p, j, log) for p, j in jobs if STILL_RUNNING in (log := it.job_log(mr, j))]
    assert stopped, [it.job_log(mr, j)[-1500:] for _, j in jobs]
    pipeline, job, log = stopped[0]
    assert job["allow_failure"] is True, log[-3000:]  # exit 2, 2 minutes before the 3 m limit
    assert job["duration"] < 150 and pipeline["status"] == "success", (job["duration"], pipeline["status"])
    assert _done(it, mr)["status"] == "succeeded"  # the review went on in the service
    retried = it._ok(it.dev.post(f"/projects/{job['pipeline']['project_id']}/jobs/{job['id']}/retry"))
    done = it.until(lambda: _finished_job(it, retried), 600, "the retried job never finished")
    log = it.job_log(mr, done)
    # GitLab's Retry is a new job (a new check of the commit): the finished outcome comes back as "reused"
    reused = "already checked by AI review: blocked" in log
    assert done["status"] == "failed" and "exit code 1" in log and (reused or BLOCKED in log), log[-3000:]


def test_i_fail_05_a_policy_blocking_the_model_fails_only_the_review(
    it: It, llm: It, egress: list[dict[str, Any]]
) -> None:
    to_llm = [r for r in egress if any("namespaceSelector" in p for p in r.get("to", []))]
    assert to_llm, egress
    it.patch_service_egress([r for r in egress if r not in to_llm])
    it.until(lambda: not it.service_reaches(LLM_HOST, 8080), 120, "the NetworkPolicy never blocked llm-emu")
    it.scenario(SCENARIO)
    mr = it.mr("tier2")
    pipeline = it.wait_pipeline(mr)
    job = it.jobs(mr, pipeline)["ai-review"]
    log = it.job_log(mr, job)
    assert job["status"] == "failed" and job["allow_failure"] is True, log[-3000:]
    assert UNAVAILABLE in (it.summary(mr) or "")  # the failure message, posted: GitLab is not affected
    assert it.service.get("/readyz").status_code == 200  # nor is the service
    assert it.llm_requests() == []


def test_i_fail_06_a_configuration_change_during_a_review(it: It, llm: It) -> None:
    admin = {"Authorization": f"Bearer {it.users['ops']['token']}"}
    mr = _slow_on_demand(it, 30)
    got = it.service.get("/v1/configuration", headers=admin)
    assert got.status_code == 200, got.text
    original, data = got.content, yaml.safe_load(got.content)
    data["concurrency"]["max_questions"] = data["concurrency"].get("max_questions", 2) + 1
    yaml_type = {"Content-Type": "application/yaml"}
    put = it.service.put(
        "/v1/configuration",
        content=yaml.safe_dump(data).encode(),
        headers={**admin, **yaml_type, "If-Match": got.headers["etag"]},
    )
    assert put.status_code in (200, 202), put.text
    revision = put.json()["revision"]
    try:
        active = it.until(lambda: _revision(it, revision, admin), 300, "the new configuration never started")
        assert active["status"] == "active", active
        review = _done(it, mr)
        assert review["status"] == "succeeded" and len(it.threads(mr)) == 2, (
            review
        )  # resumed after the restart
        now = yaml.safe_load(it.service.get("/v1/configuration", headers=admin).content)
        assert now["concurrency"]["max_questions"] == data["concurrency"]["max_questions"]
    finally:  # the profile back as it was
        current = it.service.get("/v1/configuration", headers=admin)
        back = it.service.put(
            "/v1/configuration",
            content=original,
            headers={**admin, **yaml_type, "If-Match": current.headers["etag"]},
        )
        assert back.status_code in (200, 202), back.text
        it.until(lambda: _revision(it, back.json()["revision"], admin), 300, "the profile never came back")


def _revision(it: It, number: int, admin: dict[str, str]) -> dict[str, Any] | None:
    try:
        answer = it.service.get(f"/v1/configuration/revisions/{number}", headers=admin)
    except Exception:  # restarting
        return None
    if answer.status_code == 200 and answer.json()["status"] != "pending":
        found: dict[str, Any] = answer.json()
        return found
    return None


def test_i_fail_07_a_helm_upgrade_during_a_review(it: It, llm: It) -> None:
    mr = _slow_on_demand(it, 60)
    most: list[Any] = [0, []]
    stop = threading.Event()

    def count() -> None:  # Recreate: the old pod has stopped before the new one is created
        while not stop.is_set():
            # a stopped pod's object may still be listed (Succeeded/Failed): only pods that can run count
            seen = [(p["metadata"]["name"], p["status"].get("phase")) for p in it.service_pods()]
            live = [s for s in seen if s[1] in ("Pending", "Running")]
            if len(live) > most[0]:
                most[0], most[1] = len(live), seen
            time.sleep(1)

    watcher = threading.Thread(target=count, daemon=True)
    watcher.start()
    try:
        upgrade = subprocess.run(
            ["docker", "run", "--rm", "--network", os.environ["IT_NETWORK"],
             "-v", f"{os.environ['IT_HOST_REPO']}/deploy/helm:/charts:ro",
             "-v", f"{os.environ['IT_HOST_STATE']}/kubeconfig:/kube/config:ro",
             "-e", "KUBECONFIG=/kube/config",
             os.environ["IT_HELM_IMAGE"], "upgrade", "ai-review", "/charts/ai-review", "-n", "ai-review",
             "--reuse-values", "--set-string", f"podAnnotations.it-upgrade={int(time.time())}", "--wait",
             "--timeout", "5m"],
            capture_output=True, text=True, timeout=600,
        )  # fmt: skip
        assert upgrade.returncode == 0, upgrade.stderr[-2000:]
        it.service_ready()
        review = _done(it, mr)
    finally:
        stop.set()
        watcher.join()
    assert most[0] == 1, most  # never two service pods that can run at once (strategy Recreate)
    assert review["status"] == "succeeded" and review["attempts"] == 2, review  # resumed in the new pod
    assert len(it.threads(mr)) == 2
