"""Numbered SQLite migrations (design §4.8).

The database's version is ``PRAGMA user_version``. At start-up every migration above it is applied, in one
transaction, after a backup copy of the file is taken (``adapters/state/sqlite.py``). Migrations are never
edited once released: a change to the schema is a new migration. Version 1 is the schema of design §4.8 —
``tests/unit/state/test_schema.py`` keeps the two equal.
"""

import sqlite3
from dataclasses import dataclass


@dataclass(frozen=True)
class Migration:
    version: int
    sql: str  # several statements; split with split_statements()


def split_statements(sql: str) -> list[str]:
    """Complete SQL statements in ``sql``, in order (comments kept inside the statement they precede)."""
    statements, current = [], ""
    for line in sql.splitlines(keepends=True):
        current += line
        if sqlite3.complete_statement(current):
            statements.append(current.strip())
            current = ""
    if current.strip() and not all(
        row.strip().startswith("--") or not row.strip() for row in current.splitlines()
    ):
        raise ValueError(f"incomplete SQL statement at the end: {current.strip()[:80]!r}")
    return statements


V1_SCHEMA = """
-- Configuration history. The file of each revision is /data/config/revisions/<revision>.yaml.
CREATE TABLE config_revisions (
    revision        INTEGER PRIMARY KEY,
    status          TEXT    NOT NULL CHECK (status IN ('pending', 'active', 'rejected', 'superseded')),
    content_sha256  TEXT    NOT NULL,
    summary         TEXT    NOT NULL DEFAULT '',          -- human-readable diff summary
    submitted_by    TEXT    NOT NULL,                     -- GitLab username, or 'seed'
    submitted_at    TEXT    NOT NULL,
    applied_at      TEXT,
    error_json      TEXT    CHECK (error_json IS NULL OR json_valid(error_json))
);
CREATE UNIQUE INDEX config_revisions_one_active  ON config_revisions (status) WHERE status = 'active';
CREATE UNIQUE INDEX config_revisions_one_pending ON config_revisions (status) WHERE status = 'pending';

-- One review of one MR at one commit.
CREATE TABLE reviews (
    id                     TEXT    PRIMARY KEY,           -- 'rev_' + ULID
    project_id             INTEGER NOT NULL,
    project_path           TEXT    NOT NULL,
    mr_iid                 INTEGER NOT NULL,
    head_sha               TEXT    NOT NULL,              -- the commit reviewed; never changes
    base_sha               TEXT,
    start_sha              TEXT,
    range_from_sha         TEXT,                          -- NULL = full review from the merge base
    pipeline_project_id    INTEGER,                       -- the pipeline whose analyser reports each attempt
    pipeline_id            INTEGER,                       -- reads from GitLab (never stored, §3.7); NULL: none
    kind                   TEXT    NOT NULL CHECK (kind IN ('full_review', 're_review', 'on_demand', 'on_demand_full')),
    requested_by           TEXT    NOT NULL,              -- 'gate_check:<id>', or the GitLab username
    adapter                TEXT    NOT NULL,              -- adapter and model used, for the record
    model                  TEXT    NOT NULL,
    config_revision        INTEGER NOT NULL REFERENCES config_revisions (revision),
    effective_config_json  TEXT    NOT NULL CHECK (json_valid(effective_config_json)),
    status                 TEXT    NOT NULL CHECK (status IN ('queued', 'running', 'succeeded', 'partial', 'failed', 'superseded')),
    verdict                TEXT    CHECK (verdict IN ('passed', 'commented', 'blocked', 'skipped', 'partial', 'error')),
    failure_json           TEXT    CHECK (failure_json IS NULL OR json_valid(failure_json)),
    result_json            TEXT    CHECK (result_json IS NULL OR json_valid(result_json)),  -- counts, scope, note URL
    attempt_count          INTEGER NOT NULL DEFAULT 0,
    cancel_requested       INTEGER NOT NULL DEFAULT 0 CHECK (cancel_requested IN (0, 1)),
    next_trigger           TEXT    CHECK (next_trigger IN ('gate_check', 'manual_job', 'comment', 'admin', 'restart')),
                                                          -- what the next attempt is for; set while queued
    next_requested_by      TEXT,
    created_at             TEXT    NOT NULL,
    updated_at             TEXT    NOT NULL,
    finished_at            TEXT
);
-- Isolation: at most one active review per MR.
CREATE UNIQUE INDEX reviews_one_active_per_mr ON reviews (project_id, mr_iid) WHERE status IN ('queued', 'running');
CREATE INDEX reviews_by_mr    ON reviews (project_id, mr_iid, created_at DESC);
CREATE INDEX reviews_queue    ON reviews (created_at) WHERE status = 'queued';
CREATE INDEX reviews_finished ON reviews (finished_at);

-- Each run of a review: the first run, retries, and resumptions after a restart.
CREATE TABLE review_attempts (
    review_id     TEXT    NOT NULL REFERENCES reviews (id) ON DELETE CASCADE,
    attempt_no    INTEGER NOT NULL,
    trigger       TEXT    NOT NULL CHECK (trigger IN ('gate_check', 'manual_job', 'comment', 'admin', 'restart')),
    requested_by  TEXT    NOT NULL,
    started_at    TEXT    NOT NULL,
    finished_at   TEXT,
    outcome       TEXT    CHECK (outcome IN ('succeeded', 'partial', 'failed', 'superseded', 'interrupted')),
    failure_json  TEXT    CHECK (failure_json IS NULL OR json_valid(failure_json)),
    PRIMARY KEY (review_id, attempt_no)
);

-- Saved output of each step; batch_review and verify have one row per part.
CREATE TABLE review_steps (
    review_id     TEXT    NOT NULL REFERENCES reviews (id) ON DELETE CASCADE,
    step          TEXT    NOT NULL CHECK (step IN ('prepare', 'scope', 'plan', 'batch_review', 'cross_component',
                                                    'verify', 'summarise', 'publish')),
    part_no       INTEGER NOT NULL DEFAULT 0,             -- batch number, verify group; 0 for single-part steps
    attempt_no    INTEGER NOT NULL,                       -- attempt that produced this row
    status        TEXT    NOT NULL CHECK (status IN ('running', 'succeeded', 'failed')),
    input_digest  TEXT    NOT NULL,                       -- output is reused only if the inputs still hash the same
    output_json   TEXT    CHECK (output_json IS NULL OR json_valid(output_json)),
    error_json    TEXT    CHECK (error_json IS NULL OR json_valid(error_json)),
    started_at    TEXT    NOT NULL,
    finished_at   TEXT,
    PRIMARY KEY (review_id, step, part_no)
);

-- Findings, from candidate to published.
CREATE TABLE review_findings (
    review_id        TEXT    NOT NULL REFERENCES reviews (id) ON DELETE CASCADE,
    finding_id       TEXT    NOT NULL,                    -- fingerprint, e.g. 'F-1295bbfd'
    severity         TEXT    NOT NULL CHECK (severity IN ('critical', 'high', 'medium', 'low')),
    category         TEXT    NOT NULL,
    component        TEXT,
    file_path        TEXT    NOT NULL,
    line             INTEGER,
    title            TEXT    NOT NULL,
    state            TEXT    NOT NULL CHECK (state IN ('candidate', 'confirmed', 'rejected', 'published')),
    rejected_reason  TEXT,
    discussion_id    TEXT,                                -- GitLab discussion once published
    body_json        TEXT    NOT NULL CHECK (json_valid(body_json)),  -- the full finding (§5.6)
    PRIMARY KEY (review_id, finding_id)
);
CREATE INDEX review_findings_by_state ON review_findings (review_id, state);

-- One row per pipeline job's request.
CREATE TABLE gate_checks (
    id             TEXT    PRIMARY KEY,                  -- 'gc_' + ULID
    project_id     INTEGER NOT NULL,
    mr_iid         INTEGER NOT NULL,
    head_sha       TEXT    NOT NULL,
    pipeline_id    INTEGER NOT NULL,
    pipeline_project_id INTEGER NOT NULL,                -- where the pipeline ran (a fork MR's: the fork)
    job_id         INTEGER NOT NULL,
    decision       TEXT    CHECK (decision IN ('not_needed', 'draft', 'fork', 'disabled', 'skipped', 'superseded', 'reused', 'full_review', 're_review')),
                                                         -- NULL while the check waits for its turn (§4.7)
    review_id      TEXT    REFERENCES reviews (id) ON DELETE SET NULL,
    status         TEXT    NOT NULL CHECK (status IN ('waiting', 'finished')),
    outcome        TEXT    CHECK (outcome IN ('pass', 'block', 'error')),
    message_id     TEXT,                                 -- user message of a check that ended at once (§6)
    failure_json   TEXT    CHECK (failure_json IS NULL OR json_valid(failure_json)),
    created_at     TEXT    NOT NULL,
    finished_at    TEXT
);
CREATE INDEX gate_checks_by_commit ON gate_checks (project_id, mr_iid, head_sha, created_at DESC);
CREATE INDEX gate_checks_waiting   ON gate_checks (project_id, mr_iid, created_at) WHERE status = 'waiting';   -- FIFO per MR

-- '/ai-review ask' requests. The question text is not stored: it stays in GitLab (note_id).
CREATE TABLE questions (
    id              TEXT    PRIMARY KEY,                  -- 'q_' + ULID
    project_id      INTEGER NOT NULL,
    mr_iid          INTEGER NOT NULL,
    discussion_id   TEXT    NOT NULL,
    note_id         INTEGER NOT NULL UNIQUE,              -- the comment that asked; one question per comment
    asked_by        TEXT    NOT NULL,
    status          TEXT    NOT NULL CHECK (status IN ('queued', 'running', 'answered', 'failed')),
    answer_note_id  INTEGER,
    failure_json    TEXT    CHECK (failure_json IS NULL OR json_valid(failure_json)),
    created_at      TEXT    NOT NULL,
    finished_at     TEXT
);
CREATE INDEX questions_queue ON questions (created_at) WHERE status = 'queued';

-- Tokens per LLM call.
CREATE TABLE llm_usage (
    id                   INTEGER PRIMARY KEY,
    job_kind             TEXT    NOT NULL CHECK (job_kind IN ('review', 'question')),
    job_id               TEXT    NOT NULL,
    attempt_no           INTEGER NOT NULL DEFAULT 1,
    call_no              INTEGER NOT NULL,
    step                 TEXT    NOT NULL,
    part_no              INTEGER NOT NULL DEFAULT 0,
    provider             TEXT    NOT NULL,
    model                TEXT    NOT NULL,
    input_tokens         INTEGER NOT NULL CHECK (input_tokens >= 0),
    cached_input_tokens  INTEGER NOT NULL DEFAULT 0 CHECK (cached_input_tokens >= 0),
    output_tokens        INTEGER NOT NULL CHECK (output_tokens >= 0),
    latency_ms           INTEGER,
    provider_request_id  TEXT,
    usage_day            TEXT    NOT NULL,                -- 'YYYY-MM-DD' of the budget day (budget.daily.resets_at)
    recorded_at          TEXT    NOT NULL,
    UNIQUE (job_kind, job_id, attempt_no, call_no)        -- re-entrancy: a call is counted once
);
CREATE INDEX llm_usage_by_day ON llm_usage (usage_day);
CREATE INDEX llm_usage_by_job ON llm_usage (job_kind, job_id);

-- Daily totals kept after per-call rows are purged.
CREATE TABLE usage_daily (
    usage_day            TEXT    NOT NULL,
    provider             TEXT    NOT NULL,
    model                TEXT    NOT NULL,
    calls                INTEGER NOT NULL,
    input_tokens         INTEGER NOT NULL,
    cached_input_tokens  INTEGER NOT NULL,
    output_tokens        INTEGER NOT NULL,
    PRIMARY KEY (usage_day, provider, model)
);

-- Tokens reserved by running attempts (§4.4).
CREATE TABLE budget_reservations (
    job_kind                TEXT    NOT NULL CHECK (job_kind IN ('review', 'question')),
    job_id                  TEXT    NOT NULL,
    attempt_no              INTEGER NOT NULL,
    usage_day               TEXT    NOT NULL,
    reserved_input_tokens   INTEGER NOT NULL CHECK (reserved_input_tokens >= 0),
    reserved_output_tokens  INTEGER NOT NULL CHECK (reserved_output_tokens >= 0),
    created_at              TEXT    NOT NULL,
    PRIMARY KEY (job_kind, job_id, attempt_no)
);

-- Replays of POST requests with the same Idempotency-Key.
CREATE TABLE idempotency_keys (
    caller          TEXT    NOT NULL,                     -- 'project:4211' or 'admin:<username>'
    key             TEXT    NOT NULL,
    request_sha256  TEXT    NOT NULL,                     -- same key + different body → 422
    resource_type   TEXT    NOT NULL,
    resource_id     TEXT    NOT NULL,
    status_code     INTEGER NOT NULL,
    created_at      TEXT    NOT NULL,
    expires_at      TEXT    NOT NULL,
    PRIMARY KEY (caller, key)
);
CREATE INDEX idempotency_keys_expiry ON idempotency_keys (expires_at);

-- Webhook deliveries (GitLab's X-Gitlab-Event-UUID). A comment is not copied: the row points at it, and it is
-- read from GitLab when it is handled — again after a restart or a GitLab outage while it is 'pending'.
CREATE TABLE gitlab_events (
    event_uuid     TEXT    PRIMARY KEY,
    event_kind     TEXT    NOT NULL,
    project_id     INTEGER,
    mr_iid         INTEGER,
    discussion_id  TEXT,                                  -- the comment's thread, for the reply
    note_id        INTEGER,                               -- the comment itself
    outcome        TEXT    NOT NULL CHECK (outcome IN ('pending', 'queued', 'ignored', 'rejected')),
    job_id         TEXT,
    received_at    TEXT    NOT NULL,
    handled_at     TEXT
);
CREATE INDEX gitlab_events_received ON gitlab_events (received_at);
CREATE INDEX gitlab_events_pending  ON gitlab_events (received_at) WHERE outcome = 'pending';
"""

# Version 2 (plan R2): the redesigned engine's step names (design §4.3). SQLite cannot change a CHECK
# constraint, so the table is rebuilt; saved steps are copied. The previous engine's names stay valid until it is
# removed (plan R6), so a review interrupted across the upgrade still resumes.
V2_STEP_NAMES = """
CREATE TABLE review_steps_v2 (
    review_id     TEXT    NOT NULL REFERENCES reviews (id) ON DELETE CASCADE,
    step          TEXT    NOT NULL CHECK (step IN ('prepare', 'scope', 'plan', 'batch_review', 'cross_component',
                                                    'verify', 'summarise', 'publish',
                                                    'filter', 'triage', 'context', 'review', 'investigate')),
    part_no       INTEGER NOT NULL DEFAULT 0,             -- batch number, verify group, child agent; 0 for single-part
    attempt_no    INTEGER NOT NULL,                       -- attempt that produced this row
    status        TEXT    NOT NULL CHECK (status IN ('running', 'succeeded', 'failed')),
    input_digest  TEXT    NOT NULL,                       -- output is reused only if the inputs still hash the same
    output_json   TEXT    CHECK (output_json IS NULL OR json_valid(output_json)),
    error_json    TEXT    CHECK (error_json IS NULL OR json_valid(error_json)),
    started_at    TEXT    NOT NULL,
    finished_at   TEXT,
    PRIMARY KEY (review_id, step, part_no)
);
INSERT INTO review_steps_v2 (review_id, step, part_no, attempt_no, status, input_digest, output_json, error_json,
                             started_at, finished_at)
    SELECT review_id, step, part_no, attempt_no, status, input_digest, output_json, error_json, started_at,
           finished_at
    FROM review_steps;
DROP TABLE review_steps;
ALTER TABLE review_steps_v2 RENAME TO review_steps;
"""

# Version 3 (plan R6): the previous engine is gone, so are its step names. Its saved steps are deleted — the new
# engine cannot resume them; such a review runs again from the start. prepare, verify and publish stay.
V3_PREVIOUS_ENGINE_REMOVED = """
CREATE TABLE review_steps_v3 (
    review_id     TEXT    NOT NULL REFERENCES reviews (id) ON DELETE CASCADE,
    step          TEXT    NOT NULL CHECK (step IN ('prepare', 'filter', 'triage', 'context', 'review', 'investigate',
                                                    'verify', 'publish')),
    part_no       INTEGER NOT NULL DEFAULT 0,             -- verify group or child agent; 0 for single-part steps
    attempt_no    INTEGER NOT NULL,                       -- attempt that produced this row
    status        TEXT    NOT NULL CHECK (status IN ('running', 'succeeded', 'failed')),
    input_digest  TEXT    NOT NULL,                       -- output is reused only if the inputs still hash the same
    output_json   TEXT    CHECK (output_json IS NULL OR json_valid(output_json)),
    error_json    TEXT    CHECK (error_json IS NULL OR json_valid(error_json)),
    started_at    TEXT    NOT NULL,
    finished_at   TEXT,
    PRIMARY KEY (review_id, step, part_no)
);
INSERT INTO review_steps_v3 (review_id, step, part_no, attempt_no, status, input_digest, output_json, error_json,
                             started_at, finished_at)
    SELECT review_id, step, part_no, attempt_no, status, input_digest, output_json, error_json, started_at,
           finished_at
    FROM review_steps
    WHERE step NOT IN ('scope', 'plan', 'batch_review', 'cross_component', 'summarise');
DROP TABLE review_steps;
ALTER TABLE review_steps_v3 RENAME TO review_steps;
"""

# Version 4 (plan T7): Tier 3's version and lease of each MR (design §4.7). Exactly one row per MR, never deleted:
# the lease is the row's two lease columns, so the row itself is the MR's mutual exclusion.
V4_MR_VERSIONS = """
CREATE TABLE mr_versions (
    project_id      INTEGER NOT NULL,
    mr_iid          INTEGER NOT NULL,
    version         INTEGER NOT NULL DEFAULT 0,           -- goes up with every write to the MR in GitLab
    lease_owner     TEXT,                                 -- the change that holds the lease; NULL: free
    lease_taken_at  TEXT,                                 -- set and refreshed by the holder; NULL: free
    PRIMARY KEY (project_id, mr_iid),
    CHECK ((lease_owner IS NULL) = (lease_taken_at IS NULL))
) WITHOUT ROWID;
"""

MIGRATIONS: tuple[Migration, ...] = (
    Migration(1, V1_SCHEMA),
    Migration(2, V2_STEP_NAMES),
    Migration(3, V3_PREVIOUS_ENGINE_REMOVED),
    Migration(4, V4_MR_VERSIONS),
)
LATEST_VERSION = MIGRATIONS[-1].version
