"""U-supervisor, the review process's side (test plan §3; design §4.7; application/review_process.py):
what one review process reports, and how it stops."""

import asyncio
import json
from dataclasses import replace
from typing import Any

import httpx
import pytest

from ai_review.application.review_process import (
    PROTOCOL_VERSION,
    ChildPorts,
    EffectiveConfig,
    JobSpec,
    SavedStep,
    encode,
    run_job,
)
from ai_review.application.steps.model import EngineResult
from ai_review.ports.gitlab import BotThread, MrRef
from ai_review.ports.state import LoadedState
from tests.emulators.llm_emu.app import Emulator
from tests.emulators.llm_emu.engine import Scenario
from tests.support.gitlab_world import World
from tests.unit.engine.test_engine_with_emu import SCENARIO
from tests.unit.engine.test_m1_gate_check import configs
from tests.unit.supervisor.conftest import MemoryChannel, spec_for

STEPS = {"prepare", "filter", "triage", "context", "review", "investigate", "verify"}


async def test_a_review_reports_its_progress_steps_usage_and_result(
    world: World, http: httpx.AsyncClient, ports: ChildPorts, llm: Emulator
) -> None:
    channel = MemoryChannel()
    await run_job(await spec_for(world, http), ports, channel)
    types = channel.types()
    assert types[0] == "progress" and types[-1] == "result" and types.count("result") == 1
    assert channel.of("progress")[0] == {"type": "progress", "step": "prepare", "batch": None}
    assert {"type": "progress", "step": "review", "batch": None} in channel.sent
    saved = {(m["step"], m["part"]) for m in channel.of("step")}
    assert {("triage", 0), ("context", 0), ("review", 0), ("verify", 0)} <= saved
    usage = channel.of("usage")
    assert len(usage) == len(llm.state.log) and [u["call_no"] for u in usage] == list(
        range(1, len(usage) + 1)
    )
    assert {u["step"] for u in usage} <= STEPS and all(u["input_tokens"] > 0 for u in usage)
    assert {u["provider"] for u in usage} == {"openai_compatible"} and {u["model"] for u in usage} == {"qwen"}
    review_calls = [u for u in usage if u["step"] == "review"]
    assert review_calls and {u["part"] for u in review_calls} == {0}  # one conversation, part 0
    engine = EngineResult.model_validate(channel.of("result")[0]["engine"])
    assert {f.title for f in engine.verify.confirmed} == {
        "SQL built by concatenation",
        "User id from the query string",
    }


async def test_saved_steps_are_not_run_again(
    world: World, http: httpx.AsyncClient, ports: ChildPorts, llm: Emulator
) -> None:
    first = MemoryChannel()
    await run_job(await spec_for(world, http), ports, first)
    saved = [
        SavedStep(step=m["step"], part=m["part"], digest=m["digest"], output=m["output"])
        for m in first.of("step")
    ]
    llm.state.load_scenario(Scenario.model_validate(SCENARIO))
    calls = len(llm.state.log)
    again = MemoryChannel()
    await run_job(await spec_for(world, http, attempt_no=2, saved=saved), ports, again)
    assert len(llm.state.log) == calls and again.of("usage") == [] and again.of("step") == []
    assert again.of("result")[0]["engine"] == first.of("result")[0]["engine"]


@pytest.mark.parametrize("reason", ["drain", "cancel"])
async def test_a_stop_happens_right_after_the_next_saved_step(
    world: World, http: httpx.AsyncClient, ports: ChildPorts, reason: str
) -> None:
    channel = MemoryChannel()
    channel.inbox.put_nowait({"type": reason})
    await run_job(await spec_for(world, http), ports, channel)
    assert channel.types()[-1] == "stopped" and channel.sent[-1] == {"type": "stopped", "reason": reason}
    # the message is read at the process's first wait; filter (no waiting) is saved before it, so the stop
    # comes right after the next saved step, triage — which is kept; the review never starts
    assert [m["step"] for m in channel.of("step")] == ["filter", "triage"] and channel.of("result") == []


async def test_a_closed_control_pipe_stops_at_once(
    world: World, http: httpx.AsyncClient, ports: ChildPorts
) -> None:
    channel = MemoryChannel()
    channel.inbox.put_nowait(None)
    await run_job(await spec_for(world, http), ports, channel)
    assert channel.sent[-1] == {"type": "stopped", "reason": "cancel"} and channel.of("result") == []


async def test_other_control_messages_are_ignored(
    world: World, http: httpx.AsyncClient, ports: ChildPorts
) -> None:
    channel = MemoryChannel()
    channel.inbox.put_nowait({"type": "hello"})
    await run_job(await spec_for(world, http), ports, channel)
    assert channel.types()[-1] == "result"


async def test_a_moved_head_is_superseded_without_the_model(
    world: World, http: httpx.AsyncClient, ports: ChildPorts, llm: Emulator
) -> None:
    channel = MemoryChannel()
    await run_job(await spec_for(world, http, head_sha="0" * 40), ports, channel)
    assert channel.types() == ["superseded"] and llm.state.log == []


async def test_a_provider_outage_is_a_failure_naming_the_step(
    world: World, http: httpx.AsyncClient, ports: ChildPorts, llm: Emulator
) -> None:
    llm.state.add_faults([_fault("server_error")])
    channel = MemoryChannel()
    await run_job(await spec_for(world, http), ports, channel)
    (failure,) = channel.of("failure")
    assert failure["failure"]["kind"] == "provider_unavailable" and failure["failure"]["step"] == "triage"
    assert channel.of("result") == []


def _secret_pipeline(
    world: World, secret_report: bytes | None, value: str = "AKIAZZZZEXAMPLESECRET1", text: str | None = None
) -> tuple[str, Any]:
    """A secret committed to the MR, and the pipeline whose secret detection found it (or lost the report):
    ``value`` as the report gives it, in ``text`` (else a line of its own)."""
    import json as json_

    from tests.support import git_commits

    commit = git_commits.commit(
        world.monorepo.repo,
        "planted",
        {"services/pipeline/config.py": f"AWS_KEY = '{value}'\n" if text is None else text},
    )
    world.emu.state.refresh_head(world.mr)
    report = {
        "scan": {"type": "secret_detection"},
        "vulnerabilities": [
            {
                "name": "AWS access token",
                "raw_source_code_extract": value,
                "location": {
                    "file": "services/pipeline/config.py",
                    "start_line": 1,
                    "commit": {"sha": commit},
                },
            }
        ],
    }
    content = json_.dumps(report).encode() if secret_report is None else secret_report
    created = world.emu.state.add_pipeline(
        world.monorepo, commit, {"secret_detection": {"secret_detection": content}}, world.mr
    )
    from ai_review.ports.gitlab import PipelineRef

    return value, PipelineRef(project_id=world.monorepo.id, pipeline_id=created.id)


async def test_the_reports_are_read_from_the_pipeline_and_the_secret_never_reaches_the_model(
    world: World, http: httpx.AsyncClient, ports: ChildPorts, llm: Emulator
) -> None:
    import json as json_

    value, pipeline = _secret_pipeline(world, None)
    spec = await spec_for(
        world, http, pipeline_project_id=pipeline.project_id, pipeline_id=pipeline.pipeline_id
    )
    assert value not in spec.model_dump_json()  # the job spec carries a reference, not the report
    channel = MemoryChannel()
    await run_job(spec, ports, channel)
    sent = json_.dumps([entry["body"] for entry in llm.state.log])
    assert value not in sent and "[REDACTED: AWS access token]" in sent
    engine = EngineResult.model_validate(channel.of("result")[0]["engine"])
    assert engine.prepared.secret_detection_ran and engine.prepared.secrets[0].rule == "AWS access token"
    assert value not in json_.dumps(channel.sent)  # nothing the supervisor saves holds the value


async def test_a_secret_report_gitlab_no_longer_has_fails_the_review_before_the_model(
    world: World, http: httpx.AsyncClient, ports: ChildPorts, llm: Emulator
) -> None:
    _, pipeline = _secret_pipeline(world, b"{truncated")
    spec = await spec_for(
        world, http, pipeline_project_id=pipeline.project_id, pipeline_id=pipeline.pipeline_id
    )
    channel = MemoryChannel()
    await run_job(spec, ports, channel)
    (failure,) = channel.of("failure")
    assert failure["failure"]["kind"] == "analyser_reports_unavailable"
    assert failure["failure"]["step"] == "prepare" and llm.state.log == []  # nothing was sent unscanned


async def test_a_workspace_over_its_limit_is_a_failure(
    world: World, http: httpx.AsyncClient, ports: ChildPorts
) -> None:
    channel = MemoryChannel()
    await run_job(await spec_for(world, http, max_workspace_bytes=1), ports, channel)
    assert channel.of("failure")[0]["failure"]["kind"] == "workspace_limit"


async def test_a_job_spec_of_another_protocol_is_refused(
    world: World, http: httpx.AsyncClient, ports: ChildPorts
) -> None:
    channel = MemoryChannel()
    await run_job(await spec_for(world, http, protocol=PROTOCOL_VERSION + 1), ports, channel)
    (failure,) = channel.of("failure")
    assert (
        failure["failure"]["kind"] == "internal" and "protocol 2, expected 1" in failure["failure"]["detail"]
    )


async def test_a_bug_is_reported_as_an_internal_error_and_raised(
    world: World, http: httpx.AsyncClient, ports: ChildPorts
) -> None:
    class Broken:
        async def load(self, mr: MrRef, threads: list[BotThread]) -> LoadedState:
            raise ZeroDivisionError

        async def save(self, *_: Any, **__: Any) -> None:
            raise AssertionError

    channel = MemoryChannel()
    with pytest.raises(ZeroDivisionError):
        await run_job(await spec_for(world, http), replace(ports, state_store=Broken()), channel)
    assert channel.of("failure")[0]["failure"] == {
        "kind": "internal",
        "step": None,
        "batch": None,
        "provider": None,
        "detail": "ZeroDivisionError",
    }


def test_messages_are_single_json_lines() -> None:
    line = encode({"type": "step", "output": {"text": "a\nb — ü"}})
    assert line.endswith(b"\n") and line.count(b"\n") == 1 and "ü".encode() in line


def test_the_effective_config_round_trips() -> None:
    review, gate = configs()
    effective = EffectiveConfig(review=review, gate=gate)
    assert EffectiveConfig.from_json(effective.to_json()) == effective
    spec = JobSpec(
        review_id="r",
        attempt_no=1,
        project_id=1,
        mr_iid=2,
        head_sha="a" * 40,
        effective_config=effective.to_json(),
        max_workspace_bytes=1,
    )
    assert JobSpec.model_validate_json(spec.model_dump_json()) == spec and spec.mr == MrRef(1, 2)


def _fault(kind: str) -> Any:
    from tests.emulators.llm_emu.engine import Fault

    return Fault.model_validate({"kind": kind, "times": 100})


async def _never() -> None:
    await asyncio.Event().wait()


# ── the daily reservation (plan step 17; design §4.4) ────────────────────────


async def test_the_day_is_reserved_after_triage_and_before_the_review(
    world: World, http: httpx.AsyncClient, ports: ChildPorts, llm: Emulator
) -> None:
    channel = MemoryChannel()
    await run_job(await spec_for(world, http), ports, channel)
    types = channel.types()
    reserve = types.index("reserve")
    before = [m["step"] for m in channel.sent[:reserve] if m["type"] == "step"]
    assert "triage" in before and "review" not in before  # nothing of the review before it
    progress = [m for m in channel.sent[reserve:] if m["type"] == "progress"]
    assert progress[0]["step"] == "review"
    (asked,) = channel.of("reserve")
    assert asked["input_tokens"] > 10_000 and asked["output_tokens"] == 5_000  # 4 x first message + 10 000
    assert types[-1] == "result"


async def test_f_bud_06_a_refused_reservation_ends_the_review_after_the_triage_call_only(
    world: World, http: httpx.AsyncClient, ports: ChildPorts, llm: Emulator
) -> None:
    channel = MemoryChannel()
    channel.refuse = "06:00 UTC"
    await run_job(await spec_for(world, http), ports, channel)
    (failure,) = channel.of("failure")
    assert failure["failure"] == {
        "kind": "daily_budget", "step": "triage", "batch": None, "provider": None, "detail": "06:00 UTC"
    }  # fmt: skip
    steps = [json.dumps(e["body"]) for e in llm.state.log]
    assert len(steps) == 1 and "Review step: triage" in steps[0]  # only the triage call was made


async def test_what_is_granted_becomes_the_attempts_hard_cap(
    world: World, http: httpx.AsyncClient, ports: ChildPorts, llm: Emulator
) -> None:
    channel = MemoryChannel()
    channel.grant = (1, 1)  # the day holds almost nothing more
    await run_job(await spec_for(world, http), ports, channel)
    engine = EngineResult.model_validate(channel.of("result")[0]["engine"])
    assert engine.partial is not None  # stopped at the granted cap, not at the per-review limit
    assert not any("Review step: review" in json.dumps(e["body"]) for e in llm.state.log)


async def test_no_answer_to_the_reservation_is_an_internal_failure(
    world: World, http: httpx.AsyncClient, ports: ChildPorts, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ai_review.application import review_process

    class Silent(MemoryChannel):
        def send(self, message: Any) -> None:
            self.sent.append(dict(message))  # never answers "reserve"

    monkeypatch.setattr(review_process, "RESERVE_ANSWER_S", 0.2)
    channel = Silent()
    with pytest.raises(RuntimeError, match="did not answer the reservation"):
        await run_job(await spec_for(world, http), ports, channel)
    assert channel.of("failure")[0]["failure"]["kind"] == "internal"
