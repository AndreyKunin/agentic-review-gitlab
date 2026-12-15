"""The AI review job for projects' .gitlab-ci.yml (``ai_review/ci_jobs.yml``) and ``ai-review ci-template``,
which prints it: the job, its rules and exit codes, one command, and the image filled in."""

import io
import re
from typing import Any, cast

import yaml

from ai_review.cli import CI_JOBS_PLACEHOLDER, ci_template_text, main


def _jobs(image: str | None = None) -> dict[str, Any]:
    return cast(dict[str, Any], yaml.safe_load(ci_template_text(image)))


def _job() -> dict[str, Any]:
    return cast(dict[str, Any], _jobs()["ai-review"])


def test_exactly_one_job() -> None:
    """The manual job "ai-review: review now" is gone (user decision 2026-12-13): a rerun reviews again."""
    assert set(_jobs()) == {"ai-review"}


def test_the_job_runs_in_merge_request_pipelines_one_at_a_time() -> None:
    job = _job()
    assert job["rules"][-1] == {"if": '$CI_PIPELINE_SOURCE == "merge_request_event"'}
    assert job["resource_group"] == "ai-review-$CI_MERGE_REQUEST_IID"
    assert job["id_tokens"]["AI_REVIEW_ID_TOKEN"]["aud"] == "ai-review"
    assert job["image"]["entrypoint"] == [""]
    # waits for secret detection; its report is read from the pipeline in GitLab, not downloaded here
    assert job["needs"] == [{"job": "secret_detection", "artifacts": False, "optional": True}]
    assert job["variables"] == {"GIT_STRATEGY": "none", "GITLAB_URL": "$CI_SERVER_URL"}
    assert (job["stage"], job["timeout"], job["tags"]) == ("test", "35m", ["ai-review"])


def _gitlab_regex(rule: str) -> re.Pattern[str]:
    """The ``=~ /…/`` pattern of a rule (GitLab's RE2; this one uses nothing RE2 and Python differ in)."""
    found = re.fullmatch(r"\$CI_MERGE_REQUEST_LABELS =~ /(.*)/", rule)
    assert found is not None, rule
    return re.compile(found.group(1))


def test_the_skip_label_leaves_the_job_out_of_the_pipeline() -> None:
    """User decision 2026-12-13: the label ai-review::skip is a condition of the job, not a decision of the
    reviewer. GitLab gives the labels comma-separated in CI_MERGE_REQUEST_LABELS."""
    first = _job()["rules"][0]
    assert first["when"] == "never"
    pattern = _gitlab_regex(first["if"])
    for labels in (
        "ai-review::skip",
        "bug,ai-review::skip",
        "ai-review::skip,backend",
        "a,ai-review::skip,b",
    ):
        assert pattern.search(labels), labels
    for labels in ("", "bug", "ai-review::skipped", "x-ai-review::skip", "AI-Review::Skip"):
        assert not pattern.search(labels), labels


def test_the_job_takes_nothing_from_the_project_s_default_section() -> None:
    """A project's ``default:`` (before_script, cache, services, ...) is for its own jobs: inherited, its
    ``apt-get update`` ran in the reviewer image and failed the review job (UAT, 2026-12-09)."""
    assert _job()["inherit"] == {"default": False}


def test_the_job_opens_the_ai_review_environment_without_deploying() -> None:
    """Variables scoped to the environment ``ai-review`` (the GitLab and model tokens) reach this job only;
    ``action: access`` gives a job the environment's variables and creates no deployment (GitLab docs,
    *Limit the environment scope of a CI/CD variable*; asked by the user, 2026-12-10)."""
    assert _job()["environment"] == {"name": "ai-review", "action": "access"}


def test_the_job_runs_one_command_and_never_fails_on_a_system_error() -> None:
    assert _job()["script"] == ["ai-review ci"]
    assert _job()["allow_failure"] == {"exit_codes": [2]}


def test_without_an_image_the_job_keeps_the_placeholder() -> None:
    assert _job()["image"]["name"] == CI_JOBS_PLACEHOLDER


def test_the_image_is_filled_in_and_nothing_else_changes() -> None:
    image = "registry.example.com/platform/ai-review:1.0.0"
    filled, plain = _jobs(image), _jobs()
    assert filled["ai-review"]["image"]["name"] == image
    filled["ai-review"]["image"]["name"] = CI_JOBS_PLACEHOLDER
    assert filled == plain


def test_the_command_prints_the_job() -> None:
    out, err = io.StringIO(), io.StringIO()
    code = main(["ci-template", "--image", "reg.test/ai-review:2.0.0"], environ={}, out=out, err=err)
    assert (code, err.getvalue()) == (0, "")
    assert out.getvalue() == ci_template_text("reg.test/ai-review:2.0.0")
    assert "\r" not in out.getvalue()
