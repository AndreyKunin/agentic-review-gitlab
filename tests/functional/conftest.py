"""Functional test suite (test plan §4). Scenarios are added from plan step 11 on.

Runs on Windows and Linux wherever Docker is available; individual scenarios that need Linux are
marked ``linux_only``.
"""

import pytest

from tests.support.levels import accept_empty_suite


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    # Remove once the first functional scenario exists (plan step 11).
    accept_empty_suite(session, exitstatus)
