"""Environment variables — the only module that reads them (design §4.6, §9.1).

Each variable is declared once with its tier, whether it is a secret, what kind of value it takes, which
commands need it, and a short description. Values are
checked at start-up; an error names the variable and the problem, never the value. Secrets are wrapped in
``SecretValue`` so they cannot end up in a log line, a repr or an f-string by accident.

``.env.local`` is loaded only when ``AI_REVIEW_ENV_FILE`` names it (developer machines). Variables already set
in the real environment win over the file.
"""

import os
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from types import MappingProxyType
from urllib.parse import urlsplit

from ai_review.adapters.config.schema import ADAPTERS, DefaultsFile, model_environment_names
from ai_review.domain.scope import is_clean_repository_path
from ai_review.domain.secrets import SecretValue


class Tier(StrEnum):
    ONE = "1"
    TWO = "2"
    BOTH = "both"
    LOCAL = "local"


class Role(StrEnum):
    """What the process is about to do; decides which variables are required."""

    RUN = "run"  # Tier 1 CI job: ai-review run; its settings are CI/CD variables
    SUBMIT = "submit"  # Tier 2 CI client: ai-review submit
    SERVE = "serve"  # Tier 2 service: ai-review serve
    CHILD = "child"  # Tier 2 review and question processes, started by the service
    READ = "read"  # ai-review config show --project --mr: reads GitLab
    ADMIN = "admin"  # operator's admin CLI: ai-review admin …
    OFFLINE = "offline"  # ai-review config …: no network


class Kind(StrEnum):
    TEXT = "text"
    URL = "url"
    NUMBER = "number"
    ADAPTER = "adapter"
    PORT = "port"
    LOG_LEVEL = "log_level"
    USERNAMES = "usernames"
    PATH = "path"
    FILE_NAME = "file_name"


@dataclass(frozen=True)
class EnvVar:
    name: str
    description: str
    tier: Tier
    kind: Kind
    secret: bool = False
    required_for: frozenset[Role] = frozenset()
    default: str | None = None


_GITLAB_ROLES = frozenset({Role.RUN, Role.SERVE, Role.CHILD, Role.READ})

ENV_VARS: tuple[EnvVar, ...] = (
    EnvVar("GITLAB_URL", "GitLab base URL.", Tier.BOTH, Kind.URL, required_for=_GITLAB_ROLES),
    EnvVar(
        "GITLAB_API_TOKEN",
        "Bot token: read MRs, post reviews, reply to and resolve its own threads.",
        Tier.BOTH,
        Kind.TEXT,
        secret=True,
        required_for=_GITLAB_ROLES,
    ),
    # ── Tier 1: the installation's settings are CI/CD variables (config/variables.py)
    EnvVar(
        "AI_REVIEW_MODEL_ADAPTER",
        "Tier 1: the model provider's adapter.",
        Tier.ONE,
        Kind.ADAPTER,
        required_for=frozenset({Role.RUN}),
    ),
    EnvVar(
        "AI_REVIEW_MODEL",
        "Tier 1: the review model's id.",
        Tier.ONE,
        Kind.TEXT,
        required_for=frozenset({Role.RUN}),
    ),
    EnvVar("AI_REVIEW_VERIFIER_MODEL", "Tier 1: the model that verifies findings.", Tier.ONE, Kind.TEXT),
    EnvVar("AI_REVIEW_TRIAGE_MODEL", "Tier 1: the model that plans the review.", Tier.ONE, Kind.TEXT),
    EnvVar("AI_REVIEW_MODEL_API_KEY", "The model provider's API key.", Tier.BOTH, Kind.TEXT, secret=True),
    EnvVar("AI_REVIEW_MODEL_BASE_URL", "The model endpoint's URL.", Tier.BOTH, Kind.URL),
    EnvVar("AI_REVIEW_MODEL_REGION", "Tier 1: bedrock region or vertex location.", Tier.ONE, Kind.TEXT),
    EnvVar("AI_REVIEW_MODEL_PROJECT", "The Google Cloud project of vertex.", Tier.BOTH, Kind.TEXT),
    EnvVar(
        "AI_REVIEW_MODEL_CONTEXT_WINDOW", "Tier 1: openai_compatible's context window.", Tier.ONE, Kind.NUMBER
    ),
    EnvVar("AI_REVIEW_MAX_CONCURRENCY", "Tier 1: model calls at the same time.", Tier.ONE, Kind.NUMBER),
    EnvVar("AI_REVIEW_MAX_INPUT_TOKENS", "Tier 1: input tokens of one review.", Tier.ONE, Kind.NUMBER),
    EnvVar("AI_REVIEW_MAX_OUTPUT_TOKENS", "Tier 1: output tokens of one review.", Tier.ONE, Kind.NUMBER),
    EnvVar("AI_REVIEW_MAX_WORKSPACE_MB", "Tier 1: size limit of the review's clone.", Tier.ONE, Kind.NUMBER),
    EnvVar(
        "GITLAB_READ_TOKEN",
        "Separate read-only token for cloning; falls back to GITLAB_API_TOKEN.",
        Tier.BOTH,
        Kind.TEXT,
        secret=True,
    ),
    EnvVar(
        "GITLAB_WEBHOOK_SECRET",
        "Shared secret GitLab sends as X-Gitlab-Token with webhooks.",
        Tier.TWO,
        Kind.TEXT,
        secret=True,
        required_for=frozenset({Role.SERVE}),
    ),
    EnvVar(
        "GITLAB_TOKEN",
        "The operator's own GitLab personal access token for the admin CLI "
        "(read_user; api for webhooks sync).",
        Tier.TWO,
        Kind.TEXT,
        secret=True,
        required_for=frozenset({Role.ADMIN}),
    ),
    EnvVar(
        "AI_REVIEW_ADMINS",
        "Comma-separated GitLab usernames allowed to use the configuration API.",
        Tier.TWO,
        Kind.USERNAMES,
        required_for=frozenset({Role.SERVE}),
    ),
    EnvVar(
        "AI_REVIEW_OIDC_ISSUER",
        "Issuer of CI ID tokens: GitLab's external URL, when the service reaches GitLab at another address. "
        "Default: GITLAB_URL.",
        Tier.TWO,
        Kind.URL,
    ),
    EnvVar(
        "AI_REVIEW_OIDC_AUDIENCE",
        "Expected audience of CI ID tokens.",
        Tier.TWO,
        Kind.TEXT,
        default="ai-review",
    ),
    EnvVar(
        "AI_REVIEW_SERVICE_URL",
        "URL of the Review Service; setting it in CI variables switches the AI review jobs to Tier 2.",
        Tier.TWO,
        Kind.URL,
        required_for=frozenset({Role.SUBMIT, Role.ADMIN}),
    ),
    EnvVar(
        "AI_REVIEW_DEFAULTS_FILE",
        "Tier 2: the service's defaults.yaml, applied at first start and whenever it changes.",
        Tier.TWO,
        Kind.PATH,
        required_for=frozenset({Role.SERVE, Role.CHILD}),
    ),
    EnvVar(
        "AI_REVIEW_PROJECT_FILE",
        "Name of the project file in the repository.",
        Tier.BOTH,
        Kind.FILE_NAME,
        default="ai-review-rules.yaml",
    ),
    EnvVar("AI_REVIEW_DATA_DIR", "Persistent volume mount point.", Tier.TWO, Kind.PATH, default="/data"),
    EnvVar("AI_REVIEW_WORK_DIR", "Scratch directory for workspaces.", Tier.BOTH, Kind.PATH, default="/work"),
    EnvVar(
        "AI_REVIEW_ENV_FILE",
        "Path of a .env.local file to load — developer machines only.",
        Tier.LOCAL,
        Kind.PATH,
    ),
    EnvVar(
        "AI_REVIEW_ALLOW_UNSANDBOXED",
        "1: ai-review serve starts outside the hardened container, with warnings — developer machines only, "
        "never in an image or a deployment.",
        Tier.LOCAL,
        Kind.TEXT,
    ),
    EnvVar("LOG_LEVEL", "DEBUG, INFO, WARNING or ERROR.", Tier.BOTH, Kind.LOG_LEVEL, default="INFO"),
    EnvVar("PORT", "Port the service listens on.", Tier.BOTH, Kind.PORT, default="8080"),
)

_BY_NAME = {var.name: var for var in ENV_VARS}
_USERNAME = re.compile(r"[A-Za-z0-9_.][A-Za-z0-9_.-]*")


@dataclass(frozen=True)
class EnvError:
    name: str
    message: str

    def __str__(self) -> str:
        return f"{self.name} {self.message}"


class EnvironmentInvalid(Exception):
    def __init__(self, errors: Sequence[EnvError]) -> None:
        self.errors = tuple(errors)
        super().__init__("\n".join(str(error) for error in self.errors))


class SecretSource:
    """Resolves the ``*_env`` names of defaults.yaml to values (design §4.6)."""

    def __init__(self, environ: Mapping[str, str]) -> None:
        self._environ = environ

    def optional(self, name: str) -> SecretValue | None:
        value = self._environ.get(name)
        return SecretValue(value) if value else None

    def require(self, name: str) -> SecretValue:
        value = self.optional(name)
        if value is None:
            raise EnvironmentInvalid([EnvError(name, "is not set")])
        return value


def _check(var: EnvVar, value: str) -> str | None:
    """The problem with ``value``, or None. The message never repeats the value."""
    match var.kind:
        case Kind.URL:
            parts = urlsplit(value)
            if (
                parts.scheme not in {"http", "https"}
                or not parts.hostname
                or parts.username
                or parts.password
            ):
                return "must be an http(s) URL without credentials"
        case Kind.PORT:
            if not value.isdigit() or not 1 <= int(value) <= 65535:
                return "must be a port number 1-65535"
        case Kind.NUMBER:
            if not value.isdigit() or int(value) < 1:
                return "must be a whole number above 0"
        case Kind.ADAPTER:
            if value not in ADAPTERS:
                return f"must be one of: {', '.join(ADAPTERS)}"
        case Kind.LOG_LEVEL:
            if value not in {"DEBUG", "INFO", "WARNING", "ERROR"}:
                return "must be DEBUG, INFO, WARNING or ERROR"
        case Kind.USERNAMES:
            names = [name.strip() for name in value.split(",")]
            if not all(_USERNAME.fullmatch(name) for name in names):
                return "must be a comma-separated list of GitLab usernames"
        case Kind.FILE_NAME:
            if not is_clean_repository_path(value):
                return "must be a relative path inside the repository"
        case Kind.TEXT | Kind.PATH:
            if not value.strip():
                return "must not be blank"
    return None


@dataclass(frozen=True)
class Environment:
    """The declared variables after checking. Secrets are reachable only through ``secret()``."""

    _values: Mapping[str, str]
    _secrets: Mapping[str, SecretValue]
    secrets: SecretSource  # for the model credentials named in defaults.yaml

    def text(self, name: str) -> str | None:
        if _BY_NAME[name].secret:
            raise TypeError(f"{name} is a secret; use secret()")
        return self._values.get(name)

    def secret(self, name: str) -> SecretValue | None:
        if not _BY_NAME[name].secret:
            raise TypeError(f"{name} is not a secret; use text()")
        return self._secrets.get(name)

    def admins(self) -> frozenset[str]:
        raw = self.text("AI_REVIEW_ADMINS")
        return frozenset(name.strip() for name in raw.split(",")) if raw else frozenset()


def load_environment(environ: Mapping[str, str], role: Role) -> Environment:
    """Check every declared variable; raise EnvironmentInvalid listing all problems for ``role``."""
    errors: list[EnvError] = []
    values: dict[str, str] = {}
    secrets: dict[str, SecretValue] = {}
    for var in ENV_VARS:
        raw = environ.get(var.name, "")
        if raw == "":
            if role in var.required_for:
                errors.append(EnvError(var.name, "is not set"))
            elif var.default is not None:
                values[var.name] = var.default
            continue
        problem = _check(var, raw)
        if problem is not None:
            errors.append(EnvError(var.name, problem))
        elif var.secret:
            secrets[var.name] = SecretValue(raw)
        else:
            values[var.name] = raw
    if errors:
        raise EnvironmentInvalid(errors)
    return Environment(MappingProxyType(values), MappingProxyType(secrets), SecretSource(environ))


def check_model_environment(defaults: DefaultsFile, secrets: SecretSource) -> list[EnvError]:
    """The installation's adapter has its variables, and any endpoint they hold is an allowed host."""
    errors: list[EnvError] = []
    allowed = set(defaults.network.allowed_hosts)
    adapter = defaults.model.adapter
    for setting, name, required, holds_url in model_environment_names(defaults.model):
        value = secrets.optional(name)
        if value is None:
            if required:
                errors.append(EnvError(name, f"is not set (needed by the {adapter} adapter, {setting})"))
            continue
        if holds_url:
            host = urlsplit(value.reveal()).hostname
            if host is None or urlsplit(value.reveal()).scheme not in {"http", "https"}:
                errors.append(EnvError(name, "must be an http(s) URL"))
            elif host not in allowed:
                errors.append(EnvError(name, f"points to {host}, which is not in network.allowed_hosts"))
    return errors


def read_env_file(path: Path) -> dict[str, str]:
    """Parse a .env.local: KEY=VALUE lines, '#' comments, optional 'export ' and quotes; no expansion."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        raise EnvironmentInvalid(
            [EnvError("AI_REVIEW_ENV_FILE", "names a file that cannot be read")]
        ) from None
    result: dict[str, str] = {}
    for number, line in enumerate(lines, start=1):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        stripped = stripped.removeprefix("export ").lstrip()
        key, separator, value = stripped.partition("=")
        key = key.strip()
        if not separator or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
            raise EnvironmentInvalid(
                [EnvError("AI_REVIEW_ENV_FILE", f"line {number} is not a KEY=VALUE line")]
            )
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]
        result[key] = value
    return result


def collect_environment(environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """The process environment plus .env.local when AI_REVIEW_ENV_FILE names one; real variables win."""
    collected = dict(os.environ if environ is None else environ)
    env_file = collected.get("AI_REVIEW_ENV_FILE")
    if env_file:
        for key, value in read_env_file(Path(env_file)).items():
            collected.setdefault(key, value)
    return collected
