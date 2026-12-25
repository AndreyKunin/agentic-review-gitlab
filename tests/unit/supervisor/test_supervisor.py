"""U-supervisor (test plan §3; design §4.7; plan step 13): the queue, one OS process per review, limits,
crashes, drain on SIGTERM, requeue at start — with real child processes acting out each case
(tests/support/fake_review_process.py), a real SQLite store and gitlab-emu."""

import asyncio
import json
import logging
import os
import sys
from collections.abc import AsyncIterator
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest

from ai_review.adapters.state.sqlite import SqliteStateStore
from ai_review.adapters.state.summary_note import SummaryNoteStore
from ai_review.application.gate_policy import GateFacts, gate_decider
from ai_review.application.review_process import EffectiveConfig
from ai_review.application.supervisor import (
    ChildProcess,
    SubprocessLauncher,
    Supervisor,
    SupervisorSettings,
    directory_size,
    proc_memory,
)
from ai_review.domain.failures import ReviewStep
from ai_review.domain.review_state import GateDecision, GateOutcome, GateState
from ai_review.ports.gitlab import MrRef
from ai_review.ports.state import (
    GateDecider,
    NewGateCheck,
    NewReview,
    ReviewKind,
    ReviewStatus,
    StepRecord,
    StepStatus,
    TokenAmounts,
    Trigger,
)
from tests.support.gitlab_world import World, client_for
from tests.support.purity import assert_pure
from tests.unit.engine.test_m1_gate_check import configs
from tests.unit.engine.test_publish import POOL, _result
from tests.unit.supervisor.conftest import effective_config

ROOT = Path(__file__).resolve().parents[3]
DAY = "2026-11-29"


class FakeLauncher:
    """Starts tests/support/fake_review_process.py with the behaviour chosen for each review."""

    def __init__(self, engine: Path, dumps: Path) -> None:
        self.engine = engine
        self.dumps = dumps
        self.behaviour: dict[str, str] = {}
        self.pids: dict[str, int] = {}

    async def start(self, job_id: str, work_dir: Path) -> ChildProcess:
        behaviour = self.behaviour.get(job_id, "succeed")
        argv = [
            sys.executable,
            "-m",
            "tests.support.fake_review_process",
            behaviour,
            str(self.engine),
            str(self.dumps / f"{job_id}.json"),
        ]
        child = await SubprocessLauncher(argv, {"PYTHONPATH": str(ROOT)}).start(job_id, work_dir)
        self.pids[job_id] = child.pid
        return child

    def spec(self, job_id: str) -> dict[str, Any]:
        found: dict[str, Any] = json.loads((self.dumps / f"{job_id}.json").read_bytes())
        return found


@dataclass
class Deciders:
    decide: GateDecider | None = None
    asked: list[MrRef] = field(default_factory=list)
    failures: int = 0  # the next calls that fail, as when GitLab cannot be reached

    async def decider_for(self, mr: MrRef) -> GateDecider | None:
        self.asked.append(mr)
        if self.failures:
            self.failures -= 1
            raise RuntimeError("GitLab could not be reached")
        return self.decide


@dataclass
class Env:
    world: World
    store: SqliteStateStore
    supervisor: Supervisor
    launcher: FakeLauncher
    deciders: Deciders
    memory: dict[int, int]

    def new_mr(self) -> MrRef:
        dev = next(u for u in self.world.emu.state.users.values() if u.username == "dev")
        mr = self.world.emu.state.add_merge_request(
            self.world.monorepo, source_branch="planted", target_branch="main", author=dev, labels=["backend"]
        )
        return MrRef(project_id=self.world.ref.project_id, mr_iid=mr.iid)

    async def queue(self, behaviour: str = "succeed", mr: MrRef | None = None, **changes: Any) -> str:
        snapshot = await client_for_world(self.world).get_merge_request(mr or self.world.ref)
        review = await self.store.create_review(
            replace(new_review(snapshot.ref, snapshot.head_sha), **changes)
        )
        self.launcher.behaviour[review.id] = behaviour
        return review.id


async def note_gate(env: Env) -> GateState:
    """The MR's gate as its summary note in GitLab records it (design §4.5): the only copy there is."""
    gitlab = client_for_world(env.world)
    loaded = await SummaryNoteStore(gitlab).load(env.world.ref, await gitlab.list_bot_threads(env.world.ref))
    return loaded.state.gate if loaded.state is not None else GateState.NONE


def client_for_world(world: World) -> Any:
    return client_for(
        httpx.AsyncClient(transport=httpx.ASGITransport(app=world.emu.api), base_url="http://gitlab-emu")
    )


def new_review(mr: MrRef, head: str) -> NewReview:
    return NewReview(
        mr=mr,
        project_path="grp/sample-monorepo",
        head_sha=head,
        base_sha=None,
        start_sha=None,
        range_from_sha=None,
        kind=ReviewKind.ON_DEMAND,
        trigger=Trigger.MANUAL_JOB,
        requested_by="dev",
        adapter="openai_compatible",
        model="qwen",
        config_revision=1,
        effective_config=effective_config(),
    )


@pytest.fixture
async def env(world: World, http: httpx.AsyncClient, tmp_path: Path) -> AsyncIterator[Env]:
    gitlab = client_for(http)
    snapshot = await gitlab.get_merge_request(world.ref)
    engine = tmp_path / "engine.json"
    engine.write_bytes(json.dumps(_result(snapshot, [POOL[0]], []).model_dump(mode="json")).encode())
    (tmp_path / "dumps").mkdir()
    launcher = FakeLauncher(engine, tmp_path / "dumps")
    memory: dict[int, int] = {}
    deciders = Deciders()
    async with SqliteStateStore(tmp_path / "ai-review.db") as store:
        await store.record_config("0" * 64)
        settings = SupervisorSettings(
            max_reviews=5,
            max_memory_bytes=500_000_000,
            max_workspace_bytes=1_000_000,
            work_dir=tmp_path / "work",
            grace_s=2.0,
            poll_s=0.05,
        )
        supervisor = Supervisor(
            store=store,
            gitlab=gitlab,
            mr_state=SummaryNoteStore(gitlab),
            launcher=launcher,
            settings=settings,
            deciders=deciders,
            now=lambda: datetime(2026, 11, 29, 12, tzinfo=UTC),
            memory_of=lambda pid: memory.get(pid, 100_000_000),
        )
        await supervisor.start()
        yield Env(world, store, supervisor, launcher, deciders, memory)
        await supervisor.drain(0.5)
        assert await store.integrity_check() == []


async def run_all(env: Env) -> None:
    await env.supervisor.fill()
    await env.supervisor.wait_idle()


# ── the happy path ───────────────────────────────────────────────────────────


async def test_a_review_runs_in_its_own_process_and_is_published(env: Env, tmp_path: Path) -> None:
    review_id = await env.queue()
    await run_all(env)
    review = await env.store.get_review(review_id)
    assert review is not None and review.status is ReviewStatus.SUCCEEDED and review.verdict == "commented"
    assert review.result is not None and review.result["confirmed"] == 1
    steps = {(s.step, s.part_no) for s in await env.store.load_steps(review_id)}
    assert steps == {("triage", 0), ("review", 0)}  # saved as reported
    usage = await env.store.usage_today(DAY)
    assert (usage.calls, usage.input_tokens, usage.output_tokens) == (1, 1200, 80)
    threads = await client_for_world(env.world).list_bot_threads(env.world.ref)
    assert [t.finding_id for t in threads] == [POOL[0].id]  # published by the supervisor
    (published,) = await env.store.review_findings(review_id)  # the review's own record
    assert published.discussion_id == threads[0].discussion_id
    spec = env.launcher.spec(review_id)
    assert spec["review_id"] == review_id and spec["attempt_no"] == 1 and spec["saved"] == []
    assert not (tmp_path / "work" / review_id).exists()  # its work directory is gone
    assert env.deciders.asked == [env.world.ref]  # the MR's next waiting check got its turn


async def test_a_resumed_attempt_gets_its_saved_steps(env: Env) -> None:
    review_id = await env.queue("fail")
    await run_all(env)
    await env.store.save_step(
        review_id,
        StepRecord(
            step="triage",
            part_no=0,
            attempt_no=1,
            status=StepStatus.SUCCEEDED,
            input_digest="d",
            output={"a": 1},
        ),
    )
    await env.store.save_step(
        review_id,
        StepRecord(
            step="review", part_no=0, attempt_no=1, status=StepStatus.FAILED, input_digest="p", error={"x": 1}
        ),
    )
    await env.store.requeue_review(review_id, Trigger.ADMIN, "ops")
    env.launcher.behaviour[review_id] = "succeed"
    await run_all(env)
    spec = env.launcher.spec(review_id)
    assert spec["attempt_no"] == 2
    assert spec["saved"] == [
        {"step": "triage", "part": 0, "digest": "d", "output": {"a": 1}}
    ]  # failed steps are not


async def test_the_gate_check_that_waits_for_the_review_gets_its_outcome(env: Env) -> None:
    snapshot = await client_for_world(env.world).get_merge_request(env.world.ref)
    _, gate = configs()
    facts = GateFacts(
        config=gate,
        head_sha=snapshot.head_sha,
        from_fork=False,
        state=None,
        review=new_review(env.world.ref, snapshot.head_sha),
    )
    decide = gate_decider(facts)
    check = await env.store.create_gate_check(
        NewGateCheck(
            mr=env.world.ref, head_sha=snapshot.head_sha, pipeline_id=1, job_id=1, pipeline_project_id=77
        ),
        decide,
    )
    assert check.review_id is not None and check.decision is GateDecision.FULL_REVIEW
    env.launcher.behaviour[check.review_id] = "succeed"
    await run_all(env)
    finished = await env.store.get_gate_check(check.id)
    assert finished is not None and (finished.status, finished.outcome) == ("finished", GateOutcome.BLOCK)
    assert await note_gate(env) is GateState.BLOCKED  # POOL[0] is critical; the note records the gate
    spec = env.launcher.spec(check.review_id)  # the review reads the check's pipeline's reports from GitLab
    assert (spec["pipeline_project_id"], spec["pipeline_id"]) == (77, 1)
    assert "reports" not in spec["effective_config"] and "secret_report" not in spec["effective_config"]


async def _check_left_waiting(env: Env) -> str:
    """A gate check waits behind the MR's review; when the review ends, its turn cannot be given."""
    snapshot = await client_for_world(env.world).get_merge_request(env.world.ref)
    await env.queue()
    _, gate = configs()
    facts = GateFacts(
        config=gate,
        head_sha=snapshot.head_sha,
        from_fork=False,
        state=None,
        review=new_review(env.world.ref, snapshot.head_sha),
    )
    env.deciders.decide = gate_decider(facts)
    check = await env.store.create_gate_check(
        NewGateCheck(
            mr=env.world.ref, head_sha=snapshot.head_sha, pipeline_id=2, job_id=2, pipeline_project_id=1
        ),
        env.deciders.decide,
    )
    assert check.status == "waiting" and check.review_id is None  # behind the active review
    env.deciders.failures = 1
    await run_all(env)
    waiting = await env.store.get_gate_check(check.id)
    assert waiting is not None and waiting.status == "waiting" and waiting.review_id is None
    return check.id


async def _until_decided(store: SqliteStateStore, check_id: str) -> None:
    import asyncio

    for _ in range(100):
        check = await store.get_gate_check(check_id)
        if check is not None and check.review_id is not None:
            return
        await asyncio.sleep(0.05)
    raise AssertionError(f"gate check {check_id} still waits: {check}")


async def test_a_waiting_check_whose_turn_failed_gets_it_at_the_next_poll(env: Env) -> None:
    import asyncio

    check_id = await _check_left_waiting(env)
    loop = asyncio.create_task(env.supervisor.run())
    try:
        await _until_decided(env.store, check_id)
    finally:
        await env.supervisor.drain(0.5)
        await asyncio.wait_for(loop, 5)


async def test_a_waiting_check_left_without_its_turn_gets_it_after_a_restart(env: Env) -> None:
    import asyncio

    check_id = await _check_left_waiting(env)
    await env.supervisor.drain(0.5)
    restarted = Supervisor(
        store=env.store,
        gitlab=env.supervisor.gitlab,
        mr_state=env.supervisor.mr_state,
        launcher=env.launcher,
        settings=env.supervisor.settings,
        deciders=env.deciders,
        now=env.supervisor.now,
        memory_of=env.supervisor.memory_of,
    )
    await restarted.start()
    loop = asyncio.create_task(restarted.run())
    try:
        await _until_decided(env.store, check_id)
    finally:
        await restarted.drain(0.5)
        await asyncio.wait_for(loop, 5)


async def test_on_demand_reviews_never_change_the_gate(env: Env) -> None:
    await env.queue()
    await run_all(env)
    assert await note_gate(env) is GateState.NONE


# ── isolation: five at once, one killed ──────────────────────────────────────


async def test_five_reviews_run_side_by_side_and_one_killed_does_not_affect_the_others(env: Env) -> None:
    mrs = [env.world.ref, *(env.new_mr() for _ in range(5))]
    ids = [await env.queue("hang" if n == 2 else "succeed", mr=mr) for n, mr in enumerate(mrs)]
    assert await env.supervisor.fill() == 5  # the sixth waits: max_reviews is 5
    assert len(env.supervisor.running) == 5 and ids[5] not in env.supervisor.running
    while ids[2] not in env.launcher.pids or env.supervisor.running[ids[2]].step is not ReviewStep.REVIEW:
        await _tick(env)  # until it has reported reaching the review step
    env.memory[env.launcher.pids[ids[2]]] = 600_000_000  # over max_memory_mb
    await env.supervisor.wait_idle()
    await env.supervisor.fill()  # the sixth starts once a slot is free
    await env.supervisor.wait_idle()
    statuses = {i: (await env.store.get_review(i)).status for i in ids}  # type: ignore[union-attr]
    assert statuses[ids[2]] is ReviewStatus.FAILED
    assert [statuses[i] for i in ids if i != ids[2]] == [ReviewStatus.SUCCEEDED] * 5
    killed = await env.store.get_review(ids[2])
    assert killed is not None and killed.failure == {
        "kind": "memory_limit",
        "step": "review",
        "batch": None,
        "provider": None,
        "detail": None,
    }
    note = await client_for_world(env.world).find_summary_note(mrs[2])
    assert note is not None
    assert "AI review stopped in step 'review': it exceeded its memory limit" in note.body


async def _tick(env: Env) -> None:
    import asyncio

    await asyncio.sleep(0.05)


# ── limits and crashes ───────────────────────────────────────────────────────


async def test_a_workspace_over_its_limit_stops_the_process(env: Env) -> None:
    review_id = await env.queue("fill")
    await run_all(env)
    review = await env.store.get_review(review_id)
    assert review is not None and review.failure is not None and review.failure["kind"] == "workspace_limit"


async def test_a_process_still_running_after_its_time_limit_is_stopped(env: Env) -> None:
    env.supervisor.settings = replace(env.supervisor.settings, time_margin_s=-1e9)  # its time is already up
    review_id = await env.queue("hang")
    await run_all(env)
    review = await env.store.get_review(review_id)
    assert review is not None and review.failure is not None
    assert (review.failure["kind"], review.failure["detail"]) == (
        "process_crashed",
        "it did not stop at its time limit",
    )


@pytest.mark.parametrize(("behaviour", "status"), [("succeed", "succeeded"), ("crash", "failed")])
async def test_a_review_logs_its_start_and_its_end_after_its_status_is_written(
    env: Env, caplog: pytest.LogCaptureFixture, behaviour: str, status: str
) -> None:
    # the integration tests wait for these lines instead of polling the database (plan T12, 2026-12-23)
    review_id = await env.queue(behaviour)
    with caplog.at_level(logging.INFO, logger="ai_review.supervisor"):
        await run_all(env)
    lines = [r.getMessage() for r in caplog.records if review_id in r.getMessage()]
    started = f"review {review_id} of MR {env.world.ref.project_id}!{env.world.ref.mr_iid} started"
    assert lines[0] == f"{started} (attempt 1)"
    assert lines[-1] == f"review {review_id} ended: {status}"


async def test_a_crash_without_a_result_is_process_crashed(env: Env) -> None:
    review_id = await env.queue("crash")
    await run_all(env)
    review = await env.store.get_review(review_id)
    assert review is not None and review.status is ReviewStatus.FAILED
    assert review.failure is not None and review.failure["kind"] == "process_crashed"
    assert (review.failure["step"], review.failure["batch"]) == ("review", None)
    note = await client_for_world(env.world).find_summary_note(env.world.ref)
    assert note is not None and "AI review stopped in step 'review': its process crashed" in note.body
    assert await note_gate(env) is GateState.NONE  # a failure keeps the gate


async def test_a_failure_the_process_reports_is_put_on_the_mr(env: Env) -> None:
    review_id = await env.queue("fail")
    await run_all(env)
    review = await env.store.get_review(review_id)
    assert (
        review is not None and review.failure is not None and review.failure["kind"] == "provider_unavailable"
    )
    note = await client_for_world(env.world).find_summary_note(env.world.ref)
    assert (
        note is not None and f"(reference {review_id})" not in note.body
    )  # provider outages name no reference
    assert "was unavailable during step 'review'." in note.body


async def test_a_superseded_review_ends_without_touching_the_mr(env: Env) -> None:
    review_id = await env.queue("superseded")
    await run_all(env)
    review = await env.store.get_review(review_id)
    assert review is not None and review.status is ReviewStatus.SUPERSEDED
    assert await client_for_world(env.world).find_summary_note(env.world.ref) is None


async def test_unreadable_lines_and_unknown_messages_are_skipped(env: Env) -> None:
    review_id = await env.queue("garbage")
    await run_all(env)
    review = await env.store.get_review(review_id)
    assert review is not None and review.status is ReviewStatus.SUCCEEDED


async def test_a_superseded_review_is_told_to_stop_at_its_next_step(env: Env) -> None:
    review_id = await env.queue("steps")
    await env.supervisor.fill()
    await env.store.request_cancel(review_id)
    await env.supervisor.wait_idle()
    review = await env.store.get_review(review_id)
    assert review is not None and review.status is ReviewStatus.SUPERSEDED
    assert len(await env.store.load_steps(review_id)) >= 1  # the steps it finished were kept


async def test_a_day_already_used_up_fails_the_review_with_a_message(env: Env) -> None:
    env.supervisor.settings = replace(
        env.supervisor.settings, daily_limit=TokenAmounts(1, 1), resets_at="06:00Z"
    )
    from ai_review.ports.state import JobKind, JobRef, UsageRecord

    await env.store.record_usage(
        UsageRecord(
            job=JobRef(JobKind.REVIEW, "rev_old", 1),
            call_no=1,
            step="triage",
            part_no=0,
            provider="p",
            model="m",
            input_tokens=5,
            output_tokens=5,
            usage_day=DAY,
        )
    )
    review_id = await env.queue()
    assert await env.supervisor.fill() == 0
    review = await env.store.get_review(review_id)
    assert review is not None and review.failure == {"kind": "daily_budget", "detail": "06:00 UTC"}
    note = await client_for_world(env.world).find_summary_note(env.world.ref)
    assert note is not None and "today's token budget is used up. It resets at 06:00 UTC." in note.body


# ── shutdown and start-up ────────────────────────────────────────────────────


async def test_drain_lets_each_process_finish_its_step_then_resumes_after_restart(
    env: Env, tmp_path: Path
) -> None:
    review_id = await env.queue("steps")
    await env.supervisor.fill()
    await _tick(env)
    await env.supervisor.drain()
    assert env.supervisor.running == {}
    review = await env.store.get_review(review_id)
    assert review is not None and review.status is ReviewStatus.RUNNING  # left for the next start
    saved = await env.store.load_steps(review_id)
    assert saved and all(s.status is StepStatus.SUCCEEDED for s in saved)
    assert await env.supervisor.fill() == 0  # a draining supervisor starts nothing
    restarted = Supervisor(
        store=env.store,
        gitlab=env.supervisor.gitlab,
        mr_state=env.supervisor.mr_state,
        launcher=env.launcher,
        settings=env.supervisor.settings,
        deciders=env.deciders,
        now=env.supervisor.now,
        memory_of=env.supervisor.memory_of,
    )
    assert await restarted.start() == [review_id]
    env.launcher.behaviour[review_id] = "succeed"
    await restarted.fill()
    await restarted.wait_idle()
    spec = env.launcher.spec(review_id)
    assert spec["attempt_no"] == 2 and len(spec["saved"]) == len(saved)
    final = await env.store.get_review(review_id)
    assert final is not None and final.status is ReviewStatus.SUCCEEDED


async def test_a_process_that_ignores_drain_is_killed_after_the_grace_period(env: Env) -> None:
    review_id = await env.queue("ignore")
    await env.supervisor.fill()
    await _tick(env)
    await env.supervisor.drain(grace_s=0.3)
    assert env.supervisor.running == {}
    review = await env.store.get_review(review_id)
    assert review is not None and review.status is ReviewStatus.RUNNING  # resumes at the next start


async def test_start_up_removes_leftover_work_directories(env: Env, tmp_path: Path) -> None:
    leftover = tmp_path / "work" / "rev_LEFTOVER"
    (leftover / "repo").mkdir(parents=True)
    (leftover / "repo" / "f").write_bytes(b"x")
    other = tmp_path / "work" / "keep-me"
    other.mkdir()
    await env.supervisor.start()
    assert not leftover.exists() and other.exists()


async def test_the_run_loop_starts_queued_reviews_until_drained(env: Env) -> None:
    import asyncio

    loop = asyncio.create_task(env.supervisor.run())
    review_id = await env.queue()
    env.supervisor.notify()
    for _ in range(200):
        review = await env.store.get_review(review_id)
        if review is not None and review.status is ReviewStatus.SUCCEEDED:
            break
        await _tick(env)
    await env.supervisor.drain(0.5)
    await asyncio.wait_for(loop, 5)
    assert review is not None and review.status is ReviewStatus.SUCCEEDED


# ── the gate decider keeps its contract ──────────────────────────────────────


def test_the_supervisors_gate_decider_is_pure() -> None:
    from ai_review.domain.review_state import ReviewState
    from ai_review.ports.gitlab import PipelineRef
    from ai_review.ports.state import GateCheckRecord, GateInputs

    _, gate = configs()
    head = "a" * 40
    decide = gate_decider(
        GateFacts(
            config=gate,
            head_sha=head,
            from_fork=False,
            state=None,
            review=new_review(MrRef(1, 1), head),
        )
    )
    check = GateCheckRecord(
        id="gc_1",
        mr=MrRef(1, 1),
        head_sha=head,
        pipeline_id=1,
        job_id=1,
        decision=None,
        review_id=None,
        status="waiting",
        outcome=None,
        failure=None,
        created_at=datetime(2026, 11, 29, tzinfo=UTC),
        finished_at=None,
        pipeline_project_id=77,
    )
    inputs = GateInputs(check=check, previous=None)
    decided = assert_pure(decide, inputs)
    assert decided.review is not None and decided.review.pipeline == PipelineRef(77, 1)
    assert decided.decision is GateDecision.FULL_REVIEW and decided.review is not None
    assert (decided.review.kind, decided.review.trigger, decided.review.requested_by) == (
        ReviewKind.FULL_REVIEW,
        Trigger.GATE_CHECK,
        "gate_check:gc_1",
    )
    noted = ReviewState(gate=GateState.CLEAR, gate_sha="b" * 40, last_reviewed_sha="b" * 40, findings={})
    from_note = gate_decider(
        GateFacts(
            config=gate,
            head_sha=head,
            from_fork=False,
            state=noted,  # the summary note says: clear
            review=new_review(MrRef(1, 1), head),
        )
    )
    again = assert_pure(from_note, inputs)  # clear, but a new commit: reviewed from the last reviewed one
    assert again.decision is GateDecision.RE_REVIEW and again.review is not None
    assert (again.review.kind, again.review.range_from_sha) == (ReviewKind.RE_REVIEW, "b" * 40)
    superseded = assert_pure(decide, replace(inputs, check=replace(check, head_sha="c" * 40)))
    assert superseded.decision is GateDecision.SUPERSEDED


# ── helpers of the real implementation ───────────────────────────────────────


def test_directory_size_counts_every_file(tmp_path: Path) -> None:
    (tmp_path / "a" / "b").mkdir(parents=True)
    (tmp_path / "a" / "x").write_bytes(b"1" * 10)
    (tmp_path / "a" / "b" / "y").write_bytes(b"2" * 32)
    assert directory_size(tmp_path) == 42 and directory_size(tmp_path / "missing") == 0


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="reads /proc (the service runs on Linux)")
def test_resident_memory_is_read_from_proc() -> None:
    found = proc_memory(os.getpid())
    assert found is not None and 1_000_000 < found < 10_000_000_000
    assert proc_memory(2**22 + 12345) is None  # no such process


@pytest.mark.skipif(sys.platform.startswith("linux"), reason="/proc exists here")
def test_resident_memory_is_unknown_without_proc() -> None:
    assert proc_memory(os.getpid()) is None


async def test_sigterm_drains_the_supervisor(env: Env) -> None:
    import asyncio
    import signal

    review_id = await env.queue("steps")
    loop = asyncio.create_task(env.supervisor.run())
    while review_id not in env.launcher.pids:
        await _tick(env)
    env.supervisor.install_signal_handlers()
    try:
        signal.raise_signal(signal.SIGTERM)
        await asyncio.wait_for(env.supervisor.drained.wait(), 10)
    finally:
        env.supervisor.remove_signal_handlers()
    await asyncio.wait_for(loop, 5)
    assert env.supervisor.running == {}
    review = await env.store.get_review(review_id)
    assert review is not None and review.status is ReviewStatus.RUNNING  # resumes after the restart
    assert await env.supervisor.fill() == 0  # starts nothing while drained


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="reads /proc (the service runs on Linux)")
async def test_a_process_really_growing_past_its_memory_limit_is_stopped_and_the_other_review_succeeds(
    env: Env,
) -> None:
    env.supervisor.memory_of = proc_memory  # the real reader, not the test's table
    env.supervisor.settings = replace(env.supervisor.settings, max_memory_bytes=100_000_000)
    greedy = await env.queue("allocate")
    other = await env.queue("succeed", mr=env.new_mr())
    await run_all(env)
    stopped = await env.store.get_review(greedy)
    assert stopped is not None and stopped.status is ReviewStatus.FAILED
    assert stopped.failure is not None and stopped.failure["kind"] == "memory_limit"
    assert (stopped.failure["step"], stopped.failure["batch"]) == ("review", None)
    fine = await env.store.get_review(other)
    assert fine is not None and fine.status is ReviewStatus.SUCCEEDED


# ── questions beside the reviews (plan step 15) ──────────────────────────────


class StubQuestions:
    """The supervisor's QuestionRunner as far as the supervisor sees it."""

    def __init__(self) -> None:
        import asyncio

        self.filled = asyncio.Event()
        self.drained: list[float | None] = []
        self.changed: Any = None

    async def fill(self) -> int:
        self.filled.set()
        return 0

    async def drain(self, grace_s: float | None = None) -> None:
        self.drained.append(grace_s)


async def test_questions_start_in_the_supervisors_loop_and_stop_with_its_drain(env: Env) -> None:
    import asyncio

    questions = StubQuestions()
    supervisor = env.supervisor
    supervisor.questions = questions  # type: ignore[assignment]
    loop = asyncio.create_task(supervisor.run())
    await asyncio.wait_for(questions.filled.wait(), 5)
    await supervisor.drain(0.3)
    await loop
    assert questions.drained == [0.3]


async def test_a_finished_review_has_its_mr_looked_at_for_unanswered_questions(env: Env) -> None:
    touched: list[MrRef] = []
    env.supervisor.on_mr_activity = touched.append
    await env.queue()
    await run_all(env)
    assert touched == [env.world.ref]


async def test_leftover_question_directories_are_removed_at_start(env: Env, tmp_path: Path) -> None:
    leftover = tmp_path / "work" / "q_LEFT"
    leftover.mkdir(parents=True)
    (leftover / "x").write_bytes(b"x")
    kept = tmp_path / "work" / "other"
    kept.mkdir()
    await env.supervisor.start()
    assert not leftover.exists() and kept.exists()


async def test_a_question_runner_wakes_the_supervisor_when_a_question_ends(env: Env) -> None:
    questions = StubQuestions()
    supervisor = Supervisor(
        store=env.store,
        gitlab=env.supervisor.gitlab,
        mr_state=env.supervisor.mr_state,
        launcher=env.launcher,
        settings=env.supervisor.settings,
        deciders=env.deciders,
        now=env.supervisor.now,
        questions=questions,  # type: ignore[arg-type]
    )
    assert questions.changed == supervisor.notify


# ── the daily reservation after step 2 (plan step 17; design §4.4) ───────────

ASKED = 14_200, 1_380  # the fake's scope call (1 200 / 80) + its estimate (10 000 / 1 000) x 1.3


async def answers(env: Env, review_ids: list[str]) -> dict[str, dict[str, Any]]:
    """Wait until every fake review got its answer to "reserve"."""
    files = {r: env.launcher.dumps / f"{r}.json.answer" for r in review_ids}
    for _ in range(1500):
        if all(f.exists() for f in files.values()):
            return {r: json.loads(f.read_bytes()) for r, f in files.items()}
        await asyncio.sleep(0.02)
    raise AssertionError("not every review asked for its reservation")


def release(env: Env) -> None:
    (env.launcher.dumps / "release").write_bytes(b"")


async def test_a_granted_reservation_holds_the_day_until_the_attempt_ends(env: Env) -> None:
    env.supervisor.settings = replace(env.supervisor.settings, daily_limit=TokenAmounts(1_000_000, 100_000))
    review_id = await env.queue("reserve")
    await env.supervisor.fill()
    answer = (await answers(env, [review_id]))[review_id]
    assert answer == {"type": "reserved", "input_tokens": ASKED[0], "output_tokens": ASKED[1]}
    held = (await env.store.usage_today(DAY)).reserved
    assert held == TokenAmounts(ASKED[0] - 1_200, ASKED[1] - 80)  # what it used already is not held twice
    release(env)
    await env.supervisor.wait_idle()
    review = await env.store.get_review(review_id)
    assert review is not None and review.status is ReviewStatus.SUCCEEDED
    assert (await env.store.usage_today(DAY)).reserved == TokenAmounts(0, 0)  # released when it ended


async def test_f_bud_06_a_reservation_that_does_not_fit_is_refused_with_the_reset_time(env: Env) -> None:
    env.supervisor.settings = replace(
        env.supervisor.settings, daily_limit=TokenAmounts(10_000, 1_000_000), resets_at="06:00Z"
    )  # room to start, not for the reservation
    review_id = await env.queue("reserve")
    await env.supervisor.fill()
    assert (await answers(env, [review_id]))[review_id] == {"type": "refused", "detail": "06:00 UTC"}
    assert (await env.store.usage_today("2026-11-29")).reserved == TokenAmounts(0, 0)  # nothing held
    release(env)
    await env.supervisor.wait_idle()
    review = await env.store.get_review(review_id)
    assert review is not None and review.status is ReviewStatus.FAILED
    assert review.failure is not None and review.failure["kind"] == "daily_budget"
    note = await client_for_world(env.world).find_summary_note(env.world.ref)
    assert note is not None and "It resets at 06:00 UTC." in note.body


async def test_the_reservation_never_exceeds_the_review_limit(env: Env) -> None:
    env.supervisor.settings = replace(env.supervisor.settings, daily_limit=TokenAmounts(1_000_000, 100_000))
    review, gate = configs()
    small = EffectiveConfig(
        review=replace(review, max_input_tokens=5_000, max_output_tokens=500), gate=gate
    ).to_json()
    review_id = await env.queue("reserve", effective_config=small)
    await env.supervisor.fill()
    answer = (await answers(env, [review_id]))[review_id]
    assert (answer["input_tokens"], answer["output_tokens"]) == (5_000, 500)
    release(env)
    await env.supervisor.wait_idle()


async def test_without_a_daily_limit_the_reservation_is_granted_and_nothing_is_held(env: Env) -> None:
    review_id = await env.queue("reserve")  # Tier 2 with budget.daily unset (tests only)
    await env.supervisor.fill()
    answer = (await answers(env, [review_id]))[review_id]
    assert answer == {"type": "reserved", "input_tokens": ASKED[0], "output_tokens": ASKED[1]}
    assert (await env.store.usage_today(DAY)).reserved == TokenAmounts(0, 0)
    release(env)
    await env.supervisor.wait_idle()


async def test_f_bud_04_five_reviews_at_once_with_room_for_three_exactly_three_go_on(env: Env) -> None:
    # 3 reservations, plus the scope calls the 2 refused ones made before asking
    limit = TokenAmounts(3 * ASKED[0] + 2 * 1_200, 3 * ASKED[1] + 2 * 80)
    env.supervisor.settings = replace(env.supervisor.settings, daily_limit=limit)
    review_ids = [await env.queue("reserve", mr=env.new_mr()) for _ in range(5)]
    assert await env.supervisor.fill() == 5
    got = await answers(env, review_ids)
    assert sorted(a["type"] for a in got.values()) == [
        "refused",
        "refused",
        "reserved",
        "reserved",
        "reserved",
    ]
    today = await env.store.usage_today(DAY)
    assert today.input_tokens + today.reserved.input_tokens <= limit.input_tokens
    assert today.output_tokens + today.reserved.output_tokens <= limit.output_tokens
    release(env)
    await env.supervisor.wait_idle()
    statuses = [(await env.store.get_review(r)).status for r in review_ids]  # type: ignore[union-attr]
    assert sorted(s.value for s in statuses) == ["failed", "failed", "succeeded", "succeeded", "succeeded"]
