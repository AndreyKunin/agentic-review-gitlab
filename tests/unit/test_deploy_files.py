"""``ai-review deploy-files``: the setup scripts, the Compose bundle and the Helm chart, written out of the
installed reviewer in the layout the scripts expect (defect 2026-12-11: the image had none of them). That the
image itself carries them is tested in tests/functional/test_install.py (F-INST-09)."""

import io
import os
import shutil
from pathlib import Path

import pytest

from ai_review.cli import EXIT_ENVIRONMENT, EXIT_OK, main

DEPLOY = Path(__file__).resolve().parents[2] / "deploy"
PARTS = ("setup", "compose", "helm/ai-review")


def _files(folder: Path) -> dict[str, bytes]:
    return {p.relative_to(folder).as_posix(): p.read_bytes() for p in folder.rglob("*") if p.is_file()}


def _run(*argv: str) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    code = main(["deploy-files", *argv], environ={}, out=out, err=err)
    return code, out.getvalue(), err.getvalue()


def test_the_files_are_written_as_shipped(tmp_path: Path) -> None:
    target = tmp_path / "ai-review-setup"
    code, out, err = _run("--output", str(target))
    assert (code, err) == (EXIT_OK, "")
    expected = {f"{part}/{name}": data for part in PARTS for name, data in _files(DEPLOY / part).items()}
    assert _files(target) == expected
    assert f"wrote {len(expected)} files to {target}" in out
    assert (target / "helm" / "ai-review" / "templates" / "deployment.yaml").is_file()


@pytest.mark.skipif(os.name != "posix", reason="file modes are POSIX")
def test_the_scripts_can_be_run(tmp_path: Path) -> None:
    _run("--output", str(tmp_path / "out"))
    scripts = sorted((tmp_path / "out" / "setup").glob("*.sh"))
    assert [s.name for s in scripts] == ["common.sh", "setup-aws.sh", "setup-compose.sh", "setup-k8s.sh"]
    assert all(s.stat().st_mode & 0o111 for s in scripts)


def test_compiled_files_are_never_shipped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The image compiles deploy/setup/webhooks.py (F-INST-09 found its __pycache__ in the output)."""
    source = tmp_path / "packaged"
    for part in PARTS:
        shutil.copytree(DEPLOY / part, source / part)
    (source / "setup" / "__pycache__").mkdir()
    (source / "setup" / "__pycache__" / "webhooks.cpython-315.pyc").write_bytes(b"compiled")
    monkeypatch.setattr("ai_review.cli.deploy_source", lambda: source)
    _run("--output", str(tmp_path / "out"))
    assert not list((tmp_path / "out").rglob("__pycache__"))


def test_an_existing_folder_with_files_is_never_overwritten(tmp_path: Path) -> None:
    (tmp_path / "service.env").write_text("GITLAB_API_TOKEN=kept\n", encoding="utf-8")
    code, _, err = _run("--output", str(tmp_path))
    assert code == EXIT_ENVIRONMENT and "is not empty: nothing written" in err
    assert (tmp_path / "service.env").read_text(encoding="utf-8") == "GITLAB_API_TOKEN=kept\n"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["service.env"]


def test_an_empty_existing_folder_is_used(tmp_path: Path) -> None:
    code, _, _ = _run("--output", str(tmp_path))
    assert code == EXIT_OK and (tmp_path / "setup" / "setup-compose.sh").is_file()
