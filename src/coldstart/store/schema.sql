-- Coldstart leads store: the full current schema (user_version 5), used for fresh DBs.
-- Existing DBs are upgraded by the versioned migrations in db.py. Keep both in sync.
-- Apply with foreign_keys ON (db.connect does this).
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS contacts (
    id           INTEGER PRIMARY KEY,
    name         TEXT,
    title        TEXT,
    email        TEXT NOT NULL UNIQUE COLLATE NOCASE,
    company      TEXT NOT NULL,
    trust        TEXT NOT NULL DEFAULT 'genuine'
                 CHECK (trust IN ('genuine', 'verify', 'fishy', 'agency')),
    verified_via TEXT CHECK (verified_via IN ('checker', 'inbound', 'manual')),
    verified_at  TEXT,
    first_name   TEXT
);

CREATE TABLE IF NOT EXISTS leads (
    id               INTEGER PRIMARY KEY,
    company          TEXT NOT NULL,
    role             TEXT,
    contact_id       INTEGER REFERENCES contacts(id),
    origin           TEXT NOT NULL CHECK (origin IN ('cold', 'warm', 'agency')),
    mailbox          TEXT NOT NULL CHECK (mailbox IN ('personal', 'usc')),
    thread_ref       TEXT,          -- Gmail thread id, e.g. 1882248024732662616 or r-680...
    gmail_thread_id  TEXT,          -- Gmail API (hex) thread id, resolved by `coldstart sync`
    recipient_kind   TEXT,          -- engineer | recruiter | vc | nontech_recruiter (first emails)
    company_context  TEXT,          -- what they build / hire for, quoted by the writer
    state            TEXT NOT NULL, -- valid values live in states.py
    next_action_at   TEXT,          -- ISO date; when Aryan must act next
    last_activity_at TEXT,
    source           TEXT,
    subject          TEXT,
    highlights       TEXT,
    notes            TEXT,
    created_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS events (
    id      INTEGER PRIMARY KEY,
    lead_id INTEGER NOT NULL REFERENCES leads(id),
    type    TEXT NOT NULL CHECK (type IN ('sent', 'followup_sent', 'reply', 'bounce',
                 'auto_reply', 'interview', 'rejection', 'state_change', 'note')),
    at      TEXT NOT NULL,
    detail  TEXT,  -- JSON
    gmail_message_id TEXT UNIQUE   -- never record the same Gmail message twice
);

CREATE TABLE IF NOT EXISTS drafts (
    id              INTEGER PRIMARY KEY,
    lead_id         INTEGER NOT NULL REFERENCES leads(id),
    attempt         INTEGER NOT NULL,
    subject         TEXT,
    body            TEXT,
    middle          TEXT,
    link_choice     TEXT,
    claims_json     TEXT,
    lint_json       TEXT,
    grounding_json  TEXT,
    judge_json      TEXT,
    status          TEXT NOT NULL CHECK (status IN ('pending', 'approved', 'rejected', 'sent', 'error',
                                                    'superseded')),
                    -- error: a non-retryable API failure, not a verdict on the content
                    -- superseded: an approved draft replaced by `compose --redo`
    created_at      TEXT NOT NULL,
    sent_message_id TEXT
);
CREATE INDEX IF NOT EXISTS idx_drafts_lead ON drafts(lead_id, status);

-- outbox of written first emails; every writer attempt is a row
CREATE TABLE IF NOT EXISTS mailboxes (
    name         TEXT PRIMARY KEY CHECK (name IN ('personal', 'usc')),
    address      TEXT,
    last_sync_at TEXT,
    history_id   TEXT
);

-- component 6: tailored resumes (path and sha256 only for status 'passed')
CREATE TABLE IF NOT EXISTS resume_versions (
    id            INTEGER PRIMARY KEY,
    lead_id       INTEGER NOT NULL REFERENCES leads(id),
    status        TEXT NOT NULL CHECK (status IN ('passed', 'rejected', 'error')),
    path          TEXT,
    sha256        TEXT,
    bank_sha256   TEXT NOT NULL,
    selection_json TEXT,
    critic_json   TEXT,
    gaps_json     TEXT,
    created_at    TEXT NOT NULL,
    gdoc_id       TEXT
);
-- `coldstart resume render-base`: the template copied unchanged must match the original PDF
CREATE TABLE IF NOT EXISTS resume_base_checks (
    id              INTEGER PRIMARY KEY,
    template_doc_id TEXT NOT NULL,
    original_sha256 TEXT NOT NULL,
    doc_id          TEXT,
    path            TEXT,
    passed          INTEGER NOT NULL,
    problems_json   TEXT,
    created_at      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_resume_versions_lead ON resume_versions(lead_id, status);

-- component 7: lead sourcing
CREATE TABLE IF NOT EXISTS prospects (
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
    lead_id        INTEGER REFERENCES leads(id),
    recipient_kind TEXT
);
CREATE TABLE IF NOT EXISTS sourcing_credits (
    day TEXT NOT NULL, provider TEXT NOT NULL, used INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (day, provider)
);
-- companies already in the DB: their boards (ATS detection cached) and the roles already noted
CREATE TABLE IF NOT EXISTS monitored_boards (
    company TEXT PRIMARY KEY, domain TEXT, ats TEXT, board_token TEXT, checked_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS monitored_roles (
    url TEXT PRIMARY KEY, company TEXT NOT NULL, title TEXT, lead_id INTEGER REFERENCES leads(id),
    first_seen TEXT NOT NULL
);
-- which public board (if any) a company has: re-check 'none' after 7 days, 'error' after 1
CREATE TABLE IF NOT EXISTS ats_cache (
    domain TEXT PRIMARY KEY, ats TEXT, token TEXT,
    status TEXT NOT NULL CHECK (status IN ('found', 'none', 'error')), checked_at TEXT NOT NULL
);
-- component 9: days the bounce safeguard reduced the daily cap
CREATE TABLE IF NOT EXISTS safeguard_trips (
    day TEXT NOT NULL, kind TEXT NOT NULL, detail TEXT, PRIMARY KEY (day, kind)
);
CREATE TABLE IF NOT EXISTS source_runs (
    id INTEGER PRIMARY KEY, at TEXT NOT NULL, dry_run INTEGER NOT NULL, report_json TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_leads_state_next ON leads(state, next_action_at);
CREATE INDEX IF NOT EXISTS idx_events_lead ON events(lead_id);

-- HARD RULE: nothing enters a sent-type state (states.SENT_TYPE) unless the
-- lead's contact is verified. Raw SQL cannot bypass this.
CREATE TRIGGER IF NOT EXISTS leads_send_gate_update
BEFORE UPDATE OF state ON leads
WHEN NEW.state IN ('sent', 'followup_1', 'followup_2')
 AND (SELECT verified_via FROM contacts WHERE id = NEW.contact_id) IS NULL
BEGIN
    SELECT RAISE(ABORT, 'send gate: contact is not verified');
END;

CREATE TRIGGER IF NOT EXISTS leads_send_gate_insert
BEFORE INSERT ON leads
WHEN NEW.state IN ('sent', 'followup_1', 'followup_2')
 AND (SELECT verified_via FROM contacts WHERE id = NEW.contact_id) IS NULL
BEGIN
    SELECT RAISE(ABORT, 'send gate: contact is not verified');
END;
