"""A stand-in review process for supervisor tests: a real OS process speaking the review-process protocol
(application/review_process.py) and acting out one behaviour.

    python -m tests.support.fake_review_process BEHAVIOUR ENGINE_JSON SPEC_DUMP

It reads the job spec from standard input, writes it to SPEC_DUMP (so a test can see what the supervisor
sent) and then:

=================  ======================================================================================
``succeed``        reports progress, two steps and one LLM call, then the result read from ENGINE_JSON
``fail``           reports a provider outage in batch 1 of 2
``crash``          reaches batch 2 of 3, then exits with code 3 and no last word
``hang``           reaches batch 2 of 3, then waits forever (a limit or a kill must end it)
``steps``          saves a step every 50 ms; after ``drain`` or ``cancel`` it stops after the next one
``ignore``         saves steps but ignores ``drain`` (the grace period must end it)
``fill``           writes 2 MB into its work directory, then waits forever
``allocate``       reaches batch 2 of 3, really allocates 300 MB (every page written), then waits forever
``superseded``     says the MR's head moved
``garbage``        writes a line that is not JSON and an unknown message, then succeeds
``reserve``        one scope call (1200 in, 80 out), then asks to reserve 10 000 in / 1 000 out and writes the
                   answer to SPEC_DUMP + ``.answer``; waits for a file ``release`` next to SPEC_DUMP, then
                   succeeds if it was granted or fails with ``daily_budget`` if it was refused
=================  ======================================================================================
"""

import json
import os
import sys
import threading
import time
from pathlib import Path


def send(message: dict[str, object]) -> None:
    sys.stdout.write(json.dumps(message) + "\n")
    sys.stdout.flush()


def step(name: str, part: int = 0) -> None:
    send({"type": "step", "step": name, "part": part, "digest": f"d-{name}-{part}", "output": {"n": part}})


def main() -> int:
    behaviour, engine_path, dump = sys.argv[1], Path(sys.argv[2]), Path(sys.argv[3])
    spec = sys.stdin.readline()
    dump.write_bytes(spec.encode())
    control: list[str] = []
    answers: list[dict[str, object]] = []

    def listen() -> None:
        for line in iter(sys.stdin.readline, ""):
            message = json.loads(line)
            if message["type"] in ("reserved", "refused"):
                answers.append(message)
            else:
                control.append(message["type"])

    threading.Thread(target=listen, daemon=True).start()
    send({"type": "progress", "step": "prepare", "batch": None})
    if behaviour in ("succeed", "garbage"):
        if behaviour == "garbage":
            sys.stdout.write("this is not a message\n")
            send({"type": "mystery"})
        send({"type": "progress", "step": "triage", "batch": None})
        send(
            {
                "type": "usage",
                "call_no": 1,
                "step": "triage",
                "part": 0,
                "provider": "openai_compatible",
                "model": "qwen",
                "input_tokens": 1200,
                "output_tokens": 80,
                "cached_input_tokens": 0,
            }
        )
        step("triage")
        send({"type": "progress", "step": "review", "batch": None})
        step("review")
        send({"type": "result", "engine": json.loads(engine_path.read_bytes())})
    elif behaviour == "fail":
        send({"type": "progress", "step": "review", "batch": None})
        send(
            {
                "type": "failure",
                "failure": {
                    "kind": "provider_unavailable",
                    "step": "review",
                    "batch": None,
                    "provider": "openai_compatible",
                    "detail": None,
                },
            }
        )
    elif behaviour in ("crash", "hang"):
        send({"type": "progress", "step": "review", "batch": None})
        if behaviour == "crash":
            return 3
        while True:
            time.sleep(1)
    elif behaviour in ("steps", "ignore"):
        part = 0
        while True:
            part += 1
            step("investigate", part)
            if control and behaviour == "steps":
                send({"type": "stopped", "reason": control[0]})
                return 0
            time.sleep(0.05)
    elif behaviour == "allocate":
        send({"type": "progress", "step": "review", "batch": None})
        held = b"x" * 300_000_000  # bytes filled with data: every page is resident
        while held:
            time.sleep(1)
    elif behaviour == "fill":
        work = Path(os.environ["AI_REVIEW_WORK_DIR"])
        (work / "blob").write_bytes(b"x" * 2_000_000)
        while True:
            time.sleep(1)
    elif behaviour == "reserve":
        send({"type": "progress", "step": "triage", "batch": None})
        usage = {"call_no": 1, "step": "triage", "part": 0, "provider": "openai_compatible", "model": "qwen"}
        send({"type": "usage", **usage, "input_tokens": 1200, "output_tokens": 80, "cached_input_tokens": 0})
        send({"type": "reserve", "input_tokens": 10_000, "output_tokens": 1_000})
        while not answers:
            time.sleep(0.02)
        Path(f"{dump}.answer").write_bytes(json.dumps(answers[0]).encode())
        while not (dump.parent / "release").exists():
            time.sleep(0.02)
        if answers[0]["type"] == "refused":
            send({"type": "failure", "failure": {"kind": "daily_budget", "step": "triage", "batch": None,
                  "provider": None, "detail": answers[0]["detail"]}})  # fmt: skip
        else:
            send({"type": "result", "engine": json.loads(engine_path.read_bytes())})
    elif behaviour == "superseded":
        send({"type": "superseded"})
    return 0


if __name__ == "__main__":
    sys.exit(main())
