"""Failures on real GitLab (test plan §5.6, I-FAIL): the service's pod deleted, the model or GitLab gone, a
job's time limit, a NetworkPolicy, a configuration change and a ``helm upgrade`` while reviews run. Tier 2:
the service is what these scenarios put under stress.

GitLab is the developer's own, so I-FAIL-03 does not restart it: GitLab becomes unreachable for the service
(its NetworkPolicy) while the review publishes — what the service sees of a GitLab restart."""

import json
import os
import subprocess
import uuid
from collections.abc import Iterator
from typing import Any

import pytest

from tests.integration.events import Peak
from tests.integration.harness import It, Mr
from tests.integration.provision import LLM_HOST
from tests.unit.engine.test_engine_with_emu import SCENARIO, SCENARIO_AGAIN

SQL = "SQL built by concatenation"
UNAVAILABLE = "⚠️ AI review could not finish"
STILL_RUNNING = "AI review is still running"
BLOCKED = "❌ 1 blocking issue"


@pytest.fixture
def llm(it: It) -> Iterator[It]:
    """llm-emu to this test alone: faults match requests, not MRs, so a review still finishing from an earlier
    test (seen in a full run: it used up I-FAIL-01's slow verify) must be over before the faults are set."""
    it.until(lambda: not it.running_reviews())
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


HOLD_VERIFY = {"kind": "hang", "match": {"system_contains": "Review step: verify"}, "times": 1}


def _held_on_demand(it: It) -> Mr:
    """An MR (skip label: its pipeline does not review) whose on-demand review is held in its verify step
    until the test releases it (``it.llm_release()``) or the request's connection ends with its pod."""
    it.scenario({"rules": SCENARIO["rules"] * 3})
    it.llm_faults(HOLD_VERIFY)
    mr = it.mr("tier2", labels=["ai-review::skip"])  # no pipeline: the label leaves it no job
    it.comment(mr, "/ai-review")
    it.wait_for_step("verify")
    return mr


def test_i_fail_01_a_deleted_pod_and_the_new_one_resumes_the_review(it: It, llm: It) -> None:
    mr = _held_on_demand(it)
    reviews = _review_requests(it)
    it.kubectl("-n", "ai-review", "delete", "pod", "-l", "app.kubernetes.io/name=ai-review", "--wait=false")
    it.service_ready()
    review = it.review_done(mr)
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
    done = it.wait_job(retried)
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

    done: dict[str, Any] = it.until(finished)
    return done


def test_i_fail_03_gitlab_gone_while_the_review_publishes_then_a_clean_retry(
    it: It, llm: It, egress: list[dict[str, Any]]
) -> None:
    it.scenario(SCENARIO_AGAIN)  # the retry reviews again
    it.llm_faults(HOLD_VERIFY)
    mr = it.mr("tier2")
    it.wait_for_step("verify")
    it.patch_service_egress([rule for rule in egress if not any("ipBlock" in p for p in rule.get("to", []))])
    it.until(lambda: not it.service_reaches_gitlab())
    it.cut_connections(it.settings.host, 80)  # and the service keeps none it opened before
    it.llm_release()  # the verify step ends; publishing finds no GitLab
    pipeline = it.wait_pipeline(mr)
    job = it.jobs(mr, pipeline)["ai-review"]
    log = it.job_log(mr, job)
    assert job["status"] == "failed" and job["allow_failure"] is True, log[-3000:]  # a warning, exit 2
    it.patch_service_egress(egress)
    it.until(it.service_reaches_gitlab)
    retried = it._ok(it.dev.post(f"/projects/{job['pipeline']['project_id']}/jobs/{job['id']}/retry"))
    done = it.wait_job(retried)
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
        {**it.review_jobs(timeout="3m"),
         "workflow": {"rules": [{"if": '$CI_PIPELINE_SOURCE == "merge_request_event"'}]}},
    )  # fmt: skip
    it.scenario(SCENARIO_AGAIN)  # the retry reviews again
    it.llm_faults(HOLD_VERIFY)  # held until the job has stopped itself
    mr = it.mr("tier2", project=project)
    it.wait_pipeline(mr)
    # GitLab may start two MR pipelines for a new project's first MR (seen in batch 2): the second waits for
    # the MR's resource_group and then reviews again — the job that stopped itself is the first one's
    pipelines = [_finished_pipeline(it, p) for p in it.pipelines(mr)]
    jobs = [(p, it.jobs(mr, p)["ai-review"]) for p in pipelines]
    stopped = [(p, j, log) for p, j in jobs if STILL_RUNNING in (log := it.job_log(mr, j))]
    assert stopped, [it.job_log(mr, j)[-1500:] for _, j in jobs]
    pipeline, job, log = stopped[0]
    assert job["allow_failure"] is True, log[-3000:]  # exit 2, 2 minutes before the 3 m limit
    assert job["failure_reason"] != "job_execution_timeout" and pipeline["status"] == "success", job
    it.llm_release()
    assert it.review_done(mr)["status"] == "succeeded"  # the review went on in the service
    retried = it._ok(it.dev.post(f"/projects/{job['pipeline']['project_id']}/jobs/{job['id']}/retry"))
    done = it.wait_job(retried)
    log = it.job_log(mr, done)
    # GitLab's Retry is a new job, a new check of the commit: it reviews the commit again (2026-12-13)
    assert done["status"] == "failed" and "exit code 1" in log and BLOCKED in log, log[-3000:]


def test_i_fail_05_a_policy_blocking_the_model_fails_only_the_review(
    it: It, llm: It, egress: list[dict[str, Any]]
) -> None:
    to_llm = [r for r in egress if any("namespaceSelector" in p for p in r.get("to", []))]
    assert to_llm, egress
    it.patch_service_egress([r for r in egress if r not in to_llm])
    it.until(lambda: not it.service_reaches(LLM_HOST, 8080))
    it.scenario(SCENARIO)
    mr = it.mr("tier2")
    pipeline = it.wait_pipeline(mr)
    job = it.jobs(mr, pipeline)["ai-review"]
    log = it.job_log(mr, job)
    assert job["status"] == "failed" and job["allow_failure"] is True, log[-3000:]
    assert UNAVAILABLE in (it.summary(mr) or "")  # the failure message, posted: GitLab is not affected
    assert it.service.get("/readyz").status_code == 200  # nor is the service
    assert it.llm_requests() == []


def test_i_fail_07_a_helm_upgrade_during_a_review(it: It, llm: It) -> None:
    mr = _held_on_demand(it)
    seen: list[Any] = []

    def live() -> int:  # Recreate: the old pod has stopped before the new one is created
        # a stopped pod's object may still be listed (Succeeded/Failed): only pods that can run count
        pods = [(p["metadata"]["name"], p["status"].get("phase")) for p in it.service_pods()]
        seen.append(pods)
        return sum(phase in ("Pending", "Running") for _, phase in pods)

    pods = Peak(it.events, live)  # measured at each change of the service's pods
    try:
        upgrade = subprocess.run(
            ["docker", "run", "--rm", "--network", os.environ["IT_NETWORK"],
             "-v", f"{os.environ['IT_HOST_REPO']}/deploy/helm:/charts:ro",
             "-v", f"{os.environ['IT_HOST_STATE']}/kubeconfig:/kube/config:ro",
             "-e", "KUBECONFIG=/kube/config",
             os.environ["IT_HELM_IMAGE"], "upgrade", "ai-review", "/charts/ai-review", "-n", "ai-review",
             "--reuse-values", "--set-string", f"podAnnotations.it-upgrade={uuid.uuid4().hex}"],
            capture_output=True, text=True,
        )  # fmt: skip
        assert upgrade.returncode == 0, upgrade.stderr[-2000:]
        # the rollout's end, not helm's clock (--wait needs one): kubectl's --timeout=0s waits for ever
        it.kubectl("-n", "ai-review", "rollout", "status", "deployment/ai-review", "--timeout=0s")
        it.service_ready()
        review = it.review_done(mr)
    finally:
        most = pods.stop()
    assert most == 1, seen  # never two service pods that can run at once (strategy Recreate)
    assert review["status"] == "succeeded" and review["attempts"] == 2, review  # resumed in the new pod
    assert len(it.threads(mr)) == 2
