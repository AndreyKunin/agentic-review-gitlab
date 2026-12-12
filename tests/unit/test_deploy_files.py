"""``ai-review deploy-files``: the Compose bundle and the Helm chart, written out of the installed reviewer
(defect 2026-12-11: the image had neither, so whoever received only the image could not install Tier 2).
That the image itself carries them is tested in tests/functional/test_install.py (F-INST-09)."""

import io
from pathlib import Path

import pytest

from ai_review.cli import EXIT_ENVIRONMENT, EXIT_OK, main

DEPLOY = Path(__file__).resolve().parents[2] / "deploy"
SOURCES = {"compose": DEPLOY / "compose", "helm": DEPLOY / "helm" / "ai-review"}


def _files(folder: Path) -> dict[str, bytes]:
    return {p.relative_to(folder).as_posix(): p.read_bytes() for p in folder.rglob("*") if p.is_file()}


def _run(*argv: str) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    code = main(["deploy-files", *argv], environ={}, out=out, err=err)
    return code, out.getvalue(), err.getvalue()


@pytest.mark.parametrize("kind", ["compose", "helm"])
def test_the_files_are_written_as_shipped(tmp_path: Path, kind: str) -> None:
    target = tmp_path / kind
    code, out, err = _run(kind, "--output", str(target))
    assert (code, err) == (EXIT_OK, "")
    assert _files(target) == _files(SOURCES[kind])
    assert f"wrote {len(_files(target))} files to {target}" in out


def test_the_chart_keeps_its_folders(tmp_path: Path) -> None:
    _run("helm", "--output", str(tmp_path / "chart"))
    assert (tmp_path / "chart" / "Chart.yaml").is_file()
    assert (tmp_path / "chart" / "templates" / "deployment.yaml").is_file()


def test_an_existing_folder_with_files_is_never_overwritten(tmp_path: Path) -> None:
    (tmp_path / "service.env").write_text("GITLAB_API_TOKEN=kept\n", encoding="utf-8")
    code, _, err = _run("compose", "--output", str(tmp_path))
    assert code == EXIT_ENVIRONMENT and "is not empty: nothing written" in err
    assert (tmp_path / "service.env").read_text(encoding="utf-8") == "GITLAB_API_TOKEN=kept\n"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["service.env"]


def test_an_empty_existing_folder_is_used(tmp_path: Path) -> None:
    code, _, _ = _run("compose", "--output", str(tmp_path))
    assert code == EXIT_OK and (tmp_path / "compose.yaml").is_file()


def test_an_unknown_kind_is_refused() -> None:
    with pytest.raises(SystemExit) as exited:
        _run("kustomize", "--output", "x")
    assert exited.value.code == 2
