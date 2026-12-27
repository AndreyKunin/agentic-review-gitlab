"""Typed schema of defaults.yaml and ai-review-rules.yaml (design §4.6, §9.1, §9.2).

Every field carries a description: INSTALL.md's settings reference is written from them (design §11).
Validation rejects unknown keys, wrong types (no "5" for 5), an unknown adapter, a model endpoint missing from
``network.allowed_hosts``, sections a project may not set, and values that look like secrets. Errors name the
file, line and field, never the value.
"""

import dataclasses
import re
from collections.abc import Iterator
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    PlainValidator,
    StrictBool,
    StrictInt,
    StrictStr,
    ValidationError,
)

from ai_review.adapters.config.loader import ConfigError, ConfigInvalid, FieldPath, LoadedYaml, format_field
from ai_review.domain.findings import Severity
from ai_review.domain.scope import is_clean_repository_path

CONFIG_VERSION = 1
MAX_INSTRUCTIONS_CHARS = 20_000

# ── value types ──────────────────────────────────────────────────────────────

PositiveInt = Annotated[StrictInt, Field(gt=0)]
NonNegativeInt = Annotated[StrictInt, Field(ge=0)]


def _text(value: str) -> str:
    if not value.strip():
        raise ValueError("must not be empty")
    return value


def _token(value: str) -> str:
    if not value or any(char.isspace() for char in value):
        raise ValueError("must be a single word without spaces")
    return value


_ENV_NAME = re.compile(r"[A-Z_][A-Z0-9_]*")


def _env_name(value: str) -> str:
    if not _ENV_NAME.fullmatch(value):
        raise ValueError("must be the NAME of an environment variable (A-Z, 0-9, _), never its value")
    return value


_HOSTNAME = re.compile(
    r"(?=.{1,253}$)[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*"
)


def _hostname(value: str) -> str:
    if not _HOSTNAME.fullmatch(value):
        raise ValueError("must be a lowercase host name such as api.anthropic.com (no scheme, port or path)")
    return value


def _pattern(value: str) -> str:
    if not is_clean_repository_path(value):
        raise ValueError("must be a relative path pattern inside the repository (no leading /, no .., no \\)")
    return value


_AWS_REGION = re.compile(r"[a-z]{2}(?:-[a-z]+)+-[0-9]+")  # eu-central-1, us-gov-west-1
_GCP_REGION = re.compile(r"[a-z]+-[a-z]+[0-9]+")  # europe-west4, us-central1


def _region(value: str) -> str:
    if not _AWS_REGION.fullmatch(value):
        raise ValueError("must be an AWS region such as eu-central-1")
    return value


def _location(value: str) -> str:
    if value != "global" and not _GCP_REGION.fullmatch(value):
        raise ValueError("must be 'global' or a Google Cloud region such as europe-west4")
    return value


def _base_url(value: str) -> str:
    parts = urlsplit(value)
    valid = parts.scheme in {"http", "https"} and parts.hostname
    if not valid or parts.username or parts.password or parts.query or parts.fragment:
        raise ValueError("must be an http(s):// URL without credentials, query or fragment")
    return value


def _absolute_path(value: str) -> str:
    parts = value.split("/")
    if not value.startswith("/") or ".." in parts or "\\" in value or "//" in value:
        raise ValueError("must be an absolute path inside the container, such as /var/run/secrets/ai-review")
    return value


_STORE_PATH = re.compile(r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*")


def _store_path(value: str) -> str:
    if not _STORE_PATH.fullmatch(value) or ".." in value.split("/"):
        raise ValueError("must be a path such as ai-review/production (no leading or trailing /, no ..)")
    return value


_RESETS_AT = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]Z")


def _resets_at(value: str) -> str:
    if not _RESETS_AT.fullmatch(value):
        raise ValueError('must be a UTC time written HH:MMZ, e.g. "00:00Z" (quoted)')
    return value


def _diff_tokens(value: object) -> object:
    if value == "auto" or (type(value) is int and value > 0):
        return value
    raise ValueError("must be 'auto' or a positive whole number")


def _instructions(value: str) -> str:
    if len(value) > MAX_INSTRUCTIONS_CHARS:
        raise ValueError(f"must not be longer than {MAX_INSTRUCTIONS_CHARS} characters")
    return _text(value)


Text = Annotated[StrictStr, AfterValidator(_text)]
Token = Annotated[StrictStr, AfterValidator(_token)]
EnvName = Annotated[StrictStr, AfterValidator(_env_name)]
Hostname = Annotated[StrictStr, AfterValidator(_hostname)]
PathPattern = Annotated[StrictStr, AfterValidator(_pattern)]
DiffTokens = Annotated[Literal["auto"] | int, PlainValidator(_diff_tokens)]
BaseUrl = Annotated[StrictStr, AfterValidator(_base_url)]
AbsolutePath = Annotated[StrictStr, AfterValidator(_absolute_path)]
StorePath = Annotated[StrictStr, AfterValidator(_store_path)]

_BASE_URL = (
    "Replaces the provider's endpoint, e.g. for a proxy or an emulator in tests; "
    "its host must be in "
    "network.allowed_hosts."
)

SeverityName = Literal["critical", "high", "medium", "low"]
FailOn = Literal["critical", "high", "medium"]
ForkTrigger = Literal["on_request", "auto", "off"]
GateMode = Literal["blocking", "advisory"]
ExternalProcessing = Literal["allowed", "forbidden"]


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


# ── model and adapters ───────────────────────────────────────────────────────

ADAPTERS = ("anthropic", "openai", "gemini", "bedrock", "azure_openai", "vertex", "openai_compatible")

_ADAPTER = "Which access route to the model this installation uses."


class _ModelBase(_Model):
    model: Token = Field(description="The model id, as the adapter's provider names it.")
    verifier_model: Token = Field(
        description="The model for the sceptical verification pass; same adapter, may differ."
    )
    triage_model: Token | None = Field(
        default=None,
        description="The model for triage, the review's first call; same adapter, may be "
        "cheaper. Default: the review model.",
    )
    max_concurrency_per_review: PositiveInt = Field(
        description="LLM calls one review may have in flight at the same time."
    )
    context_window_tokens: PositiveInt | None = Field(
        default=None,
        description="Context window of the model in tokens; review.max_review_diff_tokens: auto is half of "
        "it. Default 128000 for hosted models; openai_compatible sets it in connection.capabilities.",
    )
    max_output_tokens: PositiveInt | None = Field(
        default=None, description="Most output tokens the model can produce in one answer; default 16384."
    )


class AnthropicConnection(_Model):
    api_key_env: EnvName = Field(description="Environment variable holding the Anthropic API key.")
    base_url: BaseUrl | None = Field(
        default=None, description=_BASE_URL + " Default https://api.anthropic.com."
    )


class OpenAIConnection(_Model):
    api_key_env: EnvName = Field(description="Environment variable holding the OpenAI API key.")
    base_url: BaseUrl | None = Field(
        default=None,
        description="API base URL, e.g. https://eu.api.openai.com/v1 for EU data residency; "
        "default https://api.openai.com/v1. " + _BASE_URL,
    )


class GeminiConnection(_Model):
    api_key_env: EnvName = Field(description="Environment variable holding the Gemini API key (paid tier).")
    base_url: BaseUrl | None = Field(
        default=None, description=_BASE_URL + " Default https://generativelanguage.googleapis.com."
    )


class BedrockConnection(_Model):
    region: Annotated[StrictStr, AfterValidator(_region)] = Field(
        description="AWS region of the Bedrock endpoint; credentials come from the AWS default chain."
    )
    base_url: BaseUrl | None = Field(
        default=None, description=_BASE_URL + " Default https://bedrock-runtime.<region>.amazonaws.com."
    )


class AzureOpenAIConnection(_Model):
    endpoint_env: EnvName = Field(
        description="Environment variable holding the Azure OpenAI endpoint URL (https://<resource>.openai.azure.com)."
    )
    api_key_env: EnvName | None = Field(
        default=None, description="Environment variable holding the API key; omit to use Entra ID."
    )
    entra_scope: BaseUrl | None = Field(
        default=None,
        description="Entra ID token scope when no API key is used; default "
        "https://cognitiveservices.azure.com/.default (some Microsoft pages show https://ai.azure.com/.default).",
    )


class VertexConnection(_Model):
    project_env: EnvName = Field(description="Environment variable holding the Google Cloud project id.")
    location: Annotated[StrictStr, AfterValidator(_location)] = Field(
        description="Vertex AI location, e.g. europe-west4, or global."
    )
    base_url: BaseUrl | None = Field(
        default=None, description=_BASE_URL + " Default https://<location>-aiplatform.googleapis.com."
    )


class ModelCapabilities(_Model):
    tool_calling: StrictBool = Field(description="Whether the server supports tool calling; must be true.")
    context_window_tokens: PositiveInt = Field(description="Context window of the served model, in tokens.")


class OpenAICompatibleConnection(_Model):
    base_url_env: EnvName = Field(
        description="Environment variable holding the server's base URL, e.g. https://vllm.internal.example.com/v1."
    )
    api_key_env: EnvName | None = Field(
        default=None, description="Environment variable holding an optional bearer key."
    )
    capabilities: ModelCapabilities = Field(
        description="What the served model can do; an on-premises server cannot be asked."
    )


class AnthropicModel(_ModelBase):
    adapter: Literal["anthropic"] = Field(description=_ADAPTER)
    connection: AnthropicConnection = Field(description="Connection settings of the anthropic adapter.")


class OpenAIModel(_ModelBase):
    adapter: Literal["openai"] = Field(description=_ADAPTER)
    connection: OpenAIConnection = Field(description="Connection settings of the openai adapter.")


class GeminiModel(_ModelBase):
    adapter: Literal["gemini"] = Field(description=_ADAPTER)
    connection: GeminiConnection = Field(description="Connection settings of the gemini adapter.")


class BedrockModel(_ModelBase):
    adapter: Literal["bedrock"] = Field(description=_ADAPTER)
    connection: BedrockConnection = Field(description="Connection settings of the bedrock adapter.")


class AzureOpenAIModel(_ModelBase):
    adapter: Literal["azure_openai"] = Field(description=_ADAPTER)
    connection: AzureOpenAIConnection = Field(description="Connection settings of the azure_openai adapter.")


class VertexModel(_ModelBase):
    adapter: Literal["vertex"] = Field(description=_ADAPTER)
    connection: VertexConnection = Field(description="Connection settings of the vertex adapter.")


class OpenAICompatibleModel(_ModelBase):
    adapter: Literal["openai_compatible"] = Field(description=_ADAPTER)
    connection: OpenAICompatibleConnection = Field(
        description="Connection settings of the openai_compatible adapter."
    )


type AnyModel = (
    AnthropicModel
    | OpenAIModel
    | GeminiModel
    | BedrockModel
    | AzureOpenAIModel
    | VertexModel
    | OpenAICompatibleModel
)
ModelSettings = Annotated[
    AnthropicModel
    | OpenAIModel
    | GeminiModel
    | BedrockModel
    | AzureOpenAIModel
    | VertexModel
    | OpenAICompatibleModel,
    Field(discriminator="adapter"),
]


def static_endpoint_host(model: AnyModel) -> str | None:
    """The model API host known from the file alone; None when it comes from an environment variable."""
    base_url = getattr(model.connection, "base_url", None)
    if isinstance(base_url, str):
        return urlsplit(base_url).hostname
    match model:
        case AnthropicModel():
            return "api.anthropic.com"
        case OpenAIModel():
            return "api.openai.com"
        case GeminiModel():
            return "generativelanguage.googleapis.com"
        case BedrockModel():
            return f"bedrock-runtime.{model.connection.region}.amazonaws.com"
        case VertexModel():
            location = model.connection.location
            return (
                "aiplatform.googleapis.com"
                if location == "global"
                else f"{location}-aiplatform.googleapis.com"
            )
        case AzureOpenAIModel() | OpenAICompatibleModel():
            return None


def model_environment_names(model: AnyModel) -> list[tuple[str, str, bool, bool]]:
    """(setting, env var name, required, holds the endpoint URL) for every variable the adapter reads."""
    names: list[tuple[str, str, bool, bool]] = []
    connection = model.connection
    for setting in ("api_key_env", "endpoint_env", "project_env", "base_url_env"):
        name = getattr(connection, setting, None)
        if name is None:
            continue
        optional_key = setting == "api_key_env" and isinstance(
            model, AzureOpenAIModel | OpenAICompatibleModel
        )
        names.append(
            (
                f"model.connection.{setting}",
                name,
                not optional_key,
                setting in {"endpoint_env", "base_url_env"},
            )
        )
    return names


def context_window(model: AnyModel) -> int | None:
    """The context window given in the file; None when the adapter's default applies."""
    if isinstance(model, OpenAICompatibleModel):
        return model.connection.capabilities.context_window_tokens
    return model.context_window_tokens


# ── sections ─────────────────────────────────────────────────────────────────


class NetworkSettings(_Model):
    allowed_hosts: tuple[Hostname, ...] = Field(
        description="Hosts the container may call besides GitLab; must include the model endpoint. The "
        "platform's egress rules (NetworkPolicy, proxy, firewall) allow the same list."
    )


class ProjectsSettings(_Model):
    enabled_by_default: StrictBool = Field(
        description="false: projects opt in with `enabled: true`; "
        "true: projects opt out with `enabled: false`."
    )


class JobBudget(_Model):
    max_input_tokens: PositiveInt = Field(description="Input tokens one job may use.")
    max_output_tokens: PositiveInt = Field(description="Output tokens one job may use.")
    timeout_min: PositiveInt = Field(description="Minutes one job may run.")


class DailyBudget(_Model):
    max_input_tokens: PositiveInt = Field(
        description="Input tokens all jobs together may use per day (Tier 2)."
    )
    max_output_tokens: PositiveInt = Field(
        description="Output tokens all jobs together may use per day (Tier 2)."
    )
    resets_at: Annotated[StrictStr, AfterValidator(_resets_at)] = Field(
        description='UTC time the day\'s budget resets and housekeeping runs, e.g. "00:00Z".'
    )


class BudgetSettings(_Model):
    per_review: JobBudget = Field(description="Limits of one review.")
    per_question: JobBudget = Field(description="Limits of one /ai-review ask answer.")
    daily: DailyBudget = Field(description="Limits of one day, Tier 2 only.")


class ConcurrencySettings(_Model):
    max_reviews: PositiveInt = Field(
        description="Reviews running at the same time (Tier 2); more wait in the queue."
    )
    max_questions: PositiveInt = Field(description="Question answers running at the same time (Tier 2).")


class ReviewProcessSettings(_Model):
    max_memory_mb: PositiveInt = Field(description="Memory limit of one review process (Tier 2), in MB.")
    max_workspace_mb: PositiveInt = Field(description="Size limit of one review workspace, in MB.")


class RetentionSettings(_Model):
    review_details_days: PositiveInt = Field(
        description="Days step outputs, findings, conversations and question records are kept (Tier 2)."
    )
    review_records_days: PositiveInt = Field(
        description="Days review rows, attempts and daily usage totals are kept (Tier 2)."
    )
    backups_kept: NonNegativeInt = Field(description="Daily database copies kept on the volume (Tier 2).")


class TriggerSettings(_Model):
    forks: ForkTrigger = Field(description="MRs from forks: on_request, auto or off; always advisory.")


class InvestigationSettings(_Model):
    max_per_review: NonNegativeInt = Field(
        description="Child agents one review may start to answer a question from the code; 0: none."
    )
    parallel: PositiveInt = Field(description="Child agents running at the same time within one review.")
    max_turns: PositiveInt = Field(
        description="Tool rounds of one child agent (and of an /ai-review ask answer) before it must answer."
    )


class VerifySettings(_Model):
    max_items_per_call: PositiveInt = Field(
        description="Findings checked in one verification call; more are grouped by file into several calls."
    )
    max_tokens_per_call: PositiveInt = Field(description="Size of one verification call's findings and code.")


class ScopeSettings(_Model):
    max_expansions: NonNegativeInt = Field(
        description="Times the model may read outside the scope in one review."
    )


GITLAB_NOTE_CHARS = 1_000_000  # the longest note GitLab accepts
NoteChars = Annotated[StrictInt, Field(gt=0, le=GITLAB_NOTE_CHARS)]


class QuestionLimits(_Model):
    max_question_chars: NoteChars = Field(
        description="Longest /ai-review ask question accepted; a longer one gets a reply saying so."
    )
    max_answer_chars: NoteChars = Field(
        description="Longest answer posted; the model is told, and a longer one is cut."
    )
    max_conversation_chars: NoteChars = Field(
        description="The MR's conversation sent with a question; the parts nearest the question are kept."
    )
    max_note_chars: NoteChars = Field(description="One note within that conversation; a longer note is cut.")


class ReviewSettings(_Model):
    severity_threshold: SeverityName = Field(
        description="Findings below this only appear in the summary table; "
        "blocking findings always get a thread."
    )
    max_inline_comments: NonNegativeInt = Field(
        description="Threads per review for non-blocking findings; further ones go to the summary table."
    )
    focus: tuple[Token, ...] = Field(
        description="What the review concentrates on, e.g. security, correctness."
    )
    max_turns: PositiveInt = Field(description="Tool rounds of the review agent before it must submit.")
    max_file_diff_lines: PositiveInt = Field(
        description="A file whose compressed diff is longer is sent as its change-map line only; the model "
        "can fetch its hunks."
    )
    max_review_diff_tokens: DiffTokens = Field(
        description="The review's first message (focus hunks and their context); auto = half the model's "
        "context window. Larger: the riskiest hunks first, the review partial."
    )
    investigations: InvestigationSettings = Field(description="Child agents of the review.")
    verify: VerifySettings = Field(description="How findings are grouped for verification.")
    scope: ScopeSettings = Field(description="Limits of reading outside the MR.")
    questions: QuestionLimits = Field(description="Limits of /ai-review ask questions and answers (Tier 2).")

    @property
    def threshold(self) -> Severity:
        return Severity(self.severity_threshold)


class GateSettings(_Model):
    mode: GateMode = Field(description="blocking: an open finding at or above fail_on fails the pipeline.")
    fail_on: FailOn = Field(description="Lowest severity that blocks the pipeline.")

    @property
    def fail_on_severity(self) -> Severity:
        return Severity(self.fail_on)


# ── secrets (Tier 2, plan step 16 part B) ────────────────────────────────────

SecretProviderName = Literal["environment", "kubernetes", "vault", "aws"]


class KubernetesSecrets(_Model):
    directory: AbsolutePath = Field(
        description="Where the Kubernetes Secret is mounted as a volume: one file per secret name."
    )


class VaultSecrets(_Model):
    address: BaseUrl = Field(description="Vault or OpenBao address, e.g. https://vault.example.com:8200.")
    auth_method: Literal["kubernetes", "jwt"] = Field(
        description="How the service logs in: both send the pod's service-account token and the role."
    )
    auth_mount: StorePath = Field(description="Path the auth method is mounted at, e.g. kubernetes.")
    role: Text = Field(description="The Vault role bound to the service's service account.")
    token_file: AbsolutePath = Field(
        description="The projected service-account token, e.g. /var/run/secrets/vault/token."
    )
    mount: StorePath = Field(description="The KV version 2 secrets engine's mount, e.g. secret.")
    path: StorePath = Field(description="The KV secret holding one field per secret name, e.g. ai-review.")
    namespace: Text | None = Field(default=None, description="Vault Enterprise / OpenBao namespace.")
    ca_file: AbsolutePath | None = Field(
        default=None, description="CA certificate file for the Vault address (PEM)."
    )


class AwsSecrets(_Model):
    region: Annotated[StrictStr, AfterValidator(_region)] = Field(
        description="AWS region of the secret; credentials come from the AWS default chain."
    )
    secret_id: Text = Field(
        description="Name or ARN of the secret; its value is a JSON object with one key per secret name."
    )
    endpoint: BaseUrl | None = Field(
        default=None,
        description="Replaces https://secretsmanager.<region>.amazonaws.com (a VPC endpoint; tests).",
    )

    @property
    def url(self) -> str:
        return self.endpoint or f"https://secretsmanager.{self.region}.amazonaws.com"


class SecretsSettings(_Model):
    provider: SecretProviderName = Field(
        description="Where the service reads its secrets at start (Tier 2): environment variables, "
        "a mounted Kubernetes Secret, Vault/OpenBao, or AWS Secrets Manager."
    )
    kubernetes: KubernetesSecrets | None = Field(
        default=None, description="Settings of the kubernetes provider."
    )
    vault: VaultSecrets | None = Field(default=None, description="Settings of the vault provider.")
    aws: AwsSecrets | None = Field(default=None, description="Settings of the aws provider.")


class DefaultsFile(_Model):
    """defaults.yaml — the installation's settings. Every section is required."""

    version: Literal[1] = Field(description="Format version of the file; 1.")
    model: ModelSettings = Field(
        description="The one adapter and model of the installation. Required: there is no default adapter "
        "or model; every installation chooses its own."
    )
    network: NetworkSettings = Field(description="Outbound network settings.")
    projects: ProjectsSettings = Field(description="Which projects are reviewed.")
    budget: BudgetSettings = Field(description="Token and time budgets.")
    concurrency: ConcurrencySettings = Field(description="How many jobs run at the same time (Tier 2).")
    review_process: ReviewProcessSettings = Field(description="Limits of each review process.")
    retention: RetentionSettings = Field(description="How long the service keeps data (Tier 2).")
    triggers: TriggerSettings = Field(description="Which MRs from forks are reviewed; projects may override.")
    review: ReviewSettings = Field(description="How reviews are done; projects may override.")
    gate: GateSettings = Field(description="When the pipeline is blocked; projects may override.")
    ignore: tuple[PathPattern, ...] = Field(
        description="Path patterns never reviewed; a project's own list replaces this one."
    )
    secrets: SecretsSettings = Field(description="Where the service reads its secrets (Tier 2).")


# ── Tier 3: local reviews (design §9.1) ───────────────────────────────────────


def _root_url(value: str) -> str:
    _base_url(value)
    if urlsplit(value).path not in {"", "/"}:
        raise ValueError("must be GitLab's address without a path, such as https://gitlab.example.com")
    return value


def _ports(value: tuple[int, ...]) -> tuple[int, ...]:
    if not value:
        raise ValueError("must have at least 1 port")
    if any(not 1024 <= port <= 65535 for port in value):
        raise ValueError("must be a port from 1024 to 65535")
    if len(set(value)) != len(value):
        raise ValueError("must not repeat a port")
    return value


RootUrl = Annotated[StrictStr, AfterValidator(_root_url)]
Ports = Annotated[tuple[StrictInt, ...], AfterValidator(_ports)]


class McpSettings(_Model):
    gitlab_client_id: Token = Field(
        description="The client id of the installation's GitLab OAuth application (scope read_user, no "
        "client secret). It is public, and the only tokens the service accepts are those issued to it."
    )
    gitlab_public_url: RootUrl | None = Field(
        default=None,
        description="GitLab's address as the developers reach it, named in the sign-in metadata; default: "
        "GITLAB_URL.",
    )
    min_skill_version: PositiveInt = Field(
        description="An ai-review skill older than this is told to update."
    )
    callback_ports: Ports = Field(
        description="The sign-in's callback port for the agents whose port the installation chooses, then "
        "the spare ports; all are registered in the GitLab OAuth application.",
    )


class LocalReviewsSettings(_Model):
    """Every setting is required: its value is in defaults.yaml, never in the code."""

    min_access_level: Literal[30, 40, 50] = Field(
        description="Who may get a brief and publish: 30 Developer, 40 Maintainer, 50 Owner."
    )
    lease_timeout_seconds: Annotated[StrictInt, Field(ge=5, le=600)] = Field(
        description="A publish that holds an MR longer than this has stopped, and is taken over."
    )
    per_person_per_hour: PositiveInt = Field(description="Requests of one person in one hour.")
    mcp: McpSettings = Field(description="The MCP endpoint and its GitLab sign-in.")


class Tier3ReviewSettings(_Model):
    """Tier 3's ``review``: what the brief carries to the developer's agent (design §4.10); Tier 2's limits of
    the review agent do not apply."""

    severity_threshold: SeverityName = Field(
        description="Findings below this only appear in the summary table; the others get a thread."
    )
    focus: tuple[Token, ...] = Field(
        description="What the review concentrates on, e.g. security, correctness."
    )


class LocalDefaultsFile(_Model):
    """defaults.yaml of a Tier 3 installation: no model; the developers' own agents review (design §2.1). It
    holds only what Tier 3 reads (defect 2026-12-25: it carried Tier 2's review limits and retention)."""

    version: Literal[1] = Field(description="Format version of the file; 1.")
    local_reviews: LocalReviewsSettings = Field(description="Tier 3: reviews by the developers' own agents.")
    network: NetworkSettings = Field(description="Outbound network settings.")
    projects: ProjectsSettings = Field(description="Which projects are reviewed.")
    review: Tier3ReviewSettings = Field(description="The review's defaults; projects may override.")
    ignore: tuple[PathPattern, ...] = Field(
        description="Path patterns never reviewed; a project's own list replaces this one."
    )
    secrets: SecretsSettings = Field(description="Where the service reads its secrets.")


type Installation = DefaultsFile | LocalDefaultsFile

# Tier 3 has no gate: a team that wants merges blocked turns on GitLab's "All threads must be resolved"
# (design §3.5, user decision 2026-12-21)
TIER2_ONLY_SECTIONS = ("budget", "concurrency", "review_process", "triggers", "gate", "retention")
NOT_TIER3 = "does not apply to a Tier 3 installation (local_reviews)"
BOTH_TIERS = (
    "must not be set together with local_reviews: an installation is either Tier 1 or 2 (model) or Tier 3 "
    "(local_reviews)"
)
CLIENT_ID_PATH = ("local_reviews", "mcp", "gitlab_client_id")  # public: never taken for a secret


# ── project file ─────────────────────────────────────────────────────────────

OPERATOR_ONLY_SECTIONS = frozenset(
    {"model", "network", "projects", "budget", "concurrency", "review_process", "retention", "secrets"}
)


class TriggerOverrides(_Model):
    forks: ForkTrigger | None = Field(
        default=None, description=TriggerSettings.model_fields["forks"].description
    )


class InvestigationOverrides(_Model):
    max_per_review: NonNegativeInt | None = Field(
        default=None, description=InvestigationSettings.model_fields["max_per_review"].description
    )
    parallel: PositiveInt | None = Field(
        default=None, description=InvestigationSettings.model_fields["parallel"].description
    )
    max_turns: PositiveInt | None = Field(
        default=None, description=InvestigationSettings.model_fields["max_turns"].description
    )


class VerifyOverrides(_Model):
    max_items_per_call: PositiveInt | None = Field(
        default=None, description=VerifySettings.model_fields["max_items_per_call"].description
    )
    max_tokens_per_call: PositiveInt | None = Field(
        default=None, description=VerifySettings.model_fields["max_tokens_per_call"].description
    )


class ScopeOverrides(_Model):
    max_expansions: NonNegativeInt | None = Field(
        default=None, description=ScopeSettings.model_fields["max_expansions"].description
    )


class QuestionLimitsOverrides(_Model):
    max_question_chars: NoteChars | None = Field(
        default=None, description=QuestionLimits.model_fields["max_question_chars"].description
    )
    max_answer_chars: NoteChars | None = Field(
        default=None, description=QuestionLimits.model_fields["max_answer_chars"].description
    )
    max_conversation_chars: NoteChars | None = Field(
        default=None, description=QuestionLimits.model_fields["max_conversation_chars"].description
    )
    max_note_chars: NoteChars | None = Field(
        default=None, description=QuestionLimits.model_fields["max_note_chars"].description
    )


class ReviewOverrides(_Model):
    severity_threshold: SeverityName | None = Field(
        default=None, description=ReviewSettings.model_fields["severity_threshold"].description
    )
    max_inline_comments: NonNegativeInt | None = Field(
        default=None, description=ReviewSettings.model_fields["max_inline_comments"].description
    )
    focus: tuple[Token, ...] | None = Field(
        default=None, description=ReviewSettings.model_fields["focus"].description
    )
    max_turns: PositiveInt | None = Field(
        default=None, description=ReviewSettings.model_fields["max_turns"].description
    )
    max_file_diff_lines: PositiveInt | None = Field(
        default=None, description=ReviewSettings.model_fields["max_file_diff_lines"].description
    )
    max_review_diff_tokens: DiffTokens | None = Field(
        default=None, description=ReviewSettings.model_fields["max_review_diff_tokens"].description
    )
    investigations: InvestigationOverrides | None = Field(
        default=None, description=ReviewSettings.model_fields["investigations"].description
    )
    verify: VerifyOverrides | None = Field(
        default=None, description=ReviewSettings.model_fields["verify"].description
    )
    scope: ScopeOverrides | None = Field(
        default=None, description=ReviewSettings.model_fields["scope"].description
    )
    questions: QuestionLimitsOverrides | None = Field(
        default=None, description=ReviewSettings.model_fields["questions"].description
    )


class GateOverrides(_Model):
    mode: GateMode | None = Field(default=None, description=GateSettings.model_fields["mode"].description)
    fail_on: FailOn | None = Field(default=None, description=GateSettings.model_fields["fail_on"].description)


class Component(_Model):
    name: Token = Field(description="Component name, unique in the file.")
    paths: tuple[PathPattern, ...] = Field(
        description="Path patterns of the component's files; at least one."
    )
    depends_on: tuple[Token, ...] = Field(
        default=(), description="Components this one uses; a change there pulls this one into the scope."
    )


class LocalReviewOverrides(_Model):
    publish: StrictBool | None = Field(
        default=None,
        description="Tier 3: false keeps every review a local file; nothing is posted. Read by the "
        "developer's agent from its checkout, never by the service (design §1.2).",
    )


class ProjectFile(_Model):
    """ai-review-rules.yaml — a project's settings, read from the MR's target branch; all optional."""

    version: Literal[1] = Field(description="Format version of the file; 1.")
    enabled: StrictBool | None = Field(
        default=None,
        description="Kill switch; when absent, projects.enabled_by_default of the installation applies.",
    )
    external_processing: ExternalProcessing | None = Field(
        default=None,
        description="forbidden: the code may not leave the company — the project is never reviewed.",
    )
    triggers: TriggerOverrides | None = Field(
        default=None, description="Overrides of the installation's triggers."
    )
    review: ReviewOverrides | None = Field(
        default=None, description="Overrides of the installation's review settings."
    )
    gate: GateOverrides | None = Field(
        default=None, description="Overrides of the installation's gate settings."
    )
    components: tuple[Component, ...] | None = Field(
        default=None,
        description="Which parts of a monorepo exist and depend on each other; triage uses it to find what "
        "an MR affects. Recommended for monorepos.",
    )
    instructions: Annotated[StrictStr, AfterValidator(_instructions)] | None = Field(
        default=None, description="Plain-language team rules given to the reviewer."
    )
    ignore: tuple[PathPattern, ...] | None = Field(
        default=None, description="Path patterns never reviewed; replaces the installation's list."
    )
    local_reviews: LocalReviewOverrides | None = Field(
        default=None, description="Tier 3: whether reviews are published."
    )


# ── secret-looking values ────────────────────────────────────────────────────

_SECRET_PATTERNS = [
    re.compile(r"sk-[A-Za-z0-9_-]{20,}"),  # OpenAI, Anthropic (sk-ant-…)
    re.compile(r"AKIA[0-9A-Z]{16}"),  # AWS access key id
    re.compile(r"AIza[0-9A-Za-z_-]{35}"),  # Google API key
    re.compile(r"gl[a-z]{2,4}-[0-9A-Za-z_-]{20,}"),  # GitLab tokens (glpat-, glrt-, …)
    re.compile(r"gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{30,}"),
    re.compile(r"xox[abposr]-[A-Za-z0-9-]{10,}"),  # Slack
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
]
_TOKEN_LIKE = re.compile(r"[A-Za-z0-9+=_-]{32,}")


def _looks_like_secret(value: str) -> bool:
    if any(pattern.search(value) for pattern in _SECRET_PATTERNS):
        return True
    # One long token of letters and digits, without dots, slashes or spaces: not a host, path or name.
    return (
        bool(_TOKEN_LIKE.fullmatch(value))
        and any(c.isdigit() for c in value)
        and any(c.isalpha() for c in value)
    )


def _strings(data: Any, path: FieldPath = ()) -> Iterator[tuple[FieldPath, str]]:
    if isinstance(data, dict):
        for key, value in data.items():
            yield from _strings(value, (*path, str(key)))
    elif isinstance(data, list):
        for index, value in enumerate(data):
            yield from _strings(value, (*path, index))
    elif isinstance(data, str):
        yield path, data


def secret_errors(doc: LoadedYaml) -> list[ConfigError]:
    """Values that look like secrets. Names of env vars (``*_env``) are checked by their own rule."""
    errors = []
    for path, value in _strings(doc.data):
        last = next((part for part in reversed(path) if isinstance(part, str)), "")
        if last.endswith("_env") or tuple(path) == CLIENT_ID_PATH:
            continue
        if _looks_like_secret(value):
            errors.append(
                ConfigError(
                    source=doc.source,
                    field=format_field(path),
                    line=doc.line_of(path),
                    message="looks like a secret value; secrets belong in environment variables "
                    "— name the variable in a *_env setting instead",
                )
            )
    return errors


# ── converting pydantic errors ───────────────────────────────────────────────

_BETTER = {
    "missing": "is required",
    "extra_forbidden": "is not a known setting",
    "string_type": "must be text",
    "bool_type": "must be true or false",
    "int_type": "must be a whole number",
    "tuple_type": "must be a list",
    "model_type": "must be a section of settings (key: value)",
    "model_attributes_type": "must be a section of settings (key: value)",
    "dict_type": "must be a section of settings (key: value)",
}


REPLACED_SETTINGS = {
    ("local_reviews", "forks"): "is not a setting: Tier 3 never reviews fork MRs",
    ("review", "batching"): "was replaced by review.max_turns, review.max_review_diff_tokens and "
    "review.investigations when the review engine was redesigned: an MR is reviewed as a "
    "whole, never in batches",
}


MODEL_REQUIRED = (
    "is required: no model is chosen by default. Add a model section with the adapter ("
    + ", ".join(ADAPTERS)
    + "), its models and its connection, and the model endpoint's host in network.allowed_hosts"
)


def _message(error: Any, project_file: bool, path: FieldPath) -> str:
    kind = error["type"]
    if kind == "missing" and tuple(path) == ("model",) and not project_file:
        return MODEL_REQUIRED
    if kind == "extra_forbidden" and tuple(path) in REPLACED_SETTINGS:
        return REPLACED_SETTINGS[tuple(path)]  # type: ignore[index]
    if kind == "extra_forbidden" and project_file and len(path) == 1 and path[0] in OPERATOR_ONLY_SECTIONS:
        return "may only be set in defaults.yaml by the operators, not in a project file"
    if kind in _BETTER:
        return _BETTER[kind]
    if kind == "union_tag_invalid":
        return "must be one of: " + ", ".join(ADAPTERS)
    message = str(error["msg"])
    message = message.removeprefix("Value error, ")
    for old, new in [
        ("Input should be", "must be"),
        ("Tuple should have", "must have"),
        ("String should", "must"),
    ]:
        message = message.replace(old, new)
    return message


def convert_errors(error: ValidationError, doc: LoadedYaml, *, project_file: bool) -> list[ConfigError]:
    """Pydantic's errors as ConfigErrors with file, line and field; the input value is never included."""
    result: list[ConfigError] = []
    for item in error.errors(include_url=False, include_input=False, include_context=True):
        loc = list(item["loc"])
        if len(loc) > 1 and loc[0] == "model" and loc[1] in ADAPTERS:
            del loc[1]  # the discriminated union adds the adapter name to the path
        if item["type"] in {"union_tag_invalid", "union_tag_not_found"}:
            loc.append("adapter")
        path: FieldPath = tuple(part for part in loc if isinstance(part, str | int))
        message = (
            "is required" if item["type"] == "union_tag_not_found" else _message(item, project_file, path)
        )
        converted = ConfigError(
            source=doc.source, field=format_field(path), line=doc.line_of(path), message=message
        )
        if converted not in result:
            result.append(converted)
    return result


# ── checks across fields ─────────────────────────────────────────────────────


def _error(doc: LoadedYaml, path: FieldPath, message: str) -> ConfigError:
    return ConfigError(source=doc.source, field=format_field(path), line=doc.line_of(path), message=message)


def diff_token_errors(review: ReviewSettings, model: AnyModel, doc: LoadedYaml) -> list[ConfigError]:
    """A fixed max_review_diff_tokens may not exceed half the context window, when it is known (§4.3)."""
    window = context_window(model)
    tokens = review.max_review_diff_tokens
    if window is not None and isinstance(tokens, int) and tokens > window // 2:
        return [
            _error(
                doc,
                ("review", "max_review_diff_tokens"),
                f"must not exceed half the model's context window ({window // 2} tokens)",
            )
        ]
    return []


def _secrets_errors(defaults: Installation, doc: LoadedYaml) -> list[ConfigError]:
    """The chosen provider has its section, the others have none, and its host is an allowed host."""
    secrets = defaults.secrets
    errors: list[ConfigError] = []
    for name in ("kubernetes", "vault", "aws"):
        section = getattr(secrets, name)
        if name == secrets.provider and section is None:
            errors.append(_error(doc, ("secrets", name), f"is required when secrets.provider is {name}"))
        elif name != secrets.provider and section is not None:
            errors.append(
                _error(doc, ("secrets", name), f"must not be set: secrets.provider is {secrets.provider}")
            )
    hosts: list[str | None] = []
    if secrets.provider == "vault" and secrets.vault is not None:
        hosts.append(urlsplit(secrets.vault.address).hostname)
    if secrets.provider == "aws" and secrets.aws is not None:
        hosts.append(urlsplit(secrets.aws.url).hostname)
    for host in hosts:
        if host is not None and host not in defaults.network.allowed_hosts:
            errors.append(
                _error(doc, ("network", "allowed_hosts"), f"must contain {host}, the secret provider's host")
            )
    return errors


def _defaults_cross_errors(defaults: DefaultsFile, doc: LoadedYaml) -> list[ConfigError]:
    errors: list[ConfigError] = []
    host = static_endpoint_host(defaults.model)
    if host is not None and host not in defaults.network.allowed_hosts:
        errors.append(
            _error(
                doc, ("network", "allowed_hosts"), f"must contain {host}, the endpoint of the model adapter"
            )
        )
    if isinstance(defaults.model, OpenAICompatibleModel) and defaults.model.context_window_tokens is not None:
        errors.append(
            _error(
                doc,
                ("model", "context_window_tokens"),
                "is set in model.connection.capabilities for the openai_compatible adapter",
            )
        )
    capabilities = getattr(defaults.model.connection, "capabilities", None)
    if isinstance(capabilities, ModelCapabilities) and not capabilities.tool_calling:
        errors.append(
            _error(
                doc,
                ("model", "connection", "capabilities", "tool_calling"),
                "must be true: the reviewer needs a model server with tool calling",
            )
        )
    errors.extend(_common_cross_errors(defaults, doc))
    for job in ("per_review", "per_question"):
        for limit in ("max_input_tokens", "max_output_tokens"):
            if getattr(getattr(defaults.budget, job), limit) > getattr(defaults.budget.daily, limit):
                errors.append(_error(doc, ("budget", job, limit), f"must not exceed budget.daily.{limit}"))
    errors.extend(diff_token_errors(defaults.review, defaults.model, doc))
    return errors


def _common_cross_errors(installation: Installation, doc: LoadedYaml) -> list[ConfigError]:
    """What every installation checks: the secret provider, and (Tiers 1 and 2, which keep review records)
    that records outlive their details."""
    errors = _secrets_errors(installation, doc)
    if (
        isinstance(installation, DefaultsFile)
        and installation.retention.review_records_days < installation.retention.review_details_days
    ):
        errors.append(
            _error(
                doc,
                ("retention", "review_records_days"),
                "must be at least retention.review_details_days (records outlive their details)",
            )
        )
    return errors


def _project_cross_errors(project: ProjectFile, doc: LoadedYaml) -> list[ConfigError]:
    errors: list[ConfigError] = []
    components = project.components or ()
    names = [c.name for c in components]
    for index, component in enumerate(components):
        if not component.paths:
            # checked here, not with min_length: an invalid item would also report "0 items after validation"
            errors.append(_error(doc, ("components", index, "paths"), "must have at least 1 path pattern"))
        if names.index(component.name) != index:
            errors.append(_error(doc, ("components", index, "name"), "is used by more than one component"))
        for dep_index, dependency in enumerate(component.depends_on):
            path: FieldPath = ("components", index, "depends_on", dep_index)
            if dependency == component.name:
                errors.append(_error(doc, path, "names the component itself"))
            elif dependency not in names:
                errors.append(_error(doc, path, "is not the name of a component in this file"))
    return errors


# ── entry points ─────────────────────────────────────────────────────────────


def validate_defaults(doc: LoadedYaml) -> DefaultsFile:
    """Validate a defaults.yaml. Raises ConfigInvalid listing every problem."""
    errors = secret_errors(doc)
    try:
        defaults = DefaultsFile.model_validate(doc.data)
    except ValidationError as error:
        raise ConfigInvalid(errors + convert_errors(error, doc, project_file=False)) from None
    errors += _defaults_cross_errors(defaults, doc)
    if errors:
        raise ConfigInvalid(errors)
    return defaults


def validate_project(doc: LoadedYaml) -> ProjectFile:
    """Validate an ai-review-rules.yaml. Raises ConfigInvalid listing every problem."""
    errors = secret_errors(doc)
    try:
        project = ProjectFile.model_validate(doc.data)
    except ValidationError as error:
        raise ConfigInvalid(errors + convert_errors(error, doc, project_file=True)) from None
    errors += _project_cross_errors(project, doc)
    if errors:
        raise ConfigInvalid(errors)
    return project


def validate_installation(doc: LoadedYaml) -> Installation:
    """Validate an installation's defaults.yaml: Tier 3 when it has ``local_reviews``, else Tier 1 or 2.
    Raises ConfigInvalid listing every problem."""
    if not isinstance(doc.data, dict) or "local_reviews" not in doc.data:
        try:
            return validate_defaults(doc)
        except ConfigInvalid as invalid:
            neither = MODEL_REQUIRED + "; or, for Tier 3, a local_reviews section instead"
            raise ConfigInvalid(
                [
                    dataclasses.replace(e, message=neither)
                    if (e.field, e.message) == ("model", MODEL_REQUIRED)
                    else e
                    for e in invalid.errors
                ]
            ) from None
    errors = secret_errors(doc)
    try:
        local = LocalDefaultsFile.model_validate(doc.data)
    except ValidationError as error:
        converted = convert_errors(error, doc, project_file=False)
        raise ConfigInvalid(errors + [_tier3_message(e) for e in converted]) from None
    errors += _common_cross_errors(local, doc)
    if errors:
        raise ConfigInvalid(errors)
    return local


def _tier3_message(error: ConfigError) -> ConfigError:
    """A Tier 1 or 2 section in a Tier 3 file says so, instead of "is not a known setting"."""
    if error.message != _BETTER["extra_forbidden"]:
        return error
    if error.field == "model":
        return dataclasses.replace(error, message=BOTH_TIERS)
    if error.field in TIER2_ONLY_SECTIONS:
        return dataclasses.replace(error, message=NOT_TIER3)
    section, _, key = error.field.partition(".")
    if section == "review" and key in ReviewSettings.model_fields and "." not in key:
        return dataclasses.replace(error, message=NOT_TIER3)  # one of Tier 2's review limits
    return error
