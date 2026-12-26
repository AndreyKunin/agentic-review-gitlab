"""Step 5: verify new candidates and recheck open findings (design §4.3 step 5, D3; plan R6).

**Without a call.** Duplicates (same fingerprint) are merged, keeping the highest severity. A candidate is
rejected when its fingerprint is already tracked in the MR (a thread, a row, or accepted by a person) or when
its line is not in the diff of the review range. A confirmed finding records the commit whose code it is
about (``commit``: the head, the base for a removed line, the scanner's commit for a secret). An open finding
whose file is gone is obsolete; one whose evidence (whitespace ignored) is still in the file is still
present. Each of GitLab Secret Detection's matches (S1, S2, ...) goes to the verifier with the code around it,
the value hidden as ``[REDACTED: <rule>]``: it judges by reasoning, in whatever language the code is written,
whether the value is a real secret (user decision 2026-12-25: no word lists or patterns in the code). A
real one is confirmed as critical; one it judges no real secret is not raised and counted
(``placeholders``), and an open finding of an earlier review for it becomes ``placeholder``. Without a
verdict (no answer, or the limit reached) a match is a real secret: a doubt never hides one.
Binary-file findings (``prepare``) are facts too: an open one is still present while its file is binary at the
head.

**In groups.** Everything else is checked by ``model.verifier_model`` in as few conversations as fit:
everything in one when it holds at most ``review.verify.max_items_per_call`` items and
``max_tokens_per_call`` tokens; otherwise in groups by file — a file's findings checked together — run in
parallel. Each item comes with the code around it; an earlier finding raised on another commit comes with the
code where it was found and the code at the head where that line is now — a recheck reads the finding's code
even when nothing was pushed since (UAT 2026-12-13). The verifier confirms a candidate only if the code
supports it, and the higher of the reported and the judged severity counts (user decision 2026-12-11: a doubt
never takes a finding below the gate); for an open finding it says still present, fixed or obsolete.
A candidate it gives no verdict for is rejected (a doubtful finding is noise); an open finding it gives no
recheck for stays open. A group that reaches the per-review limit leaves its items unverified (the review is
partial).
"""

import asyncio
import re
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from typing import Literal

from ai_review.application import prompts
from ai_review.application.agent_loop import AgentLoopError
from ai_review.application.budget_guard import ReviewLimitReached
from ai_review.application.steps import EngineContext
from ai_review.application.steps.model import (
    FindingData,
    OpenFinding,
    PreparedReview,
    Recheck,
    Rejection,
    UsageData,
    VerdictsSubmission,
    VerifyResult,
)
from ai_review.application.steps.prepare import BINARY_KEY, SECRET_SOURCE, SECRET_TITLE, range_diff
from ai_review.domain.code import render, snippet
from ai_review.domain.diff import FileDiff, estimate_tokens, split_diff
from ai_review.domain.findings import Severity
from ai_review.domain.fingerprints import normalise_evidence
from ai_review.ports.tools import ReviewRange

VERIFY_TURNS = 3  # a group may read a little more before it answers
DIFF_BYTES = 16_000_000
BLOB_BYTES = 2_000_000
CODE_LINES, CODE_MARGIN = 80, 15  # the code shown with each item
LINE_CHARS = 400  # a longer line (minified code) is shown as windows of it, around what the item is about
LINE_WINDOWS = 4  # at most so many windows of one long line


def short_line(line: str, marks: Sequence[str] = ()) -> str:
    """``line``, already redacted, cut to windows of ``LINE_CHARS`` around the item's ``marks`` (its own
    hidden value, its evidence; the longest first, at most ``LINE_WINDOWS``), else around the first
    ``[REDACTED``, else its start: a minified line sent whole made a review fail on every rerun (the review
    of the Tier 3 MR, 2026-12-25), and one window around the first hidden value showed an item another
    secret or none of its code (the next review, 2026-12-26). Redacted first, so no part of a value is cut
    free of its redaction."""
    if len(line) <= LINE_CHARS:
        return line
    spots: list[int] = []
    for mark in sorted({m for m in marks if m}, key=len, reverse=True):
        spots += [found.start() for found in re.finditer(re.escape(mark), line)]
    if not spots:
        spots = [max(line.find("[REDACTED"), 0)]
    windows: list[tuple[int, int]] = []
    for at in sorted(set(spots[:LINE_WINDOWS])):
        start = max(0, at - LINE_CHARS // 2)
        end = min(len(line), start + LINE_CHARS)
        if windows and start <= windows[-1][1]:
            windows[-1] = (windows[-1][0], max(end, windows[-1][1]))
        else:
            windows.append((start, end))
    shown = "…".join(line[start:end] for start, end in windows)
    return ("…" if windows[0][0] else "") + shown + ("…" if windows[-1][1] < len(line) else "")


BINARY_PROBE_BYTES = 8_000


def merge_duplicates(candidates: Sequence[FindingData]) -> list[FindingData]:
    kept: dict[str, FindingData] = {}
    for candidate in candidates:
        current = kept.get(candidate.id)
        if current is None or Severity(candidate.severity) > Severity(current.severity):
            kept[candidate.id] = (
                candidate if current is None else candidate.model_copy(update={"source": current.source})
            )
    return list(kept.values())


def higher(reported: str, judged: str) -> str:
    return judged if Severity(judged) > Severity(reported) else reported


def _line_of(content: str, evidence: str) -> int | None:
    """The first line of ``content`` with the evidence's first line; whitespace ignored, as in matching."""
    first = next((normalise_evidence(line) for line in evidence.splitlines() if line.strip()), "")
    for number, line in enumerate(content.splitlines(), 1):
        if first and first in normalise_evidence(line):
            return number
    return None


def moved(text: str, line: int, now: Sequence[str]) -> int | None:
    """Where the line ``text`` (line ``line`` where it was found) is in ``now``: the nearest line equal to it,
    whitespace ignored; None when no line is."""
    wanted = normalise_evidence(text)
    if not wanted:
        return None
    found = [n for n, current in enumerate(now, 1) if normalise_evidence(current) == wanted]
    return min(found, key=lambda n: abs(n - line)) if found else None


@dataclass(frozen=True)
class Item:
    label: str  # C1… for new candidates, O1… for open findings
    file: str
    text: str  # the description and the code around it
    candidate: FindingData | None = None
    open_finding: OpenFinding | None = None
    secret: FindingData | None = None  # a Secret Detection match to judge: real, or no real secret
    secret_open: OpenFinding | None = None  # the open finding an earlier review raised for it

    @property
    def tokens(self) -> int:
        return estimate_tokens(self.text)


def groups(items: Sequence[Item], max_items: int, max_tokens: int) -> list[list[Item]]:
    """One group when everything fits; otherwise groups by file, a file's items together (split only when
    one file alone does not fit), filled in order."""
    if len(items) <= max_items and sum(i.tokens for i in items) <= max_tokens:
        return [list(items)] if items else []
    by_file: dict[str, list[Item]] = {}
    for item in items:
        by_file.setdefault(item.file, []).append(item)
    chunks: list[list[Item]] = []
    for file_items in by_file.values():
        chunk: list[Item] = []
        for item in file_items:
            if chunk and (len(chunk) >= max_items or sum(i.tokens for i in chunk) + item.tokens > max_tokens):
                chunks.append(chunk)
                chunk = []
            chunk.append(item)
        chunks.append(chunk)
    result: list[list[Item]] = []
    for chunk in chunks:
        current = result[-1] if result else None
        if (
            current is not None
            and len(current) + len(chunk) <= max_items
            and sum(i.tokens for i in current + chunk) <= max_tokens
        ):
            current.extend(chunk)
        else:
            result.append(list(chunk))
    return result


def _describe(finding: FindingData) -> str:
    where = f"{finding.file}" + (f" line {finding.line} ({finding.side} side)" if finding.line else "")
    rule = f"\nRule: {finding.rule_id}" if finding.rule_id else ""
    return (
        f"Severity: {finding.severity}\nCategory: {finding.category}{rule}\nWhere: {where}\nTitle: "
        f"{finding.title}\n\n{finding.explanation_md}\n\nEvidence:\n{finding.evidence}"
    )


def _describe_open(finding: OpenFinding) -> str:
    where = finding.file + (f" line {finding.line} (at the earlier review)" if finding.line else "")
    text = (
        f"Severity: {finding.severity}\nWhere: {where}\nTitle: {finding.title}\n\n"
        f"Evidence:\n{finding.evidence}"
    )
    if finding.note:
        text += f"\n\nThe finding, as the reviewer posted it:\n{finding.note}"
    if finding.replies:
        text += "\n\nWhat people replied in its thread:\n" + "\n".join(finding.replies)
    return text


async def verify(
    context: EngineContext,
    prepared: PreparedReview,
    candidates: Sequence[FindingData],
    secret_findings: Sequence[FindingData],
    tracked_ids: Collection[str],
) -> VerifyResult:
    """``secret_findings``: the facts found by code, Secret Detection's matches (``SECRET_SOURCE``, judged by
    the verifier) and binary files (confirmed as they are)."""
    review_range = ReviewRange(base=prepared.base_sha, head=prepared.head_sha)
    files: dict[str, FileDiff] = {}
    if prepared.changed_files:
        paths = [f.path for f in prepared.changed_files]
        files = split_diff(await range_diff(context.workspace, prepared, paths, 3, DIFF_BYTES))
    heads: dict[tuple[str, str], list[str] | None] = {}

    async def lines_at(ref: str, path: str) -> list[str] | None:
        if (ref, path) not in heads:
            entry = await context.workspace.entry(ref, path)
            if entry is None or entry.kind != "file":
                heads[(ref, path)] = None
            else:
                content, _ = await context.workspace.read_blob(entry.object_id, BLOB_BYTES)
                heads[(ref, path)] = content.decode("utf-8", errors="replace").splitlines()
        return heads[(ref, path)]

    async def binary_at(ref: str, path: str) -> bool:
        """Git's test: a NUL byte in the first 8 000 bytes."""
        entry = await context.workspace.entry(ref, path)
        if entry is None or entry.kind != "file":
            return False
        content, _ = await context.workspace.read_blob(entry.object_id, BINARY_PROBE_BYTES)
        return b"\0" in content[:BINARY_PROBE_BYTES]

    async def code(ref: str, path: str, line: int | None, label: str = "", marks: Sequence[str] = ()) -> str:
        lines = await lines_at(ref, path)
        if not lines:
            return ""
        first, last, _ = snippet(
            path, lines, min(line or 1, len(lines)), max_lines=CODE_LINES, margin=CODE_MARGIN
        )
        shown = list(lines)
        shown[first - 1 : last] = [
            short_line(context.redact(text), marks) for text in shown[first - 1 : last]
        ]
        label = label or ("head" if ref == prepared.head_sha else "base")
        return f"\nCode ({label}):\n{render(shown, first, last)}"

    def evidence_marks(evidence: str) -> list[str]:
        return [part.strip() for part in context.redact(evidence).splitlines() if part.strip()]

    def secret_marks(secret: FindingData) -> list[str]:
        """Its own hidden value, by the rule its title names (``prepare.SECRET_TITLE``)."""
        return [f"[REDACTED: {secret.title.removeprefix(SECRET_TITLE)}]"]

    async def found_code(finding: OpenFinding) -> str:
        """The code where an earlier finding was raised and where that line is at the head; only the head's
        when it was raised on the head (or before the commit was recorded)."""
        found, marks = finding.found_sha, evidence_marks(finding.evidence)
        if not found or found == prepared.head_sha:
            return await code(prepared.head_sha, finding.file, finding.line, marks=marks)
        try:
            then = await lines_at(found, finding.file)
        except Exception:  # a commit the workspace does not have (rewritten history): the head alone
            then = None
        if not then:
            return await code(prepared.head_sha, finding.file, finding.line, marks=marks)
        line = min(finding.line or 1, len(then))
        now = moved(then[line - 1], line, await lines_at(prepared.head_sha, finding.file) or [])
        return await code(found, finding.file, line, f"commit {found[:12]}, where it was found", marks) + (
            await code(prepared.head_sha, finding.file, now or finding.line, "head, now", marks)
        )

    rejected: list[Rejection] = []
    items: list[Item] = []
    for candidate in merge_duplicates(candidates):
        if candidate.id in tracked_ids:
            rejected.append(Rejection(id=candidate.id, reason="already reported in this MR"))
        elif candidate.file not in files or not files[candidate.file].allows(candidate.line, candidate.side):
            rejected.append(Rejection(id=candidate.id, reason="outside the review range"))
        else:
            ref = prepared.head_sha if candidate.side == "new" else prepared.base_of(candidate.file)
            text = _describe(candidate) + await code(
                ref, candidate.file, candidate.line, marks=evidence_marks(candidate.evidence)
            )
            items.append(Item(f"C{len(items) + 1}", candidate.file, text, candidate=candidate))
    rechecked: list[Recheck] = []
    open_by_id = {f.id: f for f in prepared.open_findings}
    scanned = list(dict.fromkeys(f for f in secret_findings if f.source == SECRET_SOURCE))
    facts = [f for f in secret_findings if f.source != SECRET_SOURCE]
    judged_secrets: set[str] = set()
    for secret in scanned:
        earlier = open_by_id.get(secret.id)
        if secret.id in tracked_ids and earlier is None:
            continue  # tracked and not open (accepted, fixed): nothing to judge
        judged_secrets.add(secret.id)
        ref = secret.commit or prepared.head_sha
        try:
            around = await code(ref, secret.file, secret.line, f"commit {ref[:12]}", secret_marks(secret))
        except Exception:  # a commit the workspace does not have: the head's
            around = await code(prepared.head_sha, secret.file, secret.line, marks=secret_marks(secret))
        label = f"S{sum(1 for i in items if i.secret is not None) + 1}"
        items.append(Item(label, secret.file, _describe(secret) + around, secret=secret, secret_open=earlier))
    opens = 0
    for finding in prepared.open_findings:
        if finding.id in judged_secrets:
            continue  # judged with its match (S…)
        if finding.key == BINARY_KEY and await binary_at(prepared.head_sha, finding.file):
            rechecked.append(
                Recheck(
                    id=finding.id, status="still_present", line=None, reason="the binary file is still here"
                )
            )
            continue
        lines = await lines_at(prepared.head_sha, finding.file)
        if lines is None:
            rechecked.append(
                Recheck(id=finding.id, status="obsolete", line=None, reason="the file was removed")
            )
            continue
        text = "\n".join(lines)
        if normalise_evidence(finding.evidence) in normalise_evidence(text):
            line = _line_of(text, finding.evidence) or finding.line
            rechecked.append(
                Recheck(id=finding.id, status="still_present", line=line, reason="the code is unchanged")
            )
            continue
        opens += 1
        body = _describe_open(finding) + await found_code(finding)
        items.append(Item(f"O{opens}", finding.file, body, open_finding=finding))

    limits = context.config.verify
    submission = context.submission(
        "submit_verdicts", "Submit a verdict for every new finding and a recheck for every earlier one.",
        VerdictsSubmission,
    )  # fmt: skip

    async def check(group: list[Item]) -> tuple[list[Item], VerdictsSubmission | None, UsageData, bool]:
        new = [i for i in group if i.candidate is not None]
        earlier = [i for i in group if i.open_finding is not None]
        secrets = [i for i in group if i.secret is not None]
        message = ""
        if new:
            message += "## New findings to check\n" + "\n\n".join(f"### {i.label}\n{i.text}" for i in new)
        if secrets:
            message += ("\n\n" if message else "") + "## Secret Detection's matches to judge\n"
            message += "\n\n".join(f"### {i.label}\n{i.text}" for i in secrets)
        if earlier:
            message += ("\n\n" if message else "") + "## Earlier findings to recheck\n"
            message += "\n\n".join(f"### {i.label}\n{i.text}" for i in earlier)
        try:
            result = await context.converse(
                system=prompts.verify_group_system(context.config.instructions),
                message=message,
                submission=submission,
                limits=context.limits(max_turns=VERIFY_TURNS),
                tools=context.tools(review_range),
                model=context.config.verifier_model,
            )
        except AgentLoopError as error:
            return group, None, UsageData.of(error.usage), False
        except ReviewLimitReached:
            return group, None, UsageData(), True
        return group, result.output, UsageData.of(result.usage), False

    outcomes = await asyncio.gather(
        *(check(g) for g in groups(items, limits.max_items_per_call, limits.max_tokens_per_call))
    )
    confirmed: list[FindingData] = []
    unverified: list[str] = []
    unrechecked: list[str] = []
    placeholders = 0
    usage = UsageData()
    for group, answer, used, limited in outcomes:
        usage += used
        verdicts = {v.id.strip(): v for v in answer.verdicts} if answer else {}
        answers = {r.id.strip(): r for r in answer.rechecks} if answer else {}
        for item in group:
            if item.secret is not None:
                verdict = None if limited else verdicts.get(item.label)
                real = verdict is None or verdict.verdict == "confirmed"  # a doubt never hides a secret
                if item.secret_open is not None:
                    status: Literal["still_present", "placeholder"] = (
                        "still_present" if real else "placeholder"
                    )
                    why = verdict.reason.strip() if verdict else "Secret Detection still reports it"
                    rechecked.append(
                        Recheck(id=item.secret.id, status=status, line=item.secret.line, reason=why)
                    )
                elif real:
                    confirmed.append(item.secret)
                else:
                    placeholders += 1
                    assert verdict is not None
                    rejected.append(
                        Rejection(id=item.secret.id, reason=f"no real secret: {verdict.reason.strip()}")
                    )
            elif item.candidate is not None:
                verdict = verdicts.get(item.label)
                if limited:
                    unverified.append(item.candidate.id)
                elif verdict is None:
                    rejected.append(
                        Rejection(id=item.candidate.id, reason="the verifier gave no valid verdict")
                    )
                elif verdict.verdict == "rejected":
                    rejected.append(Rejection(id=item.candidate.id, reason=verdict.reason.strip()))
                else:
                    severity = higher(item.candidate.severity, verdict.severity)
                    confirmed.append(item.candidate.with_severity(severity))  # type: ignore[arg-type]
            elif item.open_finding is not None:
                finding = item.open_finding
                recheck = answers.get(item.label)
                if limited:
                    unrechecked.append(finding.id)
                elif recheck is None:
                    rechecked.append(
                        Recheck(
                            id=finding.id,
                            status="still_present",
                            line=finding.line,
                            reason="could not be rechecked; kept open",
                        )
                    )
                else:
                    rechecked.append(
                        Recheck(
                            id=finding.id,
                            status=recheck.status,
                            line=recheck.line,
                            reason=recheck.reason.strip(),
                        )
                    )
    order = {f.id: n for n, f in enumerate(prepared.open_findings)}
    rechecked.sort(key=lambda r: order.get(r.id, 0))
    known = set(tracked_ids) | {c.id for c in confirmed}
    confirmed += [s for s in facts if s.id not in known]
    confirmed = [
        c if c.commit else c.model_copy(
            update={"commit": prepared.head_sha if c.side == "new" else prepared.base_of(c.file)}
        )
        for c in confirmed
    ]  # fmt: skip
    return VerifyResult(
        confirmed=tuple(confirmed),
        rejected=tuple(rejected),
        rechecked=tuple(rechecked),
        usage=usage,
        unverified=tuple(unverified),
        unrechecked=tuple(unrechecked),
        placeholders=placeholders,
    )
