"""Design §4.1: dependencies point downwards only — checked on every module's imports."""

import ast
from pathlib import Path

import pytest

import ai_review

ROOT = Path(ai_review.__file__).parent

# layer → the layers its modules may import (besides the standard library and third-party packages)
ALLOWED = {
    "domain": {"domain"},
    "ports": {"domain", "ports"},
    "application": {"domain", "ports", "application"},
    "adapters": {"domain", "ports", "adapters"},
}


def _layer(module: str) -> str | None:
    parts = module.split(".")
    return parts[1] if len(parts) > 1 and parts[0] == "ai_review" and parts[1] in ALLOWED else None


def _imports(path: Path) -> list[str]:
    tree = ast.parse(path.read_bytes(), filename=str(path))
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found += [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            found.append(node.module)
    return [name for name in found if name.startswith("ai_review.")]


def _modules() -> list[tuple[str, Path]]:
    return [
        (".".join(("ai_review", *path.relative_to(ROOT).with_suffix("").parts)), path)
        for path in ROOT.rglob("*.py")
    ]


@pytest.mark.parametrize(("module", "path"), [m for m in _modules() if _layer(m[0])], ids=lambda v: str(v))
def test_imports_point_downwards(module: str, path: Path) -> None:
    layer = _layer(module)
    assert layer is not None
    wrong = [name for name in _imports(path) if _layer(name) not in ALLOWED[layer]]
    assert wrong == [], f"{module} ({layer}) may not import {wrong}"


def test_the_check_sees_a_wrong_import(tmp_path: Path) -> None:
    bad = tmp_path / "bad.py"
    bad.write_bytes(
        b"from ai_review.adapters.gitlab.client import GitLabClient\nimport ai_review.domain.scope\n"
    )
    assert _imports(bad) == ["ai_review.adapters.gitlab.client", "ai_review.domain.scope"]
    assert _layer("ai_review.adapters.gitlab.client") not in ALLOWED["application"]
    assert _layer("ai_review.cli") is None
