"""Filter and score roles (component 7). Every drop records its reason; every score stores its parts.

Drops (first that applies):
  seniority      title above [sourcing] seniority_max (senior / staff / principal / lead / manager / head /
                 director / VP / CTO, including "Founding Engineer -> CTO")
  posting        the posting mentions an exclude_if_posting_mentions phrase (the phrase is recorded)
  location       a non-US location, unless remote for the US / anywhere
  excluded       the company's domain is in [exclude] followup_domains or [sourcing] exclude_companies
  cooldown       someone at the company was emailed within first_email.company_cooldown_days
  in_db          the company is already in the DB (a lead with that company name or email domain)

Score (0-1) = fit x evidence + startup bonus + recency bonus, capped at 1:
  fit       the LLM puts the role in one fit_order category (with a verbatim quote from the posting):
            the first category = 1.0, each next one 1/len(fit_order) less; no category = 0
  evidence  0.25 + 0.75 x overlap x volume: overlap = matched terms / max(the posting's tech terms, 5),
            volume = min(1, matched / 3) (the posting's tech terms that Aryan's approved bullets / skills
            also name; a single shared term can't score a role above ~0.45)
  startup   +0.10 for a startup (<= 200 people when known; HN posters are assumed to be startups)
  recency   +0.05 if posted in the last 14 days
"""
import json
import re
from dataclasses import dataclass, field
from datetime import date, timedelta

from .. import addresses
from ..resume import bank as B
from ..resume.textmatch import has_term

SENIOR_RE = re.compile(r"\b(senior|sr\.?|staff|principal|lead|leader|manager|director|head|vp|vice president|"
                       r"chief|architect|distinguished|fellow|cto|ceo|coo|cso|svp|evp)\b", re.I)
US_RE = re.compile(r"\b(united states|usa|u\.s\.a?\.?|us|us-only|us only|america|san francisco|sf|bay area|"
                   r"new york|nyc|seattle|boston|austin|los angeles|chicago|palo alto|mountain view|menlo park|"
                   r"san jose|san mateo|redwood city|oakland|berkeley|denver|atlanta|miami|san diego|"
                   r"washington|dc|philadelphia|pittsburgh|portland|salt lake|nashville|raleigh|dallas|houston|"
                   r"princeton|cambridge, ma|irvine|santa monica|sunnyvale|cupertino|"
                   r"ca|ny|wa|ma|tx|co|il|ga|fl|nc|pa|or|ut|va|nj|md|mn|az|tn|mi|oh)\b", re.I)
NON_US_RE = re.compile(r"\b(london|uk|united kingdom|england|berlin|munich|germany|europe|eu|emea|paris|france|"
                       r"amsterdam|netherlands|toronto|canada|vancouver|montreal|india|bangalore|bengaluru|"
                       r"hyderabad|pune|delhi|mumbai|singapore|australia|sydney|melbourne|tel aviv|israel|dublin|"
                       r"ireland|zurich|switzerland|stockholm|sweden|spain|madrid|barcelona|lisbon|portugal|poland|"
                       r"warsaw|brazil|mexico|latam|apac|japan|tokyo|korea|seoul|china|hong kong|nigeria|kenya|"
                       r"argentina|copenhagen|denmark|oslo|norway|helsinki|finland|vienna|austria|prague|"
                       r"estonia|tallinn|cape town|dubai|uae)\b", re.I)
ANYWHERE_RE = re.compile(r"\b(anywhere|worldwide|global|globally)\b", re.I)
STARTUP_MAX = 200
RECENT_DAYS = 14

FIT_SCHEMA = {"type": "object", "properties": {"roles": {"type": "array", "items": {"type": "object", "properties": {
    "id": {"type": "string"}, "category": {"type": "string"}, "quote": {"type": "string"}},
    "required": ["id", "category", "quote"]}}}, "required": ["roles"]}
FIT_SYSTEM = """You sort job postings into ONE category each, from the CATEGORIES list (copy it exactly),
or "none" if no category fits. Judge by what the company/role actually builds, not buzzwords.
quote: the exact words of the posting (verbatim, 3-20 words) that show the category; "" for none."""


@dataclass
class Scored:
    role: object
    score: float = 0.0
    parts: dict = field(default_factory=dict)
    drop: str = None
    startup: bool = False

    @property
    def key(self):
        return (-round(self.score, 6), self.role.company.lower(), self.role.title.lower(), self.role.url)


# ---- filters ---------------------------------------------------------------------------------------

def seniority_drop(title, seniority_max="mid"):
    if seniority_max in ("senior", "any"):
        return None
    m = SENIOR_RE.search(title or "")
    return f"seniority: {m.group(0)!r} in {title!r}" if m else None


def posting_drop(role, phrases):
    text = " ".join((role.title, role.description, role.visa_note, role.location)).lower()
    for p in phrases:
        if p.lower() in text:
            return f"posting: mentions {p!r}"
    return None


def location_drop(role):
    loc = role.location or ""
    remote = role.remote or "remote" in loc.lower()
    us = bool(US_RE.search(loc))
    non = NON_US_RE.search(loc)
    if us or not non:
        return None                                     # US, or unknown: kept
    if remote and ANYWHERE_RE.search(loc):
        return None                                     # remote from anywhere includes the US
    return f"location: {loc!r} is outside the US" + (" (remote, but not for the US)" if remote else "")


def _norm_company(c):
    return re.sub(r"[^a-z0-9]", "", re.sub(r"\b(inc|llc|ltd|corp|co)\b\.?", "", (c or "").lower()))


def db_companies(conn):
    """({normalized company name: lead id}, {email domain: lead id}) for every lead in the DB."""
    names, domains = {}, {}
    for r in conn.execute("SELECT l.id, l.company, c.email FROM leads l LEFT JOIN contacts c ON c.id = l.contact_id"):
        names.setdefault(_norm_company(r["company"]), r["id"])
        d = addresses.domain(r["email"] or "")
        if d and not addresses.is_free(d):
            domains.setdefault(d, r["id"])
    return names, domains


def company_drop(conn, cfg, role, today, known=None):
    from ..queue import recent_company_contact
    sc = cfg.get("sourcing", {})
    dom = (role.domain or "").lower()
    for d in cfg["exclude"].get("followup_domains", []) + sc.get("exclude_domains", []):
        d = d.lower().lstrip("@")
        if dom and (dom == d or dom.endswith("." + d)):
            return f"excluded: domain {d}"
    for name in sc.get("exclude_companies", []):
        if _norm_company(name) == _norm_company(role.company):
            return f"excluded: company {name}"
    days = cfg["first_email"]["company_cooldown_days"]
    probe = f"x@{dom}" if dom else "x@unknown.invalid"
    r = recent_company_contact(conn, role.company, probe, today - timedelta(days=days))
    if r:
        return f"cooldown: {r['company']} was emailed {r['last_sent'][:10]} (within {days} days)"
    names, domains = known or db_companies(conn)
    lid = names.get(_norm_company(role.company)) or (domains.get(dom) if dom else None)
    if lid:
        return f"in_db: already lead #{lid}"
    return None


def filter_roles(conn, cfg, roles, today=None):
    """(kept roles, [(role, reason)] dropped)."""
    today = today or date.today()
    sc = cfg["sourcing"]
    known = db_companies(conn)
    kept, dropped = [], []
    for r in roles:
        reason = (seniority_drop(r.title, sc["seniority_max"]) or posting_drop(r, sc["exclude_if_posting_mentions"])
                  or location_drop(r) or company_drop(conn, cfg, r, today, known))
        (dropped.append((r, reason)) if reason else kept.append(r))
    return kept, dropped


# ---- scoring ------------------------------------------------------------------------------------------

DOMAIN_TERMS = ["LLM", "LLMs", "RAG", "NLP", "agents", "agentic", "inference", "serving", "fine-tuning", "evals",
                "evaluation", "embeddings", "retrieval", "computer vision", "reinforcement learning", "OCR",
                "recommendation", "MLOps", "quantization", "multimodal", "transformer", "GPU", "kernels",
                "distributed training", "vector database", "semantic search", "autonomous"]


def tech_vocab(bank):
    from ..resume.skills import _NAMES
    from ..resume.tailor import TECH_TERMS
    names = {s["name"] for s in bank.get("skills") or [] if s.get("level") not in ("familiar", "unreviewed")}
    names |= set(_NAMES.values()) | set(TECH_TERMS) | set(DOMAIN_TERMS)
    return sorted({n for n in names if len(n) > 1}, key=str.lower)


def bank_terms(bank, vocab):
    text = " ".join(B.plain(b["text"]) for _, b in B.bullet_index(bank).values())
    text += " " + " ".join(s["name"] for s in bank.get("skills") or [] if s.get("level") not in ("familiar", "unreviewed"))
    return {t.lower() for t in vocab if has_term(text, t)}


MIN_TERMS = 5          # overlap is measured against at least this many posting terms
FULL_CREDIT = 3        # matched terms needed for full evidence credit (linear below)


def evidence(role, vocab, have):
    """Overlap needs volume: matched / max(posting terms, 5), x min(1, matched / 3). One shared term
    (Bantor: "agentic") can't look like a perfect match."""
    text = f"{role.title}\n{role.description}"
    terms = sorted({t.lower() for t in vocab if has_term(text, t)})
    matched = [t for t in terms if t in have]
    overlap = len(matched) / max(len(terms), MIN_TERMS)
    volume = min(1.0, len(matched) / FULL_CREDIT)
    return {"role_terms": terms, "matched_terms": matched, "n_matched": len(matched), "overlap": round(overlap, 3),
            "volume": round(volume, 3), "evidence": round(0.25 + 0.75 * overlap * volume, 3)}


def fit_categories(llm, roles, fit_order, batch=20):
    """{role index: (category, index in fit_order or None, quote)} from the LLM, quotes verified."""
    out = {}
    for i in range(0, len(roles), batch):
        chunk = list(enumerate(roles))[i:i + batch]
        user = ("CATEGORIES:\n" + "\n".join(f"- {c}" for c in fit_order) + "\n\nPOSTINGS:\n"
                + "\n\n".join(f"=== {k} === {r.company}: {r.title}\n{r.description[:1500]}" for k, r in chunk))
        try:
            res = llm.complete_json(FIT_SYSTEM, user, FIT_SCHEMA)
        except Exception as e:
            for k, _ in chunk:
                out[k] = ("none", None, f"llm failed: {type(e).__name__}")
            continue
        got = {str(x.get("id")): x for x in res.get("roles") or []}
        for k, r in chunk:
            x = got.get(str(k)) or {}
            cat, quote = (x.get("category") or "none").strip(), (x.get("quote") or "").strip()
            idx = next((j for j, c in enumerate(fit_order) if c.lower() == cat.lower()), None)
            text = re.sub(r"\s+", " ", f"{r.title} {r.description}").lower()
            if idx is not None and (not quote or re.sub(r"\s+", " ", quote).lower() not in text):
                idx, cat = None, "none"                     # a category needs a verbatim quote
            out[k] = (cat if idx is not None else "none", idx, quote if idx is not None else "")
    return out


def is_startup(role):
    """(startup?, basis)."""
    if role.employees is not None:
        return role.employees <= STARTUP_MAX, f"{role.employees} employees"
    if role.startup is not None:
        return bool(role.startup), "watchlist"
    if role.source == "hn":
        return True, "assumed (HN Who's Hiring poster)"
    return False, "unknown"


def score_roles(llm, roles, bank, cfg, today=None):
    today = today or date.today()
    order = cfg["sourcing"]["fit_order"]
    vocab = tech_vocab(bank)
    have = bank_terms(bank, vocab)
    fits = fit_categories(llm, roles, order)
    out = []
    for k, r in enumerate(roles):
        cat, idx, quote = fits.get(k, ("none", None, ""))
        fit = round(1.0 - idx / len(order), 3) if idx is not None else 0.0
        ev = evidence(r, vocab, have)
        startup, basis = is_startup(r)
        recent = bool(r.posted_at) and r.posted_at[:10] >= (today - timedelta(days=RECENT_DAYS)).isoformat()
        parts = {"fit_category": cat, "fit_index": idx, "fit": fit, "fit_quote": quote, **ev,
                 "startup": startup, "startup_basis": basis, "startup_bonus": 0.10 if startup else 0.0,
                 "recent": recent, "recency_bonus": 0.05 if recent else 0.0}
        total = min(1.0, fit * ev["evidence"] + parts["startup_bonus"] + parts["recency_bonus"])
        parts["total"] = round(total, 4)
        out.append(Scored(r, round(total, 4), parts, startup=startup))
    out.sort(key=lambda s: s.key)
    return out


def best_per_company(scored):
    seen, out = set(), []
    for s in sorted(scored, key=lambda s: s.key):
        k = _norm_company(s.role.company)
        if k not in seen:
            seen.add(k)
            out.append(s)
    return out


def pick(scored, n, startup_share):
    """The top n (one per company), with round(n x startup_share) startups when there are enough;
    the rest of the queue from the best of the others, topped up from either side if one runs short."""
    best = best_per_company([s for s in scored if s.score > 0])
    starts = [s for s in best if s.startup]
    others = [s for s in best if not s.startup]
    n_s = min(len(starts), round(n * startup_share))
    n_o = min(len(others), n - n_s)
    chosen = starts[:n_s] + others[:n_o]
    if len(chosen) < n:
        rest = [s for s in best if s not in chosen]
        chosen += rest[:n - len(chosen)]
    return sorted(chosen, key=lambda s: s.key)


def parts_json(s):
    return json.dumps(s.parts, sort_keys=True)
