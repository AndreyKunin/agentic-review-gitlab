"""Tier 2 functional scenarios (test plan §4.3; plan step 14): the service in its container, CI jobs running
``ai-review submit``, comments delivered by gitlab-emu's webhooks. Observed only through the emulators, the
jobs' exit codes and logs, and the service's API.
"""

import concurrent.futures
import json
import subprocess
import time
from typing import Any

from tests.fixtures.samples import BASE_FILES, MONOREPO_RULES, PLANTED
from tests.functional.harness import SERVICE_NAME, Harness
from tests.functional.test_tier1 import FIX_SCENARIO
from tests.unit.engine.test_engine_with_emu import REPEAT_SCENARIO, SCENARIO, rule, tool

BLOCKED = "❌ 1 blocking issue — pipeline failed (gate.mode: blocking, gate.fail_on: critical)"


def blocked(env: Harness):  # type: ignore[no-untyped-def]
    env.scenario(SCENARIO)
    mr = env.mr()
    job = env.submit(mr)
    assert job.code == 1, job.out + job.err + env.service_logs()[-3000:]
    return mr


def fixed(env: Harness, mr):  # type: ignore[no-untyped-def]
    env.push(mr, {"services/pipeline/db.py": BASE_FILES["services/pipeline/db.py"]})
    env.scenario(FIX_SCENARIO)
    job = env.submit(mr, env={"CI_JOB_ID": "2"})
    assert job.code == 0, job.out + job.err
    return job


# ── the gate (F-GATE-*) ──────────────────────────────────────────────────────


def test_f_gate_01_the_first_pipeline_blocks(service: Harness) -> None:
    mr = blocked(service)
    assert len(service.threads(mr)) == 2 and BLOCKED in (service.summary(mr) or "")
    gate = service.service_api(
        "GET", f"/v1/projects/{mr.project_id}/merge-requests/{mr.iid}/gate", mr=mr
    ).json()
    assert gate["state"] == "blocked" and len(gate["blocking_findings"]) == 1
    assert service.state_block(mr)["gate"] == "blocked"  # type: ignore[index]


def test_f_gate_12_a_new_job_on_the_same_commit_reviews_it_again(service: Harness) -> None:
    """User decision 2026-12-13: no outcome is reused without the model."""
    mr = blocked(service)
    calls = len(service.llm_requests())
    repeated = service.submit(mr)  # the client asking again for the same CI job: the same check
    assert repeated.code == 1 and len(service.llm_requests()) == calls
    service.scenario(REPEAT_SCENARIO)
    rerun = service.submit(mr, env={"CI_JOB_ID": "9"})  # Retry or a new pipeline: a new job, the same commit
    assert rerun.code == 1 and "re_review" in rerun.out, rerun.out
    assert len(service.llm_requests()) > calls


def test_f_gate_04_a_fix_unblocks_and_f_gate_03_later_pipelines_review_the_new_commits(
    service: Harness,
) -> None:
    mr = blocked(service)
    fixed(service, mr)
    sql = next(t for t in service.threads(mr) if "SQL built by concatenation" in t["notes"][0]["body"])
    assert sql["notes"][0]["resolved"] and sql["notes"][-1]["body"].startswith("✅ Fixed in")
    service.push(mr, {"services/pipeline/later.txt": "x\n"})
    calls = len(service.llm_requests())
    later = service.submit(mr, env={"CI_JOB_ID": "3"})
    assert later.code == 0 and "re_review" in later.out and len(service.llm_requests()) > calls


def _judged(env: Harness) -> int:
    return sum("Review step: replies" in str(r) for r in env.llm_requests())


def _rerun_script(env: Harness, verdict: str = "") -> None:
    """The next review repeats the range (nothing new) and, with ``verdict``, judges one thread (R1)."""
    rules = list(REPEAT_SCENARIO["rules"])
    if verdict:
        judged = tool("submit_judgments", judgments=[{"id": "R1", "verdict": verdict, "reason": "Checked."}])
        rules.append(rule("replies", judged))
    env.scenario({"rules": rules})


def test_f_gate_05_a_blocker_resolved_without_a_reason_is_reopened_without_a_judgment(
    service: Harness,
) -> None:
    mr = blocked(service)
    sql = next(t for t in service.threads(mr) if "SQL built by concatenation" in t["notes"][0]["body"])
    service.person(mr, sql["id"], "resolve")
    _rerun_script(service)
    rerun = service.submit(mr, env={"CI_JOB_ID": "4"})
    assert rerun.code == 1, rerun.out + service.service_logs()[-2000:]
    assert _judged(service) == 0  # asked by code
    sql = next(t for t in service.threads(mr) if "SQL built by concatenation" in t["notes"][0]["body"])
    assert not sql["notes"][0]["resolved"] and "please reply why" in sql["notes"][-1]["body"]


def test_f_gate_05_a_reason_that_holds_clears_the_gate(service: Harness) -> None:
    mr = blocked(service)
    sql = next(t for t in service.threads(mr) if "SQL built by concatenation" in t["notes"][0]["body"])
    service.reply(mr, sql["id"], "The id is an integer checked by the router.")
    service.person(mr, sql["id"], "resolve")
    _rerun_script(service, "valid")
    rerun = service.submit(mr, env={"CI_JOB_ID": "4"})
    assert rerun.code == 0, rerun.out + service.service_logs()[-2000:]
    assert _judged(service) == 1  # the one judgment


def test_a_reply_without_a_resolve_is_judged_when_the_same_commit_is_rerun(service: Harness) -> None:
    """UAT 2026-12-13: a reply in an open blocking thread is a change; the rerun used to reuse *blocked*."""
    mr = blocked(service)
    sql = next(t for t in service.threads(mr) if "SQL built by concatenation" in t["notes"][0]["body"])
    service.reply(mr, sql["id"], "The id is an integer checked by the router.")
    _rerun_script(service, "valid")
    rerun = service.submit(mr, env={"CI_JOB_ID": "4"})
    assert rerun.code == 0 and "re_review" in rerun.out, rerun.out + service.service_logs()[-2000:]
    sql = next(t for t in service.threads(mr) if "SQL built by concatenation" in t["notes"][0]["body"])
    assert sql["notes"][0]["resolved"] and sql["notes"][-1]["body"].startswith("👍 Accepted: Checked.")
    again = service.submit(mr, env={"CI_JOB_ID": "5"})  # answered: nothing new to judge
    assert again.code == 0 and _judged(service) == 1


def test_f_gate_10_a_draft_is_reviewed_like_any_mr(service: Harness) -> None:
    service.scenario(SCENARIO)
    mr = service.mr(draft=True)
    job = service.submit(mr)
    assert job.code == 1 and "full_review" in job.out, job.out


def test_f_gate_11_an_older_pipeline_is_superseded(service: Harness) -> None:
    mr = service.mr()
    old = service.inspect(mr)["mr"]["sha"]
    service.push(mr, {"services/pipeline/later.txt": "x\n"})
    job = service.submit(mr, env={"CI_COMMIT_SHA": old}, token=service.id_token(mr, old))
    assert job.code == 0 and "superseded" in job.out and service.llm_requests() == []


# ── failures (F-FAIL, Tier 2) ────────────────────────────────────────────────


def test_f_gate_13_an_outage_is_a_warning_and_the_retry_resumes(service: Harness) -> None:
    service.scenario(SCENARIO)
    service.llm_faults(
        {"kind": "server_error", "match": {"system_contains": "Review step: verify"}, "times": 100}
    )
    mr = service.mr()
    job = service.submit(mr)
    assert job.code == 2 and "was unavailable during step 'verify'" in job.out
    gate = service.service_api(
        "GET", f"/v1/projects/{mr.project_id}/merge-requests/{mr.iid}/gate", mr=mr
    ).json()
    assert gate["state"] == "none"
    reviews = sum("Review step: review" in str(r) for r in service.llm_requests())
    service.llm.post("/_emu/reset")
    service.scenario(SCENARIO)
    service.hook(mr)
    service.command(mr, "/ai-review retry")  # the retry the failure message offers, besides the CI job
    (done,) = service.wait_reviews_done(mr)
    assert done["status"] == "succeeded" and done["attempts"] == 2
    requests = [str(r) for r in service.llm_requests()]
    assert not any("Review step: review" in r or "Review step: triage" in r for r in requests)  # reused
    assert reviews >= 1


def test_f_fail_08_an_invalid_project_file(service: Harness) -> None:
    mr = service.mr()
    service.set_rules(mr, "version: 1\ngate:\n  mode: strict\n")
    job = service.submit(mr)
    assert job.code == 2 and "ai-review-rules.yaml line 3: 'gate.mode'" in job.out
    assert "AI review not run" in (service.summary(mr) or "") and service.llm_requests() == []


def test_f_fail_13_the_job_stops_before_its_time_limit_and_retry_gets_the_outcome(service: Harness) -> None:
    service.scenario(SCENARIO)
    service.llm_faults({"kind": "slow", "delay_s": 8, "times": 1})
    mr = service.mr()
    started = time.monotonic()
    job = service.submit(mr, env={"CI_JOB_TIMEOUT": "123"})  # 3 s before the self-stop
    assert job.code == 2 and "AI review is still running" in job.out and time.monotonic() - started < 60
    service.wait_reviews_done(mr)
    retry = service.submit(mr)  # Retry of the same job
    assert retry.code == 1 and BLOCKED in retry.out


def test_f_fail_10_a_killed_service_resumes_the_review_after_its_restart(service: Harness) -> None:
    service.scenario(SCENARIO)
    service.llm_faults(
        {"kind": "slow", "delay_s": 5, "match": {"system_contains": "Review step: verify"}, "times": 1}
    )
    mr = service.mr()
    service.hook(mr)
    service.command(mr, "/ai-review")
    deadline = time.monotonic() + 60
    while not any("Review step: verify" in str(r) for r in service.llm_requests()):
        assert time.monotonic() < deadline, service.service_logs()[-3000:]
        time.sleep(0.2)
    reviews = sum("Review step: review" in str(r) for r in service.llm_requests())
    service.kill_and_restart_service()
    (review,) = service.wait_reviews_done(mr)
    assert review["status"] == "succeeded" and review["attempts"] == 2
    assert sum("Review step: review" in str(r) for r in service.llm_requests()) == reviews  # not redone
    assert len(service.threads(mr)) == 2  # no duplicates


# ── comments (F-CMD-*) ───────────────────────────────────────────────────────


def test_f_cmd_01_a_comment_reviews_and_the_gate_stays(service: Harness) -> None:
    service.scenario(SCENARIO)
    mr = service.mr()
    service.hook(mr)
    delivered = service.command(mr, "/ai-review")
    assert [d["status"] for d in delivered["deliveries"]] == [202]
    (review,) = service.wait_reviews_done(mr)
    assert (review["kind"], review["status"], review["requested_by"]) == ("on_demand", "succeeded", "dev")
    assert len(service.threads(mr)) == 2
    gate = service.service_api(
        "GET", f"/v1/projects/{mr.project_id}/merge-requests/{mr.iid}/gate", mr=mr
    ).json()
    assert gate["state"] == "none"


def test_f_cmd_02_a_full_review_updates_threads_without_duplicates(service: Harness) -> None:
    mr = blocked(service)
    service.hook(mr)
    service.scenario(REPEAT_SCENARIO)
    service.command(mr, "/ai-review full")
    reviews = service.wait_reviews_done(mr, count=2)
    assert reviews[0]["kind"] == "on_demand_full" and reviews[0]["status"] == "succeeded"
    assert len(service.threads(mr)) == 2


def test_f_cmd_03_an_on_demand_find_while_clear_leaves_the_gate_clear(service: Harness) -> None:
    mr = blocked(service)
    fixed(service, mr)
    service.hook(mr)
    service.push(mr, {"services/pipeline/db.py": PLANTED["services/pipeline/db.py"]})
    service.scenario(SCENARIO)
    service.command(mr, "/ai-review")
    service.wait_reviews_done(mr, count=3)
    sql = next(t for t in service.threads(mr) if "SQL built by concatenation" in t["notes"][0]["body"])
    assert not sql["notes"][0]["resolved"]  # the thread is open again
    gate = service.service_api(
        "GET", f"/v1/projects/{mr.project_id}/merge-requests/{mr.iid}/gate", mr=mr
    ).json()
    assert gate["state"] == "clear"  # an on-demand review never changes the gate; the next pipeline does


def test_f_cmd_06_07_08_09_who_may_ask_help_duplicates_and_secrets(service: Harness) -> None:
    service.scenario(SCENARIO)
    mr = service.mr()
    service.hook(mr)
    service.command(mr, "/ai-review", who="reporter")
    service.command(mr, "/ai-review please")
    time.sleep(1)
    bot = [
        n["body"]
        for d in service.inspect(mr)["discussions"]
        for n in d["notes"]
        if n["author"]["username"] == "ai-review-bot"
    ]
    assert any("Developer role" in b for b in bot) and any(
        b.startswith("Unknown `ai-review` command") for b in bot
    )
    assert service.reviews(mr) == []
    twice = service.command(mr, "/ai-review", repeat=2)
    assert [d["status"] for d in twice["deliveries"]] == [202, 202]
    assert len(service.wait_reviews_done(mr)) == 1  # processed once
    other = service.mr()
    service.hook(other, token="wrong-secret")
    refused = service.command(other, "/ai-review")
    assert [d["status"] for d in refused["deliveries"]] == [401] and service.reviews(other) == []


# ── questions (F-CMD-04/05, plan step 15) ────────────────────────────────────

ANSWER = "No: `services/pipeline/db.py` line 2 builds the SQL by concatenation; use a parameter."
ANSWER_RULE = {
    "match": {"system_contains": "Review step: answer"},
    "replies": [
        {"tool_calls": [{"name": "read_file", "arguments": {"path": "services/pipeline/db.py"}}]},
        {"tool_calls": [{"name": "submit_answer", "arguments": {"answer": ANSWER}}]},
    ],
}


def test_f_cmd_04_a_question_is_answered_in_a_note_of_its_own(service: Harness) -> None:
    service.scenario({"rules": [ANSWER_RULE]})
    mr = service.mr()
    service.hook(mr)
    delivered = service.command(mr, "/ai-review ask is the SQL in db.py safe?")
    assert [d["status"] for d in delivered["deliveries"]] == [202]
    reply = service.wait_reply(mr, delivered["discussion_id"])
    assert (
        reply["body"].startswith(ANSWER)
        and f"<!-- ai-review:reply {delivered['note_id']} -->" in reply["body"]
    )
    asked_in = next(d for d in service.inspect(mr)["discussions"] if d["id"] == delivered["discussion_id"])
    assert len(asked_in["notes"]) == 1  # the person's comment is left as it was (user decision 2026-12-20)
    asked = [r for r in service.llm_requests() if "Review step: answer" in json.dumps(r)]
    assert asked and "is the SQL in db.py safe?" in json.dumps(asked[0])
    assert service.reviews(mr) == []  # a question is not a review


def test_f_cmd_05_a_question_while_a_review_runs(service: Harness) -> None:
    service.scenario({"rules": [ANSWER_RULE, *SCENARIO["rules"]]})
    service.llm_faults(
        {"kind": "slow", "delay_s": 4, "match": {"system_contains": "Review step: verify"}, "times": 1}
    )
    mr = service.mr()
    service.hook(mr)
    service.command(mr, "/ai-review")
    while not any("Review step: verify" in json.dumps(r) for r in service.llm_requests()):
        time.sleep(0.2)
    asked = service.command(mr, "/ai-review ask is the SQL in db.py safe?")
    reply = service.wait_reply(mr, asked["discussion_id"])
    assert reply["body"].startswith(ANSWER)
    (review,) = service.wait_reviews_done(mr)
    assert review["status"] == "succeeded" and len(service.threads(mr)) == 2  # both complete, nothing lost


def test_f_cmd_10_a_question_asked_while_the_service_was_down_is_answered_at_the_mrs_next_pipeline(
    service: Harness,
) -> None:
    service.scenario({"rules": [ANSWER_RULE, *SCENARIO["rules"]]})
    mr = service.mr()
    service.hook(mr)
    discussion = service.comment(mr, "/ai-review ask is the SQL in db.py safe?")  # the webhook never arrived
    time.sleep(2)
    assert service.bot_replies(mr, discussion) == []
    job = service.submit(mr)  # the MR's next pipeline
    assert job.code == 1
    reply = service.wait_reply(mr, discussion)
    assert reply["body"].startswith(ANSWER)


# ── the API over the network (F-API-*) ───────────────────────────────────────


def test_f_api_contract_over_the_network(service: Harness) -> None:
    mr = service.mr()
    path = f"/v1/projects/{mr.project_id}/merge-requests/{mr.iid}/gate-checks"
    head = service.inspect(mr)["mr"]["sha"]
    body = {"head_sha": head, "pipeline_id": 1, "job_id": 1}
    missing = service.service_api("POST", path, token=None, json=body)
    assert missing.status_code == 401 and missing.headers["content-type"] == "application/problem+json"
    wrong = service.service_api("POST", path, token=service.id_token(mr, audience="other"), json=body)
    assert wrong.status_code == 401 and "audience" in wrong.json()["detail"]
    with_reports = {**body, "analyser_reports": [{"kind": "sast", "format": "gitlab-sast", "content": {}}]}
    refused = service.service_api("POST", path, token=service.id_token(mr), json=with_reports)
    assert refused.status_code == 400  # reports stay in GitLab: the service reads them from the pipeline
    big = {**body, "note": "x" * (64 * 1024)}
    assert service.service_api("POST", path, token=service.id_token(mr), json=big).status_code == 413
    assert service.reviews(mr) == []
    document = service.service_api("GET", "/v1/openapi.json", token=None).json()
    assert document["openapi"].startswith("3.1")
    assert "/v1/projects/{project_id}/merge-requests/{mr_iid}/gate-checks" in document["paths"]
    assert service.service_api("GET", "/v1/reviews", token="dev-token").status_code == 404  # no list
    assert service.service_api("POST", "/v1/reviews", mr=mr, json={}).status_code == 404  # no manual job
    assert service.service_api("GET", "/healthz", token=None).json() == {"status": "ok"}


def test_f_sec_06_a_second_request_while_a_review_runs_gets_the_active_one(service: Harness) -> None:
    service.scenario(SCENARIO)
    service.llm_faults({"kind": "slow", "delay_s": 3, "times": 1})
    mr = service.mr()
    service.hook(mr)
    service.command(mr, "/ai-review")
    service.command(mr, "/ai-review full")
    assert len(service.wait_reviews_done(mr)) == 1
    bot = [n["body"] for d in service.inspect(mr)["discussions"] for n in d["notes"]]
    assert any(b.startswith("An AI review of this MR is already running") for b in bot)


def test_f_sec_05_two_projects_reviewed_at_once(service: Harness) -> None:
    service.scenario({"rules": SCENARIO["rules"] * 2})
    first, second = service.mr(), service.mr()
    with concurrent.futures.ThreadPoolExecutor(2) as pool:
        jobs = list(pool.map(lambda mr: service.submit(mr), (first, second)))
    assert [j.code for j in jobs] == [1, 1], [j.out for j in jobs]
    for mr in (first, second):
        assert len(service.threads(mr)) == 2
    bot_calls = [
        c for c in service.gitlab_calls() if c["user"] == "ai-review-bot" and "/projects/" in c["path"]
    ]
    allowed = {str(first.project_id), str(second.project_id)}
    assert all(c["path"].split("/projects/")[1].split("/")[0] in allowed for c in bot_calls)


# ── forks (F-SEC-09…12) ──────────────────────────────────────────────────────


def test_f_sec_09_a_fork_pipeline_passes_on_request(service: Harness) -> None:
    mr = service.mr(fork=True)
    job = service.submit(mr)  # the fork's own ID token
    assert (
        job.code == 0 and "MRs from forks are reviewed on request" in job.out and service.llm_requests() == []
    )


def test_f_sec_10_a_developer_of_the_target_asks_for_a_fork_review(service: Harness) -> None:
    service.scenario(SCENARIO)
    mr = service.mr(fork=True)
    service.hook(mr)
    service.command(mr, "/ai-review", who="outsider")
    time.sleep(1)
    assert service.reviews(mr) == []
    service.command(mr, "/ai-review")
    (review,) = service.wait_reviews_done(mr)
    assert review["status"] == "succeeded" and len(service.threads(mr)) == 2
    gate = service.service_api(
        "GET", f"/v1/projects/{mr.project_id}/merge-requests/{mr.iid}/gate", mr=mr
    ).json()
    assert gate["state"] == "none"  # advisory


def test_f_sec_11_forks_auto_reviews_but_never_blocks(service: Harness) -> None:
    service.scenario(SCENARIO)
    mr = service.mr(fork=True)
    service.set_rules(mr, MONOREPO_RULES + "triggers:\n  forks: auto\n")
    job = service.submit(mr)
    assert job.code == 0, job.out + service.service_logs()[-3000:]
    assert len(service.threads(mr)) == 2


def test_f_sec_12_a_fork_token_for_another_commit_is_refused(service: Harness) -> None:
    mr = service.mr(fork=True)
    job = service.submit(mr, token=service.id_token(mr, sha="1" * 40))
    assert job.code == 2 and "(403)" in job.out


# ── shutdown ─────────────────────────────────────────────────────────────────


def test_sigterm_drains_the_service(service: Harness) -> None:
    service.scenario(SCENARIO)
    mr = service.mr()
    service.hook(mr)
    service.llm_faults({"kind": "slow", "delay_s": 3, "times": 1})
    service.command(mr, "/ai-review")
    time.sleep(1)
    log = service.stop_service_gracefully()
    assert "SIGTERM: draining" in log


# ── secrets: the report is read from GitLab, never stored (design §3.7) ─────


def _secret_mr(service: Harness) -> tuple[Any, str, dict[str, Any]]:
    from tests.support import git_commits

    value = "AKIAQX4RZ7TW2YB3NM5K"  # random-looking: a placeholder such as ...EXAMPLE... is not raised
    service.scenario(SCENARIO)
    mr = service.mr()
    commit = git_commits.commit(mr.repo, "planted", {"services/pipeline/config.py": f"AWS_KEY = '{value}'\n"})
    service.update(mr)
    report = {
        "scan": {"type": "secret_detection"},
        "vulnerabilities": [
            {"name": "AWS access token", "raw_source_code_extract": value, "severity": "Critical",
             "location": {"file": "services/pipeline/config.py", "start_line": 1, "commit": {"sha": commit}}}
        ],
    }  # fmt: skip
    return mr, value, report


def test_f_sec_07_tier_2_reads_the_secret_report_from_the_pipeline_and_stores_no_value(
    service: Harness,
) -> None:
    mr, value, report = _secret_mr(service)
    job = service.submit(mr, reports={"secret_detection": {"secret_detection": report}})
    assert job.code == 1, job.out + job.err
    sent = json.dumps(service.llm_requests())
    assert value not in sent and "[REDACTED: AWS access token]" in sent
    assert any("Secret in the code: AWS access token" in t["notes"][0]["body"] for t in service.threads(mr))
    database = subprocess.run(
        ["docker", "exec", SERVICE_NAME, "sh", "-c", "cat /data/*.db /data/*.db-wal 2>/dev/null | wc -c; "
         f"grep -c {value} /data/*.db /data/*.db-wal 2>/dev/null || true"],
        capture_output=True, text=True, check=True,
    ).stdout  # fmt: skip
    assert int(database.split()[0]) > 0 and all(
        line.rsplit(":", 1)[-1].strip() == "0" for line in database.splitlines()[1:]
    ), database  # the database holds no secret value


def test_f_sec_14_a_waiting_checks_review_reads_its_reports_after_a_restart(service: Harness) -> None:
    """The check waits behind the running review; the service is killed; after the restart the review still
    reads the secret report from GitLab — nothing was held only in memory."""
    mr, value, report = _secret_mr(service)
    service.llm_faults({"kind": "slow", "delay_s": 4, "times": 1})
    head = service.inspect(mr)["mr"]["sha"]
    pipeline = service.pipeline(mr, head, {"secret_detection": {"secret_detection": report}})
    # a review runs first: a comment's review reads the MR's head pipeline's reports
    service.hook(mr)
    service.command(mr, "/ai-review")
    deadline = time.monotonic() + 30
    while not service.reviews(mr):  # the comment is handled after its webhook was answered
        assert time.monotonic() < deadline, service.service_logs()[-3000:]
        time.sleep(0.2)
    path = f"/v1/projects/{mr.project_id}/merge-requests/{mr.iid}/gate-checks"
    check = service.service_api(
        "POST",
        path,
        token=service.id_token(mr),
        json={"head_sha": head, "pipeline_id": pipeline, "job_id": 7},
    )
    assert check.status_code == 202 and check.json()["decision"] is None  # waits for its turn
    service.kill_and_restart_service()
    final = service.service_api("GET", f"/v1/gate-checks/{check.json()['id']}?wait=60", mr=mr).json()
    for _ in range(5):
        if final["status"] == "finished":
            break
        final = service.service_api("GET", f"/v1/gate-checks/{check.json()['id']}?wait=60", mr=mr).json()
    assert final["status"] == "finished", final
    assert value not in json.dumps(service.llm_requests())
