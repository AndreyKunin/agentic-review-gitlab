"""Shared test configuration for all levels (test plan §1)."""

from hypothesis import settings

# gitlab-emu with the sample repositories (plan step 5), for any test that requests these fixtures.
from tests.support.gitlab_world import gitlab, http, sample_repos, served, world

# The linux_only marker: skipped off Linux (tests/support/levels.py).
from tests.support.levels import pytest_collection_modifyitems, pytest_configure

__all__ = [
    "gitlab",
    "http",
    "pytest_collection_modifyitems",
    "pytest_configure",
    "sample_repos",
    "served",
    "world",
]

# Test plan §1 "Deterministic": property tests generate the same examples on every run,
# so a failure seen once is seen again.
settings.register_profile("deterministic", derandomize=True, database=None)
settings.load_profile("deterministic")
