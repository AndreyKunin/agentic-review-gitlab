"""Entry point: builds adapters from configuration and injects them (design §3.3, §4.1).

Commands so far:

- ``ai-review config validate FILE`` — check a defaults.yaml or ai-review-rules.yaml offline.
- ``ai-review config show`` — print the effective settings from local files, or for an MR with
  ``--project P --mr N``: its project file is read from the target branch and its labels from GitLab
  (needs GITLAB_URL and GITLAB_API_TOKEN).
- ``ai-review run`` — Tier 1: the gate check (or ``--on-demand`` review) inside the MR's CI job
  (``ci_job.py``).
- ``ai-review submit`` — Tier 2: the CI client asking the service for a gate check or an on-demand review
  (``ci_client.py``).
- ``ai-review serve`` — Tier 2: the Review Service (REST API, supervisor, review processes).
- ``ai-review review-process`` — internal, not listed in the help: one Tier 2 review process, started by
  the supervisor with its job spec on standard input (``application/review_process.py``, design §4.7).
- ``ai-review question-process`` — internal, not listed: one Tier 2 question process, the same way
  (``application/question_handler.py``, plan step 15).

Exit codes of the config commands: 0 valid, 1 invalid configuration, 2 environment, GitLab or usage problem.
Exit codes of ``run``: 0 pass, 1 block, 2 system error (design §5.5).
"""

import argparse
import asyncio
import contextlib
import json
import logging
import os
import random
import shutil
import sys
import threading
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from importlib import resources
from pathlib import Path
from typing import Any, BinaryIO, Protocol, TextIO

import httpx
import uvicorn
import yaml

from ai_review import __version__, admin_client, ci_client, ci_job, logs, sandbox
from ai_review.adapters.clock import SystemClock
from ai_review.adapters.config import template
from ai_review.adapters.config.candidate import ConfigCandidateChecker
from ai_review.adapters.config.env import (
    Environment,
    EnvironmentInvalid,
    Role,
    check_model_environment,
    collect_environment,
    load_environment,
)
from ai_review.adapters.config.layering import GitLabMrSettings, MrOverrides, effective_config
from ai_review.adapters.config.loader import (
    ConfigError,
    ConfigInvalid,
    LoadedYaml,
    parse_text,
    read_yaml_file,
)
from ai_review.adapters.config.schema import (
    ADAPTERS,
    DefaultsFile,
    ProjectFile,
    model_environment_names,
    validate_defaults,
    validate_project,
)
from ai_review.adapters.config.store import ConfigFiles
from ai_review.adapters.config.variables import settings_from_variables
from ai_review.adapters.gitlab.client import GitLabClient
from ai_review.adapters.llm import registry
from ai_review.adapters.llm.retry import RetryingAdapter
from ai_review.adapters.secrets.registry import (
    child_secret_names,
    hidden_names,
    load_service_secrets,
    secret_names,
    with_secrets,
)
from ai_review.adapters.state.sqlite import SqliteStateStore
from ai_review.adapters.state.summary_note import SummaryNoteStore
from ai_review.adapters.tools import read_only_tools
from ai_review.adapters.tools.submit_tools import SubmitTool
from ai_review.adapters.workspace.git_workspace import GitWorkspaceFactory
from ai_review.application.question_handler import (
    QuestionPorts,
    QuestionRunner,
    QuestionSettings,
    QuestionSpec,
    run_question,
)
from ai_review.application.reconfigure import Reconfiguration, plan_start, start_failed, start_succeeded
from ai_review.application.retention import RetentionPolicy, run_daily
from ai_review.application.review_orchestrator import CURRENT_STEP
from ai_review.application.review_process import ChildPorts, JobSpec, encode, run_job
from ai_review.application.service import ReviewService
from ai_review.application.supervisor import (
    SubprocessLauncher,
    Supervisor,
    SupervisorSettings,
    proc_memory,
)
from ai_review.domain.secrets import SecretValue
from ai_review.http.app import create_app
from ai_review.http.auth import AdminVerifier, Authenticator, IdTokenVerifier
from ai_review.http.report import ReportSources
from ai_review.ports.config import RevisionUnavailable
from ai_review.ports.gitlab import GitLabError, MrRef
from ai_review.ports.secrets import SecretsUnavailable
from ai_review.ports.state import TokenAmounts

EXIT_OK = 0
EXIT_INVALID = 1
EXIT_ENVIRONMENT = 2


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ai-review", description="AI code review for GitLab merge requests."
    )
    parser.add_argument(
        "--version", action="version", version=f"ai-review {__version__}", help="Print the version."
    )
    commands = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    config = commands.add_parser(
        "config",
        help="Check and show configuration.",
        description="Check and show configuration.",
        epilog="Exit codes: 0 valid, 1 invalid configuration, 2 an environment, GitLab or usage problem.",
    )
    config_commands = config.add_subparsers(dest="config_command", required=True, metavar="SUBCOMMAND")

    validate = config_commands.add_parser(
        "validate",
        help="Check a defaults.yaml or ai-review-rules.yaml file.",
        description="Check a defaults.yaml or ai-review-rules.yaml file without contacting any service.",
    )
    validate.add_argument("file", type=Path, help="The file to check.")
    validate.add_argument(
        "--kind",
        choices=["defaults", "project"],
        help="What the file is; default: 'project' when its name is the project file name "
        "(AI_REVIEW_PROJECT_FILE, default ai-review-rules.yaml), else 'defaults'.",
    )

    init = config_commands.add_parser(
        "init",
        help="Write an installation's defaults.yaml for one model adapter.",
        description="Write the installation's defaults.yaml: the built-in template (which chooses no model) "
        "with a model section for the adapter and models given, and the hosts that adapter calls in "
        "network.allowed_hosts. The result is checked before it is written. Edit it afterwards as you like.",
    )
    init.add_argument("--adapter", required=True, choices=ADAPTERS, help="The model adapter.")
    init.add_argument("--model", required=True, help="The review model, as the provider names it.")
    init.add_argument("--verifier-model", help="The model that verifies findings; default: --model.")
    init.add_argument(
        "--region", help="bedrock: the AWS region; vertex: the Vertex AI location, e.g. europe-west4."
    )
    init.add_argument(
        "--endpoint-host",
        help="azure_openai and openai_compatible: the host of the endpoint their variable will hold.",
    )
    init.add_argument(
        "--context-window", type=int, help="openai_compatible: the served model's context window, in tokens."
    )
    init.add_argument(
        "--output", type=Path, help="The file to write (never overwritten); default: standard output."
    )

    show = config_commands.add_parser(
        "show",
        help="Print the effective settings of a review.",
        description="Print the effective settings: defaults, then the project file, then MR overrides. "
        "Settings name environment variables, never their values.",
    )
    show.add_argument(
        "--defaults",
        type=Path,
        help="Tier 2: the service's defaults.yaml; default: AI_REVIEW_DEFAULTS_FILE. Without either, the "
        "Tier 1 variables (AI_REVIEW_MODEL_ADAPTER …) give the settings.",
    )
    source = show.add_mutually_exclusive_group()
    source.add_argument(
        "--project-file", type=Path, help="The project's ai-review-rules.yaml; default: none."
    )
    source.add_argument(
        "--project",
        help="Project id or path (group/name) in GitLab; with --mr, read the MR's settings from GitLab.",
    )
    show.add_argument("--mr", type=int, help="Merge request iid; requires --project.")
    show.add_argument(
        "--label", action="append", default=[], help="An MR label, e.g. ai-review::skip; may be repeated."
    )
    show.add_argument("--full", action="store_true", help="As if /ai-review full was asked for.")
    ci = commands.add_parser(
        "ci",
        help="The AI review jobs' command: review in the job (Tier 1) or ask the service (Tier 2).",
        description="What the AI review jobs run (ai-review ci-template prints the jobs). With "
        "AI_REVIEW_SERVICE_URL set, this is ai-review submit --wait (Tier 2); otherwise ai-review run "
        "(Tier 1).",
        epilog="Exit codes: 0 pass, 1 block, 2 system error (the job may fail with 2: the "
        "pipeline passes with a warning).",
    )
    ci.add_argument("--on-demand", action="store_true", help="Review without gating: never blocks.")
    ci_template = commands.add_parser(
        "ci-template",
        help="Print the AI review jobs for a project's .gitlab-ci.yml.",
        description="Print the two AI review jobs (the gate job and the manual job) to paste into a "
        "project's .gitlab-ci.yml.",
    )
    ci_template.add_argument(
        "--image",
        help="The reviewer image with its image tag, written into the jobs; default: a placeholder",
    )
    deploy_files = commands.add_parser(
        "deploy-files",
        help="Write the Docker Compose bundle or the Helm chart of the service (Tier 2) into a folder.",
        description="Write the files to install the Review Service: compose (compose.yaml, "
        "service.env.example, Caddyfile.example) or helm (the chart). Never overwrites: the folder must be "
        "new or empty.",
        epilog="Exit codes: 0 written, 2 the folder is not empty or cannot be written.",
    )
    deploy_files.add_argument("kind", choices=sorted(DEPLOY_FILES), help="compose or helm.")
    deploy_files.add_argument("--output", type=Path, required=True, help="The folder to write them to.")
    ci_job.add_parser(commands)
    ci_client.add_parser(commands)
    admin_client.add_parser(commands)
    commands.add_parser(
        "serve",
        help="Run the Review Service (Tier 2).",
        description="Run the Review Service: REST API, supervisor and review processes. It refuses to start "
        "outside the hardened container (sandbox: … lines).",
        epilog="Exit codes: 0 stopped (after finishing the running steps), 2 refused to start: sandbox, "
        "configuration or secrets problem.",
    )
    # internal, started by the supervisor: they run, but are not listed (argparse shows a subcommand whose
    # help is SUPPRESS as "==SUPPRESS==", so it is taken out of the listing)
    secrets_parser = commands.add_parser(
        "secrets",
        help="Check the service's secrets (Tier 2).",
        description="Load the service's secrets with the provider defaults.yaml names (secrets.provider), "
        "as ai-review serve does at start, and print each name with ok or its problem — never a value. "
        "Run it in the service's container.",
        epilog="Exit codes: 0 every required secret is there, 2 a secret or the store has a problem.",
    )
    secrets_commands = secrets_parser.add_subparsers(
        dest="secrets_command", required=True, metavar="SUBCOMMAND"
    )
    secrets_commands.add_parser(
        "check",
        help="Load every secret the service needs and report each name.",
        description="Exit 0 when every required secret is there, 2 otherwise.",
    )
    internal = ("review-process", "question-process")
    for name in internal:
        commands.add_parser(name)
    commands._choices_actions = [a for a in commands._choices_actions if a.dest not in internal]
    return parser


CI_JOBS_PLACEHOLDER = "<reviewer image>:<image tag>"

# the installed package's copy (pyproject's force-include), or the source's deploy/ folder when run from it
DEPLOY_FILES = {"compose": ("compose", "compose"), "helm": ("helm", "helm/ai-review")}


def deploy_source(kind: str) -> Path:
    packaged_name, source_name = DEPLOY_FILES[kind]
    packaged = Path(__file__).parent / "deploy" / packaged_name
    return packaged if packaged.is_dir() else Path(__file__).resolve().parents[1] / "deploy" / source_name


def _deploy_files(args: argparse.Namespace, out: TextIO, err: TextIO) -> int:
    """``ai-review deploy-files``: the bundle or the chart, copied into a new or empty folder."""
    target: Path = args.output
    if target.exists() and (not target.is_dir() or any(target.iterdir())):
        print(f"{target} is not empty: nothing written", file=err)
        return EXIT_ENVIRONMENT
    source = deploy_source(args.kind)
    try:
        shutil.copytree(source, target, dirs_exist_ok=True)
    except OSError as error:
        print(f"ai-review deploy-files: {target}: {error.strerror or error}", file=err)
        return EXIT_ENVIRONMENT
    written = sum(1 for p in target.rglob("*") if p.is_file())
    print(f"wrote {written} files to {target}", file=out)
    return EXIT_OK


def ci_template_text(image: str | None = None) -> str:
    """The AI review jobs for a project's .gitlab-ci.yml (``ai_review/ci_jobs.yml``), the image filled in."""
    text = resources.files("ai_review").joinpath("ci_jobs.yml").read_bytes().decode()
    return text if image is None else text.replace(f"name: {CI_JOBS_PLACEHOLDER}", f"name: {image}")


def _print_errors(errors: Sequence[object], stream: TextIO) -> None:
    for error in errors:
        print(error, file=stream)


def _validate(args: argparse.Namespace, project_file_name: str, out: TextIO) -> int:
    path: Path = args.file
    kind = args.kind or ("project" if path.name == Path(project_file_name).name else "defaults")
    doc = read_yaml_file(path, source=str(path))
    if kind == "project":
        validate_project(doc)
    else:
        validate_defaults(doc)
    print(f"{path}: valid {'project file' if kind == 'project' else 'defaults file'}", file=out)
    return EXIT_OK


def _init(args: argparse.Namespace, out: TextIO, err: TextIO) -> int:
    """``ai-review config init``: the template with the chosen model, to a new file or standard output."""
    path: Path | None = args.output
    if path is not None and path.exists():
        print(f"{path} already exists: not overwritten", file=err)
        return EXIT_ENVIRONMENT
    try:
        text = template.installation_file(
            args.adapter,
            args.model,
            args.verifier_model,
            region=args.region,
            endpoint_host=args.endpoint_host,
            context_window=args.context_window,
        )
    except template.InitProblem as problem:
        print(f"ai-review config init: {problem}", file=err)
        return EXIT_ENVIRONMENT
    if path is None:
        out.write(text)
        return EXIT_OK
    path.write_bytes(text.encode())
    names = [
        name
        for _, name, _, _ in model_environment_names(
            validate_defaults(parse_text(text.encode(), str(path))).model
        )
    ]
    print(f"{path}: written for the {args.adapter} adapter, model {args.model}", file=out)
    if names:
        print(f"set before running ai-review: {', '.join(names)}", file=out)
    return EXIT_OK


async def _from_gitlab(
    args: argparse.Namespace, env: Environment, http: httpx.AsyncClient | None
) -> tuple[ProjectFile | None, LoadedYaml | None, list[str]]:
    """The MR's project file (from its target branch) and its labels."""
    if http is None:
        async with httpx.AsyncClient(timeout=30) as own:
            return await _from_gitlab(args, env, own)
    token = env.secret("GITLAB_API_TOKEN")
    url = env.text("GITLAB_URL")
    assert token is not None and url is not None  # required by Role.READ
    client = GitLabClient(base_url=url, token=token, http=http, clock=SystemClock())
    mr = await client.get_merge_request(
        MrRef(project_id=await client.project_id(str(args.project)), mr_iid=args.mr)
    )
    name = env.text("AI_REVIEW_PROJECT_FILE") or "ai-review-rules.yaml"
    raw = await client.read_repository_file(mr.target_project_id, name, mr.target_branch)
    if raw is None:
        return None, None, list(mr.labels)
    doc = parse_text(raw, f"{name}@{mr.target_branch}")
    return validate_project(doc), doc, list(mr.labels)


SHOW_NEEDS_DEFAULTS = (
    "needs the installation's settings: give --defaults FILE or set AI_REVIEW_DEFAULTS_FILE (Tier 2), or set "
    "the Tier 1 variables AI_REVIEW_MODEL_ADAPTER, AI_REVIEW_MODEL and the adapter's connection"
)


def _show(
    args: argparse.Namespace,
    env: Environment,
    environ: Mapping[str, str],
    out: TextIO,
    http: httpx.AsyncClient | None,
) -> int:
    defaults_file = env.text("AI_REVIEW_DEFAULTS_FILE")
    defaults_path: Path | None = args.defaults or (Path(defaults_file) if defaults_file else None)
    if defaults_path is not None:
        defaults = validate_defaults(read_yaml_file(defaults_path, source=str(defaults_path)))
    elif environ.get("AI_REVIEW_MODEL_ADAPTER"):
        defaults = settings_from_variables(environ, need_key=False)
    else:
        raise ConfigInvalid([ConfigError("ai-review config show", "", None, SHOW_NEEDS_DEFAULTS)])
    project: ProjectFile | None = None
    project_doc: LoadedYaml | None = None
    labels: list[str] = list(args.label)
    if args.project is not None:
        project, project_doc, mr_labels = asyncio.run(_from_gitlab(args, env, http))
        labels += mr_labels
    elif args.project_file is not None:
        project_doc = read_yaml_file(args.project_file, source=str(args.project_file))
        project = validate_project(project_doc)
    effective = effective_config(
        defaults, project, MrOverrides.from_mr(labels, full=args.full), project_doc=project_doc
    )
    print(
        yaml.safe_dump(effective.model_dump(mode="json"), sort_keys=False, allow_unicode=True),
        end="",
        file=out,
    )
    return EXIT_OK


def _run(
    args: argparse.Namespace,
    environ: Mapping[str, str],
    out: TextIO,
    err: TextIO,
    http: httpx.AsyncClient | None,
) -> int:
    if ci_job.fork_pipeline(environ):  # before any setting: a fork pipeline has no secrets (design §3.5)
        print(f"ai-review: fork — {ci_job.fork_message()}", file=out)
        return ci_job.EXIT_OK
    for message in sandbox.check(environ, strict=False).messages:  # the runner decides: warnings only
        print(message, file=err)
    try:
        env = load_environment(environ, Role.RUN)
        defaults = settings_from_variables(environ)  # Tier 1: the settings are CI/CD variables
    except EnvironmentInvalid as error:
        _print_errors(error.errors, err)
        return ci_job.EXIT_ERROR

    async def go() -> int:
        if http is not None:
            return await ci_job.run_job(args, env, defaults, environ, out, err, http)
        async with httpx.AsyncClient(timeout=httpx.Timeout(30, read=180)) as own:
            return await ci_job.run_job(args, env, defaults, environ, out, err, own)

    try:
        return asyncio.run(go())
    except ConfigInvalid as error:  # the installation's defaults.yaml
        _print_errors(error.errors, err)
        return ci_job.EXIT_ERROR


def _admin(
    args: argparse.Namespace,
    environ: Mapping[str, str],
    out: TextIO,
    err: TextIO,
    http: httpx.AsyncClient | None,
) -> int:
    """``ai-review admin …`` on an operator's machine (design §5.4, §8.4)."""
    try:
        load_environment(environ, Role.ADMIN)
    except EnvironmentInvalid as error:
        _print_errors(error.errors, err)
        return admin_client.EXIT_ERROR

    async def go() -> int:
        if http is not None:
            return await admin_client.run_admin(args, environ, out, http)
        async with httpx.AsyncClient(timeout=httpx.Timeout(30, read=120)) as own:
            return await admin_client.run_admin(args, environ, out, own)

    try:
        return asyncio.run(go())
    except admin_client.AdminError as error:
        print(f"ai-review admin: {error}", file=err)
        return error.code


def main(
    argv: Sequence[str] | None = None,
    *,
    environ: Mapping[str, str] | None = None,
    out: TextIO | None = None,
    err: TextIO | None = None,
    http: httpx.AsyncClient | None = None,
) -> int:
    out = out or sys.stdout
    err = err or sys.stderr
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "ci-template":
        out.write(ci_template_text(args.image))
        return EXIT_OK
    if args.command == "deploy-files":
        return _deploy_files(args, out, err)
    if args.command == "ci":  # the jobs' one command: the tier follows AI_REVIEW_SERVICE_URL
        tier_2 = bool(collect_environment(environ).get("AI_REVIEW_SERVICE_URL"))
        command = ["submit", "--wait"] if tier_2 else ["run"]
        command += ["--on-demand"] if args.on_demand else []
        return main(command, environ=environ, out=out, err=err, http=http)
    if args.command in (
        "run",
        "submit",
        "admin",
        "secrets",
    ):  # people read these lines in a job log or terminal; a Tier 1 review shows its steps (INFO)
        level = "INFO" if args.command == "run" else "WARNING"
        logs.configure(collect_environment(environ), stream=err, json_lines=False, default_level=level)
        logs.protect_environment(collect_environment(environ))
    if args.command == "run":
        return _run(args, collect_environment(environ), out, err, http)
    if args.command == "review-process":
        return review_process_main(collect_environment(environ))
    if args.command == "question-process":
        return question_process_main(collect_environment(environ))
    if args.command == "submit":
        try:
            submit_env = load_environment(collect_environment(environ), Role.SUBMIT)
        except EnvironmentInvalid as error:
            _print_errors(error.errors, err)
            return ci_job.EXIT_ERROR
        return ci_client.run_submit(
            args, submit_env, collect_environment(environ), out, err, http, SystemClock()
        )
    if args.command == "admin":
        return _admin(args, collect_environment(environ), out, err, http)
    if args.command == "secrets":
        return secrets_check_main(collect_environment(environ), out, err)
    if args.command == "serve":
        return serve_main(collect_environment(environ))
    from_gitlab = getattr(args, "project", None) is not None
    if from_gitlab != (getattr(args, "mr", None) is not None):
        parser.error("--project and --mr go together")
    try:
        collected = collect_environment(environ)
        if getattr(args, "defaults", None) is not None:  # --defaults stands for AI_REVIEW_DEFAULTS_FILE
            collected = {**collected, "AI_REVIEW_DEFAULTS_FILE": str(args.defaults)}
        env = load_environment(collected, Role.READ if from_gitlab else Role.OFFLINE)
    except EnvironmentInvalid as error:
        _print_errors(error.errors, err)
        return EXIT_ENVIRONMENT
    try:
        if args.config_command == "validate":
            return _validate(args, env.text("AI_REVIEW_PROJECT_FILE") or "ai-review-rules.yaml", out)
        if args.config_command == "init":
            return _init(args, out, err)
        return _show(args, env, collected, out, http)
    except EnvironmentInvalid as error:  # the Tier 1 variables
        _print_errors(error.errors, err)
        return EXIT_ENVIRONMENT
    except ConfigInvalid as error:
        _print_errors(error.errors, err)
        return EXIT_INVALID
    except GitLabError as error:
        print(error, file=err)
        return EXIT_ENVIRONMENT


# ── ai-review review-process (Tier 2, internal) ──────────────────────────────


def _file_defaults(env: Environment) -> DefaultsFile:
    """The service's configuration a review or question process runs with: the service passes the active
    revision's file as AI_REVIEW_DEFAULTS_FILE, required for this role."""
    path = env.text("AI_REVIEW_DEFAULTS_FILE")
    assert path is not None  # required for Role.CHILD (config/env.py)
    return validate_defaults(read_yaml_file(Path(path), source=path))


class _Lines(Protocol):
    def readline(self) -> bytes: ...


class _FdLines:
    """Lines from a file descriptor, read with ``os.read`` — not through Python's buffered reader, whose lock
    a thread blocked in ``readline`` would hold while the interpreter shuts down, which aborts the process
    ("Fatal Python error: _enter_buffered_busy"; found by plan step 18)."""

    def __init__(self, fd: int) -> None:
        self._fd = fd
        self._buffer = bytearray()

    def readline(self) -> bytes:
        while b"\n" not in self._buffer:
            chunk = os.read(self._fd, 65_536)
            if not chunk:
                break
            self._buffer += chunk
        end = self._buffer.find(b"\n")
        end = len(self._buffer) if end < 0 else end + 1
        line = bytes(self._buffer[:end])
        del self._buffer[:end]
        return line


def _line_reader(stdin: BinaryIO) -> _Lines:
    """The process's standard input as lines: from its file descriptor when it has one (a pipe), so the
    spec and the control messages after it come from one reader and nothing read ahead is lost."""
    try:
        return _FdLines(stdin.fileno())
    except OSError, ValueError, AttributeError:  # an in-memory stream (tests)
        return stdin


class _StdioChannel:
    """The review process's pipes: messages out on standard output, control messages in on standard input.
    Standard input is read by a daemon thread, so a blocked read never keeps the process from exiting."""

    def __init__(self, stdin: _Lines, stdout: BinaryIO) -> None:
        self._stdout = stdout
        self._lines: asyncio.Queue[bytes] = asyncio.Queue()
        loop = asyncio.get_running_loop()

        def read() -> None:
            for line in iter(stdin.readline, b""):
                loop.call_soon_threadsafe(self._lines.put_nowait, line)
            loop.call_soon_threadsafe(self._lines.put_nowait, b"")

        threading.Thread(target=read, name="ai-review-stdin", daemon=True).start()

    def send(self, message: Mapping[str, Any]) -> None:
        self._stdout.write(encode(message))
        self._stdout.flush()

    async def receive(self) -> dict[str, Any] | None:
        while line := await self._lines.get():
            with contextlib.suppress(ValueError):
                found = json.loads(line)
                if isinstance(found, dict):
                    return found
        return None


def _stdio_channel(stdin: _Lines, stdout: BinaryIO) -> _StdioChannel:
    return _StdioChannel(stdin, stdout)


def _current_step() -> str | None:
    """The review step the current task is in, as the engine records it — for its log lines."""
    current = CURRENT_STEP.get()
    return current[0].value if current is not None else None


def review_process_main(
    environ: Mapping[str, str], stdin: BinaryIO | None = None, stdout: BinaryIO | None = None
) -> int:
    """One review process: the job spec is the first line of standard input (design §4.7)."""
    lines = _line_reader(stdin or sys.stdin.buffer)
    stdout = stdout or sys.stdout.buffer
    sys.stdout = sys.stderr  # nothing but protocol messages may reach standard output
    first = lines.readline()
    if not first:
        print("review-process: no job spec on standard input", file=sys.stderr)
        return EXIT_ENVIRONMENT
    try:
        spec = JobSpec.model_validate_json(first)
    except ValueError:
        print("review-process: the job spec is not valid", file=sys.stderr)
        return EXIT_ENVIRONMENT
    # its secrets come with the spec, never from the environment (design §8.8)
    secrets = {name: SecretValue(value.get_secret_value()) for name, value in spec.secrets.items()}
    logs.configure(environ, step=_current_step)
    logs.protect_environment(environ)
    logs.protect(value.reveal() for value in secrets.values())
    try:
        env = load_environment(with_secrets(environ, secrets), Role.CHILD)
    except EnvironmentInvalid as error:
        _print_errors(error.errors, sys.stderr)
        return EXIT_ENVIRONMENT
    defaults = _file_defaults(env)
    problems = check_model_environment(defaults, env.secrets)
    if problems:
        _print_errors(problems, sys.stderr)
        return EXIT_ENVIRONMENT

    async def go() -> None:
        clock = SystemClock()
        url, token = env.text("GITLAB_URL"), env.secret("GITLAB_API_TOKEN")
        assert url is not None and token is not None  # required for this role
        async with httpx.AsyncClient(timeout=httpx.Timeout(30, read=180)) as http:
            also = () if spec.pipeline is None else (spec.pipeline.project_id,)  # a fork's pipeline
            gitlab = GitLabClient(base_url=url, token=token, http=http, clock=clock).read_only(
                spec.project_id, *also
            )
            ports = ChildPorts(
                gitlab=gitlab,
                state_store=SummaryNoteStore(gitlab),
                workspaces=GitWorkspaceFactory(
                    gitlab_url=url,
                    token=env.secret("GITLAB_READ_TOKEN") or token,
                    work_dir=Path(env.text("AI_REVIEW_WORK_DIR") or "/work"),
                ),
                adapter=RetryingAdapter(
                    registry.create(
                        defaults.model, env.secrets, registry.AdapterContext(http=http, clock=clock)
                    ),
                    clock=clock,
                    rng=random.Random(),
                ),
                clock=clock,
                tool_factory=read_only_tools,
                submission_factory=SubmitTool,
            )
            with logs.bound(review_id=spec.review_id, project=spec.project_id, mr=spec.mr_iid):
                await run_job(spec, ports, _stdio_channel(lines, stdout))

    asyncio.run(go())
    return EXIT_OK


def question_process_main(
    environ: Mapping[str, str], stdin: BinaryIO | None = None, stdout: BinaryIO | None = None
) -> int:
    """One question process: the question spec is the first line of standard input (plan step 15)."""
    lines = _line_reader(stdin or sys.stdin.buffer)
    stdout = stdout or sys.stdout.buffer
    sys.stdout = sys.stderr  # nothing but protocol messages may reach standard output
    first = lines.readline()
    if not first:
        print("question-process: no question spec on standard input", file=sys.stderr)
        return EXIT_ENVIRONMENT
    try:
        spec = QuestionSpec.model_validate_json(first)
    except ValueError:
        print("question-process: the question spec is not valid", file=sys.stderr)
        return EXIT_ENVIRONMENT
    # its secrets come with the spec, never from the environment (design §8.8)
    secrets = {name: SecretValue(value.get_secret_value()) for name, value in spec.secrets.items()}
    logs.configure(environ)
    logs.protect_environment(environ)
    logs.protect(value.reveal() for value in secrets.values())
    try:
        env = load_environment(with_secrets(environ, secrets), Role.CHILD)
    except EnvironmentInvalid as error:
        _print_errors(error.errors, sys.stderr)
        return EXIT_ENVIRONMENT
    defaults = _file_defaults(env)
    problems = check_model_environment(defaults, env.secrets)
    if problems:
        _print_errors(problems, sys.stderr)
        return EXIT_ENVIRONMENT

    async def go() -> None:
        clock = SystemClock()
        url, token = env.text("GITLAB_URL"), env.secret("GITLAB_API_TOKEN")
        assert url is not None and token is not None  # required for this role
        async with httpx.AsyncClient(timeout=httpx.Timeout(30, read=180)) as http:
            also = () if spec.pipeline is None else (spec.pipeline.project_id,)  # a fork's pipeline
            gitlab = GitLabClient(base_url=url, token=token, http=http, clock=clock).read_only(
                spec.project_id, *also
            )
            ports = QuestionPorts(
                gitlab=gitlab,
                workspaces=GitWorkspaceFactory(
                    gitlab_url=url,
                    token=env.secret("GITLAB_READ_TOKEN") or token,
                    work_dir=Path(env.text("AI_REVIEW_WORK_DIR") or "/work"),
                ),
                adapter=RetryingAdapter(
                    registry.create(
                        defaults.model, env.secrets, registry.AdapterContext(http=http, clock=clock)
                    ),
                    clock=clock,
                    rng=random.Random(),
                ),
                clock=clock,
                tool_factory=read_only_tools,
                submission_factory=SubmitTool,
            )
            with logs.bound(step="question", project=spec.project_id, mr=spec.mr_iid):
                await run_question(spec, ports, _stdio_channel(lines, stdout))

    asyncio.run(go())
    return EXIT_OK


# ── ai-review serve (Tier 2) ─────────────────────────────────────────────────


class _Server(uvicorn.Server):
    """Uvicorn without its own signal handling: SIGTERM drains the supervisor first (design §3.7 Shutdown)."""

    @contextlib.contextmanager
    def capture_signals(self) -> Iterator[None]:
        yield


RESTART = -1  # _serve's answer when a new configuration was submitted: re-execute in place (design §5.4)


SEED_MISSING = (
    "AI_REVIEW_DEFAULTS_FILE is not set: the service needs the installation's defaults.yaml, which chooses "
    "the model adapter — there is no default"
)


def _seed(environ: Mapping[str, str]) -> bytes:
    """The seed defaults.yaml, AI_REVIEW_DEFAULTS_FILE (design §9.1). Required: the built-in file is a
    template that chooses no model."""
    path = environ.get("AI_REVIEW_DEFAULTS_FILE") or None
    if path is None:
        raise RevisionUnavailable(SEED_MISSING)
    return Path(path).read_bytes()


def _data_dir(environ: Mapping[str, str]) -> Path:
    return Path(environ.get("AI_REVIEW_DATA_DIR") or "/data")


@dataclass
class _Prepared:
    """What one start needs from a configuration revision: its settings, its secrets, the environment."""

    defaults: DefaultsFile
    secrets: dict[str, SecretValue]
    env: Environment


async def _prepare(environ: Mapping[str, str], content: bytes) -> _Prepared | list[str]:
    """Start-up with ``content``: validated, its secrets from its provider, the environment checked — or
    every problem (never a value)."""
    try:
        defaults = validate_defaults(parse_text(content, "defaults.yaml"))
    except ConfigInvalid as error:
        return [str(e) for e in error.errors]
    try:
        secrets = await load_service_secrets(defaults, environ)
    except SecretsUnavailable as error:
        return [f"secrets ({error.provider}): {p}" for p in error.problems]
    try:
        env = load_environment(with_secrets(environ, secrets), Role.SERVE)
    except EnvironmentInvalid as error:
        return [str(e) for e in error.errors]
    problems = check_model_environment(defaults, env.secrets)
    if problems:
        return [str(e) for e in problems]
    return _Prepared(defaults, secrets, env)


async def _active_content(environ: Mapping[str, str]) -> bytes:
    """The configuration the service runs with: the active revision on the volume, else the seed."""
    database = _data_dir(environ) / "ai-review.db"
    if database.exists():
        async with SqliteStateStore(database) as store:
            for revision in await store.config_revisions():
                if revision.status.value == "active":
                    return ConfigFiles(_data_dir(environ)).read(revision.revision, revision.content_sha256)
    return _seed(environ)


def secrets_check_main(environ: Mapping[str, str], out: TextIO, err: TextIO) -> int:
    """``ai-review secrets check``: load the service's secrets as ``serve`` would, with the configuration it
    runs with; print each name and ok — never a value."""

    async def go() -> int:
        try:
            defaults = validate_defaults(parse_text(await _active_content(environ), "defaults.yaml"))
        except (ConfigInvalid, RevisionUnavailable) as error:
            print(error, file=err)
            return EXIT_ENVIRONMENT
        try:
            secrets = await load_service_secrets(defaults, environ)
        except SecretsUnavailable as error:
            for problem in error.problems:
                print(f"secrets ({error.provider}): {problem}", file=err)
            return EXIT_ENVIRONMENT
        required, optional = secret_names(defaults)
        for name in (*required, *optional):
            state = "ok" if name in secrets else "not set (optional)"
            print(f"secrets ({defaults.secrets.provider}): {name} {state}", file=out)
        return EXIT_OK

    return asyncio.run(go())


def serve_main(environ: Mapping[str, str]) -> int:
    """The Review Service: REST API, supervisor and one process per running review. After a configuration
    change it re-executes itself in place (same container, same PID) and starts with the new revision."""
    # the hardened container first: no secret is read outside it (design §8.1, plan step 16 part C)
    verdict = sandbox.check(environ, strict=True)
    for message in verdict.messages:
        print(message, file=sys.stderr)
    if not verdict.allowed:
        return EXIT_ENVIRONMENT
    logs.configure(environ)
    logs.protect_environment(environ)
    code = asyncio.run(_serve(environ))
    if code == RESTART:
        logging.getLogger("ai_review.serve").info("restarting with the new configuration")
        sys.stdout.flush()
        sys.stderr.flush()
        os.execv(sys.executable, [sys.executable, "-m", "ai_review.cli", "serve"])  # pragma: no cover
    return code


async def _serve(environ: Mapping[str, str]) -> int:
    data = _data_dir(environ)
    async with SqliteStateStore(data / "ai-review.db", backup_dir=data / "backups") as store:
        files = ConfigFiles(data)
        try:
            plan = await plan_start(store, files, _seed(environ))
        except RevisionUnavailable as error:  # a revision's file, or no seed at all
            print(f"configuration: {error}", file=sys.stderr)
            return EXIT_ENVIRONMENT
        while True:
            prepared = await _prepare(environ, plan.content)
            if isinstance(prepared, _Prepared):
                break
            for problem in prepared:
                print(f"configuration revision {plan.revision}: {problem}", file=sys.stderr)
            fallback = await start_failed(store, files, plan, prepared)
            if fallback is None:
                return EXIT_ENVIRONMENT
            print(f"configuration revision {plan.revision} rejected; starting with revision "
                  f"{fallback.revision}", file=sys.stderr)  # fmt: skip
            plan = fallback
        await start_succeeded(store, plan)
        return await _run_service(environ, store, files, plan.revision, prepared)


async def _run_service(
    environ: Mapping[str, str],
    store: SqliteStateStore,
    files: ConfigFiles,
    revision: int,
    prepared: _Prepared,
) -> int:
    defaults, service_secrets, env = prepared.defaults, prepared.secrets, prepared.env
    logs.protect(value.reveal() for value in service_secrets.values())  # from its provider (design §8.8)
    clock = SystemClock()
    url, token = env.text("GITLAB_URL"), env.secret("GITLAB_API_TOKEN")
    secret = env.secret("GITLAB_WEBHOOK_SECRET")
    assert url is not None and token is not None and secret is not None  # required for this role
    work = Path(env.text("AI_REVIEW_WORK_DIR") or "/work")
    admins = frozenset(
        name.strip() for name in (env.text("AI_REVIEW_ADMINS") or "").split(",") if name.strip()
    )
    async with httpx.AsyncClient(timeout=httpx.Timeout(30, read=180)) as http:
        gitlab = GitLabClient(base_url=url, token=token, http=http, clock=clock)
        settings = GitLabMrSettings(
            defaults,
            gitlab,
            config_revision=revision,
            project_file_name=env.text("AI_REVIEW_PROJECT_FILE") or "ai-review-rules.yaml",
        )
        mr_state = SummaryNoteStore(gitlab)
        workspace_bytes = defaults.review_process.max_workspace_mb * 1024 * 1024
        service = ReviewService(
            store=store,
            gitlab=gitlab,
            mr_state=mr_state,
            settings=settings,
            max_workspace_bytes=workspace_bytes,
        )
        daily = defaults.budget.daily
        daily_limit = TokenAmounts(daily.max_input_tokens, daily.max_output_tokens)
        hidden = hidden_names(defaults)
        child_secrets = {n: v for n, v in service_secrets.items() if n in child_secret_names(defaults)}
        # the processes connect to the model of the revision the service runs with, not the seed's
        active = {"AI_REVIEW_DEFAULTS_FILE": str(files.path(revision))}
        questions = QuestionRunner(
            store=store,
            gitlab=gitlab,
            preparer=service,
            launcher=SubprocessLauncher(
                [sys.executable, "-m", "ai_review.cli", "question-process"], extra_env=active, hidden=hidden
            ),
            settings=QuestionSettings(
                max_questions=defaults.concurrency.max_questions,
                max_memory_bytes=defaults.review_process.max_memory_mb * 1024 * 1024,
                max_workspace_bytes=workspace_bytes,
                work_dir=work,
                daily_limit=daily_limit,
                resets_at=daily.resets_at,
                child_secrets=child_secrets,
            ),
            now=lambda: datetime.now(UTC),
            memory_of=proc_memory,
        )
        supervisor = Supervisor(
            store=store,
            gitlab=gitlab,
            mr_state=mr_state,
            launcher=SubprocessLauncher(extra_env=active, hidden=hidden),
            deciders=service,
            settings=SupervisorSettings(
                max_reviews=defaults.concurrency.max_reviews,
                max_memory_bytes=defaults.review_process.max_memory_mb * 1024 * 1024,
                max_workspace_bytes=workspace_bytes,
                work_dir=work,
                daily_limit=daily_limit,
                resets_at=daily.resets_at,
                child_secrets=child_secrets,
            ),
            now=lambda: datetime.now(UTC),
            questions=questions,
            on_mr_activity=service.touch,
        )
        service.notify = supervisor.notify
        auth = Authenticator(
            ci=IdTokenVerifier(
                gitlab_url=url,
                issuer=env.text("AI_REVIEW_OIDC_ISSUER"),
                audience=env.text("AI_REVIEW_OIDC_AUDIENCE") or "ai-review",
                http=http,
            ),
            admin=AdminVerifier(gitlab=gitlab, admins=admins),
            webhook_secret=secret,
        )
        restart: list[bool] = []

        def reconfigured() -> None:  # a new revision is pending: drain at a step boundary, then re-execute
            restart.append(True)
            supervisor.request_drain()

        reconfiguration = Reconfiguration(
            store=store,
            files=files,
            checker=ConfigCandidateChecker(environ, http=http, clock=clock),
            restart=reconfigured,
        )
        started: list[bool] = []
        kept = defaults.retention
        policy = RetentionPolicy(kept.review_details_days, kept.review_records_days, kept.backups_kept)
        service_app = create_app(
            service=service,
            store=store,
            auth=auth,
            ready=lambda: bool(started) and not supervisor.draining,
            draining=lambda: supervisor.draining,
            reconfiguration=reconfiguration,
            report=ReportSources(gitlab=gitlab, mr_state=mr_state, policy=policy),
        )
        await supervisor.start()
        started.append(True)
        supervisor.install_signal_handlers()
        server = _Server(
            uvicorn.Config(
                service_app.app,
                host="0.0.0.0",
                port=int(env.text("PORT") or 8080),
                log_level=(env.text("LOG_LEVEL") or "INFO").lower(),
                log_config=None,  # its lines go through our handler: JSON and redacted (design §3.7)
                lifespan="off",
            )
        )
        loop_task = asyncio.create_task(supervisor.run())
        # /ai-review comments not handled yet (a restart, GitLab down): read from GitLab and handled
        comments_task = asyncio.create_task(service.run_comments(lambda: supervisor.draining))
        # housekeeping and the backup at budget.daily.resets_at (design §4.8)
        daily_task = asyncio.create_task(
            run_daily(store, policy, daily.resets_at, lambda: datetime.now(UTC), lambda: supervisor.draining)
        )
        serving = asyncio.create_task(server.serve())
        drained = asyncio.create_task(supervisor.drained.wait())
        await asyncio.wait([serving, drained], return_when=asyncio.FIRST_COMPLETED)
        server.should_exit = True
        await service_app.background.wait()
        await asyncio.gather(serving, loop_task, comments_task, daily_task, return_exceptions=True)
        drained.cancel()
        supervisor.remove_signal_handlers()
    return RESTART if restart else EXIT_OK


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
