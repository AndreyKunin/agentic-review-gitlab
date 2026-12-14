"""U-user messages (test plan §3): one message per failure kind, no secrets, ids for every text."""

import dataclasses

import pytest

from ai_review.application.agent_loop import AgentLoopError, AgentLoopErrorKind
from ai_review.application.gate import GateVerdict
from ai_review.application.steps.model import PartialReview
from ai_review.application.user_messages import (
    CATALOGUE,
    failure_message,
    failure_of,
    gate_message,
    job_time_limit_message,
    partial_message,
    safe_detail,
    verdict_message,
)
from ai_review.domain.failures import BatchRef, Failure, FailureKind, ReviewStep
from ai_review.domain.review_state import GateOutcome, GateState
from ai_review.domain.verdict import Verdict
from ai_review.ports.gitlab import GitLabError, GitLabErrorKind
from ai_review.ports.llm import LlmError, LlmErrorKind, Usage
from ai_review.ports.workspace import WorkspaceError, WorkspaceErrorKind
from tests.unit.engine.test_gate import CONFIG

SECRETS = [
    "glpat-AbCdEf1234567890xyz",
    "sk-ant-api03-SECRETSECRET",
    "AKIAIOSFODNN7EXAMPLE",
    "Bearer eyJhbGciOi.payload.sig",
]


@pytest.mark.parametrize("kind", list(FailureKind))
def test_every_failure_kind_has_its_message(kind: FailureKind) -> None:
    batch = BatchRef(number=6, total=10)
    failure = Failure(
        kind=kind,
        step=ReviewStep.BATCH_REVIEW,
        batch=batch,
        provider="anthropic",
        detail="queued behind 5 reviews",
    )
    message = failure_message(failure, reference="rev_01JD8K3M2Q")
    expected = "failure.review_limit_unknown" if kind is FailureKind.REVIEW_LIMIT else f"failure.{kind.value}"
    assert message.id == expected and message.id in CATALOGUE
    assert "{" not in message.text  # every placeholder filled


def test_the_texts_of_design_section_6() -> None:
    batch = BatchRef(number=6, total=10)
    provider_down = Failure(
        kind=FailureKind.PROVIDER_UNAVAILABLE, step=ReviewStep.BATCH_REVIEW, batch=batch, provider="Anthropic"
    )
    assert failure_message(provider_down).text == (
        "⚠️ AI review could not finish: the model provider (Anthropic) was unavailable "
        "during step 'batch review' (batch 6 of 10)."
    )
    internal = Failure(kind=FailureKind.INTERNAL, step=ReviewStep.VERIFY)
    assert failure_message(internal, reference="rev_01JD8K3M2Q").text == (
        "⚠️ AI review failed with an internal error in step 'verify' (reference rev_01JD8K3M2Q). "
        "Retrying may help; if it fails again, report the reference."
    )
    project_file = Failure(
        kind=FailureKind.INVALID_PROJECT_FILE,
        detail="ai-review-rules.yaml line 12: 'gate.mode' must be 'blocking' or 'advisory'",
    )
    assert failure_message(project_file).text == (
        "⚠️ AI review not run: ai-review-rules.yaml line 12: 'gate.mode' must be 'blocking' or 'advisory'."
    )


@pytest.mark.parametrize("secret", SECRETS)
def test_no_message_carries_a_secret(secret: str) -> None:
    for kind in FailureKind:
        failure = Failure(kind=kind, provider=f"provider {secret}", detail=f"call failed with {secret} in it")
        text = failure_message(failure, reference=secret).text
        assert secret not in text and "glpat-" not in text and "AKIA" not in text, (kind, text)


def test_details_are_short_and_one_line() -> None:
    assert safe_detail(None) == "no details"
    assert safe_detail("a\nb\tc") == "a b c"
    long = safe_detail("x " * 500)
    assert len(long) == 200 and long.endswith("…")
    assert safe_detail("see " + "A" * 40) == "see [hidden]"  # a long random-looking string


def test_partial_review_message() -> None:
    partial = PartialReview(
        step="review", limit="input_tokens",
        not_reviewed=("libs/schemas/a.json", "services/pipeline/export.py"), unverified=0,
    )  # fmt: skip
    text = partial_message(partial, max_input_tokens=300_000, max_output_tokens=30_000, timeout_min=30).text
    assert text == (
        "◐ Partial review: the 300 k-token limit was reached. "
        "Not read closely: libs/schemas/a.json, services/pipeline/export.py. The next review reads them."
    )
    too_large = partial.model_copy(update={"limit": "size"})
    assert partial_message(too_large, max_input_tokens=1, max_output_tokens=1, timeout_min=1).text == (
        "◐ Partial review: the merge request is too large to read whole. "
        "Not read closely: libs/schemas/a.json, services/pipeline/export.py. The next review reads them."
    )
    many = partial.model_copy(
        update={"not_reviewed": tuple(f"f{n}.py" for n in range(15)), "unverified": 2, "limit": "time"}
    )
    text = partial_message(many, max_input_tokens=1, max_output_tokens=1, timeout_min=30, shown=3).text
    assert (
        "30-minute time limit" in text
        and "f0.py, f1.py, f2.py and 12 more. The next review reads them." in text
    )
    assert text.endswith("2 findings could not be verified and are not shown.")
    output = partial.model_copy(update={"limit": "output_tokens", "not_reviewed": ()})
    assert (
        "the 150 k-token limit was reached."
        in partial_message(output, max_input_tokens=1, max_output_tokens=150_000, timeout_min=1).text
    )
    small = partial_message(output, max_input_tokens=1, max_output_tokens=500, timeout_min=1).text
    assert "the 500-token limit was reached." in small


@pytest.mark.parametrize("message_id", [k for k in CATALOGUE if k.startswith("gate.")])
def test_gate_messages(message_id: str) -> None:
    message = gate_message(message_id)
    assert message.id == message_id and "{" not in message.text


def test_verdict_messages() -> None:
    blocked = GateVerdict(Verdict.BLOCKED, GateOutcome.BLOCK, GateState.BLOCKED, "a", 1, 1)
    assert (
        verdict_message(blocked, CONFIG).text
        == "❌ 1 blocking issue — pipeline failed (gate.mode: blocking, gate.fail_on: critical)"
    )
    two = dataclasses.replace(blocked, blocking=2)
    assert "2 blocking issues" in verdict_message(two, CONFIG).text
    commented = dataclasses.replace(blocked, verdict=Verdict.COMMENTED)
    assert verdict_message(commented, CONFIG).text == "💬 Findings posted; none blocks the pipeline."
    advisory = dataclasses.replace(CONFIG, mode="advisory")
    assert verdict_message(commented, advisory).text.endswith("(gate.mode: advisory).")
    passed = dataclasses.replace(blocked, verdict=Verdict.PASSED)
    assert verdict_message(passed, CONFIG).text == "✅ No findings at or above high."
    assert verdict_message(passed, CONFIG, advisory_review=True).id == "verdict.advisory"


@pytest.mark.parametrize(
    ("error", "kind"),
    [
        (LlmError(LlmErrorKind.AUTH, provider="vertex"), FailureKind.MISCONFIGURED),
        (LlmError(LlmErrorKind.PERMISSION, provider="vertex"), FailureKind.MISCONFIGURED),
        (LlmError(LlmErrorKind.QUOTA_EXHAUSTED, provider="openai"), FailureKind.QUOTA_EXHAUSTED),
        (LlmError(LlmErrorKind.RATE_LIMITED, provider="openai"), FailureKind.RATE_LIMITED),
        (LlmError(LlmErrorKind.OVERLOADED, provider="anthropic"), FailureKind.PROVIDER_UNAVAILABLE),
        (LlmError(LlmErrorKind.UNAVAILABLE, provider="anthropic"), FailureKind.PROVIDER_UNAVAILABLE),
        (LlmError(LlmErrorKind.TIMEOUT, provider="anthropic"), FailureKind.PROVIDER_UNAVAILABLE),
        (
            LlmError(LlmErrorKind.MALFORMED_RESPONSE, provider="anthropic"),
            FailureKind.INTERNAL,
        ),  # design §4.2
        (LlmError(LlmErrorKind.INVALID_REQUEST, provider="anthropic"), FailureKind.INTERNAL),
        (LlmError(LlmErrorKind.CONTEXT_TOO_LONG, provider="anthropic"), FailureKind.INTERNAL),
        (
            AgentLoopError(AgentLoopErrorKind.INVALID_OUTPUT, calls=3, usage=Usage(0, 0)),
            FailureKind.INVALID_MODEL_OUTPUT,
        ),
        (WorkspaceError(WorkspaceErrorKind.LIMIT), FailureKind.WORKSPACE_LIMIT),
        (WorkspaceError(WorkspaceErrorKind.ACCESS), FailureKind.GITLAB_UNAVAILABLE),
        (WorkspaceError(WorkspaceErrorKind.UNAVAILABLE), FailureKind.GITLAB_UNAVAILABLE),
        (WorkspaceError(WorkspaceErrorKind.TIMEOUT), FailureKind.INTERNAL),
        (GitLabError(GitLabErrorKind.AUTH), FailureKind.MISCONFIGURED),
        (GitLabError(GitLabErrorKind.UNAVAILABLE), FailureKind.GITLAB_UNAVAILABLE),
        (ZeroDivisionError(), FailureKind.INTERNAL),
    ],
)
def test_errors_become_failure_kinds(error: BaseException, kind: FailureKind) -> None:
    failure = failure_of(error, step=ReviewStep.BATCH_REVIEW, batch=BatchRef(number=2, total=3))
    assert failure.kind is kind and failure.batch == BatchRef(number=2, total=3)
    assert failure_of(error, step=ReviewStep.VERIFY, batch=BatchRef(number=2, total=3)).batch is None


def test_the_job_time_limit_names_the_jobs_timeout() -> None:
    """UAT 2026-12-13: the AI review job is a plain job (no CI component, no inputs) — the message must name
    the key the README tells people to raise, the job's ``timeout``."""
    text = job_time_limit_message("ref-1").text
    assert "component" not in text and "input" not in text
    assert "raise `timeout` in the AI review job" in text


def test_no_text_points_to_removed_features() -> None:
    """The manual "review now" job is gone (user decision 2026-12-13): no text of the module may offer it."""
    import ai_review.application.user_messages as module

    texts = [*CATALOGUE.values(), *(v for v in vars(module).values() if isinstance(v, str))]
    assert not [t for t in texts if "manual job" in t or "component" in t]
