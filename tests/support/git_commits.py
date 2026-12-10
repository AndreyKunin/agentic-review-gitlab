"""Write commits straight into a bare repository, without a working tree (for history shapes tests need)."""

import os
import subprocess
from pathlib import Path

_ENV = {
    "GIT_AUTHOR_NAME": "Test Author",
    "GIT_AUTHOR_EMAIL": "test@example.invalid",
    "GIT_COMMITTER_NAME": "Test Author",
    "GIT_COMMITTER_EMAIL": "test@example.invalid",
    "GIT_AUTHOR_DATE": "2026-11-02T10:00:00+00:00",
    "GIT_COMMITTER_DATE": "2026-11-02T10:00:00+00:00",
    "GIT_CONFIG_NOSYSTEM": "1",
}


def _git(repo: Path, *args: str, env: dict[str, str] | None = None, input_bytes: bytes | None = None) -> str:
    full_env = {**os.environ, **_ENV, **(env or {})}
    result = subprocess.run(
        ["git", f"--git-dir={repo}", *args], env=full_env, input=input_bytes, capture_output=True, check=True
    )
    return result.stdout.decode().strip()


def sha_of(repo: Path, ref: str) -> str:
    return _git(repo, "rev-parse", ref)


def commit(
    repo: Path,
    branch: str,
    files: dict[str, str | None],
    *,
    message: str = "change",
    parent: str | None = "branch",
    symlinks: dict[str, str] | None = None,
    gitlinks: dict[str, str] | None = None,
) -> str:
    """Commit ``files`` (path → content, None deletes) on ``branch``; returns the new commit's SHA.

    ``parent="branch"`` builds on the branch's current tip, another value on that commit, ``None`` starts an
    unrelated history.
    """
    base = sha_of(repo, f"refs/heads/{branch}") if parent == "branch" else parent
    index = repo / f"test-index-{os.getpid()}"
    env = {"GIT_INDEX_FILE": str(index)}
    try:
        if base:
            _git(repo, "read-tree", base, env=env)
        else:
            _git(repo, "read-tree", "--empty", env=env)
        for path, content in files.items():
            if content is None:
                # mode 0 removes the path from the index (--force-remove needs a working tree)
                removal = f"0 {'0' * 40}\t{path}\n".encode()
                _git(repo, "update-index", "--index-info", env=env, input_bytes=removal)
            else:
                blob = _git(repo, "hash-object", "-w", "--stdin", input_bytes=content.encode())
                _git(repo, "update-index", "--add", "--cacheinfo", f"100644,{blob},{path}", env=env)
        for path, target in (symlinks or {}).items():
            blob = _git(repo, "hash-object", "-w", "--stdin", input_bytes=target.encode())
            _git(repo, "update-index", "--add", "--cacheinfo", f"120000,{blob},{path}", env=env)
        for path, sha in (gitlinks or {}).items():  # submodules
            _git(repo, "update-index", "--add", "--cacheinfo", f"160000,{sha},{path}", env=env)
        tree = _git(repo, "write-tree", env=env)
    finally:
        index.unlink(missing_ok=True)
    parents = ["-p", base] if base else []
    new = _git(repo, "commit-tree", tree, *parents, "-m", message)
    _git(repo, "update-ref", f"refs/heads/{branch}", new)
    return new


def merge(repo: Path, branch: str, other: str, files: dict[str, str | None]) -> str:
    """A merge commit of ``other`` into ``branch`` whose tree is ``branch``'s with ``files`` applied (the
    caller names what the merge brings); returns its SHA."""
    tip, merged = sha_of(repo, f"refs/heads/{branch}"), sha_of(repo, f"refs/heads/{other}")
    single = commit(repo, branch, files, message="merge tree")
    tree = _git(repo, "rev-parse", f"{single}^{{tree}}")
    new = _git(repo, "commit-tree", tree, "-p", tip, "-p", merged, "-m", f"Merge {other} into {branch}")
    _git(repo, "update-ref", f"refs/heads/{branch}", new)
    return new


def commits(repo: Path, branch: str, count: int, *, prefix: str = "c") -> str:
    """``count`` commits on ``branch``, each adding one file; returns the last SHA."""
    last = ""
    for n in range(count):
        last = commit(repo, branch, {f"{prefix}/{n:03d}.txt": f"{prefix} {n}\n"}, message=f"{prefix} {n}")
    return last


def branch_from(repo: Path, branch: str, start: str) -> None:
    _git(repo, "update-ref", f"refs/heads/{branch}", sha_of(repo, start))


def merge_base(repo: Path, a: str, b: str) -> str:
    return _git(repo, "merge-base", a, b)
