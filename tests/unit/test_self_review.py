"""This project reviews its own merge requests (test plan §6): .gitlab-ci.yml includes the project's own CI
component at this version, only while SELF_REVIEW_IMAGE is set, and ai-review-rules.yaml is a valid project
file whose component map fits the repository."""

import re
import subprocess
import tomllib
from pathlib import Path, PurePosixPath
from typing import Any, cast

import yaml

from ai_review.adapters.config.loader import read_yaml_file
from ai_review.adapters.config.schema import validate_project

REPO = Path(__file__).resolve().parents[2]


def _semver() -> str:
    """This version as the image and the tag write it: 1.0.0rc1 → 1.0.0-rc.1."""
    version = tomllib.loads((REPO / "pyproject.toml").read_bytes().decode())["project"]["version"]
    return re.sub(r"(\d)(a|b|rc)(\d+)$", lambda m: f"{m[1]}-{m[2]}.{m[3]}", str(version))


def _self_include() -> dict[str, Any]:
    ci = cast(dict[str, Any], yaml.safe_load((REPO / ".gitlab-ci.yml").read_bytes()))
    (found,) = [i for i in ci["include"] if isinstance(i, dict) and "component" in i]
    return cast(dict[str, Any], found)


def test_the_pipeline_includes_this_project_s_own_component_at_this_version() -> None:
    """Pinned to the release tag, so the job definition matches the image of the same version (the user's
    decision, 2026-12-09, over @$CI_COMMIT_SHA, which would follow every commit while the image stays put)."""
    assert _self_include()["component"] == f"$CI_SERVER_FQDN/$CI_PROJECT_PATH/ai-review@{_semver()}"


def test_the_review_is_off_unless_the_image_variable_is_set() -> None:
    include = _self_include()
    assert include["rules"] == [{"if": "$SELF_REVIEW_IMAGE"}]
    assert include["inputs"] == {"image": "$SELF_REVIEW_IMAGE"}


def test_the_component_s_name_is_a_template_of_this_repository() -> None:
    name = _self_include()["component"].rsplit("/", 1)[1].split("@")[0]
    assert (REPO / "templates" / f"{name}.yml").is_file()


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
