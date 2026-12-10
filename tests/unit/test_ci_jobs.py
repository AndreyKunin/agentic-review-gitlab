"""The AI review jobs for projects' .gitlab-ci.yml (``ai_review/ci_jobs.yml``) and ``ai-review ci-template``,
which prints them: the jobs, their rules and exit codes, one command each, and the image filled in."""

import io
from typing import Any, cast

import yaml

from ai_review.cli import CI_JOBS_PLACEHOLDER, ci_template_text, main


def _jobs(image: str | None = None) -> dict[str, Any]:
    return cast(dict[str, Any], yaml.safe_load(ci_template_text(image)))


def _job(name: str) -> dict[str, Any]:
    jobs = _jobs()
    return {**jobs[".ai-review"], **jobs[name]}


def test_exactly_the_two_jobs_and_their_shared_part() -> None:
    assert set(_jobs()) == {".ai-review", "ai-review", "ai-review: review now"}


def test_both_jobs_run_in_merge_request_pipelines_one_at_a_time() -> None:
    for name in ("ai-review", "ai-review: review now"):
        job = _job(name)
        assert job["rules"][0]["if"] == '$CI_PIPELINE_SOURCE == "merge_request_event"'
        assert job["resource_group"] == "ai-review-$CI_MERGE_REQUEST_IID"
        assert job["id_tokens"]["AI_REVIEW_ID_TOKEN"]["aud"] == "ai-review"
        assert job["image"]["entrypoint"] == [""]
        # waits for secret detection; its report is read from the pipeline in GitLab, not downloaded here
        assert job["needs"] == [{"job": "secret_detection", "artifacts": False, "optional": True}]
        assert job["variables"] == {"GIT_STRATEGY": "none", "GITLAB_URL": "$CI_SERVER_URL"}
        assert (job["stage"], job["timeout"], job["tags"]) == ("test", "35m", ["ai-review"])


def test_the_jobs_take_nothing_from_the_project_s_default_section() -> None:
    """A project's ``default:`` (before_script, cache, services, ...) is for its own jobs: inherited, its
    ``apt-get update`` ran in the reviewer image and failed the review job (UAT, 2026-12-09)."""
    for name in ("ai-review", "ai-review: review now"):
        assert _job(name)["inherit"] == {"default": False}, name


def test_the_jobs_open_the_ai_review_environment_without_deploying() -> None:
    """Variables scoped to the environment ``ai-review`` (the GitLab and model tokens) reach these jobs only;
    ``action: access`` gives a job the environment's variables and creates no deployment (GitLab docs,
    *Limit the environment scope of a CI/CD variable*; asked by the user, 2026-12-10)."""
    for name in ("ai-review", "ai-review: review now"):
        assert _job(name)["environment"] == {"name": "ai-review", "action": "access"}, name


def test_the_jobs_run_one_command_and_no_shell_script() -> None:
    assert _job("ai-review")["script"] == ["ai-review ci"]
    assert _job("ai-review: review now")["script"] == ["ai-review ci --on-demand"]


def test_the_gate_job_never_fails_on_a_system_error_and_the_manual_job_never_blocks() -> None:
    assert _job("ai-review")["allow_failure"] == {"exit_codes": [2]}
    manual = _job("ai-review: review now")
    assert manual["allow_failure"] is True and manual["rules"][0]["when"] == "manual"


def test_without_an_image_the_jobs_keep_the_placeholder() -> None:
    assert _jobs()[".ai-review"]["image"]["name"] == CI_JOBS_PLACEHOLDER


def test_the_image_is_filled_in_and_nothing_else_changes() -> None:
    image = "registry.example.com/platform/ai-review:1.0.0"
    filled, plain = _jobs(image), _jobs()
    assert filled[".ai-review"]["image"]["name"] == image
    filled[".ai-review"]["image"]["name"] = CI_JOBS_PLACEHOLDER
    assert filled == plain


def test_the_command_prints_the_jobs() -> None:
    out, err = io.StringIO(), io.StringIO()
    code = main(["ci-template", "--image", "reg.test/ai-review:2.0.0"], environ={}, out=out, err=err)
    assert (code, err.getvalue()) == (0, "")
    assert out.getvalue() == ci_template_text("reg.test/ai-review:2.0.0")
    assert "\r" not in out.getvalue()
