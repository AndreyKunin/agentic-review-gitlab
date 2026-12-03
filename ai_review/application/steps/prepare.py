"""Step 0: prepare (design §4.3) — code only, reads only.

Decides the review range, lists the changed files without ignored paths, collects the open findings of earlier
reviews, reads the secret-detection report (values stay in memory, in the ``Redactor``; each secret becomes a
critical finding that names file, line, commit and rule, design §3.7) and draws the repository map for the
scope step.
"""

from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any

from ai_review.application.steps.model import (
    ChangedFileData,
    FindingData,
    OpenFinding,
    PreparedReview,
    SecretLocation,
)
from ai_review.domain.findings import Finding, FindingState, Severity, Side
from ai_review.domain.review_state import ReviewState
from ai_review.domain.scope import is_clean_repository_path
from ai_review.domain.secrets import FoundSecret, Redactor, SecretValue
from ai_review.ports.gitlab import BotThread
from ai_review.ports.tools import AnalyserReport
from ai_review.ports.workspace import Workspace

MAP_DEPTH = 3
MAP_CHARS = 8_000
PATHS_BYTES = 4_000_000
MANIFESTS = frozenset(
    {
        "package.json", "pyproject.toml", "setup.py", "setup.cfg", "requirements.txt", "go.mod", "Cargo.toml",
        "pom.xml", "build.gradle", "build.gradle.kts", "Gemfile", "composer.json", "Dockerfile", "Chart.yaml",
        "Makefile", "CMakeLists.txt", "ai-review-rules.yaml",
    }
)  # fmt: skip
SECRET_FORMAT = "gitlab-secret-detection"


@dataclass(frozen=True)
class Prepared:
    review: PreparedReview
    redact: Redactor  # in memory only: holds the secret values
    secret_findings: tuple[FindingData, ...]


def is_ignored(path: str, patterns: Sequence[str]) -> bool:
    candidate = PurePosixPath(path)
    return any(candidate.full_match(pattern) for pattern in patterns)


def open_findings(state: ReviewState | None, threads: Sequence[BotThread]) -> list[OpenFinding]:
    """Findings still open: not fixed or obsolete, and — when they have a thread — not resolved or deleted by
    a
    person (design §3.6; a finding whose thread is gone was accepted by deleting it)."""
    if state is None:
        return []
    by_finding = {t.finding_id: t for t in threads}
    found = []
    for finding_id, tracked in sorted(state.findings.items()):
        if tracked.state is not FindingState.OPEN:
            continue
        if tracked.has_thread and (finding_id not in by_finding or by_finding[finding_id].resolved):
            continue
        found.append(
            OpenFinding(
                id=finding_id,
                severity=tracked.severity.value,
                file=tracked.file,
                line=tracked.line,
                title=tracked.title,
                key=tracked.key,
                evidence=tracked.evidence,
                has_thread=tracked.has_thread,
            )
        )
    return found


def _object(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def found_secrets(report: AnalyserReport | None) -> list[FoundSecret]:
    """Secrets of a GitLab secret-detection report: rule, file, line, commit and the matched value."""
    if report is None or report.format != SECRET_FORMAT:
        return []
    secrets = []
    for item in _object(report.content).get("vulnerabilities") or []:
        if not isinstance(item, dict):
            continue
        location = _object(item.get("location"))
        file = str(location.get("file") or "")
        if not is_clean_repository_path(file):
            continue
        identifiers = [i for i in item.get("identifiers") or [] if isinstance(i, dict)]
        rule = str(
            item.get("name") or (identifiers[0].get("name") if identifiers else "") or "secret"
        ).strip()
        line = location.get("start_line")
        commit = _object(location.get("commit")).get("sha")
        secrets.append(
            FoundSecret(
                rule=" ".join(rule.split())[:100] or "secret",
                file=file,
                line=line if isinstance(line, int) and not isinstance(line, bool) and line > 0 else None,
                commit=str(commit) if commit else None,
                value=SecretValue(str(item.get("raw_source_code_extract") or "")),
            )
        )
    return secrets


def secret_finding(secret: FoundSecret) -> FindingData:
    where = f"{secret.file}" + (f" line {secret.line}" if secret.line else "")
    commit = f", commit {secret.commit[:12]}" if secret.commit else ""
    finding = Finding.create(
        severity=Severity.CRITICAL,
        category="secret",
        component=None,
        file=secret.file,
        line=secret.line,
        side=Side.NEW,
        title=f"Secret in the code: {secret.rule}",
        explanation_md=(
            f"GitLab Secret Detection found a secret ({secret.rule}) in {where}{commit}. It is in the Git "
            "history "
            "even if a later commit removes it."
        ),
        evidence=f"{secret.rule} in {where}{commit}",
        suggestion="Remove the secret from the code and rotate it: treat it as leaked.",
        rule_id=None,
    )
    return FindingData.of(finding, "secret detection")


def repository_map(paths: Sequence[str], truncated: bool) -> str:
    """Directories to depth 3 with their file counts, and where the build manifests are."""
    counts: Counter[str] = Counter()
    manifests = []
    for path in paths:
        parts = path.split("/")
        for depth in range(1, min(len(parts), MAP_DEPTH + 1)):
            counts["/".join(parts[:depth]) + "/"] += 1
        if parts[-1] in MANIFESTS:
            manifests.append(path)
    lines = [f"{directory} ({count} files)" for directory, count in sorted(counts.items())]
    text = "Directories:\n" + ("\n".join(lines) or "(only top-level files)")
    text += "\n\nBuild manifests:\n" + ("\n".join(sorted(manifests)) or "(none)")
    if truncated:
        text += "\n\n(the repository is larger than the map shows)"
    if len(text) > MAP_CHARS:
        text = text[:MAP_CHARS].rsplit("\n", 1)[0] + "\n(map cut)"
    return text


async def prepare(
    *,
    workspace: Workspace,
    ignore: Sequence[str],
    full: bool,
    state: ReviewState | None,
    threads: Sequence[BotThread],
    secret_report: AnalyserReport | None,
) -> Prepared:
    head = workspace.head_sha
    last = state.last_reviewed_sha if state is not None else None
    if full or last is None or not await workspace.is_ancestor(last):
        kind, base = "full", workspace.merge_base
    elif last == head:
        kind, base = "recheck_only", head
    else:
        kind, base = "re_review", last
    changed = [] if kind == "recheck_only" else await workspace.changed_files(base, head)
    kept = [f for f in changed if not is_ignored(f.path, ignore)]
    paths, truncated = await workspace.list_paths(head, PATHS_BYTES)
    secrets = found_secrets(secret_report)
    review = PreparedReview(
        kind=kind,
        head_sha=head,
        base_sha=base,
        merge_base=workspace.merge_base,
        target_sha=workspace.target_sha,
        changed_files=tuple(
            ChangedFileData(
                path=f.path,
                old_path=f.old_path,
                change=f.change,
                added_lines=f.added_lines,
                removed_lines=f.removed_lines,
                binary=f.binary,
            )
            for f in kept
        ),
        ignored_files=tuple(f.path for f in changed if is_ignored(f.path, ignore)),
        open_findings=tuple(open_findings(state, threads)),
        secrets=tuple(
            SecretLocation(rule=s.rule, file=s.file, line=s.line, commit=s.commit) for s in secrets
        ),
        secret_detection_ran=secret_report is not None,
        repository_map=repository_map(paths, truncated),
    )
    return Prepared(
        review=review,
        redact=Redactor(secrets),
        secret_findings=tuple(dict.fromkeys(secret_finding(s) for s in secrets)),
    )
