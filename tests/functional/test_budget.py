"""The daily budget, the admin report and the daily housekeeping, Tier 2 (test plan F-BUD, F-API-09, F-HK-01;
plan step 17): the service in its container, some over a database prepared before it starts (test plan §4).
"""

import asyncio
import concurrent.futures
import sqlite3
import subprocess
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx

from ai_review.adapters.state.sqlite import SqliteStateStore
from tests.functional.harness import BOT_TOKEN, GITLAB, REPOS, SANDBOX, Harness
from tests.support import report_data
from tests.unit.engine.test_engine_with_emu import SCENARIO

RESETS = "It resets at 00:00 UTC."


def prepared(rows: Callable[[Path], None]) -> Path:
    """A Tier 2 database with its schema and the given rows, in the shared volume."""
    path = REPOS / "db" / f"ai-review-{uuid.uuid4().hex[:8]}.db"
    path.parent.mkdir(parents=True, exist_ok=True)

    async def create() -> None:
        async with SqliteStateStore(path):
            pass

    asyncio.run(create())
    rows(path)
    path.chmod(0o644)
    return path


def today() -> str:
    return datetime.now(UTC).date().isoformat()  # the budget day while budget.daily.resets_at is 00:00Z


def sql(path: Path, *statements: tuple[str, tuple[object, ...]]) -> None:
    db = sqlite3.connect(path)
    with db:
        for statement, args in statements:
            db.execute(statement, args)
    db.close()


def usage(job: str, tokens_in: int, tokens_out: int, day: str) -> tuple[str, tuple[object, ...]]:
    return (
        "INSERT INTO llm_usage (job_kind, job_id, call_no, step, provider, model, input_tokens, "
        "output_tokens, usage_day, recorded_at) VALUES ('review', ?, 1, 'triage', 'p', 'm', ?, ?, ?, ?)",
        (job, tokens_in, tokens_out, day, f"{day}T00:00:01.000Z"),
    )


# ── the daily budget (F-BUD) ─────────────────────────────────────────────────


def test_f_bud_03_a_used_up_day_starts_no_review(env: Harness) -> None:
    database = prepared(lambda path: sql(path, usage("rev_earlier", 10_000_000, 0, today())))
    env.start_service(database=database)
    try:
        env.scenario(SCENARIO)
        mr = env.mr()
        job = env.submit(mr)
        assert job.code == 2, job.out + job.err
        assert "today's token budget is used up. " + RESETS in job.out
        assert env.llm_requests() == []  # not even the triage call
        (review,) = env.reviews(mr)
        assert review["status"] == "failed" and review["failure"]["kind"] == "daily_budget"
    finally:
        env.stop_service()


def test_f_bud_06_room_to_start_but_not_for_the_reservation(env: Harness) -> None:
    # one token short of the day's limit: room to start (used < limit), never for a reservation — which is
    # capped at the per-review limit, itself at most the daily one (checked when the settings load)
    database = prepared(lambda path: sql(path, usage("rev_earlier", 10_000_000 - 1, 0, today())))
    env.start_service(database=database)
    try:
        env.scenario(SCENARIO)
        mr = env.mr()
        job = env.submit(mr)
        assert job.code == 2, job.out + job.err
        assert RESETS in job.out
        calls = [str(r) for r in env.llm_requests()]
        assert len(calls) == 1 and "Review step: triage" in calls[0]  # only the triage call was made
        (review,) = env.reviews(mr)
        assert review["failure"]["kind"] == "daily_budget" and review["failure"]["step"] == "triage"
    finally:
        env.stop_service()


PER_REVIEW = 60_000, 6_000  # every reservation's output is capped at this: 5 000 x 1.3 is more


def test_f_bud_04_five_reviews_at_once_with_room_for_three(env: Harness) -> None:
    # 3 reservations, and the triage calls (each under 20 000 / 2 000 tokens) of the 2 that are refused
    daily = 3 * PER_REVIEW[0] + 40_000, 3 * PER_REVIEW[1] + 4_000
    defaults = env.defaults(
        budget__per_review__max_input_tokens=PER_REVIEW[0],
        budget__per_review__max_output_tokens=PER_REVIEW[1],
        budget__daily__max_input_tokens=daily[0],
        budget__daily__max_output_tokens=daily[1],
    )
    env.start_service(defaults=defaults)
    try:
        env.scenario({"rules": SCENARIO["rules"] * 5})
        # the reviews that start hold their reservations while the others ask: a review that had already
        # ended would have released its reservation, and a 4th start would then be right, not an overrun
        env.llm_faults(
            {"kind": "slow", "delay_s": 8, "match": {"system_contains": "Review step: review"}, "times": 100}
        )
        mrs = [env.mr() for _ in range(5)]
        with concurrent.futures.ThreadPoolExecutor(5) as pool:
            jobs = list(pool.map(lambda mr: env.submit(mr), mrs))
        reviews = [r for mr in mrs for r in env.reviews(mr)]
        refused = [r for r in reviews if (r["failure"] or {}).get("kind") == "daily_budget"]
        started = [r for r in reviews if r not in refused]
        details = [(j.code, j.out[-300:]) for j in jobs]
        assert (len(started), len(refused)) == (3, 2), details
        assert all(r["failure"]["step"] == "triage" for r in refused)  # refused at the reservation
        report = env.service_api("GET", "/v1/report", params={"from": today(), "to": today()}).json()
        used = report["tokens_total"]
        assert used["input"] <= daily[0] and used["output"] <= daily[1], used  # the day never overran
    finally:
        env.stop_service()


# ── the admin report (F-API-09) ──────────────────────────────────────────────


def test_f_api_09_the_report_matches_the_prepared_data(env: Harness) -> None:
    first, second, other = env.mr(), env.mr(), env.mr()
    real = {
        (report_data.PROJECT, 1): (first.project_id, first.iid),
        (report_data.PROJECT, 2): (second.project_id, second.iid),
        (report_data.PROJECT, 3): (first.project_id, 999),  # published nothing: never read from GitLab
        (report_data.OTHER, 1): (other.project_id, other.iid),
    }
    for key, (project_id, iid) in real.items():
        if key in report_data.NOTE_STATES:  # the summary notes, as the reviewer left them
            posted = httpx.post(
                f"{GITLAB}/api/v4/projects/{project_id}/merge_requests/{iid}/notes",
                headers={"PRIVATE-TOKEN": BOT_TOKEN},
                json={"body": report_data.summary_body(key)},
            )
            assert posted.status_code == 201, posted.text
    env.start_service(database=prepared(lambda path: report_data.insert(path, real)))
    try:
        answer = env.service_api("GET", "/v1/report", params={"from": "2026-10-01", "to": "2026-10-31"})
        assert answer.status_code == 200, answer.text
        assert answer.json() == report_data.EXPECTED
        old = env.service_api("GET", "/v1/report", params={"from": "2020-01-01", "to": "2026-10-31"}).json()
        assert {"findings", "reviews", "tokens_total"} <= {p["part"] for p in old["incomplete"]}
        cli = env.admin("ai-review admin report --from 2026-10-01 --to 2026-10-31")
        assert cli.code == 0 and '"fixed_share_critical_high": 0.67' in cli.out, cli.err
    finally:
        env.stop_service()


# ── daily housekeeping (F-HK-01) ─────────────────────────────────────────────


def _at(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z"


HOUSEKEEPING = """
import asyncio, os, shutil, sqlite3, sys
from datetime import UTC, datetime
from pathlib import Path
from ai_review.adapters.state.sqlite import SqliteStateStore
from ai_review.application.retention import RetentionPolicy, run_housekeeping

shutil.copy(sys.argv[1], "/data/ai-review.db")


async def main() -> None:
    async with SqliteStateStore(Path("/data/ai-review.db")) as store:
        done = await run_housekeeping(store, RetentionPolicy(90, 400, 2), datetime.now(UTC))
    print(dict(done.report.deleted)["reviews"], done.report.folded_usage_rows)


asyncio.run(main())
db = sqlite3.connect("/data/ai-review.db")
print(db.execute("PRAGMA integrity_check").fetchone()[0])
print([r[0] for r in db.execute("SELECT id FROM reviews ORDER BY id")])
print(sorted(os.listdir("/data/backups")))
"""


def test_f_hk_01_housekeeping_cleans_the_services_database_in_its_volume(env: Harness) -> None:
    """What housekeeping does, in the service image with its user and data volume. *When* it runs — at
    budget.daily.resets_at, a missed reset not made up, a failure retried the next day — is tested with a
    fake clock (tests/unit/state/test_retention.py); this test no longer waits for a real reset time (it
    took 2 minutes; changed 2026-12-11)."""
    now = datetime.now(UTC)
    old, recent = now - timedelta(days=500), now - timedelta(days=1)

    def rows(path: Path) -> None:
        review = (
            "INSERT INTO reviews (id, project_id, project_path, mr_iid, head_sha, kind, requested_by, "
            "adapter, model, config_revision, effective_config_json, status, attempt_count, created_at, "
            "updated_at, finished_at) "
            "VALUES (?, 1, 'grp/app', 1, ?, 'full_review', 'dev', 'p', 'm', 1, '{}', 'succeeded', 1, ?, ?, ?)"
        )
        sql(
            path,
            (review, ("rev_old", "a" * 40, _at(old), _at(old), _at(old))),
            (review, ("rev_recent", "b" * 40, _at(recent), _at(recent), _at(recent))),
            usage("rev_old", 100, 10, (now - timedelta(days=95)).date().isoformat()),  # folded into daily
            usage("rev_recent", 200, 20, recent.date().isoformat()),  # kept
        )

    database = prepared(rows)
    volume = f"ai-review-functional-data-{uuid.uuid4().hex[:8]}"
    try:
        done = subprocess.run(
            ["docker", "run", "--rm", *SANDBOX, "-v", f"{env.volume}:/repos:ro", "-v", f"{volume}:/data",
             env.image, "python", "-c", HOUSEKEEPING, str(database)],
            capture_output=True, text=True, check=True,
        )  # fmt: skip
    finally:
        subprocess.run(["docker", "volume", "rm", "-f", volume], capture_output=True, text=True)
    counts, integrity, reviews, backups = done.stdout.splitlines()
    assert counts == "1 1", done.stdout  # one expired review deleted, one usage row folded into daily totals
    assert integrity == "ok", done.stdout
    assert reviews == "['rev_recent']", done.stdout  # the expired review deleted, the recent one kept
    assert f"ai-review-{now.date().isoformat()}.db" in backups, done.stdout
