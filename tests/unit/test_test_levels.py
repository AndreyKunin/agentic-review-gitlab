"""Where each test level runs (test plan §1, §9): Linux-only tests, empty suites, the integration guard.

Each test runs a small pytest session inside a temporary directory (the `pytester` fixture) and checks its
outcome. The platform is faked through `levels.current_platform`, so every rule is checked on any machine.
"""

import pytest

from tests.support import levels

LINUX_ONLY_CONFTEST = "from tests.support.levels import pytest_configure, pytest_collection_modifyitems\n"

EMPTY_SUITE_CONFTEST = (
    "from tests.support.levels import accept_empty_suite\n"
    "def pytest_sessionfinish(session, exitstatus):\n"
    "    accept_empty_suite(session, exitstatus)\n"
)

REQUIRE_LINUX_CONFTEST = (
    "from tests.support.levels import require_linux\n"
    "def pytest_configure(config):\n"
    "    require_linux('integration', 'test plan §5')\n"
)

MIXED_TESTS = """
import pytest

@pytest.mark.linux_only
def test_needs_linux():
    pass

def test_runs_anywhere():
    pass
"""


def _fake_platform(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    monkeypatch.setattr(levels, "current_platform", lambda: name)


def _run(pytester: pytest.Pytester, *args: str) -> pytest.RunResult:
    # The inner session needs no asyncio; without its settings pytest-asyncio would only warn.
    return pytester.runpytest("-p", "no:asyncio", *args)


# ── linux_only marker ───────────────────────────────────────────────────────


def test_linux_only_test_runs_on_linux(pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_platform(monkeypatch, "linux")
    pytester.makeconftest(LINUX_ONLY_CONFTEST)
    pytester.makepyfile(MIXED_TESTS)

    result = _run(pytester, "--strict-markers")

    result.assert_outcomes(passed=2)


def test_linux_only_test_is_skipped_with_a_reason_on_windows(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_platform(monkeypatch, "win32")
    pytester.makeconftest(LINUX_ONLY_CONFTEST)
    pytester.makepyfile(MIXED_TESTS)

    result = _run(pytester, "--strict-markers", "-rs")

    result.assert_outcomes(passed=1, skipped=1)
    result.stdout.fnmatch_lines(["*runs only on Linux (WSL or CI)*"])


def test_linux_only_marker_is_registered(pytester: pytest.Pytester) -> None:
    # --strict-markers turns an unregistered marker into an error, so this proves the registration.
    pytester.makeconftest(LINUX_ONLY_CONFTEST)

    result = _run(pytester, "--markers")

    result.stdout.fnmatch_lines(["@pytest.mark.linux_only*"])


# ── empty suites ────────────────────────────────────────────────────────────


def test_empty_suite_passes(pytester: pytest.Pytester) -> None:
    pytester.makeconftest(EMPTY_SUITE_CONFTEST)

    result = _run(pytester)

    assert result.ret == pytest.ExitCode.OK


def test_empty_suite_rule_does_not_hide_failures(pytester: pytest.Pytester) -> None:
    pytester.makeconftest(EMPTY_SUITE_CONFTEST)
    pytester.makepyfile("def test_broken():\n    assert False\n")

    result = _run(pytester)

    assert result.ret == pytest.ExitCode.TESTS_FAILED


def test_empty_suite_rule_does_not_hide_usage_errors(pytester: pytest.Pytester) -> None:
    pytester.makeconftest(EMPTY_SUITE_CONFTEST)

    result = _run(pytester, "--no-such-option")

    assert result.ret == pytest.ExitCode.USAGE_ERROR


# ── integration guard ───────────────────────────────────────────────────────


def test_require_linux_stops_the_session_on_windows(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_platform(monkeypatch, "win32")
    pytester.makeconftest(REQUIRE_LINUX_CONFTEST)
    pytester.makepyfile("def test_never_runs():\n    raise AssertionError('must not run')\n")

    result = _run(pytester)

    assert result.ret == pytest.ExitCode.USAGE_ERROR
    result.stderr.fnmatch_lines(["*integration tests run only on Linux*test plan §5*"])
    # The session stops before collection: no test ran, so no summary line exists either.
    result.stdout.no_fnmatch_line("*test_never_runs*")
    result.stdout.no_fnmatch_line("*must not run*")


def test_require_linux_lets_the_session_run_on_linux(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_platform(monkeypatch, "linux")
    pytester.makeconftest(REQUIRE_LINUX_CONFTEST)
    pytester.makepyfile("def test_runs():\n    pass\n")

    result = _run(pytester)

    result.assert_outcomes(passed=1)


def test_current_platform_reports_the_real_platform() -> None:
    import sys

    assert levels.current_platform() == sys.platform


# ── live smoke tests ─────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("environ", "runs"),
    [
        ({}, False),
        ({"AI_REVIEW_LIVE": "0", "AI_REVIEW_LIVE_DEFAULTS_FILE": "d.yaml"}, False),
        ({"AI_REVIEW_LIVE": "1"}, False),
        ({"AI_REVIEW_LIVE": "1", "AI_REVIEW_LIVE_DEFAULTS_FILE": "d.yaml"}, True),
    ],
)
def test_live_tests_need_both_switches(environ: dict[str, str], runs: bool) -> None:
    assert (levels.live_skip_reason(environ) is None) is runs
