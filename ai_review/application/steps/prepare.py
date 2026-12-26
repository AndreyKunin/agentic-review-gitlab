"""Step 0: prepare (design §4.3) — code only, reads only.

Decides the review range, lists the changed files without ignored paths, collects the open findings of earlier
reviews, reads the secret-detection report (values stay in memory, in the ``Redactor``; each secret becomes a
critical finding that names file, line, commit and rule, design §3.7) and draws the repository map for the
scope step.
"""

import dataclasses
import re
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
from ai_review.domain.review_state import ReviewState, is_sha
from ai_review.domain.scope import is_clean_repository_path
from ai_review.domain.secrets import FoundSecret, Redactor, SecretValue, armored, opens_block
from ai_review.ports.gitlab import BotThread
from ai_review.ports.tools import AnalyserReport
from ai_review.ports.workspace import Workspace, WorkspaceError, WorkspaceErrorKind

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
BINARY_KEY = "binary"  # the category (and state-block key) of a binary file's finding
SECRET_SOURCE = "secret detection"  # the source of a finding made from Secret Detection's report
SECRET_TITLE = "Secret in the code: "  # a match's finding title, before its rule
SECRET_FILE_BYTES = 2_000_000  # read of a file whose secret may run on past its reported value


@dataclass(frozen=True)
class Prepared:
    review: PreparedReview
    redact: Redactor  # in memory only: holds the secret values
    secret_findings: tuple[FindingData, ...]
    # binary files the reviewed range adds or changes: critical, blocking (user decision 2026-12-09)
    binary_findings: tuple[FindingData, ...] = ()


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
                found_sha=tracked.found_sha,
                note=_visible(by_finding[finding_id].body) if finding_id in by_finding else "",
                replies=tuple(
                    f"@{n.author}: {_visible(n.body)}"
                    for n in (by_finding[finding_id].replies if finding_id in by_finding else ())
                    if not n.by_bot and _visible(n.body)
                ),
            )
        )
    return found


_HIDDEN = re.compile(r"<!--.*?-->", re.DOTALL)
NOTE_CHARS = 2_000  # the finding's note and each reply, cut


def _visible(body: str) -> str:
    """A note as people read it: hidden markers and details left out, cut to ``NOTE_CHARS``."""
    text = _HIDDEN.sub("", body).strip()
    return text if len(text) <= NOTE_CHARS else text[: NOTE_CHARS - 1] + "…"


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


async def whole_secrets(workspace: Workspace, secrets: Sequence[FoundSecret]) -> list[FoundSecret]:
    """``secrets``, and for one whose value opens an armored block (a private key reported by its BEGIN
    line) the whole block as it is in its file at its commit and at the head, so that every line of it is
    redacted (F-a3b59c34). A commit the workspace does not have (rewritten history) is passed over; any
    other failure to read the file stops the review, which never sends a key it could not hide (the next
    review of the Tier 3 MR, 2026-12-26: a failed read left the key's body unhidden, and nobody was told)."""
    whole = list(secrets)
    for secret in secrets:
        value = secret.value.reveal()
        if not opens_block(value):
            continue
        for ref in dict.fromkeys(r for r in (secret.commit, workspace.head_sha) if r):
            try:
                entry = await workspace.entry(ref, secret.file)
            except WorkspaceError as error:
                if error.kind is WorkspaceErrorKind.GIT and ref != workspace.head_sha:
                    continue  # a commit the workspace does not have
                raise
            if entry is None or entry.kind != "file":
                continue
            content, _ = await workspace.read_blob(entry.object_id, SECRET_FILE_BYTES)
            block = armored(value, content.decode("utf-8", errors="replace"), secret.line)
            if block != value:
                whole.append(dataclasses.replace(secret, value=SecretValue(block)))
    return whole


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
        title=f"{SECRET_TITLE}{secret.rule}",
        explanation_md=(
            f"GitLab Secret Detection found a secret ({secret.rule}) in {where}{commit}. It is in the Git "
            "history "
            "even if a later commit removes it."
        ),
        evidence=f"{secret.rule} in {where}{commit}",
        suggestion="Remove the secret from the code and rotate it: treat it as leaked.",
        rule_id=None,
    )
    data = FindingData.of(finding, SECRET_SOURCE)
    added_in = secret.commit.lower() if secret.commit and is_sha(secret.commit.lower()) else None
    return data.model_copy(update={"commit": added_in})  # the code is the commit's that added it


async def range_diff(
    workspace: Workspace, review: PreparedReview, paths: Sequence[str], context_lines: int, max_bytes: int
) -> str:
    """The reviewed diff of ``paths``: ``base_sha..head``, and ``merge_base..head`` for files carried from a
    partial review."""
    carried = [p for p in paths if p in review.carried]
    rest = [p for p in paths if p not in review.carried]
    parts = []
    if rest:
        parts.append(
            (await workspace.diff(review.base_sha, review.head_sha, rest, context_lines, max_bytes)).text
        )
    if carried:
        merged = await workspace.diff(review.merge_base, review.head_sha, carried, context_lines, max_bytes)
        parts.append(merged.text)
    return "".join(part if part.endswith("\n") or not part else part + "\n" for part in parts)


def binary_finding(path: str) -> FindingData:
    """A binary file added or changed by the MR (user decision 2026-12-09): critical, so it blocks; people
    who want the file reply why and resolve the thread (design §3.6, *Disputing a finding*)."""
    finding = Finding.create(
        severity=Severity.CRITICAL,
        category=BINARY_KEY,
        component=None,
        file=path,
        line=None,
        side=Side.NEW,
        title=f"Binary file in the merge request: {PurePosixPath(path).name}",
        explanation_md=(
            f"The merge request adds or changes the binary file {path}. Binary files cannot be reviewed, "
            "make the repository grow with every version, and may hide executables or data that do not "
            "belong in the code."
        ),
        evidence=f"binary file {path}",
        suggestion=(
            "Remove it from the merge request and keep it in a package or artifact registry, or in Git LFS. "
            "If it must be here, reply why in this thread and resolve it."
        ),
        rule_id=None,
    )
    return FindingData.of(finding, "binary files")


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
    """On a commit already reviewed (a rerun, a Retry, ``/ai-review``) the last review's range is reviewed
    again — where that diff began, else the whole MR — with the open findings rechecked and new replies judged
    (user decisions 2026-12-12 and 2026-12-13: never a recheck without the diff, never a reused outcome)."""
    head = workspace.head_sha
    last = state.last_reviewed_sha if state is not None else None
    unread = set(state.unread) if state is not None else set()
    if full or last is None or not await workspace.is_ancestor(last):
        kind, base = "full", workspace.merge_base
    elif last == head and not unread:
        previous = state.last_reviewed_base if state is not None else None
        known = previous is not None and previous != head and await workspace.is_ancestor(previous)
        kind, base = "repeat", previous if known and previous is not None else workspace.merge_base
    else:  # new commits, or files a partial review left unread on this very commit
        kind, base = "re_review", last
    changed = await workspace.changed_files(base, head)
    from_target: list[str] = []
    carried: list[str] = []
    if kind in ("re_review", "repeat") and base != workspace.merge_base:
        # since the last review, but part of the MR's own diff: a target branch merged into the MR brings
        # changes of files the MR does not change (they are not reviewed), and its merge base moves with it
        own = {f.path: f for f in await workspace.changed_files(workspace.merge_base, head)}
        from_target = sorted(f.path for f in changed if f.path not in own)
        # files the last review could not read come with their whole MR diff (gone from the MR: dropped)
        carried = sorted(unread & set(own))
        changed = [f for f in changed if f.path in own and f.path not in carried]
        changed += [own[path] for path in carried]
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
        from_target=tuple(from_target),
        carried=tuple(carried),
        open_findings=tuple(open_findings(state, threads)),
        secrets=tuple(
            SecretLocation(rule=s.rule, file=s.file, line=s.line, commit=s.commit) for s in secrets
        ),
        secret_detection_ran=secret_report is not None,
        repository_map=repository_map(paths, truncated),
    )
    binaries = sorted({f.path for f in changed if f.binary and f.change != "deleted"})
    return Prepared(
        binary_findings=tuple(binary_finding(path) for path in binaries),
        review=review,
        redact=Redactor(await whole_secrets(workspace, secrets)),
        # each one goes to the verifier, which judges by reasoning, the value hidden, whether it is a real
        # secret (user decision 2026-12-25: no word lists or patterns)
        secret_findings=tuple(dict.fromkeys(secret_finding(s) for s in secrets)),
    )
