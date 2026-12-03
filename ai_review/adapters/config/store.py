"""The service's ``defaults.yaml`` revisions on its volume, Tier 2 (design §4.6, §5.4; plan step 16 part A).

Each revision's file is ``<data>/config/revisions/<revision>.yaml``; the database's ``config_revisions`` holds
its status, digest and history. A file is written to a temporary name, flushed to disk and renamed, so a
crash leaves either the whole new file or none. A file is never changed once written; a revision whose file
is missing or does not match its digest cannot be used.
"""

import hashlib
import os
import tempfile
from pathlib import Path

from ai_review.ports.config import RevisionUnavailable


class RevisionFileMissing(RevisionUnavailable):
    def __init__(self, revision: int, problem: str) -> None:
        super().__init__(f"configuration revision {revision}: {problem}")
        self.revision = revision


def digest(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


class ConfigFiles:
    def __init__(self, data_dir: Path) -> None:
        self.directory = data_dir / "config" / "revisions"

    def path(self, revision: int) -> Path:
        return self.directory / f"{revision}.yaml"

    def write(self, revision: int, content: bytes) -> None:
        """Atomically: temporary file, fsync, rename; then the directory entry is flushed too."""
        self.directory.mkdir(parents=True, exist_ok=True)
        handle, temporary = tempfile.mkstemp(prefix=f".{revision}-", suffix=".tmp", dir=self.directory)
        try:
            with os.fdopen(handle, "wb") as file:
                file.write(content)
                file.flush()
                os.fsync(file.fileno())
            os.replace(temporary, self.path(revision))
        except BaseException:
            Path(temporary).unlink(missing_ok=True)
            raise
        if hasattr(os, "O_DIRECTORY"):  # POSIX: make the rename itself durable
            directory = os.open(self.directory, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)

    def read(self, revision: int, sha256: str) -> bytes:
        """The revision's file, checked against its digest."""
        try:
            content = self.path(revision).read_bytes()
        except OSError:
            raise RevisionFileMissing(revision, "its file is missing from the volume") from None
        if digest(content) != sha256:
            raise RevisionFileMissing(revision, "its file does not match its digest")
        return content
