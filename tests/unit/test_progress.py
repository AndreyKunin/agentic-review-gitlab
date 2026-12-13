"""A review's progress lines (ai_review/application/progress.py) and how the logs show them
(ai_review/logs.py): one line per step with counts and tokens, one per model call with the tools it asked
for, ``ai-review: <line>`` in the CI job's plain log, the HTTP client's lines only at DEBUG."""

import io
import logging
from collections.abc import Iterator
from typing import Any, cast

import pytest

from ai_review import logs
from ai_review.application import progress
from ai_review.application.agent_loop import progress_log
from ai_review.application.steps.model import (
    ChangedFileData,
    CompressedChange,
    FilteredFile,
    FocusData,
    InvestigationData,
    OpenFinding,
    PreparedReview,
    Recheck,
    Rejection,
    ReviewResult,
    TriageResult,
    TrivialData,
    UsageData,
    VerifyResult,
)
from ai_review.application.threads import ThreadPlan, ThreadReply


def _partial(model: Any, **values: Any) -> Any:
    """A step result with only the fields a line reads (``model_construct``: no validation)."""
    return model.model_construct(**values)


def _file(path: str, added: int, removed: int) -> ChangedFileData:
    return ChangedFileData(
        path=path, old_path=None, change="modified", added_lines=added, removed_lines=removed, binary=False
    )


def _open(finding_id: str) -> OpenFinding:
    return OpenFinding(
        id=finding_id, severity="high", file="a.py", line=1, title="t", key="k", evidence="e", has_thread=True
    )


def _prepared(kind: str = "full", **changes: Any) -> PreparedReview:
    values: dict[str, Any] = {
        "kind": kind,
        "head_sha": "a" * 40,
        "base_sha": "b" * 40,
        "merge_base": "b" * 40,
        "target_sha": "c" * 40,
        "changed_files": (_file("a.py", 10, 2), _file("b.py", 5, 0)),
        "ignored_files": (),
        "open_findings": (),
        "secrets": (),
        "secret_detection_ran": True,
        "repository_map": "",
    } | changes
    return PreparedReview(**values)


# ── the lines ────────────────────────────────────────────────────────────────


def test_the_start_line_names_the_mr_commit_model_and_time_limit() -> None:
    line = progress.start_line(
        mr_iid=4, head_sha="78788f34abcdef", model="m-1", timeout_min=32, on_demand=False
    )
    assert line == "reviewing !4 at 78788f34 with m-1 (time limit 32m)"
    on_demand = progress.start_line(
        mr_iid=4, head_sha="78788f34", model="m-1", timeout_min=32, on_demand=True
    )
    assert on_demand.startswith("on-demand review !4 ")


def test_prepare_counts_files_and_lines() -> None:
    assert progress.prepare_line(_prepared()) == "prepare — 2 changed files, +15 -2 lines"


def test_prepare_says_singular_ignored_and_open_findings() -> None:
    prepared = _prepared(
        changed_files=(_file("a.py", 1, 0),), ignored_files=("x.lock",), open_findings=(_open("f1"),)
    )
    assert progress.prepare_line(prepared) == (
        "prepare — 1 changed file, +1 -0 lines, 1 ignored; 1 open finding to recheck"
    )


def test_a_re_review_counts_the_changes_since_the_last_review() -> None:
    assert progress.prepare_line(_prepared("re_review")).startswith(
        "prepare — 2 changed files since the last review"
    )


def test_a_re_review_says_what_the_merged_target_branch_brought() -> None:
    prepared = _prepared("re_review").model_copy(update={"from_target": ("docs/a.md", "web/b.py")})
    assert progress.prepare_line(prepared) == (
        "prepare — 2 changed files since the last review, +15 -2 lines, "
        "2 only from the target branch left out"
    )


def test_a_recheck_only_review_says_there_is_nothing_new() -> None:
    prepared = _prepared("recheck_only", changed_files=(), open_findings=(_open("f1"), _open("f2")))
    assert progress.prepare_line(prepared) == (
        "prepare — no new changes since the last review; 2 open findings to recheck"
    )


def test_filter_names_why_files_were_left_out() -> None:
    change = _partial(
        CompressedChange,
        files=(object(), object(), object()),
        filtered=(
            FilteredFile(path="uv.lock", reason="lockfile"),
            FilteredFile(path="dist/a.js", reason="build_output"),
            FilteredFile(path="b.lock", reason="lockfile"),
        ),
    )
    assert (
        progress.filter_line(change) == "filter — 3 files for the model; left out: 1 build output, 2 lockfile"
    )
    assert progress.filter_line(_partial(CompressedChange, files=(), filtered=())) == (
        "filter — 0 files for the model"
    )


def test_triage_counts_files_not_hunks_and_its_tokens() -> None:
    triaged = _partial(
        TriageResult,
        focus=(
            FocusData(file="a.py", hunks=(1,), risk="security", why="w"),
            FocusData(file="a.py", hunks=(2,), risk="correctness", why="w"),
            FocusData(file="b.py", hunks=(), risk="other", why="w"),
        ),
        trivial=(TrivialData(file="README.md", why="docs"),),
        usage=UsageData(input_tokens=12_345, output_tokens=678),
    )
    assert progress.triage_line(triaged) == (
        "triage — 2 files to read closely, 1 trivial; 12.3k input, 678 output tokens"
    )


def _reviewed(**changes: Any) -> ReviewResult:
    values: dict[str, Any] = {
        "candidates": (object(),) * 6,
        "calls": 9,
        "investigations": (),
        "forced_by": None,
        "not_read": (),
        "usage": UsageData(input_tokens=48_000, output_tokens=5_400),
    } | changes
    return cast(ReviewResult, _partial(ReviewResult, **values))


def test_review_counts_findings_calls_investigations_and_tokens() -> None:
    investigation = _partial(InvestigationData, number=1)
    assert progress.review_line(_reviewed(investigations=(investigation,))) == (
        "review — 6 possible findings (9 model calls, 1 investigation); 48.0k input, 5.4k output tokens"
    )


def test_review_says_when_it_stopped_early_or_left_files_unread() -> None:
    line = progress.review_line(_reviewed(candidates=(object(),), forced_by="time", not_read=("big.py",)))
    assert line.startswith("review — 1 possible finding (")
    assert "; stopped early at the time limit; 1 file not read: the MR is too large;" in line


def test_turns_and_unknown_reasons_are_said_plainly_or_not_at_all() -> None:
    assert "stopped early at the turn limit" in progress.review_line(_reviewed(forced_by="turns"))
    assert "stopped early" not in progress.review_line(_reviewed(forced_by="submitted"))


def _verified(**changes: Any) -> VerifyResult:
    values: dict[str, Any] = {
        "confirmed": (object(),) * 4,
        "rejected": (Rejection(id="x", reason="r"),) * 2,
        "rechecked": (),
        "unverified": (),
        "usage": UsageData(input_tokens=900, output_tokens=100),
    } | changes
    return cast(VerifyResult, _partial(VerifyResult, **values))


def test_verify_counts_verdicts_rechecks_and_tokens() -> None:
    rechecked = (
        Recheck(id="o1", status="fixed", line=None, reason="r"),
        Recheck(id="o2", status="still_present", line=3, reason="r"),
        Recheck(id="o3", status="fixed", line=None, reason="r"),
    )
    assert progress.verify_line(_verified(rechecked=rechecked)) == (
        "verify — 4 confirmed, 2 rejected; earlier findings: 1 still present, 2 fixed; "
        "900 input, 100 output tokens"
    )


def test_verify_says_how_many_findings_the_limit_left_unchecked() -> None:
    assert "; 3 not checked: limit reached;" in progress.verify_line(_verified(unverified=("a", "b", "c")))


def test_publish_counts_new_threads_and_replies() -> None:
    def reply(kind: str) -> ThreadReply:
        return ThreadReply(discussion_id="d", finding_id=cast(Any, "f"), kind=cast(Any, kind))

    plan = ThreadPlan(
        findings={},
        new_threads=cast(Any, (object(), object(), object())),
        replies=(reply("fixed"), reply("fixed"), reply("reappeared")),
        changes={},
        rows=(),
    )
    assert progress.publish_line(plan) == "publish — 3 new threads, 2 fixed, 1 reappeared, summary updated"
    empty = ThreadPlan(findings={}, new_threads=(), replies=(), changes={}, rows=())
    assert progress.publish_line(empty) == "publish — 0 new threads, summary updated"
    assert (
        progress.publish_line(empty, shown=False)
        == "publish — 0 new threads, nothing open, so no summary note"
    )


def test_prepare_counts_the_placeholder_secrets_the_note_no_longer_lists() -> None:
    from ai_review.application.steps.model import SecretLocation

    secrets = (
        SecretLocation(
            rule="AWS", file="a.py", line=1, commit=None, placeholder="the value contains 'EXAMPLE'"
        ),
        SecretLocation(rule="AWS", file="a.py", line=2, commit=None, placeholder="a sequential run"),
        SecretLocation(rule="GitLab", file="a.py", line=3, commit=None),  # a real one: a finding instead
    )
    assert progress.prepare_line(_prepared(secrets=secrets)) == (
        "prepare — 2 changed files, +15 -2 lines; placeholder secrets not raised: 2"
    )


def test_cached_input_is_shown_when_there_is_some() -> None:
    usage = UsageData(input_tokens=300_000, output_tokens=6_300, cached_input_tokens=219_600)
    assert progress.done_line(elapsed_ms=60_000, usage=usage) == (
        "done in 1m00s — 300.0k input (219.6k cached), 6.3k output tokens in all"
    )
    triaged = _partial(TriageResult, focus=(), trivial=(), usage=usage)
    assert progress.triage_line(triaged).endswith("; 300.0k input (219.6k cached), 6.3k output tokens")


def test_done_gives_the_time_and_all_tokens() -> None:
    usage = UsageData(input_tokens=52_100, output_tokens=6_300)
    assert progress.done_line(elapsed_ms=192_400, usage=usage) == (
        "done in 3m12s — 52.1k input, 6.3k output tokens in all"
    )
    assert (
        progress.done_line(elapsed_ms=-5, usage=UsageData())
        == "done in 0m00s — 0 input, 0 output tokens in all"
    )


# ── how the logs show them ──────────────────────────────────────────────────


@pytest.fixture
def plain() -> Iterator[io.StringIO]:
    """The CI job's log: plain lines, as ``ai-review run`` configures it."""
    stream = io.StringIO()
    yield stream
    logs.configure({}, stream=io.StringIO(), json_lines=False, default_level="WARNING")


def test_the_job_log_shows_a_step_as_an_ai_review_line(plain: io.StringIO) -> None:
    logs.configure({}, stream=plain, json_lines=False, default_level="INFO")
    progress.say("prepare — 2 changed files, +15 -2 lines")
    logging.getLogger("ai_review.reports").warning("a report left out")
    lines = plain.getvalue().splitlines()
    assert lines[0] == "ai-review: prepare — 2 changed files, +15 -2 lines"
    assert lines[1].endswith(" WARNING ai_review.reports a report left out")  # other loggers keep their form


def test_log_level_warning_hides_the_steps(plain: io.StringIO) -> None:
    logs.configure({"LOG_LEVEL": "WARNING"}, stream=plain, json_lines=False, default_level="INFO")
    progress.say("prepare — 2 changed files")
    assert plain.getvalue() == ""


def test_http_lines_show_only_at_debug_and_call_lines_at_info(plain: io.StringIO) -> None:
    logs.configure({}, stream=plain, json_lines=False, default_level="INFO")
    logging.getLogger("httpx").info("HTTP Request: GET http://gitlab/api/v4/x")
    progress_log.info("%s", "review call 2 — 81.1k input (73.2k cached), 412 output; asks for read_file")
    assert plain.getvalue().splitlines() == [
        "ai-review: review call 2 — 81.1k input (73.2k cached), 412 output; asks for read_file"
    ]
    logs.configure({"LOG_LEVEL": "DEBUG"}, stream=plain, json_lines=False, default_level="INFO")
    logging.getLogger("httpx").info("HTTP Request: GET http://gitlab/api/v4/x")
    assert "HTTP Request: GET http://gitlab/api/v4/x" in plain.getvalue()


def test_a_secret_in_a_step_line_is_redacted(plain: io.StringIO) -> None:
    logs.configure({}, stream=plain, json_lines=False, default_level="INFO")
    logs.protect(["s3cr3t-value-of-the-bot-token"])
    try:
        progress.say("reviewing with s3cr3t-value-of-the-bot-token")
    finally:
        logs.forget_secrets()
    assert plain.getvalue() == "ai-review: reviewing with [REDACTED]\n"


def test_the_replies_line_counts_every_judged_thread() -> None:
    """Threads people resolved or replied in (user decision 2026-12-12)."""
    from ai_review.application.steps.model import RepliesResult, ReplyJudgment

    judged = RepliesResult(
        judgments=tuple(
            ReplyJudgment(id=f"F-{n}", outcome=o)
            for n, o in enumerate(("accepted", "disputed", "no_reason", "no_claim", "no_claim"))
        )
    )
    assert progress.replies_line(judged) == (
        "replies — 5 threads judged: 1 accepted, 1 disputed, 1 resolved without a reason, 2 no reason given"
    )
