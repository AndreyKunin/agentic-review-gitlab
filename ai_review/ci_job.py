"""``ai-review run`` (Tier 1, design §2, §5.5): the gate check — or an on-demand review — inside the CI job.

Defaults come from GitLab's predefined CI variables: the project (``CI_MERGE_REQUEST_PROJECT_ID``), the MR
(``CI_MERGE_REQUEST_IID``), the commit (``CI_COMMIT_SHA``), the job's time limit (``CI_JOB_TIMEOUT``, seconds)
and the review reference (``CI_JOB_ID``). In a fork MR pipeline the job passes at once, before it reads any
setting (design §3.5: Tier 1 does not run in forks, it would have no secrets there).

The job stops itself ``SELF_STOP_S`` (2 min) before its time limit, so GitLab's own timeout — which would
fail the pipeline — is never reached: the review's own time limit is cut to end a minute before that, so it
publishes what it has (partial), and anything still running then ends with exit 2 (design §4.7).

Exit codes (design §5.5): 0 pass, 1 block (gate job only), 2 system error.
"""

import argparse
import asyncio
import dataclasses
import json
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
from ai_review.adapters.config.loader import ConfigInvalid, builtin_defaults, read_yaml_file
from ai_review.adapters.config.schema import DefaultsFile, validate_defaults
from ai_review.adapters.gitlab.client import GitLabClient
from ai_review.adapters.gitlab.dry_run import DryRunGitLab
from ai_review.adapters.llm import registry
from ai_review.adapters.llm.retry import RetryingAdapter
from ai_review.adapters.state.summary_note import SummaryNoteStore
from ai_review.adapters.tools import read_only_tools
from ai_review.adapters.tools.submit_tools import SubmitTool
from ai_review.adapters.workspace.git_workspace import GitWorkspaceFactory, remove_leftovers
from ai_review.application.analyser_reports import parse_report
from ai_review.application.review_orchestrator import report_failure, run_gate_check
from ai_review.application.user_messages import failure_message, gate_message, job_time_limit_message
from ai_review.domain.failures import Failure, FailureKind
from ai_review.domain.review_state import GateOutcome
from ai_review.ports.clock import Clock
from ai_review.ports.gitlab import GitLabError, GitLabErrorKind, GitLabPort, MrRef
from ai_review.ports.tools import AnalyserReport

SELF_STOP_S = 120  # stop this long before the job's time limit (design §5.5)
PUBLISH_MARGIN_S = 60  # the review's own time limit ends this much earlier still, to publish what it has
SECRET_REPORT = "gl-secret-detection-report.json"
EXIT_OK, EXIT_BLOCK, EXIT_ERROR = 0, 1, 2


def add_parser(commands: Any) -> None:
    run = commands.add_parser(
        "run",
        help="Gate check (or on-demand review) of an MR, inside its CI job (Tier 1).",
        description="Review the MR in this CI job and gate the pipeline. Defaults come from GitLab's CI "
        "variables.",
        epilog="Exit codes: 0 pass, 1 block, 2 system error (the CI component lets the job fail with 2: "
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
        "--secret-report",
        type=Path,
        help=f"GitLab Secret Detection report; default: {SECRET_REPORT} if present.",
    )
    run.add_argument(
        "--report", type=Path, action="append", default=[],
        help="A further analyser report (SAST, dependency scanning, Code Quality); may be repeated.",
    )  # fmt: skip
    run.add_argument(
        "--reports-json", default="", help="Further reports as a JSON list of paths (the component's "
        "analyser_artifacts input); missing files are skipped.",
    )  # fmt: skip


def fork_pipeline(environ: Mapping[str, str]) -> bool:
    source = environ.get("CI_MERGE_REQUEST_SOURCE_PROJECT_ID")
    target = environ.get("CI_MERGE_REQUEST_PROJECT_ID")
    return bool(source and target and source != target)


def read_report(path: Path) -> AnalyserReport:
    """An analyser report file (Tier 1 reads the files the job's ``needs`` brought; Tier 2 reads GitLab)."""
    return parse_report(path.read_bytes(), path.stem)


def _secret_report(given: Path | None) -> AnalyserReport | None:
    """The secret-detection report: the given file, else the component's default name; None when missing."""
    path = given or Path(SECRET_REPORT)
    return read_report(path) if path.exists() else None


def defaults_of(env: Environment) -> DefaultsFile:
    path = env.text("AI_REVIEW_DEFAULTS_FILE")
    return validate_defaults(read_yaml_file(Path(path), source=path) if path else builtin_defaults())


def defaults_from(environ: Mapping[str, str]) -> DefaultsFile:
    """The installation's defaults.yaml, before the environment is checked (its secrets may come from a
    provider that this file names)."""
    path = environ.get("AI_REVIEW_DEFAULTS_FILE") or None
    return validate_defaults(read_yaml_file(Path(path), source=path) if path else builtin_defaults())


TIER_1_SECRETS = (
    "secrets.provider must be environment in Tier 1: the CI job reads its secrets from CI/CD variables"
)


async def run_job(
    args: argparse.Namespace,
    env: Environment,
    environ: Mapping[str, str],
    out: TextIO,
    err: TextIO,
    http: httpx.AsyncClient,
    clock: Clock | None = None,
) -> int:
    clock = clock or SystemClock()
    defaults = defaults_of(env)
    if defaults.secrets.provider != "environment":
        print(TIER_1_SECRETS, file=err)
        return EXIT_ERROR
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
    if job_timeout is not None:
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
    secret_report = _secret_report(args.secret_report)
    listed = [Path(p) for p in json.loads(args.reports_json)] if args.reports_json.strip() else []
    paths = [*args.report, *(path for path in listed if path.exists())]
    reports = [read_report(path) for path in paths] + ([secret_report] if secret_report else [])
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
        reports=reports,
        secret_report=secret_report,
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
