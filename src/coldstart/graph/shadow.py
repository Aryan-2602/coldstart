"""Shadow mode: "Scheduled task vs Coldstart today".

  task sends = the Gmail sent folder since midnight in [schedule] tz, minus Coldstart's own messages
               (they carry the X-Coldstart header; message ids Coldstart recorded are a fallback), mail to
               yourself, and automated addresses (unsubscribe / noreply)
  Coldstart  = the first emails it planned this run, plus its queue (verified cold leads, whose draft
               send-new skipped because the task got there first), and the follow-ups it planned

First emails (no In-Reply-To, no "Re:"):
  same_person     the task emailed someone Coldstart planned or had queued
  same_company    same company (domain), different person: who Coldstart chose instead
  refused         a task send Coldstart would have REFUSED (already emailed, cooldown, excluded, checker)
  task_only       sent by the task; Coldstart had no reason to refuse it but didn't plan it
In-thread sends (replies / follow-ups): same_person when Coldstart planned that follow-up, else
  in_thread (listed, never judged: a reply in a live conversation isn't a cold send).
  coldstart_only  planned by Coldstart, not sent by the task
"""
import re
from datetime import datetime, time
from zoneinfo import ZoneInfo

from .. import addresses
from .. import queue as Q
from ..followup.send import COLDSTART_HEADER

AUTOMATED = re.compile(r"unsubscribe|no-?reply|donotreply|mailer-daemon|bounce", re.I)
RE_SUBJECT = re.compile(r"^\s*(re|fwd?)\s*:", re.I)
TITLE = "Scheduled task vs Coldstart today"


def _header(msg, name):
    for h in (msg.get("payload") or {}).get("headers") or []:
        if h.get("name", "").lower() == name.lower():
            return h.get("value", "")
    return ""


def own_message_ids(conn, today):
    ids = {r[0] for r in conn.execute("SELECT gmail_message_id FROM events WHERE gmail_message_id IS NOT NULL "
                                      "AND substr(at, 1, 10) = ?", (today.isoformat(),))}
    ids |= {r[0] for r in conn.execute("SELECT sent_message_id FROM drafts WHERE sent_message_id IS NOT NULL")}
    return ids


def midnight_epoch(today, tz):
    return int(datetime.combine(today, time(0), ZoneInfo(tz)).timestamp())


def _to(msg):
    raw = _header(msg, "To").split(",")[0]
    return addresses.norm(raw.split("<")[-1].strip().strip(">").strip()) if "@" in raw else ""


def sent_today(gmail, today, address, own_ids, tz="America/Los_Angeles"):
    """(task sends, skipped counts). Gmail's after: takes epoch seconds, so 'today' is midnight in tz."""
    out, skipped = [], {"coldstart": 0, "yourself": 0, "automated": 0}
    for m in gmail.list_messages(f"in:sent after:{midnight_epoch(today, tz)}"):
        if m["id"] in own_ids:
            skipped["coldstart"] += 1
            continue
        msg = gmail.get_message(m["id"], format="metadata")
        if _header(msg, COLDSTART_HEADER):
            skipped["coldstart"] += 1
            continue
        to = _to(msg)
        if not to or to == addresses.norm(address):
            skipped["yourself"] += 1
            continue
        if AUTOMATED.search(to.split("@")[0]) or AUTOMATED.search(addresses.domain(to)):
            skipped["automated"] += 1
            continue
        subject = _header(msg, "Subject")
        in_thread = bool(_header(msg, "In-Reply-To")) or bool(RE_SUBJECT.match(subject))
        out.append({"to": to, "subject": subject, "id": m["id"], "in_thread": in_thread})
    return out, skipped


def queued(conn):
    """Coldstart's queue: verified cold leads -> {norm email: {to, company, lead_id}}."""
    rows = conn.execute("""SELECT l.id AS lead_id, l.company, c.email FROM leads l JOIN contacts c
                           ON c.id = l.contact_id WHERE l.origin = 'cold' AND l.state = 'verified'""")
    return {addresses.norm(r["email"]): {"to": r["email"], "company": r["company"], "lead_id": r["lead_id"]}
            for r in rows}


def compare(conn, cfg, gmail, *, planned, address, today, check, planned_followups=()):
    """planned: [{to, company}] first emails Coldstart would have sent this run; planned_followups: [{to,
    company}] follow-ups it would have sent."""
    actual, skipped = sent_today(gmail, today, address, own_message_ids(conn, today),
                                 cfg.get("schedule", {}).get("tz", "America/Los_Angeles"))
    plan = {addresses.norm(p["to"]): {**p, "how": "planned this run"} for p in planned}
    for k, q in queued(conn).items():
        plan.setdefault(k, {**q, "how": f"in Coldstart's queue (lead #{q['lead_id']})"})
    by_domain = {}
    for k, p in plan.items():
        by_domain.setdefault(addresses.domain(k), p)
    fups = {addresses.norm(p["to"]): p for p in planned_followups}
    res = {"actual": len(actual), "planned": len(planned), "skipped": skipped, "same_person": [],
           "same_company": [], "refused": [], "task_only": [], "in_thread": [], "coldstart_only": []}
    for a in actual:
        to = a["to"]
        if a["in_thread"]:
            if to in fups:
                res["same_person"].append({"to": to, "company": fups[to]["company"], "how": "follow-up"})
            else:
                res["in_thread"].append({"to": to, "subject": a["subject"]})
            continue
        if to in plan:
            res["same_person"].append({"to": to, "company": plan[to]["company"], "how": plan[to]["how"]})
            continue
        p = by_domain.get(addresses.domain(to))
        if p is not None and not addresses.is_free(to):
            res["same_company"].append({"to": to, "company": p["company"], "coldstart_chose": p["to"],
                                        "how": p["how"]})
            continue
        row = {"company": addresses.domain(to), "email": to, "email_status": "verified",
               "recipient_kind": "recruiter"}
        reason, _ = Q.precheck(conn, cfg, row, check=check, today=today)
        if reason:
            res["refused"].append({"to": to, "subject": a["subject"], "why": reason})
        else:
            res["task_only"].append({"to": to, "subject": a["subject"]})
    sent = {a["to"] for a in actual}
    res["coldstart_only"] = [{"to": addresses.norm(p["to"]), "company": p["company"]} for p in planned
                             if addresses.norm(p["to"]) not in sent]
    return res


def markdown(res):
    sk = res.get("skipped", {})
    lines = [f"## {TITLE}", "",
             f"The scheduled task sent {res['actual']} since midnight (not counting {sk.get('coldstart', 0)} Coldstart "
             f"sends, {sk.get('yourself', 0)} to yourself, {sk.get('automated', 0)} automated); Coldstart would have "
             f"sent {res['planned']} first emails this run.", ""]
    for title, key, fmt in (
            ("Same person", "same_person", lambda x: f"- {x['to']} ({x['company']}): {x['how']}"),
            ("Same company, different person", "same_company",
             lambda x: f"- task: {x['to']}; Coldstart: {x['coldstart_chose']} ({x['company']}, {x['how']})"),
            ("Task sends Coldstart would have REFUSED", "refused", lambda x: f"- {x['to']}: {x['why']}"),
            ("Task only (first emails Coldstart didn't plan)", "task_only", lambda x: f"- {x['to']}: {x['subject']}"),
            ("Coldstart only (planned, not sent by the task)", "coldstart_only",
             lambda x: f"- {x['to']} ({x['company']})"),
            ("Task replies and follow-ups in existing threads", "in_thread",
             lambda x: f"- {x['to']}: {x['subject']}")):
        lines.append(f"### {title} ({len(res[key])})")
        lines += [fmt(x) for x in res[key]] or ["- none"]
        lines.append("")
    return "\n".join(lines)
