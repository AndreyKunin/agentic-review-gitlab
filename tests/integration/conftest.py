"""Integration test suite (test plan §5). Scenarios are added in plan step 21.

Runs only on Linux: microk8s in the WSL distro ``ai-review-it`` (test plan §5.1, §7).
"""

import pytest

from tests.support.levels import accept_empty_suite, require_linux


def pytest_configure(config: pytest.Config) -> None:
    require_linux("integration", "test plan §5, §7")


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    # Remove once the first integration scenario exists (plan step 21).
    accept_empty_suite(session, exitstatus)
