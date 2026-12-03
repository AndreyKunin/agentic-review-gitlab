"""The container's sandbox, checked at start (plan step 16 part C; design §8.1): each control failing alone,
all passing, no /proc, the developer's escape, and Tier 1 only warning. Plus the image's user."""

import re
from pathlib import Path

import pytest

from ai_review import sandbox
from ai_review.sandbox import Facts

REPO = Path(__file__).resolve().parents[2]

# /proc/self/status and /proc/self/mountinfo of a process inside `docker run --user 10001:10001 --read-only
# --cap-drop ALL --security-opt no-new-privileges` (the fields the check reads; others left out)
GOOD_STATUS = (
    "Name:\tai-review\nUid:\t10001\t10001\t10001\t10001\n"
    "CapInh:\t0000000000000000\nCapPrm:\t0000000000000000\nCapEff:\t0000000000000000\n"
    "CapBnd:\t0000000000000000\nCapAmb:\t0000000000000000\nNoNewPrivs:\t1\nSeccomp:\t2\n"
)
GOOD_MOUNTS = (
    "1046 961 0:58 / / ro,relatime master:315 - overlay overlay rw,lowerdir=/x\n"
    "1047 1046 0:61 / /proc rw,nosuid,nodev,noexec,relatime - proc proc rw\n"
    "1050 1046 0:63 / /tmp rw,nosuid,nodev,noexec,relatime - tmpfs tmpfs rw,size=65536k\n"
)
GOOD = Facts(uid=10001, gid=10001, status=GOOD_STATUS, mounts=GOOD_MOUNTS)
DOCKER_DEFAULT_CAPS = "00000000a80425fb"  # docker's default set, without --cap-drop ALL
PRIVILEGED_CAPS = "000001ffffffffff"  # --privileged
WRITABLE_ROOT = GOOD_MOUNTS.replace("/ / ro,", "/ / rw,")
NO_CAP_LINE = GOOD_STATUS.replace("CapEff:\t0000000000000000\n", "")


def _status(**fields: str) -> str:
    text = GOOD_STATUS
    for key, value in fields.items():
        text = re.sub(rf"^{key}:\t.*$", f"{key}:\t{value}", text, flags=re.MULTILINE)
    return text


def test_a_fully_sandboxed_process_passes() -> None:
    assert sandbox.problems(GOOD) == []
    assert sandbox.check({}, strict=True, facts=lambda: GOOD) == sandbox.Verdict(True, ())


@pytest.mark.parametrize(
    ("facts", "problem"),
    [
        (Facts(uid=0, gid=10001, status=GOOD_STATUS, mounts=GOOD_MOUNTS), "runs as root (uid 0)"),
        (Facts(uid=10001, gid=0, status=GOOD_STATUS, mounts=GOOD_MOUNTS), "runs with group root (gid 0)"),
        (Facts(10001, 10001, _status(CapEff=DOCKER_DEFAULT_CAPS), GOOD_MOUNTS), "has Linux capabilities"),
        (Facts(10001, 10001, _status(CapEff=PRIVILEGED_CAPS), GOOD_MOUNTS), "has Linux capabilities"),
        (Facts(10001, 10001, _status(NoNewPrivs="0"), GOOD_MOUNTS), "may gain privileges"),
        (Facts(10001, 10001, _status(Seccomp="0"), GOOD_MOUNTS), "runs without seccomp"),
        (Facts(10001, 10001, GOOD_STATUS, WRITABLE_ROOT), "its root filesystem is writable"),
        (Facts(10001, 10001, NO_CAP_LINE, GOOD_MOUNTS), "has Linux capabilities"),
        # a non-root process keeps CapEff 0 even when the container adds capabilities: they show in the
        # bounding set (found by F-SEC-19 with --cap-add NET_ADMIN, and with --privileged)
        (Facts(10001, 10001, _status(CapBnd="0000000000001000"), GOOD_MOUNTS), "has Linux capabilities"),
        (Facts(10001, 10001, _status(CapBnd=DOCKER_DEFAULT_CAPS), GOOD_MOUNTS), "has Linux capabilities"),
        (Facts(10001, 10001, _status(CapAmb="0000000000000400"), GOOD_MOUNTS), "has Linux capabilities"),
        (Facts(10001, 10001, GOOD_STATUS, ""), "its root filesystem is writable"),  # no / entry: not proven
    ],
)  # fmt: skip
def test_each_missing_control_is_named(facts: Facts, problem: str) -> None:
    (found,) = sandbox.problems(facts)
    assert found.startswith(problem)


def test_the_last_mount_of_root_is_the_one_in_effect() -> None:
    remounted = GOOD_MOUNTS + "1099 1046 0:70 / / rw,relatime - overlay overlay rw\n"
    assert sandbox.problems(Facts(10001, 10001, GOOD_STATUS, remounted)) == [
        "its root filesystem is writable: run it read-only (--read-only)"
    ]


def test_serve_refuses_and_names_every_missing_control() -> None:
    bad = Facts(uid=0, gid=0, status=_status(Seccomp="0"), mounts=GOOD_MOUNTS)
    verdict = sandbox.check({}, strict=True, facts=lambda: bad)
    assert not verdict.allowed
    assert verdict.messages == (
        "sandbox: runs as root (uid 0): run as the image's user 10001",
        "sandbox: runs with group root (gid 0): run as group 10001",
        "sandbox: runs without seccomp: use the runtime's default profile, never unconfined",
    )


def test_without_proc_serve_cannot_prove_its_sandbox() -> None:
    verdict = sandbox.check({}, strict=True, facts=lambda: None)
    assert not verdict.allowed and verdict.messages == ("sandbox: cannot be checked: not Linux (no /proc)",)


@pytest.mark.parametrize("value", ["1"])
def test_a_developer_may_start_outside_the_sandbox_with_a_warning(value: str) -> None:
    bad = Facts(uid=0, gid=10001, status=GOOD_STATUS, mounts=GOOD_MOUNTS)
    verdict = sandbox.check({sandbox.ALLOW: value}, strict=True, facts=lambda: bad)
    assert verdict.allowed
    assert verdict.messages == ("sandbox: warning (AI_REVIEW_ALLOW_UNSANDBOXED=1): runs as root (uid 0): "
                                "run as the image's user 10001",)  # fmt: skip


@pytest.mark.parametrize("value", ["0", "true", "yes", ""])
def test_only_the_value_1_lets_it_start(value: str) -> None:
    bad = Facts(uid=0, gid=10001, status=GOOD_STATUS, mounts=GOOD_MOUNTS)
    assert not sandbox.check({sandbox.ALLOW: value}, strict=True, facts=lambda: bad).allowed


def test_tier_1_only_warns() -> None:
    bad = Facts(uid=0, gid=10001, status=GOOD_STATUS, mounts=GOOD_MOUNTS)
    verdict = sandbox.check({}, strict=False, facts=lambda: bad)
    assert verdict.allowed and verdict.messages == (
        "sandbox: warning: runs as root (uid 0): run as the image's user 10001",
    )


def test_the_real_proc_is_read_on_linux(tmp_path: Path) -> None:
    proc = tmp_path / "self"
    proc.mkdir()
    assert sandbox.read_facts(proc) is None  # nothing there: not Linux
    (proc / "status").write_bytes(GOOD_STATUS.encode())
    (proc / "mountinfo").write_bytes(GOOD_MOUNTS.encode())
    import os

    if not hasattr(os, "getuid"):
        pytest.skip("uid and gid exist on POSIX only")
    facts = sandbox.read_facts(proc)
    assert facts is not None and facts.status == GOOD_STATUS and facts.uid == os.getuid()


def test_the_image_runs_as_its_own_numeric_user_without_setuid_files() -> None:
    dockerfile = (REPO / "Dockerfile").read_bytes().decode()
    runtime = dockerfile[dockerfile.index("FROM base AS runtime") : dockerfile.index("FROM build AS dev")]
    assert re.search(
        r"^USER 10001:10001$", runtime, flags=re.MULTILINE
    )  # numeric: runAsNonRoot can verify it
    assert "groupadd --gid 10001" in runtime and "useradd --uid 10001 --gid 10001" in runtime
    assert "-perm /6000" in runtime and "chmod a-s" in runtime  # no setuid / setgid file left
