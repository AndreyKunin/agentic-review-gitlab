"""Shared test configuration for all levels (test plan §1)."""

from hypothesis import settings

# The linux_only marker: skipped off Linux (tests/support/levels.py).
from tests.support.levels import pytest_collection_modifyitems, pytest_configure

__all__ = ["pytest_collection_modifyitems", "pytest_configure"]

# Test plan §1 "Deterministic": property tests generate the same examples on every run,
# so a failure seen once is seen again.
settings.register_profile("deterministic", derandomize=True, database=None)
settings.load_profile("deterministic")
