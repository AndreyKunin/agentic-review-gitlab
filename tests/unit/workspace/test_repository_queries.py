"""U-workspace: what the review reads from its clone — changed files, ancestry, entries (git objects only)."""

import shutil
from pathlib import Path

import pytest

from ai_review.adapters.workspace.git_workspace import GitRepository, GitRunner
from ai_review.ports.workspace import ChangedFile, Entry
from tests.support import git_commits


@pytest.fixture
def repo(sample_repos: dict[str, Path], tmp_path: Path) -> Path:
    return Path(shutil.copytree(sample_repos["sample-monorepo"], tmp_path / "repo.git"))


def _workspace(repo: Path, head: str = "planted") -> GitRepository:
    main = git_commits.sha_of(repo, "refs/heads/main")
    return GitRepository(
        GitRunner(repo),
        head_sha=git_commits.sha_of(repo, f"refs/heads/{head}"),
        target_sha=main,
        merge_base=main,
    )


async def test_changed_files_of_the_planted_mr(repo: Path) -> None:
    ws = _workspace(repo)
    files = {f.path: f for f in await ws.changed_files(ws.merge_base, ws.head_sha)}
    assert files["services/pipeline/migrations/0002_exports.py"] == ChangedFile(
        "services/pipeline/migrations/0002_exports.py", None, "added", 1, 0, False
    )
    assert files["services/pipeline/db.py"].change == "modified"
    numstat = git_commits._git(
        repo, "diff", "--numstat", ws.merge_base, ws.head_sha, "--", "services/pipeline/export.py"
    )
    added, removed, _ = numstat.split("\t")
    export = files["services/pipeline/export.py"]
    assert (export.added_lines, export.removed_lines) == (int(added), int(removed))
    assert len(files) == 4


async def test_renames_deletions_binaries_and_type_changes(repo: Path) -> None:
    git_commits.branch_from(repo, "shapes", "refs/heads/main")
    git_commits.commit(
        repo,
        "shapes",
        {
            "README.md": None,
            "services/pipeline/db.py": None,
            "services/pipeline/storage.py": git_commits._git(repo, "show", "main:services/pipeline/db.py")
            + "\n",
            "web/logo.png": "\0\x01binary",
            "web/app.ts": None,
        },
        symlinks={"web/app.ts": "../libs/app.ts"},
    )
    ws = _workspace(repo, "shapes")
    files = {f.path: f for f in await ws.changed_files(ws.merge_base, ws.head_sha)}
    assert files["README.md"].change == "deleted" and files["README.md"].removed_lines == 1
    renamed = files["services/pipeline/storage.py"]
    assert (renamed.change, renamed.old_path) == ("renamed", "services/pipeline/db.py")
    assert files["web/logo.png"] == ChangedFile("web/logo.png", None, "added", 0, 0, True)
    assert files["web/app.ts"].change == "type_changed"


async def test_ancestry(repo: Path) -> None:
    ws = _workspace(repo)
    assert await ws.is_ancestor(git_commits.sha_of(repo, "refs/heads/main"))
    assert await ws.is_ancestor(ws.head_sha)
    assert not await ws.is_ancestor(git_commits.sha_of(repo, "refs/heads/small"))  # another branch
    assert not await ws.is_ancestor("0" * 40)  # not in the clone
    for garbage in ["", "HEAD", "main", "--all", "abc;rm"]:
        assert not await ws.is_ancestor(garbage), garbage


async def test_entries_are_read_from_git_objects(repo: Path) -> None:
    ws = _workspace(repo, "injection")
    link = await ws.entry(ws.head_sha, "services/pipeline/passwd")
    assert link is not None and link.kind == "symlink"
    content, truncated = await ws.read_blob(link.object_id, 1000)
    assert (content, truncated) == (b"../../../../etc/passwd", False)  # the link text, never the target file
    folder = await ws.entry(ws.head_sha, "services/pipeline")
    assert folder is not None and (folder.kind, folder.size) == ("directory", None)
    assert await ws.entry(ws.head_sha, "services/pipe") is None  # no prefix matching
    assert await ws.entry(ws.head_sha, ":(glob)**") is None  # pathspec magic is taken literally
    listed = await ws.list_directory(ws.head_sha, "services/pipeline/routes")
    assert [(e.path, e.kind) for e in listed] == [("services/pipeline/routes/exports.py", "file")]
    assert isinstance(listed[0], Entry) and listed[0].size == len(
        (await ws.read_blob(listed[0].object_id, 10_000))[0]
    )


async def test_reading_is_capped(repo: Path) -> None:
    ws = _workspace(repo, "reference")
    entry = await ws.entry(ws.head_sha, "web/ref/module_002.py")
    assert entry is not None
    content, truncated = await ws.read_blob(entry.object_id, 100)
    assert (len(content), truncated) == (100, True)
    diff = await ws.diff(ws.merge_base, ws.head_sha, [], 3, 2000)
    assert diff.truncated and len(diff.text) <= 2000


async def test_an_unknown_ref_is_a_git_error(repo: Path) -> None:
    from ai_review.ports.workspace import WorkspaceError, WorkspaceErrorKind

    ws = _workspace(repo)
    with pytest.raises(WorkspaceError) as caught:
        await ws.entry("0" * 40, "README.md")
    assert caught.value.kind is WorkspaceErrorKind.GIT
    assert await ws.entry(ws.head_sha, "services/pipeline/db") is None  # db.py exists, "db" does not


async def test_every_path_at_a_commit(repo: Path) -> None:
    ws = _workspace(repo)
    paths, truncated = await ws.list_paths(ws.head_sha, 100_000)
    assert not truncated and "services/pipeline/routes/exports.py" in paths and "README.md" in paths
    assert all("\0" not in p for p in paths)
    cut, truncated = await ws.list_paths(ws.head_sha, 40)
    assert truncated and set(cut) < set(paths) and all(p in paths for p in cut)


# ── enclosing functions in hunk headers (plan R1; design §4.3 step 1) ───────

PY = (
    "class Store:\n    def save(self, rows):\n"
    + "".join(f"        step_{n} = {n}\n" for n in range(12))
    + "        return rows\n"
)
TS = (
    "export class Store {\n  async save(rows: Row[]): Promise<void> {\n"
    + "".join(f"    const step{n} = {n};\n" for n in range(12))
    + "    return;\n  }\n}\n"
)


async def test_hunk_headers_name_the_method_not_only_the_class(repo: Path) -> None:
    git_commits.commit(repo, "main", {"app/store.py": PY, "web/store.ts": TS})
    git_commits.branch_from(repo, "methods", "refs/heads/main")
    git_commits.commit(
        repo,
        "methods",
        {
            "app/store.py": PY.replace("step_10 = 10", "step_10 = 100"),
            "web/store.ts": TS.replace("step10 = 10", "step10 = 100"),
        },
    )
    ws = _workspace(repo, "methods")
    main = git_commits.sha_of(repo, "refs/heads/main")
    from ai_review.adapters.workspace.git_workspace import write_language_attributes

    async def headers() -> list[str]:
        diff = (await ws.diff(main, ws.head_sha, ["app/store.py", "web/store.ts"], 3, 100_000)).text
        return [line for line in diff.splitlines() if line.startswith("@@")]

    before = await headers()  # git's default: the nearest unindented line, or nothing
    assert before[0].endswith("class Store:") and not before[1].endswith("Promise<void> {"), before
    write_language_attributes(repo)
    after = await headers()
    assert after[0].endswith("def save(self, rows):"), after
    assert after[1].endswith("async save(rows: Row[]): Promise<void> {"), after


async def test_control_flow_is_never_taken_for_a_function(repo: Path) -> None:
    loop = "".join(f"    const v{n} = {n};\n" for n in range(10))
    body = "function run(items) {\n  if (items.length > 0) {\n" + loop + "  }\n}\n"
    git_commits.commit(repo, "main", {"web/run.js": body})
    git_commits.branch_from(repo, "flow", "refs/heads/main")
    git_commits.commit(repo, "flow", {"web/run.js": body.replace("v8 = 8", "v8 = 80")})
    from ai_review.adapters.workspace.git_workspace import write_language_attributes

    write_language_attributes(repo)
    ws = _workspace(repo, "flow")
    main = git_commits.sha_of(repo, "refs/heads/main")
    diff = (await ws.diff(main, ws.head_sha, ["web/run.js"], 3, 100_000)).text
    (header,) = [line for line in diff.splitlines() if line.startswith("@@")]
    assert header.endswith("function run(items) {"), header
