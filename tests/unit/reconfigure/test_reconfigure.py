"""U-reconfiguration (plan step 16 part A; design §5.4, §9.1): submitting a new defaults.yaml, choosing the
revision a start uses, and rolling back one that fails — with the real store and revision files, the dry
run faked."""

from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from ai_review.adapters.config.store import ConfigFiles, digest
from ai_review.adapters.state.sqlite import SqliteStateStore
from ai_review.application.reconfigure import (
    Busy,
    NoSuchRevision,
    PreconditionFailed,
    PreconditionRequired,
    Reconfiguration,
    Unprocessable,
    etag,
    plan_start,
    start_failed,
    start_succeeded,
)
from ai_review.ports.config import ConfigProblem
from ai_review.ports.state import ConfigStatus

SEED = b"version: 1\n# seed 1\n"
NEW = b"version: 1\n# raised budget\n"


@dataclass
class Checker:
    problems: list[ConfigProblem] = field(default_factory=list)
    checked: list[bytes] = field(default_factory=list)

    async def check(self, content: bytes) -> list[ConfigProblem]:
        self.checked.append(content)
        return self.problems

    def summary(self, old: bytes, new: bytes) -> str:
        return f"{len(old)} → {len(new)} bytes"


@dataclass
class Env:
    store: SqliteStateStore
    files: ConfigFiles
    checker: Checker
    restarts: list[int]
    reconfiguration: Reconfiguration

    async def statuses(self) -> dict[int, ConfigStatus]:
        return {r.revision: r.status for r in await self.store.config_revisions()}


@pytest.fixture
async def env(tmp_path: Path) -> AsyncIterator[Env]:
    async with SqliteStateStore(tmp_path / "db") as store:
        files = ConfigFiles(tmp_path)
        await start_succeeded(store, await plan_start(store, files, SEED))  # the first start: revision 1
        checker, restarts = Checker(), list[int]()
        reconfiguration = Reconfiguration(
            store=store, files=files, checker=checker, restart=lambda: restarts.append(1)
        )
        yield Env(store, files, checker, restarts, reconfiguration)


# ── submitting ───────────────────────────────────────────────────────────────


async def test_a_valid_file_becomes_the_pending_revision_and_restarts_the_service(env: Env) -> None:
    active, content = await env.reconfiguration.active()
    assert (active.revision, content, etag(active.revision)) == (1, SEED, '"rev-1"')
    revision = await env.reconfiguration.submit(NEW, if_match='"rev-1"', submitted_by="ops")
    assert (revision.revision, revision.status, revision.submitted_by) == (2, ConfigStatus.PENDING, "ops")
    assert revision.summary == f"{len(SEED)} → {len(NEW)} bytes" and env.checker.checked == [NEW]
    assert env.files.read(2, digest(NEW)) == NEW and env.restarts == [1]
    assert (await env.reconfiguration.active())[0].revision == 1  # active only once it has started


async def test_if_match_is_required_and_must_name_the_active_revision(env: Env) -> None:
    with pytest.raises(PreconditionRequired):
        await env.reconfiguration.submit(NEW, if_match=None, submitted_by="ops")
    with pytest.raises(PreconditionFailed, match="the active revision is 1"):
        await env.reconfiguration.submit(NEW, if_match='"rev-0"', submitted_by="ops")
    assert (
        env.checker.checked == [] and env.restarts == [] and await env.statuses() == {1: ConfigStatus.ACTIVE}
    )


async def test_a_file_that_cannot_be_applied_is_refused_with_every_problem(env: Env) -> None:
    env.checker.problems = [
        ConfigProblem("budget.daily", 30, "is required"),
        ConfigProblem("secrets", None, "x"),
    ]
    with pytest.raises(Unprocessable) as caught:
        await env.reconfiguration.submit(NEW, if_match='"rev-1"', submitted_by="ops")
    assert [str(p) for p in caught.value.problems] == ["line 30: 'budget.daily' is required", "'secrets' x"]
    assert env.restarts == [] and await env.statuses() == {1: ConfigStatus.ACTIVE}


async def test_one_change_at_a_time(env: Env) -> None:
    await env.reconfiguration.submit(NEW, if_match='"rev-1"', submitted_by="ops")
    with pytest.raises(Busy, match="still being applied"):
        await env.reconfiguration.submit(NEW + b"#2\n", if_match='"rev-1"', submitted_by="ops")


async def test_the_history_newest_first_and_one_revision(env: Env) -> None:
    await env.reconfiguration.submit(NEW, if_match='"rev-1"', submitted_by="ops")
    assert [r.revision for r in await env.reconfiguration.revisions()] == [2, 1]
    assert (await env.reconfiguration.revision(1)).submitted_by == "seed"
    with pytest.raises(NoSuchRevision):
        await env.reconfiguration.revision(9)


# ── which revision a start uses ──────────────────────────────────────────────


async def test_a_start_takes_the_pending_revision_and_activates_it(env: Env) -> None:
    await env.reconfiguration.submit(NEW, if_match='"rev-1"', submitted_by="ops")
    plan = await plan_start(env.store, env.files, SEED)
    assert (plan.revision, plan.content, plan.pending) == (2, NEW, True)
    await start_succeeded(env.store, plan)
    assert await env.statuses() == {1: ConfigStatus.SUPERSEDED, 2: ConfigStatus.ACTIVE}
    again = await plan_start(env.store, env.files, SEED)  # the next restart: nothing new
    assert (again.revision, again.pending) == (2, False)


async def test_a_changed_seed_becomes_a_new_revision_even_over_an_api_change(env: Env) -> None:
    await env.reconfiguration.submit(NEW, if_match='"rev-1"', submitted_by="ops")
    seed_2 = b"version: 1\n# seed 2\n"
    plan = await plan_start(env.store, env.files, seed_2)
    assert (plan.revision, plan.content, plan.pending) == (3, seed_2, True)
    revisions = {r.revision: r for r in await env.store.config_revisions()}
    assert revisions[2].status is ConfigStatus.REJECTED
    assert revisions[2].error == {"detail": "replaced by a changed seed file before it was applied"}
    assert revisions[3].submitted_by == "seed"


async def test_a_pending_revision_whose_file_is_gone_is_rejected_and_the_active_one_used(env: Env) -> None:
    await env.reconfiguration.submit(NEW, if_match='"rev-1"', submitted_by="ops")
    env.files.path(2).unlink()
    plan = await plan_start(env.store, env.files, SEED)
    assert (plan.revision, plan.pending) == (1, False)
    assert (await env.statuses())[2] is ConfigStatus.REJECTED


# ── a revision that fails at start ───────────────────────────────────────────


async def test_a_pending_revision_that_fails_at_start_is_rejected_and_the_previous_one_restored(
    env: Env,
) -> None:
    await env.reconfiguration.submit(NEW, if_match='"rev-1"', submitted_by="ops")
    plan = await plan_start(env.store, env.files, SEED)
    fallback = await start_failed(env.store, env.files, plan, ["secrets (vault): https://v is unreachable"])
    assert fallback is not None and (fallback.revision, fallback.content, fallback.pending) == (
        1,
        SEED,
        False,
    )
    rejected = await env.reconfiguration.revision(2)
    assert rejected.status is ConfigStatus.REJECTED
    assert rejected.error == {"detail": "secrets (vault): https://v is unreachable"}
    assert (await env.reconfiguration.active())[0].revision == 1


async def test_when_the_active_revision_itself_fails_there_is_no_fallback(env: Env) -> None:
    plan = await plan_start(env.store, env.files, SEED)
    assert await start_failed(env.store, env.files, plan, ["GITLAB_URL is not set"]) is None
    assert await env.statuses() == {1: ConfigStatus.ACTIVE}  # unchanged: the operator fixes the environment


async def test_the_very_first_seed_failing_leaves_nothing_to_start_with(tmp_path: Path) -> None:
    async with SqliteStateStore(tmp_path / "db") as store:
        files = ConfigFiles(tmp_path)
        plan = await plan_start(store, files, SEED)
        assert (plan.revision, plan.pending) == (1, True)
        assert await start_failed(store, files, plan, ["invalid"]) is None
        again = await plan_start(store, files, SEED)  # the next start tries the seed again
        assert (again.revision, again.pending) == (2, True)
