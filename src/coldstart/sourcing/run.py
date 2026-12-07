"""`coldstart source run [--dry-run]` and `coldstart source report`.

fetch (HN + watchlist boards) -> filter -> score -> contacts for the best roles (up to
daily_new_prospects, startup_share of them startups) -> prospects -> `queue add` (component 5 intake:
verification, duplicates, cooldowns, exclusions). A dry run spends no paid-lookup credits and writes no
prospects or leads: it records only the run's report (source_runs), which `source report` shows.

Companies already in the DB never become cold prospects: their roles (from HN, the watchlist or their
own boards, polled as `monitored`) become notes on the existing lead instead (monitor.py).
"""
import json
from collections import Counter
from datetime import date, datetime

from .. import queue as Q
from . import ats as A
from . import contacts as CT
from . import hn as HN
from . import monitor as M
from . import score as S
from . import watchlist as W


def board_roles(conn, fetch, cfg, *, today=None, dry_run=False, detect=A.detect_status, out=print):
    """Matching roles on the watchlist companies' boards (cached detection for entries without one)."""
    from . import boards as BD
    budget = cfg["sourcing"].get("step_budget_seconds", 90)
    companies = W.load(cfg["sourcing"]["watchlist_file"])
    found, drep = BD.resolve(conn, fetch, companies, label="watchlist", today=today, dry_run=dry_run,
                             budget=budget, out=out, detect=detect)
    rs, prep = BD.poll(conn, fetch, found, label="watchlist", today=today, dry_run=dry_run, budget=budget, out=out)
    kw = cfg["sourcing"]["role_keywords"]
    roles = [r for r in rs if HN.matches_keywords(r.title, kw)]
    stats = {"companies": len(companies), "boards_ok": prep["ok"], "boards_failed": prep["failed"],
             "postings": prep["postings"], "no_board": drep["no_board"], "skipped": drep["skipped"] + prep["skipped"]}
    out(f"  boards: {prep['ok']}/{len(found)} polled, {prep['postings']} postings, {len(roles)} matching a role keyword")
    return roles, stats


def recipient_kind(contact):
    return contact.kind if contact.kind in ("engineer", "recruiter") else "recruiter"


def row_for(s, c):
    r = s.role
    return {"name": c.name, "first_name": (c.name or "").split(" ")[0], "title": c.title, "company": r.company,
            "email": c.email, "email_status": c.email_status, "email_source": c.source if c.email_status == "published"
            else "", "recipient_kind": recipient_kind(c), "company_context": r.description,
            "source": f"sourcing:{r.source}" + (f":{r.ats}" if r.ats else ""), "notes": r.url}


class Interrupted(Exception):
    """Ctrl-C during a run: carries the partial report (already saved)."""

    def __init__(self, rep):
        super().__init__("interrupted")
        self.report = rep


def _save(conn, rep):
    with conn:
        conn.execute("INSERT INTO source_runs(at, dry_run, report_json) VALUES (?,?,?)",
                     (rep["at"], int(rep["dry_run"]), json.dumps(rep, ensure_ascii=False)))


def run(conn, cfg, *, llm, fetch, bank, dry_run=True, today=None, check=None, env=None, out=print,
        sources=("hn", "ats", "monitored"), detect=A.detect_status, retry_ids=None, queue=True):
    """One run; the report is saved (dry runs too). Ctrl-C saves the partial report and raises
    Interrupted(report). retry_ids: re-run only these HN comments (failed batches of the last run)."""
    rep = {"at": datetime.now().isoformat(timespec="seconds"), "dry_run": dry_run, "sources": {}, "found": {},
           "dropped": {}, "drop_examples": {}, "top": [], "contacts": {}, "queue": {}, "credits": {}, "step": "start"}
    try:
        _steps(conn, cfg, rep, llm=llm, fetch=fetch, bank=bank, dry_run=dry_run, today=today or date.today(),
               check=check, env=env, out=out, sources=sources, detect=detect, retry_ids=retry_ids, queue=queue)
    except KeyboardInterrupt:
        rep["interrupted"] = rep.get("step")
        _save(conn, rep)
        raise Interrupted(rep) from None
    rep["step"] = "done"
    _save(conn, rep)
    return rep


def _steps(conn, cfg, rep, *, llm, fetch, bank, dry_run, today, check, env, out, sources, detect, retry_ids,
           queue=True):
    sc = cfg["sourcing"]
    roles = []
    if retry_ids is not None:
        sources = ("hn",)
    if "hn" in sources:
        rep["step"] = "hn"
        try:
            r, st = HN.fetch_roles(fetch, llm, sc["role_keywords"], sc.get("hn_max_comments") or None, out=out,
                                   only_ids=retry_ids)
            roles += r
            rep["sources"]["hn"] = {k: v for k, v in st.items() if k != "dropped"} | {
                "llm_dropped": dict(Counter(x[1] for x in st["dropped"]))}
        except Exception as e:
            rep["sources"]["hn"] = {"error": f"{type(e).__name__}: {e}"}
            out(f"  hn: failed: {e}")
    if "ats" in sources:
        rep["step"] = "watchlist"
        r, st = board_roles(conn, fetch, cfg, today=today, dry_run=dry_run, detect=detect, out=out)
        roles += r
        rep["sources"]["ats"] = st
    # companies already in the DB are monitored, never cold prospects
    leads = M.db_leads(conn)
    at_db = [r for r in roles if M.lead_for(conn, r, leads)]
    roles = [r for r in roles if not M.lead_for(conn, r, leads)]
    if "monitored" in sources:
        rep["step"] = "monitor"
        mr, st = M.poll(conn, fetch, leads, sc["role_keywords"], today, dry_run, detect, out=out,
                        budget=sc.get("step_budget_seconds", 90))
        rep["sources"]["monitored"] = st
        at_db += mr
    noted, mfiltered = M.note_new_roles(conn, cfg, at_db, leads, today, dry_run)
    rep["monitored"] = {"roles": len(at_db), "filtered": len(mfiltered), "new": noted,
                        "filtered_examples": [f"{r.company} — {r.title}: {why}" for r, why in mfiltered[:5]]}
    rep["found"] = dict(Counter(r.source for r in roles))
    kept, dropped = S.filter_roles(conn, cfg, roles, today)
    for r, why in dropped:
        k = why.split(":")[0]
        rep["dropped"][k] = rep["dropped"].get(k, 0) + 1
        rep["drop_examples"].setdefault(k, [])
        if len(rep["drop_examples"][k]) < 5:
            rep["drop_examples"][k].append(f"{r.company} — {r.title}: {why}")
    out(f"  {len(roles)} roles, {len(dropped)} dropped, {len(kept)} kept; scoring...")
    rep["step"] = "score"
    scored = S.score_roles(llm, kept, bank, cfg, today)
    best = S.best_per_company([s for s in scored if s.score > 0])
    rep["scored"] = len(scored)
    rep["zero_fit"] = sum(1 for s in scored if s.score == 0)
    for s in best[:20]:
        rep["top"].append({"company": s.role.company, "title": s.role.title, "source": s.role.source,
                           "url": s.role.url, "score": s.score, "parts": {k: s.parts[k] for k in (
                               "fit_category", "fit", "fit_quote", "overlap", "matched_terms", "evidence", "volume",
                               "startup_basis", "startup_bonus", "recency_bonus")}})
    rep["step"] = "contacts"
    # contacts: walk startups and others separately so the queue keeps startup_share
    n = sc["daily_new_prospects"]
    want_s = round(n * sc["startup_share"])
    credits = CT.Credits(conn, "crustdata", cfg["contacts"]["crustdata_daily_credit_cap"], today, dry_run)
    accepted, rejected, tried = [], [], 0

    def take(pool, limit):
        nonlocal tried
        got = 0
        for s in pool:
            if got >= limit or len(accepted) >= n:
                break
            if any(a[0] is s for a in accepted) or any(x[0] is s for x in rejected):
                continue
            tried += 1
            c, notes = CT.find_contact(fetch, cfg, s.role, startup=s.startup, credits=credits, check=check,
                                       dry_run=dry_run, env=env)
            if c is None:
                rejected.append((s, "no contact: " + ("; ".join(notes[-3:]) or "nothing found")))
                continue
            row = row_for(s, c)
            reason, _ = Q.precheck(conn, cfg, row, check=check or (lambda e: {"verdict": "SEND", "reasons": []}),
                                   today=today)
            if reason:
                rejected.append((s, f"queue add would refuse: {reason}"))
                continue
            accepted.append((s, c, row))
            got += 1
        return got
    starts = [s for s in best if s.startup]
    others = [s for s in best if not s.startup]
    take(starts, want_s)
    take(others, n - len(accepted))
    take(best, n - len(accepted))                       # top up from either side
    rep["contacts"] = {"tried": tried, "found": len(accepted), "startups": sum(1 for s, *_ in accepted if s.startup),
                       "by_provider": dict(Counter(c.provider for _, c, _ in accepted)),
                       "by_rank": dict(Counter(c.rank for _, c, _ in accepted)),
                       "no_contact": sum(1 for _, why in rejected if why.startswith("no contact")),
                       "refused_by_queue": sum(1 for _, why in rejected if why.startswith("queue add"))}
    rep["accepted"] = [{"company": s.role.company, "title": s.role.title, "score": s.score, "email": c.email,
                        "contact": c.name or "", "contact_title": c.title, "provider": c.provider,
                        "email_status": c.email_status, "email_source": c.source, "kind": c.kind}
                       for s, c, _ in accepted]
    rep["rejected_examples"] = [f"{s.role.company}: {why}" for s, why in rejected[:15]]
    rep["credits"] = {"crustdata": {"used_today": credits.used, "cap": credits.cap}}
    if not dry_run:
        rep["step"] = "write"
        _write(conn, cfg, accepted, rejected, today, check, rep, out, queue=queue)


def _write(conn, cfg, accepted, rejected, today, check, rep, out, queue=True):
    """Prospects rows. queue=True: accepted ones go through `queue add` now; queue=False: they're stored
    as status 'new' for a later intake step (intake_new_prospects, the graph's intake node)."""
    now = datetime.now().isoformat(timespec="seconds")
    queued = refused = 0

    def insert(s, c, status, reason=None, lead_id=None):
        r = s.role
        with conn:
            conn.execute("""INSERT INTO prospects(company, domain, role_title, role_url, source, score, score_json,
                               contact_name, contact_title, contact_email, email_source, email_status,
                               company_context, status, reject_reason, found_at, lead_id, recipient_kind)
                            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                         (r.company, r.domain, r.title, r.url, r.source, s.score, S.parts_json(s),
                          c.name if c else None, c.title if c else None, c.email if c else None,
                          c.source if c else None, c.email_status if c else None, r.description, status, reason,
                          now, lead_id, recipient_kind(c) if c else None))
    if not queue:
        for s, c, _ in accepted:
            insert(s, c, "new")
        for s, why in rejected:
            insert(s, None, "rejected", why)
        rep["queue"] = {"stored_new": len(accepted)}
        return
    for s, c, row in accepted:
        res = Q.add_row(conn, cfg, row, check=check, today=today, mailbox=cfg["sender"]["mailbox"])
        if isinstance(res, int):
            queued += 1
            insert(s, c, "queued", lead_id=res)
        else:
            refused += 1
            insert(s, c, "rejected", f"queue add: {res}")
    for s, why in rejected:
        insert(s, None, "rejected", why)
    rep["queue"] = {"queued": queued, "refused": refused}
    out(f"  queued {queued} verified lead(s); {refused} refused by queue add")


def intake_new_prospects(conn, cfg, *, check, today=None):
    """`queue add` every prospect with status 'new' (the graph's intake node). Returns
    {"queued": [(company, email, lead_id)], "refused": [(company, email, reason)]}."""
    today = today or date.today()
    out = {"queued": [], "refused": []}
    for p in conn.execute("SELECT * FROM prospects WHERE status = 'new' ORDER BY score DESC, id").fetchall():
        row = {"name": p["contact_name"] or "", "first_name": (p["contact_name"] or "").split(" ")[0],
               "title": p["contact_title"] or "", "company": p["company"], "email": p["contact_email"],
               "email_status": p["email_status"], "email_source": p["email_source"] if p["email_status"] == "published"
               else "", "recipient_kind": p["recipient_kind"] or "recruiter", "company_context": p["company_context"],
               "source": f"sourcing:{p['source']}", "notes": p["role_url"]}
        res = Q.add_row(conn, cfg, row, check=check, today=today, mailbox=cfg["sender"]["mailbox"])
        with conn:
            if isinstance(res, int):
                conn.execute("UPDATE prospects SET status = 'queued', lead_id = ? WHERE id = ?", (res, p["id"]))
                out["queued"].append((p["company"], p["contact_email"], res))
            else:
                conn.execute("UPDATE prospects SET status = 'rejected', reject_reason = ? WHERE id = ?",
                             (f"queue add: {res}", p["id"]))
                out["refused"].append((p["company"], p["contact_email"], res))
    return out


def failed_batch_ids(rep):
    """Comment ids of the HN batches that failed in a report (for --retry-failed)."""
    return [i for b in ((rep or {}).get("sources", {}).get("hn", {}).get("failed_batches") or []) for i in b["ids"]]


def last_report(conn):
    row = conn.execute("SELECT * FROM source_runs ORDER BY id DESC LIMIT 1").fetchone()
    return json.loads(row["report_json"]) if row else None


def print_report(rep, out=print):
    if rep is None:
        out("no source run yet: `coldstart source run --dry-run`")
        return
    out(f"source run {rep['at']}" + ("  (DRY RUN: no credits spent, nothing written)" if rep["dry_run"] else ""))
    if rep.get("interrupted"):
        out(f"  INTERRUPTED during {rep['interrupted']}: this is a partial report of the steps that finished")
    hn = rep["sources"].get("hn") or {}
    if "error" in hn:
        out(f"  hn: ERROR {hn['error']}")
    elif hn:
        out(f"  hn: {hn.get('thread')}: {hn.get('comments')} comments, {hn.get('keyword_matches')} mention a role "
            f"keyword, {rep['found'].get('hn', 0)} roles extracted"
            + (f" (LLM/verify dropped: {hn['llm_dropped']})" if hn.get("llm_dropped") else ""))
        for b in hn.get("failed_batches") or []:
            out(f"  hn: batch {b['batch']} ({b['comments']} comments) FAILED: {b['error']}"
                "  -> `coldstart source run --retry-failed`")
    at = rep["sources"].get("ats") or {}
    if at:
        out(f"  watchlist: {at.get('boards_ok')} boards polled of {at.get('companies')} companies, "
            f"{at.get('postings')} postings, {rep['found'].get('ats', 0)} matching a role keyword"
            + (f"; failed: {', '.join(at['boards_failed'][:5])}" if at.get("boards_failed") else "")
            + (f"; no board: {', '.join(at['no_board'][:8])}" if at.get("no_board") else ""))
    for name in ("ats", "monitored"):
        sk = (rep["sources"].get(name) or {}).get("skipped") or []
        if sk:
            out(f"  {'watchlist' if name == 'ats' else 'monitor'}: skipped after the time budget: {', '.join(sk[:10])}"
                + (" ..." if len(sk) > 10 else ""))
    m = rep.get("monitored") or {}
    if m:
        mon = rep["sources"].get("monitored") or {}
        out(f"\nNew roles at companies you're talking to ({len(m.get('new', []))}; "
            f"{mon.get('boards', 0)} monitored boards, {m.get('roles', 0)} matching roles, "
            f"{m.get('filtered', 0)} filtered out):")
        for n in m.get("new", []):
            out(f"  {n['company']} (lead #{n['lead_id']}, {n['state']}): {n['title']}  {n['url']}"
                + ("  -> next action today" if n["next_action_today"] else ""))
        if not m.get("new"):
            out("  none")
    out(f"\nDropped by reason ({sum(rep['dropped'].values())}):")
    for k, v in sorted(rep["dropped"].items(), key=lambda kv: -kv[1]):
        out(f"  {k:12} {v:4}   e.g. {rep['drop_examples'][k][0]}")
    out(f"\nScored {rep.get('scored', 0)} roles ({rep.get('zero_fit', 0)} fit no category). Top 20 (one per company):")
    for i, t in enumerate(rep["top"], 1):
        p = t["parts"]
        out(f"  {i:2}. {t['score']:.3f} ({len(p['matched_terms'])} terms)  {t['company']} — {t['title']}  [{t['source']}]")
        out(f"      fit {p['fit']:.2f} ({p['fit_category']}: {p['fit_quote'][:60]!r}) x evidence {p['evidence']:.2f} "
            f"(overlap {p['overlap']:.2f} x volume {p.get('volume', 1.0):.2f}: {', '.join(p['matched_terms'][:6]) or '-'})"
            f" + startup {p['startup_bonus']:.2f} ({p['startup_basis']}) + recency {p['recency_bonus']:.2f}")
    c = rep["contacts"]
    out(f"\nContacts: tried {c.get('tried', 0)} companies, {c.get('found', 0)} accepted "
        f"({c.get('startups', 0)} startups), {c.get('no_contact', 0)} without a usable contact, "
        f"{c.get('refused_by_queue', 0)} that queue add would refuse; by provider {c.get('by_provider', {})}")
    for a in rep.get("accepted") or []:
        out(f"  + {a['company']}: {a['email']} ({a['contact_title'] or a['email_status']}, {a['provider']}, "
            f"-> {a['kind']}) from {a['email_source']}")
    for x in (rep.get("rejected_examples") or [])[:8]:
        out(f"  - {x}")
    cr = rep["credits"].get("crustdata", {})
    out(f"\nCredits: crustdata {cr.get('used_today', 0)}/{cr.get('cap', 0)} today"
        + ("; Apollo/Crustdata not called in a dry run" if rep["dry_run"] else ""))
    if rep.get("queue"):
        out(f"Queue: {rep['queue']}")
