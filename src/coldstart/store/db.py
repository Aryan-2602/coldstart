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


def _rebuild_drafts(conn, statuses):
    """Recreate drafts with a new status CHECK (SQLite can't alter one), keeping every row."""
    allowed = ", ".join(f"'{x}'" for x in statuses)
    conn.execute("DROP TABLE IF EXISTS drafts_new")
    conn.execute(f"""CREATE TABLE drafts_new (
        id INTEGER PRIMARY KEY, lead_id INTEGER NOT NULL REFERENCES leads(id), attempt INTEGER NOT NULL,
        subject TEXT, body TEXT, middle TEXT, link_choice TEXT, claims_json TEXT, lint_json TEXT,
        grounding_json TEXT, judge_json TEXT,
        status TEXT NOT NULL CHECK (status IN ({allowed})),
        created_at TEXT NOT NULL, sent_message_id TEXT)""")
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='drafts'").fetchone():
        conn.execute("INSERT INTO drafts_new SELECT id, lead_id, attempt, subject, body, middle, link_choice, "
                     "claims_json, lint_json, grounding_json, judge_json, status, created_at, sent_message_id "
                     "FROM drafts")
        conn.execute("DROP TABLE drafts")
    conn.execute("ALTER TABLE drafts_new RENAME TO drafts")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_drafts_lead ON drafts(lead_id, status)")


def _v4_draft_error_status(conn):
    """drafts.status gains 'error' (a non-retryable API failure)."""
    _rebuild_drafts(conn, ("pending", "approved", "rejected", "sent", "error"))


def _v5_draft_superseded_status(conn):
    """drafts.status gains 'superseded' (an approved draft replaced by `compose --redo`)."""
    _rebuild_drafts(conn, ("pending", "approved", "rejected", "sent", "error", "superseded"))


RESUME_VERSIONS_SQL = """CREATE TABLE IF NOT EXISTS resume_versions (
    id            INTEGER PRIMARY KEY,
    lead_id       INTEGER NOT NULL REFERENCES leads(id),
    status        TEXT NOT NULL CHECK (status IN ('passed', 'rejected', 'error')),
    path          TEXT,
    sha256        TEXT,
    bank_sha256   TEXT NOT NULL,
    selection_json TEXT,
    critic_json   TEXT,
    gaps_json     TEXT,
    created_at    TEXT NOT NULL)"""


def _v6_resume_versions(conn):
    """Component 6: tailored resumes, one row per tailor run (path/sha256 only when it passed)."""
    conn.execute(RESUME_VERSIONS_SQL)


BASE_CHECKS_SQL = """CREATE TABLE IF NOT EXISTS resume_base_checks (
    id              INTEGER PRIMARY KEY,
    template_doc_id TEXT NOT NULL,
    original_sha256 TEXT NOT NULL,
    doc_id          TEXT,
    path            TEXT,
    passed          INTEGER NOT NULL,
    problems_json   TEXT,
    created_at      TEXT NOT NULL)"""


def _v7_gdocs(conn):
    """Google Docs renderer: the rendered copy's doc id, and `resume render-base` results."""
    cols = {r[1] for r in conn.execute("PRAGMA table_info(resume_versions)")}
    if "gdoc_id" not in cols:
        conn.execute("ALTER TABLE resume_versions ADD COLUMN gdoc_id TEXT")
    conn.execute(BASE_CHECKS_SQL)


SOURCING_SQL = ["""CREATE TABLE IF NOT EXISTS prospects (
    id             INTEGER PRIMARY KEY,
    company        TEXT NOT NULL,
    domain         TEXT,
    role_title     TEXT,
    role_url       TEXT,
    source         TEXT NOT NULL CHECK (source IN ('hn', 'ats')),
    score          REAL,
    score_json     TEXT,
    contact_name   TEXT,
    contact_title  TEXT,
    contact_email  TEXT,
    email_source   TEXT,
    email_status   TEXT,
    company_context TEXT,
    status         TEXT NOT NULL CHECK (status IN ('new', 'queued', 'rejected')),
    reject_reason  TEXT,
    found_at       TEXT NOT NULL,
    lead_id        INTEGER REFERENCES leads(id))""",
    """CREATE TABLE IF NOT EXISTS sourcing_credits (
    day TEXT NOT NULL, provider TEXT NOT NULL, used INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (day, provider))""",
    """CREATE TABLE IF NOT EXISTS source_runs (
    id INTEGER PRIMARY KEY, at TEXT NOT NULL, dry_run INTEGER NOT NULL, report_json TEXT NOT NULL)"""]


def _v8_sourcing(conn):
    """Component 7: prospects found by `coldstart source run`, paid-lookup credits per day, run reports."""
    for sql in SOURCING_SQL:
        conn.execute(sql)


MONITOR_SQL = ["""CREATE TABLE IF NOT EXISTS monitored_boards (
    company TEXT PRIMARY KEY, domain TEXT, ats TEXT, board_token TEXT, checked_at TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS monitored_roles (
    url TEXT PRIMARY KEY, company TEXT NOT NULL, title TEXT, lead_id INTEGER REFERENCES leads(id),
    first_seen TEXT NOT NULL)"""]


def _v9_monitored(conn):
    """Component 7: job boards of companies already in the DB, and the roles already noted there."""
    for sql in MONITOR_SQL:
        conn.execute(sql)


ATS_CACHE_SQL = """CREATE TABLE IF NOT EXISTS ats_cache (
    domain TEXT PRIMARY KEY, ats TEXT, token TEXT,
    status TEXT NOT NULL CHECK (status IN ('found', 'none', 'error')), checked_at TEXT NOT NULL)"""


def _v10_ats_cache(conn):
    """Component 7: ATS detection cache (re-check 'none' after 7 days, 'error' after 1)."""
    conn.execute(ATS_CACHE_SQL)


def _v11_prospect_kind(conn):
    """Component 8: prospects keep the recipient kind, so the intake node can queue them later."""
    cols = {r[1] for r in conn.execute("PRAGMA table_info(prospects)")}
    if "recipient_kind" not in cols:
        conn.execute("ALTER TABLE prospects ADD COLUMN recipient_kind TEXT")


SAFEGUARD_SQL = """CREATE TABLE IF NOT EXISTS safeguard_trips (
    day TEXT NOT NULL, kind TEXT NOT NULL, detail TEXT, PRIMARY KEY (day, kind))"""


def _v12_safeguard_trips(conn):
    """Component 9: days the deliverability safeguard reduced the cap (for the dashboard)."""
    conn.execute(SAFEGUARD_SQL)


# version -> migration that brings the DB from version-1 to version
MIGRATIONS = {2: _v2_gmail, 3: _v3_writer, 4: _v4_draft_error_status, 5: _v5_draft_superseded_status,
              6: _v6_resume_versions, 7: _v7_gdocs, 8: _v8_sourcing, 9: _v9_monitored,
              10: _v10_ats_cache, 11: _v11_prospect_kind, 12: _v12_safeguard_trips}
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
