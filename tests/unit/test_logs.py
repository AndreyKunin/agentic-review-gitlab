"""Log lines (design §3.7 Logging and Secrets; plan step 18): one JSON object per line with the review's
context, and never a secret — neither a known value nor anything shaped like a token."""

import io
import json
import logging
from collections.abc import Iterator

import pytest

from ai_review import logs

TOKEN = "glpat-ABCDEFGHIJKLMNOPQRST"  # a GitLab token's shape (a listed fake, tests/support/secret_scan.py)
MODEL_KEY = "a-model-key-value-1234"  # a known value of no particular shape
SHA = "f8849b7d3b24e42a9a2572235334a17eb4d7cda1"


@pytest.fixture
def lines() -> Iterator[io.StringIO]:
    stream = io.StringIO()
    root = logging.getLogger()
    saved = (root.handlers[:], root.level)
    logs.configure({"LOG_LEVEL": "DEBUG"}, stream=stream)
    yield stream
    root.handlers[:], _ = saved
    root.setLevel(saved[1])
    logs.forget_secrets()


def _records(stream: io.StringIO) -> list[dict[str, object]]:
    return [json.loads(line) for line in stream.getvalue().splitlines()]


def test_a_line_is_one_json_object_with_the_context(lines: io.StringIO) -> None:
    logging.getLogger("ai_review.test").info("reviewing %s", SHA)
    with logs.bound(review_id="rev_1", project=7, mr=3):
        logs.set_step("triage")
        logging.getLogger("ai_review.test").warning("slow call")
    logging.getLogger("ai_review.test").info("after")
    first, second, third = _records(lines)
    assert first["message"] == f"reviewing {SHA}"  # commit SHAs stay readable
    assert first["level"] == "INFO" and first["logger"] == "ai_review.test"
    assert (first["review_id"], first["step"], first["project"], first["mr"]) == (None, None, None, None)
    assert (second["review_id"], second["step"], second["project"], second["mr"]) == ("rev_1", "triage", 7, 3)
    assert third["review_id"] is None  # the context ends with its block
    assert str(first["time"]).endswith("Z")


def test_known_secrets_are_replaced_in_the_message_its_arguments_and_the_stack(lines: io.StringIO) -> None:
    logs.protect([MODEL_KEY, "short"])  # values under 6 characters would break ordinary text: ignored
    log = logging.getLogger("ai_review.test")
    log.info("key %s in use", MODEL_KEY)
    try:
        raise RuntimeError(f"provider refused {MODEL_KEY}")
    except RuntimeError:
        log.exception("call failed")
    log.info("a short word")
    text = lines.getvalue()
    assert MODEL_KEY not in text and text.count("[REDACTED]") == 2
    info, failed, short = _records(lines)
    assert info["message"] == "key [REDACTED] in use"
    assert "RuntimeError: provider refused [REDACTED]" in str(failed["error"])
    assert short["message"] == "a short word"


@pytest.mark.parametrize(
    "value",
    [
        TOKEN,
        "sk-ant-api03-SECRETSECRETSECRETSECRET",
        "AKIAIOSFODNN7EXAMPLE",
        "Bearer eyJhbGciOiJSUzI1NiJ9.e30.c2lnbmF0dXJl",
        "ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789",
    ],
)
def test_token_shaped_text_is_replaced_even_when_unknown(lines: io.StringIO, value: str) -> None:
    logging.getLogger("ai_review.test").info("header was %s", value)
    (record,) = _records(lines)
    assert value not in json.dumps(record) and "[REDACTED]" in str(record["message"])


def test_secrets_from_the_environment_are_protected_by_their_names(lines: io.StringIO) -> None:
    logs.protect_environment(
        {
            "AWS_SECRET_ACCESS_KEY": "wJalrXUtnFEMIK7MDENG",
            "VAULT_TOKEN": "hvs.CAESIabcdef",
            "PORT": "8080",
            "GITLAB_URL": "http://gitlab.example",
        }
    )
    logging.getLogger("ai_review.test").info(
        "aws=%s vault=%s port=%s url=%s",
        "wJalrXUtnFEMIK7MDENG",
        "hvs.CAESIabcdef",
        "8080",
        "http://gitlab.example",
    )
    (record,) = _records(lines)
    assert record["message"] == "aws=[REDACTED] vault=[REDACTED] port=8080 url=http://gitlab.example"


def test_the_level_comes_from_the_environment_and_third_party_loggers_use_the_same_format() -> None:
    stream = io.StringIO()
    root = logging.getLogger()
    saved = (root.handlers[:], root.level)
    try:
        logs.configure({"LOG_LEVEL": "WARNING"}, stream=stream)
        logging.getLogger("uvicorn.error").info("not shown")
        logging.getLogger("httpx").warning("shown %s", TOKEN)
        (record,) = _records(stream)
        assert record["logger"] == "httpx" and TOKEN not in record["message"]  # type: ignore[operator]
        logs.configure({}, stream=stream)
        assert logging.getLogger().level == logging.INFO  # the default
    finally:
        root.handlers[:], _ = saved
        root.setLevel(saved[1])
        logs.forget_secrets()


def test_plain_lines_for_the_ci_job_are_redacted_too() -> None:
    stream = io.StringIO()
    root = logging.getLogger()
    saved = (root.handlers[:], root.level)
    try:
        logs.configure({}, stream=stream, json_lines=False)
        logs.protect([MODEL_KEY])
        logging.getLogger("ai_review.test").warning("key %s", MODEL_KEY)
        assert stream.getvalue().rstrip("\n").endswith("WARNING ai_review.test key [REDACTED]")
    finally:
        root.handlers[:], _ = saved
        root.setLevel(saved[1])
        logs.forget_secrets()


def test_the_step_comes_from_the_engine_when_a_line_does_not_name_it() -> None:
    from ai_review.application.review_orchestrator import CURRENT_STEP
    from ai_review.cli import _current_step
    from ai_review.domain.failures import ReviewStep

    stream = io.StringIO()
    root = logging.getLogger()
    saved = (root.handlers[:], root.level)
    try:
        logs.configure({}, stream=stream, step=_current_step)
        token = CURRENT_STEP.set((ReviewStep.TRIAGE, None))
        logging.getLogger("ai_review.test").info("in triage")
        CURRENT_STEP.reset(token)
        logging.getLogger("ai_review.test").info("between steps")
        inside, outside = _records(stream)
        assert (inside["step"], outside["step"]) == ("triage", None)
    finally:
        root.handlers[:], _ = saved
        root.setLevel(saved[1])
