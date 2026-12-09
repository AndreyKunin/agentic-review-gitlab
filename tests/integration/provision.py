"""Prepare and clean the developer's local GitLab for the integration suite (test plan §5.1, §5.3 — as changed
2026-12-03: the developer's GitLab, not a GitLab pod).

``python -m tests.integration.provision create`` — idempotent; everything lives under the group ``IT_GROUP``:

- users ``review-it-bot`` (the reviewer's bot), ``review-it-dev`` (a Developer opening MRs) and
  ``review-it-ops`` (Maintainer, the AI review administrator), each with a fresh 7-day personal access token;
- groups ``<group>``, ``<group>/tier1`` (CI-native: the job reviews by itself), ``<group>/tier2`` (the jobs
  call the service), ``<group>/platform`` (the CI component, tagged ``1.0.0``, and the projects' pipeline);
- the sample repositories (test plan §2.4) pushed into both tier groups, their pipeline read from the
  platform project (``ci_config_path``), so the samples keep their commit SHAs;
- a group runner (tag ``ai-review``) for the cluster's runner chart;
- the group CI/CD variables of each tier;
- GitLab's "allow requests to the local network from webhooks and integrations", which the webhooks to the
  cluster need (the value before is kept and restored by ``remove``).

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

from tests.fixtures.samples import build_samples
from tests.unit.config.helpers import defaults_data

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


def _user(gl: GitLab, username: str) -> dict[str, Any]:
    found = gl.find_one("/users", "username", username, username=username)
    if found is not None and found.get("state") != "blocked":
        return found
    if found is not None:  # blocked: a deletion GitLab has not finished (minutes, in the background)
        gl.wait_gone(f"/users/{found['id']}", f"user {username}", timeout=900)
    created: dict[str, Any] = gl.call(
        "POST",
        "/users",
        json={
            "username": username,
            "name": username,
            "email": f"{username}@example.invalid",
            "password": secrets.token_urlsafe(24),
            "skip_confirmation": True,
        },
    )
    return created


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


def _component_files(repo: Path) -> dict[str, str]:
    return {
        "templates/ai-review.yml": (repo / "templates" / "ai-review.yml").read_bytes().decode(),
        "README.md": "# ai-review\n\nThe CI/CD component under test (integration suite).\n",
    }


def pipeline_file(settings: Settings) -> str:
    """The sample projects' pipeline: the component, from the platform project, with the cluster's image."""
    return (
        "include:\n"
        f"  - component: $CI_SERVER_FQDN/{settings.group}/platform/ai-review/ai-review@1.0.0\n"
        "    inputs:\n"
        f"      image: {settings.image}\n"
    )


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


def _publish(gl: GitLab, project_id: int, full_path: str) -> None:
    """The component in the CI/CD Catalog, released as 1.0.0, so that ``@1.0.0`` and ``@~latest`` resolve
    (I-CMP-02). Seen on GitLab 19.6.2: making a catalog resource needs the Owner role (the admin here); a
    release made through the Releases API after that is published as a catalog version."""
    gl.call("PUT", f"/projects/{project_id}", json={"description": "AI review of merge requests"})
    graphql = str(gl.http.base_url).removesuffix("/api/v4/") + "/api/graphql"
    query = "query($p: ID!) { ciCatalogResource(fullPath: $p) { id } }"
    found = gl.call("POST", graphql, json={"query": query, "variables": {"p": full_path}})
    if not (found.get("data") or {}).get("ciCatalogResource"):
        # asked only once: for a project that is a catalog resource already, GitLab 19.6.2 answers 500
        mutation = "mutation($p: ID!) { catalogResourcesCreate(input: {projectPath: $p}) { errors } }"
        created = gl.call("POST", graphql, json={"query": mutation, "variables": {"p": full_path}})
        result = (created.get("data") or {}).get("catalogResourcesCreate") or {}
        if created.get("errors") or result.get("errors"):
            raise SystemExit(f"GitLab: the component is no catalog resource: {json.dumps(created)[:300]}")
    if gl.http.get(f"/projects/{project_id}/releases/1.0.0").status_code == 200:
        # only when it is there: for a missing release of a new catalog project GitLab 19.6.2 answers 403
        gl.call("DELETE", f"/projects/{project_id}/releases/1.0.0")
    gl.call("DELETE", f"/projects/{project_id}/repository/tags/1.0.0", ok=(204, 404))
    gl.call("POST", f"/projects/{project_id}/repository/tags", json={"tag_name": "1.0.0", "ref": "main"})
    gl.call("POST", f"/projects/{project_id}/releases", json={"tag_name": "1.0.0", "description": "1.0.0"})


def create(settings: Settings, repo: Path) -> None:
    gl = GitLab(settings.gitlab, ROOT_TOKEN_FILE.read_bytes().decode().strip())
    state = settings.load()

    current = gl.call("GET", "/application/settings")
    state.setdefault(LOCAL_REQUESTS, bool(current.get(LOCAL_REQUESTS)))
    gl.call("PUT", "/application/settings", json={LOCAL_REQUESTS: True})
    settings.save(state)

    users = {}
    for role in ("bot", "dev", "ops"):
        username = f"{USER_PREFIX}-{role}"
        user = _user(gl, username)
        users[role] = {"id": user["id"], "username": username, "token": _token(gl, user["id"])}
    state["users"] = users
    settings.save(state)

    top = _group(gl, settings.group)
    groups = {"top": top["id"]}
    for name in (*TIERS, "platform"):
        groups[name] = _group(gl, f"{settings.group}/{name}", top["id"])["id"]
    state["groups"] = groups
    _member(gl, top["id"], users["bot"]["id"], DEVELOPER)
    _member(gl, top["id"], users["dev"]["id"], DEVELOPER)
    _member(gl, top["id"], users["ops"]["id"], MAINTAINER)
    # where the dev user forks a Tier 2 sample (I-E2E-09): inside tier2, so the fork's pipelines get the
    # service's address and the group runner as a contributor's fork would through its own settings
    groups["forks"] = _group(gl, f"{settings.group}/tier2/forks", groups["tier2"])["id"]
    _member(gl, groups["forks"], users["dev"]["id"], MAINTAINER)

    component = _project(gl, groups["platform"], f"{settings.group}/platform/ai-review")
    _commit_files(gl, component["id"], _component_files(repo), "the ai-review component")
    _publish(gl, component["id"], f"{settings.group}/platform/ai-review")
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
    print(f"GitLab ready: group {settings.group}, {len(SAMPLES) * len(TIERS)} sample projects, runner")


def remove(settings: Settings) -> None:
    gl = GitLab(settings.gitlab, ROOT_TOKEN_FILE.read_bytes().decode().strip())
    state = settings.load()
    if state.get("runner_id"):
        gl.call("DELETE", f"/runners/{state['runner_id']}", ok=(204, 404))
    path = quote(settings.group, safe="")
    response = gl.http.get(f"/groups/{path}")
    if response.status_code == 200:
        # GitLab marks a group for deletion first; the second call removes it now
        gl.call("DELETE", f"/groups/{path}", ok=(202, 400))
        gl.call(
            "DELETE",
            f"/groups/{path}",
            params={"permanently_remove": "true", "full_path": settings.group},
            ok=(202, 400, 404),
        )
    deleted = []
    for role in ("bot", "dev", "ops"):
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
    for name in ("state.json", "runner-token", "service.env", "defaults.yaml"):
        (settings.state / name).unlink(missing_ok=True)
    print(f"GitLab cleaned: group {settings.group}, its users and runner removed; settings restored")


def webhooks(settings: Settings) -> int:
    """The Tier 2 projects' webhooks, made by the product's own command (design §8.4) as the administrator."""
    state = settings.load()
    env = {
        **os.environ,
        "GITLAB_URL": settings.gitlab,
        "GITLAB_TOKEN": state["users"]["ops"]["token"],
        "GITLAB_WEBHOOK_SECRET": state["webhook_secret"],
        "AI_REVIEW_SERVICE_URL": settings.service,
    }
    command = ["ai-review", "admin", "webhooks", "sync", "--group", f"{settings.group}/tier2"]
    return subprocess.run(command, env=env).returncode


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
