"""The board step shared by the watchlist and the monitor: cached detection, then polling, both in
parallel (pool.py: 8 workers, a time budget per step, progress lines).

  - a company with ats + token (watchlist entries) is polled directly
  - otherwise ats_cache answers when fresh (cache.py); only missing / stale companies are probed
  - a dry run probes what it must but writes no cache rows (`coldstart watchlist detect` fills the cache)
  - polling a cached board that now fails is cached as 'error' (re-detected the next day)
"""
from datetime import date

from . import ats as A
from . import cache as C
from . import pool as P
from .http import HTTPError


def _status(res):
    """Accept (ats, token) or (ats, token, status) from a detector."""
    if len(res) == 3:
        return res
    ats, token = res
    return ats, token, ("found" if ats else "none")


def resolve(conn, fetch, companies, *, label, today=None, dry_run=False, budget=P.BUDGET, out=print,
            detect=A.detect_status):
    """companies [{name, domain, ats?, board_token?}] -> (boards [(company, ats, token)], report)."""
    today = today or date.today()
    found, need = [], []
    rep = {"companies": len(companies), "cached": 0, "detected": 0, "no_board": [], "errors": [], "skipped": []}
    for c in companies:
        if c.get("ats") and c.get("board_token"):
            found.append((c, c["ats"], c["board_token"]))
            continue
        hit = C.lookup(conn, C.key(c["name"], c.get("domain", "")), today)
        if hit is None:
            need.append(c)
            continue
        rep["cached"] += 1
        ats, token, status = hit
        if status == "found":
            found.append((c, ats, token))
        elif status == "none":
            rep["no_board"].append(c["name"])
        else:
            rep["errors"].append(c["name"])
    if need:
        def probe(c, b):
            return _status(detect(fetch, c["name"], c.get("domain", ""), budget=b)) if detect is A.detect_status \
                else _status(detect(fetch, c["name"], c.get("domain", "")))
        res, failed, skipped = P.run(need, probe, label=f"{label} detect", key=lambda c: c["name"], budget=budget,
                                     out=out)
        rep["skipped"] += skipped
        for c in need:
            name = c["name"]
            if name in failed:
                ats, token, status = None, None, "error"
            elif name in res:
                ats, token, status = res[name]
            else:
                continue
            if status == "skipped":
                rep["skipped"].append(name)
                continue
            rep["detected"] += 1
            if not dry_run:
                C.store(conn, C.key(name, c.get("domain", "")), ats, token, status, today)
            if status == "found":
                found.append((c, ats, token))
            elif status == "none":
                rep["no_board"].append(name)
            else:
                rep["errors"].append(name)
    return found, rep


def poll(conn, fetch, boards, *, label, today=None, dry_run=False, budget=P.BUDGET, out=print):
    """Fetch every board in parallel -> (roles, report {ok, failed, skipped, postings})."""
    today = today or date.today()

    def get(item, b):
        c, ats, token = item
        return A.fetch_board(fetch, ats, token, c["name"], c.get("domain", ""))
    res, failed, skipped = P.run(boards, get, label=label, key=lambda it: it[0]["name"], budget=budget, out=out)
    roles = []
    for c, ats, token in boards:
        for r in res.get(c["name"], []):
            r.startup, r.employees = c.get("startup"), c.get("employees")
            roles.append(r)
        if c["name"] in failed and not dry_run and not c.get("board_token"):
            C.store(conn, C.key(c["name"], c.get("domain", "")), ats, token, "error", today)
    return roles, {"ok": len(res), "failed": [f"{k}: {v}" for k, v in failed.items()], "skipped": skipped,
                   "postings": sum(len(v) for v in res.values())}
