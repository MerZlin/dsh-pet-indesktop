-- extracted from crates/pet-store/src/schema.rs (SCHEMA_SQL)
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS acceptances (
    dedup_key              TEXT PRIMARY KEY,
    profile_id             TEXT NOT NULL,
    backend_id             TEXT NOT NULL,
    session_id             TEXT NOT NULL,
    branch_id              TEXT NOT NULL,
    submission_id          TEXT NOT NULL,
    payload_digest         TEXT NOT NULL,
    canonicalization_version TEXT NOT NULL,
    receipt_id             TEXT NOT NULL UNIQUE,
    accepted_sequence      INTEGER NOT NULL UNIQUE,
    accepted_at            TEXT NOT NULL,
    status                 TEXT NOT NULL,
    admitted_event_id      TEXT,
    admitted_at            TEXT
);

CREATE INDEX IF NOT EXISTS acceptances_scope
    ON acceptances (session_id, branch_id, submission_id);

CREATE TABLE IF NOT EXISTS events (
    row_id       INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id   TEXT NOT NULL,
    branch_id    TEXT NOT NULL,
    sequence     INTEGER NOT NULL,
    event_id     TEXT NOT NULL UNIQUE,
    category     TEXT NOT NULL,
    turn_id      TEXT,
    operation_id TEXT,
    recorded_at  TEXT NOT NULL,
    durable_at   TEXT NOT NULL,
    published_at TEXT,
    transaction_id TEXT NOT NULL,
    envelope     TEXT NOT NULL,
    row_digest   TEXT NOT NULL,
    UNIQUE (session_id, branch_id, sequence)
);

CREATE INDEX IF NOT EXISTS events_published
    ON events (session_id, branch_id, sequence, published_at);

CREATE TABLE IF NOT EXISTS operations (
    operation_id TEXT PRIMARY KEY,
    session_id   TEXT NOT NULL,
    branch_id    TEXT NOT NULL,
    turn_id      TEXT NOT NULL,
    state        TEXT NOT NULL,
    updated_at   TEXT NOT NULL,
    detail       TEXT
);

CREATE TABLE IF NOT EXISTS turns (
    turn_id          TEXT PRIMARY KEY,
    session_id       TEXT NOT NULL,
    branch_id        TEXT NOT NULL,
    submission_id    TEXT,
    started_at       TEXT NOT NULL,
    terminal_state   TEXT,
    terminal_event_id TEXT,
    terminal_at      TEXT
);

CREATE TABLE IF NOT EXISTS recovery_audit (
    audit_id   INTEGER PRIMARY KEY AUTOINCREMENT,
    at         TEXT NOT NULL,
    kind       TEXT NOT NULL,
    detail     TEXT NOT NULL
);
