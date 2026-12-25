"""A project reviews its own merge requests (test plan §6): a pipeline with the shipped AI review job,
switched on by SELF_REVIEW_IMAGE (a stub, tests/fixtures/self_review/gitlab-ci.yml: this repository's own
.gitlab-ci.yml may change; user decision 2026-12-25), and this repository's ai-review-rules.yaml, a valid
project file whose component map fits the repository."""

import subprocess
from pathlib import Path, PurePosixPath
from typing import Any, cast

import yaml

from ai_review.adapters.config.loader import read_yaml_file
from ai_review.adapters.config.schema import validate_project
from ai_review.cli import ci_template_text

REPO = Path(__file__).resolve().parents[2]
STUB_CI = REPO / "tests" / "fixtures" / "self_review" / "gitlab-ci.yml"


def _ci() -> dict[str, Any]:
    return cast(dict[str, Any], yaml.safe_load(STUB_CI.read_bytes()))


def _shipped() -> dict[str, Any]:
    return cast(dict[str, Any], yaml.safe_load(ci_template_text()))


def test_the_pipeline_has_the_shipped_job_with_the_image_from_the_variable() -> None:
    """The job `ai-review ci-template` prints; only the image and the switch differ. No component, no release
    tag (the user's decision, 2026-12-09: the reviewer reaches projects as an image only)."""
    ci, shipped = _ci(), _shipped()
    assert "ai-review: review now" not in ci and ".ai-review" not in ci
    own, theirs = dict(ci["ai-review"]), dict(shipped["ai-review"])
    own.pop("rules"), theirs.pop("rules")
    assert own.pop("image") == {"name": "$SELF_REVIEW_IMAGE", "entrypoint": [""]}
    theirs.pop("image")
    assert own == theirs
    assert not any(isinstance(i, dict) and "component" in i for i in ci["include"])


def test_the_review_is_off_unless_the_image_variable_is_set() -> None:
    own, theirs = _ci()["ai-review"]["rules"], _shipped()["ai-review"]["rules"]
    assert own[0] == theirs[0]  # the skip label
    assert own[1:] == [{"if": "$SELF_REVIEW_IMAGE && " + theirs[1]["if"]}]


def test_secret_detection_runs_in_merge_request_pipelines() -> None:
    assert _ci()["variables"]["AST_ENABLE_MR_PIPELINES"] == "true"


def _project_file() -> Any:
    return validate_project(read_yaml_file(REPO / "ai-review-rules.yaml"))


def test_the_rules_file_is_valid_and_opts_the_project_in() -> None:
    assert _project_file().enabled is True


def test_every_component_of_the_map_has_files_and_every_source_file_a_component() -> None:
    tracked = subprocess.run(
        ["git", "ls-files"], cwd=REPO, capture_output=True, text=True, check=True
    ).stdout.splitlines()
    components = _project_file().components or []

    def owner(path: str) -> list[str]:
        return [
            c.name for c in components if any(path == p or PurePosixPath(path).full_match(p) for p in c.paths)
        ]

    files_of = {c.name: [p for p in tracked if c.name in owner(p)] for c in components}
    assert [name for name, files in files_of.items() if not files] == []
    unmapped = [p for p in tracked if p.startswith("ai_review/") and p.endswith(".py") and not owner(p)]
    assert unmapped == []
