"""Components of the MR (design §4.3 step 2, *Triage*): the component map's rules, applied by code.

With a component map, each changed file belongs to its component (the first matching), and components that
depend on a changed one (``depends_on``, transitively) are affected too — whatever the model says. The model
(triage) adds further dependents and handles paths the map does not cover; a component of the map keeps the
map's paths, one the model names needs its own patterns; every component of the map ends up affected or
excluded. Written for the previous engine's scope step and kept for triage (plan R6); questions use it too.
"""

from pathlib import PurePosixPath

from ai_review.application.steps.model import (
    ComponentData,
    ExcludedData,
    ScopeResult,
    ScopeSubmission,
    UsageData,
)
from ai_review.ports.config import ComponentSpec


def direct_mapping(changed: list[str], components: tuple[ComponentSpec, ...]) -> dict[str, list[str]]:
    """Component name → its changed files (the first matching component wins); others are left out."""
    mapped: dict[str, list[str]] = {}
    for path in changed:
        candidate = PurePosixPath(path)
        for component in components:
            if any(candidate.full_match(pattern) for pattern in component.paths):
                mapped.setdefault(component.name, []).append(path)
                break
    return mapped


def dependents(names: set[str], components: tuple[ComponentSpec, ...]) -> list[str]:
    """Components that depend, directly or indirectly, on any of ``names`` (in map order)."""
    found: set[str] = set()
    frontier = set(names)
    while frontier:
        new = {c.name for c in components if c.name not in found | names and frontier & set(c.depends_on)}
        found |= new
        frontier = new
    return [c.name for c in components if c.name in found]


def component_map(components: tuple[ComponentSpec, ...]) -> str:
    lines = []
    for c in components:
        depends = f"; depends on {', '.join(c.depends_on)}" if c.depends_on else ""
        lines.append(f"- {c.name}: {', '.join(c.paths)}{depends}")
    return "\n".join(lines)


def merge(
    submitted: ScopeSubmission,
    components: tuple[ComponentSpec, ...],
    mapped: dict[str, list[str]],
    changed: tuple[str, ...],
    usage: UsageData,
) -> ScopeResult:
    by_name = {c.name: c for c in components}
    affected: dict[str, ComponentData] = {}
    # 1. components with changed files, then their dependents from the map — always affected
    for name in [c.name for c in components if c.name in mapped]:
        count = len(mapped[name])
        affected[name] = ComponentData(
            component=name, reason=f"{count} changed file{'s' * (count != 1)}", paths=by_name[name].paths
        )
    for name in dependents(set(mapped), components):
        affected[name] = ComponentData(
            component=name, reason="depends on a changed component", paths=by_name[name].paths
        )
    # 2. what the model adds
    for item in submitted.affected:
        name = item.component.strip()
        if name in affected:
            continue
        paths = by_name[name].paths if name in by_name else tuple(item.paths)
        affected[name] = ComponentData(component=name, reason=item.reason.strip(), paths=paths)
    excluded: dict[str, ExcludedData] = {}
    for left_out in submitted.excluded:
        name = left_out.component.strip()
        if name not in affected and name not in excluded:
            excluded[name] = ExcludedData(component=name, reason=left_out.reason.strip())
    for c in components:  # every component of the map is listed somewhere
        if c.name not in affected and c.name not in excluded:
            excluded[c.name] = ExcludedData(
                component=c.name, reason="no changes and no dependency on a changed component"
            )
    return ScopeResult(
        affected=tuple(affected.values()),
        excluded=tuple(excluded.values()),
        changed_files=changed,
        usage=usage,
    )
