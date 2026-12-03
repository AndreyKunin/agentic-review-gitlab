"""Functional test suite (test plan §4): the product image against the emulators, in Docker.

The suite runs inside its environment (``tests/functional/compose.yaml``), started by
``tests/functional/run.sh``
— on Windows from WSL, where Docker runs. Started anywhere else, it stops with that instruction instead of
failing
test by test.
"""

import os
from collections.abc import Iterator

import pytest

from tests.functional.harness import Harness

ENVIRONMENT_HINT = (
    "functional tests run in their Docker environment: sh tests/functional/run.sh "
    "(needs Docker with Compose; on Windows: wsl -- sh tests/functional/run.sh)"
)


def pytest_configure(config: pytest.Config) -> None:
    if os.environ.get("AI_REVIEW_FUNCTIONAL") != "1":
        pytest.exit(ENVIRONMENT_HINT, returncode=pytest.ExitCode.USAGE_ERROR)


@pytest.fixture(scope="session")
def harness() -> Iterator[Harness]:
    found = Harness()
    found.wait_until_ready()
    found.build_samples()
    found.google_key()
    yield found
    found.close()


@pytest.fixture
def env(harness: Harness) -> Iterator[Harness]:
    """A clean environment for one scenario: both emulators reset, the bot and a developer registered."""
    harness.reset()
    yield harness


@pytest.fixture
def service(env: Harness) -> Iterator[Harness]:
    """Tier 2: the service runs, with a fresh database, for this test."""
    env.start_service()
    yield env
    env.stop_service()
