"""The ``GateDecider`` contract (ports/state.py, design §4.8): a gate decider is a pure function — no I/O, no
synchronisation, no waiting — because the store runs it inside a write transaction.

Three layers of enforcement, all tested here:

1. static — the modules a decider is built from (``DECIDER_ROOTS``) and every ``ai_review`` module they import
   import no I/O, network, process, clock-waiting or synchronisation module;
2. runtime — ``tests.support.purity.assert_pure`` fails a call that opens a file or socket, starts a process
   or thread, sleeps, connects to a database, or exceeds a time budget;
3. the store — refuses a coroutine function and a result that is not a ``GateDecided``.

Plan step 13 adds the supervisor's decider: its module joins ``DECIDER_ROOTS`` and its function is called
through ``assert_pure`` in its tests.
"""

import ast
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from ai_review.adapters.state.sqlite import SqliteStateStore
from ai_review.application.gate_policy import plan_gate_check
from ai_review.domain.review_state import GateDecision, GateOutcome
from ai_review.ports.gitlab import MrRef
from ai_review.ports.state import GateDecided, GateInputs, NewGateCheck, StateStoreError
from tests.support.purity import ImpureCall, assert_pure, forbid_io

ROOT = Path(__file__).resolve().parents[2]
PACKAGE = ROOT / "ai_review"

# The modules gate deciders are built from. Plan step 13 adds the supervisor's decider module here.
DECIDER_ROOTS = ("ai_review.application.gate_policy", "ai_review.application.gate")

# Top-level modules a decider (and anything it imports) must not import.
FORBIDDEN_MODULES = frozenset({
    "asyncio", "threading", "_thread", "multiprocessing", "concurrent", "queue", "sched",  # synchronisation
    "socket", "ssl", "select", "selectors", "http", "urllib", "httpx", "requests", "botocore", "google",
    "azure", "smtplib", "ftplib",  # network
    "subprocess", "os", "io", "shutil", "tempfile", "glob", "fileinput", "sqlite3", "dbm", "shelve",  # files
    "time", "signal", "logging", "ctypes", "mmap",  # waiting, logging, native calls
})  # fmt: skip
PURE_PATHLIB_NAMES = frozenset({"PurePath", "PurePosixPath", "PureWindowsPath"})


def _imports(module: str) -> list[tuple[str, tuple[str, ...]]]:
    """(imported module, names) for every import statement of an ai_review module."""
    path = PACKAGE.joinpath(*module.split(".")[1:])
    source = (path / "__init__.py") if path.is_dir() else path.with_suffix(".py")
    found: list[tuple[str, tuple[str, ...]]] = []
    for node in ast.walk(ast.parse(source.read_bytes().decode())):
        if isinstance(node, ast.Import):
            found += [(alias.name, ()) for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            found.append((node.module, tuple(alias.name for alias in node.names)))
    return found


def _closure(roots: tuple[str, ...]) -> set[str]:
    seen: set[str] = set()
    todo = list(roots)
    while todo:
        module = todo.pop()
        if module in seen:
            continue
        seen.add(module)
        todo += [name for name, _ in _imports(module) if name.startswith("ai_review.")]
    return seen


def _violations(module: str) -> list[str]:
    problems = []
    for name, names in _imports(module):
        top = name.split(".")[0]
        if top == "pathlib" and names and set(names) <= PURE_PATHLIB_NAMES:
            continue
        if top in FORBIDDEN_MODULES or top == "pathlib":
            problems.append(f"{module} imports {name}")
    return problems


# ── 1. static ────────────────────────────────────────────────────────────────


def test_decider_modules_import_no_io_or_synchronisation() -> None:
    modules = _closure(DECIDER_ROOTS)
    assert "ai_review.domain.review_state" in modules  # the closure follows imports
    assert [p for m in sorted(modules) for p in _violations(m)] == []


def test_the_static_check_sees_forbidden_imports(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    package = tmp_path / "ai_review"
    package.mkdir()
    (package / "bad.py").write_bytes(
        b"import threading\nfrom pathlib import Path\nfrom pathlib import PurePosixPath\n"
    )
    monkeypatch.setattr(sys.modules[__name__], "PACKAGE", package)
    assert _violations("ai_review.bad") == [
        "ai_review.bad imports threading",
        "ai_review.bad imports pathlib",
    ]


# ── 2. runtime ───────────────────────────────────────────────────────────────


def test_a_pure_function_passes_and_its_result_is_returned() -> None:
    assert assert_pure(lambda a, b: {"sum": a + b, "text": f"{a}-{b}"}, 2, 3) == {"sum": 5, "text": "2-3"}


def test_the_gate_policy_is_pure() -> None:
    from tests.unit.engine.test_gate import CONFIG  # the gate policy's own unit-test settings

    plan = assert_pure(
        lambda: plan_gate_check(config=CONFIG, state=None, head_sha="a" * 40, pipeline_sha="a" * 40,
                                draft=False, from_fork=False)
    )  # fmt: skip
    assert plan.decision is not None


@pytest.mark.parametrize(
    ("action", "event"),
    [
        (lambda p: p.read_bytes(), "open"),
        (lambda p: p.exists() and __import__("os").listdir(p.parent), "os.listdir"),
        (lambda _: socket.socket(), "socket.__new__"),
        (lambda _: subprocess.run(["git", "--version"], check=False), "subprocess.Popen"),
        (lambda _: time.sleep(0), "time.sleep"),
        (lambda _: threading.Thread(target=lambda: None).start(), "_thread.start_"),
        (lambda p: __import__("sqlite3").connect(p), "sqlite3.connect"),
    ],
    ids=["file", "directory", "socket", "process", "sleep", "thread", "database"],
)
def test_io_and_waiting_are_caught(tmp_path: Path, action: object, event: str) -> None:
    target = tmp_path / "x.db"
    target.write_bytes(b"")
    with pytest.raises(ImpureCall, match=f"audited event '{event}"):
        assert_pure(action, target)  # type: ignore[arg-type]


def test_a_slow_function_breaks_the_budget() -> None:
    def spin() -> int:
        end = time.perf_counter() + 0.05
        while time.perf_counter() < end:
            pass
        return 1

    with pytest.raises(ImpureCall, match=r"took \d+ ms, more than its 10 ms budget"):
        assert_pure(spin, budget_ms=10)


def test_io_is_allowed_again_after_the_check(tmp_path: Path) -> None:
    with pytest.raises(ImpureCall), forbid_io():
        (tmp_path / "a").write_bytes(b"x")
    (tmp_path / "b").write_bytes(b"x")  # no error outside forbid_io()


def test_other_threads_are_not_affected(tmp_path: Path) -> None:
    written: list[bool] = []

    def other() -> None:
        (tmp_path / "other").write_bytes(b"x")
        written.append(True)

    worker = threading.Thread(target=other)
    with forbid_io():
        pass
    worker.start()  # started outside forbid_io: starting a thread inside it is itself forbidden
    worker.join()
    assert written == [True]


# ── 3. the store ─────────────────────────────────────────────────────────────

MR = MrRef(project_id=1, mr_iid=1)
CHECK = NewGateCheck(mr=MR, head_sha="a" * 40, pipeline_id=1, job_id=1, pipeline_project_id=1)


async def test_the_store_refuses_a_coroutine_decider(tmp_path: Path) -> None:
    async def decide(_: GateInputs) -> GateDecided:
        return GateDecided(decision=GateDecision.NOT_NEEDED, outcome=GateOutcome.PASS)

    class AsyncCallable:
        async def __call__(self, _: GateInputs) -> GateDecided:
            return GateDecided(decision=GateDecision.NOT_NEEDED, outcome=GateOutcome.PASS)

    async with SqliteStateStore(tmp_path / "db") as store:
        for bad in (decide, AsyncCallable()):
            with pytest.raises(TypeError, match="plain synchronous function"):
                await store.create_gate_check(CHECK, bad)  # type: ignore[arg-type]
            with pytest.raises(TypeError, match="plain synchronous function"):
                await store.decide_waiting_check(MR, bad)  # type: ignore[arg-type]
        assert await store.get_gate_check("none") is None
        assert await store.integrity_check() == []


async def test_the_store_refuses_a_result_that_is_not_a_decision(tmp_path: Path) -> None:
    async with SqliteStateStore(tmp_path / "db") as store:
        with pytest.raises(StateStoreError, match="returned str, not GateDecided"):
            await store.create_gate_check(CHECK, lambda _: "pass")  # type: ignore[arg-type,return-value]

        def count() -> int:
            return int(store._db.execute("SELECT COUNT(*) FROM gate_checks").fetchone()[0])

        assert await store._run(count) == 0


async def test_the_store_runs_the_decider_on_its_database_thread_inside_the_write_transaction(
    tmp_path: Path,
) -> None:
    seen: dict[str, object] = {}

    async with SqliteStateStore(tmp_path / "db") as store:

        def decide(_: GateInputs) -> GateDecided:
            seen["thread"] = threading.current_thread().name
            seen["in_transaction"] = store._db.in_transaction
            return GateDecided(decision=GateDecision.NOT_NEEDED, outcome=GateOutcome.PASS)

        await store.create_gate_check(CHECK, decide)
    assert str(seen["thread"]).startswith("ai-review-db") and seen["in_transaction"] is True
