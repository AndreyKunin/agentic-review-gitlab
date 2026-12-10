"""``ai-review run`` (Tier 1, design §2, §5.5): the gate check — or an on-demand review — inside the CI job.

The installation's settings are CI/CD variables (config/variables.py). Defaults come from GitLab's predefined
CI variables: the project (``CI_MERGE_REQUEST_PROJECT_ID``), the MR (``CI_MERGE_REQUEST_IID``), the commit
(``CI_COMMIT_SHA``), the pipeline whose analyser reports are read (``CI_PROJECT_ID``, ``CI_PIPELINE_ID``),
the job's time limit (``CI_JOB_TIMEOUT``, seconds) and the review reference (``CI_JOB_ID``). In a fork MR
pipeline the job passes at once, before it reads any setting (design §3.5: Tier 1 does not run in forks, it
would have no secrets there).

The analyser reports are read from the pipeline's job artifacts in GitLab, as the Tier 2 service reads them
(application/analyser_reports.py); the jobs' ``needs: secret_detection`` (``ai_review/ci_jobs.yml``) makes
the job wait for that report.

The review has ``budget.per_review.timeout_min``, cut short by the job's time limit when that is nearer: the
review then ends ``SELF_STOP_S + PUBLISH_MARGIN_S`` (3 min) before the job's limit and publishes what it has
(partial). The job stops itself ``SELF_STOP_S`` (2 min) before its limit, so GitLab's own timeout — which
would fail the pipeline — is never reached, and anything still running ends with exit 2 (design §4.7).

Exit codes (design §5.5): 0 pass, 1 block (gate job only), 2 system error.
"""

import argparse
import asyncio
import dataclasses
import random
from collections.abc import Mapping
from pathlib import Path
from typing import Any, TextIO

import httpx

from ai_review.adapters.clock import SystemClock
from ai_review.adapters.config.env import Environment, check_model_environment
from ai_review.adapters.config.layering import (
    MrOverrides,
    effective_config,
    gate_config,
    read_project_file,
    review_config,
)
from ai_review.adapters.config.loader import ConfigInvalid
from ai_review.adapters.config.schema import DefaultsFile
from ai_review.adapters.gitlab.client import GitLabClient
from ai_review.adapters.gitlab.dry_run import DryRunGitLab
from ai_review.adapters.llm import registry
from ai_review.adapters.llm.retry import RetryingAdapter
from ai_review.adapters.state.summary_note import SummaryNoteStore
from ai_review.adapters.tools import read_only_tools
from ai_review.adapters.tools.submit_tools import SubmitTool
from ai_review.adapters.workspace.git_workspace import GitWorkspaceFactory, remove_leftovers
from ai_review.application.analyser_reports import ReportsUnavailable, fetch_reports
from ai_review.application.review_orchestrator import report_failure, run_gate_check
from ai_review.application.user_messages import failure_message, gate_message, job_time_limit_message
from ai_review.domain.failures import Failure, FailureKind
from ai_review.domain.review_state import GateOutcome
from ai_review.ports.clock import Clock
from ai_review.ports.gitlab import GitLabError, GitLabErrorKind, GitLabPort, MrRef, PipelineRef

SELF_STOP_S = 120  # stop this long before the job's time limit (design §5.5)
PUBLISH_MARGIN_S = 60  # the review's own time limit ends this much earlier still, to publish what it has
EXIT_OK, EXIT_BLOCK, EXIT_ERROR = 0, 1, 2


def add_parser(commands: Any) -> None:
    run = commands.add_parser(
        "run",
        help="Gate check (or on-demand review) of an MR, inside its CI job (Tier 1).",
        description="Review the MR in this CI job and gate the pipeline. Defaults come from GitLab's CI "
        "variables.",
        epilog="Exit codes: 0 pass, 1 block, 2 system error (the AI review job may fail with 2: "
        "the pipeline passes with a warning).",
    )
    run.add_argument("--project", help="Target project id or path; default: CI_MERGE_REQUEST_PROJECT_ID.")
    run.add_argument("--mr", type=int, help="Merge request iid; default: CI_MERGE_REQUEST_IID.")
    run.add_argument("--sha", help="The pipeline's commit; default: CI_COMMIT_SHA, else the MR's head.")
    run.add_argument(
        "--on-demand", action="store_true", help="Review without gating: never blocks, keeps the gate."
    )
    run.add_argument("--dry-run", action="store_true", help="Print the review instead of posting it.")
    run.add_argument(
        "--job-timeout",
        type=int,
        help="The job's time limit in seconds; default: CI_JOB_TIMEOUT. The job stops itself 2 minutes "
        "earlier.",
    )
    run.add_argument(
        "--pipeline",
        type=int,
        help="The pipeline whose analyser reports (secret detection, SAST, dependency scanning, Code "
        "Quality) the review reads, in the project CI_PROJECT_ID; default: CI_PIPELINE_ID.",
    )


def fork_pipeline(environ: Mapping[str, str]) -> bool:
    source = environ.get("CI_MERGE_REQUEST_SOURCE_PROJECT_ID")
    target = environ.get("CI_MERGE_REQUEST_PROJECT_ID")
    return bool(source and target and source != target)


def _pipeline(args: argparse.Namespace, environ: Mapping[str, str]) -> PipelineRef | None:
    """The pipeline whose reports the review reads: --pipeline or CI_PIPELINE_ID, in CI_PROJECT_ID."""
    given = environ.get("CI_PIPELINE_ID", "")
    pipeline = args.pipeline or (int(given) if given.isdigit() else None)
    project = environ.get("CI_PROJECT_ID", "")
    if pipeline is None or not project.isdigit():
        return None
    return PipelineRef(project_id=int(project), pipeline_id=pipeline)


async def run_job(
    args: argparse.Namespace,
    env: Environment,
    defaults: DefaultsFile,
    environ: Mapping[str, str],
    out: TextIO,
    err: TextIO,
    http: httpx.AsyncClient,
    clock: Clock | None = None,
) -> int:
    clock = clock or SystemClock()
    problems = check_model_environment(defaults, env.secrets)
    if problems:
        for problem in problems:
            print(problem, file=err)
        return EXIT_ERROR
    url, token = env.text("GITLAB_URL"), env.secret("GITLAB_API_TOKEN")
    assert url is not None and token is not None  # required for the run role
    client = GitLabClient(base_url=url, token=token, http=http, clock=clock)
    gitlab: GitLabPort = DryRunGitLab(client) if args.dry_run else client
    project = args.project or environ.get("CI_MERGE_REQUEST_PROJECT_ID") or environ.get("CI_PROJECT_ID")
    iid = args.mr or environ.get("CI_MERGE_REQUEST_IID")
    if not project or not iid:
        print("ai-review run needs the MR: --project and --mr, or the CI_MERGE_REQUEST_* variables", file=err)
        return EXIT_ERROR
    reference = f"job-{environ['CI_JOB_ID']}" if environ.get("CI_JOB_ID") else "local"
    try:
        mr_ref = MrRef(project_id=await client.project_id(str(project)), mr_iid=int(iid))
        snapshot = await gitlab.get_merge_request(mr_ref)
        name = env.text("AI_REVIEW_PROJECT_FILE") or "ai-review-rules.yaml"
        try:
            project_file, project_doc = await read_project_file(gitlab, snapshot, name)
        except ConfigInvalid as error:
            failure = Failure(kind=FailureKind.INVALID_PROJECT_FILE, detail=str(error.errors[0]))
            message = failure_message(failure, reference=reference)
            print(message.text, file=out)
            store = SummaryNoteStore(gitlab)
            loaded = await store.load(mr_ref, await gitlab.list_bot_threads(mr_ref))
            await report_failure(gitlab, mr_ref, loaded.state, message)
            return EXIT_ERROR
    except GitLabError as error:
        kind = (
            FailureKind.MISCONFIGURED
            if error.kind in (GitLabErrorKind.AUTH, GitLabErrorKind.FORBIDDEN)
            else FailureKind.GITLAB_UNAVAILABLE
        )
        print(
            failure_message(
                Failure(kind=kind, provider="GitLab", detail=error.kind.value), reference=reference
            ).text,
            file=out,
        )
        return EXIT_ERROR
    effective = effective_config(
        defaults, project_file, MrOverrides.from_mr(snapshot.labels), project_doc=project_doc
    )
    review, gate = review_config(effective), gate_config(effective)
    job_timeout = args.job_timeout or (
        int(environ["CI_JOB_TIMEOUT"]) if environ.get("CI_JOB_TIMEOUT", "").isdigit() else None
    )
    if job_timeout is not None:  # a short job shortens the review; a long one never lengthens it
        minutes = max(1, (job_timeout - SELF_STOP_S - PUBLISH_MARGIN_S) // 60)
        review = dataclasses.replace(review, timeout_min=min(review.timeout_min, minutes))
    adapter = RetryingAdapter(
        registry.create(defaults.model, env.secrets, registry.AdapterContext(http=http, clock=clock)),
        clock=clock,
        rng=random.Random(),
    )
    work_dir = Path(env.text("AI_REVIEW_WORK_DIR") or "/work")
    remove_leftovers(work_dir)
    read_token = env.secret("GITLAB_READ_TOKEN") or token
    try:  # held in memory only, as in Tier 2 (design §3.7)
        found = await fetch_reports(client, _pipeline(args, environ))
    except (ReportsUnavailable, GitLabError) as error:
        failure = (
            error.failure
            if isinstance(error, ReportsUnavailable)
            else Failure(kind=FailureKind.GITLAB_UNAVAILABLE, provider="GitLab", detail=error.kind.value)
        )
        message = failure_message(failure, reference=reference)
        print(message.text, file=out)
        loaded = await SummaryNoteStore(gitlab).load(mr_ref, await gitlab.list_bot_threads(mr_ref))
        await report_failure(gitlab, mr_ref, loaded.state, message)
        return EXIT_ERROR
    check = run_gate_check(
        gitlab=gitlab,
        store=SummaryNoteStore(gitlab),
        workspaces=GitWorkspaceFactory(gitlab_url=url, token=read_token, work_dir=work_dir),
        adapter=adapter,
        clock=clock,
        review_config=review,
        gate_config=gate,
        mr_ref=mr_ref,
        pipeline_sha=args.sha or environ.get("CI_COMMIT_SHA") or snapshot.head_sha,
        tool_factory=read_only_tools,
        submission_factory=SubmitTool,
        max_workspace_bytes=defaults.review_process.max_workspace_mb * 1024 * 1024,
        reports=found.reports,
        secret_report=found.secret_report,
        reference=reference,
        on_demand=args.on_demand,
    )
    try:
        if job_timeout is not None:
            async with asyncio.timeout(max(1, job_timeout - SELF_STOP_S)):
                result = await check
        else:
            result = await check
    except TimeoutError:
        print(job_time_limit_message(reference).text, file=out)
        return EXIT_ERROR
    print(f"ai-review: {result.decision.value} — {result.message.text}", file=out)
    if isinstance(gitlab, DryRunGitLab):
        print(gitlab.report(), file=out)
    exit_code = result.outcome.exit_code
    return EXIT_OK if args.on_demand and result.outcome is not GateOutcome.ERROR else exit_code


def fork_message() -> str:
    return gate_message("gate.fork_on_request").text
