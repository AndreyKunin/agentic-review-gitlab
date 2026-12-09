"""The make targets that build and deploy: their commands, their parameters from .env.local, the command line
and the environment, and that every parameter is in the template .env.example and, for CI, .gitlab-ci.yml.
The Makefile is read with ``make -n``, where make is installed; ci/image-ci.sh runs with stand-ins for
BuildKit and Trivy.
"""

import os
import re
import shutil
import stat
import subprocess
import tomllib
from pathlib import Path
from typing import Any, cast

import pytest
import yaml

REPO = Path(__file__).resolve().parents[2]
MAKE = shutil.which("make")
needs_make = pytest.mark.skipif(MAKE is None, reason="make is not installed")

FULL = {
    "IMAGE_NAME": "ai-review",
    "IMAGE_TAG": "9.9.9",
    "IMAGE_REGISTRY": "",
    "TRIVY_IMAGE": "aquasec/trivy:0.0.1",
    "DEPLOY_IMAGE": "",
    "DEFAULTS_FILE": "/srv/defaults.yaml",
    "MODEL_ADAPTER": "openai",
    "MODEL_NAME": "gpt-x",
    "VERIFIER_MODEL": "",
    "MODEL_REGION": "",
    "MODEL_ENDPOINT_HOST": "",
    "MODEL_CONTEXT_WINDOW": "",
    "COMPOSE_DIR": "/srv/compose",
    "AI_REVIEW_HOST_PORT": "",
    "HELM": "helm",
    "HELM_RELEASE": "rel",
    "HELM_NAMESPACE": "ns",
    "HELM_VALUES": "/srv/values.yaml",
    "ADMIN_ENV_FILE": "/srv/admin.env",
    "ADMIN_WORK_DIR": "/srv/work",
    "HOST_USER": "1000:1000",
}

EXPECTED = {
    "image": [
        "docker build --pull --no-cache --target runtime -t ai-review:9.9.9 .",
        "echo built ai-review:9.9.9",
    ],
    "image-scan": [
        "docker run --rm -v /var/run/docker.sock:/var/run/docker.sock aquasec/trivy:0.0.1 image --quiet "
        "--severity HIGH,CRITICAL --ignore-unfixed --exit-code 1 ai-review:9.9.9"
    ],
    "image-ci": ["sh ci/image-ci.sh ai-review:9.9.9 aquasec/trivy:0.0.1"],
    "defaults-file": [
        "docker run --rm --user 1000:1000 -v /srv/:/out ai-review:9.9.9 ai-review config init "
        "--adapter openai --model gpt-x --output /out/defaults.yaml"
    ],
    "config-validate": [
        "docker run --rm -v /srv/defaults.yaml:/defaults.yaml:ro ai-review:9.9.9 ai-review config validate "
        "/defaults.yaml"
    ],
    "compose-up": [
        "env AI_REVIEW_IMAGE=ai-review:9.9.9 docker compose -f /srv/compose/compose.yaml up -d --wait"
    ],
    "compose-down": ["env AI_REVIEW_IMAGE=ai-review:9.9.9 docker compose -f /srv/compose/compose.yaml down"],
    "compose-check": [
        "env AI_REVIEW_IMAGE=ai-review:9.9.9 docker compose -f /srv/compose/compose.yaml exec ai-review "
        "ai-review secrets check"
    ],
    "helm-deploy": [
        "helm upgrade --install rel deploy/helm/ai-review --namespace ns --values /srv/values.yaml"
    ],
    "helm-uninstall": ["helm uninstall rel --namespace ns"],
}

# what each target cannot do without
REQUIRED = {
    "image": ["IMAGE_NAME", "IMAGE_TAG"],
    "image-scan": ["IMAGE_NAME", "IMAGE_TAG", "TRIVY_IMAGE"],
    "image-push": ["IMAGE_NAME", "IMAGE_TAG", "IMAGE_REGISTRY"],
    "image-ci": ["IMAGE_NAME", "IMAGE_TAG", "TRIVY_IMAGE"],
    "defaults-file": ["DEFAULTS_FILE", "MODEL_ADAPTER", "MODEL_NAME", "HOST_USER", "IMAGE_NAME", "IMAGE_TAG"],
    "config-validate": ["DEFAULTS_FILE", "IMAGE_NAME", "IMAGE_TAG"],
    "compose-up": ["COMPOSE_DIR", "IMAGE_NAME", "IMAGE_TAG"],
    "compose-down": ["COMPOSE_DIR"],
    "compose-check": ["COMPOSE_DIR"],
    "compose": ["ARGS", "COMPOSE_DIR"],
    "helm-deploy": ["HELM", "HELM_RELEASE", "HELM_NAMESPACE", "HELM_VALUES"],
    "helm-uninstall": ["HELM", "HELM_RELEASE", "HELM_NAMESPACE"],
    "admin": ["ARGS", "ADMIN_ENV_FILE", "ADMIN_WORK_DIR", "HOST_USER"],
}


def _params_in(path: Path) -> dict[str, str]:
    found = {}
    for line in path.read_bytes().decode().splitlines():
        if line and not line.startswith("#"):
            name, _, value = line.partition("=")
            found[name] = value
    return found


def _env_file(tmp_path: Path, values: dict[str, str]) -> Path:
    path = tmp_path / "params.env"
    path.write_bytes("".join(f"{k}={v}\n" for k, v in values.items()).encode())
    return path


def _make(
    target: str,
    *variables: str,
    env_file: Path | None = None,
    environ: dict[str, str] | None = None,
    os_name: str = "Linux",
) -> subprocess.CompletedProcess[str]:
    """``make -n`` with no parameter from the real environment or the developer's .env.local."""
    assert MAKE is not None
    clean = {k: v for k, v in os.environ.items() if k not in FULL and k not in ("ARGS", "WSL_DISTRO", "UV")}
    missing = REPO / "tests" / "no-such-env-file"
    return subprocess.run(
        [
            MAKE,
            "-s",
            "-n",
            "-C",
            str(REPO),
            target,
            f"OS={os_name}",
            f"MAKE_ENV_FILE={env_file or missing}",
            *variables,
        ],
        capture_output=True,
        text=True,
        timeout=60,
        env={**clean, **(environ or {})},
    )


def _lines(result: subprocess.CompletedProcess[str]) -> list[str]:
    assert result.returncode == 0, result.stderr
    return [line.strip() for line in result.stdout.splitlines() if line.strip()]


# ── commands ─────────────────────────────────────────────────────────────────


@needs_make
@pytest.mark.parametrize("target", list(EXPECTED))
def test_each_target_runs_its_command_with_the_parameters_of_the_file(tmp_path: Path, target: str) -> None:
    assert _lines(_make(target, env_file=_env_file(tmp_path, FULL))) == EXPECTED[target]


@needs_make
def test_image_push_tags_into_the_registry_and_pushes(tmp_path: Path) -> None:
    lines = _lines(
        _make("image-push", env_file=_env_file(tmp_path, {**FULL, "IMAGE_REGISTRY": "reg.test/p"}))
    )
    assert lines == [
        "docker tag ai-review:9.9.9 reg.test/p/ai-review:9.9.9",
        "docker push reg.test/p/ai-review:9.9.9",
        "echo pushed reg.test/p/ai-review:9.9.9",
    ]


@needs_make
@pytest.mark.parametrize(
    ("extra", "options"),
    [
        ({"VERIFIER_MODEL": "gpt-y"}, "--verifier-model gpt-y "),
        ({"MODEL_ADAPTER": "bedrock", "MODEL_REGION": "eu-central-1"}, "--region eu-central-1 "),
        ({"MODEL_ADAPTER": "vertex", "MODEL_REGION": "global"}, "--region global "),
        (
            {
                "MODEL_ADAPTER": "openai_compatible",
                "MODEL_ENDPOINT_HOST": "vllm.lan",
                "MODEL_CONTEXT_WINDOW": "131072",
            },
            "--endpoint-host vllm.lan --context-window 131072 ",
        ),
    ],
    ids=["verifier", "bedrock", "vertex", "openai-compatible"],
)
def test_defaults_file_passes_only_the_options_that_are_set(
    tmp_path: Path, extra: dict[str, str], options: str
) -> None:
    (line,) = _lines(_make("defaults-file", env_file=_env_file(tmp_path, {**FULL, **extra})))
    adapter = extra.get("MODEL_ADAPTER", "openai")
    assert line.endswith(
        f"config init --adapter {adapter} --model gpt-x {options}--output /out/defaults.yaml"
    ), line


@needs_make
def test_admin_passes_its_arguments_to_the_cli(tmp_path: Path) -> None:
    lines = _lines(_make("admin", "ARGS=configuration get", env_file=_env_file(tmp_path, FULL)))
    assert lines == [
        "docker run --rm --network host --env-file /srv/admin.env --user 1000:1000 -v /srv/work:/w -w /w "
        "ai-review:9.9.9 ai-review admin configuration get"
    ]


@needs_make
def test_compose_runs_any_command_with_the_image_set(tmp_path: Path) -> None:
    lines = _lines(_make("compose", "ARGS=restart ai-review", env_file=_env_file(tmp_path, FULL)))
    assert lines == [
        "env AI_REVIEW_IMAGE=ai-review:9.9.9 docker compose -f /srv/compose/compose.yaml restart ai-review"
    ]


@needs_make
@pytest.mark.parametrize(
    ("extra", "image"),
    [
        ({}, "ai-review:9.9.9"),
        ({"IMAGE_REGISTRY": "reg.test/p"}, "reg.test/p/ai-review:9.9.9"),
        (
            {"IMAGE_REGISTRY": "reg.test/p", "DEPLOY_IMAGE": "reg.test/p/ai-review@sha256:ab"},
            "reg.test/p/ai-review@sha256:ab",
        ),
    ],
    ids=["local", "registry", "pinned"],
)
def test_a_deployment_runs_the_pinned_image_else_the_registry_s_else_the_local_one(
    tmp_path: Path, extra: dict[str, str], image: str
) -> None:
    (line,) = _lines(_make("compose-up", env_file=_env_file(tmp_path, {**FULL, **extra})))
    assert line.startswith(f"env AI_REVIEW_IMAGE={image} docker compose"), line


@needs_make
def test_a_pinned_image_needs_no_image_name(tmp_path: Path) -> None:
    values = {**FULL, "IMAGE_NAME": "", "IMAGE_TAG": "", "DEPLOY_IMAGE": "reg.test/x@sha256:ab"}
    (line,) = _lines(_make("compose-down", env_file=_env_file(tmp_path, values)))
    assert "AI_REVIEW_IMAGE=reg.test/x@sha256:ab" in line


@needs_make
def test_the_host_port_is_passed_to_compose_only_when_set(tmp_path: Path) -> None:
    (line,) = _lines(
        _make("compose-up", env_file=_env_file(tmp_path, {**FULL, "AI_REVIEW_HOST_PORT": "8090"}))
    )
    assert "AI_REVIEW_HOST_PORT=8090 docker compose" in line
    (line,) = _lines(_make("compose-up", env_file=_env_file(tmp_path, FULL)))
    assert "AI_REVIEW_HOST_PORT" not in line


@needs_make
@pytest.mark.parametrize(
    ("extra", "flags"),
    [
        ({}, ""),
        (
            {"IMAGE_REGISTRY": "reg.test/p"},
            " --set image.repository=reg.test/p/ai-review --set image.tag=9.9.9",
        ),
        ({"IMAGE_REGISTRY": "reg.test/p", "DEPLOY_IMAGE": "reg.test/p/ai-review@sha256:ab"}, ""),
    ],
    ids=["values-file-only", "registry", "pinned-in-the-values-file"],
)
def test_helm_sets_the_image_from_the_registry_unless_a_digest_is_pinned(
    tmp_path: Path, extra: dict[str, str], flags: str
) -> None:
    (line,) = _lines(_make("helm-deploy", env_file=_env_file(tmp_path, {**FULL, **extra})))
    assert line == EXPECTED["helm-deploy"][0] + flags


# ── where the parameters come from ───────────────────────────────────────────


@needs_make
@pytest.mark.parametrize(("target", "name"), [(t, n) for t, names in REQUIRED.items() for n in names])
def test_a_missing_parameter_stops_the_target_naming_it(tmp_path: Path, target: str, name: str) -> None:
    values = {**FULL, "ARGS": "report", name: ""}
    result = _make(target, env_file=_env_file(tmp_path, values))
    assert result.returncode != 0
    assert f"{name} is not set" in result.stderr and ".env.example" in result.stderr, result.stderr
    assert result.stdout.strip() == ""  # nothing ran


@needs_make
def test_the_command_line_wins_over_the_file(tmp_path: Path) -> None:
    lines = _lines(_make("image", "IMAGE_TAG=dev", env_file=_env_file(tmp_path, FULL)))
    assert lines[0].endswith("-t ai-review:dev .") and lines[1] == "echo built ai-review:dev"


@needs_make
def test_the_file_wins_over_the_environment(tmp_path: Path) -> None:
    lines = _lines(_make("image", env_file=_env_file(tmp_path, FULL), environ={"IMAGE_TAG": "from-env"}))
    assert lines[0].endswith("-t ai-review:9.9.9 .") and lines[1] == "echo built ai-review:9.9.9"


@needs_make
def test_without_a_file_the_environment_gives_the_parameters_as_in_ci() -> None:
    environ = {"IMAGE_NAME": "ai-review", "IMAGE_TAG": "1a2b3c4d", "TRIVY_IMAGE": "aquasec/trivy:0.0.1"}
    assert _lines(_make("image-ci", environ=environ)) == [
        "sh ci/image-ci.sh ai-review:1a2b3c4d aquasec/trivy:0.0.1"
    ]


@needs_make
def test_on_windows_the_docker_targets_run_in_the_wsl_distro(tmp_path: Path) -> None:
    values = {**FULL, "WSL_DISTRO": "Some-Distro"}
    line, said = _lines(_make("image", env_file=_env_file(tmp_path, values), os_name="Windows_NT"))
    assert line.endswith("wsl.exe -d Some-Distro -- " + EXPECTED["image"][0]), line
    assert said == "echo built ai-review:9.9.9"  # the message runs on the host: echo is in cmd and sh


@needs_make
def test_on_windows_a_missing_wsl_distro_stops_the_target(tmp_path: Path) -> None:
    result = _make("image", env_file=_env_file(tmp_path, FULL), os_name="Windows_NT")
    assert result.returncode != 0 and "WSL_DISTRO is not set" in result.stderr, result.stderr


@needs_make
def test_targets_without_parameters_need_no_file() -> None:
    assert _lines(_make("test-unit")) == ["uv run --locked pytest tests/unit"]


# ── documented everywhere ────────────────────────────────────────────────────


def _makefile() -> str:
    return (REPO / "Makefile").read_bytes().decode()


def _read_by_makefile() -> set[str]:
    """The parameters the Makefile reads from outside: every $(NAME) it never assigns itself."""
    text = _makefile()
    used = set(re.findall(r"\$\(([A-Z][A-Z0-9_]*)\)", text)) | {
        n for names in re.findall(r"\$\(call require,([A-Z0-9_ ]+)\)", text) for n in names.split()
    }
    assigned = set(re.findall(r"^([A-Z][A-Z0-9_]*) *[:?]?=", text, re.MULTILINE))
    built_in = {"OS", "SystemRoot", "ARGS", "UV", "MAKE_ENV_FILE"}
    return used - assigned - built_in


def test_every_parameter_the_makefile_reads_is_in_the_template_and_nothing_else() -> None:
    assert set(_params_in(REPO / ".env.example")) == _read_by_makefile()


def test_the_template_holds_no_secret_and_no_inline_comment() -> None:
    for name, value in _params_in(REPO / ".env.example").items():
        assert not re.search(r"TOKEN|SECRET|PASSWORD|_KEY$", name), name
        assert "#" not in value and value == value.strip() and '"' not in value, name


def test_the_template_s_image_tag_is_this_version() -> None:
    version = tomllib.loads((REPO / "pyproject.toml").read_bytes().decode())["project"]["version"]
    semver = re.sub(r"(\d)(a|b|rc)(\d+)$", lambda m: f"{m[1]}-{m[2]}.{m[3]}", version)
    assert _params_in(REPO / ".env.example")["IMAGE_TAG"] == semver


def test_the_parameter_file_is_ignored_by_git_and_the_template_is_not() -> None:
    def ignored(name: str) -> bool:
        return subprocess.run(["git", "check-ignore", "-q", name], cwd=REPO).returncode == 0

    assert ignored(".env.local") and not ignored(".env.example")


def _ci() -> dict[str, Any]:
    return cast(dict[str, Any], yaml.safe_load((REPO / ".gitlab-ci.yml").read_bytes()))


def test_ci_defines_every_parameter_its_make_targets_need() -> None:
    ci = _ci()
    targets = {
        word
        for job in ci.values()
        if isinstance(job, dict)
        for line in job.get("script", [])
        for word in line.split()[1:]
        if line.startswith("make ")
    }
    needed = {name for t in targets for name in REQUIRED.get(t, [])}
    assert needed == {"IMAGE_NAME", "IMAGE_TAG", "TRIVY_IMAGE"}
    for name in needed:
        variable = ci["variables"][name]
        assert variable["value"] and variable["description"], name


def test_the_project_s_own_ci_jobs_run_make_targets_only() -> None:
    ci = _ci()
    for name in ("lint", "test-unit", "product-image"):
        assert all(line.startswith("make ") for line in ci[name]["script"]), name


def test_every_ci_command_is_its_own_line_so_a_failure_stops_the_job() -> None:
    """GitLab stops a job at the first script line that fails, but not inside ``a && b`` or ``a || b``: a
    failed ``apt-get update && apt-get install make`` went on, and the job failed later: "make: command not
    found"."""
    for name, job in _ci().items():  # the jobs, default and variables: only jobs and default have scripts
        if not isinstance(job, dict):
            continue
        for key in ("before_script", "script", "after_script"):
            for line in job.get(key) or []:
                assert "&&" not in line and "||" not in line, (name, key, line)


def test_the_compose_port_can_be_moved_and_defaults_to_8080() -> None:
    compose = yaml.safe_load((REPO / "deploy" / "compose" / "compose.yaml").read_bytes())
    assert compose["services"]["ai-review"]["ports"] == ["127.0.0.1:${AI_REVIEW_HOST_PORT:-8080}:8080"]


# ── ci/image-ci.sh ───────────────────────────────────────────────────────────

BUILDCTL = """#!/bin/sh
echo "buildctl $*" >>"$FAKE_LOG"
case "$*" in
  *dest=.tools*)
    {
      echo '#!/bin/sh'
      echo 'echo "trivy $*" >>"$FAKE_LOG"'
      echo '[ "$1" = convert ] && echo TABLE'
      echo 'exit "${FAKE_TRIVY:-0}"'
    } >.tools/trivy
    chmod +x .tools/trivy ;;
esac
"""


def _image_ci(tmp_path: Path, *args: str, trivy: str = "0") -> tuple[int, str, list[str]]:
    bin_dir, work = tmp_path / "bin", tmp_path / "work"
    bin_dir.mkdir()
    work.mkdir()
    stub = bin_dir / "buildctl-daemonless.sh"
    stub.write_bytes(BUILDCTL.encode())
    stub.chmod(stub.stat().st_mode | stat.S_IEXEC)
    log = tmp_path / "log"
    env = {**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}", "FAKE_LOG": str(log),
           "FAKE_TRIVY": trivy}  # fmt: skip
    result = subprocess.run(
        ["sh", str(REPO / "ci" / "image-ci.sh"), *args], cwd=work, env=env, capture_output=True, text=True,
        timeout=60,
    )  # fmt: skip
    return (
        result.returncode,
        result.stdout + result.stderr,
        log.read_text().splitlines() if log.exists() else [],
    )


@pytest.mark.linux_only
def test_image_ci_builds_trivy_then_the_image_then_scans_it(tmp_path: Path) -> None:
    code, out, log = _image_ci(tmp_path, "ai-review:1a2b", "aquasec/trivy:0.0.1")
    assert code == 0, out
    assert [line.split()[0] for line in log] == ["buildctl", "buildctl", "trivy"]
    assert "--opt target=runtime --output type=docker,name=ai-review:1a2b,dest=image.tar" in log[1]
    assert "--input image.tar" in log[2] and "--exit-code 1" in log[2]
    assert (tmp_path / "work" / ".tools" / "Dockerfile").read_bytes() == (
        b"FROM scratch\nCOPY --from=aquasec/trivy:0.0.1 /usr/local/bin/trivy /trivy\n"
    )


@pytest.mark.linux_only
def test_image_ci_fails_on_a_vulnerability_and_prints_the_table(tmp_path: Path) -> None:
    code, out, log = _image_ci(tmp_path, "ai-review:1a2b", "aquasec/trivy:0.0.1", trivy="1")
    assert code == 1 and "TABLE" in out
    assert log[-1].startswith("trivy convert --format table trivy-report.json")


@pytest.mark.linux_only
@pytest.mark.parametrize("args", [(), ("only-one",), ("a", "b", "c")])
def test_image_ci_needs_exactly_its_two_arguments(tmp_path: Path, args: tuple[str, ...]) -> None:
    code, out, log = _image_ci(tmp_path, *args)
    assert (code, log) == (2, []) and "usage:" in out


def test_the_ci_script_has_lf_line_endings() -> None:
    assert b"\r" not in (REPO / "ci" / "image-ci.sh").read_bytes()
