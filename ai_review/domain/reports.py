"""Analyser reports of the MR's pipeline, read (design §3.7, §4.3).

Formats: GitLab's security reports (``gitlab-sast``, ``gitlab-secret-detection``,
``gitlab-dependency-scanning``: ``vulnerabilities[]`` with ``location.file`` / ``start_line``) and GitLab Code
Quality (``gitlab-code-quality``: issues with ``location.path`` and ``lines.begin`` or
``positions.begin.line``). Each entry becomes ``path:line [severity] rule — message``. A secret-detection
entry carries its rule only — never the matched text, which is the secret.

Pure: shared by the ``analyser_reports`` tool and the redesigned engine, which tells triage and the review
what the analysers already reported (plan R4).
"""

from dataclasses import dataclass
from typing import Any

MAX_MESSAGE_CHARS = 300
SECURITY_FORMATS = {"gitlab-sast", "gitlab-secret-detection", "gitlab-dependency-scanning"}
CODE_QUALITY_FORMAT = "gitlab-code-quality"


@dataclass(frozen=True)
class ReportEntry:
    path: str
    line: int | None
    severity: str
    rule: str
    message: str


def _text(value: Any) -> str:
    return " ".join(str(value).split())[:MAX_MESSAGE_CHARS] if value is not None else ""


def _line(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


def _object(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _security(format_name: str, content: Any) -> list[ReportEntry]:
    secret = format_name == "gitlab-secret-detection"
    entries = []
    for item in _object(content).get("vulnerabilities") or []:
        if not isinstance(item, dict):
            continue
        location = _object(item.get("location"))
        dependency_files = location.get("dependency_files")
        first_dependency = (
            _object(dependency_files[0]) if isinstance(dependency_files, list) and dependency_files else {}
        )
        path = location.get("file") or first_dependency.get("path", "")
        identifiers = [i for i in item.get("identifiers") or [] if isinstance(i, dict)]
        rule = _text(item.get("name") or (identifiers[0].get("name") if identifiers else "") or "finding")
        message = "" if secret else _text(item.get("message") or item.get("description"))
        severity = _text(item.get("severity")).lower()
        entries.append(ReportEntry(str(path), _line(location.get("start_line")), severity, rule, message))
    return entries


def _code_quality(content: Any) -> list[ReportEntry]:
    entries = []
    for item in content if isinstance(content, list) else []:
        if not isinstance(item, dict):
            continue
        location = _object(item.get("location"))
        begin = _object(_object(location.get("positions")).get("begin"))
        line = _line(_object(location.get("lines")).get("begin")) or _line(begin.get("line"))
        entries.append(
            ReportEntry(
                str(location.get("path", "")),
                line,
                _text(item.get("severity")).lower(),
                _text(item.get("check_name") or "check"),
                _text(item.get("description")),
            )
        )
    return entries


def entries_of(format_name: str, content: Any) -> list[ReportEntry] | None:
    """A report's entries, or None when its format is not one the reviewer reads."""
    if format_name in SECURITY_FORMATS:
        return _security(format_name, content)
    if format_name == CODE_QUALITY_FORMAT:
        return _code_quality(content)
    return None


def entry_line(entry: ReportEntry) -> str:
    """``path:line [severity] rule — message``, as the model reads it."""
    tail = f" — {entry.message}" if entry.message else ""
    return f"{entry.path}:{entry.line or '-'} [{entry.severity or 'unknown'}] {entry.rule}{tail}"
