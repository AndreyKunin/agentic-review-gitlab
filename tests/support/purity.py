"""Checks that a function is pure: no I/O, no thread or process start, no sleep (the ``GateDecider``
contract, ports/state.py).

``assert_pure(function, *args)`` calls the function while a Python audit hook fails every audited event that
means I/O or waiting — opening a file, a socket, a process, a database connection, a thread, ``time.sleep``
— and checks a time budget. Lock and queue waits have no audit event; the static test
``tests/unit/test_gate_decider_purity.py`` catches those (no synchronisation module may be imported).

The hook is installed once per test process (audit hooks cannot be removed) and is active only inside
``forbid_io()`` on the thread that entered it, so it costs nothing elsewhere.
"""

import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

FORBIDDEN_EVENTS = (
    "open",  # files (also lazy imports, which a pure function does not do)
    "os.",  # listdir, scandir, remove, rename, mkdir, system, exec, spawn, fork, …
    "shutil.",
    "socket.",
    "ssl.",
    "http.client.",
    "urllib.",
    "subprocess.",
    "sqlite3.",
    "time.sleep",
    "_thread.",  # start_new_thread, start_joinable_thread (Thread.start)
    "ctypes.",
    "winreg.",
)
DEFAULT_BUDGET_MS = 100

_state = threading.local()
_installed = False


class ImpureCall(AssertionError):
    """The function did something a pure function must not do."""


def _hook(event: str, _args: tuple[Any, ...]) -> None:
    if getattr(_state, "active", False) and event.startswith(FORBIDDEN_EVENTS):
        _state.active = False  # let the error be reported without tripping the hook again
        raise ImpureCall(f"a pure function must not do I/O or wait: audited event {event!r}")


@contextmanager
def forbid_io() -> Iterator[None]:
    global _installed
    if not _installed:
        sys.addaudithook(_hook)
        _installed = True
    _state.active = True
    try:
        yield
    finally:
        _state.active = False


def assert_pure[T](function: Callable[..., T], *args: Any, budget_ms: int = DEFAULT_BUDGET_MS) -> T:
    """Call ``function(*args)`` with I/O forbidden; fail if it does I/O, waits, or takes longer than the
    budget. Returns its result."""
    started = time.perf_counter()
    with forbid_io():
        result = function(*args)
    elapsed_ms = (time.perf_counter() - started) * 1000
    if elapsed_ms > budget_ms:
        raise ImpureCall(f"a pure function took {elapsed_ms:.0f} ms, more than its {budget_ms} ms budget")
    return result
