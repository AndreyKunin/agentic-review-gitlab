"""Step 3: gather context (design §4.3 step 3; plan R3) — code, no model.

Code fetches exactly what triage asked for, so the review's first message holds the changed lines with the
code that judging them needs — not whole files:

- the **enclosing function** of every focus hunk: whole up to 200 lines, otherwise its header and the lines
  around the change; left out when the hunk already shows all of it;
- the **definition** of a requested symbol (at most 3 places) and its **callers** (at most 10, each with its
  enclosing function);
- the **outline** of a requested file (its classes and functions), or the **lines** asked for (at most 300).

Everything is read from git objects at the head commit, only within the review scope, de-duplicated and passed
through the secret redaction. What found nothing, was refused or was cut is said in ``notes``.

**A re-review** (user decision 2026-12-09) reads only the changes since the last review; the MR's earlier
changes were reviewed then. Each **open finding** of earlier reviews comes along with the MR's change around
it — the hunks of ``merge_base..head`` that hold its line — or, when the MR did not change that line, the code
at the head around it (``findings``), so the review sees what the findings are about without the rest of the
MR. Anything else the model reads with its tools.
"""

import re
from collections.abc import Callable, Sequence

from ai_review.application.steps.model import (
    CompressedChange,
    ContextItem,
    ContextKind,
    ContextRequest,
    GatheredContext,
    OpenFinding,
    PreparedReview,
    TriageResult,
)
from ai_review.domain.code import is_definition, outline, render, snippet, symbol_ok, usage_pattern
from ai_review.domain.diff import Hunk, parse_hunks, split_diff
from ai_review.domain.scope import ToolScope
from ai_review.ports.workspace import Workspace

MAX_DEFINITIONS = 3
MAX_CALLERS = 10
MAX_REQUESTED_LINES = 300
FINDING_LINES = 120  # an open finding's change (or code) at most
FINDING_MARGIN = 15  # lines around a finding's line when the MR did not change it
FINDING_HUNK_REACH = 3  # a hunk this close to the finding's line counts as its change
DIFF_BYTES = 2_000_000
BLOB_BYTES = 2_000_000
GREP_BYTES = 400_000
_NUMBERED = re.compile(r"^\s*(\d+) ")


def shown_lines(hunk_text: str) -> set[int]:
    """New-side line numbers a compressed hunk already shows."""
    return {int(m.group(1)) for line in hunk_text.splitlines()[1:] if (m := _NUMBERED.match(line))}


def pathspecs(scope: ToolScope) -> list[str]:
    specs = [f":(glob){pattern}" for component in scope.scope.affected for pattern in component.paths]
    specs += [f":(literal){path}" for path in sorted(scope.scope.changed_files)]
    specs += [f":(literal){path}" for path in scope.granted]
    return specs


class _Gatherer:
    def __init__(self, workspace: Workspace, scope: ToolScope, redact: Callable[[str], str]) -> None:
        self.workspace, self.scope, self.redact = workspace, scope, redact
        self.items: list[ContextItem] = []
        self.notes: list[str] = []
        self._seen: set[tuple[str, int, int]] = set()
        self._files: dict[str, list[str]] = {}

    async def lines(self, path: str) -> list[str]:
        if path not in self._files:
            entry = await self.workspace.entry(self.workspace.head_sha, path)
            if entry is None or entry.kind != "file":
                self._files[path] = []
            else:
                content, _ = await self.workspace.read_blob(entry.object_id, BLOB_BYTES)
                self._files[path] = content.decode("utf-8", "replace").splitlines()
        return self._files[path]

    def add(
        self, kind: ContextKind, path: str, first: int, last: int, title: str, lines: Sequence[str]
    ) -> bool:
        key = (path, first, last)
        if key in self._seen:
            return False
        self._seen.add(key)
        text = render(lines, first, last)
        self.items.append(ContextItem(kind=kind, file=path, title=self.redact(title), text=self.redact(text)))
        return True

    async def grep(self, symbol: str) -> list[tuple[str, int, str]]:
        specs = pathspecs(self.scope)
        if not specs:
            return []
        found = await self.workspace.grep(self.workspace.head_sha, usage_pattern(symbol), specs, GREP_BYTES)
        hits = []
        for record in found.text.split("\n"):
            parts = record.split("\0", 2)
            if len(parts) == 3 and self.scope.allows(parts[0]) and parts[1].isdigit():
                hits.append((parts[0], int(parts[1]), parts[2]))
        return sorted(hits)

    async def enclosing_functions(self, change: CompressedChange, triage: TriageResult) -> None:
        files = {f.path: f for f in change.files}
        for focus in triage.focus:
            summary = files.get(focus.file)
            if summary is None or summary.shown not in ("diff", "map_only"):
                continue
            lines = await self.lines(focus.file)
            shown = (
                set().union(*(shown_lines(h.text) for h in summary.hunks))
                if summary.shown == "diff"
                else set()
            )
            for number in focus.hunks:
                hunk = summary.hunks[number - 1]
                anchor = hunk.first_changed_line or min(shown_lines(hunk.text), default=0)
                if not lines or anchor < 1 or anchor > len(lines):
                    continue
                first, last, header = snippet(focus.file, lines, anchor)
                if header is None or set(range(first, last + 1)) <= shown:
                    continue
                self.add("function", focus.file, first, last, f"{header}: around hunk {number}", lines)

    async def request(self, wanted: ContextRequest) -> None:
        if wanted.need in ("definition", "callers"):
            symbol = wanted.symbol or ""
            if not symbol_ok(symbol):
                self.notes.append(f"{wanted.need} of {symbol!r}: not a name that can be searched")
                return
            hits = await self.grep(symbol)
            definitions = [h for h in hits if is_definition(h[0], h[2], symbol)]
            if wanted.need == "definition":
                if not definitions:
                    self.notes.append(f"definition of {symbol}: not found in the review scope")
                for path, line, _ in definitions[:MAX_DEFINITIONS]:
                    lines = await self.lines(path)
                    first, last, _header = snippet(path, lines, line)
                    self.add("definition", path, first, last, f"definition of {symbol}", lines)
                return
            calls = [h for h in hits if h not in definitions]
            if not calls:
                self.notes.append(f"callers of {symbol}: none found in the review scope")
            if len(calls) > MAX_CALLERS:
                self.notes.append(f"callers of {symbol}: {len(calls)} found, the first {MAX_CALLERS} sent")
            for path, line, _ in calls[:MAX_CALLERS]:
                lines = await self.lines(path)
                first, last, header = snippet(path, lines, line)
                where = f" in {header}" if header else ""
                self.add("callers", path, first, last, f"call of {symbol} at line {line}{where}", lines)
            return
        path = wanted.file or ""
        if not self.scope.allows(path):
            self.notes.append(f"{wanted.need} of {path}: outside the review scope")
            return
        lines = await self.lines(path)
        if not lines:
            self.notes.append(f"{wanted.need} of {path}: no such file at the head commit")
            return
        if wanted.need == "outline":
            headers = outline(path, lines)
            text = "\n".join(f"{h.line:>5} {h.text}" for h in headers) or "(no functions or classes found)"
            self.items.append(
                ContextItem(kind="outline", file=path, title=f"outline of {path}", text=self.redact(text))
            )
            return
        first = max(1, wanted.from_line or 1)
        last = min(len(lines), wanted.to_line or first, first + MAX_REQUESTED_LINES - 1)
        if (wanted.to_line or first) > last:
            self.notes.append(f"lines of {path}: cut at line {last}")
        self.add("lines", path, first, last, f"{path} lines {first}-{last}", lines)


def _hunk_text(hunk: Hunk) -> list[str]:
    """A hunk as the compressed diff shows it: new-side line numbers, then the tag and the text."""
    header = f"@@ -{hunk.old_start},{hunk.old_count} +{hunk.new_start},{hunk.new_count} @@ {hunk.section}"
    rows = [header.rstrip()]
    for line in hunk.lines:
        number = f"{line.new:>5}" if line.new is not None else " " * 5
        rows.append(f"{number} {line.tag} {line.text}")
    return rows


def _near(hunk: Hunk, line: int) -> bool:
    return hunk.new_start - FINDING_HUNK_REACH <= line < hunk.new_start + hunk.new_count + FINDING_HUNK_REACH


async def finding_context(
    workspace: Workspace, prepared: PreparedReview, redact: Callable[[str], str]
) -> tuple[ContextItem, ...]:
    """A re-review: each open finding with the MR's change around its line, else the code at the head."""
    if prepared.kind != "re_review" or not prepared.open_findings:
        return ()
    items: list[ContextItem] = []
    for finding in prepared.open_findings:
        items.append(await _finding_item(workspace, prepared, finding, redact))
    return tuple(items)


async def _finding_item(
    workspace: Workspace, prepared: PreparedReview, finding: OpenFinding, redact: Callable[[str], str]
) -> ContextItem:
    where = f"{finding.file}:{finding.line}" if finding.line else finding.file
    title = f"open finding {finding.id} [{finding.severity}] {finding.title} — {where}"
    diff = await workspace.diff(prepared.merge_base, prepared.head_sha, [finding.file], 3, DIFF_BYTES)
    files = split_diff(diff.text)
    hunks = parse_hunks(files[finding.file].text) if finding.file in files else []
    chosen = [h for h in hunks if finding.line is None or _near(h, finding.line)]
    if chosen:
        rows = [row for hunk in chosen for row in _hunk_text(hunk)]
        if len(rows) > FINDING_LINES:
            rows = [*rows[:FINDING_LINES], "(cut)"]
        text = "The merge request's change here:\n" + "\n".join(rows)
    else:
        entry = await workspace.entry(prepared.head_sha, finding.file)
        if entry is None or entry.kind != "file":
            text = "(the file is not in the head commit)"
        else:
            content, _ = await workspace.read_blob(entry.object_id, BLOB_BYTES)
            lines = content.decode("utf-8", errors="replace").splitlines()
            line = min(finding.line or 1, max(len(lines), 1))
            first = max(1, line - FINDING_MARGIN)
            last = min(len(lines), line + FINDING_MARGIN)
            text = "The code at the head (the MR did not change this line):\n" + render(lines, first, last)
    return ContextItem(kind="finding", file=finding.file, title=title, text=redact(text))


async def gather(
    workspace: Workspace,
    change: CompressedChange,
    triage: TriageResult,
    scope: ToolScope,
    redact: Callable[[str], str],
    prepared: PreparedReview | None = None,
) -> GatheredContext:
    """Step 3: the enclosing functions of the focus hunks, then triage's requests in its order; in a
    re-review, the open findings with their code."""
    gatherer = _Gatherer(workspace, scope, redact)
    await gatherer.enclosing_functions(change, triage)
    for wanted in triage.context:
        await gatherer.request(wanted)
    findings = await finding_context(workspace, prepared, redact) if prepared is not None else ()
    return GatheredContext(items=tuple(gatherer.items), notes=tuple(gatherer.notes), findings=findings)
