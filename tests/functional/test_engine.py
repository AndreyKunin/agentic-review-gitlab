"""The redesigned engine seen from outside (test plan §4.3: F-TRI, F-CMP, F-INV, F-LNT, F-BUD-02, F-FAIL-01;
plan R6): what the model is sent, observed in llm-emu's request log, and what reaches the MR.

Each MR here is built in the test's own copy of sample-monorepo: ``_mr_with`` commits the files on top of
``main`` (and, first, any ``base`` files onto ``main`` itself), so the diff holds exactly them.
"""

import json
import re
from typing import Any

from ai_review.application.prompts import NOT_FOR_LINTERS
from tests.fixtures.samples import BASE_FILES
from tests.functional.harness import Harness, Mr
from tests.support import git_commits
from tests.unit.engine.test_engine_with_emu import (
    FINDINGS,
    FIX_SCENARIO,
    QUERY_LINE,
    SCENARIO,
    SQL_LINE,
    finding,
    rule,
    tool,
    verdict,
    verdicts,
)

STEP = re.compile(r"Review step: (triage|review|investigate|verify)\b")
OLD_MIGRATION = "CREATE TABLE exports (id INTEGER PRIMARY KEY)"  # unchanged by the MR: only a read shows it
ANSWER = "Every caller passes a user id; the exports route reads it from the request."
UNVERIFIED = "(unverified: a quoted line was not found in the code and was removed)"


def _mr_with(env: Harness, files: dict[str, str | None], base: dict[str, str | None] | None = None) -> Mr:
    mr = env.mr()
    main = git_commits.sha_of(mr.repo, "refs/heads/main")
    if base:
        main = git_commits.commit(mr.repo, "main", base, message="base")
    git_commits.commit(mr.repo, "planted", files, parent=main, message="the change")
    env.update(mr)
    return mr


def _step(request: dict[str, Any]) -> str:
    found = STEP.search(json.dumps(request["body"]))
    return found.group(1) if found else "?"


def _requests(env: Harness, step: str) -> list[dict[str, Any]]:
    return [r for r in env.llm_requests() if _step(r) == step]


def _messages(request: dict[str, Any]) -> list[Any]:
    found: list[Any] = request["body"].get("messages", [])
    return found


def _first_prompts(env: Harness, step: str) -> list[str]:
    """The first user message of every conversation of ``step`` (system + first message = a new one)."""
    return [json.dumps(_messages(r)[1]) for r in _requests(env, step) if len(_messages(r)) == 2]


def _json(text: str) -> str:
    """``text`` as it appears inside a JSON-encoded request."""
    return json.dumps(text)[1:-1]


def _tool_names(request: dict[str, Any]) -> list[str]:
    return [t["function"]["name"] for t in request["body"].get("tools", [])]


def _investigating(answer_evidence: list[dict[str, Any]]) -> dict[str, Any]:
    """The planted MR: the review asks two questions in one turn, reads the old migration, then reports."""
    questions = {
        "tool_calls": [
            {"name": "investigate", "arguments": {"question": "Do all callers of find_user pass a user id?"}},
            {
                "name": "investigate",
                "arguments": {
                    "question": "Where does the exports route get the user id?",
                    "hint_paths": ["services/pipeline/routes"],
                },
            },
        ]
    }
    triage, _, check = SCENARIO["rules"]
    return {
        "rules": [
            triage,
            rule(
                "review",
                questions,
                tool("read_file", path="services/pipeline/migrations/0001_init.py"),
                tool("submit_review", findings=FINDINGS, what_changed="Exports by user and a status column."),
            ),
            rule(
                "investigate",
                tool("read_file", path="services/pipeline/migrations/0001_init.py"),
                tool("submit_answer", answer=ANSWER, status="answered", evidence=answer_evidence),
            ),
            check,
        ]
    }


GOOD_QUOTE = [
    {"file": "services/pipeline/routes/exports.py", "lines": [1, 1], "quote": "def export(request):"}
]
INVENTED_QUOTE = [
    {"file": "services/pipeline/db.py", "lines": [1, 1], "quote": "def find_user_safely(conn):"}
]


# ── triage (F-TRI-01) ────────────────────────────────────────────────────────


def test_f_tri_01_one_triage_then_the_planted_hunks_whole(env: Harness) -> None:
    env.scenario(SCENARIO)
    mr = env.mr()
    assert env.run(mr).code == 1
    steps = [_step(r) for r in env.llm_requests()]
    assert steps.count("triage") == 1 and steps[0] == "triage"
    (first,) = _first_prompts(env, "review")
    for line in (
        "def find_user(conn, user_id):",
        SQL_LINE.strip(),
        "def export(request):",
        QUERY_LINE.strip(),
    ):
        assert _json(line) in first, line  # each planted hunk sent whole, with its enclosing function


# ── filter and compress (F-CMP-01…04) ────────────────────────────────────────


def test_f_cmp_01_noise_is_never_sent_and_the_note_names_it(env: Harness) -> None:
    noise = {
        "package-lock.json": '{"lockfileVersion": 3, "marker": "NOISE-LOCK"}\n',
        "services/pipeline/models_gen.py": "# Code generated by protoc. DO NOT EDIT.\nMARKER = 'NOISE-GEN'\n",
        "web/static/app.min.js": "var a='NOISE-MIN';\n",
        "web/dist/bundle.js": "console.log('NOISE-DIST');\n",
    }
    mr = _mr_with(env, {**noise, "services/pipeline/util.py": "def double(x):\n    return 2 * x\n"})
    env.scenario(FIX_SCENARIO)
    assert env.run(mr).code == 0
    sent = json.dumps(env.llm_requests())
    assert not re.search(r"NOISE-(LOCK|GEN|MIN|DIST)", sent)  # none of their content in any prompt
    (triage,) = _first_prompts(env, "triage")
    assert "4 not reviewed: build_output 1, generated 1, lockfile 1, minified 1" in triage
    summary = env.summary(mr) or ""
    assert (
        "**Not reviewed:** 4 files (build_output 1, generated 1, lockfile 1, minified 1): "
        "`package-lock.json`, `services/pipeline/models_gen.py`, `web/dist/bundle.js`, "
        "`web/static/app.min.js`."
    ) in summary


def test_f_cmp_02_a_rename_with_one_changed_line(env: Harness) -> None:
    old = BASE_FILES["services/pipeline/export.py"]
    mr = _mr_with(
        env,
        {
            "services/pipeline/export.py": None,
            "services/pipeline/writer.py": old.replace("    stream.close()\n", "    stream.flush()\n"),
        },
    )
    env.scenario(FIX_SCENARIO)
    assert env.run(mr).code == 0
    (first,) = _first_prompts(env, "review")
    assert "services/pipeline/writer.py \\u2190 services/pipeline/export.py" in first  # one map line
    assert "stream.flush()" in first  # the changed line's hunk
    assert "import logging" not in json.dumps(env.llm_requests())  # the unchanged rest is never sent


def test_f_cmp_03_whitespace_hunks_are_dropped_except_where_whitespace_is_syntax(env: Harness) -> None:
    java = "public class Ledger {\n    int ledgerTotal(int a, int b) {\n        return a + b;\n    }\n}\n"
    python = "def ledger_total(a, b):\n    if a:\n        return a + b\n    return b\n"
    mr = _mr_with(
        env,
        {
            "services/pipeline/Ledger.java": java.replace("    ", "  "),
            "services/pipeline/ledger.py": python.replace("    ", "  "),
        },
        base={"services/pipeline/Ledger.java": java, "services/pipeline/ledger.py": python},
    )
    env.scenario(FIX_SCENARIO)
    assert env.run(mr).code == 0
    sent = json.dumps(env.llm_requests())
    assert "ledgerTotal" not in sent  # the Java re-indent: map line only
    (first,) = _first_prompts(env, "review")
    assert "ledger_total" in first and "services/pipeline/Ledger.java" in first


def test_f_cmp_04_a_file_over_the_line_limit_is_its_map_line_and_can_be_fetched(env: Harness) -> None:
    big = "".join(f"ROW_{n} = {n}\n" for n in range(3_000))
    mr = _mr_with(env, {"services/pipeline/tables.py": big})
    env.scenario(
        {
            "rules": [
                FIX_SCENARIO["rules"][0],
                rule(
                    "review",
                    tool("git_diff", path="services/pipeline/tables.py", hunks=[1]),
                    tool("submit_review", findings=[], what_changed="Adds the row table."),
                ),
            ]
        }
    )
    assert env.run(mr).code == 0
    first, second = _requests(env, "review")
    assert "services/pipeline/tables.py" in json.dumps(first["body"]) and "ROW_1 = 1" not in json.dumps(
        first["body"]
    )
    assert "ROW_1 = 1" in json.dumps(_messages(second)[-1])  # fetched with git_diff


# ── child agents (F-INV-01, -02) ─────────────────────────────────────────────


def test_f_inv_01_two_questions_run_as_two_children_and_only_their_answers_return(env: Harness) -> None:
    env.scenario(_investigating(GOOD_QUOTE))
    mr = env.mr()
    assert env.run(mr).code == 1
    children = _requests(env, "investigate")
    assert len([r for r in children if len(_messages(r)) == 2]) == 2  # two child conversations
    assert all("investigate" not in _tool_names(r) for r in children)  # depth 1
    _, second, third = _requests(env, "review")
    answers = json.dumps(_messages(second))
    assert answers.count(_json(ANSWER)) == 2 and _json("def export(request):") in answers
    assert OLD_MIGRATION not in answers  # the children's reading stays in their conversations
    assert OLD_MIGRATION in json.dumps(_messages(third)[-1])  # the review's own read
    assert "**Investigations:**" in (env.summary(mr) or "")


def test_f_inv_02_an_invented_quote_is_removed_and_the_answer_unverified(env: Harness) -> None:
    env.scenario(_investigating(INVENTED_QUOTE))
    mr = env.mr()
    assert env.run(mr).code == 1
    second = _requests(env, "review")[1]
    answers = json.dumps(_messages(second))
    assert "find_user_safely" not in answers and answers.count(_json(UNVERIFIED)) == 2


# ── linters' work is not ours (F-LNT-01) ─────────────────────────────────────


def test_f_lnt_01_no_formatting_or_naming_finding_is_published(env: Harness) -> None:
    style = finding("low", "services/pipeline/db.py", 2, "Line too long", SQL_LINE, "style")
    triage, _, _ = SCENARIO["rules"]
    reviewing = rule(
        "review",
        tool(
            "submit_review", findings=[*FINDINGS, style], what_changed="Exports by user and a status column."
        ),
    )
    checking = rule(
        "verify",
        verdicts(
            verdict("C1", "confirmed", "critical", "Concatenated input."),
            verdict("C2", "confirmed", "high", "Real, internal only."),
            verdict("C3", "rejected", "low", "Intended."),
            verdict("C4", "rejected", "low", "A matter of style: the project's linters own it."),
        ),
    )
    env.scenario({"rules": [triage, reviewing, checking]})
    mr = env.mr()
    assert env.run(mr).code == 1
    (review_request,) = _requests(env, "review")
    assert _json(NOT_FOR_LINTERS) in json.dumps(review_request["body"])  # the prompt forbids it
    published = json.dumps(env.threads(mr)) + (env.summary(mr) or "")
    assert "Line too long" not in published
    assert "SQL built by concatenation" in published


# ── Tier 2: a failure and a partial review retried (F-FAIL-01, F-BUD-02) ─────


def _review_prompt(env: Harness) -> str:
    (first,) = _first_prompts(env, "review")
    return first


def test_f_fail_01_a_provider_failing_mid_review_and_the_retry(service: Harness) -> None:
    service.scenario(_investigating(GOOD_QUOTE))
    # the review's third turn carries the old migration it read: from there on the provider is down
    service.llm_faults(
        {
            "kind": "overloaded",
            "match": {"system_contains": "Review step: review", "message_contains": OLD_MIGRATION},
            "times": 100,
        }
    )
    mr = service.mr()
    job = service.submit(mr)
    assert job.code == 2 and "was unavailable during step 'review'." in job.out, job.out
    (failed,) = service.reviews(mr)
    assert failed["status"] == "failed" and failed["failure"]["step"] == "review"
    before = _review_prompt(service)
    service.llm.post("/_emu/reset")
    service.scenario(_investigating(GOOD_QUOTE))
    service.hook(mr)  # comments reach the service through the project's webhook
    service.command(mr, "/ai-review retry")
    (done,) = service.wait_reviews_done(mr, attempts=2)
    assert done["status"] == "succeeded" and done["attempts"] == 2, done
    steps = [_step(r) for r in service.llm_requests()]
    assert "triage" not in steps and "investigate" not in steps  # saved: triage, context, the children
    assert _review_prompt(service) == before  # the review runs again with the same first message
    assert len(service.threads(mr)) == 2


def test_f_bud_02_a_partial_review_retried(env: Harness) -> None:
    # measured with llm-emu (plan R6): the scenario uses ~17 k input tokens, ~12 k of them by the review's
    # second turn. With 20 k, reading may use 16 k: the headroom left (~4 k) is under two of the review's
    # calls, so it is told to submit at its third turn (partial, input_tokens); verification still fits.
    env.start_service(defaults=env.defaults(budget__per_review__max_input_tokens=20_000))
    try:
        env.scenario(_investigating(GOOD_QUOTE))
        mr = env.mr()
        job = env.submit(mr)
        (first,) = env.reviews(mr)
        assert first["status"] == "partial", (job.out, first)
        threads = len(env.threads(mr))
        before = _review_prompt(env)
        env.llm.post("/_emu/reset")
        env.scenario(_investigating(GOOD_QUOTE))
        env.hook(mr)
        env.command(mr, "/ai-review retry")
        (again,) = env.wait_reviews_done(mr, attempts=2)
        assert again["attempts"] == 2, again
        steps = [_step(r) for r in env.llm_requests()]
        # the partial review published its findings: they are now the MR's open findings, which triage reads,
        # so triage runs again; the children's answers (keyed by question and commit) are reused
        assert "investigate" not in steps and steps.count("triage") == 1
        assert steps.count("review") >= 1 and _review_prompt(env) == before  # the review runs again
        bodies = [t["notes"][0]["body"] for t in env.threads(mr)]
        assert len(bodies) == len(set(bodies)) and len(bodies) >= threads  # nothing posted twice
    finally:
        env.stop_service()
