"""The configuration revisions' files on the volume (plan step 16 part A; design §4.6, §5.4)."""

from pathlib import Path

import pytest

from ai_review.adapters.config.store import ConfigFiles, RevisionFileMissing, digest

CONTENT = b"version: 1\nbudget: {}\n"


def test_a_revision_is_written_and_read_back_by_its_digest(tmp_path: Path) -> None:
    files = ConfigFiles(tmp_path)
    files.write(3, CONTENT)
    assert files.path(3) == tmp_path / "config" / "revisions" / "3.yaml"
    assert files.read(3, digest(CONTENT)) == CONTENT
    assert [p.name for p in files.directory.iterdir()] == ["3.yaml"]  # no temporary file left


def test_a_missing_or_altered_file_cannot_be_used(tmp_path: Path) -> None:
    files = ConfigFiles(tmp_path)
    with pytest.raises(RevisionFileMissing, match="revision 4: its file is missing"):
        files.read(4, digest(CONTENT))
    files.write(4, CONTENT)
    files.path(4).write_bytes(CONTENT + b"# edited by hand\n")
    with pytest.raises(RevisionFileMissing, match="does not match its digest"):
        files.read(4, digest(CONTENT))


def test_a_failed_write_leaves_no_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import os

    files = ConfigFiles(tmp_path)

    def broken(*args: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", broken)
    with pytest.raises(OSError, match="disk full"):
        files.write(5, CONTENT)
    assert list(files.directory.iterdir()) == []
