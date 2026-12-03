"""Secret providers (plan step 16 part B; design §8.8): environment, Kubernetes files, Vault/OpenBao, AWS.

Each provider fetches its raw values its own way; ``pick`` then applies the same rules to all of them, so
they behave alike: every required name present and not empty, optional names only when present, every
problem reported at once, values wrapped in ``SecretValue``.
"""

from collections.abc import Collection, Mapping

from ai_review.domain.secrets import SecretValue
from ai_review.ports.secrets import SecretProblem, SecretsUnavailable


def pick(
    provider: str,
    found: Mapping[str, object],
    required: Collection[str],
    optional: Collection[str],
    problems: Collection[SecretProblem] = (),
) -> dict[str, SecretValue]:
    """The requested values from what the store holds; raises listing every problem (``problems`` first)."""
    errors = list(problems)
    values: dict[str, SecretValue] = {}
    for name in [*required, *optional]:
        if name not in found:
            if name in required and not any(p.name == name for p in errors):
                errors.append(SecretProblem(name, "is missing"))
            continue
        value = found[name]
        if not isinstance(value, str):
            errors.append(SecretProblem(name, "is not text"))
        elif value == "":
            if name in required:
                errors.append(SecretProblem(name, "is empty"))
        else:
            values[name] = SecretValue(value)
    if errors:
        raise SecretsUnavailable(provider, errors)
    return values
