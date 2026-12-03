"""A review or question process exits cleanly while its supervisor still holds its standard input open.

A red test found every such process aborting at exit — "Fatal Python error: _enter_buffered_busy: could not
acquire lock for <stdin> at interpreter shutdown" — because the thread waiting for control messages was
blocked inside the buffered reader (plan step 18, found by F-SEC-03's check that every log line is JSON).
"""

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CHILD = """
import asyncio, sys
from ai_review.cli import _line_reader, _stdio_channel

async def main() -> None:
    channel = _stdio_channel(reader, sys.stdout.buffer)
    channel.send({"type": "result"})
    message = await channel.receive()
    channel.send({"type": "got", "message": message})

reader = _line_reader(sys.stdin.buffer)  # as review_process_main reads it
line = reader.readline()  # the job spec
asyncio.run(main())
"""


def test_a_child_exits_cleanly_while_its_stdin_stays_open() -> None:
    with subprocess.Popen(
        [sys.executable, "-c", CHILD], cwd=ROOT, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    ) as child:  # fmt: skip
        assert child.stdin is not None and child.stdout is not None and child.stderr is not None
        # the spec and an early control message in one write: both may land in the same read
        child.stdin.write(b'{"spec": 1}\n{"type": "drain"}\n')
        child.stdin.flush()
        out = [child.stdout.readline(), child.stdout.readline()]
        code = child.wait(timeout=30)  # stdin is still open: the supervisor has not closed it
        err = child.stderr.read().decode()
    assert b'"result"' in out[0]
    assert b'"drain"' in out[1]  # the control message sent with the spec was not lost
    assert "Fatal Python error" not in err, err
    assert code == 0, err
