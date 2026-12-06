"""Which cold leads get a follow-up (or get marked no_reply) today. Pure DB + config; no Gmail.

The fresh-thread check happens later, right before sending (see run.py)."""
import re
from dataclasses import dataclass
from datetime import date, timedelta

from ..store import states as S


@dataclass
class Skip:
    lead_id: int
    company: str
    contact: str
    reason: str


def _date(s):
    return date.fromisoformat(str(s)[:10])


def _parse_name_rule(entry):
    name, _, company = entry.partition("@")
    return name.strip().lower().split(), company.strip().lower()


def excluded(lead, cfg):
    """Reason string if the config excludes this lead's contact, else None (case-insensitive)."""
    ex = cfg["exclude"]
    email = (lead["email"] or "").lower()
    local, _, domain = email.partition("@")
    if email in {e.lower() for e in ex.get("followup_emails", [])}:
        return f"excluded email {email}"
    for d in ex.get("followup_domains", []):
        d = d.lower().lstrip("@")
        if domain == d or domain.endswith("." + d):
            return f"excluded domain {d}"
    name_tokens = (lead["name"] or "").lower().split()
    local_tokens = re.split(r"[._+-]", local)
    company = (lead["company"] or "").lower()
    for entry in ex.get("followup_names", []):
        tokens, rule_company = _parse_name_rule(entry)
        if not tokens:
            continue
        if rule_company and rule_company not in company \
                and rule_company.replace(" ", "") not in domain:
            continue
        if name_tokens[:len(tokens)] == tokens or local_tokens[:len(tokens)] == tokens:
            return f"excluded name {entry.strip()}"
    return None


def _leads(conn, where, args):
    return conn.execute(
        f"""SELECT l.*, c.email, c.name, c.verified_via FROM leads l
            JOIN contacts c ON c.id = l.contact_id WHERE {where} ORDER BY l.company COLLATE NOCASE""",
        args).fetchall()


def first_sent(conn, lead_id):
    at = conn.execute("SELECT min(at) FROM events WHERE lead_id=? AND type='sent'", (lead_id,)).fetchone()[0]
    return _date(at) if at else None


def candidates(conn, cfg, today):
    """(eligible leads, [Skip]) for a first follow-up."""
    mailbox = cfg["sender"]["mailbox"]
    min_days = cfg["followup"]["min_days_after_first"]
    eligible, skipped = [], []
    for lead in _leads(conn, "l.origin='cold' AND l.state=?", (S.SENT,)):
        def skip(reason):
            skipped.append(Skip(lead["id"], lead["company"], lead["name"] or lead["email"], reason))
        reason = excluded(lead, cfg)
        if reason:
            skip(reason); continue
        if lead["mailbox"] != mailbox:
            skip(f"lead is on the {lead['mailbox']} mailbox; follow-ups go out from {mailbox}"); continue
        if lead["verified_via"] is None:
            skip("contact is not verified"); continue
        if not lead["gmail_thread_id"]:
            skip("no Gmail thread resolved (run `coldstart sync`)"); continue
        if conn.execute("SELECT 1 FROM events WHERE lead_id=? AND type='followup_sent'",
                        (lead["id"],)).fetchone():
            skip("already followed up"); continue
        sent = first_sent(conn, lead["id"])
        if sent is None:
            skip("no record of the first email"); continue
        days = (today - sent).days
        if days < min_days:
            skip(f"not due: first email {days} days ago (needs {min_days})"); continue
        eligible.append(lead)
    return eligible, skipped


def no_reply_candidates(conn, cfg, today):
    """followup_1 leads whose follow-up has waited no_reply_after_days without a reply."""
    wait = cfg["followup"]["no_reply_after_days"]
    out = []
    for lead in _leads(conn, "l.origin='cold' AND l.state=? AND l.mailbox=?",
                       (S.FOLLOWUP_1, cfg["sender"]["mailbox"])):
        at = conn.execute("SELECT max(at) FROM events WHERE lead_id=? AND type='followup_sent'",
                          (lead["id"],)).fetchone()[0]
        if at and _date(at) + timedelta(days=wait) <= today:
            out.append(lead)
    return out


def your_move(conn, today):
    """Leads waiting on Aryan: due, non-terminal, and not on the automated cold track."""
    terminal = tuple(S.TERMINAL)
    automated = (S.SENT, S.FOLLOWUP_1, S.FOLLOWUP_2)
    return conn.execute(
        f"""SELECT l.id, l.company, c.name, c.email, l.state, l.mailbox, l.next_action_at FROM leads l
            LEFT JOIN contacts c ON c.id = l.contact_id
            WHERE l.next_action_at IS NOT NULL AND l.next_action_at <= ?
              AND l.state NOT IN ({','.join('?' * len(terminal))})
              AND NOT (l.origin = 'cold' AND l.state IN ({','.join('?' * len(automated))}))
            ORDER BY l.next_action_at, l.company COLLATE NOCASE""",
        (today.isoformat(), *terminal, *automated)).fetchall()
