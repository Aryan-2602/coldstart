"""config/watchlist.yaml: NEW target companies whose public job boards are polled for cold prospects.
Companies already in the DB are not listed here: they're polled as `monitored` (monitor.py).

  - {name, domain, ats: greenhouse|lever|ashby, board_token, startup?: bool, employees?: int, source}
"""
import re
from pathlib import Path

from ..resume.bank import _yaml

HEADER = """# Companies whose public job boards `coldstart source run` polls (component 7).
# ats: greenhouse | lever | ashby; board_token: the board's id in its public API URL.
# `coldstart watchlist add <name> --domain d` probes the three APIs to fill ats/board_token;
# `coldstart watchlist import --csv FILE` (name, domain) adds many. Companies you're already talking to
# don't belong here: they're monitored automatically.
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


NON_HIRING_RE = re.compile(r"\b(venture|ventures|capital|vc|partners|fund|investments?|talent|recruit\w*|"
                           r"staffing|search|headhunt\w*|placement|agency|consult\w*)\b", re.I)
NON_HIRING_DOMAIN_RE = re.compile(r"\.vc$|talent|recruit|staffing|partners", re.I)


def is_non_hiring(name, domain=""):
    """VCs, talent networks, recruiting / staffing agencies: they don't hire ML engineers for themselves."""
    return bool(NON_HIRING_RE.search(name or "") or NON_HIRING_DOMAIN_RE.search(domain or ""))


def prune(companies):
    """(kept, removed [(name, why)]): entries seeded from the DB (source: history) and non-hiring
    entities go; anything added by hand stays."""
    kept, removed = [], []
    for c in companies:
        if c.get("source") == "history":
            removed.append((c["name"], "seeded from the DB (those companies are monitored instead)"))
        elif is_non_hiring(c["name"], c.get("domain", "")):
            removed.append((c["name"], "not a hiring company (VC / talent network / agency)"))
        else:
            kept.append(c)
    return kept, removed


def import_csv(companies, path, fetch, in_db=lambda name, domain: False):
    """Rows (name, domain) -> watchlist entries with the ATS auto-detected. Returns a report:
    {added: [(name, ats, token)], no_board: [names], skipped: [(name, why)]}."""
    import csv
    rep = {"added": [], "no_board": [], "skipped": []}
    with open(path, newline="", encoding="utf-8-sig") as f:
        for row in csv.DictReader(f):
            row = {(k or "").strip().lower(): (v or "").strip() for k, v in row.items()}
            name, domain = row.get("name") or row.get("company") or "", row.get("domain", "")
            if not name:
                continue
            if is_non_hiring(name, domain):
                rep["skipped"].append((name, "not a hiring company (VC / talent network / agency)"))
                continue
            if in_db(name, domain):
                rep["skipped"].append((name, "already in the DB: monitored, not a new target"))
                continue
            e = add(companies, name, domain, fetch=fetch, source="import")
            if e.get("ats"):
                rep["added"].append((name, e["ats"], e["board_token"]))
            else:
                rep["no_board"].append(name)
    return rep
