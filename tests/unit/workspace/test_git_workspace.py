"""U-workspace (test plan §3): a private shallow clone, deepened to the merge base, bounded, removed."""

import itertools
import socket
import sys
import time
from pathlib import Path

import pytest

from ai_review.adapters.gitlab.client import GitLabClient
from ai_review.adapters.workspace.git_workspace import (
    DIR_PREFIX,
    GitRunner,
    GitWorkspaceFactory,
    remove_leftovers,
)
from ai_review.domain.secrets import SecretValue
from ai_review.ports.gitlab import MrRef, MrSnapshot
from ai_review.ports.workspace import WorkspaceError, WorkspaceErrorKind
from tests.support import git_commits
from tests.support.gitlab_world import TOKENS, World


def _factory(
    served: str, work: Path, token: str = TOKENS["bot"], initial_depth: int = 50
) -> GitWorkspaceFactory:
    return GitWorkspaceFactory(
        gitlab_url=f"http://{served}", token=SecretValue(token), work_dir=work, initial_depth=initial_depth
    )


async def _snapshot(gitlab: GitLabClient, world: World, iid: int | None = None) -> MrSnapshot:
    return await gitlab.get_merge_request(MrRef(world.monorepo.id, iid or world.mr.iid))


def _new_mr(world: World, branch: str, target: str = "main") -> int:
    dev = next(u for u in world.emu.state.users.values() if u.username == "dev")
    mr = world.emu.state.add_merge_request(
        world.monorepo, source_branch=branch, target_branch=target, author=dev
    )
    return mr.iid


def _workspaces(work: Path) -> list[Path]:
    return [p for p in work.iterdir() if p.name.startswith(DIR_PREFIX)] if work.exists() else []


# ── a clone ──────────────────────────────────────────────────────────────────


async def test_clone_has_head_target_and_merge_base_and_is_removed(
    served: str, gitlab: GitLabClient, world: World, tmp_path: Path
) -> None:
    snapshot = await _snapshot(gitlab, world)
    base, start, head = world.emu.state.shas(world.mr)
    async with _factory(served, tmp_path).open(snapshot, max_bytes=50_000_000) as workspace:
        (directory,) = _workspaces(tmp_path)
        assert (workspace.head_sha, workspace.target_sha, workspace.merge_base) == (head, start, base)
        assert not (directory / "services").exists()  # bare: no working tree
        everything = b"".join(p.read_bytes() for p in directory.rglob("*") if p.is_file())
        assert TOKENS["bot"].encode() not in everything  # the token is in no file
        attributes = (directory / "info" / "attributes").read_bytes().decode()
        assert "*.py diff=python" in attributes and "*.ts diff=ai-review-js" in attributes
    assert _workspaces(tmp_path) == []


async def test_a_deep_branch_is_deepened_until_the_merge_base(
    served: str, gitlab: GitLabClient, world: World, tmp_path: Path
) -> None:
    repo = world.monorepo.repo
    git_commits.branch_from(repo, "deep", "main")
    git_commits.commits(repo, "deep", 10, prefix="branch")
    git_commits.commits(repo, "main", 5, prefix="target")
    iid = _new_mr(world, "deep")
    expected = git_commits.merge_base(repo, "refs/heads/deep", "refs/heads/main")
    async with _factory(served, tmp_path, initial_depth=1).open(
        await _snapshot(gitlab, world, iid), 50_000_000
    ) as ws:
        assert ws.merge_base == expected
        fetches = [c for c in world.emu.state.calls if c["path"].endswith("git-upload-pack")]
        assert fetches == []  # git traffic is not logged as REST calls
        assert await ws.is_ancestor(git_commits.sha_of(repo, "refs/heads/deep~9"))


async def test_a_very_deep_branch_ends_with_the_whole_history(
    served: str, gitlab: GitLabClient, world: World, tmp_path: Path
) -> None:
    repo = world.monorepo.repo
    git_commits.branch_from(repo, "very-deep", "main")
    git_commits.commits(repo, "very-deep", 40, prefix="long")  # depth 1+1+2+4+8 = 16 < 40: unshallow
    iid = _new_mr(world, "very-deep")
    async with _factory(served, tmp_path, initial_depth=1).open(
        await _snapshot(gitlab, world, iid), 50_000_000
    ) as ws:
        assert ws.merge_base == git_commits.sha_of(repo, "refs/heads/main")
        result = await ws.runner.run("rev-parse", "--is-shallow-repository")
        assert result.stdout.strip() == b"false"


async def test_unrelated_histories_have_no_merge_base(
    served: str, gitlab: GitLabClient, world: World, tmp_path: Path
) -> None:
    git_commits.commit(world.monorepo.repo, "orphan", {"x.txt": "x\n"}, parent=None)
    iid = _new_mr(world, "orphan")
    with pytest.raises(WorkspaceError) as caught:
        async with _factory(served, tmp_path, initial_depth=1).open(
            await _snapshot(gitlab, world, iid), 50_000_000
        ):
            pass
    assert caught.value.kind is WorkspaceErrorKind.NO_MERGE_BASE
    assert _workspaces(tmp_path) == []


async def test_a_head_that_moved_since_the_snapshot_is_reported(
    served: str, gitlab: GitLabClient, world: World, tmp_path: Path
) -> None:
    snapshot = await _snapshot(gitlab, world)
    git_commits.commit(world.monorepo.repo, "planted", {"later.txt": "later\n"})
    world.emu.state.refresh_head(world.mr)
    with pytest.raises(WorkspaceError) as caught:
        async with _factory(served, tmp_path).open(snapshot, 50_000_000):
            pass
    assert caught.value.kind is WorkspaceErrorKind.HEAD_MOVED


# ── limits and failures ──────────────────────────────────────────────────────


async def test_a_clone_beyond_the_size_limit_stops(
    served: str, gitlab: GitLabClient, world: World, tmp_path: Path
) -> None:
    with pytest.raises(WorkspaceError) as caught:
        async with _factory(served, tmp_path).open(await _snapshot(gitlab, world), max_bytes=20_000):
            pass
    assert caught.value.kind is WorkspaceErrorKind.LIMIT
    assert _workspaces(tmp_path) == []


@pytest.mark.parametrize("who", ["wrong", "outsider"])
async def test_gitlab_refusing_the_clone_is_an_access_error(
    served: str, gitlab: GitLabClient, world: World, tmp_path: Path, who: str
) -> None:
    token = TOKENS.get(who, "not-a-token")
    with pytest.raises(WorkspaceError) as caught:
        async with _factory(served, tmp_path, token=token).open(await _snapshot(gitlab, world), 50_000_000):
            pass
    assert caught.value.kind is WorkspaceErrorKind.ACCESS
    assert token not in str(caught.value)


async def test_an_unknown_project_is_an_access_error(
    served: str, gitlab: GitLabClient, world: World, tmp_path: Path
) -> None:
    snapshot = await _snapshot(gitlab, world)
    moved = MrSnapshot(**{**snapshot.__dict__, "target_project_path": "grp/gone"})
    with pytest.raises(WorkspaceError) as caught:
        async with _factory(served, tmp_path).open(moved, 50_000_000):
            pass
    assert caught.value.kind is WorkspaceErrorKind.ACCESS


async def test_an_unreachable_gitlab_is_unavailable(
    gitlab: GitLabClient, world: World, tmp_path: Path
) -> None:
    with socket.socket() as probe:  # a port nobody listens on
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    with pytest.raises(WorkspaceError) as caught:
        async with _factory(f"127.0.0.1:{port}", tmp_path).open(await _snapshot(gitlab, world), 50_000_000):
            pass
    assert caught.value.kind is WorkspaceErrorKind.UNAVAILABLE


async def test_an_mr_without_a_project_path_is_refused(
    gitlab: GitLabClient, world: World, tmp_path: Path
) -> None:
    snapshot = MrSnapshot(**{**(await _snapshot(gitlab, world)).__dict__, "target_project_path": ""})
    with pytest.raises(WorkspaceError) as caught:
        async with _factory("127.0.0.1:1", tmp_path).open(snapshot, 50_000_000):
            pass
    assert caught.value.kind is WorkspaceErrorKind.GIT


async def test_the_workspace_is_removed_when_the_review_fails(
    served: str, gitlab: GitLabClient, world: World, tmp_path: Path
) -> None:
    with pytest.raises(RuntimeError):
        async with _factory(served, tmp_path).open(await _snapshot(gitlab, world), 50_000_000):
            assert len(_workspaces(tmp_path)) == 1
            raise RuntimeError("the review failed")
    assert _workspaces(tmp_path) == []


def test_leftovers_of_a_crashed_process_are_removed(tmp_path: Path) -> None:
    crashed = tmp_path / f"{DIR_PREFIX}dead"
    (crashed / "objects" / "pack").mkdir(parents=True)
    pack = crashed / "objects" / "pack" / "p.pack"
    pack.write_bytes(b"x")
    pack.chmod(0o444)  # git's packs are read-only
    other = tmp_path / "keep-me"
    other.mkdir()
    assert remove_leftovers(tmp_path) == [crashed]
    assert not crashed.exists() and other.exists()
    assert remove_leftovers(tmp_path / "missing") == []


# ── the git runner ───────────────────────────────────────────────────────────


def _python(script: str) -> tuple[str, ...]:
    return (sys.executable, "-c", script)


async def test_slow_git_is_stopped(tmp_path: Path) -> None:
    runner = GitRunner(tmp_path, command=_python("import time; time.sleep(30)"), timeout_s=0.3)
    with pytest.raises(WorkspaceError) as caught:
        await runner.run("log")
    assert caught.value.kind is WorkspaceErrorKind.TIMEOUT


async def test_endless_output_is_cut(tmp_path: Path) -> None:
    runner = GitRunner(
        tmp_path, command=_python("import sys\nwhile True: sys.stdout.write('x' * 1000)"), timeout_s=10
    )
    result = await runner.run("log", max_bytes=5000)
    assert (len(result.stdout), result.truncated) == (5000, True)


LAUNCHER = (
    # like Git for Windows' Git\cmd\git.exe: a launcher that runs the real git as a child sharing its pipes
    "import subprocess, sys\n"
    "subprocess.run([sys.executable, '-c', \"import sys\\nwhile True: sys.stdout.write('x' * 1000)\"])\n"
)


async def test_endless_output_from_a_launched_git_is_cut_without_waiting(tmp_path: Path) -> None:
    # defect (plan step 21): only the launcher was killed; its child kept the pipes open, so cutting the
    # output waited for the whole time limit and ended as "git took longer than 10 s"
    runner = GitRunner(tmp_path, command=_python(LAUNCHER), timeout_s=10)
    started = time.monotonic()
    result = await runner.run("log", max_bytes=5000)
    assert (len(result.stdout), result.truncated) == (5000, True)
    assert time.monotonic() - started < 5


async def test_killing_git_does_not_block_the_event_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # defect (review): on Windows the kill ran taskkill with subprocess.run, which holds the whole event loop
    # (every other review and request of the process) until taskkill ends; a slow taskkill shows it
    import asyncio
    import subprocess

    real = subprocess.run

    def slow_run(*args: object, **kwargs: object) -> object:
        time.sleep(1)
        return real(*args, **kwargs)  # type: ignore[call-overload]

    monkeypatch.setattr(subprocess, "run", slow_run)  # the module the workspace calls it from
    ticks: list[float] = []

    async def ticker() -> None:
        while True:
            ticks.append(time.monotonic())
            await asyncio.sleep(0.05)

    beat = asyncio.ensure_future(ticker())
    await asyncio.sleep(0)  # the first tick, before the run
    try:
        result = await GitRunner(tmp_path, command=_python(LAUNCHER), timeout_s=10).run("log", max_bytes=5000)
    finally:
        beat.cancel()
    # the last gap ends now: a run quicker than a tick (Linux) still gives one; a blocked loop shows in it
    ticks.append(time.monotonic())
    assert result.truncated and len(ticks) >= 2
    gaps = [later - earlier for earlier, later in itertools.pairwise(ticks)]
    assert max(gaps) < 0.5, f"the event loop stood still for {max(gaps):.2f} s"


async def test_git_errors_carry_the_first_error_line(tmp_path: Path) -> None:
    script = "import sys; sys.stderr.write('hint: noise\\nfatal: bad revision\\nmore\\n'); sys.exit(128)"
    runner = GitRunner(tmp_path, command=_python(script))
    with pytest.raises(WorkspaceError) as caught:
        await runner.run("log")
    assert (caught.value.kind, caught.value.message) == (WorkspaceErrorKind.GIT, "fatal: bad revision")
    assert (await runner.run("log", check=False)).returncode == 128


async def test_git_sees_a_clean_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AI_REVIEW_PROBE_SECRET", "should-not-leak")
    monkeypatch.setenv("GIT_DIR", "/elsewhere")
    script = "import os, sys; sys.stdout.write(repr(sorted(os.environ)) + ' ' + repr(sys.argv[1:4]))"
    output = (await GitRunner(tmp_path, command=_python(script)).run("status")).stdout.decode()
    assert "AI_REVIEW_PROBE_SECRET" not in output and "'GIT_DIR'" not in output
    assert "GIT_CONFIG_NOSYSTEM" in output and "GIT_TERMINAL_PROMPT" in output
    assert "'--git-dir=" in output and "core.quotePath=false" in output


async def test_a_real_git_error_from_the_repository(tmp_path: Path) -> None:
    runner = GitRunner(tmp_path / "not-a-repo")
    with pytest.raises(WorkspaceError) as caught:
        await runner.run("rev-parse", "HEAD")
    assert caught.value.kind is WorkspaceErrorKind.GIT and caught.value.message.startswith("fatal:")


async def test_git_init_failing_is_a_git_error(gitlab: GitLabClient, world: World, tmp_path: Path) -> None:
    factory = GitWorkspaceFactory(
        gitlab_url="http://127.0.0.1:1",
        token=SecretValue("t"),
        work_dir=tmp_path,
        command=_python("import sys; sys.stderr.write('fatal: cannot init\\n'); sys.exit(1)"),
    )
    with pytest.raises(WorkspaceError) as caught:
        async with factory.open(await _snapshot(gitlab, world), 50_000_000):
            pass
    assert (caught.value.kind, caught.value.message) == (WorkspaceErrorKind.GIT, "fatal: cannot init")
    assert _workspaces(tmp_path) == []


async def test_git_never_inherits_standard_input(
    served: str, gitlab: GitLabClient, world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A Tier 2 review process's standard input is the supervisor's control pipe (design §4.7): git must not
    # inherit it — it could read the supervisor's messages, and on Windows starting a process that inherits
    # a pipe another thread is reading blocks.
    import asyncio

    started: list[object] = []
    real = asyncio.create_subprocess_exec

    async def record(*args: object, **kwargs: object) -> asyncio.subprocess.Process:
        started.append(kwargs.get("stdin", "inherited"))
        return await real(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(asyncio, "create_subprocess_exec", record)
    async with _factory(served, tmp_path).open(await _snapshot(gitlab, world), max_bytes=50_000_000):
        pass
    assert started and set(started) == {asyncio.subprocess.DEVNULL}, started
