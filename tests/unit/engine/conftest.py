"""An engine context over a copy of sample-monorepo, with a scripted model."""

import dataclasses
import shutil
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from ai_review.adapters.config.layering import effective_config, review_config
from ai_review.adapters.config.loader import parse_text
from ai_review.adapters.config.schema import validate_defaults, validate_project
from ai_review.adapters.tools import read_only_tools
from ai_review.adapters.tools.submit_tools import SubmitTool
from ai_review.adapters.workspace.git_workspace import GitRepository, GitRunner
from ai_review.application.steps import EngineContext
from ai_review.domain.secrets import Redactor
from ai_review.ports.config import ReviewConfig
from tests.fixtures.samples import MONOREPO_RULES
from tests.support import git_commits
from tests.support.fakes import FakeClock
from tests.support.scripted import ScriptedAdapter
from tests.unit.config.helpers import complete_defaults


@pytest.fixture
def repo(sample_repos: dict[str, Path], tmp_path: Path) -> Path:
    return Path(shutil.copytree(sample_repos["sample-monorepo"], tmp_path / "repo.git"))


def sample_config(**changes: Any) -> ReviewConfig:
    project = validate_project(parse_text(MONOREPO_RULES.encode(), "ai-review-rules.yaml"))
    config = review_config(effective_config(validate_defaults(complete_defaults()), project))
    return dataclasses.replace(config, model="m", verifier_model="v", **changes)


def workspace(repo: Path, head: str = "planted", base: str = "main") -> GitRepository:
    base_sha = git_commits.sha_of(repo, f"refs/heads/{base}")
    head_sha = git_commits.sha_of(repo, f"refs/heads/{head}")
    merge_base = git_commits.merge_base(repo, base_sha, head_sha)
    return GitRepository(GitRunner(repo), head_sha=head_sha, target_sha=base_sha, merge_base=merge_base)


MakeContext = Callable[..., EngineContext]


@pytest.fixture
def make_context(repo: Path) -> MakeContext:
    def make(
        adapter: ScriptedAdapter, *, head: str = "planted", config: ReviewConfig | None = None, **options: Any
    ) -> EngineContext:
        return EngineContext(
            config=config or sample_config(),
            adapter=adapter,
            workspace=workspace(repo, head),
            clock=FakeClock(),
            deadline_ms=10**9,
            redact=options.pop("redact", Redactor()),
            tool_factory=read_only_tools,
            submission_factory=SubmitTool,
            **options,
        )

    return make
