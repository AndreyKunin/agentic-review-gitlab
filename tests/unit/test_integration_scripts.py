"""Entry points of the Docker levels (test plan §7, §9): `make test-functional` runs
``tests/functional/run.sh``, `make test-env-check` runs ``tests/integration/check.sh``,
`make test-integration` runs ``tests/integration/cycle.sh`` — inside the WSL distro on Windows, directly
elsewhere; and `make help`.

The scripts run with stand-ins for ``docker``, ``curl``, ``ss`` and ``ip`` on ``PATH`` (no Docker, GitLab or
network needed); the Makefile is read with ``make -n`` where make is installed.
"""

import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
INTEGRATION = REPO / "tests" / "integration"
TOKEN = "fake-admin-token-for-the-check"


def _write(path: Path, text: str) -> None:
    path.write_bytes(text.encode())
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


# ── check.sh ────────────────────────────────────────────────────────────────

DOCKER = """#!/bin/sh
case "$1" in
info)
    [ "${FAKE_DOCKER_UP:-1}" = 1 ] || exit 1
    case "$*" in
    *DockerRootDir*) echo / ;;
    *CgroupVersion*) echo 1 ;;
    esac ;;
version) echo 29.0.0 ;;
ps) printf '%s\\n' ${FAKE_CONTAINERS:-} ;;
esac
"""

CURL = """#!/bin/sh
printf '%s\\n' "$*" >>"$FAKE_LOG/curl-args"
case "$*" in
*"-K -"*) cat >>"$FAKE_LOG/curl-stdin"; echo '{"version":"19.6.2","revision":"abc"}' ;;
*) printf '%s' "${FAKE_GITLAB_CODE:-401}" ;;
esac
"""

SS = """#!/bin/sh
[ -z "${FAKE_LISTENING:-}" ] || echo "LISTEN 0 4096 0.0.0.0:$FAKE_LISTENING 0.0.0.0:*"
"""

IP = """#!/bin/sh
echo "2: eth0    inet 10.11.12.13/20 brd 10.11.15.255 scope global eth0"
"""


@pytest.fixture
def machine(tmp_path: Path) -> dict[str, str]:
    """A test machine where everything check.sh needs is there; tests take parts away."""
    bin_dir, log, credentials = tmp_path / "bin", tmp_path / "log", tmp_path / "credentials"
    for d in (bin_dir, log, credentials):
        d.mkdir()
    for name, script in {"docker": DOCKER, "curl": CURL, "ss": SS, "ip": IP}.items():
        _write(bin_dir / name, script)
    (credentials / "gitlab-root-token").write_bytes(TOKEN.encode())
    return {
        **os.environ,
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "CREDENTIALS": str(credentials),
        "FAKE_LOG": str(log),
    }


def _check(env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["sh", str(INTEGRATION / "check.sh")], env=env, capture_output=True, text=True, timeout=60
    )


def _missing(out: str) -> list[str]:
    return [line.strip() for line in out.splitlines() if line.strip().startswith("MISSING")]


@pytest.mark.linux_only
def test_a_ready_machine_passes_the_check(machine: dict[str, str]) -> None:
    result = _check(machine)
    assert result.returncode == 0, result.stdout + result.stderr
    assert _missing(result.stdout) == []
    assert "Docker 29.0.0, cgroup v1" in result.stdout
    assert "GitLab answers at http://10.11.12.13 (version 19.6.2)" in result.stdout
    assert "port 8088 free" in result.stdout
    assert "ready: sh tests/integration/setup.sh" in result.stdout


@pytest.mark.linux_only
def test_the_admin_token_reaches_curl_only_on_stdin(machine: dict[str, str]) -> None:
    result = _check(machine)
    log = Path(machine["FAKE_LOG"])
    assert result.returncode == 0, result.stdout + result.stderr
    assert TOKEN not in (log / "curl-args").read_text()  # never in a process's arguments
    assert TOKEN in (log / "curl-stdin").read_text()
    assert TOKEN not in result.stdout + result.stderr  # never printed


@pytest.mark.linux_only
def test_a_missing_admin_token_fails_the_check(machine: dict[str, str]) -> None:
    (Path(machine["CREDENTIALS"]) / "gitlab-root-token").unlink()
    result = _check(machine)
    assert result.returncode == 1
    assert len(_missing(result.stdout)) == 1 and "admin token" in _missing(result.stdout)[0]
    assert "GitLab answers at http://10.11.12.13\n" in result.stdout  # no version without the token
    assert "not ready: 1 missing" in result.stdout


@pytest.mark.linux_only
@pytest.mark.parametrize("code", ["000", "502"], ids=["down", "starting"])
def test_a_gitlab_that_does_not_answer_fails_the_check(machine: dict[str, str], code: str) -> None:
    result = _check({**machine, "FAKE_GITLAB_CODE": code})
    assert result.returncode == 1
    assert _missing(result.stdout) == [
        f"MISSING  the local GitLab at http://10.11.12.13 (HTTP {code}) — start it"
    ]


@pytest.mark.linux_only
def test_a_stopped_docker_fails_the_check(machine: dict[str, str]) -> None:
    result = _check({**machine, "FAKE_DOCKER_UP": "0"})
    assert result.returncode == 1
    assert len(_missing(result.stdout)) == 1 and "Docker" in _missing(result.stdout)[0]


@pytest.mark.linux_only
def test_the_ingress_port_taken_by_something_else_fails_the_check(machine: dict[str, str]) -> None:
    result = _check({**machine, "FAKE_LISTENING": "8088"})
    assert result.returncode == 1
    assert _missing(result.stdout) == ["MISSING  port 8088 free (the cluster's ingress needs it)"]


@pytest.mark.linux_only
def test_the_ingress_port_held_by_the_integration_cluster_is_fine(machine: dict[str, str]) -> None:
    result = _check({**machine, "FAKE_LISTENING": "8088", "FAKE_CONTAINERS": "k3d-ai-review-it-server-0"})
    assert result.returncode == 0, result.stdout
    assert "port 8088: the integration cluster's ingress" in result.stdout


@pytest.mark.linux_only
def test_a_small_machine_is_a_warning_not_a_failure(machine: dict[str, str]) -> None:
    _write(Path(machine["PATH"].split(os.pathsep)[0]) / "nproc", "#!/bin/sh\necho 2\n")
    result = _check(machine)
    assert result.returncode == 0, result.stdout
    assert "warning  CPUs: 2 (the suite passed on 8)" in result.stdout


@pytest.mark.linux_only
def test_a_missing_tool_fails_the_check(machine: dict[str, str], tmp_path: Path) -> None:
    # a PATH with the stand-ins and only the tools the script itself needs — no ss
    tools = tmp_path / "tools"
    tools.mkdir()
    for name in ("sh", "awk", "sed", "grep", "cat", "cut", "date", "dirname", "nproc", "df"):
        found = shutil.which(name)
        if found:
            (tools / name).symlink_to(found)
    bin_dir = Path(machine["PATH"].split(os.pathsep)[0])
    (bin_dir / "ss").unlink()
    result = _check({**machine, "PATH": f"{bin_dir}{os.pathsep}{tools}"})
    assert result.returncode == 1
    assert "MISSING  ss (needed by the integration scripts)" in _missing(result.stdout)


# ── cycle.sh ────────────────────────────────────────────────────────────────

STEP = """#!/bin/sh
echo "$(basename "$0") $*" >>"$FAKE_LOG"
exit "${{{code}:-0}}"
"""


def _cycle(tmp_path: Path, codes: dict[str, str], *args: str) -> tuple[int, list[str]]:
    scripts = tmp_path / "integration"
    scripts.mkdir()
    shutil.copy(INTEGRATION / "cycle.sh", scripts / "cycle.sh")
    for name in ("setup", "run", "teardown"):
        _write(scripts / f"{name}.sh", STEP.format(code=f"FAKE_{name.upper()}"))
    log = tmp_path / "log"
    env = {**os.environ, "FAKE_LOG": str(log), **codes}
    result = subprocess.run(
        ["sh", str(scripts / "cycle.sh"), *args], env=env, capture_output=True, text=True, timeout=60
    )
    return result.returncode, log.read_text().splitlines() if log.exists() else []


@pytest.mark.linux_only
def test_a_cycle_sets_up_runs_with_the_arguments_and_tears_down(tmp_path: Path) -> None:
    assert _cycle(tmp_path, {}, "-k", "e2e") == (0, ["setup.sh ", "run.sh -k e2e", "teardown.sh "])


@pytest.mark.linux_only
@pytest.mark.parametrize(
    ("codes", "status", "steps"),
    [
        ({"FAKE_SETUP": "3"}, 3, ["setup.sh", "teardown.sh"]),
        ({"FAKE_RUN": "1"}, 1, ["setup.sh", "run.sh", "teardown.sh"]),
        ({"FAKE_TEARDOWN": "1"}, 1, ["setup.sh", "run.sh", "teardown.sh"]),
        ({"FAKE_RUN": "2", "FAKE_TEARDOWN": "1"}, 2, ["setup.sh", "run.sh", "teardown.sh"]),
    ],
    ids=["setup-fails", "a-test-fails", "teardown-fails", "both-fail-the-first-counts"],
)
def test_a_cycle_always_tears_down_and_reports_the_first_failure(
    tmp_path: Path, codes: dict[str, str], status: int, steps: list[str]
) -> None:
    code, log = _cycle(tmp_path, codes)
    assert (code, [line.split()[0] for line in log]) == (status, steps)


# ── Makefile ────────────────────────────────────────────────────────────────

MAKE = shutil.which("make")
needs_make = pytest.mark.skipif(MAKE is None, reason="make is not installed")


def _dry_run(target: str, *variables: str) -> str:
    assert MAKE is not None
    result = subprocess.run(
        # never the developer's .env.local (tests/unit/test_makefile.py covers the parameter file)
        [MAKE, "-s", "-n", "-C", str(REPO), target, "MAKE_ENV_FILE=tests/no-such-env-file", *variables],
        capture_output=True,
        text=True,
        timeout=60,
        env={k: v for k, v in os.environ.items() if k != "WSL_DISTRO"},
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


# the targets that need Docker in Linux, and the script each runs there
IN_LINUX = [
    ("test-functional", "tests/functional/run.sh"),
    ("test-env-check", "tests/integration/check.sh"),
    ("test-integration", "tests/integration/cycle.sh"),
]


@needs_make
@pytest.mark.parametrize(("target", "script"), IN_LINUX)
def test_on_linux_make_runs_the_docker_levels_directly(target: str, script: str) -> None:
    assert _dry_run(target, "OS=Linux") == f"sh {script}"


@needs_make
@pytest.mark.parametrize(("target", "script"), IN_LINUX)
def test_on_windows_make_runs_the_docker_levels_in_the_wsl_distro(target: str, script: str) -> None:
    command = _dry_run(target, "OS=Windows_NT", "WSL_DISTRO=Ubuntu-22.04")
    assert command.endswith(f"wsl.exe -d Ubuntu-22.04 -- sh {script}"), command


@needs_make
def test_the_wsl_distro_can_be_chosen() -> None:
    command = _dry_run("test-integration", "OS=Windows_NT", "WSL_DISTRO=other")
    assert command.endswith("wsl.exe -d other -- sh tests/integration/cycle.sh"), command


@needs_make
def test_make_help_lists_every_target() -> None:
    """The help's lines are plain words: no character a shell (sh or cmd) would act on."""
    assert MAKE is not None
    makefile = (REPO / "Makefile").read_text(encoding="utf-8")
    phony = next(line for line in makefile.splitlines() if line.startswith(".PHONY:")).split()[1:]
    result = subprocess.run([MAKE, "-s", "-C", str(REPO), "help"], capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    listed = [line.split()[0] for line in result.stdout.splitlines() if line.strip()]
    assert sorted(listed) == sorted(t for t in phony if t != "help"), result.stdout
    lines = makefile.splitlines()
    start = lines.index("help:") + 1
    recipe = lines[start : next(i for i in range(start, len(lines)) if not lines[i].startswith("\t"))]
    assert recipe and all(line.startswith("\t@echo ") for line in recipe), recipe
    for line in recipe:
        assert not set(line) & set(";&|<>^`$()\"'"), line


def test_the_scripts_have_lf_line_endings() -> None:
    for name in ("check.sh", "cycle.sh"):
        assert b"\r" not in (INTEGRATION / name).read_bytes(), name


# ── setup.sh and the chart ───────────────────────────────────────────────────


def _chart_keys() -> dict[str, object]:
    import yaml

    chart = REPO / "deploy" / "helm" / "ai-review" / "values.yaml"
    keys: dict[str, object] = yaml.safe_load(chart.read_text(encoding="utf-8"))
    return keys


def test_every_value_setup_sh_gives_the_chart_exists_in_the_chart() -> None:
    """2026-12-13: the chart's ``seedDefaults`` became ``defaults`` (install redesign), but setup.sh still
    passed ``--set-file seedDefaults=…``; Helm ignores an unknown value, so the chart failed with "defaults is
    required" and the integration cycle never installed the service."""
    import re

    script = (INTEGRATION / "setup.sh").read_text(encoding="utf-8")
    install = script[script.index("helm upgrade --install ai-review") :].split(">/dev/null", 1)[0]
    given = re.findall(r"--set(?:-file|-string)?\s+\"?([A-Za-z][\w]*)", install)
    assert given, "setup.sh gives the chart no --set values"
    assert [key for key in given if key not in _chart_keys()] == []


def test_every_top_level_value_of_the_integration_values_exists_in_the_chart() -> None:
    """A value the chart no longer has (``admins``: the admin API was removed) is silently ignored by Helm."""
    import yaml

    values = yaml.safe_load((INTEGRATION / "service-values.yaml").read_text(encoding="utf-8"))
    assert [key for key in values if key not in _chart_keys()] == []
