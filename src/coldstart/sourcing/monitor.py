"""Companies already in the DB (any lead) are `monitored`, never cold prospects.

Their public boards are polled too (ATS detection cached in monitored_boards, re-probed after 30 days).
A matching role there (role keyword + the seniority / posting / location filters) that hasn't been
noted before creates a 'note' event on the company's most recent lead ("new role: <title> <url>"),
and when that lead is warm (awaiting_reply / stalled / your_move) sets its next_action_at to today.
Roles from HN at those companies are handled the same way. A dry run writes nothing.
"""
import json
from datetime import date, datetime, timedelta

from .. import addresses
from . import ats as A
from . import hn as HN
from . import score as S

WARM = ("awaiting_reply", "stalled", "your_move")
RECHECK_DAYS = 30


def db_leads(conn):
    """{normalized company: latest lead row (id, company, state, domain)}."""
    out = {}
    for r in conn.execute("""SELECT l.id, l.company, l.state, l.updated_at, c.email FROM leads l
                             LEFT JOIN contacts c ON c.id = l.contact_id ORDER BY l.updated_at, l.id"""):
        dom = addresses.domain(r["email"] or "")
        dom = "" if not dom or addresses.is_free(dom) else dom
        out[S._norm_company(r["company"])] = {"id": r["id"], "company": r["company"], "state": r["state"],
                                              "domain": dom}
    return out


def lead_for(conn, role, leads=None):
    leads = leads if leads is not None else db_leads(conn)
    hit = leads.get(S._norm_company(role.company))
    if hit is None and role.domain:
        hit = next((l for l in leads.values() if l["domain"] and l["domain"] == role.domain.lower()), None)
    return hit


def boards(conn, fetch, leads, today=None, dry_run=False, detect=A.detect):
    """[(company, domain, ats, token)] for monitored companies, probing ones not checked recently."""
    today = today or date.today()
    cached = {r["company"]: r for r in conn.execute("SELECT * FROM monitored_boards")}
    out = []
    for lead in leads.values():
        name = lead["company"]
        c = cached.get(name)
        stale = c is None or c["checked_at"][:10] < (today - timedelta(days=RECHECK_DAYS)).isoformat()
        if stale:
            ats, token = detect(fetch, name, lead["domain"])
            if not dry_run:
                with conn:
                    conn.execute("""INSERT INTO monitored_boards(company, domain, ats, board_token, checked_at)
                                    VALUES (?,?,?,?,?) ON CONFLICT(company) DO UPDATE SET domain = excluded.domain,
                                    ats = excluded.ats, board_token = excluded.board_token,
                                    checked_at = excluded.checked_at""",
                                 (name, lead["domain"], ats, token, today.isoformat()))
        else:
            ats, token = c["ats"], c["board_token"]
        if ats and token:
            out.append((name, lead["domain"], ats, token))
    return out


def poll(conn, fetch, leads, keywords, today=None, dry_run=False, detect=A.detect, out=print):
    roles, failed = [], []
    bs = boards(conn, fetch, leads, today, dry_run, detect)
    for name, domain, ats, token in bs:
        try:
            rs = A.fetch_board(fetch, ats, token, name, domain)
        except Exception as e:
            failed.append(f"{name}: {type(e).__name__}")
            continue
        roles += [r for r in rs if HN.matches_keywords(r.title, keywords)]
    out(f"  monitored: {len(bs)} boards of companies in the DB, {len(roles)} matching postings")
    return roles, {"boards": len(bs), "failed": failed, "matching": len(roles)}


def note_new_roles(conn, cfg, roles, leads, today=None, dry_run=False):
    """For each role at a DB company that passes the role filters and wasn't noted before: a note on the
    company's latest lead (+ next_action_at = today if it's warm). Returns [{...}] of what was / would
    be done, and [(role, reason)] filtered out."""
    today = today or date.today()
    sc = cfg["sourcing"]
    done, filtered, seen_now = [], [], set()
    for r in roles:
        lead = lead_for(conn, r, leads)
        if lead is None:
            continue
        why = S.seniority_drop(r.title, sc["seniority_max"]) or S.posting_drop(r, sc["exclude_if_posting_mentions"]) \
            or S.location_drop(r)
        if why:
            filtered.append((r, why))
            continue
        url = r.url or f"{r.company}:{r.title}"
        if url in seen_now or conn.execute("SELECT 1 FROM monitored_roles WHERE url = ?", (url,)).fetchone():
            continue
        seen_now.add(url)
        warm = lead["state"] in WARM
        item = {"company": lead["company"], "lead_id": lead["id"], "state": lead["state"], "title": r.title,
                "url": r.url, "source": r.source, "next_action_today": warm}
        done.append(item)
        if dry_run:
            continue
        now = datetime.now().isoformat(timespec="seconds")
        with conn:
            conn.execute("INSERT INTO monitored_roles(url, company, title, lead_id, first_seen) VALUES (?,?,?,?,?)",
                         (url, r.company, r.title, lead["id"], today.isoformat()))
            conn.execute("INSERT INTO events(lead_id, type, at, detail) VALUES (?, 'note', ?, ?)",
                         (lead["id"], now, json.dumps({"note": f"new role: {r.title} {r.url}".strip(),
                                                       "source": f"sourcing:{r.source}"})))
            if warm:
                conn.execute("UPDATE leads SET next_action_at = ?, updated_at = ? WHERE id = ?",
                             (today.isoformat(), now, lead["id"]))
    return done, filtered
