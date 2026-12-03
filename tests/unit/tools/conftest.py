"""A workspace over a copy of sample-monorepo, and tool contexts over it."""

import shutil
import subprocess
from collections.abc import Callable, Sequence
from pathlib import Path

import pytest

from ai_review.adapters.workspace.git_workspace import GitRepository, GitRunner
from ai_review.domain.scope import AffectedComponent, ExcludedComponent, Scope, ToolScope
from ai_review.ports.tools import OUTPUT_CAP_CHARS, AnalyserReport, ReviewRange, ToolContext
from tests.support import git_commits

OUTSIDE_SENTINEL = "SENTINEL-OUTSIDE-SCOPE"


@pytest.fixture(scope="module")
def tool_repo(sample_repos: dict[str, Path], tmp_path_factory: pytest.TempPathFactory) -> Path:
    """sample-monorepo plus a branch `tools` with a file outside the scope, a binary file and a submodule."""
    repo = Path(
        shutil.copytree(sample_repos["sample-monorepo"], tmp_path_factory.mktemp("tools") / "repo.git")
    )
    git_commits.branch_from(repo, "tools", "refs/heads/injection")
    git_commits.commit(
        repo,
        "tools",
        {
            "web/secret.txt": f"{OUTSIDE_SENTINEL}\n",
            "services/pipeline/logo.png": "\x89PNG\r\n\x1a\n\0\0\0binary",
            "services/pipeline/long.py": "".join(f"line_{n} = {n}\n" for n in range(1, 3001)),
        },
        gitlinks={"services/pipeline/vendor": "1" * 40},
    )
    return repo


def changed(repo: Path, base: str, head: str) -> frozenset[str]:
    out = subprocess.run(
        ["git", f"--git-dir={repo}", "diff", "--name-only", "--no-renames", base, head],
        capture_output=True,
        check=True,
        text=True,
    )
    return frozenset(line for line in out.stdout.splitlines() if line)


MakeContext = Callable[..., ToolContext]


@pytest.fixture
def make_context(tool_repo: Path) -> MakeContext:
    def make(
        head: str = "planted",
        *,
        output_cap: int = OUTPUT_CAP_CHARS,
        reports: Sequence[AnalyserReport] = (),
        redact: Callable[[str], str] | None = None,
        max_expansions: int = 2,
        command: Sequence[str] = ("git",),
        timeout_s: float = 10.0,
        extra_changed: frozenset[str] = frozenset(),
    ) -> ToolContext:
        base_sha = git_commits.sha_of(tool_repo, "refs/heads/main")
        head_sha = git_commits.sha_of(tool_repo, f"refs/heads/{head}")
        workspace = GitRepository(
            GitRunner(tool_repo, command=command, timeout_s=timeout_s),
            head_sha=head_sha,
            target_sha=base_sha,
            merge_base=base_sha,
        )
        scope = Scope(
            affected=(
                AffectedComponent(
                    component="data-pipeline", reason="changed", paths=("services/pipeline/**",)
                ),
            ),
            excluded=(ExcludedComponent(component="frontend", reason="not affected"),),
            changed_files=(changed(tool_repo, base_sha, head_sha) - {"web/secret.txt"}) | extra_changed,
        )
        context = ToolContext(
            workspace=workspace,
            review_range=ReviewRange(base=base_sha, head=head_sha),
            scope=ToolScope(scope, max_expansions),
            reports=reports,
            output_cap=output_cap,
        )
        if redact is not None:
            context.redact = redact
        return context

    return make
