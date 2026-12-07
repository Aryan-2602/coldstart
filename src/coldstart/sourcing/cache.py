"""ats_cache: which public board (if any) a company has, detected once and re-checked on a schedule.

  found  kept (if polling it later fails, the entry becomes 'error' and is re-detected the next day)
  none   re-probed after 7 days
  error  re-probed after 1 day
Keyed by the company's domain, or "name:<normalized name>" when it has none.
"""
from datetime import date, timedelta

RECHECK = {"none": 7, "error": 1}


def key(name, domain=""):
    from .score import _norm_company
    d = (domain or "").lower().removeprefix("www.").strip()
    return d or f"name:{_norm_company(name)}"


def lookup(conn, k, today=None):
    """The cached (ats, token, status) if it's still fresh, else None (detect again)."""
    today = today or date.today()
    r = conn.execute("SELECT * FROM ats_cache WHERE domain = ?", (k,)).fetchone()
    if r is None:
        return None
    days = RECHECK.get(r["status"])
    if days is not None and r["checked_at"][:10] <= (today - timedelta(days=days)).isoformat():
        return None
    return r["ats"], r["token"], r["status"]


def store(conn, k, ats, token, status, today=None):
    today = today or date.today()
    with conn:
        conn.execute("""INSERT INTO ats_cache(domain, ats, token, status, checked_at) VALUES (?,?,?,?,?)
                        ON CONFLICT(domain) DO UPDATE SET ats = excluded.ats, token = excluded.token,
                        status = excluded.status, checked_at = excluded.checked_at""",
                     (k, ats, token, status, today.isoformat()))
