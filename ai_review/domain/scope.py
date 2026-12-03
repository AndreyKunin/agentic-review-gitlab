"""Scope of a review (design §4.3, step 1): which components an MR affects, and which paths tools may read."""

import re
from dataclasses import dataclass
from pathlib import PurePosixPath

_DRIVE = re.compile(r"^[A-Za-z]:")


def is_clean_repository_path(path: str) -> bool:
    """A relative POSIX path inside the repository, written one way only.

    Rejected: empty, absolute, Windows-style (backslash or drive letter), NUL, and any empty, ``.`` or
    ``..`` segment. Path matching (``PurePosixPath.full_match``) does not resolve ``..``, so a path like
    ``services/pipeline/../../web/x`` would otherwise pass a ``services/pipeline/**`` check.
    """
    if not path or path.startswith("/") or "\\" in path or "\x00" in path or _DRIVE.match(path):
        return False
    return all(segment not in {"", ".", ".."} for segment in path.split("/"))


def _require_text(value: str, name: str) -> None:
    if not value.strip():
        raise ValueError(f"{name} must not be empty")


@dataclass(frozen=True, kw_only=True)
class AffectedComponent:
    """A component the MR can affect; tools may read files matching ``paths`` (glob patterns)."""

    component: str
    reason: str
    paths: tuple[str, ...]

    def __post_init__(self) -> None:
        _require_text(self.component, "component")
        _require_text(self.reason, "reason")
        if not self.paths:
            raise ValueError(f"affected component {self.component!r} needs at least one entry in paths")
        for pattern in self.paths:
            if not is_clean_repository_path(pattern):
                raise ValueError(f"path pattern {pattern!r} of component {self.component!r} is not clean")


@dataclass(frozen=True, kw_only=True)
class ExcludedComponent:
    """A component the MR does not affect; its files are not read (listed in the summary note)."""

    component: str
    reason: str

    def __post_init__(self) -> None:
        _require_text(self.component, "component")
        _require_text(self.reason, "reason")


@dataclass(frozen=True, kw_only=True)
class Scope:
    """The output of the scope step: tools may read affected components' files and the changed files."""

    affected: tuple[AffectedComponent, ...]
    excluded: tuple[ExcludedComponent, ...]
    changed_files: frozenset[str]

    def __post_init__(self) -> None:
        seen: set[str] = set()
        for name in [c.component for c in self.affected] + [c.component for c in self.excluded]:
            if name in seen:
                raise ValueError(f"component {name!r} appears more than once in the scope")
            seen.add(name)
        for path in self.changed_files:
            if not is_clean_repository_path(path):
                raise ValueError(f"changed file {path!r} is not a clean repository path")

    @property
    def affected_names(self) -> tuple[str, ...]:
        return tuple(c.component for c in self.affected)

    @property
    def excluded_names(self) -> tuple[str, ...]:
        return tuple(c.component for c in self.excluded)

    def allows(self, path: str) -> bool:
        """Whether a tool may read ``path`` (design §4.3: affected paths plus the changed files)."""
        if not is_clean_repository_path(path):
            return False
        if path in self.changed_files:
            return True
        candidate = PurePosixPath(path)
        return any(candidate.full_match(pattern) for c in self.affected for pattern in c.paths)


@dataclass(frozen=True)
class ScopeExpansion:
    """A path the model asked to read beyond the scope, and why (listed in the summary note)."""

    path: str
    reason: str
    allowed: bool


class ToolScope:
    """What the tools of one review may read: the scope plus the expansions granted so far (design §4.3).

    ``request_scope_expansion`` grants at most ``max_expansions`` paths per review; every request, granted or
    refused, is kept for the summary note. A granted path is a file, or a directory with everything below it.
    """

    def __init__(self, scope: Scope, max_expansions: int) -> None:
        if max_expansions < 0:
            raise ValueError("max_expansions must not be negative")
        self.scope = scope
        self.max_expansions = max_expansions
        self._requests: list[ScopeExpansion] = []

    @property
    def requests(self) -> tuple[ScopeExpansion, ...]:
        return tuple(self._requests)

    @property
    def granted(self) -> tuple[str, ...]:
        return tuple(r.path for r in self._requests if r.allowed)

    def allows(self, path: str) -> bool:
        if not is_clean_repository_path(path):
            return False
        return self.scope.allows(path) or any(path == p or path.startswith(p + "/") for p in self.granted)

    def expand(self, path: str, reason: str) -> tuple[bool, str]:
        """Grant or refuse reading ``path``; the answer is a sentence for the model."""
        path = path.strip().rstrip("/")
        if not is_clean_repository_path(path):
            return False, "Refused: the path must be relative to the repository root, without '..' or '\\'."
        if not reason.strip():
            return False, "Refused: give a reason for reading this path."
        if self.allows(path):
            return True, f"{path} is already readable."
        if len(self.granted) >= self.max_expansions:
            self._requests.append(ScopeExpansion(path=path, reason=reason.strip(), allowed=False))
            return (
                False,
                f"Refused: this review may read at most {self.max_expansions} paths beyond its scope.",
            )
        self._requests.append(ScopeExpansion(path=path, reason=reason.strip(), allowed=True))
        return True, f"Allowed: {path} may now be read."
