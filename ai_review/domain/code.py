"""Finding one's way in code without parsers (design §4.3 steps 3 and 4; plan R3): the headers of
functions and classes by language family, the function a line is in, and where a function ends.

Headers follow the same rules as the hunk headers git writes with the drivers of the workspace (plan R1): a
line that opens a function, method, class or similar; never a control-flow line. Where a function ends is
decided by indentation: the first non-blank line indented no deeper than its header ends it — included when
it closes the block (``}``, ``)``, ``]``, ``end``), excluded otherwise (Python, YAML). Good enough to send a
function with its change, which is all it is used for; a wrong guess costs some lines of context.
"""

import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import PurePosixPath

_CONTROL = re.compile(
    r"^\s*(if|else|elif|elsif|for|foreach|while|switch|catch|except|return|do|try|finally|with|unless|until|"
    r"case|when|select|defer|go)\b"
)
_MODIFIERS = (
    r"(public|private|protected|internal|static|final|abstract|override|virtual|async|synchronized|suspend|"
    r"open|inline|sealed|partial|readonly|export|default|data|inner|external|unsafe|extern)"
)
_FAMILIES: dict[str, re.Pattern[str]] = {
    "python": re.compile(r"^\s*(async\s+def|def|class)\s+\w"),
    "javascript": re.compile(
        r"^\s*((export\s+)?(default\s+)?(abstract\s+)?(async\s+)?(function\*?|class|interface)\s.*"
        r"|((public|private|protected|static|readonly|override|async|get|set)\s+)*[A-Za-z_$][\w$]*"
        r"\s*(<[^>]*>)?\(.*\)[^;]*\{\s*"
        r"|(export\s+)?(const|let|var)\s+[A-Za-z_$][\w$]*\s*=.*=>.*)$"
    ),
    "go": re.compile(r"^(func|type)\s"),
    "c_like": re.compile(
        rf"^\s*({_MODIFIERS}\s+)*(class|interface|enum|record|struct|object|trait|namespace)\s"
        rf"|^\s*({_MODIFIERS}\s+)*(fun\s+)?[\w<>\[\],.?:*&]+(\s+[\w<>\[\],.?:*&]+)*\s*\(.*$"
    ),
    "ruby": re.compile(r"^\s*(def|class|module)\s"),
    "rust": re.compile(r"^\s*(pub(\([\w:]+\))?\s+)?(async\s+)?(unsafe\s+)?(fn|struct|enum|trait|impl|mod)\b"),
    "php": re.compile(
        r"^\s*((public|private|protected|static|abstract|final)\s+)*(function|class|interface|trait)\s"
    ),
    "default": re.compile(r"^[A-Za-z_$]"),  # git's own rule: an unindented line starting with a letter
}
_EXTENSIONS = {
    "python": (".py", ".pyi", ".pyw"),
    "javascript": (".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".mts", ".cts", ".vue"),
    "go": (".go",),
    "c_like": (
        ".java", ".kt", ".kts", ".scala", ".cs", ".c", ".h", ".cc", ".cpp", ".cxx", ".hpp", ".hh", ".swift",
        ".dart", ".groovy",
    ),
    "ruby": (".rb",),
    "rust": (".rs",),
    "php": (".php",),
}  # fmt: skip
_CLOSERS = ("}", ")", "]", "end")


@dataclass(frozen=True)
class Header:
    line: int  # 1-based
    text: str  # the header line, stripped


def family(path: str) -> str:
    suffix = PurePosixPath(path).suffix.lower()
    return next((name for name, suffixes in _EXTENSIONS.items() if suffix in suffixes), "default")


def is_header(path: str, line: str) -> bool:
    if not line.strip() or _CONTROL.match(line):
        return False
    kind = family(path)
    if kind == "c_like" and line.rstrip().endswith(";"):  # a declaration or a call, not a definition
        return False
    return bool(_FAMILIES[kind].match(line))


def outline(path: str, lines: Sequence[str]) -> list[Header]:
    """Every function, method and class header of a file, in order."""
    return [Header(n, line.strip()) for n, line in enumerate(lines, start=1) if is_header(path, line)]


def enclosing(headers: Sequence[Header], line: int) -> Header | None:
    """The nearest header at or above ``line`` (the function or class it is in); None above the first."""
    found = None
    for header in headers:
        if header.line > line:
            break
        found = header
    return found


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" \t"))


def function_extent(lines: Sequence[str], start: int) -> int:
    """The last line (1-based) of the function or class whose header is on line ``start``."""
    depth = _indent(lines[start - 1])
    last = start
    for number in range(start + 1, len(lines) + 1):
        text = lines[number - 1]
        if not text.strip():
            continue
        if _indent(text) <= depth:
            return number if text.strip().startswith(_CLOSERS) else last
        last = number
    return last


# ── definitions, usages and snippets ─────────────────────────────────────────

_SYMBOL = re.compile(r"^[A-Za-z_$][A-Za-z0-9_$]{0,199}$")
_GO_RECEIVER = re.compile(r"^func\s*\([^)]*\)\s*")
SNIPPET_LINES = 200  # a function longer than this is sent as its header and the lines around the point
SNIPPET_MARGIN = 10


def symbol_ok(symbol: str) -> bool:
    """A name that may be searched for: an identifier, nothing a search pattern could misread."""
    return bool(_SYMBOL.match(symbol))


def usage_pattern(symbol: str) -> str:
    """An extended regular expression (git grep and Python alike) for ``symbol`` as a whole word."""
    return r"(^|[^A-Za-z0-9_$])" + symbol.replace("$", r"\$") + r"([^A-Za-z0-9_$]|$)"


def is_definition(path: str, line: str, symbol: str) -> bool:
    """Whether ``line`` defines ``symbol``: a header that names it before its parameters or value."""
    if not is_header(path, line):
        return False
    text = _GO_RECEIVER.sub("func ", line.strip())
    cut = min((i for i in (text.find("("), text.find("=")) if i >= 0), default=len(text))
    return bool(re.search(usage_pattern(symbol), text[:cut]))


def snippet(
    path: str,
    lines: Sequence[str],
    line: int,
    *,
    max_lines: int = SNIPPET_LINES,
    margin: int = SNIPPET_MARGIN,
) -> tuple[int, int, str | None]:
    """The lines to show for ``line``: its whole function when that is at most ``max_lines`` long, otherwise
    the function's header and ``margin`` lines around it; outside any function, the lines around it.
    Returns ``(first, last, header)``."""
    header = enclosing(outline(path, lines), line)
    if header is not None:
        end = function_extent(lines, header.line)
        if line <= end:
            if end - header.line + 1 <= max_lines:
                return header.line, end, header.text
            return max(header.line, line - margin), min(end, line + margin), header.text
    return max(1, line - margin), min(len(lines), line + margin), None


def render(lines: Sequence[str], first: int, last: int) -> str:
    """Lines ``first`` to ``last`` with their numbers, as the model reads code outside the diff."""
    return "\n".join(f"{n:>5} {lines[n - 1]}".rstrip() for n in range(first, last + 1))
