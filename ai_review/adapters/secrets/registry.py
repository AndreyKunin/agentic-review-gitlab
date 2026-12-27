"""Which secrets the service needs, and the provider that gives them (plan step 16 part B; design §8.8).

``secret_names`` is the one list of what is a secret: the GitLab bot token, the webhook secret, the optional
read token, and the model key ``model.connection.api_key_env`` names. Everything else — URLs, project ids,
the cloud SDKs' identity variables — stays an ordinary environment variable.

``load_service_secrets`` is what ``ai-review serve`` and ``ai-review secrets check`` run at start: it builds
the provider ``secrets.provider`` names, refuses a secret that is also set in the environment (with a provider
other than ``environment``, one source only), and retries a store that is briefly unreachable.
"""

import asyncio
import ssl
from collections.abc import Awaitable, Callable, Mapping
from functools import partial
from pathlib import Path

import httpx

from ai_review.adapters.config.schema import (
    DefaultsFile,
    Installation,
    LocalDefaultsFile,
    SecretsSettings,
    model_environment_names,
)
from ai_review.adapters.secrets.aws import AwsSecretProvider
from ai_review.adapters.secrets.environment import EnvironmentSecretProvider
from ai_review.adapters.secrets.kubernetes import KubernetesSecretProvider
from ai_review.adapters.secrets.vault import VaultSecretProvider
from ai_review.domain.secrets import SecretValue
from ai_review.ports.secrets import SecretProblem, SecretProvider, SecretsUnavailable

GITLAB_SECRETS_REQUIRED = ("GITLAB_API_TOKEN", "GITLAB_WEBHOOK_SECRET")
GITLAB_SECRETS_OPTIONAL = ("GITLAB_READ_TOKEN",)
LOCAL_SECRETS_REQUIRED = ("GITLAB_API_TOKEN", "AI_REVIEW_SIGNING_KEY")  # Tier 3: no webhooks, clones or model
ATTEMPTS = 3
RETRY_DELAYS_S = (3.0, 6.0)  # about 10 s in all before the service gives up


def secret_names(defaults: Installation) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """(required, optional) secret names of the service: Tier 2, or Tier 3 (design §2.1)."""
    if isinstance(defaults, LocalDefaultsFile):
        return LOCAL_SECRETS_REQUIRED, ()
    required = list(GITLAB_SECRETS_REQUIRED)
    optional = list(GITLAB_SECRETS_OPTIONAL)
    for setting, name, needed, _ in model_environment_names(defaults.model):
        if setting == "model.connection.api_key_env":
            (required if needed else optional).append(name)
    return tuple(required), tuple(optional)


def child_secret_names(defaults: DefaultsFile) -> tuple[str, ...]:
    """What a review or question process needs: the GitLab tokens and the model key — not the webhook
    secret."""
    required, optional = secret_names(defaults)
    return tuple(n for n in (*required, *optional) if n != "GITLAB_WEBHOOK_SECRET")


def hidden_names(defaults: DefaultsFile) -> tuple[str, ...]:
    """Secret names a child process must not find in its environment (it gets its secrets on stdin)."""
    required, optional = secret_names(defaults)
    return (*required, *optional, "GITLAB_TOKEN")


def with_secrets(environ: Mapping[str, str], secrets: Mapping[str, SecretValue]) -> dict[str, str]:
    """``environ`` with the secrets added — an in-memory mapping for this process's settings, never written
    to the process environment, so children and ``/proc/<pid>/environ`` do not see them."""
    return {**environ, **{name: value.reveal() for name, value in secrets.items()}}


def create(
    settings: SecretsSettings,
    environ: Mapping[str, str],
    client: Callable[..., httpx.AsyncClient] = httpx.AsyncClient,
) -> SecretProvider:
    """The provider ``secrets.provider`` names (the schema guarantees its section is there)."""
    if settings.provider == "kubernetes":
        assert settings.kubernetes is not None
        return KubernetesSecretProvider(Path(settings.kubernetes.directory))
    if settings.provider == "vault":
        vault = settings.vault
        assert vault is not None
        verify: ssl.SSLContext | bool = True
        if vault.ca_file is not None:
            verify = ssl.create_default_context(cafile=vault.ca_file)
        return VaultSecretProvider(
            address=vault.address,
            auth_mount=vault.auth_mount,
            role=vault.role,
            token_file=Path(vault.token_file),
            mount=vault.mount,
            path=vault.path,
            namespace=vault.namespace,
            client=partial(client, verify=verify),
        )
    if settings.provider == "aws":
        aws = settings.aws
        assert aws is not None
        return AwsSecretProvider(url=aws.url, region=aws.region, secret_id=aws.secret_id, client=client)
    return EnvironmentSecretProvider(environ)


async def load_service_secrets(
    defaults: Installation,
    environ: Mapping[str, str],
    *,
    provider: SecretProvider | None = None,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> dict[str, SecretValue]:
    """The service's secrets from its provider, or ``SecretsUnavailable`` listing every problem."""
    provider = provider or create(defaults.secrets, environ)
    required, optional = secret_names(defaults)
    if provider.kind != "environment":
        doubled = [n for n in (*required, *optional) if environ.get(n)]
        if doubled:
            raise SecretsUnavailable(
                provider.kind,
                [SecretProblem(n, "is set in the environment too; remove it there") for n in doubled],
            )
    for attempt in range(ATTEMPTS):
        try:
            return dict(await provider.load(required, optional))
        except SecretsUnavailable as error:
            if not error.transient or attempt == ATTEMPTS - 1:
                raise
            await sleep(RETRY_DELAYS_S[attempt])
    raise AssertionError("unreachable")  # pragma: no cover
