"""Shadow mode: what the scheduled task actually sent today vs. what Coldstart would have sent.

  actual   = today's Gmail sent mail, minus Coldstart's own messages and mail to yourself
  match        the same address on both sides
  disagreement the same company (domain) but a different person, or an address Coldstart would have
               refused (already emailed, cooldown, excluded, checker), with the reason
  miss         sent by the scheduled task, not planned by Coldstart (and nothing to refuse it on)
  coldstart_only  planned by Coldstart, not sent by the scheduled task
"""
from .. import addresses
from .. import queue as Q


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


def sent_today(gmail, today, address, own_ids):
    out = []
    for m in gmail.list_messages(f"in:sent after:{today:%Y/%m/%d}"):
        if m["id"] in own_ids:
            continue
        msg = gmail.get_message(m["id"], format="metadata")
        to = addresses.norm(_header(msg, "To").split("<")[-1].strip(">").strip())
        if not to or to == addresses.norm(address):
            continue
        out.append({"to": to, "subject": _header(msg, "Subject"), "id": m["id"]})
    return out


def compare(conn, cfg, gmail, *, planned, address, today, check):
    """planned: [{to, company, name}] Coldstart would have sent this run (dry-run plans)."""
    actual = sent_today(gmail, today, address, own_message_ids(conn, today))
    plan = {addresses.norm(p["to"]): p for p in planned}
    plan_domains = {addresses.domain(k): p for k, p in plan.items()}
    res = {"actual": len(actual), "planned": len(plan), "match": [], "disagreement": [], "miss": [],
           "coldstart_only": []}
    for a in actual:
        to = a["to"]
        if to in plan:
            res["match"].append({"to": to, "company": plan[to]["company"]})
            continue
        p = plan_domains.get(addresses.domain(to))
        if p is not None and not addresses.is_free(addresses.domain(to)):
            res["disagreement"].append({"to": to, "why": f"different person at {p['company']}: Coldstart chose "
                                                         f"{p['to']}"})
            continue
        row = {"company": addresses.domain(to) or to, "email": to, "email_status": "verified",
               "recipient_kind": "recruiter"}
        reason, _ = Q.precheck(conn, cfg, row, check=check, today=today)
        if reason:
            res["disagreement"].append({"to": to, "why": f"Coldstart would refuse: {reason}"})
        else:
            res["miss"].append({"to": to, "subject": a["subject"]})
    sent = {a["to"] for a in actual}
    res["coldstart_only"] = [{"to": k, "company": p["company"]} for k, p in plan.items() if k not in sent]
    return res


def markdown(res):
    lines = [f"## Shadow: the scheduled task sent {res['actual']}, Coldstart would have sent {res['planned']}", ""]
    for title, key, fmt in (("Matches", "match", lambda x: f"- {x['to']} ({x['company']})"),
                            ("Disagreements", "disagreement", lambda x: f"- {x['to']}: {x['why']}"),
                            ("Misses (sent by the task, not planned by Coldstart)", "miss",
                             lambda x: f"- {x['to']}: {x['subject']}"),
                            ("Coldstart only (planned, not sent by the task)", "coldstart_only",
                             lambda x: f"- {x['to']} ({x['company']})")):
        lines.append(f"### {title} ({len(res[key])})")
        lines += [fmt(x) for x in res[key]] or ["- none"]
        lines.append("")
    return "\n".join(lines)
