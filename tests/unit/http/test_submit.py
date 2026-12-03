"""``ai-review submit`` (plan step 14; design §5.5): the Tier 2 CI client against the service in process."""

import asyncio
import io
import socket
from pathlib import Path
from typing import Any

import httpx
import pytest

from ai_review.adapters.clock import SystemClock
from ai_review.adapters.config.env import Role, load_environment
from ai_review.ci_client import submit_job
from ai_review.cli import build_parser
from ai_review.domain.review_state import GateOutcome, GateState
from ai_review.ports.state import ReviewStatus
from tests.support.fakes import FakeClock
from tests.unit.http.conftest import SERVICE, Api


def environ(api: Api, **extra: str) -> dict[str, str]:
    return {
        "AI_REVIEW_SERVICE_URL": SERVICE,
        "AI_REVIEW_ID_TOKEN": api.token(),
        "CI_MERGE_REQUEST_PROJECT_ID": str(api.mr.project_id),
        "CI_MERGE_REQUEST_IID": str(api.mr.mr_iid),
        "CI_COMMIT_SHA": api.head,
        "CI_PIPELINE_ID": "880123",
        "CI_JOB_ID": "5521873",
    } | extra


async def submit(
    api: Api,
    *args: str,
    env: dict[str, str] | None = None,
    clock: Any = None,
    http: httpx.AsyncClient | None = None,
) -> tuple[int, str, str]:
    values = env or environ(api)
    parsed = build_parser().parse_args(["submit", *args])
    out, err = io.StringIO(), io.StringIO()
    code = await submit_job(
        parsed,
        load_environment(values, Role.SUBMIT),
        values,
        out,
        err,
        http or api.client,
        clock or SystemClock(),
    )
    return code, out.getvalue(), err.getvalue()


async def test_a_clear_gate_passes_at_once(api: Api) -> None:
    await api.gate_check()
    await api.finish_running(GateOutcome.PASS, GateState.CLEAR, verdict="passed")
    code, out, _ = await submit(api, "--wait", env=environ(api, CI_JOB_ID="2"))
    assert code == 0 and out == "ai-review: reused — This commit was already checked by AI review: passed.\n"


async def test_a_review_is_waited_for_and_its_block_fails_the_job(api: Api) -> None:
    async def supervisor() -> None:
        while not await api.store.list_reviews():  # noqa: ASYNC110 — polls the database, not an event
            await asyncio.sleep(0.05)
        await api.finish_running(GateOutcome.BLOCK, GateState.BLOCKED)

    worker = asyncio.create_task(supervisor())
    code, out, _ = await submit(api, "--wait")
    await worker
    assert code == 1 and out == "ai-review: full_review — verdict blocked\n"


async def test_the_job_stops_before_its_time_limit_and_retry_applies_the_verdict(api: Api) -> None:
    code, out, _ = await submit(api, "--wait", env=environ(api, CI_JOB_TIMEOUT="122"))  # 2 s left
    assert code == 2 and out.startswith("AI review is still running (the CI job's time limit is near).")
    await api.finish_running(GateOutcome.BLOCK, GateState.BLOCKED)
    retried, out, _ = await submit(
        api, "--wait", env=environ(api, CI_JOB_TIMEOUT="122")
    )  # Retry: same job id
    assert retried == 1 and "verdict blocked" in out


async def test_without_wait_the_job_reports_the_queued_check(api: Api) -> None:
    code, out, _ = await submit(api)
    assert code == 0 and out.startswith("ai-review: full_review — the outcome will appear in the MR.")


async def test_the_request_names_the_pipeline_and_carries_no_report(api: Api, tmp_path: Path) -> None:
    """The reports stay in GitLab: the service reads them from the pipeline (design §3.7, §5.3)."""
    (tmp_path / "gl-secret-detection-report.json").write_bytes(b'{"vulnerabilities": []}')  # not read
    await submit(api)
    await api.finish_running(GateOutcome.PASS, GateState.CLEAR, verdict="passed")  # one active review per MR
    await submit(api, "--on-demand", env=environ(api, CI_JOB_ID="5521874"))
    gate_review, on_demand = sorted(await api.store.list_reviews(), key=lambda r: r.created_at)
    for review in (gate_review, on_demand):
        assert review.pipeline is not None
        assert (review.pipeline.project_id, review.pipeline.pipeline_id) == (api.mr.project_id, 880123)
        assert set(review.effective_config) == {"review", "gate"}
    with pytest.raises(SystemExit):  # the report options are gone
        build_parser().parse_args(["submit", "--secret-report", "x.json"])


async def test_an_on_demand_review_never_blocks(api: Api) -> None:
    async def supervisor() -> None:
        while not await api.store.list_reviews():  # noqa: ASYNC110 — polls the database, not an event
            await asyncio.sleep(0.05)
        await api.finish_running(GateOutcome.BLOCK, GateState.BLOCKED)

    worker = asyncio.create_task(supervisor())
    code, out, _ = await submit(api, "--wait", "--on-demand")
    await worker
    assert code == 0 and out == "ai-review: on-demand review succeeded — verdict blocked\n"
    (review,) = await api.store.list_reviews()
    assert review.status is ReviewStatus.SUCCEEDED and review.requested_by == f"project:{api.mr.project_id}"


async def test_a_refused_request_is_a_system_error_with_the_reason(api: Api) -> None:
    code, out, _ = await submit(
        api, "--wait", env=environ(api, AI_REVIEW_ID_TOKEN=api.token(audience="other"))
    )
    assert code == 2 and out.startswith(
        "ai-review: the service refused the request (401): The ID token's audience"
    )


async def test_an_unreachable_service_is_a_system_error(api: Api) -> None:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]  # closed again: nothing listens there
    async with httpx.AsyncClient() as http:
        code, out, _ = await submit(
            api,
            "--wait",
            env=environ(api, AI_REVIEW_SERVICE_URL=f"http://127.0.0.1:{port}"),
            clock=FakeClock(),
            http=http,
        )
    assert (
        code == 2
        and out == "AI review service is unreachable (ConnectError). Your pipeline is not blocked by this.\n"
    )


async def test_missing_token_or_mr_is_a_system_error(api: Api) -> None:
    values = environ(api)
    del values["AI_REVIEW_ID_TOKEN"]
    code, _, err = await submit(api, env=values)
    assert code == 2 and "AI_REVIEW_ID_TOKEN" in err
    values = environ(api)
    del values["CI_MERGE_REQUEST_IID"]
    code, _, err = await submit(api, env=values)
    assert code == 2 and "needs the MR" in err
