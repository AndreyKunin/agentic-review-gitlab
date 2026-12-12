"""Reconfiguration without redeploying (plan step 16 part A; design §5.4, §8.4; F-CFG-01…07, F-API-10): the
service in its container takes a new defaults.yaml through the API, drains, re-executes itself in place and
starts with it — or, if it cannot start with it, rejects it and keeps working with the previous one."""

import json
import shutil
import subprocess
import time
import uuid
from pathlib import Path
from typing import Any

import httpx
import yaml

from tests.functional.harness import (
    BOT_TOKEN,
    HOOK_SECRET,
    OPS_TOKEN,
    REPOS,
    SERVICE,
    SERVICE_NAME,
    Harness,
)
from tests.functional.test_tier2 import blocked
from tests.support import git_commits
from tests.unit.engine.test_engine_with_emu import SCENARIO

YAML = {"Content-Type": "application/yaml"}


def _active(service: Harness) -> tuple[str, dict[str, Any]]:
    got = service.service_api("GET", "/v1/configuration")
    assert got.status_code == 200, got.text
    return got.headers["etag"], yaml.safe_load(got.content)


def _put(service: Harness, data: dict[str, Any], etag: str) -> httpx.Response:
    return service.service_api(
        "PUT", "/v1/configuration", content=yaml.safe_dump(data).encode(), headers={**YAML, "If-Match": etag}
    )


def _pid() -> str:
    return subprocess.run(
        ["docker", "inspect", "-f", "{{.State.Pid}} {{.RestartCount}}", SERVICE_NAME],
        capture_output=True, text=True, check=True,
    ).stdout.strip()  # fmt: skip


def test_f_cfg_01_a_raised_daily_budget_is_applied_by_a_restart_in_place(service: Harness) -> None:
    etag, data = _active(service)
    assert etag == '"rev-1"'
    before = _pid()
    data["budget"]["daily"]["max_input_tokens"] = 40_000_000
    put = _put(service, data, etag)
    assert put.status_code == 202, put.text
    assert put.json()["summary"] == "budget.daily.max_input_tokens: 10000000 → 40000000"
    started = time.monotonic()
    revision = service.wait_revision(put.json()["revision"])  # a 30 s long poll stays open meanwhile
    assert revision["status"] == "active", revision
    # defect (2026-12-11): the restart waited for the open long poll to time out (33 s); now it ends it
    assert time.monotonic() - started < 15, time.monotonic() - started
    etag, now = _active(service)
    assert (
        etag == f'"rev-{revision["revision"]}"' and now["budget"]["daily"]["max_input_tokens"] == 40_000_000
    )
    assert _pid() == before  # the same process, re-executed in place; no container restart
    blocked(service)  # and it reviews as before


def test_f_cfg_02_if_match_required_and_current(service: Harness) -> None:
    _, data = _active(service)
    missing = service.service_api(
        "PUT", "/v1/configuration", content=yaml.safe_dump(data).encode(), headers=YAML
    )
    assert missing.status_code == 428
    assert _put(service, data, '"rev-0"').status_code == 412


def test_f_cfg_03_an_invalid_file_and_an_adapter_without_its_variable(service: Harness) -> None:
    etag, data = _active(service)
    bad = json.loads(json.dumps(data))
    bad["gate"]["mode"] = "strict"
    answer = _put(service, bad, etag)
    assert answer.status_code == 422 and answer.json()["errors"][0]["pointer"] == "/gate/mode"
    other = json.loads(json.dumps(data))
    other["model"]["connection"]["base_url_env"] = "OTHER_VLLM_URL"  # a variable the service does not have
    answer = _put(service, other, etag)
    assert answer.status_code == 422 and "OTHER_VLLM_URL is not set" in answer.json()["errors"][0]["detail"]
    assert _active(service)[0] == etag  # nothing changed


def _directory(name: str, values: dict[str, str]) -> str:
    path = REPOS / "secrets" / f"{name}-{uuid.uuid4().hex[:8]}"
    path.mkdir(parents=True)
    for key, value in values.items():
        (path / key).write_bytes(value.encode())
    return str(path)


SECRETS = {"GITLAB_API_TOKEN": BOT_TOKEN, "GITLAB_WEBHOOK_SECRET": HOOK_SECRET}


def _slow_review(service: Harness) -> Any:
    """A review that is in its verify step for a while: the drain waits for that step."""
    service.scenario(SCENARIO)
    service.llm_faults(
        {"kind": "slow", "delay_s": 8, "match": {"system_contains": "Review step: verify"}, "times": 1}
    )
    mr = service.mr()
    service.hook(mr)
    service.command(mr, "/ai-review")
    deadline = time.monotonic() + 60
    while not any("Review step: verify" in json.dumps(r) for r in service.llm_requests()):
        assert time.monotonic() < deadline, "the review never reached verify"
        time.sleep(0.2)
    return mr


def test_f_cfg_04_settings_that_pass_the_check_but_fail_at_start_are_rejected(service: Harness) -> None:
    first = _directory("k8s-a", SECRETS)
    path, env = service.defaults(secrets={"provider": "kubernetes", "kubernetes": {"directory": first}})
    service.start_service((path, env), secrets_in_environment=False)
    second = _directory("k8s-b", SECRETS)
    mr = _slow_review(service)
    etag, data = _active(service)
    data["secrets"]["kubernetes"]["directory"] = second
    put = _put(service, data, etag)
    assert put.status_code == 202, put.text  # the dry run found the files
    for name in SECRETS:  # gone before the service restarts with them
        (Path(second) / name).unlink()
    revision = service.wait_revision(put.json()["revision"])
    assert revision["status"] == "rejected"
    assert "secrets (kubernetes): GITLAB_API_TOKEN is missing" in revision["error"]["detail"]
    etag_after, now = _active(service)  # it keeps working with the previous revision
    assert etag_after == etag and now["secrets"]["kubernetes"]["directory"] == first
    (review,) = service.wait_reviews_done(mr)
    assert review["status"] == "succeeded"


def test_f_cfg_08_a_model_changed_through_the_api_is_the_one_reviews_use(service: Harness) -> None:
    """A model changed with `configuration set` is the one the review processes call: the model name travels
    in the job's effective configuration, not in the seed file the processes read (checked 2026-12-08)."""
    etag, data = _active(service)
    data["model"]["model"] = data["model"]["verifier_model"] = "qwen-next"
    put = _put(service, data, etag)
    assert put.status_code == 202, put.text
    assert service.wait_revision(put.json()["revision"])["status"] == "active"
    blocked(service)
    models = {request["body"].get("model") for request in service.llm_requests()}
    assert models == {"qwen-next"}, models


def test_f_cfg_09_an_adapter_changed_through_the_api_is_the_one_reviews_use(service: Harness) -> None:
    """Another adapter set with `configuration set` is the one the review processes connect with — not the
    seed's (the seed here is openai_compatible)."""
    path, env = service.defaults()
    service.start_service((path, env), env={"ANTHROPIC_API_KEY": "emu"})
    etag, data = _active(service)
    data["model"] = {
        **data["model"],
        "adapter": "anthropic",
        "model": "claude-sonnet-5-5",
        "verifier_model": "claude-sonnet-5-5",
        "connection": {"api_key_env": "ANTHROPIC_API_KEY", "base_url": "http://llm-emu:8080"},
    }
    put = _put(service, data, etag)
    assert put.status_code == 202, put.text
    assert service.wait_revision(put.json()["revision"])["status"] == "active"
    blocked(service)
    protocols = {request["protocol"] for request in service.llm_requests()}
    assert protocols == {"anthropic"}, protocols


def test_f_cfg_05_a_review_running_during_a_change_completes(service: Harness) -> None:
    mr = _slow_review(service)
    etag, data = _active(service)
    data["concurrency"]["max_reviews"] = 3
    put = _put(service, data, etag)
    assert service.wait_revision(put.json()["revision"])["status"] == "active"
    (review,) = service.wait_reviews_done(mr)
    assert review["status"] == "succeeded" and len(service.threads(mr)) == 2  # resumed after the restart


def test_f_cfg_06_admin_cli_round_trip(service: Harness) -> None:
    job = service.admin(
        "ai-review admin configuration get --output /tmp/d.yaml"
        " && sed -i 's/max_reviews: 5/max_reviews: 4/' /tmp/d.yaml"
        " && ai-review admin configuration set /tmp/d.yaml --wait"
        " && ai-review admin configuration revisions"
    )
    assert job.code == 0, job.out + job.err
    lines = job.out.splitlines()
    assert lines[0] == "revision 1 written to /tmp/d.yaml"
    assert lines[1] == "revision 2 pending: concurrency.max_reviews: 5 → 4"
    assert lines[2].startswith("revision 2 active since ")
    assert lines[3].split()[:2] == ["2", "active"] and lines[4].split()[:2] == ["1", "superseded"]
    assert _active(service)[1]["concurrency"]["max_reviews"] == 4


def test_f_cfg_07_the_seed_only_counts_when_it_changes(service: Harness) -> None:
    path, env = service.defaults()
    service.start_service((path, env))
    etag, data = _active(service)
    data["concurrency"]["max_reviews"] = 2
    put = _put(service, data, etag)
    api_revision = service.wait_revision(put.json()["revision"])["revision"]
    service.kill_and_restart_service()  # the seed unchanged
    assert _active(service)[0] == f'"rev-{api_revision}"'  # the API change stays
    seed = yaml.safe_load(Path(path).read_bytes())
    seed["concurrency"]["max_reviews"] = 3
    Path(path).write_bytes(yaml.safe_dump(seed).encode())
    service.kill_and_restart_service()  # the seed changed
    etag, now = _active(service)
    assert etag == f'"rev-{api_revision + 1}"' and now["concurrency"]["max_reviews"] == 3
    newest = service.service_api("GET", "/v1/configuration/revisions").json()["items"][0]
    assert (newest["submitted_by"], newest["status"]) == ("seed", "active")


def _project(service: Harness, group: str, name: str, rules: str | None) -> int:
    """A project of the operator (Maintainer) with its project file, or none."""
    repo = REPOS / "projects" / f"{group}-{name}.git"
    shutil.copytree(service.samples / "sample-monorepo.git", repo)
    # the sample carries its own project file (enabled: true); None removes it
    content = None if rules is None else f"version: 1\n{rules}\n"
    git_commits.commit(repo, "main", {"ai-review-rules.yaml": content})
    members = {"ops": 40, "dev": 30}
    created: int = service.gitlab.post(
        "/_emu/projects", json={"path": f"{group}/{name}", "repo": str(repo), "members": members}
    ).json()["id"]
    return created


EMU_API = "http://gitlab-emu:8090/api/v4"


def _hooks(project: int) -> list[str]:
    found = httpx.get(f"{EMU_API}/projects/{project}/hooks", headers={"PRIVATE-TOKEN": OPS_TOKEN}, timeout=30)
    return [h["url"] for h in found.json()]


def test_f_api_10_webhooks_sync(service: Harness) -> None:
    group = f"sync-{uuid.uuid4().hex[:6]}"
    ids = {
        "a": _project(service, group, "a", "enabled: true"),
        "b": _project(service, group, "b", "enabled: true"),
        "hooked": _project(service, group, "hooked", "enabled: true"),
        "off": _project(service, group, "off", "enabled: false"),
        "plain": _project(service, group, "plain", None),  # projects.enabled_by_default is false
    }
    url = f"{SERVICE}/v1/gitlab-events"
    hook = {"url": url, "token": HOOK_SECRET, "note_events": True}
    httpx.post(
        f"{EMU_API}/projects/{ids['hooked']}/hooks",
        headers={"PRIVATE-TOKEN": OPS_TOKEN},
        json=hook,
        timeout=30,
    ).raise_for_status()
    dry = service.admin(f"ai-review admin webhooks sync --group {group} --dry-run")
    assert dry.code == 0 and dry.out.endswith("0 webhooks added (dry run)\n"), dry.out + dry.err
    first = service.admin(f"ai-review admin webhooks sync --group {group}")
    assert first.code == 0 and first.out.endswith("2 webhooks added\n"), first.out + first.err
    second = service.admin(f"ai-review admin webhooks sync --group {group}")
    assert second.code == 0 and second.out.endswith("0 webhooks added\n")
    assert [len(_hooks(ids[k])) for k in ("a", "b", "hooked", "off", "plain")] == [1, 1, 1, 0, 0]
    group_calls = [c for c in service.gitlab_calls() if c["path"].startswith(f"/api/v4/groups/{group}")]
    assert group_calls and {c["user"] for c in group_calls} == {
        "ops"
    }  # the operator's token, never the bot's


# ── the engine redesign's settings (plan R2) ─────────────────────────────────

BATCHING = {"max_files": 12, "max_diff_tokens": "auto", "parallel": 4, "max_turns": 6}


def test_a_file_that_still_has_batching_is_refused_at_start_and_by_the_api(env: Harness) -> None:
    env.start_service(defaults=env.defaults(review__batching=BATCHING), wait=False)
    try:
        assert env.service_exit_code() == 2
        logs = env.service_logs()
        assert "review.batching" in logs and "was replaced by review.max_turns" in logs, logs[-2000:]
    finally:
        env.stop_service()
    env.start_service()  # with the built-in defaults: 300 k / 30 k per review, no batching
    try:
        etag, data = _active(env)
        assert (
            data["budget"]["per_review"]["max_input_tokens"] == 300_000 and "batching" not in data["review"]
        )
        old = json.loads(json.dumps(data))
        old["review"]["batching"] = BATCHING
        answer = _put(env, old, etag)
        assert answer.status_code == 422 and answer.json()["errors"][0]["pointer"] == "/review/batching"
        assert "was replaced by review.max_turns" in answer.json()["errors"][0]["detail"]
    finally:
        env.stop_service()
