"""Private shallow clone per review (design §4.5), read only through git objects (design §4.3).

Every git command is a fixed argument list, never a shell, with a time limit and an output cap. Git runs
without the system and user configuration, without prompts or hooks, and may use only http(s). The token
reaches git through ``GIT_CONFIG_*`` environment variables (an ``http.extraHeader``), so it appears in no
command line, URL, file or error message.
"""

import asyncio
import base64
import os
import secrets
import shutil
import signal
import stat
import subprocess
import sys
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from pathlib import Path

from ai_review.domain.secrets import SecretValue
from ai_review.ports.gitlab import MrSnapshot
from ai_review.ports.workspace import (
    ChangedFile,
    ChangeType,
    Entry,
    EntryKind,
    GitText,
    WorkspaceError,
    WorkspaceErrorKind,
)

DIR_PREFIX = "ai-review-"
HEAD_REF = "refs/ai-review/head"
TARGET_REF = "refs/ai-review/target"
TOOL_TIMEOUT_S = 10.0  # one git command run for a tool
FETCH_TIMEOUT_S = 300.0  # one fetch
INITIAL_DEPTH = 50
DEEPEN_ROUNDS = 4  # depth doubles each round; after these rounds the rest of the history is fetched
SIZE_POLL_S = 0.5

# Environment variables git may see; everything else (credentials, proxies set for other tools…) is dropped.
_PASSED_ENV = (
    "PATH",
    "SYSTEMROOT",
    "SYSTEMDRIVE",
    "WINDIR",
    "COMSPEC",
    "TEMP",
    "TMP",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "no_proxy",
    "SSL_CERT_FILE",
    "GIT_SSL_CAINFO",
)
_ACCESS_HINTS = (
    "authentication failed",
    "returned error: 401",
    "returned error: 403",
    "returned error: 404",
    "repository not found",
    "could not read username",
    "access denied",
    "not found",
)
_SAFETY = (
    "-c",
    "core.quotePath=false",
    "-c",
    "core.fsmonitor=false",
    "-c",
    f"core.hooksPath={os.devnull}",
    "-c",
    "protocol.allow=never",
    "-c",
    "protocol.http.allow=always",
    "-c",
    "protocol.https.allow=always",
    "-c",
    "gc.auto=0",
    "-c",
    "maintenance.auto=false",
)


# Hunk headers name the enclosing function (design §4.3 step 1): git's built-in drivers by file extension, and
# one of our own for JavaScript and TypeScript, which git lacks. The attributes go into the bare clone's
# ``info/attributes``; the repository's own ``.gitattributes`` is never read for this.
LANGUAGE_DRIVERS = {
    "python": ("*.py", "*.pyi", "*.pyw"),
    "java": ("*.java",),
    "kotlin": ("*.kt", "*.kts"),
    "golang": ("*.go",),
    "rust": ("*.rs",),
    "cpp": ("*.c", "*.h", "*.cc", "*.cpp", "*.cxx", "*.hpp", "*.hh", "*.hxx"),
    "csharp": ("*.cs",),
    "php": ("*.php",),
    "ruby": ("*.rb",),
    "bash": ("*.sh", "*.bash"),
    "css": ("*.css", "*.scss", "*.less"),
    "html": ("*.html", "*.htm"),
    "elixir": ("*.ex", "*.exs"),
    "perl": ("*.pl", "*.pm"),
    "objc": ("*.m", "*.mm"),
    "markdown": ("*.md",),
    "ai-review-js": ("*.js", "*.jsx", "*.mjs", "*.cjs", "*.ts", "*.tsx", "*.mts", "*.cts"),
}
JS_FUNCTION = "\n".join(
    (
        r"!^[ \t]*(if|else|for|while|switch|catch|return|do|try|finally)([ \t(]|$)",
        r"^[ \t]*((export[ \t]+)?(default[ \t]+)?(abstract[ \t]+)?(async[ \t]+)?"
        r"(function\*?|class|interface)[ \t].*"
        r"|((public|private|protected|static|readonly|override|async|get|set)[ \t]+)*[A-Za-z_$][A-Za-z0-9_$]*"
        r"[ \t]*(<[^>]*>)?\(.*\)[^;]*\{[ \t]*"
        r"|(export[ \t]+)?(const|let|var)[ \t]+[A-Za-z_$][A-Za-z0-9_$]*[ \t]*=.*=>.*)$",
    )
)


def write_language_attributes(git_dir: Path) -> None:
    """Map file extensions to git's diff drivers in the clone, so hunk headers name methods, not only the
    first unindented line above."""
    lines = [
        f"{pattern} diff={driver}" for driver, patterns in LANGUAGE_DRIVERS.items() for pattern in patterns
    ]
    info = git_dir / "info"
    info.mkdir(parents=True, exist_ok=True)
    (info / "attributes").write_bytes(("\n".join(lines) + "\n").encode())


@dataclass(frozen=True)
class GitResult:
    stdout: bytes
    returncode: int
    truncated: bool
    stderr: str


def _first_line(stderr: str) -> str:
    lines = [line.strip() for line in stderr.splitlines() if line.strip()]
    errors = [line for line in lines if line.lower().startswith(("fatal:", "error:"))]
    return (errors or lines or [""])[0][:300]


class GitRunner:
    """Runs git with a clean environment, a time limit and an output cap."""

    def __init__(
        self,
        git_dir: Path,
        *,
        command: Sequence[str] = ("git",),
        extra_env: Mapping[str, str] | None = None,
        timeout_s: float = TOOL_TIMEOUT_S,
    ) -> None:
        self.git_dir = git_dir
        self.command = tuple(command)
        self.timeout_s = timeout_s
        env = {name: os.environ[name] for name in _PASSED_ENV if name in os.environ}
        env |= {
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_OPTIONAL_LOCKS": "0",
            "GIT_ASKPASS": "",
            "SSH_ASKPASS": "",
            "HOME": str(git_dir),
            "LC_ALL": "C",
        }
        self.env = env | dict(extra_env or {})

    async def run(
        self,
        *args: str,
        max_bytes: int | None = None,
        timeout_s: float | None = None,
        check: bool = True,
        auth: Mapping[str, str] | None = None,
        while_running: Callable[[], None] | None = None,
    ) -> GitResult:
        """Run ``git --git-dir=… <safety options> <args>``; ``while_running`` is called every SIZE_POLL_S."""
        env = self.env | dict(auth or {})
        process = await asyncio.create_subprocess_exec(
            *self.command,
            f"--git-dir={self.git_dir}",
            *_SAFETY,
            *args,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
            start_new_session=OWN_GROUP,
        )
        assert process.stdout is not None and process.stderr is not None
        limit = timeout_s if timeout_s is not None else self.timeout_s
        stderr_task = asyncio.ensure_future(process.stderr.read())
        reader = asyncio.ensure_future(self._read(process.stdout, max_bytes))
        try:
            async with asyncio.timeout(limit):
                while True:
                    done, _ = await asyncio.wait({reader}, timeout=SIZE_POLL_S)
                    if while_running is not None:
                        while_running()
                    if done:
                        break
                stdout, truncated = reader.result()
                if truncated:
                    await _kill(process)
                await process.wait()
                stderr = (await stderr_task).decode("utf-8", errors="replace")
        except TimeoutError:
            await _kill(process)
            raise WorkspaceError(WorkspaceErrorKind.TIMEOUT, f"git took longer than {limit:g} s") from None
        except BaseException:
            await _kill(process)
            raise
        finally:
            if not reader.done():
                reader.cancel()
            # Drain both pipes to their end so the transports close (Windows complains about pipes left open).
            with suppress(ProcessLookupError, TimeoutError, ValueError, ConnectionError):
                async with asyncio.timeout(5):
                    await process.wait()
                    while await process.stdout.read(65536):
                        pass
                    if not stderr_task.done():
                        await stderr_task
        returncode = process.returncode if process.returncode is not None else -1
        if check and returncode != 0 and not truncated:
            raise WorkspaceError(WorkspaceErrorKind.GIT, _first_line(stderr))
        return GitResult(stdout=stdout, returncode=returncode, truncated=truncated, stderr=stderr)

    @staticmethod
    async def _read(stream: asyncio.StreamReader, max_bytes: int | None) -> tuple[bytes, bool]:
        chunks: list[bytes] = []
        size = 0
        while chunk := await stream.read(65536):
            chunks.append(chunk)
            size += len(chunk)
            if max_bytes is not None and size > max_bytes:
                return b"".join(chunks)[:max_bytes], True
        return b"".join(chunks), False


# git and whatever it starts (git-remote-http; on Windows the real git behind Git\cmd\git.exe, which is a
# launcher sharing its pipes) are stopped together: killing only the first process left the rest holding the
# pipes, and cutting the output then waited for the whole time limit (plan step 21).
OWN_GROUP = sys.platform != "win32"  # POSIX: a process group, killed as one


TREE_KILL_S = 10  # taskkill gets this long; the event loop goes on meanwhile


async def _kill(process: asyncio.subprocess.Process) -> None:
    try:
        if sys.platform == "win32":  # taskkill runs as a child of the event loop: waiting must not block it
            with suppress(OSError):
                killer = await asyncio.create_subprocess_exec(
                    "taskkill", "/F", "/T", "/PID", str(process.pid),
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                )  # fmt: skip
                try:
                    async with asyncio.timeout(TREE_KILL_S):
                        await killer.wait()
                except TimeoutError:
                    with suppress(ProcessLookupError):
                        killer.kill()
        else:
            with suppress(ProcessLookupError, PermissionError):
                os.killpg(process.pid, signal.SIGKILL)
    finally:  # even when cancelled while taskkill runs
        with suppress(ProcessLookupError):
            process.kill()


def directory_size(path: Path) -> int:
    total = 0
    for root, _, files in os.walk(path):
        for name in files:
            with suppress(OSError):
                total += os.lstat(os.path.join(root, name)).st_size
    return total


def remove_directory(path: Path) -> None:
    """Delete a workspace, including git's read-only pack files on Windows."""

    def make_writable(function: Callable[[str], object], target: str, _: BaseException) -> None:
        os.chmod(target, stat.S_IWRITE)
        function(target)

    if path.exists():
        shutil.rmtree(path, onexc=make_writable)


def remove_leftovers(work_dir: Path) -> list[Path]:
    """Delete workspaces left by a crashed process; call it when a service or job starts (§4.7)."""
    removed = []
    if work_dir.is_dir():
        for child in work_dir.iterdir():
            if child.is_dir() and child.name.startswith(DIR_PREFIX):
                remove_directory(child)
                removed.append(child)
    return removed


_KINDS: dict[str, EntryKind] = {"blob": "file", "tree": "directory", "commit": "submodule"}
_CHANGES: dict[str, ChangeType] = {
    "A": "added",
    "M": "modified",
    "D": "deleted",
    "R": "renamed",
    "C": "copied",
    "T": "type_changed",
}


class GitRepository:
    """A workspace: read-only queries over git objects of a bare repository."""

    def __init__(self, runner: GitRunner, *, head_sha: str, target_sha: str, merge_base: str) -> None:
        self.runner = runner
        self._head, self._target, self._merge_base = head_sha, target_sha, merge_base
        self._literal = ("--literal-pathspecs",)

    @property
    def head_sha(self) -> str:
        return self._head

    @property
    def target_sha(self) -> str:
        return self._target

    @property
    def merge_base(self) -> str:
        return self._merge_base

    async def _present(self, sha: str) -> bool:
        result = await self.runner.run("cat-file", "-e", f"{sha}^{{commit}}", check=False)
        return result.returncode == 0

    async def is_ancestor(self, sha: str) -> bool:
        if not sha or not all(c in "0123456789abcdef" for c in sha.lower()) or not await self._present(sha):
            return False
        result = await self.runner.run("merge-base", "--is-ancestor", sha, self._head, check=False)
        if result.returncode not in (0, 1):
            raise WorkspaceError(WorkspaceErrorKind.GIT, _first_line(result.stderr))
        return result.returncode == 0

    async def changed_files(self, base: str, head: str) -> list[ChangedFile]:
        common = ("diff", "--no-ext-diff", "--no-textconv", "--no-color", "-M", "-z")
        status = (await self.runner.run(*common, "--name-status", base, head)).stdout.decode(
            "utf-8", "replace"
        )
        numstat = (await self.runner.run(*common, "--numstat", base, head)).stdout.decode("utf-8", "replace")
        counts = _parse_numstat(numstat)
        files = []
        fields = status.split("\0")
        i = 0
        while i < len(fields) - 1:
            code = fields[i]
            if code[:1] in ("R", "C"):
                old, new = fields[i + 1], fields[i + 2]
                i += 3
            else:
                old, new = None, fields[i + 1]
                i += 2
            added, removed, binary = counts.get(new, (0, 0, False))
            files.append(ChangedFile(new, old, _CHANGES.get(code[:1], "modified"), added, removed, binary))
        return files

    async def diff(
        self, base: str, head: str, paths: Sequence[str], context_lines: int, max_bytes: int
    ) -> GitText:
        args = (
            "-c",
            f"diff.ai-review-js.xfuncname={JS_FUNCTION}",
            "diff",
            "--no-ext-diff",
            "--no-textconv",
            "--no-color",
            "-M",
            f"-U{context_lines}",
            base,
            head,
        )
        result = await self.runner.run(*self._literal, *args, "--", *paths, max_bytes=max_bytes)
        return GitText(result.stdout.decode("utf-8", "replace"), result.truncated)

    async def log(self, base: str, head: str, max_bytes: int) -> GitText:
        fmt = "--format=commit %H%nAuthor: %an%nDate: %as%n%n%w(0,4,4)%s%n%n%w(0,4,4)%b%n"
        result = await self.runner.run("log", "--no-color", fmt, f"{base}..{head}", max_bytes=max_bytes)
        return GitText(result.stdout.decode("utf-8", "replace"), result.truncated)

    async def entry(self, ref: str, path: str) -> Entry | None:
        result = await self.runner.run(
            *self._literal, "ls-tree", "-z", "--long", ref, "--", path, check=False
        )
        if result.returncode != 0:
            raise WorkspaceError(WorkspaceErrorKind.GIT, _first_line(result.stderr))
        for item in _parse_ls_tree(result.stdout):
            if item.path == path:
                return item
        return None

    async def list_directory(self, ref: str, path: str) -> list[Entry]:
        result = await self.runner.run(*self._literal, "ls-tree", "-z", "--long", ref, "--", path + "/")
        return _parse_ls_tree(result.stdout)

    async def list_paths(self, ref: str, max_bytes: int) -> tuple[list[str], bool]:
        result = await self.runner.run("ls-tree", "-r", "-z", "--name-only", ref, max_bytes=max_bytes)
        records = result.stdout.decode("utf-8", "replace").split("\0")
        if result.truncated:
            records = records[:-1]  # the last one may be cut
        return [r for r in records if r], result.truncated

    async def read_blob(self, object_id: str, max_bytes: int) -> tuple[bytes, bool]:
        result = await self.runner.run("cat-file", "blob", object_id, max_bytes=max_bytes)
        return result.stdout, result.truncated

    async def grep(self, ref: str, pattern: str, pathspecs: Sequence[str], max_bytes: int) -> GitText:
        args = ("grep", "-z", "-n", "-I", "--no-color", "-E", "-e", pattern, ref, "--", *pathspecs)
        result = await self.runner.run(*args, max_bytes=max_bytes, check=False)
        if result.returncode not in (0, 1) and not result.truncated:
            raise WorkspaceError(WorkspaceErrorKind.GIT, _first_line(result.stderr))
        prefix = f"{ref}:"
        lines = [
            line.removeprefix(prefix) for line in result.stdout.decode("utf-8", "replace").split("\n") if line
        ]
        return GitText("\n".join(lines), result.truncated)


def _parse_numstat(text: str) -> dict[str, tuple[int, int, bool]]:
    counts: dict[str, tuple[int, int, bool]] = {}
    fields = text.split("\0")
    i = 0
    while i < len(fields) - 1:
        added, removed, path = fields[i].split("\t", 2)
        if path == "":  # a rename: old and new path follow
            path = fields[i + 2]
            i += 3
        else:
            i += 1
        binary = added == "-"
        counts[path] = (0 if binary else int(added), 0 if binary else int(removed), binary)
    return counts


def _parse_ls_tree(output: bytes) -> list[Entry]:
    entries = []
    for record in output.decode("utf-8", "replace").split("\0"):
        if not record:
            continue
        meta, path = record.split("\t", 1)
        mode, kind, object_id, size = meta.split(maxsplit=3)
        entry_kind: EntryKind = "symlink" if mode == "120000" else _KINDS.get(kind, "file")
        entries.append(Entry(path, entry_kind, object_id, int(size) if size.strip().isdigit() else None))
    return entries


class GitWorkspaceFactory:
    """WorkspacePort: clones the MR's target project from GitLab over HTTP(S) with a read token."""

    def __init__(
        self,
        *,
        gitlab_url: str,
        token: SecretValue,
        work_dir: Path,
        command: Sequence[str] = ("git",),
        initial_depth: int = INITIAL_DEPTH,
        fetch_timeout_s: float = FETCH_TIMEOUT_S,
        tool_timeout_s: float = TOOL_TIMEOUT_S,
    ) -> None:
        self.gitlab_url = gitlab_url.rstrip("/")
        self._token = token
        self.work_dir = work_dir
        self.command = tuple(command)
        self.initial_depth = initial_depth
        self.fetch_timeout_s = fetch_timeout_s
        self.tool_timeout_s = tool_timeout_s

    def _auth(self) -> dict[str, str]:
        basic = base64.b64encode(f"ai-review:{self._token.reveal()}".encode()).decode()
        return {
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "http.extraHeader",
            "GIT_CONFIG_VALUE_0": f"Authorization: Basic {basic}",
        }

    @asynccontextmanager
    async def open(self, mr: MrSnapshot, max_bytes: int) -> AsyncIterator[GitRepository]:
        if not mr.target_project_path:
            raise WorkspaceError(WorkspaceErrorKind.GIT, "the MR has no target project path")
        self.work_dir.mkdir(parents=True, exist_ok=True)
        directory = self.work_dir / f"{DIR_PREFIX}{secrets.token_hex(8)}"
        try:
            runner = GitRunner(directory, command=self.command, timeout_s=self.tool_timeout_s)
            yield await self._clone(runner, directory, mr, max_bytes)
        finally:
            remove_directory(directory)

    async def _clone(
        self, runner: GitRunner, directory: Path, mr: MrSnapshot, max_bytes: int
    ) -> GitRepository:
        init = await asyncio.create_subprocess_exec(
            *self.command,
            "init",
            "--quiet",
            "--bare",
            str(directory),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
            env=runner.env,
        )
        _, init_err = await init.communicate()
        if init.returncode != 0:
            raise WorkspaceError(WorkspaceErrorKind.GIT, _first_line(init_err.decode("utf-8", "replace")))
        write_language_attributes(directory)
        url = f"{self.gitlab_url}/{mr.target_project_path}.git"
        refspecs = (
            f"+refs/merge-requests/{mr.ref.mr_iid}/head:{HEAD_REF}",
            f"+refs/heads/{mr.target_branch}:{TARGET_REF}",
        )

        def check_size() -> None:
            if directory_size(directory) > max_bytes:
                raise WorkspaceError(WorkspaceErrorKind.LIMIT, f"the clone exceeded {max_bytes} bytes")

        async def fetch(*depth_args: str) -> None:
            result = await runner.run(
                "fetch",
                "--quiet",
                "--no-tags",
                "--no-write-fetch-head",
                "--no-recurse-submodules",
                *depth_args,
                url,
                *refspecs,
                timeout_s=self.fetch_timeout_s,
                check=False,
                auth=self._auth(),
                while_running=check_size,
            )
            check_size()
            if result.returncode != 0:
                message = _first_line(result.stderr)
                low = result.stderr.lower()
                kind = (
                    WorkspaceErrorKind.ACCESS
                    if any(h in low for h in _ACCESS_HINTS)
                    else WorkspaceErrorKind.UNAVAILABLE
                )
                raise WorkspaceError(kind, message)

        await fetch(f"--depth={self.initial_depth}")
        repo_head = (await runner.run("rev-parse", HEAD_REF)).stdout.decode().strip()
        target = (await runner.run("rev-parse", TARGET_REF)).stdout.decode().strip()
        if repo_head != mr.head_sha:
            raise WorkspaceError(WorkspaceErrorKind.HEAD_MOVED, f"the MR head is now {repo_head[:12]}")
        depth = self.initial_depth
        for round_number in range(DEEPEN_ROUNDS + 2):
            base = await runner.run("merge-base", repo_head, target, check=False)
            if base.returncode == 0:
                merge_base = base.stdout.decode().split()[0]
                return GitRepository(runner, head_sha=repo_head, target_sha=target, merge_base=merge_base)
            shallow = (await runner.run("rev-parse", "--is-shallow-repository")).stdout.decode().strip()
            if shallow != "true":
                raise WorkspaceError(
                    WorkspaceErrorKind.NO_MERGE_BASE, "the MR and its target branch share no commit"
                )
            if round_number < DEEPEN_ROUNDS:
                await fetch(f"--deepen={depth}")
                depth *= 2
            else:
                await fetch("--unshallow")
        raise WorkspaceError(
            WorkspaceErrorKind.NO_MERGE_BASE, "the merge base was not found"
        )  # pragma: no cover
