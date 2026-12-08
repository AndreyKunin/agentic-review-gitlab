"""The CI/CD component on real GitLab (test plan §5.4, I-CMP): GitLab accepts, includes and expands
``templates/ai-review.yml`` as design §5.5 says. The component is published by setup.sh in
``<group>/platform/ai-review`` and tagged ``1.0.0``."""

import json
import secrets
import string
import time
from collections.abc import Iterator
from typing import Any

import pytest
import yaml

from tests.integration.harness import FINISHED, It
from tests.unit.engine.test_engine_with_emu import FIX_SCENARIO, SCENARIO

EVERY_INPUT = {
    "stage": "review",
    "image": "ai-review:it",
    "timeout": "20m",
    "secret_detection_report": "reports/secrets.json",
    "analyser_artifacts": ["gl-sast-report.json", "dir/a b.json"],
    "runner_tags": ["ai-review", "large"],
}


def _lint(it: It, inputs: dict[str, Any] | None) -> dict[str, Any]:
    component = f"$CI_SERVER_FQDN/{it.settings.group}/platform/ai-review/ai-review@1.0.0"
    include: dict[str, Any] = {"component": component}
    if inputs:
        include["inputs"] = inputs
    content = yaml.safe_dump({"stages": ["test", "review"], "include": [include]}, sort_keys=False)
    project = it.projects["tier1"]["sample-small"]
    response = it.ops.post(f"/projects/{project}/ci/lint", json={"content": content})
    result: dict[str, Any] = it._ok(response)
    return result


@pytest.mark.parametrize("inputs", [None, EVERY_INPUT], ids=["defaults", "every-input"])
def test_i_cmp_01_gitlab_accepts_and_expands_the_component(it: It, inputs: dict[str, Any] | None) -> None:
    result = _lint(it, inputs)
    assert result["valid"] is True, result["errors"]
    merged = yaml.safe_load(result["merged_yaml"])
    given = {**{"stage": "test", "timeout": "35m", "runner_tags": ["ai-review"], "analyser_artifacts": []},
             **(inputs or {})}  # fmt: skip
    for name in ("ai-review", "ai-review: review now"):
        job = {**merged[".ai-review"], **merged[name]} if ".ai-review" in merged else merged[name]
        assert job["stage"] == given["stage"] and job["timeout"] == given["timeout"]
        assert job["tags"] == given["runner_tags"]
        assert job["resource_group"] == "ai-review-$CI_MERGE_REQUEST_IID"
        assert job["id_tokens"]["AI_REVIEW_ID_TOKEN"]["aud"] == "ai-review"
        assert job["image"]["entrypoint"] == [""]
        assert job["needs"] == [{"job": "secret_detection", "artifacts": True, "optional": True}]
        variables = job["variables"]
        assert variables["GIT_STRATEGY"] == "none" and variables["GITLAB_URL"] == "$CI_SERVER_URL"
        assert all(isinstance(v, str) for v in variables.values()), variables
        assert json.loads(variables["AI_REVIEW_REPORTS"]) == given["analyser_artifacts"]
    assert merged["ai-review"]["allow_failure"] == {"exit_codes": [2]}
    assert merged["ai-review: review now"]["allow_failure"] is True
    assert merged["ai-review: review now"]["rules"][0]["when"] == "manual"


# ── I-CMP-02…13: the component in real pipelines ─────────────────────────────

MR_ONLY = {"rules": [{"if": '$CI_PIPELINE_SOURCE == "merge_request_event"'}]}
SECRET_DETECTION = {"template": "Jobs/Secret-Detection.gitlab-ci.yml"}
NO_SECRET_SCAN = "⚠️ Secret detection did not run before this review"
BLOCKED = "**Verdict:** ❌ 1 blocking issue"


@pytest.fixture
def llm(it: It) -> Iterator[It]:
    """llm-emu as each test leaves it: faults and scenarios cleared afterwards."""
    yield it
    it.llm_reset()


def _plain_key() -> str:
    """An AWS-shaped key made at run time (no key is written in the repository), as the recorder planted."""
    alphabet = string.ascii_uppercase + "234567"
    return "AKIA" + "".join(secrets.choice(alphabet) for _ in range(16))


def _lint_content(it: It, content: dict[str, Any]) -> dict[str, Any]:
    project = it.projects["tier1"]["sample-small"]
    found: dict[str, Any] = it._ok(
        it.ops.post(f"/projects/{project}/ci/lint", json={"content": yaml.safe_dump(content)})
    )
    return found


def test_i_cmp_02_the_released_component_resolves_by_version_and_latest(it: It) -> None:
    for ref in ("1.0.0", "~latest"):
        result = _lint_content(it, {"include": [it.component_include(ref=ref)]})
        assert result["valid"] is True, (ref, result["errors"])
    unknown = _lint_content(it, {"include": [it.component_include(ref="9.9.9")]})
    assert unknown["valid"] is False and "content not found" in " ".join(unknown["errors"])
    wrong = _lint_content(it, {"include": [it.component_include({"nonsense": "1"})]})
    assert wrong["valid"] is False and "unknown input arguments: nonsense" in " ".join(wrong["errors"])


def _finished(it: It, pipeline: dict[str, Any]) -> dict[str, Any]:
    path = f"/projects/{pipeline['project_id']}/pipelines/{pipeline['id']}"

    def finished() -> dict[str, Any] | None:
        found: dict[str, Any] = it._ok(it.dev.get(path))
        return found if found["status"] in FINISHED else None

    done: dict[str, Any] = it.until(finished, 900, f"pipeline {pipeline['id']} never finished")
    return done


def test_i_cmp_03_04_the_job_on_kubernetes_and_its_exit_codes(it: It, llm: It) -> None:
    """Kubernetes executor only: the Docker-executor run is the developer's, on their own runner (test plan
    §5.4). ``GITLAB_URL`` comes from the group's variable here: GitLab's ``CI_SERVER_URL`` is
    ``http://localhost``, which a pod cannot reach."""
    it.scenario(SCENARIO)
    mr = it.mr("tier1")  # exit 1: blocked
    it.wait_pipeline(mr)
    # GitLab may start two MR pipelines for one new MR (seen in M5): the later one waits for the MR's
    # resource_group and reports the first one's outcome as "reused" — the verdict is in the one that reviewed
    said_by_job = []
    for pipeline in [_finished(it, p) for p in it.pipelines(mr)]:
        job = it.jobs(mr, pipeline)["ai-review"]
        log = it.job_log(mr, job)
        assert (job["status"], pipeline["status"]) == ("failed", "failed"), log[-3000:]
        assert "Skipping Git checkout" in log  # GIT_STRATEGY: none
        assert '$ if [ -n "$AI_REVIEW_SERVICE_URL" ]' in log  # the script ran: no entrypoint in the way
        said = [line for line in log.splitlines() if " ai-review: " in line or line.startswith("ai-review: ")]
        assert said, log[-3000:]
        said_by_job.append(said[-1])
    assert any("blocking" in line for line in said_by_job), said_by_job
    assert all("blocking" in line or "already checked by AI review: blocked" in line for line in said_by_job)

    it.scenario(FIX_SCENARIO)
    clean = it.mr("tier1", sample="sample-small", branch="change")  # exit 0: passed
    pipeline = it.wait_pipeline(clean)
    job = it.jobs(clean, pipeline)["ai-review"]
    assert (job["status"], pipeline["status"]) == ("success", "success"), it.job_log(clean, job)[-3000:]

    it.llm_reset()
    it.scenario(SCENARIO)
    it.llm_faults({"kind": "server_error", "times": 1000})  # exit 2: the model is down
    down = it.mr("tier1", sample="sample-small", branch="change")
    pipeline = it.wait_pipeline(down)
    job = it.jobs(down, pipeline)["ai-review"]
    log = it.job_log(down, job)
    assert job["status"] == "failed" and job["allow_failure"] is True, log[-3000:]  # passed with warnings
    assert pipeline["status"] == "success" and "exit code 2" in log, log[-3000:]


@pytest.mark.parametrize("tier", ["tier1", "tier2"], ids=["I-CMP-06", "I-CMP-12"])
def test_i_cmp_06_12_the_secret_detection_report_reaches_the_review(it: It, llm: It, tier: str) -> None:
    key = _plain_key()
    pipeline_file = {
        "include": [SECRET_DETECTION, it.component_include()],
        "workflow": MR_ONLY,
        "variables": {"AST_ENABLE_MR_PIPELINES": "true"},  # the template's job in MR pipelines
    }
    project = it.project(tier, pipeline_file)
    it.scenario(SCENARIO)
    mr = it.mr(tier, project=project, files={"services/pipeline/config.py": f'AWS_KEY = "{key}"\n'})
    pipeline = it.wait_pipeline(mr, timeout_s=1500)  # the analyser's image may have to be pulled first
    jobs = it.jobs(mr, pipeline)
    assert jobs["secret_detection"]["status"] == "success", it.job_log(mr, jobs["secret_detection"])[-3000:]
    log = it.job_log(mr, jobs["ai-review"])
    assert jobs["ai-review"]["status"] == "failed" and key not in log, log[-3000:]
    sent = json.dumps(it.llm_requests())
    assert key not in sent and "[REDACTED: " in sent  # the value never reaches the model
    assert any("Secret in the code" in t["notes"][0]["body"] for t in it.threads(mr))
    summary = it.summary(mr) or ""
    assert NO_SECRET_SCAN not in summary and key not in summary


def test_i_cmp_06_without_the_template_the_summary_warns(it: It) -> None:
    it.scenario(SCENARIO)
    mr = it.mr("tier1")  # the samples' pipeline has no Secret Detection: needs … optional keeps it valid
    it.wait_pipeline(mr)
    assert NO_SECRET_SCAN in (it.summary(mr) or "")


SAST = {
    "scan": {"type": "sast"},
    "vulnerabilities": [
        {"name": "B608", "severity": "High", "message": "SQL injection",
         "location": {"file": "services/pipeline/db.py", "start_line": 2}},
    ],
}  # fmt: skip


def test_i_cmp_07_an_analyser_report_of_an_earlier_job_reaches_the_review(it: It, llm: It) -> None:
    pipeline_file = {
        "stages": ["build", "test"],
        "include": [it.component_include({"analyser_artifacts": ["gl-sast-report.json", "missing.json"]})],
        "workflow": MR_ONLY,
        "sast": {
            "stage": "build",
            "image": {"name": it.settings.image, "entrypoint": [""]},
            "variables": {"GIT_STRATEGY": "none"},
            "script": [f"printf '%s' '{json.dumps(SAST)}' > gl-sast-report.json"],
            "artifacts": {"paths": ["gl-sast-report.json"]},
        },
        # the project names the report's job in needs (design §5.5: analyser_artifacts come from needs)
        "ai-review": {
            "needs": [
                {"job": "secret_detection", "artifacts": True, "optional": True},
                {"job": "sast", "artifacts": True},
            ]
        },
    }
    project = it.project("tier1", pipeline_file)
    it.scenario(SCENARIO)
    mr = it.mr("tier1", project=project)
    pipeline = it.wait_pipeline(mr)
    jobs = it.jobs(mr, pipeline)
    log = it.job_log(mr, jobs["ai-review"])
    assert jobs["sast"]["status"] == "success" and jobs["ai-review"]["status"] == "failed", log[-3000:]
    sent = json.dumps(it.llm_requests(), ensure_ascii=False)
    assert "services/pipeline/db.py:2 [high] B608 — SQL injection" in sent
    assert len(it.threads(mr)) == 2  # the missing file was skipped: the review went on


def test_i_cmp_08_stage_tags_and_timeout(it: It, llm: It) -> None:
    pipeline_file = {
        "stages": ["test", "review"],
        "include": [it.component_include({"stage": "review", "timeout": "3m"})],
        "workflow": MR_ONLY,
    }
    project = it.project("tier1", pipeline_file)
    it.scenario(SCENARIO)
    it.llm_faults({"kind": "hang", "times": 1000})
    mr = it.mr("tier1", project=project)
    pipeline = it.wait_pipeline(mr)
    job = it.jobs(mr, pipeline)["ai-review"]
    log = it.job_log(mr, job)
    assert job["stage"] == "review"
    # CI_JOB_TIMEOUT is the input's 180 s: the job stopped itself 2 minutes before it, well before GitLab
    assert "stopped 2 minutes before the CI job's time limit" in log, log[-3000:]
    assert job["allow_failure"] is True and job["duration"] < 150, job["duration"]

    untagged = it.project(
        "tier1", {"include": [it.component_include({"runner_tags": ["no-such-runner"]})], "workflow": MR_ONLY}
    )
    waiting = it.mr("tier1", project=untagged)
    time.sleep(60)  # the cluster's runner (tag ai-review) never picks the job up
    pipelines = it.pipelines(waiting)
    print("I-CMP-08 untagged:", [(p["id"], p["source"], p["status"]) for p in pipelines])
    for pipeline in pipelines:
        job = it.jobs(waiting, pipeline)["ai-review"]
        # pending, or waiting for the MR's resource_group behind the other pipeline's pending job
        assert job["status"] in ("pending", "waiting_for_resource") and job["runner"] is None, job
        it.cancel(pipeline)


def test_i_cmp_09_no_job_outside_merge_request_pipelines(it: It) -> None:
    build = {
        "image": {"name": it.settings.image, "entrypoint": [""]},
        "variables": {"GIT_STRATEGY": "none"},
        "script": ["echo built"],
    }
    project = it.project("tier1", {"include": [it.component_include()], "build": build})
    branch = it._ok(
        it.ops.post(
            f"/projects/{project}/repository/branches", params={"branch": "feature", "ref": "planted"}
        )
    )
    assert branch["name"] == "feature"
    schedule = it._ok(
        it.ops.post(
            f"/projects/{project}/pipeline_schedules",
            json={"description": "nightly", "ref": "main", "cron": "0 3 1 1 *"},
        )
    )
    it._ok(it.ops.post(f"/projects/{project}/pipeline_schedules/{schedule['id']}/play"))

    def finished() -> list[dict[str, Any]] | None:
        found: list[dict[str, Any]] = it._ok(it.ops.get(f"/projects/{project}/pipelines"))
        sources = {p["source"] for p in found}
        done = all(p["status"] in ("success", "failed", "canceled", "skipped") for p in found)
        return found if done and {"push", "schedule"} <= sources else None

    pipelines = it.until(finished, 900, "the branch and scheduled pipelines never finished")
    for pipeline in pipelines:
        jobs = it._ok(it.ops.get(f"/projects/{project}/pipelines/{pipeline['id']}/jobs"))
        names = {j["name"] for j in jobs}
        assert names == {"build"}, (pipeline["source"], names)


@pytest.mark.parametrize("missing", ["GITLAB_API_TOKEN", "VLLM_BASE_URL"])
def test_i_cmp_10_a_missing_variable_is_named_and_no_secret_is_shown(it: It, missing: str) -> None:
    project = it.project("tier1", {"include": [it.component_include()], "workflow": MR_ONLY},
                         sample="sample-small", variables={missing: ""})  # fmt: skip
    mr = it.mr("tier1", project=project, branch="change")
    pipeline = it.wait_pipeline(mr)
    job = it.jobs(mr, pipeline)["ai-review"]
    log = it.job_log(mr, job)
    assert job["status"] == "failed" and job["allow_failure"] is True, log[-3000:]  # exit 2
    assert pipeline["status"] == "success"
    assert missing in log and "is not set" in log, log[-3000:]
    assert it.users["bot"]["token"] not in log


def test_i_cmp_11_the_same_project_switched_to_the_service(it: It, llm: It) -> None:
    project = it.project(
        "tier1",
        {"include": [it.component_include()], "workflow": MR_ONLY},
        variables={"AI_REVIEW_SERVICE_URL": it.settings.service},
    )
    it.scenario(SCENARIO)
    mr = it.mr("tier1", project=project)
    pipeline = it.wait_pipeline(mr)
    job = it.jobs(mr, pipeline)["ai-review"]
    log = it.job_log(mr, job)
    assert job["status"] == "failed" and BLOCKED in (it.summary(mr) or ""), log[-3000:]
    (review,) = it.reviews(mr)  # the service took the job's ID token (aud: ai-review) and reviewed
    assert review["status"] == "succeeded", review


def _hook(it: It, project: int) -> dict[str, Any]:
    (hook,) = it._ok(it.ops.get(f"/projects/{project}/hooks"))
    found: dict[str, Any] = hook
    return found


def _scale(it: It, replicas: int) -> None:
    it.kubectl("-n", "ai-review", "scale", "deployment/ai-review", f"--replicas={replicas}")
    if replicas == 0:
        it.kubectl("-n", "ai-review", "wait", "--for=delete", "pod", "-l", "app.kubernetes.io/name=ai-review",
                   "--timeout=180s")  # fmt: skip
    else:
        it.service_ready()


def test_i_cmp_13_a_comment_the_stopped_service_missed_is_handled_when_resent(it: It, llm: It) -> None:
    it.scenario(SCENARIO)
    mr = it.mr("tier2", labels=["ai-review::skip"])
    it.wait_pipeline(mr)
    hook = _hook(it, mr.project_id)
    events = f"/projects/{mr.project_id}/hooks/{hook['id']}/events"
    _scale(it, 0)
    try:
        asked = it.comment(mr, "/ai-review")

        def failed_delivery() -> dict[str, Any] | None:
            for event in it._ok(it.ops.get(events, params={"per_page": 20})):
                note = (event.get("request_data") or {}).get("object_attributes") or {}
                delivered = str(event["response_status"]).startswith("2")
                if note.get("id") == asked["notes"][0]["id"] and not delivered:
                    found: dict[str, Any] = event  # this comment's delivery, which failed
                    return found
            return None

        event = it.until(failed_delivery, 120, "GitLab recorded no failed delivery of the comment")
    finally:
        _scale(it, 1)
    time.sleep(30)
    assert it.threads(mr) == []  # GitLab sent it once (recorded 2026-11-30): the comment was lost
    resent = it.ops.post(f"{events}/{event['id']}/resend")
    assert resent.status_code in (200, 201), resent.text  # a Maintainer's Resend
    it.until(lambda: len(it.threads(mr)) == 2, 600, "the resent comment was not handled")


def test_i_cmp_13_a_comment_while_gitlab_is_unreachable_is_handled_once_it_answers(it: It, llm: It) -> None:
    it.scenario(SCENARIO)
    mr = it.mr("tier2", labels=["ai-review::skip"])
    it.wait_pipeline(mr)
    policy = json.loads(it.kubectl("-n", "ai-review", "get", "networkpolicy", "ai-review", "-o", "json"))
    egress = policy["spec"]["egress"]
    to_gitlab = [rule for rule in egress if any("ipBlock" in peer for peer in rule.get("to", []))]
    assert to_gitlab, egress
    closed = [rule for rule in egress if rule not in to_gitlab]
    patch = json.dumps({"spec": {"egress": closed}})
    it.kubectl("-n", "ai-review", "patch", "networkpolicy", "ai-review", "--type=merge", "-p", patch)
    try:
        # the policy takes a moment, and connections already open stay open: wait until the service can
        # open none (its idle pooled connections expire within seconds), so the outage starts before the
        # comment is handled — an outage in the middle of a review is a failed review (design §6)
        it.until(lambda: not it.service_reaches_gitlab(), 120, "the NetworkPolicy never blocked GitLab")
        time.sleep(10)
        it.comment(mr, "/ai-review")  # GitLab delivers it; the service cannot call GitLab back
        time.sleep(45)
        assert it.threads(mr) == []  # the pointer waits, pending (the admin API needs GitLab too: 503)
    finally:
        reopened = json.dumps({"spec": {"egress": egress}})
        it.kubectl("-n", "ai-review", "patch", "networkpolicy", "ai-review", "--type=merge", "-p", reopened)
    it.until(lambda: len(it.threads(mr)) == 2, 600, "the comment was not handled once GitLab answered")
    (review,) = it.reviews(mr)  # one review: the comment was handled once, after the outage
    assert (review["kind"], review["status"]) == ("on_demand", "succeeded"), review
