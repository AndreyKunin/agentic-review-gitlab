"""The CI/CD component (templates/ai-review.yml) matches design §5.5: inputs, jobs, rules, exit codes."""

from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[2]
SPEC, JOBS = list(yaml.safe_load_all((ROOT / "templates" / "ai-review.yml").read_bytes()))


def _job(name: str) -> dict[str, Any]:
    job = dict(JOBS[".ai-review"])
    job.update(JOBS[name])
    return job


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


def test_the_jobs_run_one_command_and_no_shell_script() -> None:
    """The tier is chosen inside `ai-review ci` (AI_REVIEW_SERVICE_URL), not by a script in the YAML."""
    assert _job("ai-review")["script"] == ["ai-review ci"]
    assert _job("ai-review: review now")["script"] == ["ai-review ci --on-demand"]


def test_the_gate_job_never_fails_on_a_system_error() -> None:
    assert _job("ai-review")["allow_failure"] == {"exit_codes": [2]}


def test_the_manual_job_never_blocks() -> None:
    manual = _job("ai-review: review now")
    assert manual["allow_failure"] is True and manual["rules"][0]["when"] == "manual"


def test_the_inputs_are_only_the_jobs_own_settings() -> None:
    assert set(SPEC["spec"]["inputs"]) == {"stage", "image", "timeout", "runner_tags"}


def test_every_input_is_used() -> None:
    text = (ROOT / "templates" / "ai-review.yml").read_bytes().decode()
    for name in SPEC["spec"]["inputs"]:
        assert f"$[[ inputs.{name} ]]" in text, name
