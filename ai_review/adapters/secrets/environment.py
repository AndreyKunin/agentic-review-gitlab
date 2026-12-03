"""The ``environment`` provider: each secret is the environment variable of its name (Tier 1, and the
default for Tier 2)."""

from collections.abc import Collection, Mapping

from ai_review.adapters.secrets import pick
from ai_review.domain.secrets import SecretValue


class EnvironmentSecretProvider:
    kind = "environment"

    def __init__(self, environ: Mapping[str, str]) -> None:
        self._environ = environ

    async def load(self, required: Collection[str], optional: Collection[str]) -> Mapping[str, SecretValue]:
        names = [*required, *optional]
        return pick(self.kind, {n: self._environ[n] for n in names if n in self._environ}, required, optional)
