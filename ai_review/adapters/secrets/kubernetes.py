"""The ``kubernetes`` provider: a Kubernetes Secret mounted as a volume — one file per secret name.

The file ``<directory>/<name>`` holds the value; one trailing newline (``\\n`` or ``\\r\\n``) is removed, as
editors and ``kubectl create secret --from-file`` often add one. Kubernetes keeps the files in memory and
links each through ``..data``; a link that leads out of the directory is refused. The files are read once,
at start (design §8.8).
"""

import asyncio
from collections.abc import Collection, Mapping
from pathlib import Path

from ai_review.adapters.secrets import pick
from ai_review.domain.secrets import SecretValue
from ai_review.ports.secrets import SecretProblem, SecretsUnavailable

MAX_BYTES = 64 * 1024  # a secret, not a file of data


class KubernetesSecretProvider:
    kind = "kubernetes"

    def __init__(self, directory: Path) -> None:
        self._directory = directory

    async def load(self, required: Collection[str], optional: Collection[str]) -> Mapping[str, SecretValue]:
        return await asyncio.to_thread(self._load, required, optional)

    def _load(self, required: Collection[str], optional: Collection[str]) -> Mapping[str, SecretValue]:
        if not self._directory.is_dir():
            missing = f"directory {self._directory.as_posix()} does not exist"
            raise SecretsUnavailable(self.kind, [SecretProblem("provider", missing)])
        root = self._directory.resolve()
        found: dict[str, str] = {}
        problems: list[SecretProblem] = []
        for name in [*required, *optional]:
            path = self._directory / name
            if not path.exists():
                continue  # pick() reports a missing required one
            if not path.resolve().is_relative_to(root):
                problems.append(SecretProblem(name, "is a link that leads out of the directory"))
                continue
            try:
                raw = path.read_bytes()
            except OSError:
                problems.append(SecretProblem(name, "cannot be read (check the file's mode and owner)"))
                continue
            if len(raw) > MAX_BYTES:
                problems.append(SecretProblem(name, f"is larger than {MAX_BYTES} bytes"))
                continue
            try:
                text = raw.decode("utf-8")
            except UnicodeDecodeError:
                problems.append(SecretProblem(name, "is not UTF-8 text"))
                continue
            found[name] = text.removesuffix("\n").removesuffix("\r")
        return pick(self.kind, found, required, optional, problems)
