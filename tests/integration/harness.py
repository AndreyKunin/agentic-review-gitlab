"""The integration harness (test plan §5): real GitLab, real pipelines on the cluster's runner, the installed
service; only the model is emulated.

Tests act as people do — through GitLab's API, with the dev user's token (a branch, an MR, a comment) — and
observe through GitLab (pipelines, jobs, threads, notes) and llm-emu's control API (what the "model" got).
Runs in a container of the dev image on the cluster's network (``run.sh``), with the run's state from
``provision.py``.
"""

import json
import os
import subprocess
import tempfile
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx
import yaml

from ai_review.cli import ci_template_text
from tests.fixtures.samples import build_samples
from tests.integration.provision import GitLab, Settings, _commit_files, _project, _push

FINISHED = {"success", "failed", "canceled", "skipped"}
SERVICE_PODS = "app.kubernetes.io/name=ai-review"  # the chart's selector labels
SUMMARY_MARKER = "<!-- ai-review:summary -->"


@dataclass(frozen=True)
class Mr:
    project_id: int
    iid: int
    source_branch: str
    tier: str
    source_project_id: int | None = None  # a fork's MR: where the branch, and the MR's pipelines, live


class It:
    def __init__(self) -> None:
        self.settings = Settings()
        state = self.settings.load()
        self.users = state["users"]
        self.projects: dict[str, dict[str, int]] = state["projects"]
        self.groups: dict[str, int] = state["groups"]
        self.webhook_secret: str = state["webhook_secret"]
        api = f"{self.settings.gitlab}/api/v4"
        self.dev = httpx.Client(
            base_url=api, headers={"PRIVATE-TOKEN": self.users["dev"]["token"]}, timeout=60
        )
        self.ops = httpx.Client(
            base_url=api, headers={"PRIVATE-TOKEN": self.users["ops"]["token"]}, timeout=60
        )
        server = os.environ["IT_SERVER"]
        self.llm = httpx.Client(base_url=f"http://{server}:30081", timeout=30)
        self.service = httpx.Client(base_url=self.settings.service, timeout=30)
        self.bot = self.users["bot"]["username"]

    def close(self) -> None:
        for client in (self.dev, self.ops, self.llm, self.service):
            client.close()
        if hasattr(self, "_work"):
            self._work.cleanup()

    # ── GitLab, as the dev user ──────────────────────────────────────────────

    def _ok(self, response: httpx.Response) -> Any:
        if response.status_code >= 400:
            raise AssertionError(f"{response.request.method} {response.request.url.path}: "
                                 f"{response.status_code} {response.text[:300]}")  # fmt: skip
        return response.json() if response.content else None

    def mr(
        self,
        tier: str,
        sample: str = "sample-monorepo",
        branch: str = "planted",
        labels: list[str] | None = None,
        project: int | None = None,
        files: dict[str, str] | None = None,
    ) -> Mr:
        """A new MR from a fresh copy of ``branch`` into main; its pipeline starts at once. ``project``: one
        of the scenario's own (``project()``) instead of the tier's sample; ``files``: committed to the branch
        before the MR is opened, so its first pipeline already has them."""
        project = project or self.projects[tier][sample]
        name = f"it-{branch}-{uuid.uuid4().hex[:6]}"
        self._ok(
            self.dev.post(f"/projects/{project}/repository/branches", params={"branch": name, "ref": branch})
        )
        if files:
            self.commit(Mr(project, 0, name, tier), files, "before the MR")
        body: dict[str, Any] = {"source_branch": name, "target_branch": "main", "title": f"{branch} ({name})"}
        if labels:
            body["labels"] = ",".join(labels)
        created = self._ok(self.dev.post(f"/projects/{project}/merge_requests", json=body))
        return Mr(project, int(created["iid"]), name, tier)

    def fork_mr(self, sample: str = "sample-monorepo", branch: str = "planted") -> Mr:
        """The dev user forks the Tier 2 sample into ``tier2/forks`` and opens an MR from the fork's copy of
        ``branch`` into the original's main; the fork's pipeline starts at once."""
        original = self.projects["tier2"][sample]
        path = f"{sample}-{uuid.uuid4().hex[:6]}"
        fork = self._ok(
            self.dev.post(
                f"/projects/{original}/fork",
                json={"namespace_path": f"{self.settings.group}/tier2/forks", "path": path, "name": path},
            )
        )
        self.until(
            lambda: (
                self._ok(self.dev.get(f"/projects/{fork['id']}"))["import_status"] in ("finished", "none")
            ),
            300,
            f"the fork {path} was never ready",
        )
        original_project = self._ok(self.dev.get(f"/projects/{original}"))
        self._ok(  # the pipeline file lives in the platform project, as in the original
            self.dev.put(
                f"/projects/{fork['id']}", json={"ci_config_path": original_project["ci_config_path"]}
            )
        )
        name = f"it-fork-{uuid.uuid4().hex[:6]}"
        self._ok(
            self.dev.post(
                f"/projects/{fork['id']}/repository/branches", params={"branch": name, "ref": branch}
            )
        )
        created = self._ok(
            self.dev.post(
                f"/projects/{fork['id']}/merge_requests",
                json={
                    "source_branch": name,
                    "target_branch": "main",
                    "target_project_id": original,
                    "title": f"{branch} from a fork ({name})",
                },
            )
        )
        return Mr(original, int(created["iid"]), name, "tier2", source_project_id=int(fork["id"]))

    # ── projects of a scenario's own (as the ops user, a Maintainer) ─────────

    def review_jobs(self, **changes: Any) -> dict[str, Any]:
        """The AI review jobs as `ai-review ci-template` prints them, with the cluster's image. ``changes``
        are what a project may change in its copy (stage, timeout, tags), or needs, on the shared job."""
        jobs: dict[str, Any] = yaml.safe_load(ci_template_text(self.settings.image))
        jobs[".ai-review"].update(changes)
        return jobs

    def project(
        self,
        tier: str,
        pipeline: dict[str, Any],
        sample: str = "sample-monorepo",
        variables: dict[str, str] | None = None,
    ) -> int:
        """A new project in the tier's group: a copy of the sample (its branches and SHAs), its pipeline
        ``pipeline`` read from the platform project (``ci_config_path``, as the samples'), and project-level
        CI/CD variables, which win over the group's."""
        gl = GitLab(self.settings.gitlab, self.users["ops"]["token"])
        try:
            name = f"{sample}-{uuid.uuid4().hex[:6]}"
            group = self.settings.group
            pipelines = self._ok(self.ops.get(f"/projects/{quote(f'{group}/platform/pipelines', safe='')}"))
            ci_file = f"custom/{name}.yml"
            _commit_files(
                gl, pipelines["id"], {ci_file: json.dumps(pipeline, indent=1)}, f"pipeline of {name}"
            )
            made = _project(
                gl,
                self.groups[tier],
                f"{group}/{tier}/{name}",
                ci_config_path=f"{ci_file}@{group}/platform/pipelines",
            )
            _push(self.settings, self.users["ops"]["token"], self._bare(sample), f"{group}/{tier}/{name}")
        finally:
            gl.http.close()
        for key, value in (variables or {}).items():
            self._ok(self.ops.post(f"/projects/{made['id']}/variables", json={"key": key, "value": value}))
        return int(made["id"])

    def _bare(self, sample: str) -> Any:
        if not hasattr(self, "_samples"):
            self._work = tempfile.TemporaryDirectory()
            self._samples = build_samples(Path(self._work.name))
        return self._samples[sample]

    def cancel(self, pipeline: dict[str, Any]) -> None:
        self._ok(self.ops.post(f"/projects/{pipeline['project_id']}/pipelines/{pipeline['id']}/cancel"))

    def _exists(self, mr: Mr, path: str) -> bool:
        response = self.dev.head(
            f"/projects/{mr.project_id}/repository/files/{quote(path, safe='')}",
            params={"ref": mr.source_branch},
        )
        return response.status_code == 200

    def commit(self, mr: Mr, files: Mapping[str, str | None], message: str = "change") -> str:
        """A commit on the MR's branch (a push: the MR's next pipeline starts); its SHA."""
        actions: list[dict[str, Any]] = []
        for path, content in files.items():
            if content is None:  # removed
                actions.append({"action": "delete", "file_path": path})
            else:
                action = "update" if self._exists(mr, path) else "create"
                actions.append({"action": action, "file_path": path, "content": content})
        done = self._ok(
            self.dev.post(
                f"/projects/{mr.project_id}/repository/commits",
                json={"branch": mr.source_branch, "commit_message": message, "actions": actions},
            )
        )
        return str(done["id"])

    def pipelines(self, mr: Mr) -> list[dict[str, Any]]:
        found: list[dict[str, Any]] = self._ok(
            self.dev.get(f"/projects/{mr.project_id}/merge_requests/{mr.iid}/pipelines")
        )
        return found

    def wait_pipeline(self, mr: Mr, sha: str | None = None, timeout_s: float = 900) -> dict[str, Any]:
        """Until the MR's newest pipeline (for ``sha``, if given) has finished; that pipeline."""
        deadline = time.monotonic() + timeout_s
        while True:
            found = [p for p in self.pipelines(mr) if sha is None or p["sha"] == sha]
            if found and found[0]["status"] in FINISHED | {"manual"}:
                return found[0]
            if time.monotonic() > deadline:
                raise AssertionError(f"no finished pipeline for !{mr.iid}: {found[:1]}")
            time.sleep(3)

    def jobs(self, mr: Mr, pipeline: dict[str, Any]) -> dict[str, dict[str, Any]]:
        # a fork's MR pipeline runs in the fork: the pipeline says in which project
        found = self._ok(self.dev.get(f"/projects/{pipeline['project_id']}/pipelines/{pipeline['id']}/jobs"))
        return {job["name"]: job for job in found}

    def play(self, mr: Mr, job: dict[str, Any], timeout_s: float = 900) -> dict[str, Any]:
        """Start a manual job as the dev user; the job once it has finished."""
        path = f"/projects/{job['pipeline']['project_id']}/jobs/{job['id']}"
        self._ok(self.dev.post(f"{path}/play"))

        def finished() -> dict[str, Any] | None:
            now: dict[str, Any] = self._ok(self.dev.get(path))
            return now if now["status"] in FINISHED else None

        done: dict[str, Any] = self.until(
            finished, timeout_s, f"job {job['name']} of !{mr.iid} never finished"
        )
        return done

    def comment(self, mr: Mr, body: str) -> dict[str, Any]:
        """A new discussion on the MR by the dev user (GitLab sends the note webhook); the discussion."""
        created: dict[str, Any] = self._ok(
            self.dev.post(
                f"/projects/{mr.project_id}/merge_requests/{mr.iid}/discussions", json={"body": body}
            )
        )
        return created

    def bot_replies(self, mr: Mr, discussion_id: str) -> list[dict[str, Any]]:
        found = self._ok(
            self.dev.get(f"/projects/{mr.project_id}/merge_requests/{mr.iid}/discussions/{discussion_id}")
        )
        return [n for n in found["notes"] if n["author"]["username"] == self.bot]

    @staticmethod
    def until(check: Callable[[], Any], timeout_s: float, failure: str) -> Any:
        """Poll ``check`` every 3 s until it returns something truthy; that value."""
        deadline = time.monotonic() + timeout_s
        while not (found := check()):
            if time.monotonic() > deadline:
                raise AssertionError(failure)
            time.sleep(3)
        return found

    def job_log(self, mr: Mr, job: dict[str, Any]) -> str:
        response = self.dev.get(f"/projects/{job['pipeline']['project_id']}/jobs/{job['id']}/trace")
        return response.text

    def discussions(self, mr: Mr) -> list[dict[str, Any]]:
        found: list[dict[str, Any]] = []
        page = "1"
        while page:
            response = self.dev.get(
                f"/projects/{mr.project_id}/merge_requests/{mr.iid}/discussions",
                params={"per_page": 100, "page": page},
            )
            found += self._ok(response)
            page = response.headers.get("x-next-page", "")
        return found

    def threads(self, mr: Mr) -> list[dict[str, Any]]:
        """The bot's threads on lines of the diff."""
        return [
            d
            for d in self.discussions(mr)
            if d["notes"][0]["author"]["username"] == self.bot and d["notes"][0].get("position")
        ]

    def summary(self, mr: Mr) -> str | None:
        for d in self.discussions(mr):
            note = d["notes"][0]
            if note["author"]["username"] == self.bot and note["body"].startswith(SUMMARY_MARKER[:-4]):
                return str(note["body"])
        return None

    # ── the service (Tier 2): its reviews, read from its database in the pod ───────

    def _reviews_where(self, where: str) -> list[dict[str, Any]]:
        """Reviews as the tests look at them, newest first (the service has no list of its own)."""
        query = (
            "import json, sqlite3\n"
            "db = sqlite3.connect('/data/ai-review.db')\n"
            "db.row_factory = sqlite3.Row\n"
            'rows = db.execute("SELECT r.*, COALESCE((SELECT SUM(u.input_tokens) FROM llm_usage u '
            "WHERE u.job_kind = 'review' AND u.job_id = r.id), 0) AS used FROM reviews r "
            f'WHERE {where} ORDER BY r.created_at DESC").fetchall()\n'
            "print(json.dumps([dict(r) for r in rows]))\n"
        )
        out = self.kubectl("-n", "ai-review", "exec", "deploy/ai-review", "--", "python", "-c", query)
        rows = json.loads(out)
        return [
            {"id": r["id"], "merge_request_iid": r["mr_iid"], "status": r["status"], "kind": r["kind"],
             "attempts": r["attempt_count"], "usage": {"input_tokens": r["used"]},
             "failure": json.loads(r["failure_json"]) if r["failure_json"] else None}
            for r in rows
        ]  # fmt: skip

    def reviews(self, mr: Mr) -> list[dict[str, Any]]:
        return self._reviews_where(f"r.project_id = {int(mr.project_id)} AND r.mr_iid = {int(mr.iid)}")

    def running_reviews(self) -> list[dict[str, Any]]:
        return self._reviews_where("r.status = 'running'")

    def state_block(self, mr: Mr) -> dict[str, Any]:
        """The state the summary note carries (``<!-- ai-review:state {...} -->``)."""
        summary = self.summary(mr) or ""
        marker = "<!-- ai-review:state "
        start = summary.index(marker) + len(marker)
        found: dict[str, Any] = json.loads(summary[start : summary.index(" -->", start)])
        return found

    def service_log_errors(self, since: str) -> list[str]:
        """The service's log lines at level ERROR or above since ``since`` (e.g. ``20m``)."""
        out = self.kubectl("-n", "ai-review", "logs", "deploy/ai-review", f"--since={since}")
        return [
            line for line in out.splitlines() if '"level": "ERROR"' in line or '"level": "CRITICAL"' in line
        ]

    def new_pipeline(self, mr: Mr) -> dict[str, Any]:
        """A new MR pipeline for the MR's head, as the dev user (*Run pipeline* on the MR)."""
        found: dict[str, Any] = self._ok(
            self.dev.post(f"/projects/{mr.project_id}/merge_requests/{mr.iid}/pipelines")
        )
        return found

    # ── llm-emu ──────────────────────────────────────────────────────────────

    def scenario(self, scenario: dict[str, Any]) -> None:
        self.llm.post("/_emu/scenarios", json=scenario).raise_for_status()

    def llm_faults(self, *faults: dict[str, Any]) -> None:
        self.llm.post("/_emu/faults", json=list(faults)).raise_for_status()

    def llm_reset(self) -> None:
        """No faults, no scenario, no request log."""
        self.llm.post("/_emu/reset").raise_for_status()

    # ── the cluster ──────────────────────────────────────────────────────────

    def kubectl(self, *args: str, stdin: str | None = None, check: bool = True) -> str:
        """``kubectl`` inside the k3s node (the test container has the Docker socket); with ``check=False``
        an exit code other than 0 is no failure, and the output is empty then."""
        done = subprocess.run(
            ["docker", "exec", "-i", os.environ["IT_SERVER"], "kubectl", *args],
            input=stdin,
            capture_output=True,
            text=True,
            timeout=300,
        )
        if check:
            assert done.returncode == 0, done.stderr
        return done.stdout if done.returncode == 0 else ""

    def kubectl_run(self, *args: str, stdin: str | None = None) -> subprocess.CompletedProcess[str]:
        """``kubectl`` whose failure is the point (admission, policies): the whole result."""
        return subprocess.run(
            ["docker", "exec", "-i", os.environ["IT_SERVER"], "kubectl", *args],
            input=stdin,
            capture_output=True,
            text=True,
            timeout=300,
        )

    def service_pods(self) -> list[dict[str, Any]]:
        out = self.kubectl("-n", "ai-review", "get", "pods", "-l", SERVICE_PODS, "-o", "json")
        found: list[dict[str, Any]] = json.loads(out)["items"]
        return found

    def service_data(self) -> bytes:
        """The service's files under ``/data`` (its database), read inside its pod and returned whole — to be
        searched here, never printed."""
        read = (
            "import glob, os, sys\n"
            "for f in sorted(glob.glob('/data/**', recursive=True)):\n"
            "    if os.path.isfile(f):\n"
            "        sys.stdout.buffer.write(open(f, 'rb').read())\n"
        )
        done = subprocess.run(
            ["docker", "exec", os.environ["IT_SERVER"], "kubectl", "-n", "ai-review", "exec",
             "deploy/ai-review", "--", "python", "-c", read],
            capture_output=True,
            timeout=300,
        )  # fmt: skip
        assert done.returncode == 0, done.stderr[-500:]
        return done.stdout

    def wait_for_step(self, step: str, timeout_s: float = 300) -> None:
        """Until llm-emu has received a request of the review step ``step``: a review is in the middle."""
        self.until(
            lambda: any(f"Review step: {step}" in json.dumps(r) for r in self.llm_requests()),
            timeout_s,
            f"no review reached step {step}",
        )

    def service_egress(self) -> list[dict[str, Any]]:
        policy = json.loads(
            self.kubectl("-n", "ai-review", "get", "networkpolicy", "ai-review", "-o", "json")
        )
        found: list[dict[str, Any]] = policy["spec"]["egress"]
        return found

    def patch_service_egress(self, egress: list[dict[str, Any]]) -> None:
        patch = json.dumps({"spec": {"egress": egress}})
        self.kubectl("-n", "ai-review", "patch", "networkpolicy", "ai-review", "--type=merge", "-p", patch)

    def service_reaches(self, host: str, port: int) -> bool:
        """Whether the service's pod can open a new connection to ``host:port`` now."""
        probe = f"import socket; socket.create_connection(({host!r}, {port}), 3); print('open')"
        found = self.kubectl(
            "-n", "ai-review", "exec", "deploy/ai-review", "--", "python", "-c", probe, check=False
        )
        return "open" in found

    def service_reaches_gitlab(self) -> bool:
        """Whether the service's pod can open a new connection to GitLab now."""
        probe = f"import socket; socket.create_connection(({self.settings.host!r}, 80), 3); print('open')"
        found = self.kubectl(
            "-n", "ai-review", "exec", "deploy/ai-review", "--", "python", "-c", probe, check=False
        )
        return "open" in found

    def service_ready(self, timeout_s: float = 300) -> None:
        def ready() -> bool:
            try:
                return self.service.get("/readyz").status_code == 200
            except httpx.HTTPError:
                return False

        self.until(ready, timeout_s, "the service never became ready")

    def llm_requests(self) -> list[dict[str, Any]]:
        found: list[dict[str, Any]] = self.llm.get("/_emu/requests").json()["requests"]
        return found
