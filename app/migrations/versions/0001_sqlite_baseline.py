"""Adopt unversioned FloatTrip databases without replacing their data."""

from alembic import op
from sqlalchemy import inspect

from app.migrations.legacy import import_legacy_data

revision = "0001"
down_revision = None

# Frozen DDL independent of the application's evolving ORM metadata.
_TABLES = """
CREATE TABLE IF NOT EXISTS users (
    id            TEXT PRIMARY KEY,
    username      TEXT UNIQUE NOT NULL,
    password_hash TEXT NOT NULL,
    created_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS itineraries (
    id                  TEXT PRIMARY KEY,
    user_id             TEXT NOT NULL REFERENCES users(id),
    parent_id           TEXT,
    query               TEXT NOT NULL,
    modification_notes  TEXT,
    destination         TEXT,
    start_date          TEXT,
    end_date            TEXT,
    plan_json           TEXT NOT NULL,
    planner_state_json  TEXT,
    lock_version        INTEGER NOT NULL DEFAULT 1 CHECK(lock_version >= 1),
    created_at          TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS user_profiles (
    user_id              TEXT PRIMARY KEY REFERENCES users(id),
    attraction_prefs     TEXT,
    food_prefs           TEXT,
    habit_prefs          TEXT,
    visited_destinations TEXT,
    updated_at           TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS itinerary_enrichments (
    id                TEXT PRIMARY KEY,
    itinerary_id      TEXT NOT NULL REFERENCES itineraries(id) ON DELETE CASCADE,
    user_id           TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    kind              TEXT NOT NULL CHECK(kind IN ('restaurant','spot_tips')),
    route_fingerprint TEXT NOT NULL,
    payload_json      TEXT NOT NULL,
    created_at        TEXT NOT NULL,
    updated_at        TEXT NOT NULL,
    UNIQUE(itinerary_id, kind, route_fingerprint)
);

CREATE TABLE IF NOT EXISTS optimizer_shadow_runs (
    id                       TEXT PRIMARY KEY,
    itinerary_id             TEXT NOT NULL REFERENCES itineraries(id) ON DELETE CASCADE,
    user_id                  TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    profile_version          TEXT NOT NULL,
    candidate_pool_fingerprint TEXT NOT NULL,
    status                   TEXT NOT NULL CHECK(status IN ('running','succeeded','failed')),
    result_json              TEXT,
    error_text               TEXT,
    first_user_edit_at       TEXT,
    edited_route_fingerprint TEXT,
    created_at               TEXT NOT NULL,
    updated_at               TEXT NOT NULL,
    UNIQUE(itinerary_id, profile_version, candidate_pool_fingerprint)
);

CREATE TABLE IF NOT EXISTS conversations (
    id          TEXT PRIMARY KEY,
    user_id     TEXT NOT NULL REFERENCES users(id),
    title       TEXT NOT NULL DEFAULT '',
    status      TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active','archived')),
    archived_at TEXT,
    last_viewed_at TEXT,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS messages (
    id                   TEXT PRIMARY KEY,
    conversation_id      TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    user_id              TEXT NOT NULL REFERENCES users(id),
    role                 TEXT NOT NULL CHECK(role IN ('user', 'assistant', 'system')),
    content              TEXT NOT NULL,
    artifacts_json       TEXT NOT NULL DEFAULT '[]',
    sequence             INTEGER NOT NULL,
    related_run_id       TEXT,
    related_itinerary_id TEXT,
    created_at           TEXT NOT NULL,
    UNIQUE(conversation_id, sequence)
);

CREATE TABLE IF NOT EXISTS planning_briefs (
    id                       TEXT PRIMARY KEY,
    conversation_id          TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    user_id                  TEXT NOT NULL REFERENCES users(id),
    status                   TEXT NOT NULL CHECK(status IN ('collecting', 'ready', 'submitted', 'discarded')),
    data_json                TEXT NOT NULL,
    missing_fields_json      TEXT NOT NULL DEFAULT '[]',
    submission_snapshot_json TEXT,
    submitted_run_id         TEXT,
    memory_projection_json   TEXT,
    memory_match_status      TEXT NOT NULL DEFAULT 'none',
    memory_match_error_code  TEXT,
    memory_context_fingerprint TEXT,
    memory_matched_at        TEXT,
    created_at               TEXT NOT NULL,
    updated_at               TEXT NOT NULL,
    submitted_at             TEXT
);

CREATE TABLE IF NOT EXISTS runs (
    id                         TEXT PRIMARY KEY,
    user_id                    TEXT NOT NULL REFERENCES users(id),
    conversation_id            TEXT REFERENCES conversations(id) ON DELETE SET NULL,
    kind                       TEXT NOT NULL CHECK(kind IN ('chat', 'travel_plan', 'revision', 'spot_tips')),
    status                     TEXT NOT NULL CHECK(status IN ('queued', 'running', 'waiting_user', 'succeeded', 'failed', 'cancelled')),
    concurrency_key            TEXT NOT NULL,
    request_snapshot_json      TEXT NOT NULL,
    disconnect_policy          TEXT NOT NULL DEFAULT 'continue' CHECK(disconnect_policy IN ('continue', 'cancel')),
    retry_of_run_id             TEXT REFERENCES runs(id),
    result_itinerary_id         TEXT REFERENCES itineraries(id),
    error_public_json           TEXT,
    error_internal              TEXT,
    outstanding_interaction_id  TEXT,
    created_at                  TEXT NOT NULL,
    queued_at                   TEXT NOT NULL,
    started_at                  TEXT,
    finished_at                 TEXT,
    updated_at                  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS run_events (
    id          TEXT PRIMARY KEY,
    run_id      TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    sequence    INTEGER NOT NULL,
    kind        TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    durable     INTEGER NOT NULL DEFAULT 1,
    created_at  TEXT NOT NULL,
    UNIQUE(run_id, sequence)
);

CREATE TABLE IF NOT EXISTS run_interaction_responses (
    run_id         TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    interaction_id TEXT NOT NULL,
    message_id     TEXT REFERENCES messages(id) ON DELETE SET NULL,
    value_json     TEXT NOT NULL,
    created_at     TEXT NOT NULL,
    PRIMARY KEY(run_id, interaction_id)
);

CREATE TABLE IF NOT EXISTS user_memory_states (
    user_id     TEXT PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    revision    INTEGER NOT NULL DEFAULT 0,
    updated_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS memory_facts (
    id                       TEXT PRIMARY KEY,
    user_id                  TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    category                 TEXT NOT NULL CHECK(category IN (
        'attraction_preference','food_preference','dietary_requirement',
        'travel_pace','budget_style','transport_preference',
        'accommodation_preference','schedule_preference','companion_context',
        'accessibility_need','destination_history','other_travel_preference'
    )),
    value_text               TEXT NOT NULL,
    normalized_value         TEXT NOT NULL,
    polarity                 TEXT NOT NULL CHECK(polarity IN ('prefer','avoid','require','fact')),
    scope_type               TEXT NOT NULL CHECK(scope_type IN ('global','destination','companion','destination_companion')),
    scope_key                TEXT NOT NULL DEFAULT '{}',
    status                   TEXT NOT NULL CHECK(status IN ('active','candidate','superseded','deleted')),
    source_kind              TEXT NOT NULL CHECK(source_kind IN ('explicit_chat','inferred_chat','manual','legacy')),
    sensitivity              TEXT NOT NULL DEFAULT 'normal' CHECK(sensitivity IN ('normal','protected')),
    source_conversation_id   TEXT REFERENCES conversations(id) ON DELETE SET NULL,
    evidence_sequences_json TEXT NOT NULL DEFAULT '[]',
    confidence               REAL NOT NULL DEFAULT 1.0,
    supersedes_id            TEXT REFERENCES memory_facts(id),
    fingerprint              TEXT NOT NULL,
    created_at               TEXT NOT NULL,
    updated_at               TEXT NOT NULL,
    deleted_at               TEXT,
    UNIQUE(user_id, fingerprint)
);

CREATE TABLE IF NOT EXISTS conversation_memory_states (
    conversation_id              TEXT PRIMARY KEY REFERENCES conversations(id) ON DELETE CASCADE,
    user_id                      TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    profile_revision             INTEGER NOT NULL DEFAULT 0,
    profile_snapshot_json        TEXT NOT NULL DEFAULT '[]',
    summary_json                 TEXT,
    summarized_through_sequence INTEGER NOT NULL DEFAULT 0,
    summary_count                INTEGER NOT NULL DEFAULT 0,
    estimated_context_tokens     INTEGER NOT NULL DEFAULT 0,
    finalization_status          TEXT NOT NULL DEFAULT 'none' CHECK(finalization_status IN ('none','pending','succeeded','failed')),
    finalized_at                 TEXT,
    last_error_code              TEXT,
    created_at                   TEXT NOT NULL,
    updated_at                   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS memory_extraction_jobs (
    id                  TEXT PRIMARY KEY,
    conversation_id     TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    user_id             TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    kind                TEXT NOT NULL CHECK(kind IN ('pre_summary','archive')),
    from_sequence       INTEGER NOT NULL,
    through_sequence    INTEGER NOT NULL,
    status              TEXT NOT NULL CHECK(status IN ('pending','running','succeeded','failed')),
    attempts            INTEGER NOT NULL DEFAULT 0,
    next_attempt_at     TEXT,
    last_error_code     TEXT,
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL,
    finished_at         TEXT,
    lease_owner         TEXT,
    lease_token         TEXT,
    lease_expires_at    TEXT,
    applied_through_sequence INTEGER NOT NULL DEFAULT 0,
    UNIQUE(conversation_id,kind,from_sequence,through_sequence)
);
"""
_INDEXES = """
CREATE INDEX IF NOT EXISTS idx_conversations_owner_updated
    ON conversations(user_id, updated_at DESC, id DESC);
CREATE INDEX IF NOT EXISTS idx_messages_conversation_sequence
    ON messages(conversation_id, sequence);
CREATE INDEX IF NOT EXISTS idx_briefs_conversation_status
    ON planning_briefs(conversation_id, status, updated_at DESC);
CREATE UNIQUE INDEX IF NOT EXISTS idx_one_active_brief_per_conversation
    ON planning_briefs(conversation_id)
    WHERE status IN ('collecting', 'ready');
CREATE INDEX IF NOT EXISTS idx_runs_queue
    ON runs(status, queued_at, id);
CREATE INDEX IF NOT EXISTS idx_runs_owner_active
    ON runs(user_id, status, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_runs_conversation
    ON runs(conversation_id, created_at, id);
CREATE INDEX IF NOT EXISTS idx_run_events_replay
    ON run_events(run_id, sequence);
CREATE INDEX IF NOT EXISTS idx_run_interaction_message
    ON run_interaction_responses(message_id);
CREATE INDEX IF NOT EXISTS idx_memory_facts_owner_status
    ON memory_facts(user_id,status,updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_memory_facts_scope
    ON memory_facts(user_id,scope_type,normalized_value);
CREATE INDEX IF NOT EXISTS idx_memory_jobs_claim
    ON memory_extraction_jobs(status,next_attempt_at,created_at);
CREATE INDEX IF NOT EXISTS idx_itinerary_enrichments_route
    ON itinerary_enrichments(itinerary_id,kind,route_fingerprint);
CREATE INDEX IF NOT EXISTS idx_optimizer_shadow_itinerary
    ON optimizer_shadow_runs(itinerary_id,profile_version);
"""
_LEGACY_COLUMNS = [
    ("itineraries", "planner_state_json TEXT"),
    ("itineraries", "root_id TEXT"),
    ("itineraries", "version INTEGER NOT NULL DEFAULT 1"),
    ("itineraries", "lock_version INTEGER NOT NULL DEFAULT 1"),
    ("conversations", "status TEXT NOT NULL DEFAULT 'active'"),
    ("conversations", "archived_at TEXT"),
    ("conversations", "last_viewed_at TEXT"),
    ("messages", "artifacts_json TEXT NOT NULL DEFAULT '[]'"),
    ("planning_briefs", "memory_projection_json TEXT"),
    ("planning_briefs", "memory_match_status TEXT NOT NULL DEFAULT 'none'"),
    ("planning_briefs", "memory_match_error_code TEXT"),
    ("planning_briefs", "memory_context_fingerprint TEXT"),
    ("planning_briefs", "memory_matched_at TEXT"),
    ("memory_extraction_jobs", "lease_owner TEXT"),
    ("memory_extraction_jobs", "lease_token TEXT"),
    ("memory_extraction_jobs", "lease_expires_at TEXT"),
    ("memory_extraction_jobs", "applied_through_sequence INTEGER NOT NULL DEFAULT 0"),
]


def upgrade() -> None:
    conn = op.get_bind()
    for ddl in _TABLES.strip().split(";"):
        if ddl.strip():
            conn.exec_driver_sql(ddl)
    inspector = inspect(conn)
    for table, definition in _LEGACY_COLUMNS:
        if definition.split()[0] not in {c["name"] for c in inspector.get_columns(table)}:
            conn.exec_driver_sql(f"ALTER TABLE {table} ADD COLUMN {definition}")

    # SQLite cannot extend an existing CHECK in place. Preserve dependent
    # events and response rows by rebuilding with FK checks deferred to env.py.
    for table in ("runs", "itinerary_enrichments"):
        sql = conn.exec_driver_sql(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (table,)
        ).scalar_one()
        if "spot_tips" in sql:
            continue
        prefix = f"CREATE TABLE IF NOT EXISTS {table} "
        ddl = next(d.strip() for d in _TABLES.split(";") if d.strip().startswith(prefix))
        conn.exec_driver_sql(ddl.replace(prefix, f"CREATE TABLE {table}__new ", 1))
        columns = ", ".join(c["name"] for c in inspector.get_columns(table + "__new"))
        conn.exec_driver_sql(f"INSERT INTO {table}__new ({columns}) SELECT {columns} FROM {table}")
        conn.exec_driver_sql(f"DROP TABLE {table}")
        conn.exec_driver_sql(f"ALTER TABLE {table}__new RENAME TO {table}")

    for ddl in _INDEXES.split(";"):
        if ddl.strip():
            conn.exec_driver_sql(ddl)
    conn.exec_driver_sql(
        "UPDATE conversations SET last_viewed_at=updated_at WHERE last_viewed_at IS NULL"
    )
    import_legacy_data(conn)


def downgrade() -> None:
    raise RuntimeError(
        "The unversioned schema varies by installation. Restore a pre-upgrade backup."
    )
