"""SecretProvider interface (plan step 16 part B; design §8.8): where the Tier 2 service gets its secrets.

The service reads its secrets once, at start, from the provider ``defaults.yaml`` names
(``secrets.provider``): environment variables, a mounted Kubernetes Secret, Vault/OpenBao, or AWS Secrets
Manager. A provider gets every name in one call and answers with every value — or with every problem at
once. Values exist only as ``SecretValue``; a problem names the secret and what is wrong, never a value.
"""

from collections.abc import Collection, Mapping
from dataclasses import dataclass
from typing import Protocol

from ai_review.domain.secrets import SecretValue


@dataclass(frozen=True)
class SecretProblem:
    name: str  # the secret's name, or "provider" for a problem with the store itself
    problem: str  # "is missing", "is empty", "access denied", "unreachable", … — never a value
    transient: bool = False  # the store may answer if asked again a moment later

    def __str__(self) -> str:
        return f"{self.name} {self.problem}"


class SecretsUnavailable(Exception):
    """The provider could not give every required secret; ``problems`` lists them all."""

    def __init__(self, provider: str, problems: Collection[SecretProblem]) -> None:
        self.provider = provider
        self.problems = tuple(problems)
        super().__init__("; ".join(f"secrets ({provider}): {p}" for p in self.problems))

    @property
    def transient(self) -> bool:
        return all(p.transient for p in self.problems)


class SecretProvider(Protocol):
    @property
    def kind(self) -> str:
        """``environment``, ``kubernetes``, ``vault`` or ``aws`` — for messages and logs."""
        ...

    async def load(self, required: Collection[str], optional: Collection[str]) -> Mapping[str, SecretValue]:
        """Every required name, and the optional ones the store has, in one call. Raises
        ``SecretsUnavailable`` listing every problem; an empty value counts as missing."""
        ...
