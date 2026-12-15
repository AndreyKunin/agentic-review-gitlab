"""The hardened container (plan step 16 part C; design §8.1; F-SEC-19…21). Every other scenario already runs
its containers under the baseline (``harness.SANDBOX``); here the service is started with one control
missing at a time and must refuse, naming it; the image holds no setuid/setgid file; a Tier 1 job under
the baseline gets no warning."""

import subprocess

import pytest

from tests.functional.harness import SANDBOX, SERVICE_NAME, Harness


def _without(*flags: str) -> list[str]:
    """The baseline with the given flags (and their values) left out."""
    result: list[str] = []
    skip = False
    for index, part in enumerate(SANDBOX):
        if skip:
            skip = False
            continue
        if part in flags:
            skip = part != "--read-only" and index + 1 < len(SANDBOX)
            continue
        result.append(part)
    return result


CASES = {
    "root": (["--user", "0:0", *_without("--user")], "sandbox: runs as root (uid 0)"),
    "a capability": ([*SANDBOX, "--cap-add", "NET_ADMIN"], "sandbox: has Linux capabilities"),
    "privileged": ([*_without("--cap-drop"), "--privileged"], "sandbox: has Linux capabilities"),
    "privilege escalation": (_without("--security-opt"), "sandbox: may gain privileges"),
    "no seccomp": ([*SANDBOX, "--security-opt", "seccomp=unconfined"], "sandbox: runs without seccomp"),
    "a writable root": (_without("--read-only"), "sandbox: its root filesystem is writable"),
}


@pytest.mark.parametrize("case", list(CASES))
def test_f_sec_19_the_service_refuses_to_start_outside_its_sandbox(service: Harness, case: str) -> None:
    flags, message = CASES[case]
    service.start_service(sandbox=flags, wait=False)
    assert service.service_exit_code() == 2
    log = service.service_logs()
    assert message in log, log[-2000:]
    assert "secrets (" not in log  # it stopped before reading any secret


def test_f_sec_20_the_image_has_no_setuid_or_setgid_file(env: Harness) -> None:
    done = subprocess.run(
        # as root, only to look at every file of the image (the service never runs as root)
        ["docker", "run", "--rm", "--user", "0:0", "--entrypoint", "find", env.image, "/", "-xdev",
         "-perm", "/6000", "-type", "f"],
        capture_output=True, text=True, timeout=120,
    )  # fmt: skip
    assert done.returncode == 0 and done.stdout.strip() == "", done.stdout


def test_f_sec_20_the_image_has_no_package_manager(env: Harness) -> None:
    # design §8.1: no pip, no bundled wheels (plan step 18: their vendored copies were the scan's findings)
    done = subprocess.run(
        ["docker", "run", "--rm", "--user", "0:0", "--entrypoint", "sh", env.image, "-c",
         "find / -xdev \\( -name pip -o -name '*.whl' \\) -print; python -m pip --version 2>&1 || true"],
        capture_output=True, text=True, timeout=120,
    )  # fmt: skip
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "/app/.venv/bin/python: No module named pip", done.stdout


def test_f_sec_21_inside_the_baseline_nothing_is_reported(service: Harness) -> None:
    from tests.functional.test_tier2 import blocked

    blocked(service)  # the service started under the baseline and works
    logs = subprocess.run(["docker", "logs", SERVICE_NAME], capture_output=True, text=True).stderr
    assert "sandbox:" not in logs
    mr = service.mr()
    job = service.run(mr)
    assert "sandbox:" not in job.err, job.err  # Tier 1 under the baseline: no warning
