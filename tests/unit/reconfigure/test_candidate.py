"""The dry run of PUT /v1/configuration (plan step 16 part A; design §5.4): schema, secrets, the model
adapter's environment and the adapter itself; the summary of what changed."""

from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
import yaml

from ai_review.adapters.config.candidate import ConfigCandidateChecker
from tests.support.fakes import FakeClock
from tests.unit.config.helpers import defaults_data

BASE_URL_SETTING = "model.connection.base_url_env)"
ENVIRON = {
    "GITLAB_URL": "https://gitlab.example",
    "GITLAB_API_TOKEN": "token",
    "GITLAB_WEBHOOK_SECRET": "hook",
    "ANTHROPIC_API_KEY": "key",
    "AI_REVIEW_ADMINS": "ops",
}


def _file(**changes: Any) -> bytes:
    data = defaults_data()
    for path, value in changes.items():
        node = data
        keys = path.split("__")
        for key in keys[:-1]:
            node = node[key]
        node[keys[-1]] = value
    return yaml.safe_dump(data, sort_keys=False).encode()


@pytest.fixture
async def checker() -> AsyncIterator[ConfigCandidateChecker]:
    async with httpx.AsyncClient() as http:
        yield ConfigCandidateChecker(ENVIRON, http=http, clock=FakeClock())


async def test_a_good_file_has_no_problem(checker: ConfigCandidateChecker) -> None:
    assert await checker.check(_file(budget__daily__max_input_tokens=40_000_000)) == []


async def test_schema_problems_name_field_and_line(checker: ConfigCandidateChecker) -> None:
    problems = await checker.check(_file(gate__mode="strict"))
    (problem,) = problems
    assert problem.field == "gate.mode" and problem.line is not None and "blocking" in problem.message


async def test_a_file_that_is_not_yaml(checker: ConfigCandidateChecker) -> None:
    (problem,) = await checker.check(b"version: [1\n")
    assert (problem.field, problem.line, problem.message) == ("", 2, "is not valid YAML")


async def test_a_secret_the_new_provider_cannot_give(checker: ConfigCandidateChecker) -> None:
    content = _file(secrets={"provider": "kubernetes", "kubernetes": {"directory": "/run/absent"}})
    problems = await checker.check(content)
    assert {p.field for p in problems} == {"secrets"}
    assert any("GITLAB_API_TOKEN is set in the environment too" in p.message for p in problems)


async def test_a_new_adapter_whose_variable_is_not_set(checker: ConfigCandidateChecker) -> None:
    model = {"adapter": "openai_compatible", "model": "qwen", "verifier_model": "qwen",
             "max_concurrency_per_review": 2,
             "connection": {"base_url_env": "VLLM_BASE_URL",
                            "capabilities": {"tool_calling": True,
                                             "context_window_tokens": 32768}}}  # fmt: skip
    problems = await checker.check(_file(model=model, network__allowed_hosts=["vllm.internal"]))
    assert [(p.field, p.message) for p in problems] == [
        ("model", "VLLM_BASE_URL is not set (needed by the openai_compatible adapter, " + BASE_URL_SETTING)
    ]


def test_the_summary_lists_each_changed_setting() -> None:
    checker = ConfigCandidateChecker(ENVIRON, http=None, clock=FakeClock())  # type: ignore[arg-type]
    old = _file()
    new = _file(budget__daily__max_input_tokens=40_000_000, ignore=["**/*.lock"])
    assert checker.summary(old, new) == (
        "budget.daily.max_input_tokens: 10000000 → 40000000; "
        "ignore: [**/*.lock, **/generated/**] → [**/*.lock]"
    )
    assert checker.summary(old, old) == "no setting changed"
    assert len(checker.summary(old, b"version: 1\n")) <= 500  # cut
