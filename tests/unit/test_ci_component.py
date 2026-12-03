"""The CI/CD component (templates/ai-review.yml) matches design §5.5: inputs, jobs, rules, exit codes."""

import re
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[2]
SPEC, JOBS = list(yaml.safe_load_all((ROOT / "templates" / "ai-review.yml").read_bytes()))
DESIGN = (ROOT / "docs" / "review-plugin-design.md").read_bytes().decode()


def _design_inputs() -> dict[str, str]:
    """The input table of design §5.5: name → default, as written there."""
    section = DESIGN[DESIGN.index("### 5.5 CI component") : DESIGN.index("### 5.6")]
    rows = re.findall(r"^\| `(\w+)` \| `([^`]*)` \|", section, flags=re.MULTILINE)
    return dict(rows)


def test_the_inputs_are_those_of_the_design() -> None:
    inputs = SPEC["spec"]["inputs"]
    design = _design_inputs()
    assert set(inputs) == set(design)
    for name, default in design.items():
        value = inputs[name]["default"]
        if name == "image":
            assert value.endswith("/ai-review:1") and default.endswith("/ai-review:1")
        elif isinstance(value, list):
            assert yaml.safe_load(default) == value, name
        else:
            assert str(value) == default, name
        assert inputs[name].get("description"), name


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


def test_every_input_is_used() -> None:
    text = (ROOT / "templates" / "ai-review.yml").read_bytes().decode()
    for name in SPEC["spec"]["inputs"]:
        assert f"$[[ inputs.{name} ]]" in text, name
