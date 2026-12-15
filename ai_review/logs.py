"""Log lines (design §3.7 Logging and Secrets; plan step 18).

The service and its review and question processes write one JSON object per line to standard error: time,
level, logger, message, the review's context (``review_id``, ``step``, ``project``, ``mr`` — null when the
line is not about a review) and, for an error, its stack. The CI job writes plain lines, which its job log
shows to people.

**No secret in any line.** Before a line is written, every known secret value — the service's secrets from
its provider, a child's secrets from its job spec, environment variables whose name says TOKEN, SECRET,
PASSWORD or API_KEY — and anything shaped like a credential (GitLab, OpenAI, Anthropic, AWS, Google and GitHub
token formats, ``Bearer …``) is replaced with ``[REDACTED]``, in the message, its arguments and the stack.
Commit SHAs and other long hexadecimal ids stay readable: they are not secrets and the logs need them.
"""

import json
import logging
import re
import sys
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from types import MappingProxyType
from typing import TextIO

from ai_review.domain.secrets import MIN_SECRET_CHARS

REDACTED = "[REDACTED]"
CONTEXT_FIELDS = ("review_id", "step", "project", "mr")
SECRET_NAME = re.compile(r"TOKEN|SECRET|PASSWORD|API_KEY|PRIVATE_KEY")
TOKEN_SHAPES = re.compile(
    r"\b(?:glpat|gldt|glptt|glrt|glcbt|gloas|glsoat|glffct|glimt|glagent|glwt|glft)-[0-9A-Za-z_-]{16,}"
    r"|\bsk-[A-Za-z0-9_-]{16,}"
    r"|\b(?:AKIA|ASIA|ABIA|ACCA)[0-9A-Z]{16}\b"
    r"|\bAIza[0-9A-Za-z_-]{35}\b"
    r"|\bgh[pousr]_[A-Za-z0-9]{36}\b"
    r"|\bxox[abposr]-[0-9A-Za-z-]{10,}"
    r"|\bBearer\s+[A-Za-z0-9._~+/=-]{8,}"
)

_CONTEXT: ContextVar[Mapping[str, object]] = ContextVar("ai_review_log_context", default=MappingProxyType({}))
_secrets: list[str] = []  # longest first, so a secret containing another is replaced whole


def _no_step() -> str | None:
    return None


_step_source: Callable[[], str | None] = _no_step  # the current task's review step, when not bound


def protect(values: Iterable[str]) -> None:
    """Never write these values (each at least ``MIN_SECRET_CHARS`` long; shorter ones are ordinary text)."""
    known = set(_secrets) | {v for v in values if len(v) >= MIN_SECRET_CHARS}
    _secrets[:] = sorted(known, key=lambda v: (-len(v), v))


def protect_environment(environ: Mapping[str, str]) -> None:
    """Protect the values of environment variables whose names say they are secrets."""
    protect(value for name, value in environ.items() if SECRET_NAME.search(name.upper()))


def forget_secrets() -> None:
    """For tests: start again with no known secret."""
    _secrets.clear()


def redact(text: str) -> str:
    for value in _secrets:
        if value in text:
            text = text.replace(value, REDACTED)
    return TOKEN_SHAPES.sub(REDACTED, text)


@contextmanager
def bound(**fields: object) -> Iterator[None]:
    """Lines written inside the block carry these context fields (``review_id``, ``project``, ``mr``…)."""
    token = _CONTEXT.set({**_CONTEXT.get(), **fields})
    try:
        yield
    finally:
        _CONTEXT.reset(token)


def set_step(step: str | None) -> None:
    """The review step the current task is in, for the lines it writes from now on."""
    _CONTEXT.set({**_CONTEXT.get(), "step": step})


class JsonLines(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        context = _CONTEXT.get()
        line: dict[str, object] = {
            "time": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds")[:-6] + "Z",
            "level": record.levelname,
            "logger": record.name,
            "message": redact(record.getMessage()),
            **{name: context.get(name) for name in CONTEXT_FIELDS},
        }
        if line["step"] is None:
            line["step"] = _step_source()
        if record.exc_info:
            line["error"] = redact(self.formatException(record.exc_info))
        if record.stack_info:
            line["stack"] = redact(self.formatStack(record.stack_info))
        return json.dumps(line, ensure_ascii=False)


PROGRESS = "ai_review.progress"  # a review's step lines (ai_review/application/progress.py)
HTTP_LOGGERS = ("httpx", "httpcore")  # one line per request at INFO: shown only at DEBUG


class PlainLines(logging.Formatter):
    """For people: a review's progress as ``ai-review: <line>``; other lines with time, level, logger."""

    def __init__(self) -> None:
        super().__init__("%(asctime)s %(levelname)s %(name)s %(message)s")

    def format(self, record: logging.LogRecord) -> str:
        if record.name == PROGRESS:
            return redact(f"ai-review: {record.getMessage()}")
        return redact(super().format(record))


class _Handler(logging.StreamHandler):  # type: ignore[type-arg]
    """Ours, so a second ``configure`` replaces it and leaves other handlers (a test runner's) alone."""


def configure(
    environ: Mapping[str, str],
    *,
    stream: TextIO | None = None,
    json_lines: bool = True,
    step: Callable[[], str | None] | None = None,
    default_level: str = "INFO",
) -> None:
    """The process's log handler: ``LOG_LEVEL`` (else ``default_level``), JSON or plain lines, redacted. The
    HTTP client's line per request shows only at DEBUG. ``step`` tells the current task's review step (the
    review process passes the engine's own record of it)."""
    global _step_source
    _step_source = step or _no_step
    handler = _Handler(stream or sys.stderr)
    handler.setFormatter(JsonLines() if json_lines else PlainLines())
    root = logging.getLogger()
    for old in [h for h in root.handlers if isinstance(h, _Handler)]:
        root.removeHandler(old)
    root.addHandler(handler)
    level = (environ.get("LOG_LEVEL") or default_level).upper()
    root.setLevel(level)
    for name in HTTP_LOGGERS:
        logging.getLogger(name).setLevel(logging.NOTSET if level == "DEBUG" else logging.WARNING)
    logging.captureWarnings(True)
