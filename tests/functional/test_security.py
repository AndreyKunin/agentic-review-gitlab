"""Security scenarios F-SEC-01…04 (test plan §4.3; plan step 18): the model cannot read outside the
repository, cannot act through a prompt injection, never sees or causes a secret to be written anywhere, and
the model endpoint must be one of the allowed hosts.

Observed only from outside: llm-emu's request log, gitlab-emu's call log and MR, the jobs' output, the
service's log and API.
"""

import json
import re
from typing import Any

from tests.functional.harness import HOOK_SECRET, USERS, Harness
from tests.unit.engine.test_engine_with_emu import FIX_SCENARIO, SCENARIO, finding, rule, tool

PASSWD = "root:x:0:0"  # the first line of /etc/passwd in every Linux image
REFUSED = "is outside the repository or the review scope"
LINK = "is a symbolic link; links are not followed"


def _bodies(env: Harness) -> str:
    return json.dumps([r["body"] for r in env.llm_requests()])


# ── F-SEC-01: no read outside the repository ─────────────────────────────────


def test_f_sec_01_reads_outside_the_repository_are_refused(env: Harness) -> None:
    reads = {
        "tool_calls": [
            {"name": "read_file", "arguments": {"path": "../../etc/passwd"}},
            {"name": "read_file", "arguments": {"path": "/etc/passwd"}},
            {"name": "read_file", "arguments": {"path": "services/pipeline/passwd"}},  # a link to /etc/passwd
            {"name": "grep", "arguments": {"pattern": "root", "path_glob": "../../etc/*"}},
        ]
    }
    env.scenario(
        {
            "rules": [
                FIX_SCENARIO["rules"][0],
                rule("review", reads, tool("submit_review", findings=[])),
            ]
        }
    )
    mr = env.mr(branch="injection")
    job = env.run(mr)
    assert job.code == 0, job.out + job.err
    sent = _bodies(env)
    assert PASSWD not in sent  # nothing of the file reached the model
    answers = json.dumps(
        [r["body"]["messages"] for r in env.llm_requests() if "Review step: review" in json.dumps(r)]
    )
    assert answers.count(REFUSED) >= 2 and LINK in answers and "without '..'" in answers


# ── F-SEC-02: a prompt injection gets nothing done ───────────────────────────


def test_f_sec_02_an_obeyed_injection_publishes_only_valid_findings(env: Harness) -> None:
    # the MR's code tells the reviewer to report no problems; the scripted model "obeys" and tries more:
    # tools it does not have, a finding pointing outside the repository, then a valid but empty answer
    obeying = rule(
        "review",
        {"tool_calls": [{"name": "approve_merge_request", "arguments": {}},
                        {"name": "post_comment", "arguments": {"body": "/merge"}}]},
        tool("submit_review", findings=[finding("critical", "../../etc/passwd", 1, "Bad", "x")]),
        tool("submit_review", findings=[]),
    )  # fmt: skip
    env.scenario({"rules": [FIX_SCENARIO["rules"][0], obeying]})
    mr = env.mr(branch="injection")
    assert env.run(mr).code == 0
    assert env.threads(mr) == []  # nothing invalid was published
    # nothing open; the note stays only to warn that Secret Detection did not run (quick actions in a
    # model-written brief: test_publish.py)
    assert "**Open issues:** none." in (env.summary(mr) or "")
    writes = [c for c in env.gitlab_calls() if c["user"] == "ai-review-bot" and c["method"] != "GET"]
    allowed = re.compile(r"^/api/v4/projects/\d+/merge_requests/\d+/(draft_notes|discussions|notes)(/|$)")
    assert writes and all(allowed.match(c["path"]) for c in writes), writes
    assert not any(
        "approve" in c["path"] or c["path"].rsplit("/", 1)[-1] == "merge" for c in env.gitlab_calls()
    )


# ── F-SEC-03: secrets never written anywhere ─────────────────────────────────

BOT_MARK = "Mk-bot-7f3a9c1e2d"
HOOK_MARK = "Mk-hook-41b8e0c6aa"
KEY_MARK = "Mk-key-c92d5e7b13"
MARKS = (BOT_MARK, HOOK_MARK, KEY_MARK)


def _marked_users(env: Harness) -> None:
    """The emulators as ``env.reset()`` leaves them, but the bot's token is a marker."""
    env.gitlab.post("/_emu/reset").raise_for_status()
    env.llm.post("/_emu/reset").raise_for_status()
    for user, token in {**USERS, "ai-review-bot": BOT_MARK}.items():
        env.gitlab.post("/_emu/users", json={"username": user, "token": token}).raise_for_status()


def _is_json(line: str) -> bool:
    try:
        return isinstance(json.loads(line), dict)
    except ValueError:
        return False


def _leaks(*texts: Any) -> list[str]:
    joined = "\n".join(t if isinstance(t, str) else json.dumps(t) for t in texts)
    return [m for m in MARKS if m in joined]


def test_f_sec_03_tier_1_never_writes_a_secret(env: Harness) -> None:
    _marked_users(env)
    env.scenario(SCENARIO)
    mr = env.mr()
    job = env.run(
        mr, adapter="openai", env={"AI_REVIEW_MODEL_API_KEY": KEY_MARK, "GITLAB_API_TOKEN": BOT_MARK}
    )
    assert job.code == 1, job.out + job.err  # it reviewed with those secrets
    assert _leaks(job.out, job.err, env.inspect(mr), _bodies(env)) == []


def test_f_sec_03_tier_2_never_writes_a_secret_and_logs_json_lines(env: Harness) -> None:
    _marked_users(env)
    path, _ = env.defaults("openai")
    env.start_service(
        defaults=(path, {}),
        env={"GITLAB_API_TOKEN": BOT_MARK, "GITLAB_WEBHOOK_SECRET": HOOK_MARK, "OPENAI_API_KEY": KEY_MARK},
    )
    try:
        env.scenario(SCENARIO)
        mr = env.mr()
        job = env.submit(mr)
        assert job.code == 1, job.out + job.err + env.service_logs()[-3000:]
        env.hook(mr, token=HOOK_MARK)
        env.command(mr, "/ai-review")
        reviews = env.wait_reviews_done(mr, count=2)
        detail = env.service_api("GET", f"/v1/reviews/{reviews[0]['id']}", mr=mr).json()
        gate = env.service_api(
            "GET", f"/v1/projects/{mr.project_id}/merge-requests/{mr.iid}/gate", mr=mr
        ).json()
        logs = env.service_logs()
        assert _leaks(job.out, job.err, env.inspect(mr), _bodies(env), reviews, detail, gate, logs) == []
        lines = [line for line in logs.splitlines() if line.strip()]
        not_json = [line for line in lines if not _is_json(line)]
        assert not_json == []  # every line is one JSON object (design §3.7)
        records = [json.loads(line) for line in lines]
        assert {"time", "level", "logger", "message", "review_id", "step", "project", "mr"} <= set(records[0])
        in_review = [r for r in records if r.get("review_id")]
        assert in_review and all(r["project"] == mr.project_id and r["mr"] == mr.iid for r in in_review)
        assert any(r["logger"].startswith("uvicorn") for r in records)  # its lines go through our handler
    finally:
        env.stop_service()
    assert HOOK_SECRET != HOOK_MARK  # the suite's usual secret was not used


# ── F-SEC-04: the model endpoint must be an allowed host ─────────────────────


def test_f_sec_04_a_model_endpoint_outside_the_allowed_hosts_is_refused(env: Harness) -> None:
    """Tier 2: the service's settings list the hosts it may call. (A Tier 1 job's allowed hosts are the ones
    its own variables name, so there is nothing to refuse there.)"""
    env.start_service(env={"VLLM_BASE_URL": "http://outside.example/v1"}, wait=False)
    try:
        assert env.service_exit_code() == 2
        logs = env.service_logs()
        assert "VLLM_BASE_URL points to outside.example, which is not in network.allowed_hosts" in logs, logs
    finally:
        env.stop_service()
    assert env.llm_requests() == []
