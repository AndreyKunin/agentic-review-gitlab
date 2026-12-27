"""The AI review jobs on real GitLab (test plan §5.4, I-CMP): GitLab accepts and runs the jobs that
``ai-review ci-template`` prints (``ai_review/ci_jobs.yml``), pasted into a project's pipeline, as design §5.5
says. No component, no release tag (changed 2026-12-09)."""

import json
import secrets
import string
from collections.abc import Iterator
from typing import Any

import pytest
import yaml

from tests.integration.harness import FINISHED, It
from tests.unit.engine.test_engine_with_emu import FIX_SCENARIO, SCENARIO

CHANGED = {"stage": "review", "timeout": "20m", "tags": ["ai-review", "large"]}  # what a project may change


def _lint(it: It, changes: dict[str, Any]) -> dict[str, Any]:
    content = yaml.safe_dump({"stages": ["test", "review"], **it.review_jobs(**changes)}, sort_keys=False)
    project = it.projects["tier1"]["sample-small"]
    response = it.ops.post(f"/projects/{project}/ci/lint", json={"content": content})
    result: dict[str, Any] = it._ok(response)
    return result


@pytest.mark.parametrize("changes", [{}, CHANGED], ids=["as-printed", "changed"])
def test_i_cmp_01_gitlab_accepts_and_expands_the_jobs(it: It, changes: dict[str, Any]) -> None:
    result = _lint(it, changes)
    assert result["valid"] is True, result["errors"]
    merged = yaml.safe_load(result["merged_yaml"])
    given = {"stage": "test", "timeout": "35m", "tags": ["ai-review"], **changes}
    job = merged["ai-review"]
    assert job["stage"] == given["stage"] and job["timeout"] == given["timeout"]
    assert job["tags"] == given["tags"]
    assert job["image"] == {"name": it.settings.image, "entrypoint": [""]}
    assert job["resource_group"] == "ai-review-$CI_MERGE_REQUEST_IID"
    assert job["id_tokens"]["AI_REVIEW_ID_TOKEN"]["aud"] == "ai-review"
    assert job["needs"] == [{"job": "secret_detection", "artifacts": False, "optional": True}]
    assert job["variables"] == {"GIT_STRATEGY": "none", "GITLAB_URL": "$CI_SERVER_URL"}
    assert job["allow_failure"] == {"exit_codes": [2]}
    assert job["rules"][0]["when"] == "never" and "ai-review::skip" in job["rules"][0]["if"]
    assert "ai-review: review now" not in merged  # removed 2026-12-13: a rerun reviews again


# ── I-CMP-03…13: the jobs in real pipelines ─────────────────────────────

MR_ONLY = {"rules": [{"if": '$CI_PIPELINE_SOURCE == "merge_request_event"'}]}
SECRET_DETECTION = {"template": "Jobs/Secret-Detection.gitlab-ci.yml"}
NO_SECRET_SCAN = "⚠️ Secret detection did not run before this review"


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


def _finished(it: It, pipeline: dict[str, Any]) -> dict[str, Any]:
    path = f"/projects/{pipeline['project_id']}/pipelines/{pipeline['id']}"

    def finished() -> dict[str, Any] | None:
        found: dict[str, Any] = it._ok(it.dev.get(path))
        return found if found["status"] in FINISHED else None

    done: dict[str, Any] = it.until(finished)
    return done


def test_i_cmp_03_04_the_job_on_kubernetes_and_its_exit_codes(it: It, llm: It) -> None:
    """Kubernetes executor only: the Docker-executor run is the developer's, on their own runner (test plan
    §5.4). ``GITLAB_URL`` comes from the group's variable here: GitLab's ``CI_SERVER_URL`` is
    ``http://localhost``, which a pod cannot reach."""
    it.scenario(SCENARIO)
    mr = it.mr("tier1")  # exit 1: blocked
    it.wait_pipeline(mr)
    # GitLab may start two MR pipelines for one new MR (seen in M5): the later one waits for the MR's
    # resource_group and reviews the commit again (no outcome is reused, 2026-12-13); each states a verdict
    said_by_job = []
    for pipeline in [_finished(it, p) for p in it.pipelines(mr)]:
        job = it.jobs(mr, pipeline)["ai-review"]
        log = it.job_log(mr, job)
        assert (job["status"], pipeline["status"]) == ("failed", "failed"), log[-3000:]
        assert "Skipping Git checkout" in log  # GIT_STRATEGY: none
        assert "$ ai-review ci" in log  # the script ran: no entrypoint in the way
        said = [line for line in log.splitlines() if " ai-review: " in line or line.startswith("ai-review: ")]
        assert said, log[-3000:]
        said_by_job.append(said[-1])
    assert any("blocking" in line for line in said_by_job), said_by_job
    assert all("blocking" in line for line in said_by_job)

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
        "include": [SECRET_DETECTION],
        **it.review_jobs(),
        "workflow": MR_ONLY,
        "variables": {"AST_ENABLE_MR_PIPELINES": "true"},  # the template's job in MR pipelines
    }
    project = it.project(tier, pipeline_file)
    it.scenario(SCENARIO)
    mr = it.mr(tier, project=project, files={"services/pipeline/config.py": f'AWS_KEY = "{key}"\n'})
    pipeline = it.wait_pipeline(mr)
    jobs = it.jobs(mr, pipeline)
    assert jobs["secret_detection"]["status"] == "success", it.job_log(mr, jobs["secret_detection"])[-3000:]
    log = it.job_log(mr, jobs["ai-review"])
    shas = {
        "mr": it._ok(it.dev.get(f"/projects/{mr.project_id}/merge_requests/{mr.iid}"))["sha"],
        "pipelines": [(p["id"], p["sha"], p["status"]) for p in it.pipelines(mr)],
    }
    assert jobs["ai-review"]["status"] == "failed" and key not in log, (shas, log[-3000:])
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
        **it.review_jobs(
            needs=[
                {"job": "secret_detection", "artifacts": False, "optional": True},
                {"job": "sast", "artifacts": False},
            ]
        ),
        "workflow": MR_ONLY,
        "sast": {
            "stage": "build",
            "image": {"name": it.settings.image, "entrypoint": [""]},
            "variables": {"GIT_STRATEGY": "none"},
            "script": [f"printf '%s' '{json.dumps(SAST)}' > gl-sast-report.json"],
            "artifacts": {"reports": {"sast": "gl-sast-report.json"}},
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
    assert len(it.threads(mr)) == 2


def test_i_cmp_08_stage_tags_and_timeout(it: It, llm: It) -> None:
    pipeline_file = {
        "stages": ["test", "review"],
        **it.review_jobs(stage="review", timeout="3m"),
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
    assert job["allow_failure"] is True and job["failure_reason"] != "job_execution_timeout", job

    # beside the untagged job, one the cluster's runner (tag ai-review) takes: once the runner has run it, it
    # has asked for work while the untagged job waited, and was not given it — no clock decides
    marker = {
        "image": {"name": it.settings.image, "entrypoint": [""]},
        "variables": {"GIT_STRATEGY": "none"},
        "tags": ["ai-review"],
        "script": ["echo taken"],
    }
    untagged = it.project(
        "tier1", {**it.review_jobs(tags=["no-such-runner"]), "marker": marker, "workflow": MR_ONLY}
    )
    waiting = it.mr("tier1", project=untagged)

    def markers_ran() -> list[dict[str, Any]] | None:
        found = it.pipelines(waiting)
        ran = found and all(it.jobs(waiting, p)["marker"]["status"] in ("success", "failed") for p in found)
        return found if ran else None

    pipelines = it.until(markers_ran)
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
    project = it.project("tier1", {**it.review_jobs(), "build": build})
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

    pipelines = it.until(finished)
    for pipeline in pipelines:
        jobs = it._ok(it.ops.get(f"/projects/{project}/pipelines/{pipeline['id']}/jobs"))
        names = {j["name"] for j in jobs}
        assert names == {"build"}, (pipeline["source"], names)


@pytest.mark.parametrize("missing", ["GITLAB_API_TOKEN", "AI_REVIEW_MODEL_BASE_URL"])
def test_i_cmp_10_a_missing_variable_is_named_and_no_secret_is_shown(it: It, missing: str) -> None:
    project = it.project("tier1", {**it.review_jobs(), "workflow": MR_ONLY},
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
        {**it.review_jobs(), "workflow": MR_ONLY},
        variables={"AI_REVIEW_SERVICE_URL": it.settings.service},
    )
    it.scenario(SCENARIO)
    mr = it.mr("tier1", project=project)
    it.wait_pipeline(mr)
    # GitLab may start two MR pipelines for a new project's first MR (as in I-CMP-03): the later one has the
    # service review again, with this scenario's answers, so its verdict differs; each is blocked
    for pipeline in [_finished(it, p) for p in it.pipelines(mr)]:
        job = it.jobs(mr, pipeline)["ai-review"]
        log = it.job_log(mr, job)
        assert job["status"] == "failed" and "blocking issue" in log, log[-3000:]
    assert "blocking issue" in (it.summary(mr) or "")

    def ended() -> list[dict[str, Any]] | None:
        found = it.reviews(mr)
        return found if found and all(r["status"] not in ("queued", "running") for r in found) else None

    # the service took the jobs' ID tokens (aud: ai-review) and reviewed
    assert all(r["status"] == "succeeded" for r in it.until(ended)), it.reviews(mr)


def _scale(it: It, replicas: int) -> None:
    it.kubectl("-n", "ai-review", "scale", "deployment/ai-review", f"--replicas={replicas}")
    if replicas == 0:
        it.kubectl(
            "-n",
            "ai-review",
            "wait",
            "--for=delete",
            "pod",
            "-l",
            "app.kubernetes.io/name=ai-review",
            "--timeout=-1s",
        )  # fmt: skip — the deletion decides, not a clock
    else:
        it.service_ready()


def test_i_cmp_13_a_comment_the_stopped_service_missed_is_handled_when_resent(it: It, llm: It) -> None:
    it.scenario(SCENARIO)
    mr = it.mr("tier2", labels=["ai-review::skip"])  # no pipeline: the label leaves it no job
    hook = it.service_hook(mr.project_id)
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

        # GitLab sends no event when it has logged a delivery: each answer is asked again at once
        while not (event := failed_delivery()):
            pass
    finally:
        _scale(it, 1)
    # GitLab sent it once (recorded 2026-11-30), and the service, started again, looks only at MRs something
    # happened in since its start: the comment was lost
    assert [e["id"] for e in it.service_deliveries(mr, asked["notes"][0]["id"])] == [event["id"]]
    assert it.threads(mr) == []
    resent = it.ops.post(f"{events}/{event['id']}/resend")
    assert resent.status_code in (200, 201), resent.text  # a Maintainer's Resend
    it.until(lambda: len(it.threads(mr)) == 2)


def test_i_cmp_13_a_comment_while_gitlab_is_unreachable_is_handled_once_it_answers(it: It, llm: It) -> None:
    it.scenario(SCENARIO)
    mr = it.mr("tier2", labels=["ai-review::skip"])  # no pipeline: the label leaves it no job
    policy = json.loads(it.kubectl("-n", "ai-review", "get", "networkpolicy", "ai-review", "-o", "json"))
    egress = policy["spec"]["egress"]
    to_gitlab = [rule for rule in egress if any("ipBlock" in peer for peer in rule.get("to", []))]
    assert to_gitlab, egress
    closed = [rule for rule in egress if rule not in to_gitlab]
    patch = json.dumps({"spec": {"egress": closed}})
    it.kubectl("-n", "ai-review", "patch", "networkpolicy", "ai-review", "--type=merge", "-p", patch)
    try:
        # connections already open stay open under a new policy: the service started again has none, so the
        # outage starts before the comment is handled — an outage in the middle of a review is a failed
        # review (design §6). Its new pod's rules come a moment after the pod: probed until they are there.
        it.kubectl("-n", "ai-review", "rollout", "restart", "deployment/ai-review")
        it.kubectl("-n", "ai-review", "rollout", "status", "deployment/ai-review", "--timeout=0s")
        it.until(lambda: not it.service_reaches_gitlab())
        since = it.events.count()
        asked = it.comment(mr, "/ai-review")  # GitLab delivers it; the service cannot call GitLab back
        note = asked["notes"][0]["id"]
        it.events.line(lambda line: f"/ai-review comment {note} not handled yet: GitLab" in line, since)
        assert it.threads(mr) == []  # the pointer waits, pending, until GitLab answers again
    finally:
        reopened = json.dumps({"spec": {"egress": egress}})
        it.kubectl("-n", "ai-review", "patch", "networkpolicy", "ai-review", "--type=merge", "-p", reopened)
    it.until(lambda: len(it.threads(mr)) == 2)
    review = it.review_done(mr)
    assert len(it.reviews(mr)) == 1  # one review: the comment was handled once, after the outage
    assert (review["kind"], review["status"]) == ("on_demand", "succeeded"), review
