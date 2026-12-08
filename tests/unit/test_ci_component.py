"""The CI/CD component (templates/ai-review.yml) matches design §5.5: inputs, jobs, rules, exit codes."""

import json
from pathlib import Path
from typing import Any

import pytest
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
        assert job["needs"] == [{"job": "secret_detection", "artifacts": True, "optional": True}]
        assert job["variables"]["GITLAB_URL"] == "$CI_SERVER_URL"


def test_the_gate_job_never_fails_on_a_system_error() -> None:
    gate = _job("ai-review")
    assert gate["allow_failure"] == {"exit_codes": [2]}
    script = "\n".join(gate["script"])
    assert "exec ai-review run --secret-report" in script and "ai-review submit --wait" in script
    assert "--on-demand" not in script


def test_the_manual_job_never_blocks() -> None:
    manual = _job("ai-review: review now")
    assert manual["allow_failure"] is True and manual["rules"][0]["when"] == "manual"
    script = "\n".join(manual["script"])
    assert "ai-review run --on-demand" in script and "submit --wait --on-demand" in script


def test_the_tier_is_chosen_by_the_service_url() -> None:
    for name in ("ai-review", "ai-review: review now"):
        script = "\n".join(_job(name)["script"])
        assert script.index('if [ -n "$AI_REVIEW_SERVICE_URL" ]') < script.index("ai-review run")


def _gitlab_interpolates(value: str, inputs: dict[str, Any]) -> Any:
    """GitLab's ``$[[ inputs.x ]]``, as recorded on GitLab 19.6.2 (plan step 21, CI Lint of scratch
    templates): a value that is only the interpolation takes the input's own type — an array stays an array;
    inside a longer string an array is written as JSON."""
    for name, given in inputs.items():
        token = f"$[[ inputs.{name} ]]"
        if value == token:
            return given
        rendered = json.dumps(given) if isinstance(given, list) else str(given)
        value = value.replace(token, rendered)
    return value


@pytest.mark.parametrize("reports", [[], ["gl-sast-report.json", "dir/a b.json", 'q"x.json']])
def test_every_variable_stays_a_string_and_the_reports_arrive_as_json(reports: list[str]) -> None:
    # defect found by I-CMP-01 on GitLab 19.6.2: '$[[ inputs.analyser_artifacts ]]' became an array and GitLab
    # refused every pipeline: "variable definition must be either a string or a hash"
    inputs = {name: spec.get("default") for name, spec in SPEC["spec"]["inputs"].items()}
    inputs["analyser_artifacts"] = reports
    for name, value in JOBS[".ai-review"]["variables"].items():
        assert isinstance(_gitlab_interpolates(value, inputs), str), name
    given = _gitlab_interpolates(JOBS[".ai-review"]["variables"]["AI_REVIEW_REPORTS"], inputs)
    assert json.loads(given) == reports  # what `ai-review run --reports-json` reads


def test_every_input_is_used() -> None:
    text = (ROOT / "templates" / "ai-review.yml").read_bytes().decode()
    for name in SPEC["spec"]["inputs"]:
        assert f"$[[ inputs.{name} ]]" in text, name
