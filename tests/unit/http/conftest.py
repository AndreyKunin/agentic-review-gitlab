"""The Tier 2 REST API in process (plan step 14): the real service, SQLite store and gitlab-emu; ID tokens
minted by gitlab-emu's OIDC issuer; the supervisor's part acted out through the store."""

import re
import shutil
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml

from ai_review.adapters.config.candidate import ConfigCandidateChecker
from ai_review.adapters.config.layering import GitLabMrSettings
from ai_review.adapters.config.schema import validate_defaults
from ai_review.adapters.config.store import ConfigFiles
from ai_review.adapters.state.sqlite import SqliteStateStore
from ai_review.adapters.state.summary_note import SummaryNoteStore
from ai_review.application.reconfigure import Reconfiguration, plan_start, start_succeeded
from ai_review.application.retention import RetentionPolicy
from ai_review.application.service import ReviewService
from ai_review.domain.findings import FindingState, Severity
from ai_review.domain.fingerprints import FindingId, fingerprint
from ai_review.domain.review_state import GateOutcome, GateState, ReviewState, TrackedFinding
from ai_review.domain.secrets import SecretValue
from ai_review.http.app import ServiceApp, create_app
from ai_review.http.auth import AdminVerifier, Authenticator, IdTokenVerifier
from ai_review.http.report import ReportSources
from ai_review.ports.gitlab import MrRef
from ai_review.ports.state import (
    AttemptOutcome,
    GateResult,
    ReviewOutcome,
)
from tests.emulators.gitlab_emu.model import DEVELOPER, MergeRequest
from tests.emulators.gitlab_emu.webhooks import note_payload
from tests.support.fakes import FakeClock
from tests.support.gitlab_world import BASE, TOKENS, World, client_for
from tests.unit.config.helpers import complete_defaults, defaults_data

WEBHOOK_SECRET = "hook-secret-1234"
ADMIN = "maintainer"  # in AI_REVIEW_ADMINS
SERVICE = "http://ai-review"


# the service's own environment, for the dry run of a new defaults.yaml (its secrets and model variables)
CONFIG_ENVIRON = {
    "GITLAB_URL": BASE,
    "GITLAB_API_TOKEN": "bot",
    "GITLAB_WEBHOOK_SECRET": "hook",
    "ANTHROPIC_API_KEY": "key",
    "AI_REVIEW_ADMINS": "ops",
}


def blocker() -> tuple[FindingId, TrackedFinding]:
    evidence = "    return conn.execute(sql + user_id)"
    finding = TrackedFinding(
        severity=Severity.CRITICAL, state=FindingState.OPEN, file="services/pipeline/db.py", line=2,
        title="SQL built by concatenation", key="security", evidence=evidence, has_thread=False,
        state_changed_sha=None,
    )  # fmt: skip
    return fingerprint(finding.file, finding.key, evidence), finding


@dataclass
class Api:
    world: World
    store: SqliteStateStore
    service: ReviewService
    app: ServiceApp
    client: httpx.AsyncClient
    notified: list[int] = field(default_factory=list)
    ready: list[bool] = field(default_factory=lambda: [True])
    restarts: list[int] = field(default_factory=list)  # restarts asked for by a new configuration
    report: ReportSources | None = None  # what GET /v1/report reads besides the database; tests may swap it
    draining: list[bool] = field(default_factory=lambda: [False])  # the service drains: long polls end

    @property
    def mr(self) -> MrRef:
        return self.world.ref

    @property
    def head(self) -> str:
        return self.world.emu.state.shas(self.world.mr)[2]

    def token(self, *, project_id: int | None = None, sha: str | None = None, **options: Any) -> str:
        project = next(
            p
            for p in self.world.emu.state.projects.values()
            if p.id == (project_id or self.world.monorepo.id)
        )
        options.setdefault("audience", "ai-review")
        return self.world.emu.issuer.mint(
            project_id=project.id, project_path=project.path, sha=sha or self.head, **options
        )

    def ci(self, **options: Any) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.token(**options)}"}

    def admin(self, who: str = ADMIN) -> dict[str, str]:
        return {"Authorization": f"Bearer {TOKENS[who]}"}

    async def gate_check(
        self,
        *,
        head: str | None = None,
        job: int = 1,
        headers: dict[str, str] | None = None,
        mr: MrRef | None = None,
        **body: Any,
    ) -> httpx.Response:
        mr = mr or self.mr
        payload = {"head_sha": head or self.head, "pipeline_id": 100 + job, "job_id": job, **body}
        return await self.client.post(
            f"/v1/projects/{mr.project_id}/merge-requests/{mr.mr_iid}/gate-checks",
            json=payload,
            headers=headers if headers is not None else self.ci(),
        )

    async def finish_running(
        self, outcome: GateOutcome, state: GateState | None, verdict: str = "blocked"
    ) -> str:
        """The supervisor's part: start the queued review, publish its summary note — which records the gate
        (design §4.5) — and finish the attempt with the gate checks' outcome."""
        attempt = await self.store.start_next_attempt(5, "2026-11-29", None)
        assert attempt is not None
        if state is not None and state is not GateState.NONE:
            head = attempt.review.head_sha
            # a blocked gate always has an open blocking finding (gate.decide): one shown in the summary only
            findings = dict([blocker()]) if state is GateState.BLOCKED else {}
            noted = ReviewState(gate=state, gate_sha=head, last_reviewed_sha=head, findings=findings)
            await self.service.mr_state.save(attempt.review.mr, f"verdict {verdict}", noted)
        await self.store.finish_attempt(
            attempt.review.id,
            ReviewOutcome(
                attempt=AttemptOutcome.SUCCEEDED,
                verdict=verdict,
                result={"message": f"verdict {verdict}"},
                gate=GateResult(outcome=outcome),
            ),
        )
        return attempt.review.id

    def new_mr(
        self, *, labels: list[str] | None = None, draft: bool = False, fork: bool = False
    ) -> MergeRequest:
        state = self.world.emu.state
        dev = next(u for u in state.users.values() if u.username == "dev")
        source = None
        if fork:
            repo = Path(
                shutil.copytree(self.world.monorepo.repo, self.world.monorepo.repo.parent / "fork.git")
            )
            source = state.add_project("dev/sample-monorepo", repo, forked_from=self.world.monorepo.id)
            source.members[dev.id] = DEVELOPER
        return state.add_merge_request(
            self.world.monorepo,
            source_branch="planted",
            target_branch="main",
            author=dev,
            labels=labels or [],
            draft=draft,
            source_project=source,
        )

    async def comment(
        self,
        body: str,
        *,
        who: str = "dev",
        uuid: str = "00000000-0000-0000-0000-000000000001",
        token: str = WEBHOOK_SECRET,
        mr: MergeRequest | None = None,
    ) -> httpx.Response:
        state = self.world.emu.state
        target = mr or self.world.mr
        author = next(u for u in state.users.values() if u.username == who)
        discussion, note = state.add_note(target, body, author, individual=True)
        payload = note_payload(state, self.world.monorepo, target, discussion, note, author)
        return await self.deliver(payload, uuid=uuid, token=token)

    async def deliver(
        self,
        payload: dict[str, Any],
        *,
        uuid: str = "00000000-0000-0000-0000-000000000001",
        token: str = WEBHOOK_SECRET,
    ) -> httpx.Response:
        """GitLab delivers a Note Hook; the background handling is awaited."""
        headers = {"X-Gitlab-Event": "Note Hook", "X-Gitlab-Event-UUID": uuid, "X-Gitlab-Token": token}
        response = await self.client.post("/v1/gitlab-events", json=payload, headers=headers)
        await self.app.background.wait()
        return response

    def replies(self, mr: MergeRequest | None = None) -> list[str]:
        """The bot's notes as people see them (without the hidden reply marker)."""
        return [re.sub(r"\n\n<!-- ai-review:reply \d+ -->$", "", body) for body in self.raw_replies(mr)]

    def raw_replies(self, mr: MergeRequest | None = None) -> list[str]:
        target = mr or self.world.mr
        return [n.body for d in target.discussions for n in d.notes if n.author.username == "ai-review-bot"]


@pytest.fixture
async def api(world: World, http: httpx.AsyncClient, tmp_path: Path) -> AsyncIterator[Api]:
    gitlab = client_for(http)
    async with SqliteStateStore(tmp_path / "ai-review.db") as store:
        files = ConfigFiles(tmp_path)
        seed = yaml.safe_dump(defaults_data(), sort_keys=False).encode()
        await start_succeeded(store, await plan_start(store, files, seed))  # revision 1, as serve starts
        restarts: list[int] = []
        notified: list[int] = []
        settings = GitLabMrSettings(
            validate_defaults(complete_defaults()),
            gitlab,
            project_file_name="ai-review-rules.yaml",
            config_revision=1,
        )
        service = ReviewService(
            store=store,
            gitlab=gitlab,
            mr_state=SummaryNoteStore(gitlab),
            settings=settings,
            notify=lambda: notified.append(1),
        )
        auth = Authenticator(
            ci=IdTokenVerifier(gitlab_url=BASE, audience="ai-review", http=http),
            admin=AdminVerifier(gitlab=gitlab, admins=frozenset({ADMIN})),
            webhook_secret=SecretValue(WEBHOOK_SECRET),
        )
        ready = [True]
        reconfiguration = Reconfiguration(
            store=store,
            files=files,
            checker=ConfigCandidateChecker(CONFIG_ENVIRON, http=http, clock=FakeClock()),
            restart=lambda: restarts.append(1),
        )
        report = ReportSources(
            gitlab=gitlab,
            mr_state=SummaryNoteStore(gitlab),
            policy=RetentionPolicy(review_details_days=90, review_records_days=400, backups_kept=7),
            today=lambda: date(2026, 11, 15),
        )
        draining = [False]
        app = create_app(
            service=service, store=store, auth=auth, ready=lambda: ready[0], reconfiguration=reconfiguration,
            report=report, draining=lambda: draining[0],
        )  # fmt: skip
        # as a server does: an unexpected error is answered (500), not raised into the client
        transport = httpx.ASGITransport(app=app.app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url=SERVICE) as client:
            yield Api(world, store, service, app, client, notified, ready, restarts, report, draining)
        assert await store.integrity_check() == []
