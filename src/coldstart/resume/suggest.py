"""`coldstart resume suggest`: propose NEW bank entries from public sources, for Aryan to review.

Sources: public GitHub repos (REST API, unauthenticated: description + README), the personal site's
text (the page and up to 10 same-site pages it links to), and optionally LinkedIn's data export
(Positions.csv, Projects.csv, Skills.csv). LinkedIn itself is never scraped.

The LLM proposes bullets, projects and skills, each with a source URL and a verbatim quote. Code keeps
only proposals whose quote really is in that source's text, drops ones the bank already has, and
writes resume/bank.suggestions.yaml. Nothing enters bank.yaml automatically: Aryan moves entries by hand.
"""
import csv
import json
import re
import urllib.error
import urllib.parse
import urllib.request
from html.parser import HTMLParser
from pathlib import Path

from . import bank as B
from .textmatch import contains, fuzzy_in

GITHUB_API = "https://api.github.com"
MAX_REPOS = 30
MAX_SOURCE_CHARS = 6000
MAX_SITE_PAGES = 10
USER_AGENT = "coldstart-resume-suggest"


def http_get(url, headers=None, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, **(headers or {})})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", errors="replace")


class _Text(HTMLParser):
    SKIP = {"script", "style", "noscript", "svg", "head"}

    def __init__(self):
        super().__init__()
        self.parts, self.links, self._skip = [], [], 0

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP:
            self._skip += 1
        if tag == "a":
            href = dict(attrs).get("href")
            if href:
                self.links.append(href)

    def handle_endtag(self, tag):
        if tag in self.SKIP and self._skip:
            self._skip -= 1

    def handle_data(self, data):
        if not self._skip and data.strip():
            self.parts.append(data.strip())


def html_text(html):
    p = _Text()
    p.feed(html)
    return " ".join(p.parts), p.links


def github_sources(user, fetch=http_get):
    repos = json.loads(fetch(f"{GITHUB_API}/users/{urllib.parse.quote(user)}/repos?per_page=100&sort=updated"))
    out = []
    for r in [r for r in repos if not r.get("fork")][:MAX_REPOS]:
        try:
            readme = fetch(f"{GITHUB_API}/repos/{urllib.parse.quote(user)}/{urllib.parse.quote(r['name'])}/readme",
                           {"Accept": "application/vnd.github.raw"})
        except urllib.error.HTTPError as e:
            if e.code != 404:
                raise
            readme = ""
        text = "\n".join(x for x in (r.get("description") or "", readme) if x)
        if text.strip():
            out.append((r["html_url"], text[:MAX_SOURCE_CHARS]))
    return out


def site_sources(url, fetch=http_get):
    text, links = html_text(fetch(url))
    out = [(url, text[:MAX_SOURCE_CHARS])]
    host = urllib.parse.urlparse(url).netloc
    seen = {url.rstrip("/")}
    for href in links:
        u = urllib.parse.urljoin(url, href).split("#")[0].rstrip("/")
        if urllib.parse.urlparse(u).netloc != host or u in seen or re.search(r"\.(pdf|png|jpe?g|svg|zip)$", u):
            continue
        seen.add(u)
        try:
            t, _ = html_text(fetch(u))
        except (urllib.error.URLError, TimeoutError, ValueError):
            continue
        if t.strip():
            out.append((u, t[:MAX_SOURCE_CHARS]))
        if len(out) > MAX_SITE_PAGES:
            break
    return out


def linkedin_sources(export_dir):
    """Rows of LinkedIn's own data export. Source ids look like linkedin-export:Positions.csv#3."""
    out = []
    for name in ("Positions.csv", "Projects.csv", "Skills.csv"):
        p = Path(export_dir) / name
        if not p.exists():
            continue
        with p.open(newline="", encoding="utf-8-sig") as f:
            for i, row in enumerate(csv.DictReader(f), 1):
                text = " | ".join(f"{k}: {v}" for k, v in row.items() if v and v.strip())
                if text:
                    out.append((f"linkedin-export:{name}#{i}", text))
    return out


_Q = {"source_url": {"type": "string"}, "quote": {"type": "string"}}
SUGGEST_SCHEMA = {
    "type": "object",
    "properties": {
        "bullets": {"type": "array", "items": {"type": "object", "properties": {
            "target_id": {"type": "string"}, "text": {"type": "string"}, **_Q},
            "required": ["target_id", "text", "source_url", "quote"]}},
        "projects": {"type": "array", "items": {"type": "object", "properties": {
            "name": {"type": "string"}, "link": {"type": "string"},
            "bullets": {"type": "array", "items": {"type": "object", "properties": {"text": {"type": "string"}, **_Q},
                                                   "required": ["text", "source_url", "quote"]}}, **_Q},
            "required": ["name", "link", "bullets", "source_url", "quote"]}},
        "skills": {"type": "array", "items": {"type": "object", "properties": {
            "name": {"type": "string"}, "category": {"type": "string"}, **_Q},
            "required": ["name", "category", "source_url", "quote"]}},
    },
    "required": ["bullets", "projects", "skills"],
}

SUGGEST_SYSTEM = """You propose additions to Aryan's resume bullet bank from his own public material.
Propose only what the SOURCES state and the BANK doesn't already have:
- bullets: a resume bullet for an existing role or project (target_id = its id).
- projects: a project not in the bank, with 1-2 bullets.
- skills: a technology he clearly used that isn't in the bank's skills.
Every proposal (and every project bullet) needs source_url (exactly one of the SOURCE urls) and quote: an
exact passage copied VERBATIM from that source that supports it. Every number in a bullet must appear in its
quote. Do not invent results, scale or impact. Fewer, well-supported proposals beat many."""


def _bank_summary(bank):
    lines = []
    for sid, (kind, s) in B.sections(bank).items():
        lines.append(f"[{sid}] {s.get('org') or s.get('name')}")
        lines += [f"  - {b['text']}" for b in s["bullets"]]
    lines.append("SKILLS: " + ", ".join(s["name"] for s in bank["skills"]))
    return "\n".join(lines)


def _supported(item, sources, bullet_text=None):
    """The quote is verbatim in its source, and every number in the text is in the quote."""
    src = sources.get(item.get("source_url", ""))
    q = item.get("quote", "")
    if not src or not q.strip() or not contains(src, q):
        return False
    if bullet_text is not None and not set(B.numbers(bullet_text)) <= set(B.numbers(q)):
        return False
    return True


def suggest(bank, sources, llm):
    """(suggestions dict, dropped [reasons])."""
    by_url = {u: t for u, t in sources}
    user = ("BANK:\n" + _bank_summary(bank) + "\n\nSOURCES:\n"
            + "\n\n".join(f"=== {u}\n{t}" for u, t in sources))
    out = llm.complete_json(SUGGEST_SYSTEM, user, SUGGEST_SCHEMA)
    secs = B.sections(bank)
    existing = [b["text"] for _, b in B.bullet_index(bank).values()]
    skills = B.skill_index(bank)
    projects = {p["name"].lower() for p in bank["projects"]}
    keep = {"bullets": [], "projects": [], "skills": []}
    dropped = []
    for b in out.get("bullets") or []:
        if b.get("target_id") not in secs:
            dropped.append(f"bullet for unknown section {b.get('target_id')!r}: {b.get('text', '')[:60]!r}")
        elif any(fuzzy_in(b["text"], t, 0.85) for t in existing):
            dropped.append(f"already in the bank: {b['text'][:60]!r}")
        elif not _supported(b, by_url, b["text"]):
            dropped.append(f"quote not found in {b.get('source_url')} (or a number isn't in it): {b['text'][:60]!r}")
        else:
            keep["bullets"].append(b)
    for p in out.get("projects") or []:
        if p.get("name", "").lower() in projects:
            dropped.append(f"project already in the bank: {p.get('name')!r}")
            continue
        if not _supported(p, by_url):
            dropped.append(f"project quote not found in {p.get('source_url')}: {p.get('name')!r}")
            continue
        good = [b for b in p.get("bullets") or [] if _supported(b, by_url, b["text"])]
        if len(good) < len(p.get("bullets") or []):
            dropped.append(f"{p['name']}: {len(p['bullets']) - len(good)} unsupported bullet(s) removed")
        if good:
            keep["projects"].append({**p, "bullets": good})
    for s in out.get("skills") or []:
        if s.get("name", "").lower() in skills:
            continue
        if not _supported(s, by_url):
            dropped.append(f"skill quote not found in {s.get('source_url')}: {s.get('name')!r}")
        else:
            keep["skills"].append({**s, "level": "proficient"})
    return keep, dropped


SUGGESTIONS_HEADER = """\
# Suggested additions to resume/bank.yaml, each with the source and the verbatim quote that supports it.
# Nothing here is used until YOU copy an entry into bank.yaml (then give bullets an id; `resume check`
# validates). Every quote was checked to be verbatim in its source.
"""


def write(suggestions, path):
    yaml = B._yaml()
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(SUGGESTIONS_HEADER + yaml.safe_dump(suggestions, sort_keys=False, allow_unicode=True, width=1000))
