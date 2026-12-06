"""Lead state machine: the single source of truth for states and transitions.

Cold path:  new -> verified -> sent -> followup_1 -> followup_2 -> no_reply
            (followup_1 -> no_reply directly when only one follow-up is sent)
            any sent-type state -> replied | bounced
Warm path:  awaiting_reply, your_move, rescheduling, interviewing, stalled
            move freely among each other and to closed.

Hard rule: a lead may only enter a sent-type state if its contact has
verified_via set. Enforced here and by a SQLite trigger (schema.sql).
"""
from datetime import date, datetime, timedelta
import json
import sqlite3

# Follow-up timing (days after entering the state until the next action is due)
SENT_WAIT_DAYS = 5         # sent -> followup_1 due
FOLLOWUP_1_WAIT_DAYS = 6   # followup_1 -> followup_2 due
FOLLOWUP_2_WAIT_DAYS = 7   # followup_2 -> no_reply due

NEW, VERIFIED, SENT, FOLLOWUP_1, FOLLOWUP_2 = "new", "verified", "sent", "followup_1", "followup_2"
AWAITING_REPLY, YOUR_MOVE, RESCHEDULING, INTERVIEWING, STALLED = (
    "awaiting_reply", "your_move", "rescheduling", "interviewing", "stalled")
REPLIED, BOUNCED, NO_REPLY, CLOSED = "replied", "bounced", "no_reply", "closed"

STATES = (NEW, VERIFIED, SENT, FOLLOWUP_1, FOLLOWUP_2, AWAITING_REPLY, YOUR_MOVE,
          RESCHEDULING, INTERVIEWING, STALLED, REPLIED, BOUNCED, NO_REPLY, CLOSED)
TERMINAL = frozenset({BOUNCED, NO_REPLY, CLOSED})
SENT_TYPE = frozenset({SENT, FOLLOWUP_1, FOLLOWUP_2})   # gated on verified_via (mirrored in schema.sql)
WARM = frozenset({AWAITING_REPLY, YOUR_MOVE, RESCHEDULING, INTERVIEWING, STALLED})

WAIT_DAYS = {SENT: SENT_WAIT_DAYS, FOLLOWUP_1: FOLLOWUP_1_WAIT_DAYS, FOLLOWUP_2: FOLLOWUP_2_WAIT_DAYS}
DUE_ACTION = {SENT: "followup_1", FOLLOWUP_1: "followup_2", FOLLOWUP_2: "mark no_reply"}

ALLOWED = {
    NEW: {VERIFIED, CLOSED},
    VERIFIED: {SENT, CLOSED},
    SENT: {FOLLOWUP_1, REPLIED, BOUNCED, CLOSED},
    FOLLOWUP_1: {FOLLOWUP_2, NO_REPLY, REPLIED, BOUNCED, CLOSED},   # no_reply: max_followups = 1
    FOLLOWUP_2: {NO_REPLY, REPLIED, BOUNCED, CLOSED},
    REPLIED: WARM | {CLOSED},   # a reply turns a cold lead into a warm conversation
    **{s: (WARM - {s}) | {CLOSED} for s in WARM},
    **{s: set() for s in TERMINAL},
}
assert set(ALLOWED) == set(STATES)


class IllegalTransition(Exception):
    pass


def _now():
    return datetime.now().isoformat(timespec="seconds")


def _as_date(at):
    if at is None:
        return date.today()
    if isinstance(at, datetime):
        return at.date()
    if isinstance(at, date):
        return at
    return date.fromisoformat(str(at)[:10])


def can_transition(old, new):
    return new in ALLOWED.get(old, set())


def _load(conn, lead_id):
    row = conn.execute(
        "SELECT l.id, l.state, l.next_action_at, c.verified_via FROM leads l "
        "LEFT JOIN contacts c ON c.id = l.contact_id WHERE l.id = ?", (lead_id,)).fetchone()
    if row is None:
        raise KeyError(f"no lead with id {lead_id}")
    return row


def _apply(conn, lead, new, at, note, extra):
    if new not in STATES:
        raise IllegalTransition(f"unknown state {new!r}")
    if new in SENT_TYPE and lead["verified_via"] is None:
        raise IllegalTransition(f"lead {lead['id']}: contact is unverified; cannot move to {new}")
    day = _as_date(at)
    if new in WAIT_DAYS:
        next_at = (day + timedelta(days=WAIT_DAYS[new])).isoformat()
    elif new in TERMINAL:
        next_at = None
    else:
        next_at = lead["next_action_at"]
    at_s = at if isinstance(at, str) else (at.isoformat() if at else _now())
    detail = {"from": lead["state"], "to": new, **extra}
    if note:
        detail["note"] = note
    # Inside a caller's open transaction (e.g. a mailbox sync), join it and let the caller
    # commit or roll back; otherwise this transition is its own transaction.
    own_txn = not conn.in_transaction
    if own_txn:
        conn.execute("BEGIN")
    try:
        conn.execute(
            "UPDATE leads SET state=?, next_action_at=?, updated_at=? WHERE id=?",
            (new, next_at, _now(), lead["id"]))
        conn.execute(
            "INSERT INTO events(lead_id, type, at, detail) VALUES (?, 'state_change', ?, ?)",
            (lead["id"], at_s, json.dumps(detail)))
    except sqlite3.IntegrityError as e:   # the trigger is the backstop
        if own_txn:
            conn.rollback()
        raise IllegalTransition(str(e)) from e
    if own_txn:
        conn.commit()


def transition(conn, lead_id, new, *, at=None, note=None):
    """Move a lead to `new`, enforcing the state machine. `at` is a date/ISO string (default now)."""
    lead = _load(conn, lead_id)
    old = lead["state"]
    if old in TERMINAL:
        raise IllegalTransition(f"lead {lead_id} is {old} (terminal); use reopen()")
    if not can_transition(old, new):
        raise IllegalTransition(f"lead {lead_id}: {old} -> {new} is not allowed")
    _apply(conn, lead, new, at, note, {})


def reopen(conn, lead_id, new, *, at=None, note=None):
    """Explicitly move a lead out of a terminal state. The verified gate still applies."""
    lead = _load(conn, lead_id)
    if lead["state"] not in TERMINAL:
        raise IllegalTransition(f"lead {lead_id} is {lead['state']}, not terminal; use transition()")
    if new in TERMINAL:
        raise IllegalTransition("reopen must target a non-terminal state")
    _apply(conn, lead, new, at, note, {"reopen": True})
