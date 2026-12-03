"""Components of the MR (plan R6, kept from the previous engine's scope step for triage and questions): the
component map's rules applied by code."""

from ai_review.application.steps.components import dependents, direct_mapping, merge
from ai_review.application.steps.model import (
    AffectedSubmission,
    ExcludedSubmission,
    ScopeSubmission,
    UsageData,
)
from ai_review.ports.config import ComponentSpec

MAP = (
    ComponentSpec("api", ("services/api/**",), ("schemas",)),
    ComponentSpec("schemas", ("libs/schemas/**",)),
    ComponentSpec("web", ("web/**",), ("api",)),
    ComponentSpec("docs", ("docs/**",)),
)


def test_direct_mapping_and_dependents() -> None:
    mapped = direct_mapping(["libs/schemas/e.json", "services/api/a.py", "tools/x.py"], MAP)
    assert mapped == {"schemas": ["libs/schemas/e.json"], "api": ["services/api/a.py"]}
    assert dependents({"schemas"}, MAP) == ["api", "web"]  # web depends on api, which depends on schemas
    assert dependents({"web"}, MAP) == []


def test_changed_components_stay_affected_whatever_the_model_says() -> None:
    submitted = ScopeSubmission(
        affected=[AffectedSubmission(component="tools", reason="build scripts", paths=["tools/**"])],
        excluded=[
            ExcludedSubmission(component="schemas", reason="model thinks unaffected"),
            ExcludedSubmission(component="docs", reason="no docs"),
        ],
    )
    mapped = {"schemas": ["libs/schemas/e.json"]}
    result = merge(submitted, MAP, mapped, ("libs/schemas/e.json", "tools/x.py"), UsageData())
    assert [(c.component, c.reason) for c in result.affected] == [
        ("schemas", "1 changed file"),
        ("api", "depends on a changed component"),
        ("web", "depends on a changed component"),
        ("tools", "build scripts"),
    ]
    assert [c.component for c in result.excluded] == ["docs"]  # schemas cannot be excluded
    assert result.scope().allows("tools/build.sh") and result.scope().allows("services/api/x.py")


def test_map_paths_win_and_every_map_component_is_listed() -> None:
    submitted = ScopeSubmission(
        affected=[AffectedSubmission(component="docs", reason="readme mentions api", paths=["anything/**"])],
        excluded=[],
    )
    result = merge(submitted, MAP, {"web": ["web/a.ts"]}, ("web/a.ts",), UsageData())
    docs = next(c for c in result.affected if c.component == "docs")
    assert docs.paths == ("docs/**",)
    assert {c.component for c in result.excluded} == {"api", "schemas"}
    assert all(e.reason for e in result.excluded)


def test_a_component_without_paths_is_named_but_reads_nothing() -> None:
    submitted = ScopeSubmission(affected=[AffectedSubmission(component="ghost", reason="?")], excluded=[])
    result = merge(submitted, (), {}, ("a.py",), UsageData())
    assert [c.component for c in result.affected] == ["ghost"]
    assert result.scope().affected == () and result.scope().allows("a.py")
