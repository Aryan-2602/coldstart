"""One contact per company (component 7), from [contacts] providers in order, each only if its key is set.

  apollo_saved  Apollo contacts search (APOLLO_API_KEY) for the company's domain; only email_status ==
                [contacts] apollo_require_status ("verified") is accepted (never guessed/extrapolated)
  crustdata     Crustdata people search at the company for recruiter / talent / founder / engineering-lead
                titles, then contact enrichment (CRUSTDATA_API_KEY); verified business emails only; stops
                at [contacts] crustdata_daily_credit_cap credits a day (tracked in sourcing_credits)
  public_page   the company's own careers / team / contact pages: only addresses literally on the page at
                the company's domain, or the address posted in the HN comment; the page URL is recorded.
                An address is NEVER constructed or guessed from a pattern.

Preference: a named recruiter/talent person > a founder/CTO (startups; an address the hiring post itself
gives counts as the poster's) > an engineering lead > a careers@-style address. A page address that is
neither careers-type nor titled (sales@, deals@, customer-rfq@) is not a hiring contact and is skipped. Every accepted contact then runs the component 1 checker (+ MX where DNS works).
"""
import os
import re
from dataclasses import dataclass, field
from datetime import date

from .. import addresses
from .http import HTTPError
from .roles import page_parts

EMAIL_RE = re.compile(r"(?<![\w.+-])[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}(?![\w-])")
RECRUITER_RE = re.compile(r"recruit|talent|people ops|people partner|people operations|\bhr\b|human resources|sourcer", re.I)
FOUNDER_RE = re.compile(r"founder|\bceo\b|\bcto\b|chief executive|chief technology|president", re.I)
ENG_LEAD_RE = re.compile(r"head of (engineering|ml|ai|machine learning|data)|engineering manager|"
                         r"(vp|vice president|director)[ ,of]+(engineering|ml|ai|machine learning)|tech lead|"
                         r"\bml lead|\bai lead|lead (ml|ai|machine learning) engineer|staff engineer", re.I)
CAREERS_LOCALS = {"careers", "career", "jobs", "job", "hiring", "recruiting", "recruitment", "talent", "work", "joinus",
                  "join"}
GENERIC_LOCALS = {"hello", "hi", "info", "contact", "team", "support", "help", "press", "media", "sales",
                  "partners", "privacy", "security", "legal", "admin", "billing", "abuse", "noreply", "no-reply"}
PAGES = ["", "careers", "jobs", "about", "team", "company", "contact", "about-us", "join"]
CRUSTDATA_TITLES = ["recruiter", "talent", "founder", "cto", "head of engineering", "engineering manager"]


@dataclass
class Contact:
    email: str
    name: str = ""
    title: str = ""
    provider: str = ""
    email_status: str = ""          # verified (Apollo / Crustdata) | published (on a page or in the posting)
    source: str = ""                # the page / posting URL, or the provider
    rank: int = 9
    kind: str = "recruiter"         # recipient_kind for compose
    checker: dict = field(default_factory=dict)
    posted: bool = False            # published in the posting itself (beats a page address of the same rank)


def rank_of(title, email, startup, posted=False):
    """(rank, recipient_kind): lower is better. None for addresses that aren't about hiring.
    An address without a known title is accepted only when it is a careers-type address, or when the
    hiring post itself gave it (at a startup that's usually the founder / hiring engineer)."""
    local = addresses.norm(email).split("@")[0].split("+")[0]
    if title and RECRUITER_RE.search(title):
        return 1, "recruiter"
    if title and FOUNDER_RE.search(title):
        return (2 if startup else 3), "engineer"
    if title and ENG_LEAD_RE.search(title):
        return 3, "engineer"
    if local in CAREERS_LOCALS:
        return 4, "recruiter"
    if local in GENERIC_LOCALS:
        return None, None
    if posted:
        return (2, "engineer") if startup else (4, "recruiter")   # the poster asked for applications here
    return None, None                                   # e.g. sales@ / deals@ / customer-rfq@ on a page


def on_domain(email, domain):
    d = addresses.domain(email) or ""
    domain = (domain or "").lower().removeprefix("www.")
    return bool(domain) and (d == domain or d.endswith("." + domain))


# ---- providers ------------------------------------------------------------------------------------------

def apollo_saved(fetch, key, company, domain, require="verified"):
    """(contacts, refused [(email, reason)])."""
    res = fetch.post_json("https://api.apollo.io/api/v1/contacts/search",
                          {"q_keywords": domain or company, "per_page": 25},
                          headers={"X-Api-Key": key, "Cache-Control": "no-cache"})
    ok, refused = [], []
    for c in res.get("contacts") or []:
        email = (c.get("email") or "").strip()
        if not email:
            continue
        if domain and not on_domain(email, domain):
            continue
        status = (c.get("email_status") or "").lower()
        if status != require:
            refused.append((email, f"apollo email_status {status or 'missing'}"))
            continue
        ok.append(Contact(email, c.get("name") or "", c.get("title") or "", "apollo_saved", "verified", "apollo"))
    return ok, refused


class CreditCap(Exception):
    pass


class Credits:
    """Per-day credit ledger (table sourcing_credits). dry_run: counted in memory only."""

    def __init__(self, conn, provider, cap, today=None, dry_run=False):
        self.conn, self.provider, self.cap, self.dry_run = conn, provider, cap, dry_run
        self.day = (today or date.today()).isoformat()
        row = conn.execute("SELECT used FROM sourcing_credits WHERE day = ? AND provider = ?",
                           (self.day, provider)).fetchone()
        self.used = row["used"] if row else 0

    def spend(self, n):
        if self.used + n > self.cap:
            raise CreditCap(f"{self.provider}: {self.used}/{self.cap} credits used today")
        self.used += n
        if not self.dry_run:
            with self.conn:
                self.conn.execute("""INSERT INTO sourcing_credits(day, provider, used) VALUES (?,?,?)
                                     ON CONFLICT(day, provider) DO UPDATE SET used = excluded.used""",
                                  (self.day, self.provider, self.used))


def crustdata(fetch, key, company, domain, credits, cfg):
    """People search at the company -> enrichment for verified business emails. Spends credits first;
    raises CreditCap when the day's cap would be passed."""
    c = cfg["contacts"]
    headers = {"Authorization": f"Token {key}"}
    credits.spend(c.get("crustdata_search_cost", 1))
    res = fetch.post_json(c.get("crustdata_search_url", "https://api.crustdata.com/screener/person/search"),
                          {"filters": [{"filter_type": "CURRENT_COMPANY", "type": "in", "value": [company]},
                                       {"filter_type": "CURRENT_TITLE", "type": "in", "value": CRUSTDATA_TITLES}],
                           "page": 1}, headers=headers)
    ok, refused = [], []
    for p in (res.get("profiles") or [])[:3]:
        url = p.get("linkedin_profile_url") or p.get("flagship_profile_url")
        if not url:
            continue
        credits.spend(c.get("crustdata_enrich_cost", 1))
        e = fetch.get_json(c.get("crustdata_enrich_url", "https://api.crustdata.com/screener/person/enrich"),
                           {"linkedin_profile_url": url, "fields": "business_email"}, headers=headers)
        e = e[0] if isinstance(e, list) and e else e
        email = (e.get("business_email") or [""])[0] if isinstance(e.get("business_email"), list) else (
            e.get("business_email") or "")
        verified = bool(e.get("business_email_verified")) or (e.get("business_email_status") == "verified")
        if not email:
            continue
        if not verified:
            refused.append((email, "crustdata email not verified"))
            continue
        if domain and not on_domain(email, domain):
            refused.append((email, f"crustdata email not at {domain}"))
            continue
        ok.append(Contact(email, p.get("name") or "", p.get("title") or p.get("current_title") or "", "crustdata",
                          "verified", "crustdata"))
    return ok, refused


def public_page(fetch, domain, posted_email="", posted_url=""):
    """Addresses literally on the company's own pages (at its domain), plus the posting's own address.
    Never constructs one."""
    ok, refused, seen = [], [], set()
    if posted_email:
        ok.append(Contact(posted_email, provider="public_page", email_status="published", source=posted_url,
                          posted=True))
        seen.add(addresses.norm(posted_email))
    if not domain:
        return ok, refused
    for page in PAGES:
        url = f"https://{domain}/{page}".rstrip("/")
        try:
            html = fetch.get_text(url)
        except (HTTPError, OSError, ValueError):
            continue
        text, _, mailtos = page_parts(html)
        for email in mailtos + EMAIL_RE.findall(text):
            email = email.strip().strip(".")
            n = addresses.norm(email)
            if n in seen:
                continue
            seen.add(n)
            if not on_domain(email, domain):
                refused.append((email, f"not at {domain}"))
                continue
            ok.append(Contact(email, provider="public_page", email_status="published", source=url))
    return ok, refused


# ---- choosing one ------------------------------------------------------------------------------------

def find_contact(fetch, cfg, role, *, startup, credits=None, check=None, dry_run=False, env=None, log=None):
    """The best contact for a role's company, or (None, notes). Providers run in order; a recruiter
    (rank 1) ends the search early. Paid providers are skipped in a dry run."""
    env = env if env is not None else os.environ
    notes, cands = [], []
    for prov in cfg["contacts"]["providers"]:
        try:
            if prov == "apollo_saved":
                key = env.get("APOLLO_API_KEY")
                if not key:
                    notes.append("apollo_saved: no APOLLO_API_KEY")
                    continue
                if dry_run:
                    notes.append("apollo_saved: skipped in a dry run (may spend credits)")
                    continue
                got, ref = apollo_saved(fetch, key, role.company, role.domain, cfg["contacts"]["apollo_require_status"])
            elif prov == "crustdata":
                key = env.get("CRUSTDATA_API_KEY")
                if not key:
                    notes.append("crustdata: no CRUSTDATA_API_KEY")
                    continue
                if dry_run:
                    notes.append("crustdata: skipped in a dry run (spends credits)")
                    continue
                got, ref = crustdata(fetch, key, role.company, role.domain, credits, cfg)
            elif prov == "public_page":
                got, ref = public_page(fetch, role.domain, role.posted_email, role.url if role.posted_email else "")
            else:
                notes.append(f"{prov}: unknown provider")
                continue
        except CreditCap as e:
            notes.append(str(e))
            continue
        except (HTTPError, OSError, ValueError) as e:
            notes.append(f"{prov}: {type(e).__name__}: {e}")
            continue
        notes += [f"{prov}: refused {em} ({why})" for em, why in ref]
        for c in got:
            r, kind = rank_of(c.title, c.email, startup, posted=c.posted)
            if r is None:
                notes.append(f"{prov}: skipped {c.email} (not a hiring address)")
                continue
            c.rank, c.kind = r, kind
            cands.append(c)
        if any(c.rank == 1 for c in cands):
            break
    for c in sorted(cands, key=lambda c: (c.rank, c.provider != "apollo_saved", not c.posted, c.email.lower())):
        if check is not None:
            res = check(c.email)
            c.checker = {k: res.get(k) for k in ("verdict", "reasons", "mx")}
            if res["verdict"] != "SEND":
                notes.append(f"checker {res['verdict']} for {c.email}: {', '.join(res['reasons'])}")
                continue
        return c, notes
    return None, notes
