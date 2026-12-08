"""Everything the dashboard shows, computed from the SQLite DB opened read-only.

Every rate is {"k", "n", "rate"}; the page shows n next to it and greys it out below MIN_N. Tables an
older DB doesn't have yet (prospects, safeguard_trips, ...) count as empty."""
import json
import sqlite3
import statistics
from collections import Counter, defaultdict
from datetime import date, datetime
from pathlib import Path

from ..store import states as S

MIN_N = 10
STAGES = ["sourced", "verified", "drafted", "approved", "sent", "replied", "interviewing"]
GENERIC_LOCALS = {"careers", "career", "jobs", "job", "hiring", "recruiting", "recruitment", "talent", "work",
                  "joinus", "join", "hello", "hi", "info", "contact", "team", "support", "admin", "founders",
                  "people", "hr"}
REPLIED_STATES = {S.REPLIED} | set(S.WARM)
SENT_STATES = set(S.SENT_TYPE) | REPLIED_STATES | {S.BOUNCED, S.NO_REPLY}
OK_DRAFT = ("approved", "sent", "superseded")


def connect_ro(path):
    """Read-only: the dashboard can never write the DB."""
    conn = sqlite3.connect(f"file:{Path(path).resolve()}?mode=ro", uri=True, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def rate(k, n):
    return {"k": k, "n": n, "rate": round(k / n, 4) if n else None, "low_n": n < MIN_N}


def _rows(conn, sql, args=()):
    try:
        return [dict(r) for r in conn.execute(sql, args)]
    except sqlite3.OperationalError as e:      # a table this DB doesn't have yet
        if "no such table" in str(e) or "no such column" in str(e):
            return []
        raise


def _json(s, default=None):
    try:
        return json.loads(s) if s else default
    except ValueError:
        return default


def _day(at):
    return date.fromisoformat(at[:10]) if at else None


def source_of(lead, prospect_source=None):
    if prospect_source in ("hn", "ats"):
        return prospect_source
    s = (lead.get("source") or "").lower()
    if "hn" in s.split() or "who's hiring" in s or "hacker news" in s:
        return "hn"
    if "apollo" in s:
        return "apollo"
    if "crustdata" in s:
        return "crustdata"
    if any(w in s for w in ("greenhouse", "lever", "ashby", "job board", "ats")):
        return "ats"
    return "manual"


def recipient_of(lead):
    if (lead.get("recipient_kind") or "") == "vc":
        return "vc"
    local = (lead.get("email") or "").split("@")[0].split("+")[0].lower()
    if local in GENERIC_LOCALS or not (lead.get("name") or "").strip():
        return "generic inbox"
    return "named person"


def cold_leads(conn, base_resume_name=None):
    """One dict per cold lead with everything the rates need."""
    leads = _rows(conn, """SELECT l.*, c.email, c.name FROM leads l LEFT JOIN contacts c ON c.id = l.contact_id
                           WHERE l.origin = 'cold'""")
    ev = defaultdict(list)
    for e in _rows(conn, "SELECT lead_id, type, at, detail FROM events ORDER BY at"):
        ev[e["lead_id"]].append(e)
    drafts = defaultdict(list)
    for d in _rows(conn, "SELECT lead_id, attempt, status FROM drafts"):
        drafts[d["lead_id"]].append(d)
    psrc = {p["lead_id"]: p["source"] for p in _rows(conn, "SELECT lead_id, source FROM prospects WHERE lead_id IS NOT NULL")}
    passed = defaultdict(list)
    for v in _rows(conn, "SELECT lead_id, created_at FROM resume_versions WHERE status = 'passed'"):
        passed[v["lead_id"]].append(v["created_at"])
    out = []
    for l in leads:
        es = ev[l["id"]]
        sent_ev = [e for e in es if e["type"] == "sent"
                   and (_json(e["detail"], {}) or {}).get("source") != "manual_reply"]
        sent_at = sent_ev[0]["at"] if sent_ev else None
        replies = [e for e in es if e["type"] in ("reply", "interview", "rejection")]
        labels = {(_json(e["detail"], {}) or {}).get("label") for e in replies}
        fups = [e["at"] for e in es if e["type"] == "followup_sent"]
        sent = bool(sent_ev) or l["state"] in SENT_STATES
        replied = bool(replies) or l["state"] in REPLIED_STATES
        interviewing = l["state"] == S.INTERVIEWING or any(e["type"] == "interview" for e in es) or "interview" in labels
        first_reply = replies[0]["at"] if replies else None
        att = (_json(sent_ev[0]["detail"], {}) or {}).get("attachment") if sent_ev else None
        if att and base_resume_name:
            tailored = Path(att).name != base_resume_name
        else:
            tailored = any(sent_at and c <= sent_at for c in passed[l["id"]]) if sent_at else bool(passed[l["id"]])
        ds = drafts[l["id"]]
        stage = (6 if interviewing else 5 if replied else 4 if sent else
                 3 if any(d["status"] in OK_DRAFT for d in ds) else 2 if ds else 1 if l["state"] != S.NEW else 0)
        out.append({"id": l["id"], "company": l["company"], "state": l["state"], "stage": stage,
                    "source": source_of(l, psrc.get(l["id"])), "recipient": recipient_of(l),
                    "resume": "tailored" if tailored else "base", "sent": sent, "sent_at": sent_at,
                    "replied": replied, "first_reply_at": first_reply, "followed_up": bool(fups) or l["state"] in (
                        S.FOLLOWUP_1, S.FOLLOWUP_2, S.NO_REPLY),
                    "first_followup_at": fups[0] if fups else None,
                    "bounced": l["state"] == S.BOUNCED or any(e["type"] == "bounce" for e in es)})
    return out


def funnel(conn, leads):
    unlinked = _rows(conn, "SELECT count(*) AS n FROM prospects WHERE lead_id IS NULL")
    extra = unlinked[0]["n"] if unlinked else 0
    counts = [sum(1 for l in leads if l["stage"] >= i) + (extra if i == 0 else 0) for i in range(len(STAGES))]
    out = []
    for i, (name, n) in enumerate(zip(STAGES, counts)):
        out.append({"stage": name, "count": n, "conversion": rate(n, counts[i - 1]) if i else None})
    return out


def _group_rate(leads, key, ok):
    groups = defaultdict(list)
    for l in leads:
        groups[key(l)].append(l)
    return [{"group": g, **rate(sum(1 for l in ls if ok(l)), len(ls))} for g, ls in sorted(groups.items())]


def reply_rates(leads):
    delivered = [l for l in leads if l["sent"] and not l["bounced"]]
    first_only = [l for l in delivered]
    fup = [l for l in delivered if l["followed_up"]]

    def after_followup(l):
        return l["replied"] and l["first_reply_at"] and l["first_followup_at"] and l["first_reply_at"] > l["first_followup_at"]

    def before_followup(l):
        return l["replied"] and not after_followup(l)
    days = [(_day(l["first_reply_at"]) - _day(l["sent_at"])).days for l in delivered
            if l["first_reply_at"] and l["sent_at"] and l["first_reply_at"] >= l["sent_at"]]
    return {"overall": rate(sum(l["replied"] for l in delivered), len(delivered)),
            "by_source": _group_rate(delivered, lambda l: l["source"], lambda l: l["replied"]),
            "by_recipient": _group_rate(delivered, lambda l: l["recipient"], lambda l: l["replied"]),
            "by_resume": _group_rate(delivered, lambda l: l["resume"], lambda l: l["replied"]),
            "by_email": [{"group": "first email", **rate(sum(before_followup(l) for l in first_only), len(first_only))},
                         {"group": "follow-up", **rate(sum(after_followup(l) for l in fup), len(fup))}],
            "median_days_to_first_reply": {"value": statistics.median(days) if days else None, "n": len(days),
                                           "low_n": len(days) < MIN_N}}


def deliverability(conn, leads):
    sent = [l for l in leads if l["sent"]]
    weeks = Counter()
    for t in _rows(conn, "SELECT day FROM safeguard_trips"):
        y, w, _ = date.fromisoformat(t["day"]).isocalendar()
        weeks[f"{y}-W{w:02d}"] += 1
    bweeks = Counter()
    for e in _rows(conn, "SELECT at FROM events WHERE type = 'bounce'"):
        y, w, _ = _day(e["at"]).isocalendar()
        bweeks[f"{y}-W{w:02d}"] += 1
    all_weeks = sorted(set(weeks) | set(bweeks))
    return {"bounce_rate": rate(sum(l["bounced"] for l in sent), len(sent)),
            "bounce_by_source": _group_rate(sent, lambda l: l["source"], lambda l: l["bounced"]),
            "safeguard_trips_per_week": [{"week": w, "trips": weeks[w], "bounces": bweeks[w]} for w in all_weeks],
            "safeguard_recorded": bool(_rows(conn, "SELECT 1 FROM sqlite_master WHERE name = 'safeguard_trips'"))}


def _codes(*lists):
    return [str(v).split(":")[0].strip() for lst in lists for v in lst or []]


def quality(conn):
    drafts = _rows(conn, "SELECT lead_id, attempt, status, lint_json, grounding_json, judge_json FROM drafts "
                         "WHERE middle IS NOT NULL AND status != 'error'")
    # a writer that produced no email (API / parse failure) is not a verdict on content
    drafts = [d for d in drafts if not any(c.startswith("writer_") for c in _codes(_json(d["lint_json"], [])))]
    first = [d for d in drafts if d["attempt"] == 1]
    ok = [d for d in drafts if d["status"] in OK_DRAFT]
    reasons = Counter()
    for d in drafts:
        if d["status"] == "rejected":
            reasons.update(set(_codes(_json(d["lint_json"], []), _json(d["grounding_json"], []),
                                      (_json(d["judge_json"], {}) or {}).get("violations"))))
    versions = _rows(conn, "SELECT lead_id, status, critic_json FROM resume_versions")
    fills, rendered, fidelity_fail, stages = [], 0, 0, Counter()
    from ..resume.versions import failure_reason
    for v in versions:
        c = _json(v["critic_json"], {})
        c = c if isinstance(c, dict) else {}
        fill = ((c.get("optimizer") or {}).get("capacity") or {}).get("fill")
        if v["status"] == "passed" and fill is not None:
            fills.append(fill)
        if c.get("optimizer") or c.get("fidelity") or v["status"] == "passed":
            rendered += 1
            fidelity_fail += bool(c.get("fidelity"))
        if v["status"] != "passed":
            why = failure_reason(v) or v["status"]
            stages[why.split(":")[0].split(" (")[0]] += 1
    return {"critic_first_attempt_pass": rate(sum(d["status"] in OK_DRAFT for d in first), len(first)),
            "rejection_reasons": [{"reason": r, "count": n} for r, n in reasons.most_common(10)],
            "rewrites_per_approved": {"value": round(statistics.fmean(d["attempt"] - 1 for d in ok), 2) if ok else None,
                                      "n": len(ok), "low_n": len(ok) < MIN_N},
            "resume_fill": {"value": round(statistics.fmean(fills), 3) if fills else None, "n": len(fills),
                            "min": min(fills) if fills else None, "low_n": len(fills) < MIN_N},
            "fidelity_failures": rate(fidelity_fail, rendered),
            "resume_failure_stages": dict(stages)}


def market_gaps(conn, top=15):
    """Skills jobs asked for that the bank lacks: the latest tailoring per lead, counted once per job."""
    latest = {}
    for v in _rows(conn, "SELECT lead_id, gaps_json FROM resume_versions WHERE gaps_json IS NOT NULL ORDER BY id"):
        latest[v["lead_id"]] = _json(v["gaps_json"], {}) or {}
    c = Counter()
    for g in latest.values():
        c.update({x.strip() for x in (g.get("missing") if isinstance(g, dict) else g) or [] if str(x).strip()})
    return {"jobs": len(latest), "gaps": [{"skill": s, "jobs": n} for s, n in c.most_common(top)]}


def action_list(conn, today):
    rows = _rows(conn, f"""SELECT l.id, l.company, c.name, l.state, l.next_action_at, l.last_activity_at,
                                  l.updated_at FROM leads l LEFT JOIN contacts c ON c.id = l.contact_id
                           WHERE l.state NOT IN ({','.join('?' * len(S.TERMINAL))})
                             AND (l.state IN ('your_move', 'replied')
                                  OR (l.next_action_at IS NOT NULL AND l.next_action_at <= ?
                                      AND NOT (l.origin = 'cold' AND l.state IN ('sent', 'followup_1', 'followup_2'))))""",
                 (*S.TERMINAL, today.isoformat()))
    out = []
    for r in rows:
        since = r["last_activity_at"] or r["updated_at"]
        age = (today - _day(since)).days if since else None
        out.append({"lead_id": r["id"], "company": r["company"], "contact": r["name"] or "", "state": r["state"],
                    "due": r["next_action_at"], "age_days": age})
    return sorted(out, key=lambda r: (-(r["age_days"] if r["age_days"] is not None else -1), r["company"].lower()))


def all_metrics(conn, today=None, base_resume_name=None):
    today = today or date.today()
    leads = cold_leads(conn, base_resume_name)
    return {"generated_at": datetime.now().isoformat(timespec="seconds"), "today": today.isoformat(),
            "min_n": MIN_N, "cold_leads": len(leads), "funnel": funnel(conn, leads), "replies": reply_rates(leads),
            "deliverability": deliverability(conn, leads), "quality": quality(conn), "market": market_gaps(conn),
            "actions": action_list(conn, today)}
