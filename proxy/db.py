"""
RouteAudit - Day 2: the database.

Every call that goes through the proxy is saved as one row in the "calls" table,
in a single file called routeaudit.db. Column design by Maaz.
"""

import sqlite3
from datetime import datetime

DB_PATH = "routeaudit.db"

CREATE_CALLS_TABLE = """
CREATE TABLE IF NOT EXISTS calls (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp          TEXT NOT NULL,      -- when the call happened, e.g. 2026-11-17T14:19:00
    router             TEXT NOT NULL,      -- "openrouter", "tokenless", ...
    session_id         TEXT,               -- groups the turns of one conversation
    task_id            TEXT,               -- x-task-id header: groups the calls of one task
    attempt            INTEGER,            -- x-attempt header: 1, 2, ... (retries of the task)
    caller_id          TEXT,               -- which app/user sent it
    requested_model    TEXT,               -- what the app asked for, e.g. openrouter/auto
    model_used         TEXT,               -- what the router actually picked
    status_code        INTEGER,            -- 200, 404, 429, ...
    duration_ms        INTEGER,            -- how long the call took
    prompt_tokens      INTEGER,
    completion_tokens  INTEGER,
    cached_tokens      INTEGER,            -- cache-break detector watches this
    reasoning_tokens   INTEGER,            -- hidden "thinking" tokens
    cost_usd           REAL,               -- REAL, so $0.0015 isn't saved as 0
    prompt_hash        TEXT,               -- fingerprint of the question, to detect retries
    request_body       TEXT,               -- full JSON sent (for shadow sampling later)
    response_body      TEXT,               -- full JSON received
    error_message      TEXT                -- why it failed, if it did
);
"""

# How each task ended, reported by the app. A task with no row here is still "open".
CREATE_OUTCOMES_TABLE = """
CREATE TABLE IF NOT EXISTS task_outcomes (
    task_id      TEXT PRIMARY KEY,
    outcome      TEXT NOT NULL CHECK (outcome IN ('success', 'failed', 'abandoned')),
    reported_at  TEXT NOT NULL
);
"""

# Columns added after the first version. Databases created before them get them via ALTER TABLE.
ADDED_COLUMNS = {"task_id": "TEXT", "attempt": "INTEGER"}


def init_db():
    """Create the tables if they don't exist yet, and add any newer columns to an old database."""
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(CREATE_CALLS_TABLE)
        conn.execute(CREATE_OUTCOMES_TABLE)
        existing = {row[1] for row in conn.execute("PRAGMA table_info(calls)")}
        for name, sql_type in ADDED_COLUMNS.items():
            if name not in existing:
                conn.execute(f"ALTER TABLE calls ADD COLUMN {name} {sql_type}")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_calls_task_id ON calls (task_id)")


def save_outcome(task_id: str, outcome: str) -> bool:
    """Record how a task ended (reporting again overwrites). False if no calls were logged for it."""
    with sqlite3.connect(DB_PATH) as conn:
        if not conn.execute("SELECT 1 FROM calls WHERE task_id = ? LIMIT 1", (task_id,)).fetchone():
            return False
        conn.execute(
            "INSERT OR REPLACE INTO task_outcomes (task_id, outcome, reported_at) VALUES (?, ?, ?)",
            (task_id, outcome, datetime.now().isoformat()),
        )
    return True


def save_call(row: dict):
    """
    Save one call. `row` is a dict whose keys are column names, e.g.
    {"timestamp": "...", "router": "openrouter", "model_used": "...", ...}
    Columns you leave out are stored as empty (NULL).
    """
    columns = ", ".join(row.keys())
    placeholders = ", ".join("?" for _ in row)   # "?" keeps it safe from SQL injection
    sql = f"INSERT INTO calls ({columns}) VALUES ({placeholders})"
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(sql, list(row.values()))