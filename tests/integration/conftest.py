"""Integration test suite (test plan §5; plan step 21).

Runs only on Linux, in a container of the dev image on the k3d cluster's network, after ``setup.sh``:
``sh tests/integration/run.sh`` (test plan §5.1 as changed 2026-12-03).
"""

from collections.abc import Iterator

import pytest

from tests.integration.harness import It
from tests.support.levels import require_linux


def pytest_configure(config: pytest.Config) -> None:
    require_linux("integration", "test plan §5, §7")


@pytest.fixture(scope="session")
def it() -> Iterator[It]:
    environment = It()
    yield environment
    environment.close()
