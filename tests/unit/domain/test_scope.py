"""Scope of a review (design §4.3, step 1): tools may read only affected components and changed files."""

import pytest
from hypothesis import given

from ai_review.domain.scope import (
    AffectedComponent,
    ExcludedComponent,
    Scope,
    ToolScope,
    is_clean_repository_path,
)
from tests.unit.domain.strategies import clean_paths

PIPELINE = AffectedComponent(
    component="data-pipeline", reason="38 files changed", paths=("services/pipeline/**",)
)
SCHEMAS = AffectedComponent(
    component="shared-schemas",
    reason="event schema changed; read by data-pipeline",
    paths=("libs/schemas/**",),
)
FRONTEND = ExcludedComponent(component="frontend", reason="no changes; does not consume the changed schema")


def _scope(changed: frozenset[str] = frozenset({"Makefile"})) -> Scope:
    return Scope(affected=(PIPELINE, SCHEMAS), excluded=(FRONTEND,), changed_files=changed)


# ── clean repository paths ───────────────────────────────────────────────────


@pytest.mark.parametrize(
    "path", ["a.py", "services/pipeline/x.py", ".gitlab-ci.yml", "a/.hidden/b", "a-b_c.d/e"]
)
def test_clean_paths(path: str) -> None:
    assert is_clean_repository_path(path)


@pytest.mark.parametrize(
    "path",
    [
        "",
        "/etc/passwd",
        "../x",
        "a/../b",
        "a/./b",
        "./a",
        "a//b",
        "a/",
        "a\\b",
        "C:/x",
        "c:x",
        "a\x00b",
        ".",
        "..",
    ],
)
def test_unclean_paths(path: str) -> None:
    assert not is_clean_repository_path(path)


@given(clean_paths)
def test_generated_clean_paths_are_clean(path: str) -> None:
    assert is_clean_repository_path(path)


# ── allows ───────────────────────────────────────────────────────────────────


def test_files_of_affected_components_are_allowed() -> None:
    scope = _scope()
    assert scope.allows("services/pipeline/routes/exports.py")
    assert scope.allows("libs/schemas/events/v2.json")


def test_files_of_excluded_components_are_refused() -> None:
    assert not _scope().allows("web/app.ts")


def test_changed_files_are_allowed_even_outside_every_component() -> None:
    scope = _scope(changed=frozenset({"Makefile", "docs/notes.md"}))
    assert scope.allows("Makefile")
    assert scope.allows("docs/notes.md")
    assert not scope.allows("docs/other.md")


@pytest.mark.parametrize(
    "path",
    [
        "services/pipeline/../../web/app.ts",  # PurePosixPath.full_match would accept this
        "/services/pipeline/x.py",
        "services\\pipeline\\x.py",
        "services/pipeline//x.py",
        "./services/pipeline/x.py",
    ],
)
def test_unclean_paths_are_refused_even_when_they_match_a_pattern(path: str) -> None:
    assert not _scope().allows(path)


def test_patterns_match_whole_paths_not_prefixes() -> None:
    scope = Scope(
        affected=(AffectedComponent(component="c", reason="r", paths=("services/pipe/**",)),),
        excluded=(),
        changed_files=frozenset(),
    )
    assert scope.allows("services/pipe/a.py")
    assert not scope.allows("services/pipeline/a.py")


def test_single_file_pattern() -> None:
    scope = Scope(
        affected=(AffectedComponent(component="c", reason="r", paths=("pyproject.toml",)),),
        excluded=(),
        changed_files=frozenset(),
    )
    assert scope.allows("pyproject.toml")
    assert not scope.allows("sub/pyproject.toml")


def test_matching_is_case_sensitive() -> None:
    assert not _scope().allows("Services/Pipeline/x.py")


def test_empty_scope_allows_only_changed_files() -> None:
    scope = Scope(affected=(), excluded=(), changed_files=frozenset({"a.py"}))
    assert scope.allows("a.py")
    assert not scope.allows("b.py")


def test_component_names_list_affected_and_excluded() -> None:
    scope = _scope()
    assert scope.affected_names == ("data-pipeline", "shared-schemas")
    assert scope.excluded_names == ("frontend",)


# ── validation ───────────────────────────────────────────────────────────────


def test_a_component_cannot_be_both_affected_and_excluded() -> None:
    with pytest.raises(ValueError, match="frontend"):
        Scope(
            affected=(AffectedComponent(component="frontend", reason="r", paths=("web/**",)),),
            excluded=(FRONTEND,),
            changed_files=frozenset(),
        )


def test_component_names_are_unique() -> None:
    with pytest.raises(ValueError, match="data-pipeline"):
        Scope(affected=(PIPELINE, PIPELINE), excluded=(), changed_files=frozenset())


@pytest.mark.parametrize("pattern", ["../x/**", "/abs/**", "a/../b/**", "a\\b/**", ""])
def test_unclean_patterns_are_rejected(pattern: str) -> None:
    with pytest.raises(ValueError, match="pattern"):
        AffectedComponent(component="c", reason="r", paths=(pattern,))


def test_affected_component_needs_at_least_one_path() -> None:
    with pytest.raises(ValueError, match="paths"):
        AffectedComponent(component="c", reason="r", paths=())


@pytest.mark.parametrize(("component", "reason"), [("", "r"), ("c", ""), ("  ", "r"), ("c", "  ")])
def test_names_and_reasons_are_required(component: str, reason: str) -> None:
    with pytest.raises(ValueError):
        AffectedComponent(component=component, reason=reason, paths=("a/**",))
    with pytest.raises(ValueError):
        ExcludedComponent(component=component, reason=reason)


def test_unclean_changed_file_is_rejected() -> None:
    with pytest.raises(ValueError, match="changed file"):
        Scope(affected=(), excluded=(), changed_files=frozenset({"../x.py"}))


# ── ToolScope: the scope plus expansions granted during the review ───────────


def _tool_scope(max_expansions: int = 2) -> ToolScope:
    scope = Scope(
        affected=(AffectedComponent(component="api", reason="changed", paths=("services/api/**",)),),
        excluded=(),
        changed_files=frozenset({"README.md"}),
    )
    return ToolScope(scope, max_expansions)


def test_tool_scope_starts_as_the_scope() -> None:
    tools = _tool_scope()
    assert tools.allows("services/api/app.py") and tools.allows("README.md")
    assert not tools.allows("web/app.ts")
    assert (tools.requests, tools.granted) == ((), ())


def test_a_granted_directory_covers_what_is_below_it_and_nothing_else() -> None:
    tools = _tool_scope()
    assert tools.expand("web/", "the page calls the API") == (True, "Allowed: web may now be read.")
    assert tools.allows("web") and tools.allows("web/app.ts") and tools.allows("web/a/b.ts")
    assert not tools.allows("webapp/x.ts")  # a prefix of the name is not the directory
    assert not tools.allows("web/../secret")


def test_expansions_are_limited_and_all_recorded() -> None:
    tools = _tool_scope(max_expansions=1)
    assert tools.expand("libs/a.py", " needed ")[0]
    assert tools.expand("libs/a.py", "again") == (True, "libs/a.py is already readable.")
    assert tools.expand("libs/b.py", "more") == (
        False,
        "Refused: this review may read at most 1 paths beyond its scope.",
    )
    assert [(r.path, r.reason, r.allowed) for r in tools.requests] == [
        ("libs/a.py", "needed", True),
        ("libs/b.py", "more", False),
    ]
    assert tools.granted == ("libs/a.py",)


@pytest.mark.parametrize("path", ["", "/etc", "../x", "a/../b", "a\\b", "C:/x"])
def test_expansion_refuses_paths_outside_the_repository_without_counting(path: str) -> None:
    tools = _tool_scope(max_expansions=1)
    allowed, answer = tools.expand(path, "reason")
    assert not allowed
    assert answer == "Refused: the path must be relative to the repository root, without '..' or '\\'."
    assert tools.requests == ()


def test_expansion_needs_a_reason_and_a_valid_limit() -> None:
    assert _tool_scope().expand("web", " ") == (False, "Refused: give a reason for reading this path.")
    assert _tool_scope(max_expansions=0).expand("web", "r")[0] is False
    with pytest.raises(ValueError, match="must not be negative"):
        _tool_scope(max_expansions=-1)
