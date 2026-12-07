"""`coldstart queue add --csv FILE`: take Apollo exports into the store as cold `verified` leads.

Columns: name, first_name, title, company, email, email_status, recipient_kind, company_context,
source, notes. A row is refused (with the reason) unless:
  - email_status is 'verified' (Apollo / Crustdata; never unverified/extrapolated/guessed), or
    'published' with an email_source URL (the address is literally on that page / posting)
  - recipient_kind is engineer | recruiter | vc | nontech_recruiter (blank = recruiter)
  - no [exclude] rule matches its email, domain or name
  - the address (dot-insensitive) isn't already in the DB
  - nobody at the company was emailed in the last company_cooldown_days
  - the component 1 checker says SEND (then the contact is verified_via='checker')
"""
import csv
import json
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path

from . import addresses
from .followup.select import excluded
from .verify import checker
from .writer.assemble import KINDS


@dataclass
class Intake:
    row: int
    email: str
    company: str
    lead_id: int = None
    reason: str = None

    @property
    def ok(self):
        return self.lead_id is not None


def default_checker(suppress_path):
    suppress = checker.load_set(suppress_path) if Path(suppress_path).exists() else set()
    use_dns = checker.dns_available()
    return lambda email: checker.check(email, suppress, set(), use_dns)


def recent_company_contact(conn, company, email, since):
    """A lead at the same company (or same non-free domain) with a 'sent' event on/after `since`."""
    dom = addresses.domain(email)
    for r in conn.execute(
            """SELECT l.id, l.company, c.email, max(e.at) AS last_sent FROM leads l
               JOIN contacts c ON c.id = l.contact_id JOIN events e ON e.lead_id = l.id
               WHERE e.type IN ('sent', 'followup_sent') GROUP BY l.id"""):
        same = (r["company"] or "").strip().lower() == company.strip().lower() or (
            not addresses.is_free(dom) and addresses.domain(r["email"]) == dom)
        if same and r["last_sent"][:10] >= since.isoformat():
            return r
    return None


def existing_contact(conn, email):
    n = addresses.norm(email)
    for r in conn.execute("SELECT c.id, c.email, l.id AS lead_id, l.state FROM contacts c "
                          "LEFT JOIN leads l ON l.contact_id = c.id"):
        if addresses.norm(r["email"]) == n:
            return r
    return None


def precheck(conn, cfg, row, *, check, today):
    """Every intake rule, read-only: (reason refused or None, checker result or None)."""
    email = (row.get("email") or "").strip()
    company = (row.get("company") or "").strip()
    if not email or not company:
        return "email and company are required", None
    status = (row.get("email_status") or "").strip().lower()
    if status == "published":
        if not (row.get("email_source") or "").strip():
            return "a published address needs email_source (the page or posting it is on)", None
    elif status != "verified":
        return f"Apollo status {status or 'missing'}: never send unverified/extrapolated", None
    kind = (row.get("recipient_kind") or "").strip().lower() or "recruiter"
    if kind not in KINDS:
        return f"unknown recipient_kind {kind!r} (use {', '.join(KINDS)})", None
    reason = excluded({"email": email, "name": row.get("name"), "company": company}, cfg)
    if reason:
        return reason, None
    if (r := existing_contact(conn, email)):
        return f"already in the DB as {r['email']}" + (f" (lead #{r['lead_id']}, {r['state']})" if r["lead_id"] else ""), None
    days = cfg["first_email"]["company_cooldown_days"]
    if (r := recent_company_contact(conn, company, email, today - timedelta(days=days))):
        return (f"company cooldown: {r['email']} ({r['company']}) was emailed {r['last_sent'][:10]}, "
                f"within {days} days"), None
    result = check(email)
    if result["verdict"] != "SEND":
        return f"checker {result['verdict']}: {', '.join(result['reasons']) or 'no reason given'}", result
    return None, result


def add_row(conn, cfg, row, *, check, today, mailbox):
    reason, result = precheck(conn, cfg, row, check=check, today=today)
    if reason:
        return reason
    email = (row.get("email") or "").strip()
    company = (row.get("company") or "").strip()
    status = (row.get("email_status") or "").strip().lower()
    kind = (row.get("recipient_kind") or "").strip().lower() or "recruiter"
    now = datetime.now().isoformat(timespec="seconds")
    with conn:
        cid = conn.execute(
            """INSERT INTO contacts(name, first_name, title, email, company, verified_via, verified_at)
               VALUES (?,?,?,?,?,'checker',?)""",
            ((row.get("name") or "").strip() or None, (row.get("first_name") or "").strip() or None,
             (row.get("title") or "").strip() or None, email, company, now)).lastrowid
        lid = conn.execute(
            """INSERT INTO leads(company, contact_id, origin, mailbox, state, source, notes, recipient_kind,
                   company_context, created_at, updated_at)
               VALUES (?, ?, 'cold', ?, 'verified', ?, ?, ?, ?, ?, ?)""",
            (company, cid, mailbox, (row.get("source") or "").strip() or None,
             (row.get("notes") or "").strip() or None, kind,
             (row.get("company_context") or "").strip() or None, now, now)).lastrowid
        conn.execute("INSERT INTO events(lead_id, type, at, detail) VALUES (?, 'note', ?, ?)",
                     (lid, now, json.dumps({"verified": "checker", "email_status": status,
                                            **({"apollo": "verified"} if status == "verified" else {}),
                                            **({"email_source": row["email_source"]} if row.get("email_source") else {}),
                                            "checker": {k: result[k] for k in ("verdict", "reasons", "mx")}})))
    return lid


def add_csv(conn, cfg, path, *, check=None, today=None, suppress_path="data/bounced.txt"):
    check = check or default_checker(suppress_path)
    today = today or date.today()
    mailbox = cfg["sender"]["mailbox"]
    out = []
    with open(path, newline="", encoding="utf-8-sig") as f:
        for i, row in enumerate(csv.DictReader(f), start=2):   # row 1 is the header
            row = {(k or "").strip().lower(): v for k, v in row.items()}
            r = add_row(conn, cfg, row, check=check, today=today, mailbox=mailbox)
            it = Intake(i, (row.get("email") or "").strip(), (row.get("company") or "").strip())
            if isinstance(r, int):
                it.lead_id = r
            else:
                it.reason = r
            out.append(it)
    return out
