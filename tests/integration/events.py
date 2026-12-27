"""What the integration tests wait on: events, never a clock (test plan §5.1, as changed 2026-12-23).

One stream, fed by
- GitLab's webhooks of every project of the run (push, MR, comment, pipeline and job events), delivered to a
  small HTTP server in the test container;
- the Tier 2 service's log, line by line (``kubectl logs -f`` of each of its pods), and its pods' changes
  (``kubectl get pods -w``): a review's start and end, a comment GitLab could not be asked about, a pod that
  became ready.

``Events.until(check)`` checks, and checks again after each new event, until ``check`` returns something
truthy. A check runs after the event that can make it true, because each source reports a change after it is
made: GitLab sends a webhook after it has saved what it reports, the service logs a review's end after it
has written its status, Kubernetes reports a pod after it has changed. No wait has a time limit: when what a
test waits for never happens, the test waits; the run's own end (a job's time limit in GitLab, a review's in
the service) makes every wait end."""

import json
import os
import socket
import subprocess
import threading
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

WEBHOOK_PORT = 8099
HOOK_EVENTS = {
    "push_events": True,
    "merge_requests_events": True,
    "note_events": True,
    "pipeline_events": True,
    "job_events": True,
}


class Events:
    """Every event since the start, in the order they arrived; waits for the next one."""

    def __init__(self) -> None:
        self._changed = threading.Condition()
        self.seen: list[tuple[str, Any]] = []
        self._followed: dict[str, subprocess.Popen[str]] = {}
        self._processes: list[subprocess.Popen[str]] = []
        self._server: ThreadingHTTPServer | None = None

    # ── waiting ──────────────────────────────────────────────────────────────

    def add(self, source: str, event: Any) -> None:
        with self._changed:
            self.seen.append((source, event))
            self._changed.notify_all()

    def count(self) -> int:
        with self._changed:
            return len(self.seen)

    def after(self, count: int) -> None:
        """Until there are more than ``count`` events."""
        with self._changed:
            self._changed.wait_for(lambda: len(self.seen) > count)

    def until[T](self, check: Callable[[], T | None]) -> T:
        """``check`` now, then again after each new event, until its answer is truthy; that answer."""
        while True:
            count = self.count()
            if found := check():
                return found
            self.after(count)

    def line(self, wanted: Callable[[str], bool], since: int = 0) -> str:
        """The first line of the service's log, from event ``since`` on, that is ``wanted``."""

        def find() -> str | None:
            with self._changed:
                lines = [e for s, e in self.seen[since:] if s == "service"]
            return next((line for line in lines if wanted(line)), None)

        return self.until(find)

    # ── GitLab's webhooks ────────────────────────────────────────────────────

    def serve(self) -> str:
        """Start receiving webhooks; the URL GitLab is to send them to."""
        events = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # the name http.server calls
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                self.send_response(204)
                self.end_headers()
                try:
                    events.add("gitlab", json.loads(body))
                except ValueError:
                    events.add("gitlab", None)

            def log_message(self, format: str, *args: Any) -> None:  # quiet
                return

        self._server = ThreadingHTTPServer(("0.0.0.0", WEBHOOK_PORT), Handler)
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        address = socket.gethostbyname(socket.gethostname())  # this container's on the cluster's network
        return f"http://{address}:{WEBHOOK_PORT}/"

    # ── the service's pods and log ───────────────────────────────────────────

    def follow_service(self, namespace: str, selector: str) -> None:
        """Each change of the service's pods is an event, and each line any of them logs."""
        watch = self._kubectl("-n", namespace, "get", "pods", "-l", selector, "-w", "-o", "name")
        threading.Thread(target=self._pods, args=(watch, namespace), daemon=True).start()

    def _pods(self, watch: subprocess.Popen[str], namespace: str) -> None:
        assert watch.stdout is not None
        for line in watch.stdout:
            pod = line.strip()
            self.add("pod", pod)
            following = self._followed.get(pod)
            # a pod still starting has no log to follow yet: its next change (running) starts the follower;
            # a follower started again reads the log from its start, and a line seen twice is two events
            if pod and (following is None or following.poll() is not None):
                self._followed[pod] = logs = self._kubectl("-n", namespace, "logs", "-f", pod)
                threading.Thread(target=self._lines, args=(logs,), daemon=True).start()

    def _lines(self, logs: subprocess.Popen[str]) -> None:
        assert logs.stdout is not None
        for line in logs.stdout:
            self.add("service", line)

    def _kubectl(self, *args: str) -> subprocess.Popen[str]:
        process = subprocess.Popen(
            ["docker", "exec", "-i", os.environ["IT_SERVER"], "kubectl", *args],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
        )
        self._processes.append(process)
        return process

    def close(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
        for process in self._processes:
            process.kill()
            process.wait()
            if process.stdout is not None:
                process.stdout.close()


class Peak:
    """The highest value ``measure`` gives, measured now and again after each event, until ``stop``."""

    def __init__(self, events: Events, measure: Callable[[], int]) -> None:
        self.events, self.measure, self.peak = events, measure, 0
        self._stopped = False
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self) -> None:
        while not self._stopped:
            count = self.events.count()
            self.peak = max(self.peak, self.measure())
            self.events.after(count)

    def stop(self) -> int:
        self._stopped = True
        self.events.add("test", "stop")  # wakes the measuring thread, which ends
        self._thread.join()
        return self.peak
