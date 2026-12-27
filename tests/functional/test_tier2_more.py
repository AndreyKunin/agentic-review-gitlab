"""Tier 2 scenarios completing the catalogue (test plan §4.3; plan step 20): the skip label and comments,
which findings get threads when there are more than the limit, a review over its memory limit beside a
healthy one, an unreachable service, the replies to commands."""

from typing import Any

from tests.fixtures.samples import MONOREPO_RULES
from tests.functional.harness import Harness, Mr
from tests.unit.engine.test_engine_with_emu import (
    FIX_SCENARIO,
    QUERY_LINE,
    SCENARIO,
    SQL_LINE,
    finding,
    rule,
    tool,
    verdict,
    verdicts,
)  # fmt: skip

UNREACHABLE = "AI review service is unreachable"


def _gate(env: Harness, mr: Mr) -> str:
    found: str = env.service_api(
        "GET", f"/v1/projects/{mr.project_id}/merge-requests/{mr.iid}/gate", mr=mr
    ).json()["state"]
    return found


# ── F-GATE-18: the skip label stops pipelines, not people ───────────────────


def test_f_gate_18_a_comment_reviews_an_mr_with_the_skip_label(service: Harness) -> None:
    service.scenario(SCENARIO)
    mr = service.mr(labels=["ai-review::skip"])
    service.hook(mr)
    service.command(mr, "/ai-review")
    (review,) = service.wait_reviews_done(mr)
    assert review["status"] == "succeeded" and review["kind"] == "on_demand", review
    assert len(service.threads(mr)) == 2  # the on-demand review ran
    assert _gate(service, mr) == "none"  # and left the gate alone


# ── F-THR-12: which findings get a thread beyond max_inline_comments ─────────

EXPORT_LINES = {5: "try:", 6: "for row in rows:", 7: "stream.write(row)", 8: "except Exception:", 9: "pass"}
MIGRATION = "SQL = 'ALTER TABLE exports ADD COLUMN status TEXT NOT NULL'"
EXPORT, DB, ROUTES = (
    "services/pipeline/export.py",
    "services/pipeline/db.py",
    "services/pipeline/routes/exports.py",
)
MIGRATION_FILE = "services/pipeline/migrations/0002_exports.py"


def _f(
    severity: str, file: str, line: int, title: str, evidence: str, category: str, rule_id: str | None = None
) -> dict[str, Any]:
    found = finding(severity, file, line, title, evidence, category)
    if rule_id:
        found["rule_id"] = rule_id
    return found


EXISTING = [  # the first review: two non-blocking findings, both get threads
    _f("high", DB, 2, "E1 concatenated SQL", SQL_LINE, "security"),
    _f("high", ROUTES, 2, "E2 identity from the query", QUERY_LINE, "correctness"),
]
NEW = [  # the second review: ten more; with max 5 and 2 threads, 3 places are left
    _f("medium", EXPORT, 6, "N09 loop", EXPORT_LINES[6], "performance"),
    _f("high", EXPORT, 5, "N04 try block", EXPORT_LINES[5], "maintainability"),
    _f("medium", DB, 2, "N05 rule on SQL", SQL_LINE, "correctness", "PIPE-2"),
    _f("high", MIGRATION_FILE, 1, "N02 migration", MIGRATION, "security"),
    _f("medium", ROUTES, 2, "N06 query", QUERY_LINE, "security"),
    _f("high", EXPORT, 7, "N01 rule on write", EXPORT_LINES[7], "performance", "PIPE-1"),
    _f("medium", EXPORT, 8, "N07 except", EXPORT_LINES[8], "correctness"),
    _f("medium", MIGRATION_FILE, 1, "N08 compatibility", MIGRATION, "api-compatibility"),
    _f("high", EXPORT, 9, "N03 swallowed", EXPORT_LINES[9], "correctness"),
    _f("medium", EXPORT, 7, "N10 docs", EXPORT_LINES[7], "documentation"),
]
# design §3.6: severity; a project rule first; category in review.focus order (security, correctness,
# api-compatibility), then the rest; then file, line, id
THREADED = {
    "E1 concatenated SQL",
    "E2 identity from the query",
    "N01 rule on write",
    "N02 migration",
    "N03 swallowed",
}
RULES = MONOREPO_RULES + "review:\n  severity_threshold: medium\n  max_inline_comments: 5\n"


def _review(findings: list[dict[str, Any]], checked: list[dict[str, Any]]) -> dict[str, Any]:
    """The review reports ``findings``; the verifier is asked about ``checked`` only — C1… in that order (a
    finding the MR already tracks is decided by code, design §4.3 step 5)."""
    triage = FIX_SCENARIO["rules"][0]
    return {"rules": [
        triage,
        rule("review", tool("submit_review", findings=findings)),
        rule("verify", verdicts(*(verdict(f"C{n}", "confirmed", f["severity"], "Real.")
                                  for n, f in enumerate(checked, start=1)))),
    ]}  # fmt: skip


def _threads_and_rows(service: Harness, new: list[dict[str, Any]]) -> tuple[set[str], list[str]]:
    service.scenario(_review(EXISTING, EXISTING))
    mr = service.mr()
    service.set_rules(mr, RULES)
    service.hook(mr)
    service.command(mr, "/ai-review full")
    service.wait_reviews_done(mr)
    assert len(service.threads(mr)) == 2
    service.llm.post("/_emu/reset")
    service.scenario(_review(EXISTING + new, new))
    service.command(mr, "/ai-review full")
    reviews = service.wait_reviews_done(mr, count=2)
    assert all(r["status"] == "succeeded" for r in reviews), reviews
    bodies = [t["notes"][0]["body"] for t in service.threads(mr)]
    threaded = {f["title"] for f in EXISTING + new if any(f["title"] in body for body in bodies)}
    summary = service.summary(mr) or ""
    table = "\n".join(line for line in summary.splitlines() if line.startswith("|"))  # not the state block
    rows = [f["title"] for f in sorted(NEW, key=lambda f: table.find(f["title"])) if f["title"] in table]
    return threaded, rows


def test_f_thr_12_the_limit_keeps_old_threads_and_orders_new_ones(service: Harness) -> None:
    threaded, rows = _threads_and_rows(service, NEW)
    assert threaded == THREADED
    # the summary table lists every finding: by severity, then category in review.focus order (a project rule
    # counts as a category not listed there: the state block keeps one key), file, line (design §3.6)
    assert rows == [
        "N02 migration",
        "N03 swallowed",
        "N04 try block",
        "N01 rule on write",
        "N06 query",
        "N07 except",
        "N08 compatibility",
        "N05 rule on SQL",
        "N09 loop",
        "N10 docs",
    ]
    again, rows_again = _threads_and_rows(service, list(reversed(NEW)))  # another MR, another order
    assert again == threaded and rows_again == rows


# ── F-FAIL-11: one review over its memory limit, another beside it succeeds ──


def test_f_fail_11_a_review_over_its_memory_limit_stops_and_the_other_succeeds(env: Harness) -> None:
    # a review process starts at ~73 MB (measured, plan step 20); 300 MB of model output takes it over 256 MB
    huge = {"text": "x" * 300_000_000}
    triage, review, check = SCENARIO["rules"]
    first_triage_huge = {**triage, "replies": [huge, *triage["replies"]]}
    env.start_service(defaults=env.defaults(review_process__max_memory_mb=256))
    try:
        env.scenario({"rules": [first_triage_huge, review, check]})
        # The supervisor reads a review's memory once a second (design §4.7). Without the hold, a fast machine
        # took the answer in and dropped it between two reads, and the review ended partial at its output
        # limit (2026-12-25). The last byte waits, so the review holds all the rest until it is stopped.
        env.llm_faults({"kind": "hang_body"})
        greedy, fine = env.mr(), env.mr()
        env.hook(greedy)
        env.hook(fine)
        env.command(greedy, "/ai-review")
        while not env.llm_requests():  # the greedy review has asked first: it gets the huge answer
            pass
        env.command(fine, "/ai-review")
        (stopped,) = env.wait_reviews_done(greedy, timeout_s=300)
        (succeeded,) = env.wait_reviews_done(fine, timeout_s=300)
        assert stopped["status"] == "failed" and stopped["failure"]["kind"] == "memory_limit", stopped
        assert "it exceeded its memory limit" in (env.summary(greedy) or "")
        assert succeeded["status"] == "succeeded", succeeded
    finally:
        env.stop_service()


# ── F-FAIL-14: the service cannot be reached ─────────────────────────────────


def test_f_fail_14_submit_to_an_unreachable_service_exits_2(env: Harness) -> None:
    mr = env.mr()
    job = env.submit(mr, env={"AI_REVIEW_SERVICE_URL": "http://nowhere.invalid:8080"})
    assert job.code == 2, job.out + job.err
    assert UNREACHABLE in job.out and "Your pipeline is not blocked by this." in job.out


# ── F-CMD-11: replies to commands ────────────────────────────────────────────


def _reply_in(env: Harness, mr: Mr, discussion_id: str, body: str, who: str = "dev") -> None:
    comment = {
        "project": mr.project,
        "iid": mr.iid,
        "username": who,
        "body": body,
        "discussion_id": discussion_id,
    }
    env.gitlab.post("/_emu/comments", json=comment).raise_for_status()


def test_f_cmd_11_the_bot_never_writes_into_a_persons_discussion(service: Harness) -> None:
    """User decision 2026-12-20: a command outside the bot's own threads is answered in a note of its own."""
    mr = service.mr()
    service.hook(mr)
    plain = service.command(mr, "/ai-review help", repeat=2)  # delivered twice: answered once
    reply = service.wait_reply(mr, plain["discussion_id"])
    replies = service.bot_replies(mr, plain["discussion_id"])
    assert len(replies) == 1 and f"<!-- ai-review:reply {plain['note_id']} -->" in reply["body"]
    discussion = next(d for d in service.inspect(mr)["discussions"] if d["id"] == plain["discussion_id"])
    assert len(discussion["notes"]) == 1  # the plain comment: no reply in it, so no thread made of it
    person = service.comment(mr, "Should we split this MR?")  # a person's comment, then a command inside it
    _reply_in(service, mr, person, "/ai-review help")
    service.wait_reply(mr, person)
    thread = next(d for d in service.inspect(mr)["discussions"] if d["id"] == person)
    assert all(n["author"]["username"] != "ai-review-bot" for n in thread["notes"])  # nothing written into it
    assert not all(n["resolved"] for n in thread["notes"] if n.get("resolvable"))  # and it stays open
