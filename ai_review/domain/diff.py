"""Unified diffs (design §4.3): split a diff by file, and find the lines a finding may point at.

Whether a line is new or pre-existing is decided from the diff of the review range, not from history: a
finding may name a line the diff shows — an added or context line on the new side, a removed or context line
on the old side. GitLab places comments on exactly these lines (recorded in plan step 5).
"""

import re
from dataclasses import dataclass, field

_HEADER = re.compile(r"^diff --git a/(?P<old>.+?) b/(?P<new>.+)$")
_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


@dataclass
class FileDiff:
    path: str  # the new path ("/dev/null" side never: a deleted file keeps its old path)
    old_path: str
    text: str
    new_lines: set[int] = field(default_factory=set)  # lines a finding on the new side may name
    old_lines: set[int] = field(default_factory=set)

    def allows(self, line: int | None, side: str) -> bool:
        if line is None:
            return True
        return line in (self.new_lines if side == "new" else self.old_lines)


def split_diff(text: str) -> dict[str, FileDiff]:
    """``git diff`` output (with ``core.quotePath=false``, no rename prefixes) → one FileDiff per new path."""
    files: dict[str, FileDiff] = {}
    current: FileDiff | None = None
    lines: list[str] = []
    old_line = new_line = 0
    in_hunk = False

    def close() -> None:
        if current is not None:
            current.text = "".join(lines)
            files[current.path] = current

    for line in text.splitlines(keepends=True):
        header = _HEADER.match(line.rstrip("\n"))
        if header:
            close()
            current = FileDiff(path=header.group("new"), old_path=header.group("old"), text="")
            lines = [line]
            in_hunk = False
            continue
        if current is None:
            continue
        lines.append(line)
        body = line.rstrip("\n")
        if body.startswith("rename to "):
            current.path = body.removeprefix("rename to ")
            continue
        if body.startswith("+++ ") and not in_hunk:
            if body != "+++ /dev/null":
                current.path = body.removeprefix("+++ b/")
            continue
        hunk = _HUNK.match(body)
        if hunk:
            old_line, new_line = int(hunk.group(1)), int(hunk.group(3))
            in_hunk = True
            continue
        if not in_hunk or body.startswith("\\"):  # headers, "\ No newline at end of file"
            continue
        if body.startswith("+"):
            current.new_lines.add(new_line)
            new_line += 1
        elif body.startswith("-"):
            current.old_lines.add(old_line)
            old_line += 1
        else:  # context (" ") or an empty context line
            current.new_lines.add(new_line)
            current.old_lines.add(old_line)
            new_line += 1
            old_line += 1
    close()
    return files


def estimate_tokens(text: str) -> int:
    """Tokens of a text, estimated as characters ÷ 4 rounded up (the count llm-emu uses, test plan §2.2)."""
    return -(-len(text) // 4)


# ── hunks (plan R1; design §4.3 step 1) ──────────────────────────────────────

_HUNK_HEADER = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@ ?(.*)$")
_SIMILARITY = re.compile(r"^similarity index (\d+)%$", re.MULTILINE)


@dataclass(frozen=True)
class HunkLine:
    tag: str  # " " context, "-" removed, "+" added
    old: int | None  # line number on the old side; None for an added line
    new: int | None  # line number on the new side; None for a removed line
    text: str  # without the tag and the line end


@dataclass(frozen=True)
class Hunk:
    old_start: int
    old_count: int
    new_start: int
    new_count: int
    section: str  # what git's function detection put after "@@ … @@": the enclosing function or class
    lines: tuple[HunkLine, ...]

    @property
    def removed(self) -> tuple[str, ...]:
        return tuple(line.text for line in self.lines if line.tag == "-")

    @property
    def added(self) -> tuple[str, ...]:
        return tuple(line.text for line in self.lines if line.tag == "+")

    @property
    def deletion_only(self) -> bool:
        return bool(self.removed) and not self.added

    @property
    def first_changed_line(self) -> int | None:
        """The new-side number of the first added line; None when the hunk only removes."""
        return next((line.new for line in self.lines if line.tag == "+"), None)


def parse_hunks(file_text: str) -> list[Hunk]:
    """One file's ``git diff`` text → its hunks, every line with its old and new line numbers."""
    hunks: list[Hunk] = []
    header: re.Match[str] | None = None
    lines: list[HunkLine] = []
    old = new = 0

    def close() -> None:
        if header is not None:
            hunks.append(
                Hunk(
                    old_start=int(header.group(1)),
                    old_count=int(header.group(2) or 1),
                    new_start=int(header.group(3)),
                    new_count=int(header.group(4) or 1),
                    section=header.group(5).strip(),
                    lines=tuple(lines),
                )
            )

    for raw in file_text.splitlines():
        found = _HUNK_HEADER.match(raw)
        if found:
            close()
            header, lines = found, []
            old, new = int(found.group(1)), int(found.group(3))
            continue
        if header is None or raw.startswith("\\"):
            continue
        tag, text = (raw[:1] or " "), raw[1:]
        if tag == "+":
            lines.append(HunkLine("+", None, new, text))
            new += 1
        elif tag == "-":
            lines.append(HunkLine("-", old, None, text))
            old += 1
        elif tag == " ":
            lines.append(HunkLine(" ", old, new, text))
            old += 1
            new += 1
    close()
    return hunks


def similarity(file_text: str) -> int | None:
    """The similarity of a rename or copy, in percent, as git reports it; None for other changes."""
    found = _SIMILARITY.search(file_text)
    return int(found.group(1)) if found else None
