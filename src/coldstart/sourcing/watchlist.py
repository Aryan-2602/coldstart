"""config/watchlist.yaml: companies whose public job boards are polled.

  - {name, domain, ats: greenhouse|lever|ashby, board_token, startup?: bool, employees?: int, source}
"""
from pathlib import Path

from .. import addresses
from ..resume.bank import _yaml

HEADER = """# Companies whose public job boards `coldstart source run` polls (component 7).
# ats: greenhouse | lever | ashby; board_token: the board's id in its public API URL.
# `coldstart watchlist add <name> --domain d` probes the three APIs to fill ats/board_token.
"""


def load(path):
    path = Path(path)
    if not path.exists():
        return []
    return (_yaml().safe_load(path.read_text()) or {}).get("companies") or []


def save(path, companies):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(HEADER + _yaml().safe_dump({"companies": companies}, sort_keys=False, allow_unicode=True))


def find(companies, name):
    key = (name or "").strip().lower()
    return next((c for c in companies if c["name"].strip().lower() == key), None)


def add(companies, name, domain="", ats=None, token=None, fetch=None, source="manual", **extra):
    """Add or update one company; probes the ATS APIs when ats/token aren't given."""
    from . import ats as A
    if (ats is None or token is None) and fetch is not None:
        found = A.detect(fetch, name, domain, [token] if token else None)
        ats, token = ats or found[0], token or found[1]
    entry = find(companies, name)
    if entry is None:
        entry = {"name": name}
        companies.append(entry)
    entry.update({k: v for k, v in {"domain": domain or entry.get("domain", ""), "ats": ats,
                                    "board_token": token, "source": entry.get("source", source), **extra}.items()
                  if v not in (None, "")})
    return entry


def history_companies(conn):
    """[(company, domain)] from the leads Aryan has emailed or queued (sent, replied, verified, ...)."""
    rows = conn.execute("""SELECT l.company, c.email FROM leads l LEFT JOIN contacts c ON c.id = l.contact_id
                           WHERE l.state NOT IN ('new') ORDER BY l.id""").fetchall()
    out = {}
    for r in rows:
        dom = addresses.domain(r["email"] or "")
        dom = "" if not dom or addresses.is_free(dom) else dom
        out.setdefault((r["company"] or "").strip(), dom)
        if dom and not out[(r["company"] or "").strip()]:
            out[(r["company"] or "").strip()] = dom
    return [(c, d) for c, d in out.items() if c]
