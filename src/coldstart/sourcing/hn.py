"""HN "Ask HN: Who is hiring?": the latest thread (Algolia API), its top-level comments, and an LLM
(temperature 0) that only STRUCTURES each comment. Code verifies every field against the comment:
  - company / roles: their quotes must be verbatim in the comment
  - posted_email: kept only if that exact address is literally in the comment (never de-obfuscated
    or constructed: "jobs at acme dot com" is not an address)
  - domain / apply_url: must appear in the comment's own links or text
  - blurb: verbatim substring of the comment, else dropped
Comments that don't mention any role keyword are dropped before the LLM sees them.
"""
import re

from .roles import Role, html_to_text

ALGOLIA = "https://hn.algolia.com/api/v1"
EMAIL_RE = re.compile(r"(?<![\w.+-])[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}(?![\w-])")
URL_RE = re.compile(r"https?://[^\s<>\"')\]]+")
BATCH = 8

SCHEMA = {
    "type": "object",
    "properties": {"posts": {"type": "array", "items": {"type": "object", "properties": {
        "comment_id": {"type": "string"},
        "company": {"type": "string"}, "company_quote": {"type": "string"},
        "domain": {"type": "string"},
        "roles": {"type": "array", "items": {"type": "string"}}, "roles_quote": {"type": "string"},
        "location": {"type": "string"}, "remote": {"type": "boolean"},
        "visa_note": {"type": "string"}, "posted_email": {"type": "string"}, "apply_url": {"type": "string"},
        "blurb": {"type": "string"}},
        "required": ["comment_id", "company", "company_quote", "domain", "roles", "roles_quote", "location",
                     "remote", "visa_note", "posted_email", "apply_url", "blurb"]}}},
    "required": ["posts"],
}

SYSTEM = """You turn "Who is hiring?" comments into JSON. You COPY from each comment, you never infer.
For every comment give:
- company: the company name; company_quote: the exact words of the comment that name it
- domain: the company's website domain if the comment shows it (e.g. "acme.ai"), else ""
- roles: the job titles it lists, as written; roles_quote: the exact words listing them
- location: as written (e.g. "San Francisco, CA | REMOTE (US)"); remote: true only if it says remote
- visa_note: the exact words about visas / sponsorship / citizenship, else ""
- posted_email: an email address ONLY if it is written in the comment exactly as an address
  (name@domain.tld). If it is obfuscated ("jobs at acme dot com") or absent, "".
- apply_url: a URL from the comment for applying, else ""
- blurb: one or two sentences copied verbatim from the comment describing what the company does
Copy text exactly as it appears. Never invent a company, role, address or URL."""


def latest_thread(fetch):
    """(story id, title, created_at) of the newest "Ask HN: Who is hiring?"."""
    data = fetch.get_json(f"{ALGOLIA}/search_by_date", {"tags": "story,author_whoishiring", "hitsPerPage": 20})
    for h in data.get("hits") or []:
        title = h.get("title") or ""
        if title.lower().startswith("ask hn: who is hiring"):
            return str(h["objectID"]), title, h.get("created_at", "")
    raise LookupError("no 'Ask HN: Who is hiring?' story found")


def comments(fetch, story_id):
    """Top-level comments: [{id, text, created_at, url}]."""
    item = fetch.get_json(f"{ALGOLIA}/items/{story_id}")
    out = []
    for c in item.get("children") or []:
        if not c.get("text"):
            continue
        out.append({"id": str(c["id"]), "text": html_to_text(c["text"]), "html": c["text"],
                    "created_at": (c.get("created_at") or "")[:10],
                    "url": f"https://news.ycombinator.com/item?id={c['id']}"})
    return out


def matches_keywords(text, keywords):
    t = text.lower()
    return any(k.lower() in t for k in keywords)


def _norm(s):
    return re.sub(r"\s+", " ", s or "").strip()


def _verbatim(quote, text):
    q = _norm(quote)
    return bool(q) and q.lower() in _norm(text).lower()


def _domain_in(domain, text, urls, email):
    d = (domain or "").lower().strip().removeprefix("www.")
    if not d or "." not in d:
        return ""
    hosts = {re.sub(r"^www\.", "", u.split("/")[2].lower()) for u in urls if "//" in u}
    if any(h == d or h.endswith("." + d) for h in hosts) or (email and email.lower().endswith("@" + d)):
        return d
    return d if re.search(r"(?<![\w-])" + re.escape(d) + r"(?![\w-])", text.lower()) else ""


def verify_post(p, c):
    """A Role from the LLM's structure, every field checked against comment c; None if the company
    or roles aren't verbatim in it."""
    text = c["text"]
    if not _verbatim(p.get("company_quote"), text) or _norm(p.get("company")).lower() not in _norm(
            p.get("company_quote")).lower():
        return None
    roles = [r for r in p.get("roles") or [] if r and _verbatim(r, text)]
    if not roles or not _verbatim(p.get("roles_quote"), text):
        return None
    literal = {e.lower() for e in EMAIL_RE.findall(text)} | {e.lower() for e in EMAIL_RE.findall(c.get("html") or "")}
    email = (p.get("posted_email") or "").strip()
    email = email if email.lower() in literal else ""
    urls = URL_RE.findall(c.get("html") or "") + URL_RE.findall(text)
    apply_url = p.get("apply_url") or ""
    apply_url = apply_url if any(apply_url and (u.startswith(apply_url) or apply_url.startswith(u)) for u in urls) else ""
    blurb = p.get("blurb") if _verbatim(p.get("blurb"), text) else ""
    visa = p.get("visa_note") if _verbatim(p.get("visa_note"), text) else ""
    return Role(company=_norm(p["company"]), title=roles[0], source="hn", url=c["url"],
                location=_norm(p.get("location")), remote=bool(p.get("remote")), description=text,
                posted_at=c["created_at"], domain=_domain_in(p.get("domain"), text, urls, email),
                visa_note=visa, posted_email=email, apply_url=apply_url,
                quotes={"company": p["company_quote"], "roles": p["roles_quote"], "roles_all": roles,
                        "blurb": blurb, "email": email})


def extract(llm, comments_, keywords, out=print):
    """Roles from the comments that mention a role keyword (LLM structures, code verifies)."""
    keep = [c for c in comments_ if matches_keywords(c["text"], keywords)]
    by_id = {c["id"]: c for c in keep}
    roles, dropped, failed = [], [], []
    for i in range(0, len(keep), BATCH):
        batch = keep[i:i + BATCH]
        n = i // BATCH + 1
        user = "\n\n".join(f"=== COMMENT {c['id']} ===\n{c['text']}" for c in batch)
        try:
            res = llm.complete_json(SYSTEM, user, SCHEMA)
        except Exception as e:                       # one bad batch doesn't sink the run
            out(f"  hn: batch {n} ({len(batch)} comments) failed: {type(e).__name__}: {str(e)[:120]}")
            dropped += [(c["id"], "llm_failed") for c in batch]
            failed.append({"batch": n, "comments": len(batch), "ids": [c["id"] for c in batch],
                           "error": f"{type(e).__name__}: {str(e)[:120]}"})
            continue
        seen = set()
        for p in res.get("posts") or []:
            c = by_id.get(str(p.get("comment_id")))
            if c is None or c["id"] in seen:
                continue
            seen.add(c["id"])
            r = verify_post(p, c)
            if r is None:
                dropped.append((c["id"], "not_verbatim"))
                continue
            fit = [t for t in r.quotes["roles_all"] if matches_keywords(t, keywords)]
            if not fit:
                dropped.append((c["id"], "no_matching_role"))
                continue
            r.title = fit[0]                          # the first listed role that matches a keyword
            roles.append(r)
    return roles, {"comments": len(comments_), "keyword_matches": len(keep), "dropped": dropped,
                   "failed_batches": failed}


def fetch_roles(fetch, llm, keywords, max_comments=None, out=print, only_ids=None):
    """only_ids: re-run just these comments (`source run --retry-failed`)."""
    sid, title, created = latest_thread(fetch)
    cs = comments(fetch, sid)
    if only_ids is not None:
        cs = [c for c in cs if c["id"] in set(only_ids)]
    elif max_comments:
        cs = cs[:max_comments]
    out(f"  hn: {title} ({created[:10]}): {len(cs)} top-level comments")
    roles, stats = extract(llm, cs, keywords, out=out)
    stats.update({"thread": title, "thread_id": sid})
    return roles, stats
