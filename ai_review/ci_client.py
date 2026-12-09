"""``ai-review submit`` — the CI client of Tier 2 (design §5.5): ask the service, wait, exit with the outcome.

The gate job asks for a **gate check** (``POST /v1/projects/{p}/merge-requests/{mr}/gate-checks``, with the
job's ID token from ``AI_REVIEW_ID_TOKEN`` and ``Idempotency-Key: job-<CI_JOB_ID>``, so a retried request maps
to the same check); the manual job asks for an **on-demand review** (``--on-demand``, ``POST /v1/reviews``).
With ``--wait`` it long-polls the resource (``?wait=30``) until it is final. No report file is sent: the
request names the pipeline (``CI_PIPELINE_ID``; its project is the ID token's), and the service reads the
analyser reports from that pipeline's artifacts in GitLab whenever the review runs (design §3.7, §5.3).

It stops ``SELF_STOP_S`` (2 min) before the job's time limit (``CI_JOB_TIMEOUT``): the review carries on in
the service, the job exits 2 with "still running", and **Retry** applies the verdict (the same commit reuses
it).

Exit codes: 0 pass, 1 block (gate check only), 2 system error — including an unreachable service.
"""

import argparse
import asyncio
from collections.abc import Mapping
from typing import Any, TextIO

import httpx

from ai_review.adapters.config.env import Environment
from ai_review.application.user_messages import failure_message
from ai_review.ci_job import EXIT_BLOCK, EXIT_ERROR, EXIT_OK, SELF_STOP_S
from ai_review.domain.failures import Failure, FailureKind
from ai_review.ports.clock import Clock

POLL_WAIT_S = 30
ATTEMPTS = (
    3  # connection errors and 5xx: tried this often, with a pause, before the service counts as unreachable
)
EXIT_BY_OUTCOME = {"pass": EXIT_OK, "block": EXIT_BLOCK, "error": EXIT_ERROR}


def add_parser(commands: Any) -> None:
    submit = commands.add_parser(
        "submit",
        help="Ask the AI review service for a gate check or an on-demand review (Tier 2).",
        description="Tier 2 CI client. Defaults come from GitLab's CI variables; the ID token from "
        "AI_REVIEW_ID_TOKEN, the service from AI_REVIEW_SERVICE_URL.",
        epilog="Exit codes: 0 pass, 1 block, 2 system error, e.g. the service is unreachable (the pipeline "
        "passes with a warning).",
    )
    submit.add_argument("--project", help="Target project id; default: CI_MERGE_REQUEST_PROJECT_ID.")
    submit.add_argument("--mr", type=int, help="Merge request iid; default: CI_MERGE_REQUEST_IID.")
    submit.add_argument("--sha", help="The pipeline's commit; default: CI_COMMIT_SHA.")
    submit.add_argument("--on-demand", action="store_true", help="An on-demand review: never blocks.")
    submit.add_argument("--full", action="store_true", help="With --on-demand: review the whole MR.")
    submit.add_argument("--wait", action="store_true", help="Wait for the outcome (the CI jobs always do).")
    submit.add_argument(
        "--job-timeout", type=int, help="The job's time limit in seconds; default: CI_JOB_TIMEOUT."
    )


class Unreachable(Exception):
    pass


async def _call(
    http: httpx.AsyncClient, clock: Clock, method: str, url: str, **kwargs: Any
) -> httpx.Response:
    """One request, repeated on connection errors and 5xx; ``Unreachable`` when it never gets an answer."""
    last = ""
    for attempt in range(ATTEMPTS):
        try:
            response = await http.request(method, url, **kwargs)
        except httpx.HTTPError as error:
            last = type(error).__name__
        else:
            if response.status_code < 500:
                return response
            last = f"HTTP {response.status_code}"
        if attempt < ATTEMPTS - 1:
            await clock.sleep(2 * (attempt + 1))
    raise Unreachable(last)


def _problem(response: httpx.Response) -> str:
    try:
        return str(response.json().get("detail") or response.reason_phrase)
    except ValueError:
        return response.reason_phrase


async def submit_job(
    args: argparse.Namespace,
    env: Environment,
    environ: Mapping[str, str],
    out: TextIO,
    err: TextIO,
    http: httpx.AsyncClient,
    clock: Clock,
) -> int:
    service = (env.text("AI_REVIEW_SERVICE_URL") or "").rstrip("/")
    token = environ.get("AI_REVIEW_ID_TOKEN", "")
    project = args.project or environ.get("CI_MERGE_REQUEST_PROJECT_ID")
    iid = args.mr or environ.get("CI_MERGE_REQUEST_IID")
    sha = args.sha or environ.get("CI_COMMIT_SHA")
    if not token:
        print(
            "ai-review submit needs the job's ID token in AI_REVIEW_ID_TOKEN (the AI review jobs' id_tokens)",
            file=err,
        )
        return EXIT_ERROR
    if not project or not iid or not sha:
        print("ai-review submit needs the MR: --project, --mr and --sha, or the CI_* variables", file=err)
        return EXIT_ERROR
    job_timeout = args.job_timeout or (
        int(environ["CI_JOB_TIMEOUT"]) if environ.get("CI_JOB_TIMEOUT", "").isdigit() else None
    )
    stop_at = clock.monotonic_ms() + (job_timeout - SELF_STOP_S) * 1000 if job_timeout else None
    headers = {"Authorization": f"Bearer {token}"}
    job_id = environ.get("CI_JOB_ID")
    if job_id:
        headers["Idempotency-Key"] = f"job-{job_id}{'-review' if args.on_demand else ''}"
    pipeline_id = int(environ["CI_PIPELINE_ID"]) if environ.get("CI_PIPELINE_ID", "").isdigit() else None
    try:
        if args.on_demand:
            body: dict[str, Any] = {
                "project_id": int(project),
                "merge_request_iid": int(iid),
                "head_sha": sha,
                "full": args.full,
            }
            if pipeline_id is not None:
                body["pipeline_id"] = pipeline_id
            response = await _call(http, clock, "POST", f"{service}/v1/reviews", json=body, headers=headers)
        else:
            body = {"head_sha": sha, "pipeline_id": pipeline_id or 1, "job_id": int(job_id or 1)}
            url = f"{service}/v1/projects/{project}/merge-requests/{iid}/gate-checks"
            response = await _call(http, clock, "POST", url, json=body, headers=headers)
        if response.status_code >= 400:
            print(
                f"ai-review: the service refused the request ({response.status_code}): {_problem(response)}",
                file=out,
            )
            return EXIT_ERROR
        resource = response.json()
        location = f"{service}{response.headers.get('location', '')}"
        while args.wait and not _final(resource, args.on_demand):
            if stop_at is not None and clock.monotonic_ms() >= stop_at:
                detail = "the CI job's time limit is near"
                print(failure_message(Failure(kind=FailureKind.STILL_RUNNING, detail=detail)).text, file=out)
                return EXIT_ERROR
            wait = POLL_WAIT_S
            if stop_at is not None:
                wait = max(1, min(wait, (stop_at - clock.monotonic_ms()) // 1000))
            polled = await _call(
                http, clock, "GET", f"{location}?wait={wait}", headers={"Authorization": f"Bearer {token}"}
            )
            if polled.status_code >= 400:
                print(
                    f"ai-review: the service refused the request ({polled.status_code}): {_problem(polled)}",
                    file=out,
                )
                return EXIT_ERROR
            resource = polled.json()
    except Unreachable as error:
        message = failure_message(
            Failure(kind=FailureKind.SERVICE_UNREACHABLE, detail=str(error) or "no answer")
        )
        print(message.text, file=out)
        return EXIT_ERROR
    return _report(resource, args.on_demand, out)


def _final(resource: Mapping[str, Any], on_demand: bool) -> bool:
    if on_demand:
        return resource.get("status") not in ("queued", "running")
    return resource.get("status") == "finished"


def _report(resource: Mapping[str, Any], on_demand: bool, out: TextIO) -> int:
    failure = resource.get("failure") or {}
    message = resource.get("message") or failure.get("message") or ""
    if on_demand:
        status = resource.get("status", "queued")
        print(
            f"ai-review: on-demand review {status} — {message or 'its result will appear in the MR.'}",
            file=out,
        )
        return EXIT_ERROR if status == "failed" else EXIT_OK
    outcome = resource.get("outcome")
    decision = resource.get("decision") or "waiting"
    print(f"ai-review: {decision} — {message or 'the outcome will appear in the MR.'}", file=out)
    if outcome is None:  # not waited for
        return EXIT_OK
    return EXIT_BY_OUTCOME.get(str(outcome), EXIT_ERROR)


def run_submit(
    args: argparse.Namespace,
    env: Environment,
    environ: Mapping[str, str],
    out: TextIO,
    err: TextIO,
    http: httpx.AsyncClient | None,
    clock: Clock,
) -> int:
    async def go() -> int:
        if http is not None:
            return await submit_job(args, env, environ, out, err, http, clock)
        async with httpx.AsyncClient(timeout=httpx.Timeout(30, read=POLL_WAIT_S + 30)) as own:
            return await submit_job(args, env, environ, out, err, own, clock)

    return asyncio.run(go())
