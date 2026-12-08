"""Catalogue of messages shown in merge requests (design §6) — every text a user sees, with an id.

Messages are built only from what our own code knows: the failure kind, the step, the batch, the provider's
adapter name, and a short ``detail`` written by our code. Even that detail is cut short and scrubbed of
anything that looks like a token, so no message can carry a secret, a prompt, code or a stack trace (design
§6.1). ``failure_of`` turns an exception from the ports into the failure kind of the catalogue.
"""

import re
from dataclasses import dataclass

from ai_review.application.agent_loop import AgentLoopError
from ai_review.application.gate import GateVerdict
from ai_review.application.steps.model import PartialReview
from ai_review.domain.failures import BatchRef, Failure, FailureKind, ReviewStep
from ai_review.domain.review_state import GateOutcome
from ai_review.domain.verdict import Verdict
from ai_review.ports.config import GateConfig
from ai_review.ports.gitlab import GitLabError, GitLabErrorKind
from ai_review.ports.llm import LlmError, LlmErrorKind
from ai_review.ports.workspace import WorkspaceError, WorkspaceErrorKind

DETAIL_CHARS = 200
_TOKEN_LIKE = re.compile(
    r"(glpat-|gldt-|glcbt-|sk-|sk_|xox[bp]-|AKIA|ASIA|AIza|ghp_|eyJ)[A-Za-z0-9_\-.=]*|Bearer\s+\S+|\b[A-Za-z0-9+/_\-]{32,}\b"
)

STEP_NAMES = {
    ReviewStep.PREPARE: "prepare",
    ReviewStep.SCOPE: "scope",
    ReviewStep.PLAN: "plan",
    ReviewStep.BATCH_REVIEW: "batch review",
    ReviewStep.CROSS_COMPONENT: "cross-component",
    ReviewStep.VERIFY: "verify",
    ReviewStep.SUMMARISE: "summarise",
    ReviewStep.PUBLISH: "publish",
    ReviewStep.FILTER: "filter and compress",
    ReviewStep.TRIAGE: "triage",
    ReviewStep.CONTEXT: "gather context",
    ReviewStep.REVIEW: "review",
    ReviewStep.INVESTIGATE: "investigation",
}

# id → text; {placeholders} are filled from the failure, never from raw error text.
CATALOGUE: dict[str, str] = {
    "failure.service_unreachable": (
        "AI review service is unreachable ({detail}). Your pipeline is not blocked by this."
    ),
    "failure.provider_unavailable": (
        "⚠️ AI review could not finish: the model provider ({provider}) was unavailable during step "
        "'{step}'{batch}."
    ),
    "failure.rate_limited": (
        "⚠️ AI review could not finish: the model provider ({provider}) kept rate-limiting it during step "
        "'{step}'{batch}. Retry later."
    ),
    "failure.quota_exhausted": (
        "⚠️ AI review not finished: the account's quota with {provider} is used up. Ask the team that "
        "operates AI review to raise it."
    ),
    "failure.misconfigured": "⚠️ AI review is misconfigured: {provider} rejected the credentials.",
    "failure.review_limit": "◐ Partial review: the {limit} was reached.{not_reviewed}{unverified}",
    "failure.review_too_large": (
        "◐ Partial review: the merge request is too large to read whole.{not_reviewed}{unverified}"
    ),
    "failure.review_limit_unknown": (
        "◐ Partial review: the review reached its token or time limit before it finished."
    ),
    "failure.daily_budget": (
        "⏸ AI review not started: today's token budget is used up. It resets at {detail}."
    ),
    "failure.internal": (
        "⚠️ AI review failed with an internal error in step '{step}' (reference {reference}). Retrying may "
        "help; if it fails again, report the reference."
    ),
    "failure.invalid_model_output": (
        "⚠️ AI review failed in step '{step}'{batch}: the model's answer did not have the required format "
        "(reference {reference})."
    ),
    "failure.invalid_project_file": "⚠️ AI review not run: {detail}.",
    "failure.analyser_reports_unavailable": (
        "⚠️ AI review not run: {detail}. The code is not sent to the model unscanned; rerun the pipeline "
        "so secret detection runs again."
    ),
    "failure.gitlab_unavailable": (
        "⚠️ AI review could not finish: GitLab did not answer during step '{step}'. Your pipeline is not "
        "blocked by this."
    ),
    "failure.process_crashed": (
        "⚠️ AI review stopped in step '{step}'{batch}: its process crashed. Other reviews are not affected."
    ),
    "failure.memory_limit": (
        "⚠️ AI review stopped in step '{step}'{batch}: it exceeded its memory limit. Other reviews are not "
        "affected."
    ),
    "failure.workspace_limit": (
        "⚠️ AI review stopped in step '{step}'{batch}: the repository is larger than its workspace limit. "
        "Other reviews are not affected."
    ),
    "failure.still_running": (
        "AI review is still running ({detail}). The result will appear in this MR; press Retry on this job "
        "to apply its verdict."
    ),
    "job.time_limit": (
        "⚠️ AI review stopped 2 minutes before the CI job's time limit (reference {reference}). Your "
        "pipeline is not blocked by this; rerun the job, or raise the component's timeout input."
    ),
    "gate.forbidden": "AI review is not allowed for this project.",
    "gate.disabled": "AI review is not enabled for this project.",
    "gate.pipeline_off": (
        "AI review does not run in pipelines of this project (triggers.pipeline: off); run the manual job "
        "to ask for a review."
    ),
    "gate.superseded": "This pipeline is not for the MR's latest commit; the newer pipeline decides.",
    "gate.skipped": "AI review skipped: this MR has the label ai-review::skip.",
    "gate.fork_on_request": (
        "MRs from forks are reviewed on request: a member of this project with Developer access comments "
        "/ai-review."
    ),
    "gate.fork_off": "MRs from forks are not reviewed in this project.",
    "gate.draft": (
        "This MR is a draft: the AI review runs when it is ready. Mark it ready, then rerun the pipeline."
    ),
    "gate.reused": "This commit was already checked by AI review: {outcome}.",
    "gate.not_needed": "AI review already passed for this MR; later commits are reviewed on request.",
    "verdict.blocked": (
        "❌ {count} blocking issue{plural} — pipeline failed (gate.mode: blocking, gate.fail_on: {fail_on})"
    ),
    "verdict.commented": "💬 Findings posted; none blocks the pipeline{advisory}.",
    "verdict.passed": "✅ No findings at or above {threshold}.",
    "verdict.advisory": "💬 Advisory review: it never blocks the pipeline and does not change the gate.",
    "command.refused": (
        "Only members of this project with the Developer role or higher can use the `ai-review` commands."
    ),
    "command.help": (
        "Unknown `ai-review` command. Comment one of: `/ai-review` (review the commits since the last "
        "review), `/ai-review full` (review the whole MR), `/ai-review retry` (continue the last failed or "
        "partial review), `/ai-review ask <question>`."
    ),
    "command.nothing_to_retry": "Nothing to retry: the last AI review of this MR did not fail.",
    "command.already_running": "An AI review of this MR is already running; its result will appear here.",
    "command.stale": "This MR changed while the request was made; comment again to review the new commits.",
    "question.empty": (
        "Ask a question after `/ai-review ask`, for example: `/ai-review ask is this migration reversible?`"
    ),
    "question.too_long": "This question is too long for the AI ({length} characters; at most {limit}).",
    "question.footer": "<sub>🤖 AI answer ({model}) — it can be wrong; check before you rely on it.</sub>",
    "question.failed": "⚠️ The AI could not answer this question: {reason}. Reference: `{reference}`.",
}  # fmt: skip

RETRY_T2 = (
    "Tier 2: comment `/ai-review retry` or press Retry on the job — the review resumes after its last "
    "saved step."
)
RETRY_T1 = "Tier 1: press Retry on the job, or run the manual job."

# id → (what it means, what to do): the README's message table is generated from this (design §11).
MESSAGE_HELP: dict[str, tuple[str, str]] = {
    "failure.service_unreachable": (
        "Tier 2: the CI job could not reach the Review Service. Nothing was reviewed; the gate did not "
        "change.",
        "Press Retry on the job once the service is back. Operators: check the service's /readyz.",
    ),
    "failure.provider_unavailable": (
        "The model provider kept failing (4 attempts) during the named step. The gate did not change.",
        f"{RETRY_T2} {RETRY_T1}",
    ),
    "failure.rate_limited": (
        "The provider rate-limited the review for longer than it waits.",
        f"Retry later. {RETRY_T2} If it repeats, operators lower concurrency.max_reviews or "
        "review.investigations.parallel.",
    ),
    "failure.quota_exhausted": (
        "The account's quota or spend limit with the provider is used up.",
        "Operators raise the quota at the provider; then retry.",
    ),
    "failure.misconfigured": (
        "The provider rejected the credentials, or the model is not enabled for the account; also when "
        "GitLab "
        "rejects the bot's token.",
        "Operators fix the key, the role or the model access; then retry.",
    ),
    "failure.review_limit": (
        "Partial review: the per-review token or time limit was reached. Findings confirmed so far are "
        "published; the message names what was not read closely or not verified.",
        "Tier 2: `/ai-review retry` reviews again, reusing the saved steps. Tier 1: run the manual job. "
        "Operators can raise budget.per_review.",
    ),
    "failure.review_too_large": (
        "Partial review: the MR is too large to read whole within the model's context; the riskiest parts "
        "were "
        "reviewed.",
        "Split the MR, or ask the operators about review.max_review_diff_tokens and the model's context "
        "window.",
    ),
    "failure.review_limit_unknown": (
        "Partial review: a limit was reached before the review finished.",
        "As for a partial review: retry, or ask the operators to raise budget.per_review.",
    ),
    "failure.daily_budget": (
        "Tier 2: the installation's daily token budget is used up; the review did not start.",
        "Comment `/ai-review` or run the manual job after the reset time, or ask the operators to raise "
        "budget.daily.",
    ),
    "failure.internal": (
        "A bug in the reviewer. The reference finds the full error in the service's or the job's log.",
        "Retry. If it fails again, give the reference to the operators.",
    ),
    "failure.invalid_model_output": (
        "The model's answer did not have the required format even after corrections, or the model refused or "
        "never submitted its result.",
        "Retry — answers vary between runs. If it repeats, the operators check the model choice.",
    ),
    "failure.invalid_project_file": (
        "The project's ai-review-rules.yaml on the target branch does not validate; the message names the "
        "line "
        "and the setting. The pipeline passes with a warning.",
        "Fix the file on the target branch (check it with `ai-review config validate`), then rerun the "
        "pipeline.",
    ),
    "failure.analyser_reports_unavailable": (
        "The pipeline's secret-detection report cannot be read (expired, too large or not JSON), so the code "
        "is not sent to the model.",
        "Rerun the pipeline, so secret detection runs again.",
    ),
    "failure.gitlab_unavailable": (
        "GitLab did not answer while the reviewer cloned the code or published the review.",
        "Retry the job. Tier 2 resumes at the publish step; threads are never posted twice.",
    ),
    "failure.process_crashed": (
        "Tier 2: the review's own process stopped unexpectedly; other reviews go on.",
        "`/ai-review retry` resumes after the last saved step. If it repeats, tell the operators.",
    ),
    "failure.memory_limit": (
        "Tier 2: the review's process needed more memory than review_process.max_memory_mb.",
        "`/ai-review retry`. If it repeats, the operators raise review_process.max_memory_mb and the "
        "container's memory.",
    ),
    "failure.workspace_limit": (
        "The repository's checkout is larger than review_process.max_workspace_mb.",
        "The operators raise review_process.max_workspace_mb and the /work volume; then rerun.",
    ),
    "failure.still_running": (
        "Tier 2: the job's time ran out before the review finished; the review goes on in the service.",
        "When the summary note shows the result, press Retry on the job: it applies the verdict without a "
        "new "
        "review.",
    ),
    "job.time_limit": (
        "Tier 1: the job stopped itself 2 minutes before its CI time limit, so a timeout cannot fail the "
        "pipeline.",
        "Rerun the job, or raise the component's timeout input together with budget.per_review.timeout_min.",
    ),
    "gate.forbidden": (
        "The project's file says external_processing: forbidden — its code is never sent to a model.",
        "Nothing. To allow reviews, change the setting on the target branch.",
    ),
    "gate.disabled": (
        "The project is not enabled: `enabled: false`, or no setting while the installation's "
        "projects.enabled_by_default is false.",
        "To turn reviews on, add `enabled: true` to ai-review-rules.yaml on the target branch.",
    ),
    "gate.pipeline_off": (
        "triggers.pipeline is off: pipelines never review or block.",
        'Run the manual job "ai-review: review now", or comment `/ai-review` (Tier 2).',
    ),
    "gate.superseded": (
        "A newer commit was pushed; that commit's pipeline decides the gate.",
        "Nothing.",
    ),
    "gate.skipped": (
        "The MR has the label ai-review::skip: the gate passes without a review, and the gate state does not "
        "change.",
        "Remove the label; the next pipeline reviews the MR as before.",
    ),
    "gate.fork_on_request": (
        "An MR from a fork, with triggers.forks: on_request. Fork reviews never block.",
        "A member of the project with Developer access comments `/ai-review` (Tier 2).",
    ),
    "gate.fork_off": (
        "An MR from a fork, with triggers.forks: off.",
        "Nothing; for forks the maintainers' review is the gate.",
    ),
    "gate.draft": (
        "Draft MRs are not reviewed (triggers.review_drafts: false). The job fails because marking an MR "
        "ready "
        "does not start a pipeline.",
        "Mark the MR ready, then rerun the pipeline.",
    ),
    "gate.reused": (
        "The same commit was already checked (Retry, or a rerun without new commits): its outcome counts "
        "again, without a review.",
        "Push a fix, or resolve the blocking threads you accept and rerun the pipeline.",
    ),
    "gate.not_needed": (
        "The gate is clear; with triggers.pipeline: until_clear, later commits are not reviewed "
        "automatically.",
        "For a review of the new commits run the manual job, or comment `/ai-review` (Tier 2); neither "
        "blocks.",
    ),
    "verdict.blocked": (
        "Blocking findings are open: findings at or above gate.fail_on whose threads are unresolved. The "
        "pipeline fails.",
        "Fix them and push — the next pipeline re-reviews — or resolve the threads you accept and rerun the "
        "pipeline.",
    ),
    "verdict.commented": (
        "Findings were posted; none blocks the pipeline.",
        "Read the threads and resolve them, as with a human reviewer.",
    ),
    "verdict.passed": ("No finding at or above the threshold.", "Nothing."),
    "verdict.advisory": (
        "An advisory review (gate.mode: advisory, an MR from a fork, or an on-demand review): it never "
        "blocks "
        "and does not change the gate.",
        "Read the threads.",
    ),
    "command.refused": (
        "Only members with the Developer role or higher may use the `/ai-review` commands.",
        "Ask a project member to comment.",
    ),
    "command.help": (
        "The comment starts with /ai-review but is not a known command.",
        "Use one of the commands the message lists.",
    ),
    "command.nothing_to_retry": (
        "`/ai-review retry` continues a failed or partial review; the last review did neither.",
        "Comment `/ai-review` to review the new commits instead.",
    ),
    "command.already_running": (
        "A review of this MR is running; a second one is not started.",
        "Wait for its result in the MR.",
    ),
    "command.stale": (
        "New commits arrived while the request was being made.",
        "Comment again to review the new commits.",
    ),
    "question.empty": ("`/ai-review ask` without a question.", "Write the question after `/ai-review ask`."),
    "question.too_long": (
        "The question is longer than review.questions.max_question_chars.",
        "Ask a shorter question.",
    ),
    "question.footer": (
        "Under every answer: answers come from the model and can be wrong.",
        "Check the answer before you rely on it.",
    ),
    "question.failed": (
        "The question could not be answered; the reason says why (a limit, the provider, the secret report).",
        "Ask again later; give the reference to the operators if it repeats.",
    ),
}


@dataclass(frozen=True)
class Message:
    id: str
    text: str


def safe_detail(detail: str | None) -> str:
    """A detail our code wrote, one line, short, without anything token-like."""
    if not detail:
        return "no details"
    text = _TOKEN_LIKE.sub("[hidden]", " ".join(detail.split()))
    return text if len(text) <= DETAIL_CHARS else text[: DETAIL_CHARS - 1] + "…"


def _batch(batch: BatchRef | None) -> str:
    return f" (batch {batch.number} of {batch.total})" if batch is not None else ""


def _render(message_id: str, **values: object) -> Message:
    return Message(message_id, CATALOGUE[message_id].format(**values))


def failure_message(failure: Failure, *, reference: str = "unknown") -> Message:
    """The message for a failure; a partial review is better told by ``partial_message``, which knows what is
    missing."""
    message_id = f"failure.{failure.kind.value}"
    if failure.kind is FailureKind.REVIEW_LIMIT:
        message_id = "failure.review_limit_unknown"
    return _render(
        message_id,
        step=STEP_NAMES[failure.step] if failure.step is not None else "start",
        batch=_batch(failure.batch),
        provider=safe_detail(failure.provider) if failure.provider else "the model provider",
        detail=safe_detail(failure.detail),
        reference=safe_detail(reference),
    )


def _limit_text(
    partial: PartialReview, max_input_tokens: int, max_output_tokens: int, timeout_min: int
) -> str:
    if partial.limit == "time":
        return f"{timeout_min}-minute time limit"
    tokens = max_input_tokens if partial.limit == "input_tokens" else max_output_tokens
    if tokens >= 1_000_000:
        amount = f"{tokens / 1_000_000:g} M"
    elif tokens >= 1_000:
        amount = f"{tokens / 1_000:g} k"
    else:
        amount = str(tokens)
    return f"{amount}-token limit"


def partial_message(
    partial: PartialReview,
    *,
    max_input_tokens: int,
    max_output_tokens: int,
    timeout_min: int,
    shown: int = 10,
) -> Message:
    files = list(partial.not_reviewed)
    not_reviewed = ""
    if files:
        listed = ", ".join(files[:shown]) + (f" and {len(files) - shown} more" if len(files) > shown else "")
        not_reviewed = f" Not read closely: {listed}."
    unverified = (
        f" {partial.unverified} finding{'s' * (partial.unverified != 1)} could not be verified and are not "
        "shown."
        if partial.unverified
        else ""
    )
    if partial.limit == "size":
        return _render("failure.review_too_large", not_reviewed=not_reviewed, unverified=unverified)
    return _render(
        "failure.review_limit",
        limit=_limit_text(partial, max_input_tokens, max_output_tokens, timeout_min),
        not_reviewed=not_reviewed,
        unverified=unverified,
    )


def job_time_limit_message(reference: str) -> Message:
    """Tier 1: the job stopped itself before GitLab's job timeout could fail the pipeline (design §5.5)."""
    return _render("job.time_limit", reference=safe_detail(reference))


def command_message(message_id: str) -> Message:
    """A reply to an ``/ai-review`` comment (design §5.3)."""
    return _render(message_id)


_QUESTION_REASONS = {
    FailureKind.PROVIDER_UNAVAILABLE: "the model provider ({provider}) was unavailable; ask again later",
    FailureKind.RATE_LIMITED: "the model provider ({provider}) kept rate-limiting it; ask again later",
    FailureKind.QUOTA_EXHAUSTED: "the account's quota with {provider} is used up",
    FailureKind.MISCONFIGURED: "AI review is misconfigured ({provider} rejected the credentials)",
    FailureKind.DAILY_BUDGET: "today's AI budget is used up; it resets at {detail}",
    FailureKind.REVIEW_LIMIT: (
        "it needed more than a question may use (budget.per_question); ask something narrower"
    ),
    FailureKind.INVALID_MODEL_OUTPUT: (
        "the model did not give a usable answer; ask again, perhaps more narrowly"
    ),
    FailureKind.GITLAB_UNAVAILABLE: "GitLab could not be read; ask again later",
    FailureKind.ANALYSER_REPORTS_UNAVAILABLE: (
        "the pipeline's secret-detection report could not be read ({detail}), and the code is not sent "
        "to the model unscanned; rerun the pipeline"
    ),
    FailureKind.MEMORY_LIMIT: "it used more memory than allowed",
    FailureKind.WORKSPACE_LIMIT: "the repository is larger than allowed",
}  # fmt: skip


def question_message(message_id: str, **values: object) -> Message:
    """A reply to an ``/ai-review ask`` comment (design §5.3)."""
    return _render(message_id, **values)


def question_failure_message(failure: Failure, *, reference: str = "unknown") -> Message:
    """Why a question was not answered, built only from the failure kind (design §6.1)."""
    reason = _QUESTION_REASONS.get(failure.kind, "an internal error stopped it").format(
        provider=safe_detail(failure.provider) if failure.provider else "the model provider",
        detail=safe_detail(failure.detail),
    )
    return _render("question.failed", reason=reason, reference=safe_detail(reference))


def gate_message(message_id: str, *, outcome: GateOutcome | None = None) -> Message:
    if message_id == "gate.reused":
        return _render(message_id, outcome="blocked" if outcome is GateOutcome.BLOCK else "passed")
    return _render(message_id)


def verdict_message(verdict: GateVerdict, config: GateConfig, *, advisory_review: bool = False) -> Message:
    if advisory_review:
        return _render("verdict.advisory")
    if verdict.verdict is Verdict.BLOCKED:
        return _render(
            "verdict.blocked",
            count=verdict.blocking,
            plural="s" * (verdict.blocking != 1),
            fail_on=config.fail_on.value,
        )
    if verdict.verdict is Verdict.COMMENTED:
        return _render("verdict.commented", advisory="" if config.blocking else " (gate.mode: advisory)")
    return _render("verdict.passed", threshold=config.severity_threshold.value)


def failure_of(error: BaseException, *, step: ReviewStep | None, batch: BatchRef | None = None) -> Failure:
    """The catalogue's failure kind for an error from the ports (design §6.1, §4.2)."""
    batch = batch if step is ReviewStep.BATCH_REVIEW else None
    if isinstance(error, LlmError):
        kinds = {
            LlmErrorKind.AUTH: FailureKind.MISCONFIGURED,
            LlmErrorKind.PERMISSION: FailureKind.MISCONFIGURED,
            LlmErrorKind.QUOTA_EXHAUSTED: FailureKind.QUOTA_EXHAUSTED,
            LlmErrorKind.RATE_LIMITED: FailureKind.RATE_LIMITED,
            LlmErrorKind.OVERLOADED: FailureKind.PROVIDER_UNAVAILABLE,
            LlmErrorKind.UNAVAILABLE: FailureKind.PROVIDER_UNAVAILABLE,
            LlmErrorKind.TIMEOUT: FailureKind.PROVIDER_UNAVAILABLE,
        }
        kind = kinds.get(error.kind, FailureKind.INTERNAL)  # malformed, invalid request, context too long
        return Failure(kind=kind, step=step, batch=batch, provider=error.provider, detail=error.kind.value)
    if isinstance(error, AgentLoopError):
        return Failure(kind=FailureKind.INVALID_MODEL_OUTPUT, step=step, batch=batch, detail=error.kind.value)
    if isinstance(error, WorkspaceError):
        if error.kind is WorkspaceErrorKind.LIMIT:
            return Failure(kind=FailureKind.WORKSPACE_LIMIT, step=step, batch=batch)
        if error.kind in (WorkspaceErrorKind.ACCESS, WorkspaceErrorKind.UNAVAILABLE):
            return Failure(
                kind=FailureKind.GITLAB_UNAVAILABLE, step=step, batch=batch, detail=error.kind.value
            )
        return Failure(
            kind=FailureKind.INTERNAL, step=step, batch=batch, detail=f"workspace {error.kind.value}"
        )
    if isinstance(error, GitLabError):
        if error.kind in (GitLabErrorKind.AUTH, GitLabErrorKind.FORBIDDEN):
            return Failure(
                kind=FailureKind.MISCONFIGURED,
                step=step,
                batch=batch,
                provider="GitLab",
                detail=error.kind.value,
            )
        return Failure(kind=FailureKind.GITLAB_UNAVAILABLE, step=step, batch=batch, detail=error.kind.value)
    return Failure(kind=FailureKind.INTERNAL, step=step, batch=batch, detail=type(error).__name__)
