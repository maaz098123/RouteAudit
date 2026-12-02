"""
RouteAudit - Day 2: the database.

Every call that goes through the proxy is saved as one row in the "calls" table,
in a single file called routeaudit.db. Column design by Maaz.
"""

import sqlite3
import threading
from contextlib import contextmanager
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
    task_type          TEXT,               -- x-task-type header: groups quality results, e.g. "triage"
    replay_allowed     INTEGER,            -- 0 if the app sent x-routeaudit-replay: deny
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

# Things that happen to a task LATER (problem doc feature 4), reported by the app:
# "ticket_reopened", "commit_reverted", ... A task can get several.
CREATE_SIGNALS_TABLE = """
CREATE TABLE IF NOT EXISTS task_signals (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id      TEXT NOT NULL,
    signal       TEXT NOT NULL,
    bad          INTEGER NOT NULL,   -- 1 = a sign the answer was worse (reopened), 0 = a good sign
    reported_at  TEXT NOT NULL
);
"""

# Shadow sampling results (scripts/shadow.py), one row per call it has looked at.
# Written by the offline side only; the proxy never touches it. See docs/ARCHITECTURE.md.
CREATE_SHADOW_TABLE = """
CREATE TABLE IF NOT EXISTS shadow_results (
    call_id          INTEGER PRIMARY KEY,   -- calls.id
    status           TEXT NOT NULL CHECK (status IN ('scored', 'failed', 'excluded')),
    reason           TEXT,                  -- why excluded, or the error if failed
    reference_model  TEXT,                  -- model the reference provider says answered
    reference_answer TEXT,
    scorer           TEXT,                  -- json_valid | exact_match | judge
    verdict          TEXT CHECK (verdict IN ('as_good', 'better', 'worse', 'uncertain')),
    audit_cost_usd   REAL,                  -- replay + judge spend for this call
    created_at       TEXT NOT NULL
);
"""

# Columns added after the first version. Databases created before them get them via ALTER TABLE.
ADDED_COLUMNS = {"task_id": "TEXT", "attempt": "INTEGER", "task_type": "TEXT", "replay_allowed": "INTEGER"}


_open = None  # (path, connection): reused, because opening one per write costs ~9 ms
_lock = threading.Lock()


@contextmanager
def connect():
    """
    The shared connection, inside a transaction (commit on success, rollback on error).

    Writes happen on every proxied call, so they must be fast: one long-lived connection with
    WAL mode + synchronous=NORMAL makes a write ~0.3 ms instead of ~8 ms. Nothing is lost if
    the app crashes; an OS crash or power cut can lose the last few rows, never corrupt the file.
    """
    global _open
    with _lock:
        if _open is None or _open[0] != DB_PATH:  # DB_PATH changes in tests
            conn = sqlite3.connect(DB_PATH, check_same_thread=False)
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            _open = (DB_PATH, conn)
        with _open[1] as conn:
            yield conn


def init_db():
    """Create the tables if they don't exist yet, and add any newer columns to an old database."""
    with connect() as conn:
        conn.execute(CREATE_CALLS_TABLE)
        conn.execute(CREATE_OUTCOMES_TABLE)
        conn.execute(CREATE_SHADOW_TABLE)
        conn.execute(CREATE_SIGNALS_TABLE)
        existing = {row[1] for row in conn.execute("PRAGMA table_info(calls)")}
        for name, sql_type in ADDED_COLUMNS.items():
            if name not in existing:
                conn.execute(f"ALTER TABLE calls ADD COLUMN {name} {sql_type}")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_calls_task_id ON calls (task_id)")


def save_outcome(task_id: str, outcome: str) -> bool:
    """Record how a task ended (reporting again overwrites). False if no calls were logged for it."""
    with connect() as conn:
        if not conn.execute("SELECT 1 FROM calls WHERE task_id = ? LIMIT 1", (task_id,)).fetchone():
            return False
        conn.execute(
            "INSERT OR REPLACE INTO task_outcomes (task_id, outcome, reported_at) VALUES (?, ?, ?)",
            (task_id, outcome, datetime.now().isoformat()),
        )
    return True


def save_signal(task_id: str, signal: str, bad: bool) -> bool:
    """Record something that happened to a task later. False if no calls were logged for it."""
    with connect() as conn:
        if not conn.execute("SELECT 1 FROM calls WHERE task_id = ? LIMIT 1", (task_id,)).fetchone():
            return False
        conn.execute(
            "INSERT INTO task_signals (task_id, signal, bad, reported_at) VALUES (?, ?, ?, ?)",
            (task_id, signal, int(bad), datetime.now().isoformat()),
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
    with connect() as conn:
        conn.execute(sql, list(row.values()))