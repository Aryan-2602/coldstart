"""SQLite connection, schema setup and versioned migrations (stdlib sqlite3, no ORM).

schema.sql is the full current schema and is applied as-is to a fresh DB. An existing DB
is upgraded step by step with MIGRATIONS, tracked in PRAGMA user_version.
"""
import os
import sqlite3
from pathlib import Path

DEFAULT_DB = "data/coldstart.db"
SCHEMA = Path(__file__).with_name("schema.sql")


def _v2_gmail(conn):
    """Component 3: mailboxes table, Gmail thread ids on leads, message ids on events."""
    conn.execute("ALTER TABLE leads ADD COLUMN gmail_thread_id TEXT")
    conn.execute("ALTER TABLE events ADD COLUMN gmail_message_id TEXT")
    # ALTER TABLE can't add a UNIQUE column; a unique index enforces the same thing
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_events_gmail_message_id "
                 "ON events(gmail_message_id)")
    conn.execute("""CREATE TABLE IF NOT EXISTS mailboxes (
        name TEXT PRIMARY KEY CHECK (name IN ('personal', 'usc')),
        address TEXT, last_sync_at TEXT, history_id TEXT)""")


def _v3_writer(conn):
    """Component 5: outbox of written first emails, recipient kind and company context on leads."""
    conn.execute("ALTER TABLE leads ADD COLUMN recipient_kind TEXT")
    conn.execute("ALTER TABLE leads ADD COLUMN company_context TEXT")
    conn.execute("ALTER TABLE contacts ADD COLUMN first_name TEXT")
    # the drafts table and its index come from schema.sql, which init_db re-applies afterwards


def _v4_draft_error_status(conn):
    """drafts.status gains 'error'. SQLite can't alter a CHECK constraint, so rebuild the table."""
    conn.execute("""CREATE TABLE drafts_v4 (
        id INTEGER PRIMARY KEY, lead_id INTEGER NOT NULL REFERENCES leads(id), attempt INTEGER NOT NULL,
        subject TEXT, body TEXT, middle TEXT, link_choice TEXT, claims_json TEXT, lint_json TEXT,
        grounding_json TEXT, judge_json TEXT,
        status TEXT NOT NULL CHECK (status IN ('pending', 'approved', 'rejected', 'sent', 'error')),
        created_at TEXT NOT NULL, sent_message_id TEXT)""")
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='drafts'").fetchone():
        conn.execute("INSERT INTO drafts_v4 SELECT id, lead_id, attempt, subject, body, middle, link_choice, "
                     "claims_json, lint_json, grounding_json, judge_json, status, created_at, sent_message_id "
                     "FROM drafts")
        conn.execute("DROP TABLE drafts")
    conn.execute("ALTER TABLE drafts_v4 RENAME TO drafts")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_drafts_lead ON drafts(lead_id, status)")


# version -> migration that brings the DB from version-1 to version
MIGRATIONS = {2: _v2_gmail, 3: _v3_writer, 4: _v4_draft_error_status}
LATEST = max(MIGRATIONS)


def db_path():
    return os.environ.get("COLDSTART_DB", DEFAULT_DB)


def connect(path=None):
    path = path or db_path()
    if path != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def schema_version(conn):
    return conn.execute("PRAGMA user_version").fetchone()[0]


def init_db(conn):
    has_leads = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='leads'").fetchone()
    if not has_leads:
        conn.executescript(SCHEMA.read_text())
        conn.execute(f"PRAGMA user_version = {LATEST}")
        return conn
    version = schema_version(conn) or 1   # component 2 DBs predate user_version
    for v in range(version + 1, LATEST + 1):
        with conn:
            MIGRATIONS[v](conn)
            conn.execute(f"PRAGMA user_version = {v}")
    conn.executescript(SCHEMA.read_text())  # idempotent: picks up new indexes/triggers
    return conn
