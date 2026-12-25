"""Prepare and clean the developer's local GitLab for the integration suite (test plan §5.1, §5.3 — as changed
2026-12-03: the developer's GitLab, not a GitLab pod).

``python -m tests.integration.provision create`` — idempotent; everything lives under the group ``IT_GROUP``:

- users ``review-it-bot`` (the reviewer's bot), ``review-it-dev`` (a Developer opening MRs) and
  ``review-it-ops`` (Maintainer: makes the scenarios' own projects, variables and pipelines), each with a
  fresh 7-day personal access token;
- groups ``<group>``, ``<group>/tier1`` (CI-native: the job reviews by itself), ``<group>/tier2`` (the jobs
  call the service), ``<group>/platform`` (the projects' pipeline: the AI review jobs);
- the sample repositories (test plan §2.4) pushed into both tier groups, their pipeline read from the
  platform project (``ci_config_path``), so the samples keep their commit SHAs;
- a group runner (tag ``ai-review``) for the cluster's runner chart;
- the group CI/CD variables of each tier;
- GitLab's "allow requests to the local network from webhooks and integrations", which the webhooks to the
  cluster need (the value before is kept and restored by ``remove``);
- Tier 3 (tier-3 test plan §5.1): ``<group>/tier3`` with the monorepo sample; a user ``review-it-out``, who is
  in no group; an instance-wide, non-confidential OAuth application with the scope ``read_user`` and the
  callback ``http://127.0.0.1/callback``; the Tier 3 service's ``local-defaults.yaml`` and secrets
  (``service-local.env``). The users' passwords are kept in the state, for the scripted browser sign-in.

``python -m tests.integration.provision remove`` — deletes what ``create`` made and restores the setting.

Credentials: the admin token is read from ``/secrets/gitlab-root-token``; everything this writes (tokens, the
webhook secret) goes to ``IT_STATE`` — outside the repository (test plan §7.3). Nothing secret is printed.
"""

import base64
import datetime
import json
import os
import secrets
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx
import yaml

from ai_review.cli import ci_template_text
from tests.fixtures.samples import build_samples
from tests.unit.config.helpers import defaults_data, local_defaults_data

ROOT_TOKEN_FILE = Path("/secrets/gitlab-root-token")
SAMPLES = ("sample-monorepo", "sample-small", "sample-forbidden")
TIERS = ("tier1", "tier2")
DEVELOPER, MAINTAINER = 30, 40
LLM_HOST = "llm-emu.ai-review-test.svc"
LLM_URL = f"http://{LLM_HOST}:8080/v1"
MODEL = "qwen"
LOCAL_REQUESTS = "allow_local_requests_from_web_hooks_and_services"
# GitLab reserves user names starting with "ai-" for its own AI accounts (checked 2026-12-05 on 19.6.2)
USER_PREFIX = "review-it"
ROLES = ("bot", "dev", "ops", "out")  # out: a member of nothing (Tier 3, I-T3-03)
OAUTH_CALLBACK = "http://127.0.0.1/callback"  # the scripted sign-in's; any port on 127.0.0.1 (tier-3 §6)
LOCAL_SERVICE_HOST = "ai-review-local.it"  # the Tier 3 service's host name on the cluster's ingress


class Settings:
    """Where things are, from the environment setup.sh passes (lib.sh ``dev``)."""

    def __init__(self) -> None:
        self.state = Path(os.environ["IT_STATE"])
        self.host = os.environ["IT_HOST"]
        self.group = os.environ["IT_GROUP"]
        self.service_port = os.environ["IT_SERVICE_PORT"]
        self.image = os.environ["IT_PRODUCT_IMAGE"]
        self.gitlab = f"http://{self.host}"
        self.service = f"http://{self.host}:{self.service_port}"

    @property
    def state_file(self) -> Path:
        return self.state / "state.json"

    def load(self) -> dict[str, Any]:
        return json.loads(self.state_file.read_bytes()) if self.state_file.exists() else {}

    def save(self, state: dict[str, Any]) -> None:
        self.state.mkdir(parents=True, exist_ok=True)
        _private_write(self.state_file, json.dumps(state, indent=2).encode())


def _private_write(path: Path, content: bytes) -> None:
    path.write_bytes(content)
    path.chmod(0o600)


class GitLab:
    def __init__(self, url: str, token: str) -> None:
        self.http = httpx.Client(base_url=f"{url}/api/v4", headers={"PRIVATE-TOKEN": token}, timeout=60)

    def call(self, method: str, path: str, *, ok: tuple[int, ...] = (200, 201, 202, 204), **kw: Any) -> Any:
        response = self.http.request(method, path, **kw)
        if response.status_code not in ok:
            # the body names the problem; it never contains the caller's token
            raise SystemExit(f"GitLab {method} {path}: {response.status_code} {response.text[:300]}")
        return response.json() if response.content and response.status_code != 204 else None

    def find_one(self, path: str, key: str, value: Any, **params: Any) -> dict[str, Any] | None:
        for item in self.call("GET", path, params={"per_page": 100, **params}) or []:
            if item.get(key) == value:
                return dict(item)
        return None

    def wait_gone(self, path: str, what: str, timeout: float = 300) -> None:
        """A deletion GitLab finishes in the background (users, groups) must be over before the name is used
        again."""
        deadline = time.monotonic() + timeout
        while self.http.get(path).status_code != 404:
            if time.monotonic() > deadline:
                raise SystemExit(f"{what} is still being deleted after {timeout:.0f} s")
            time.sleep(3)


def _user(gl: GitLab, username: str, known: str | None) -> tuple[dict[str, Any], str]:
    """The user and its password. A password is set only when the user is created: checked on 19.6.2, a
    password the administrator sets at creation needs no change at sign-in, but one the administrator changes
    later is expired at once ("Your password expired"), which also stops its tokens. So an existing user keeps
    the password the run's state knows; one whose password is unknown is created again."""
    found = gl.find_one("/users", "username", username, username=username)
    if found is not None and found.get("state") != "blocked" and known:
        return found, known
    if found is not None and found.get("state") != "blocked":
        gl.call("DELETE", f"/users/{found['id']}", params={"hard_delete": "true"}, ok=(204, 404))
        found = gl.find_one("/users", "username", username, username=username) or found
    if found is not None:  # blocked: a deletion GitLab has not finished (minutes, in the background)
        gl.wait_gone(f"/users/{found['id']}", f"user {username}", timeout=900)
    password = secrets.token_urlsafe(24)
    created: dict[str, Any] = gl.call(
        "POST",
        "/users",
        json={
            "username": username,
            "name": username,
            "email": f"{username}@example.invalid",
            "password": password,
            "skip_confirmation": True,
        },
    )
    return created, password


def _token(gl: GitLab, user_id: int) -> str:
    expires = (datetime.date.today() + datetime.timedelta(days=7)).isoformat()
    created = gl.call(
        "POST",
        f"/users/{user_id}/personal_access_tokens",
        json={"name": "ai-review-it", "scopes": ["api"], "expires_at": expires},
    )
    return str(created["token"])


def _group(gl: GitLab, full_path: str, parent_id: int | None = None) -> dict[str, Any]:
    response = gl.http.get(f"/groups/{quote(full_path, safe='')}")
    if response.status_code == 200:
        group: dict[str, Any] = response.json()
        if not group.get("marked_for_deletion_on"):
            return group
        gl.wait_gone(f"/groups/{quote(full_path, safe='')}", f"group {full_path}")
    name = full_path.rsplit("/", 1)[-1]
    body: dict[str, Any] = {"name": name, "path": name, "visibility": "private"}
    if parent_id is not None:
        body["parent_id"] = parent_id
    created: dict[str, Any] = gl.call("POST", "/groups", json=body)
    return created


def _member(gl: GitLab, group_id: int, user_id: int, level: int) -> None:
    gl.call(
        "POST",
        f"/groups/{group_id}/members",
        json={"user_id": user_id, "access_level": level},
        ok=(201, 409),  # 409: already a member
    )


def _project(gl: GitLab, namespace_id: int, full_path: str, **extra: Any) -> dict[str, Any]:
    response = gl.http.get(f"/projects/{quote(full_path, safe='')}")
    if response.status_code == 200:
        project: dict[str, Any] = response.json()
        if extra:
            gl.call("PUT", f"/projects/{project['id']}", json=extra)
        return project
    name = full_path.rsplit("/", 1)[-1]
    created: dict[str, Any] = gl.call(
        "POST",
        "/projects",
        json={"name": name, "path": name, "namespace_id": namespace_id, "visibility": "private", **extra},
    )
    return created


def _file_actions(gl: GitLab, project_id: int, files: dict[str, str]) -> list[dict[str, str]]:
    actions = []
    for path, content in files.items():
        exists = gl.http.head(
            f"/projects/{project_id}/repository/files/{quote(path, safe='')}", params={"ref": "main"}
        )
        action = "update" if exists.status_code == 200 else "create"
        actions.append({"action": action, "file_path": path, "content": content})
    return actions


def _commit_files(gl: GitLab, project_id: int, files: dict[str, str], message: str) -> None:
    branches = gl.call("GET", f"/projects/{project_id}/repository/branches")
    body: dict[str, Any] = {"branch": "main", "commit_message": message}
    if not branches:
        body["actions"] = [{"action": "create", "file_path": p, "content": c} for p, c in files.items()]
    else:
        body["actions"] = _file_actions(gl, project_id, files)
    gl.call("POST", f"/projects/{project_id}/repository/commits", json=body)


def pipeline_file(settings: Settings) -> str:
    """The sample projects' pipeline: the AI review jobs as `ai-review ci-template` prints them, with the
    cluster's image."""
    return ci_template_text(settings.image)


def defaults_file(max_reviews: int = 2) -> str:
    """The installation's defaults.yaml: llm-emu as an OpenAI-compatible server; the small profile."""
    data = defaults_data()
    data["model"] = {
        "adapter": "openai_compatible",
        "model": MODEL,
        "verifier_model": MODEL,
        "connection": {
            "base_url_env": "VLLM_BASE_URL",
            # a window a 120-file MR fits in whole (I-E2E-07; ~77 k tokens of focus hunks, plan R6)
            "capabilities": {"tool_calling": True, "context_window_tokens": 200_000},
        },
        "max_concurrency_per_review": 4,
    }
    data["network"]["allowed_hosts"] = [LLM_HOST]
    data["concurrency"]["max_reviews"] = max_reviews
    return yaml.safe_dump(data, sort_keys=False)


def _push(settings: Settings, token: str, bare: Path, full_path: str) -> None:
    auth = base64.b64encode(f"oauth2:{token}".encode()).decode()
    env = {
        **os.environ,
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "http.extraHeader",
        "GIT_CONFIG_VALUE_0": f"Authorization: Basic {auth}",
        "GIT_TERMINAL_PROMPT": "0",
    }
    url = f"{settings.gitlab}/{full_path}.git"
    done = subprocess.run(
        ["git", "-C", str(bare), "push", "-q", "--force", url, "refs/heads/*:refs/heads/*"],
        env=env,
        capture_output=True,
        text=True,
    )
    if done.returncode != 0:
        raise SystemExit(f"git push to {full_path} failed: {done.stderr.strip()[:300]}")


def _variable(gl: GitLab, group_id: int, key: str, value: str, **flags: Any) -> None:
    body = {"key": key, "value": value, **flags}
    path = f"/groups/{group_id}/variables"
    if gl.http.get(f"{path}/{key}").status_code == 200:
        gl.call("PUT", f"{path}/{key}", json=body)
    else:
        gl.call("POST", path, json=body)


def _runner(gl: GitLab, group_id: int, state: dict[str, Any]) -> str:
    old = state.get("runner_id")
    if old:
        gl.call("DELETE", f"/runners/{old}", ok=(204, 404))
    created = gl.call(
        "POST",
        "/user/runners",
        json={
            "runner_type": "group_type",
            "group_id": group_id,
            "tag_list": "ai-review",
            "run_untagged": True,
            "description": "ai-review-it (k3d)",
        },
    )
    state["runner_id"] = created["id"]
    return str(created["token"])


def create(settings: Settings, repo: Path) -> None:
    gl = GitLab(settings.gitlab, ROOT_TOKEN_FILE.read_bytes().decode().strip())
    state = settings.load()

    current = gl.call("GET", "/application/settings")
    state.setdefault(LOCAL_REQUESTS, bool(current.get(LOCAL_REQUESTS)))
    gl.call("PUT", "/application/settings", json={LOCAL_REQUESTS: True})
    settings.save(state)

    users = {}
    for role in ROLES:
        username = f"{USER_PREFIX}-{role}"
        user, password = _user(gl, username, (state.get("users") or {}).get(role, {}).get("password"))
        token = _token(gl, user["id"])
        users[role] = {"id": user["id"], "username": username, "token": token, "password": password}
    state["users"] = users
    settings.save(state)

    top = _group(gl, settings.group)
    groups = {"top": top["id"]}
    for name in (*TIERS, "tier3", "platform"):
        groups[name] = _group(gl, f"{settings.group}/{name}", top["id"])["id"]
    state["groups"] = groups
    _member(gl, top["id"], users["bot"]["id"], DEVELOPER)
    _member(gl, top["id"], users["dev"]["id"], DEVELOPER)
    _member(gl, top["id"], users["ops"]["id"], MAINTAINER)
    # where the dev user forks a Tier 2 sample (I-E2E-09): inside tier2, so the fork's pipelines get the
    # service's address and the group runner as a contributor's fork would through its own settings
    groups["forks"] = _group(gl, f"{settings.group}/tier2/forks", groups["tier2"])["id"]
    _member(gl, groups["forks"], users["dev"]["id"], MAINTAINER)

    pipelines = _project(gl, groups["platform"], f"{settings.group}/platform/pipelines")
    _commit_files(gl, pipelines["id"], {"ai-review.yml": pipeline_file(settings)}, "the samples' pipeline")
    ci_config = f"ai-review.yml@{settings.group}/platform/pipelines"

    projects: dict[str, dict[str, int]] = {}
    with tempfile.TemporaryDirectory() as work:
        bare = build_samples(Path(work))
        for tier in TIERS:
            projects[tier] = {}
            for name in SAMPLES:
                full = f"{settings.group}/{tier}/{name}"
                project = _project(gl, groups[tier], full, ci_config_path=ci_config)
                _push(settings, users["ops"]["token"], bare[name], full)
                projects[tier][name] = project["id"]
        full = f"{settings.group}/tier3/sample-monorepo"  # Tier 3: no pipeline, no CI variables
        project = _project(gl, groups["tier3"], full)
        _push(settings, users["ops"]["token"], bare["sample-monorepo"], full)
        projects["tier3"] = {"sample-monorepo": project["id"]}
    state["projects"] = projects

    defaults = defaults_file()
    _private_write(settings.state / "defaults.yaml", defaults.encode())
    tier1, tier2 = groups["tier1"], groups["tier2"]
    _variable(gl, tier1, "GITLAB_URL", settings.gitlab)
    _variable(gl, tier1, "GITLAB_API_TOKEN", users["bot"]["token"], masked=True)
    # Tier 1's settings are CI/CD variables: llm-emu as an OpenAI-compatible server, as defaults_file has it
    _variable(gl, tier1, "AI_REVIEW_MODEL_ADAPTER", "openai_compatible")
    _variable(gl, tier1, "AI_REVIEW_MODEL", MODEL)
    _variable(gl, tier1, "AI_REVIEW_MODEL_BASE_URL", LLM_URL)
    _variable(gl, tier1, "AI_REVIEW_MODEL_CONTEXT_WINDOW", "200000")
    _variable(gl, tier2, "AI_REVIEW_SERVICE_URL", settings.service)

    runner_token = _runner(gl, top["id"], state)
    _private_write(settings.state / "runner-token", runner_token.encode())
    hook_secret = state.get("webhook_secret") or secrets.token_urlsafe(32)
    state["webhook_secret"] = hook_secret
    _private_write(
        settings.state / "service.env",
        f"GITLAB_API_TOKEN={users['bot']['token']}\nGITLAB_WEBHOOK_SECRET={hook_secret}\n".encode(),
    )
    settings.save(state)
    _tier3(gl, settings, state)
    print(f"GitLab ready: group {settings.group}, {len(SAMPLES) * len(TIERS) + 1} sample projects, runner")


def _tier3(gl: GitLab, settings: Settings, state: dict[str, Any]) -> None:
    """The OAuth application and the Tier 3 service's settings and secrets (tier-3 test plan §5.1)."""
    names = {"oauth": f"ai-review-it-{settings.group}", "oauth_other": f"other-it-{settings.group}"}
    for (
        key,
        name,
    ) in names.items():  # "other": a second application, whose tokens the service refuses (I-T3-02)
        listed = gl.call("GET", "/applications") or []
        application = next((a for a in listed if a["application_name"] == name), None)
        if application is None:
            application = gl.call(
                "POST",
                "/applications",
                data={
                    "name": name,
                    "redirect_uri": OAUTH_CALLBACK,
                    "scopes": "read_user",
                    "confidential": "false",
                },
            )
        state[key] = {"id": application["id"], "client_id": application["application_id"]}
    client_id = state["oauth"]["client_id"]
    data = local_defaults_data()
    data["local_reviews"]["mcp"]["gitlab_client_id"] = client_id
    data["local_reviews"]["mcp"]["gitlab_public_url"] = settings.gitlab
    data["local_reviews"]["per_person_per_hour"] = 1000
    data["local_reviews"]["lease_timeout_seconds"] = 5  # I-T3-09: a killed publish is taken over soon
    _private_write(settings.state / "local-defaults.yaml", yaml.safe_dump(data, sort_keys=False).encode())
    key = state.get("signing_key") or secrets.token_urlsafe(48)
    state["signing_key"] = key
    _private_write(
        settings.state / "service-local.env",
        (
            f"GITLAB_API_TOKEN={state['users']['bot']['token']}\nAI_REVIEW_SIGNING_KEY={key}\n"
            "AI_REVIEW_ALLOW_PLAIN_HTTP=1\n"  # the cluster's ingress is plain HTTP: tests only (tier-3 §6)
        ).encode(),
    )
    settings.save(state)


def _remove_group(gl: GitLab, full_path: str) -> None:
    """The run's group, without leftovers (GitLab 19.6.2, checked 2026-12-12). Deleting a group only schedules
    it: GitLab renames it ``<path>-deletion_scheduled-<id>`` and keeps it, projects included, until its date.
    Only a subgroup can then be removed at once (``permanently_remove`` with its renamed path), and only while
    no group above it is scheduled. So: every subgroup first, removed at once with its projects; then the
    top-level group, empty, is scheduled. A refusal stops the cleanup instead of passing for success."""
    response = gl.http.get(f"/groups/{quote(full_path, safe='')}")
    if response.status_code == 404:
        return
    top = gl.call("GET", f"/groups/{quote(full_path, safe='')}")
    for sub in gl.call("GET", f"/groups/{top['id']}/subgroups", params={"per_page": 100}) or []:
        gl.call("DELETE", f"/groups/{sub['id']}", ok=(202,))
        scheduled = gl.call("GET", f"/groups/{sub['id']}")  # its new, renamed path
        gl.call(
            "DELETE",
            f"/groups/{sub['id']}",
            params={"permanently_remove": "true", "full_path": scheduled["full_path"]},
            ok=(202,),
        )
    gl.call("DELETE", f"/groups/{top['id']}", ok=(202,))


def remove(settings: Settings) -> None:
    gl = GitLab(settings.gitlab, ROOT_TOKEN_FILE.read_bytes().decode().strip())
    state = settings.load()
    if state.get("runner_id"):
        gl.call("DELETE", f"/runners/{state['runner_id']}", ok=(204, 404))
    _remove_group(gl, settings.group)
    for key in ("oauth", "oauth_other"):
        if state.get(key):
            gl.call("DELETE", f"/applications/{state[key]['id']}", ok=(204, 404))
            if any(a["id"] == state[key]["id"] for a in gl.call("GET", "/applications") or []):
                raise SystemExit("an OAuth application is still listed after its deletion")
    deleted = []
    for role in ROLES:
        user = gl.find_one("/users", "username", f"{USER_PREFIX}-{role}", username=f"{USER_PREFIX}-{role}")
        if user is not None:
            gl.call("DELETE", f"/users/{user['id']}", params={"hard_delete": "true"}, ok=(204, 404))
            deleted.append(user)
    # GitLab blocks a deleted user at once and removes it in the background, minutes later (seen on 19.6.2:
    # ~5 min); the teardown is over only when nothing is left
    for user in deleted:
        gl.wait_gone(f"/users/{user['id']}", f"user {user['username']}", timeout=900)
    if LOCAL_REQUESTS in state:
        gl.call("PUT", "/application/settings", json={LOCAL_REQUESTS: state[LOCAL_REQUESTS]})
    for name in (
        "state.json",
        "runner-token",
        "service.env",
        "defaults.yaml",
        "local-defaults.yaml",
        "service-local.env",
    ):
        (settings.state / name).unlink(missing_ok=True)
    print(f"GitLab cleaned: group {settings.group}, its users and runner removed; settings restored")


def webhooks(settings: Settings) -> int:
    """The Tier 2 projects' webhooks, made by the setup scripts' own helper (deploy/setup/webhooks.py) with
    the maintainer's token, as an installation does."""
    state = settings.load()
    env = {
        **os.environ,
        "GITLAB_URL": settings.gitlab,
        "GITLAB_MAINTAINER_TOKEN": state["users"]["ops"]["token"],
        "GROUP": f"{settings.group}/tier2",
        "HOOK_URL": f"{settings.service}/v1/gitlab-events",
        "HOOK_SECRET": state["webhook_secret"],
    }
    helper = Path(__file__).resolve().parents[2] / "deploy" / "setup" / "webhooks.py"
    return subprocess.run([sys.executable, str(helper), "add"], env=env).returncode


def main(argv: list[str]) -> int:
    settings = Settings()
    if argv[1:] == ["create"]:
        create(settings, Path(__file__).resolve().parents[2])
    elif argv[1:] == ["webhooks"]:
        return webhooks(settings)
    elif argv[1:] == ["remove"]:
        remove(settings)
    else:
        print("usage: python -m tests.integration.provision create|remove", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
