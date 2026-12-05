"""CSV importers. Idempotent: keyed on contact email, re-running updates rows and never duplicates.

On re-import, descriptive fields (company, role, notes, thread, mailbox, ...) are refreshed
from the CSV, but state and next_action_at are owned by the DB once a lead exists, so moves
and set-next made through the CLI are not overwritten.
"""
import csv
import json
import re
from datetime import datetime
from pathlib import Path

from . import states as S

RECRUITER_STATUS = {
    "awaiting reply": S.AWAITING_REPLY, "your move": S.YOUR_MOVE, "rescheduling": S.RESCHEDULING,
    "stalled": S.STALLED, "closed": S.CLOSED, "unclear": S.STALLED, "no action": S.STALLED,
    "ignore": S.STALLED,
}
INBOX = {"personal gmail": "personal", "usc": "usc"}
CONTACT_RE = re.compile(r"^\s*(.*?)\s*(?:\((.*)\))?\s*$")
TO_RE = re.compile(r"^To ([^,]+), (.+)$")


def _now():
    return datetime.now().isoformat(timespec="seconds")


def _read_csv(path):
    with open(path, newline="", encoding="utf-8-sig") as f:   # tracker export has a BOM
        return [{k.strip(): (v or "").strip() for k, v in row.items()} for row in csv.DictReader(f)]


def parse_contacts(cell):
    """'Name (Title); Name' -> [(name, title|None), ...]"""
    out = []
    for part in filter(None, (p.strip() for p in cell.split(";"))):
        name, title = CONTACT_RE.match(part).groups()
        out.append((name or None, title or None))
    return out


def _upsert_contact(conn, *, email, company, name, title, trust, verified_via):
    row = conn.execute("SELECT id, verified_via FROM contacts WHERE email = ?", (email,)).fetchone()
    if row is None:
        cur = conn.execute(
            "INSERT INTO contacts(name, title, email, company, trust, verified_via, verified_at) "
            "VALUES (?,?,?,?,?,?,?)",
            (name, title, email, company, trust, verified_via, _now() if verified_via else None))
        return cur.lastrowid
    # never downgrade an existing verification (e.g. a later 'checker' pass)
    conn.execute(
        "UPDATE contacts SET name=?, title=?, company=?, trust=?, "
        "verified_via=COALESCE(verified_via, ?), "
        "verified_at=CASE WHEN verified_via IS NULL THEN ? ELSE verified_at END WHERE id=?",
        (name, title, company, trust, verified_via, _now(), row["id"]))
    return row["id"]


LEAD_FIELDS = ("company", "role", "origin", "mailbox", "thread_ref", "last_activity_at",
               "source", "subject", "highlights", "notes")


def _upsert_lead(conn, contact_id, state, **fields):
    """Returns (lead_id, created)."""
    row = conn.execute("SELECT id FROM leads WHERE contact_id = ?", (contact_id,)).fetchone()
    vals = [fields.get(k) for k in LEAD_FIELDS]
    if row:
        conn.execute(
            f"UPDATE leads SET {', '.join(f'{k}=?' for k in LEAD_FIELDS)}, updated_at=? WHERE id=?",
            (*vals, _now(), row["id"]))
        return row["id"], False
    now = _now()
    cur = conn.execute(
        f"INSERT INTO leads(contact_id, state, {', '.join(LEAD_FIELDS)}, created_at, updated_at) "
        f"VALUES (?, ?, {', '.join('?' * len(LEAD_FIELDS))}, ?, ?)",
        (contact_id, state, *vals, now, now))
    return cur.lastrowid, True


def _event(conn, lead_id, type_, at, **detail):
    conn.execute("INSERT INTO events(lead_id, type, at, detail) VALUES (?,?,?,?)",
                 (lead_id, type_, at, json.dumps(detail) if detail else None))


def import_recruiters(conn, tracker_csv, threads_csv):
    """Warm/agency leads from the recruiter tracker, joined to Gmail thread ids by email."""
    threads = {r["email"].lower(): r for r in _read_csv(threads_csv)}
    stats = {"created": 0, "updated": 0}
    with conn:
        for r in _read_csv(tracker_csv):
            email = r["Email"]
            category = r["Category"].lower()
            status = r["Status"].lower()
            if status not in RECRUITER_STATUS:
                raise ValueError(f"{r['Company']}: unknown status {r['Status']!r}")
            people = parse_contacts(r["Contact"]) or [(None, None)]
            name, title = people[0]
            t = threads.get(email.lower(), {})
            notes = f"Contacts: {r['Contact']}\n{r['Notes']}".strip()
            last = (datetime.strptime(r["Last activity"], "%b %d, %Y").date().isoformat()
                    if r["Last activity"] else None)
            cid = _upsert_contact(conn, email=email, company=r["Company"], name=name, title=title,
                                  trust=category, verified_via="inbound")
            _, created = _upsert_lead(
                conn, cid, RECRUITER_STATUS[status],
                company=r["Company"], role=r["Role"] or None,
                origin="agency" if category == "agency" else "warm",
                mailbox=t.get("mailbox") or INBOX[r["Inbox"].lower()],
                thread_ref=t.get("gmail_thread_ref") or None,
                last_activity_at=last, source="Recruiter Emails Tracker", notes=notes)
            stats["created" if created else "updated"] += 1
    return stats


def _add_suppression(path, email):
    path = Path(path)
    existing = set()
    if path.exists():
        existing = {l.strip().lower() for l in path.read_text().splitlines() if l.strip()}
    if email.lower() not in existing:
        with path.open("a") as f:
            f.write(email.lower() + "\n")


def import_outreach(conn, outreach_csv, bounced_path=None):
    """Cold leads from the outreach tracker. Each is inserted as 'verified' and then
    transitioned to 'sent' (and 'bounced' where noted), so the send gate is exercised."""
    bounced_path = bounced_path or Path(outreach_csv).with_name("bounced.txt")
    stats = {"created": 0, "updated": 0, "bounced": 0}
    for r in _read_csv(outreach_csv):
        email, notes = r["email"], r["notes"]
        name = title = None
        if m := TO_RE.match(notes):
            name, title = m.groups()
        with conn:
            cid = _upsert_contact(conn, email=email, company=r["company"], name=name, title=title,
                                  trust="genuine", verified_via="manual")
            lead_id, created = _upsert_lead(
                conn, cid, S.VERIFIED,
                company=r["company"], origin="cold", mailbox=r["mailbox"],
                last_activity_at=r["sent_on"], source=r["source"] or None,
                subject=r["subject"] or None, highlights=r["highlights"] or None,
                notes=notes or None)
        is_bounce = notes.upper().startswith("BOUNCED")
        if is_bounce:
            _add_suppression(bounced_path, email)
            stats["bounced"] += 1
        if not created:
            stats["updated"] += 1
            continue
        stats["created"] += 1
        sent_on = r["sent_on"]
        S.transition(conn, lead_id, S.SENT, at=sent_on, note="imported from outreach tracker")
        with conn:
            _event(conn, lead_id, "sent", sent_on, subject=r["subject"], to=email)
        if is_bounce:
            S.transition(conn, lead_id, S.BOUNCED, at=sent_on, note=notes)
            with conn:
                _event(conn, lead_id, "bounce", sent_on, reason=notes)
    return stats
