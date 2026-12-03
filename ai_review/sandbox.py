"""The container's sandbox, checked at start (plan step 16 part C; design §8.1).

The service must run as its own user, never privileged, with no capability, with ``no-new-privileges``, under
seccomp and on a read-only root filesystem. ``ai-review serve`` checks these at start on Linux and refuses to
start when one is missing (exit ``2``, naming each); ``ai-review run`` (Tier 1) only warns, since the runner
decides its containers and a system error must never fail the pipeline. Host network and host PID cannot be
seen reliably from inside a container; the platform enforces them (Pod Security *restricted*) — §8.1.

A developer running ``serve`` outside a container sets ``AI_REVIEW_ALLOW_UNSANDBOXED=1``: the problems are
then logged as warnings at every start. The image and the documented set-ups never set it.
"""

import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

ALLOW = "AI_REVIEW_ALLOW_UNSANDBOXED"


@dataclass(frozen=True)
class Facts:
    """What the process can see of its own sandbox (Linux ``/proc``)."""

    uid: int
    gid: int
    status: str  # /proc/self/status
    mounts: str  # /proc/self/mountinfo


def problems(facts: Facts) -> list[str]:
    """Each control of the baseline the process is not under; empty when it is fully sandboxed."""
    fields = {}
    for line in facts.status.splitlines():
        key, _, value = line.partition(":")
        fields[key.strip()] = value.strip()
    found: list[str] = []
    if facts.uid == 0:
        found.append("runs as root (uid 0): run as the image's user 10001")
    if facts.gid == 0:
        found.append("runs with group root (gid 0): run as group 10001")
    # every set: a non-root process has CapEff 0 even when the container adds capabilities (--cap-add,
    # docker's default set, --privileged) — they show in the bounding set, which --cap-drop ALL empties
    sets = [fields.get(name) for name in ("CapInh", "CapPrm", "CapEff", "CapBnd", "CapAmb")]
    if any(value is None or int(value, 16) != 0 for value in sets):
        found.append("has Linux capabilities: drop all (--cap-drop ALL; never --privileged)")
    if fields.get("NoNewPrivs") != "1":
        found.append("may gain privileges: set no-new-privileges (allowPrivilegeEscalation: false)")
    if fields.get("Seccomp", "0") == "0":
        found.append("runs without seccomp: use the runtime's default profile, never unconfined")
    if not _root_read_only(facts.mounts):
        found.append("its root filesystem is writable: run it read-only (--read-only)")
    return found


def _root_read_only(mountinfo: str) -> bool:
    """Whether ``/`` is mounted read-only (``/proc/self/mountinfo``: field 5 is the mount point, 6 its
    options). The last entry for ``/`` is the one in effect."""
    options: list[str] | None = None
    for line in mountinfo.splitlines():
        parts = line.split()
        if len(parts) > 5 and parts[4] == "/":
            options = parts[5].split(",")
    return options is not None and "ro" in options


def read_facts(proc: Path = Path("/proc/self")) -> Facts | None:
    """The facts of this process; None where there is no ``/proc`` (not Linux)."""
    try:
        status = (proc / "status").read_text(encoding="utf-8")
        mounts = (proc / "mountinfo").read_text(encoding="utf-8")
    except OSError:
        return None
    uid, gid = os.getuid(), os.getgid()  # type: ignore[attr-defined,unused-ignore]
    return Facts(uid=uid, gid=gid, status=status, mounts=mounts)


@dataclass(frozen=True)
class Verdict:
    allowed: bool
    messages: tuple[str, ...]  # each starts with "sandbox: "


def check(
    environ: Mapping[str, str], *, strict: bool, facts: Callable[[], Facts | None] = read_facts
) -> Verdict:
    """The start-up decision: ``strict`` (``serve``) refuses a missing control unless the developer allows it;
    otherwise (``run``) the problems are warnings."""
    allow = environ.get(ALLOW) == "1"
    seen = facts()
    found = ["cannot be checked: not Linux (no /proc)"] if seen is None else problems(seen)
    if not found:
        return Verdict(True, ())
    if strict and not allow:
        return Verdict(False, tuple(f"sandbox: {p}" for p in found))
    note = f" ({ALLOW}=1)" if strict else ""
    return Verdict(True, tuple(f"sandbox: warning{note}: {p}" for p in found))
