"""Where each test level runs (test plan §1, §9).

Development happens on Windows; some tests need Linux (symlinks, signals, process limits, containers,
microk8s) and run only in WSL or CI:

- a test marked ``@pytest.mark.linux_only`` is skipped off Linux, with the reason shown;
- a whole level that needs Linux calls ``require_linux`` and refuses to start elsewhere;
- a level whose suite is still empty passes instead of failing with "no tests collected".

The rules live in Python, not in the Makefile, so ``make`` works from PowerShell and cmd as well as sh.
"""

import sys

import pytest

LINUX_ONLY_REASON = "runs only on Linux (WSL or CI)"


def current_platform() -> str:
    """The platform the tests run on; a function so tests can fake it."""
    return sys.platform


def _on_linux() -> bool:
    return current_platform().startswith("linux")


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line(
        "markers", f"linux_only: the test needs Linux and is skipped elsewhere ({LINUX_ONLY_REASON})"
    )


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    if _on_linux():
        return
    skip = pytest.mark.skip(reason=LINUX_ONLY_REASON)
    for item in items:
        if item.get_closest_marker("linux_only") is not None:
            item.add_marker(skip)


def require_linux(level: str, reference: str) -> None:
    """Stop the session unless it runs on Linux. Call from a level's ``pytest_configure``."""
    if not _on_linux():
        pytest.exit(
            f"{level} tests run only on Linux — use the WSL distro ({reference}); "
            f"this machine is {current_platform()}",
            returncode=pytest.ExitCode.USAGE_ERROR,
        )


def accept_empty_suite(session: pytest.Session, exitstatus: int) -> None:
    """Turn "no tests collected" into success. Call from a level's ``pytest_sessionfinish``.

    For suites whose scenarios do not exist yet; remove it from a suite once its first scenario lands.
    """
    if exitstatus == pytest.ExitCode.NO_TESTS_COLLECTED:
        session.exitstatus = pytest.ExitCode.OK


LIVE_SWITCH = "AI_REVIEW_LIVE"
LIVE_DEFAULTS = "AI_REVIEW_LIVE_DEFAULTS_FILE"


def live_skip_reason(environ: dict[str, str]) -> str | None:
    """Why the live smoke tests (real provider, real cost) do not run; None when they are switched on."""
    if environ.get(LIVE_SWITCH) != "1":
        return f"live provider tests run only with {LIVE_SWITCH}=1 (they call a real provider and cost money)"
    if not environ.get(LIVE_DEFAULTS):
        return f"{LIVE_DEFAULTS} must name the defaults.yaml of the adapter to test"
    return None
