"""Step 0 smoke tests: the package skeleton of design §4.1 exists and the test toolchain works."""

import asyncio
import importlib
import pkgutil
import tomllib
from pathlib import Path

import pytest
from hypothesis import given
from hypothesis import strategies as st
from packaging.version import Version

import ai_review

# Every module of the layout in design §4.1. If the design's layout changes, this list changes with it.
DESIGN_MODULES = [
    "ai_review.cli",
    "ai_review.ci_job",
    "ai_review.http",
    "ai_review.http.app",
    "ai_review.http.reviews",
    "ai_review.http.gitlab_events",
    "ai_review.http.problem",
    "ai_review.http.auth",
    "ai_review.http.mcp_auth",  # Tier 3 (tier-3 §6; plan T3)
    "ai_review.http.mcp",  # Tier 3 (tier-3 §5; plan T5)
    "ai_review.http.in_flight",  # Tier 3: the running publishes a stop waits for (tier-3 §8.1, Serving)
    "ai_review.agent_packs",  # Tier 3 (tier-3 §11; plan T6)
    "ai_review.ci_client",
    "ai_review.sandbox",
    "ai_review.logs",
    "ai_review.application",
    "ai_review.application.review_orchestrator",
    "ai_review.application.agent_loop",
    "ai_review.application.progress",
    "ai_review.application.gate_policy",
    "ai_review.application.threads",
    "ai_review.application.budget_guard",
    "ai_review.application.gate",
    "ai_review.application.user_messages",
    "ai_review.application.question_handler",
    "ai_review.application.supervisor",
    "ai_review.application.review_process",
    "ai_review.application.retention",
    "ai_review.application.service",
    "ai_review.application.analyser_reports",
    "ai_review.application.local_apply",  # Tier 3: applying a result (tier-3 §4.9; plan T9)
    "ai_review.application.local_review",  # Tier 3 (tier-3 §4.3; plan T4)
    "ai_review.application.local_validation",  # Tier 3: the result's checks (tier-3 §4.9; plan T9)
    "ai_review.application.mr_lease",  # Tier 3: the MR's lease (tier-3 §9; plan T7)
    "ai_review.application.steps",
    "ai_review.application.steps.prepare",
    "ai_review.application.steps.filter",
    "ai_review.application.steps.triage",
    "ai_review.application.steps.context",
    "ai_review.application.steps.review",
    "ai_review.application.steps.investigate",
    "ai_review.application.steps.model",
    "ai_review.application.steps.components",
    "ai_review.application.steps.verify",
    "ai_review.application.steps.replies",
    "ai_review.application.steps.publish",
    "ai_review.application.prompts",
    "ai_review.domain",
    "ai_review.domain.findings",
    "ai_review.domain.verdict",
    "ai_review.domain.fingerprints",
    "ai_review.domain.review_state",
    "ai_review.domain.scope",
    "ai_review.domain.failures",
    "ai_review.domain.secrets",
    "ai_review.domain.placeholders",
    "ai_review.domain.credentials",  # Tier 3: secret categories and credential shapes (tier-3 §4.7)
    "ai_review.domain.diff",
    "ai_review.domain.code",
    "ai_review.domain.reports",
    "ai_review.domain.signing",  # Tier 3 (tier-3 §4.10, §9; plan T2)
    "ai_review.ports",
    "ai_review.ports.llm",
    "ai_review.ports.gitlab",
    "ai_review.ports.workspace",
    "ai_review.ports.state",
    "ai_review.ports.tools",
    "ai_review.ports.config",
    "ai_review.ports.clock",
    "ai_review.ports.secrets",
    "ai_review.adapters",
    "ai_review.adapters.clock",
    "ai_review.adapters.llm",
    "ai_review.adapters.llm.registry",
    "ai_review.adapters.llm.retry",
    "ai_review.adapters.llm.transport",
    "ai_review.adapters.llm.credentials",
    "ai_review.adapters.llm.codecs",
    "ai_review.adapters.llm.codecs.openai_chat",
    "ai_review.adapters.llm.codecs.common",
    "ai_review.adapters.llm.codecs.anthropic_messages",
    "ai_review.adapters.llm.codecs.openai_responses",
    "ai_review.adapters.llm.codecs.gemini",
    "ai_review.adapters.llm.codecs.bedrock_converse",
    "ai_review.adapters.llm.anthropic",
    "ai_review.adapters.llm.openai",
    "ai_review.adapters.llm.gemini",
    "ai_review.adapters.llm.bedrock",
    "ai_review.adapters.llm.azure_openai",
    "ai_review.adapters.llm.vertex",
    "ai_review.adapters.llm.openai_compatible",
    "ai_review.adapters.gitlab",
    "ai_review.adapters.gitlab.client",
    "ai_review.adapters.gitlab.dry_run",
    "ai_review.adapters.workspace",
    "ai_review.adapters.workspace.git_workspace",
    "ai_review.adapters.state",
    "ai_review.adapters.state.summary_note",
    "ai_review.adapters.state.sqlite",
    "ai_review.adapters.state.migrations",
    "ai_review.adapters.tools",
    "ai_review.adapters.tools.git_tools",
    "ai_review.adapters.tools.file_tools",
    "ai_review.adapters.tools.code_tools",
    "ai_review.adapters.tools.report_tools",
    "ai_review.adapters.tools.submit_tools",
    "ai_review.adapters.config",
    "ai_review.adapters.config.env",
    "ai_review.adapters.config.loader",
    "ai_review.adapters.config.schema",
    "ai_review.adapters.config.layering",
    "ai_review.adapters.config.template",
    "ai_review.adapters.config.variables",
    "ai_review.adapters.secrets",
    "ai_review.adapters.secrets.registry",
    "ai_review.adapters.secrets.environment",
    "ai_review.adapters.secrets.kubernetes",
    "ai_review.adapters.secrets.vault",
    "ai_review.adapters.secrets.aws",
]


def _installed_modules() -> set[str]:
    return {info.name for info in pkgutil.walk_packages(ai_review.__path__, prefix="ai_review.")}


def test_the_version_is_the_one_pyproject_declares() -> None:
    """One source of the version: ``pyproject.toml``; the package, ``--version`` and the API report it."""
    declared = tomllib.loads((Path(ai_review.__file__).parents[1] / "pyproject.toml").read_text("utf-8"))
    assert ai_review.__version__ == str(Version(declared["project"]["version"]))


def test_the_release_version() -> None:
    assert Version(ai_review.__version__) == Version("1.1.0")  # Tier 3 (1.0.0: the first release)


@pytest.mark.parametrize("module_name", DESIGN_MODULES)
def test_design_module_imports(module_name: str) -> None:
    module = importlib.import_module(module_name)
    assert module.__doc__, f"{module_name} has no docstring saying what it is for"


def test_package_contains_no_module_outside_the_design() -> None:
    assert _installed_modules() == set(DESIGN_MODULES)


async def test_async_tests_run() -> None:
    # Proves pytest-asyncio is wired up (asyncio_mode = auto).
    await asyncio.sleep(0)


@given(st.integers())
def test_property_tests_run(value: int) -> None:
    # Proves hypothesis is wired up.
    assert value == value
