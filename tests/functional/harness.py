"""The functional harness (test plan §4.1): emulators set up through their control APIs, CI jobs in
containers.

Tests act only from outside: they prepare gitlab-emu (users, a project with a sample repository, an MR) and
llm-emu (a scenario, faults), run the real product image as the CI job (``ai-review run``) on the
environment's
network, and observe through the emulators — threads, notes, drafts, calls, and the requests the "model" got.
"""

import copy
import json
import os
import shutil
import subprocess
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import yaml

from tests.fixtures.samples import build_samples
from tests.support import git_commits
from tests.unit.config.helpers import TEST_CLIENT_ID, defaults_data, local_defaults_data

REPOS = Path("/repos")
GITLAB = "http://gitlab-emu:8090"
GITLAB_CONTROL = "http://gitlab-emu:8091"
LLM = "http://llm-emu:8080"
LLM_CONTROL = "http://llm-emu:8081"
BOT_TOKEN = "bot-token"
DEV_TOKEN = "dev-token"
OPS_TOKEN = "ops-token"  # the projects' maintainer
USERS = {
    "ai-review-bot": BOT_TOKEN,
    "dev": DEV_TOKEN,
    "ops": OPS_TOKEN,
    "reporter": "reporter-token",
    "outsider": "outsider-token",
}
SERVICE_NAME = "ai-review-service"
SERVICE = f"http://{SERVICE_NAME}:8080"
HOOK_SECRET = "functional-hook-secret"
SIGNING_KEY = "functional-signing-key-" + "k" * 16  # Tier 3: at least 32 characters

# The container baseline every product container of the suite runs under (design §8.1, plan step 16 part C):
# its own user, read-only root, all capabilities dropped, no new privileges, the default seccomp profile, a
# process limit, never the host network. Every scenario therefore proves the product works inside it.
SANDBOX = [
    "--user", "10001:10001",
    "--read-only",
    "--tmpfs", "/tmp:size=256m,mode=1777",
    "--tmpfs", "/work:size=512m,uid=10001,gid=10001,mode=0700",
    "--cap-drop", "ALL",
    "--security-opt", "no-new-privileges",
    "--pids-limit", "512",
]  # fmt: skip
SUMMARY_MARKER = "<!-- ai-review:summary -->"


def _model(adapter: str, **connection: Any) -> dict[str, Any]:
    return {"adapter": adapter, "connection": connection}


GOOGLE = {"GCP_PROJECT_ID": "emu-project", "GOOGLE_APPLICATION_CREDENTIALS": "/repos/config/google-sa.json"}
VERTEX = {"project_env": "GCP_PROJECT_ID", "location": "europe-west4", "base_url": LLM}
SMALL_WINDOW = {"tool_calling": True, "context_window_tokens": 32768}

# name → (model settings, environment, model id)
ADAPTERS: dict[str, tuple[dict[str, Any], dict[str, str], str]] = {
    "openai_compatible": (
        _model("openai_compatible", base_url_env="VLLM_BASE_URL", capabilities=SMALL_WINDOW),
        {"VLLM_BASE_URL": f"{LLM}/v1"},
        "qwen",
    ),
    "anthropic": (
        _model("anthropic", api_key_env="ANTHROPIC_API_KEY", base_url=LLM),
        {"ANTHROPIC_API_KEY": "emu"},
        "claude-sonnet-5-5",
    ),
    "openai": (
        _model("openai", api_key_env="OPENAI_API_KEY", base_url=f"{LLM}/v1"),
        {"OPENAI_API_KEY": "emu"},
        "gpt-6.1-sol",
    ),
    "gemini": (
        _model("gemini", api_key_env="GEMINI_API_KEY", base_url=LLM),
        {"GEMINI_API_KEY": "emu"},
        "gemini-4-carbon",
    ),
    "bedrock": (
        _model("bedrock", region="eu-central-1", base_url=LLM),
        {"AWS_ACCESS_KEY_ID": "AKIDEMU", "AWS_SECRET_ACCESS_KEY": "emu-secret"},
        "arn:aws:bedrock:eu-central-1:1:inference-profile/eu.x",
    ),
    "azure_openai": (
        _model("azure_openai", endpoint_env="AZURE_OPENAI_ENDPOINT", api_key_env="AZURE_OPENAI_API_KEY"),
        {"AZURE_OPENAI_ENDPOINT": LLM, "AZURE_OPENAI_API_KEY": "emu"},
        "review-deployment",
    ),
    "vertex-gemini": (_model("vertex", **VERTEX), GOOGLE, "gemini-4-carbon"),
    "vertex-claude": (_model("vertex", **VERTEX), GOOGLE, "claude-opus-5-5"),
}
GOOGLE_KEY = REPOS / "config" / "google-sa.json"

# Tier 1: name → the CI/CD variables that choose the same model and connection as ADAPTERS
TIER_1: dict[str, dict[str, str]] = {
    "openai_compatible": {"AI_REVIEW_MODEL_BASE_URL": f"{LLM}/v1", "AI_REVIEW_MODEL_CONTEXT_WINDOW": "32768"},
    "anthropic": {"AI_REVIEW_MODEL_API_KEY": "emu", "AI_REVIEW_MODEL_BASE_URL": LLM},
    "openai": {"AI_REVIEW_MODEL_API_KEY": "emu", "AI_REVIEW_MODEL_BASE_URL": f"{LLM}/v1"},
    "gemini": {"AI_REVIEW_MODEL_API_KEY": "emu", "AI_REVIEW_MODEL_BASE_URL": LLM},
    "bedrock": {
        "AI_REVIEW_MODEL_REGION": "eu-central-1",
        "AI_REVIEW_MODEL_BASE_URL": LLM,
        "AWS_ACCESS_KEY_ID": "AKIDEMU",
        "AWS_SECRET_ACCESS_KEY": "emu-secret",
    },
    "azure_openai": {"AI_REVIEW_MODEL_BASE_URL": LLM, "AI_REVIEW_MODEL_API_KEY": "emu"},
    "vertex-gemini": {
        "AI_REVIEW_MODEL_PROJECT": "emu-project",
        "AI_REVIEW_MODEL_REGION": "europe-west4",
        "AI_REVIEW_MODEL_BASE_URL": LLM,
        "GOOGLE_APPLICATION_CREDENTIALS": "/repos/config/google-sa.json",
    },
}
TIER_1["vertex-claude"] = TIER_1["vertex-gemini"]


@dataclass
class Job:
    code: int
    out: str
    err: str


@dataclass
class Mr:
    project: str  # path, e.g. grp/app-1a2b
    project_id: int
    iid: int
    repo: Path
    source: str | None = None  # the fork, for a fork MR
    source_id: int | None = None
    target_repo: Path | None = None  # the target project's repository when it is not ``repo`` (a fork MR)

    @property
    def control_path(self) -> str:
        return f"/_emu/merge_requests/{self.project}/{self.iid}"


class Harness:
    def __init__(self) -> None:
        self.gitlab = httpx.Client(base_url=GITLAB_CONTROL, timeout=30)
        self.llm = httpx.Client(base_url=LLM_CONTROL, timeout=30)
        self.network = os.environ["FUNCTIONAL_NETWORK"]
        self.volume = os.environ["FUNCTIONAL_REPOS_VOLUME"]
        self.image = os.environ["FUNCTIONAL_JOB_IMAGE"]
        self.samples = REPOS / "samples"

    # ── the environment ──────────────────────────────────────────────────────

    def close(self) -> None:
        self.gitlab.close()
        self.llm.close()

    def wait_until_ready(self, seconds: float = 60) -> None:
        deadline = time.monotonic() + seconds
        while True:
            try:
                self.gitlab.get("/_emu/health").raise_for_status()
                self.llm.get("/_emu/requests").raise_for_status()
                return
            except httpx.HTTPError:
                if time.monotonic() > deadline:
                    raise
                time.sleep(0.5)

    def google_key(self) -> None:
        """A service-account key whose token endpoint is llm-emu (Vertex: google.auth.default() reads it)."""
        if GOOGLE_KEY.exists():
            return
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import rsa

        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        pem = key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        )
        info = {
            "type": "service_account",
            "project_id": "emu-project",
            "private_key_id": "1",
            "private_key": pem.decode(),
            "client_email": "ai-review@emu-project.iam.gserviceaccount.com",
            "client_id": "1",
            "token_uri": f"{LLM}/token",
        }
        GOOGLE_KEY.parent.mkdir(parents=True, exist_ok=True)
        GOOGLE_KEY.write_bytes(json.dumps(info).encode())
        GOOGLE_KEY.chmod(0o644)  # the job container runs as another user

    def build_samples(self) -> None:
        if not (self.samples / "sample-monorepo.git").exists():
            shutil.rmtree(self.samples, ignore_errors=True)
            built = build_samples(self.samples / "build")
            for name, repo in built.items():
                shutil.copytree(repo, self.samples / f"{name}.git")

    def reset(self) -> None:
        self.gitlab.post("/_emu/reset").raise_for_status()
        self._pipelines.clear()  # gitlab-emu forgot them
        self.llm.post("/_emu/reset").raise_for_status()
        for user, token in USERS.items():
            self.gitlab.post("/_emu/users", json={"username": user, "token": token}).raise_for_status()

    # ── gitlab-emu ───────────────────────────────────────────────────────────

    def mr(self, sample: str = "sample-monorepo", branch: str = "planted", **options: Any) -> Mr:
        """A new project with a fresh copy of ``sample`` and an MR from ``branch`` to main."""
        name = f"app-{uuid.uuid4().hex[:8]}"
        repo = Path(shutil.copytree(self.samples / f"{sample}.git", REPOS / "projects" / f"{name}.git"))
        members = {"ai-review-bot": 30, "dev": 30, "reporter": 20, "ops": 40}
        project = self.gitlab.post(
            "/_emu/projects", json={"path": f"grp/{name}", "repo": str(repo), "members": members}
        ).json()
        source = source_id = None
        target_repo = repo
        if options.get("fork"):
            fork_repo = Path(shutil.copytree(repo, REPOS / "projects" / f"{name}-fork.git"))
            fork = self.gitlab.post(
                "/_emu/projects",
                json={
                    "path": f"dev/{name}",
                    "repo": str(fork_repo),
                    "members": {"dev": 50},
                    "forked_from": f"grp/{name}",
                },
            ).json()
            source, source_id, repo = f"dev/{name}", fork["id"], fork_repo
        mr = self.gitlab.post(
            "/_emu/merge_requests",
            json={
                "project": f"grp/{name}",
                "source_branch": branch,
                "author": "dev",
                "labels": list(options.get("labels", [])),
                "draft": options.get("draft", False),
                "source_project": source,
            },
        ).json()
        return Mr(
            project=f"grp/{name}",
            project_id=project["id"],
            iid=mr["iid"],
            repo=repo,
            source=source,
            source_id=source_id,
            target_repo=target_repo,
        )

    def update(self, mr: Mr, **changes: Any) -> str:
        """Draft flag, labels; and the MR head follows its source branch. Returns the head commit."""
        head: str = self.gitlab.post(f"{mr.control_path}/update", json=changes).json()["head_sha"]
        return head

    def push(self, mr: Mr, files: dict[str, str | None], branch: str = "planted") -> str:
        git_commits.commit(mr.repo, branch, files)
        return self.update(mr)

    def set_rules(self, mr: Mr, text: str | None) -> None:
        """The project file on the target branch (None removes it)."""
        git_commits.commit(mr.target_repo or mr.repo, "main", {"ai-review-rules.yaml": text})
        self.update(mr)

    def inspect(self, mr: Mr) -> dict[str, Any]:
        found: dict[str, Any] = self.gitlab.get(mr.control_path).json()
        return found

    def threads(self, mr: Mr) -> list[dict[str, Any]]:
        """The bot's finding threads (first note by the bot, with a finding marker)."""
        return [
            d
            for d in self.inspect(mr)["discussions"]
            if d["notes"][0]["author"]["username"] == "ai-review-bot"
            and "<!-- ai-review:finding " in d["notes"][0]["body"]
        ]

    def summary(self, mr: Mr) -> str | None:
        notes = [
            d["notes"][0]["body"]
            for d in self.inspect(mr)["discussions"]
            if d["notes"][0]["body"].startswith(SUMMARY_MARKER)
        ]
        assert len(notes) <= 1, "more than one summary note"
        return notes[0] if notes else None

    def hidden_summary(self, mr: Mr) -> str | None:
        """The bot's draft keeping the state while nothing is open (only the bot sees it)."""
        drafts = [d["note"] for d in self.inspect(mr)["drafts"] if d["note"].startswith(SUMMARY_MARKER)]
        assert len(drafts) <= 1, "more than one state draft"
        return drafts[0] if drafts else None

    def state_block(self, mr: Mr) -> dict[str, Any] | None:
        """The state, from the summary note or, while nothing is open, from the bot's draft."""
        body = self.summary(mr) or self.hidden_summary(mr)
        if body is None or "<!-- ai-review:state " not in body:
            return None
        raw = body.split("<!-- ai-review:state ", 1)[1].split(" -->", 1)[0]
        found: dict[str, Any] = json.loads(raw)
        return found

    def gitlab_fault(
        self, path: str, status: int, times: int = 1, method: str = "*", delay_s: float = 0.0
    ) -> None:
        self.gitlab.post(
            "/_emu/faults",
            json={"method": method, "path": path, "status": status, "times": times, "delay_s": delay_s},
        ).raise_for_status()

    def gitlab_calls(self) -> list[dict[str, Any]]:
        calls: list[dict[str, Any]] = self.gitlab.get("/_emu/calls").json()
        return calls

    def person(self, mr: Mr, discussion_id: str, action: str) -> None:
        self.gitlab.post(
            "/_emu/threads",
            json={
                "project": mr.project,
                "iid": mr.iid,
                "discussion_id": discussion_id,
                "username": "dev",
                "action": action,
            },
        ).raise_for_status()

    def reply(self, mr: Mr, discussion_id: str, body: str) -> None:
        """A person (dev) replies in a thread, without a webhook delivery."""
        self.gitlab.post(
            "/_emu/comments",
            json={
                "project": mr.project,
                "iid": mr.iid,
                "discussion_id": discussion_id,
                "username": "dev",
                "body": body,
                "webhook": False,
            },
        ).raise_for_status()

    # ── llm-emu ──────────────────────────────────────────────────────────────

    def scenario(self, scenario: dict[str, Any]) -> None:
        self.llm.post("/_emu/scenarios", json=scenario).raise_for_status()

    def llm_faults(self, *faults: dict[str, Any]) -> None:
        self.llm.post("/_emu/faults", json=list(faults)).raise_for_status()

    def llm_in_flight(self) -> int:
        """The most requests llm-emu served at the same time."""
        found: int = self.llm.get("/_emu/requests").json()["max_in_flight"]
        return found

    def comment(self, mr: Mr, body: str) -> str:
        """A person's comment in the MR that never reaches the service (no webhook delivery — as when the
        service was down; GitLab does not resend), written now; returns its discussion id."""
        now = datetime.now(UTC).isoformat().replace("+00:00", "Z")
        found: str = self.gitlab.post(
            "/_emu/comments",
            json={
                "project": mr.project,
                "iid": mr.iid,
                "username": "dev",
                "body": body,
                "webhook": False,
                "created_at": now,
            },
        ).json()["discussion_id"]
        return found

    def bot_replies(self, mr: Mr, discussion_id: str) -> list[dict[str, Any]]:
        """The bot's answers to the comments of a discussion, wherever they are: since 2026-12-20 an answer
        to a comment outside the bot's own threads is a note of its own, found by its reply marker."""
        discussions = self.inspect(mr)["discussions"]
        asked = {n["id"] for d in discussions if d["id"] == discussion_id for n in d["notes"]}
        return [
            n
            for d in discussions
            for n in d["notes"]
            if n["author"]["username"] == "ai-review-bot"
            and any(f"<!-- ai-review:reply {i} -->" in n["body"] for i in asked)
        ]

    def wait_reply(self, mr: Mr, discussion_id: str, timeout_s: float = 120) -> dict[str, Any]:
        """Until the bot has replied in the discussion; its one reply (a second one fails the test)."""
        deadline = time.monotonic() + timeout_s
        while not (replies := self.bot_replies(mr, discussion_id)):
            if time.monotonic() > deadline:
                raise AssertionError(f"no reply in {discussion_id}\n{self.service_logs()[-3000:]}")
            time.sleep(0.5)
        time.sleep(1)  # a second reply would come right after
        replies = self.bot_replies(mr, discussion_id)
        assert len(replies) == 1, replies
        return replies[0]

    def llm_requests(self) -> list[dict[str, Any]]:
        found: list[dict[str, Any]] = self.llm.get("/_emu/requests").json()["requests"]
        return found

    # ── the CI job ───────────────────────────────────────────────────────────

    def defaults(self, adapter: str = "openai_compatible", **changes: Any) -> tuple[str, dict[str, str]]:
        """A defaults.yaml for this installation (in the shared volume) and the environment it needs."""
        settings, environment, model = ADAPTERS[adapter]
        data = defaults_data()
        # a deep copy: a change below must not alter ADAPTERS for the tests that follow
        data["model"] = {
            **copy.deepcopy(settings),
            "model": model,
            "verifier_model": model,
            "max_concurrency_per_review": 4,
        }
        data["network"]["allowed_hosts"] = ["llm-emu"]
        for path, value in changes.items():
            node = data
            keys = path.split("__")
            for key in keys[:-1]:
                node = node[key]
            node[keys[-1]] = value
        target = REPOS / "config" / f"defaults-{uuid.uuid4().hex[:8]}.yaml"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(yaml.safe_dump(data, sort_keys=False).encode())
        return str(target), environment

    def local_defaults(self, **changes: Any) -> tuple[str, dict[str, str]]:
        """A Tier 3 defaults.yaml (design §9.1) in the shared volume, and the environment it needs: the
        signing key, and plain HTTP, which only tests may use (design §5.9, step 7)."""
        data = local_defaults_data()
        for path, value in changes.items():
            node = data
            keys = path.split("__")
            for key in keys[:-1]:
                node = node[key]
            node[keys[-1]] = value
        target = REPOS / "config" / f"local-defaults-{uuid.uuid4().hex[:8]}.yaml"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(yaml.safe_dump(data, sort_keys=False).encode())
        return str(target), {"AI_REVIEW_SIGNING_KEY": SIGNING_KEY, "AI_REVIEW_ALLOW_PLAIN_HTTP": "1"}

    def oauth_token(
        self,
        username: str = "dev",
        *,
        client_id: str = TEST_CLIENT_ID,
        scopes: tuple[str, ...] = ("read_user",),
    ) -> str:
        """A person signed in through their agent's app: gitlab-emu issues an OAuth token (design §5.9)."""
        answer = self.gitlab.post(
            "/_emu/oauth-tokens",
            json={"username": username, "application_uid": client_id, "scopes": list(scopes)},
        )
        answer.raise_for_status()
        token: str = answer.json()["token"]
        return token

    def report(self, content: Any) -> str:
        target = REPOS / "reports" / f"report-{uuid.uuid4().hex[:8]}.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(json.dumps(content).encode())
        return str(target)

    def run(
        self,
        mr: Mr,
        *args: str,
        adapter: str = "openai_compatible",
        env: dict[str, str] | None = None,
        timeout: float = 300,
    ) -> Job:
        """``ai-review run`` as the MR pipeline's CI job: the product image on the environment's network. Its
        settings are CI/CD variables (``TIER_1``); ``env`` adds or replaces variables."""
        head = self.inspect(mr)["mr"]["sha"]
        model = {
            "AI_REVIEW_MODEL_ADAPTER": ADAPTERS[adapter][0]["adapter"],
            "AI_REVIEW_MODEL": ADAPTERS[adapter][2],
            **TIER_1[adapter],
        }
        variables = {
            "GITLAB_URL": GITLAB,
            "GITLAB_API_TOKEN": BOT_TOKEN,
            "CI_MERGE_REQUEST_PROJECT_ID": str(mr.project_id),
            "CI_MERGE_REQUEST_SOURCE_PROJECT_ID": str(mr.project_id),
            "CI_MERGE_REQUEST_IID": str(mr.iid),
            "CI_COMMIT_SHA": head,
            "CI_JOB_ID": "4242",
            **model,
            **(env or {}),
        }
        command = [
            "docker",
            "run",
            "--rm",
            *SANDBOX,
            "--network",
            self.network,
            "-v",
            f"{self.volume}:/repos:ro",
        ]
        for key, value in variables.items():
            command += ["-e", f"{key}={value}"]
        command += [self.image, "ai-review", "run", *args]
        done = subprocess.run(command, capture_output=True, text=True, timeout=timeout)
        return Job(done.returncode, done.stdout, done.stderr)

    # ── Tier 2: the service (design §5) ──────────────────────────────────────

    def start_service(
        self,
        defaults: tuple[str, dict[str, str]] | None = None,
        env: dict[str, str] | None = None,
        *,
        secrets_in_environment: bool = True,
        wait: bool = True,
        sandbox: list[str] | None = None,
        database: Path | None = None,
    ) -> None:
        """``ai-review serve`` as a container on the environment's network, with a fresh database — or a
        copy of ``database`` (a file under ``REPOS``), prepared before the service starts (test plan §4).
        Without ``secrets_in_environment`` the bot token and webhook secret must come from the secret
        provider its defaults.yaml names (plan step 16 part B)."""
        self.stop_service()
        path, model_env = defaults or self.defaults()
        secrets = {"GITLAB_API_TOKEN": BOT_TOKEN, "GITLAB_WEBHOOK_SECRET": HOOK_SECRET}
        variables = {
            "GITLAB_URL": GITLAB,
            **(secrets if secrets_in_environment else {}),
            "AI_REVIEW_DEFAULTS_FILE": path,
            "AI_REVIEW_DATA_DIR": "/data",
            **model_env,
            **(env or {}),
        }
        self.data_volume: str | None = (
            f"ai-review-functional-data-{uuid.uuid4().hex[:8]}"  # survives a killed container
        )
        if database is not None:  # the service's own user copies it into the new volume
            subprocess.run(
                ["docker", "run", "--rm", *SANDBOX, "-v", f"{self.volume}:/repos:ro",
                 "-v", f"{self.data_volume}:/data", self.image,
                 "cp", str(database), "/data/ai-review.db"],
                check=True, capture_output=True, text=True,
            )  # fmt: skip
        command = [
            "docker",
            "run",
            "-d",
            *(SANDBOX if sandbox is None else sandbox),
            "--name",
            SERVICE_NAME,
            "--network",
            self.network,
            "-v",
            f"{self.volume}:/repos:ro",
            "-v",
            f"{self.data_volume}:/data",
        ]
        for key, value in variables.items():
            command += ["-e", f"{key}={value}"]
        subprocess.run(
            [*command, self.image, "ai-review", "serve"], check=True, capture_output=True, text=True
        )
        if wait:
            self._wait_service()

    def service_exit_code(self, timeout_s: float = 60) -> int:
        """The service container's exit code once it has stopped by itself."""
        done = subprocess.run(
            ["docker", "wait", SERVICE_NAME], capture_output=True, text=True, timeout=timeout_s
        )
        return int(done.stdout.strip())

    def _wait_service(self) -> None:
        deadline = time.monotonic() + 60
        while True:
            try:
                if httpx.get(f"{SERVICE}/readyz", timeout=2).status_code == 200:
                    return
            except httpx.HTTPError:
                pass
            if time.monotonic() > deadline:
                raise RuntimeError("the service did not become ready:\n" + self.service_logs())
            time.sleep(0.3)

    def service_logs(self) -> str:
        done = subprocess.run(["docker", "logs", SERVICE_NAME], capture_output=True, text=True)
        return done.stdout + done.stderr

    def stop_service(self) -> None:
        subprocess.run(["docker", "rm", "-f", SERVICE_NAME], capture_output=True, text=True)
        volume = getattr(self, "data_volume", None)
        if volume:
            subprocess.run(["docker", "volume", "rm", "-f", volume], capture_output=True, text=True)
            self.data_volume = None

    def kill_and_restart_service(self) -> None:
        """The container killed mid-work (no drain), then started again with the same database."""
        subprocess.run(["docker", "kill", SERVICE_NAME], check=True, capture_output=True, text=True)
        subprocess.run(["docker", "start", SERVICE_NAME], check=True, capture_output=True, text=True)
        self._wait_service()

    def stop_service_gracefully(self, timeout_s: int = 30) -> str:
        """SIGTERM, as the platform sends it; returns the service's log."""
        subprocess.run(["docker", "stop", "-t", str(timeout_s), SERVICE_NAME], capture_output=True, text=True)
        return self.service_logs()

    def service_api(
        self, method: str, path: str, token: str | None = None, mr: Mr | None = None, **kwargs: Any
    ) -> httpx.Response:
        """A call to the service; with ``mr``, as that MR's CI job (its ID token), the API's only caller."""
        token = token or (self.id_token(mr) if mr is not None else None)
        headers = dict(kwargs.pop("headers", {}))
        if token is not None:
            headers.setdefault("Authorization", f"Bearer {token}")
        return httpx.request(method, f"{SERVICE}{path}", headers=headers, timeout=90, **kwargs)

    def hook(self, mr: Mr, token: str = HOOK_SECRET) -> None:
        """The project's webhook to the service — as the setup scripts' --webhook-group creates it."""
        httpx.post(
            f"{GITLAB}/api/v4/projects/{mr.project_id}/hooks",
            headers={"PRIVATE-TOKEN": OPS_TOKEN},
            json={"url": f"{SERVICE}/v1/gitlab-events", "token": token, "note_events": True},
            timeout=30,
        ).raise_for_status()

    def command(self, mr: Mr, body: str, who: str = "dev", repeat: int = 1) -> dict[str, Any]:
        """A person's comment, delivered to the project's webhooks as GitLab does."""
        found: dict[str, Any] = self.gitlab.post(
            "/_emu/comments",
            json={
                "project": mr.project,
                "iid": mr.iid,
                "username": who,
                "body": body,
                "repeat": repeat,
            },
        ).json()
        return found

    def id_token(self, mr: Mr, sha: str | None = None, project: str | None = None, **options: Any) -> str:
        token: str = self.gitlab.post(
            "/_emu/id-tokens",
            json={
                "project": project or mr.source or mr.project,
                "sha": sha or self.inspect(mr)["mr"]["sha"],
                **options,
            },
        ).json()["token"]
        return token

    def submit(
        self,
        mr: Mr,
        *args: str,
        env: dict[str, str] | None = None,
        token: str | None = None,
        timeout: float = 300,
        reports: dict[str, dict[str, Any]] | None = None,
    ) -> Job:
        """``ai-review submit --wait`` as the MR pipeline's CI job in Tier 2. The pipeline exists in GitLab,
        with the report artifacts its earlier jobs uploaded (``reports``: job → file_type → report); the
        service reads them from there (design §3.7, §5.3)."""
        head = self.inspect(mr)["mr"]["sha"]
        # one pipeline per commit: a job's Retry, or a second job, runs in the same pipeline
        commit = (mr.project, mr.iid, head)
        if reports is not None or commit not in self._pipelines:
            self._pipelines[commit] = self.pipeline(mr, head, reports or {})
        pipeline = self._pipelines[commit]
        variables = {
            "AI_REVIEW_SERVICE_URL": SERVICE,
            "AI_REVIEW_ID_TOKEN": token or self.id_token(mr, head),
            "CI_MERGE_REQUEST_PROJECT_ID": str(mr.project_id),
            "CI_MERGE_REQUEST_IID": str(mr.iid),
            "CI_COMMIT_SHA": head,
            "CI_PIPELINE_ID": str(pipeline),
            "CI_JOB_ID": "5521873",
            **(env or {}),
        }
        command = [
            "docker",
            "run",
            "--rm",
            *SANDBOX,
            "--network",
            self.network,
            "-v",
            f"{self.volume}:/repos:ro",
        ]
        for key, value in variables.items():
            command += ["-e", f"{key}={value}"]
        done = subprocess.run(
            [*command, self.image, "ai-review", "submit", "--wait", *args],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        return Job(done.returncode, done.stdout, done.stderr)

    @property
    def _pipelines(self) -> dict[tuple[str, int, str], int]:
        if not hasattr(self, "_pipeline_ids"):
            self._pipeline_ids: dict[tuple[str, int, str], int] = {}
        return self._pipeline_ids

    def pipeline(self, mr: Mr, sha: str, reports: dict[str, dict[str, Any]]) -> int:
        """A finished pipeline of the MR in gitlab-emu (in the fork for a fork MR), with its reports."""
        created: dict[str, Any] = self.gitlab.post("/_emu/pipelines", json={
            "project": mr.source or mr.project, "sha": sha, "jobs": reports, "mr_project": mr.project,
            "mr_iid": mr.iid,
        }).json()  # fmt: skip
        return int(created["id"])

    def reviews(self, mr: Mr) -> list[dict[str, Any]]:
        """The MR's reviews, newest first: their ids from the service's database, each as the API shows it."""
        query = (
            "import sqlite3; db = sqlite3.connect('/data/ai-review.db'); "
            "print(' '.join(r[0] for r in db.execute('SELECT id FROM reviews WHERE project_id = "
            f"{mr.project_id} AND mr_iid = {mr.iid} ORDER BY created_at DESC, id DESC')))"
        )
        command = ["docker", "exec", SERVICE_NAME, "python", "-c", query]
        ids = subprocess.run(command, capture_output=True, text=True, timeout=60).stdout.split()
        return [self.service_api("GET", f"/v1/reviews/{i}", mr=mr).json() for i in ids]

    def wait_reviews_done(
        self, mr: Mr, count: int = 1, timeout_s: float = 120, attempts: int = 1
    ) -> list[dict[str, Any]]:
        """Until ``count`` reviews of the MR are final (comments start reviews in the background); with
        ``attempts``, until each has had that many (a retry's new attempt starts in the background too)."""
        deadline = time.monotonic() + timeout_s
        while True:
            found = self.reviews(mr)
            if (
                len(found) >= count
                and all(r["status"] not in ("queued", "running") for r in found)
                and all(r["attempts"] >= attempts for r in found)
            ):
                return found
            if time.monotonic() > deadline:
                raise AssertionError(f"reviews not done: {found}\n{self.service_logs()[-3000:]}")
            time.sleep(0.3)
