"""The bullet bank: resume/bank.yaml (git-ignored), the only source a tailored resume may draw from.

  header {name, email, phone, location, links: [{label, url}]}
  education [{school, degree, location, dates}]
  experience [{id, org, official_title, approved_titles: [...], dates, location,
               bullets: [{id, text, tags[], numbers[]}]}]
  projects [{id, name, link, tags[], bullets: [...]}]
  skills [{name, category, level: expert|proficient|familiar|unreviewed}]
  achievements [{id, text}]
  skill_categories [{label, source}]   # the skills-line labels any of Aryan's resumes uses
  reviewed: false        # tailoring refuses to run until Aryan has reviewed titles and skill levels

Bank v2 (`coldstart resume merge`): every role / project / bullet / achievement / skill may carry
`source` (the resume PDF it came from; `also_in` lists other PDFs with the same text) and a per-item
`reviewed: false`, and a bullet may carry `conflict: <id>` (resume/conflicts.yaml). `eligible()` is
the bank tailoring sees: unreviewed items, skills at level unreviewed and conflicting bullets that
Aryan hasn't chosen are simply left out.

`numbers` is derived from the bullet's text (numbers()); `resume check` flags a stale list.

Bullet text may carry the original resume's formatting as markup: **bold** and [link text](url),
recovered from the PDF's bold font and link annotations (`coldstart resume markup`). plain() strips it;
every content check (numbers, terms, length, matching) works on the plain text.
"""
import hashlib
import re
from pathlib import Path

LEVELS = ("expert", "proficient", "familiar", "unreviewed")
USABLE_LEVELS = ("expert", "proficient")
REVIEW_MSG = "review resume/bank.yaml (titles, skill levels), then set reviewed: true"
NUMBER_RE = re.compile(r"\d+(?:[.,]\d+)*")

HEADER_COMMENT = """\
# Coldstart bullet bank (component 6). Every tailored resume is selected from this file and nothing else.
# Review before tailoring:
#   - experience[].approved_titles: titles you are willing to be shown under for that role
#     (the official title is always allowed; add e.g. "ML Engineer" only if it is honest)
#   - skills[].level: expert | proficient | familiar ("familiar" skills are never listed on a resume)
#   - every bullet's text: it was copied from your PDF; tailoring may only lightly rephrase it
# Then set `reviewed: true`.
"""


class BankError(Exception):
    pass


def _yaml():
    try:
        import yaml
    except ImportError:
        raise BankError('PyYAML is not installed: pip install -e ".[resume]"')
    return yaml


LINK_RE = re.compile(r"\[([^\]]*)\]\(([^)\s]+)\)")


def parse_markup(text):
    """(plain text, bold spans [(start, end)], links [(start, end, url)]); offsets index the plain text."""
    plain, bold, links = [], [], []
    pos, i, n = 0, 0, len(text or "")
    bold_start = None
    text = text or ""
    while i < n:
        if text.startswith("**", i):
            if bold_start is None:
                bold_start = pos
            else:
                if pos > bold_start:
                    bold.append((bold_start, pos))
                bold_start = None
            i += 2
            continue
        m = LINK_RE.match(text, i) if text[i] == "[" else None
        if m:
            inner, _, inner_links = parse_markup(m.group(1))
            start = pos
            plain.append(inner)
            pos += len(inner)
            links.append((start, pos, m.group(2)))
            i = m.end()
            continue
        plain.append(text[i])
        pos += 1
        i += 1
    if bold_start is not None and pos > bold_start:   # unclosed **: treat as bold to the end
        bold.append((bold_start, pos))
    return "".join(plain), bold, links


def plain(text):
    """The text without **bold** and [link](url) markup."""
    return parse_markup(text)[0]


def markup_bold(text):
    """The bold phrases, plain."""
    p, bold, _ = parse_markup(text)
    return [p[s:e] for s, e in bold]


def markup_urls(text):
    return [u for _, _, u in parse_markup(text)[2]]


def numbers(text):
    """Every number in the plain text ("23%" -> "23", "1.3s" -> "1.3", "10,000+" -> "10000"); link
    urls are not text, so their digits don't count."""
    return [n.replace(",", "") for n in NUMBER_RE.findall(plain(text))]


def load(path):
    path = Path(path)
    if not path.exists():
        raise BankError(f"no bullet bank at {path}: run `coldstart resume extract` first")
    try:
        data = _yaml().safe_load(path.read_text())
    except Exception as e:
        raise BankError(f"{path}: {e}")
    if not isinstance(data, dict):
        raise BankError(f"{path}: not a mapping")
    return data


def dump(bank):
    return HEADER_COMMENT + _yaml().safe_dump(bank, sort_keys=False, allow_unicode=True, width=1000)


def save(bank, path):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(dump(bank))


def sha256_file(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def require_reviewed(bank):
    if bank.get("reviewed") is not True:
        raise BankError(REVIEW_MSG)


def sections(bank):
    """id -> ("experience" | "project", entry), in resume order."""
    out = {}
    for e in bank.get("experience") or []:
        out[e["id"]] = ("experience", e)
    for p in bank.get("projects") or []:
        out[p["id"]] = ("project", p)
    return out


def bullet_index(bank):
    """bullet id -> (section id, bullet)."""
    return {b["id"]: (sid, b) for sid, (_, s) in sections(bank).items() for b in s.get("bullets") or []}


def skill_index(bank):
    """lower-cased name -> skill."""
    return {str(s["name"]).lower(): s for s in bank.get("skills") or []}


def check(bank):
    """Schema problems, as strings (empty = valid)."""
    p = []

    def need(obj, keys, where):
        for k in keys:
            if not isinstance(obj, dict) or obj.get(k) in (None, ""):
                p.append(f"{where}: missing {k}")

    need(bank, ["header"], "bank")
    need(bank.get("header") or {}, ["name", "email"], "header")
    for k in ("education", "experience", "projects", "skills"):
        if not isinstance(bank.get(k), list):
            p.append(f"bank: {k} must be a list")
    if not isinstance(bank.get("reviewed"), bool):
        p.append("bank: reviewed must be true or false")
    ids = {}

    def take(i, where):
        if i in ids:
            p.append(f"{where}: duplicate id {i!r} (also {ids[i]})")
        ids[i] = where

    def bullets(sec, where):
        bl = sec.get("bullets")
        if not isinstance(bl, list) or not bl:
            p.append(f"{where}: needs at least one bullet")
            return
        for j, b in enumerate(bl):
            w = f"{where}.bullets[{j}]"
            need(b, ["id", "text"], w)
            if not isinstance(b, dict) or not b.get("id"):
                continue
            take(b["id"], w)
            if "numbers" in b and [str(x) for x in b["numbers"] or []] != numbers(b.get("text")):
                p.append(f"{w} ({b['id']}): numbers {b['numbers']} don't match the text "
                         f"(expected {numbers(b.get('text'))}); update or delete the numbers list")
            if not isinstance(b.get("tags", []), list):
                p.append(f"{w}: tags must be a list")

    for i, e in enumerate(bank.get("education") or []):
        need(e, ["school", "degree"], f"education[{i}]")
    for i, e in enumerate(bank.get("experience") or []):
        w = f"experience[{i}]"
        need(e, ["id", "org", "official_title", "dates"], w)
        if not isinstance(e, dict):
            continue
        if e.get("id"):
            take(e["id"], w)
        titles = e.get("approved_titles")
        if not isinstance(titles, list) or not titles:
            p.append(f"{w}: approved_titles must be a non-empty list")
        elif e.get("official_title") not in titles:
            p.append(f"{w}: approved_titles must include the official title {e.get('official_title')!r}")
        bullets(e, w)
    for i, pr in enumerate(bank.get("projects") or []):
        w = f"projects[{i}]"
        need(pr, ["id", "name"], w)
        if isinstance(pr, dict):
            if pr.get("id"):
                take(pr["id"], w)
            bullets(pr, w)
    seen = set()
    for i, s in enumerate(bank.get("skills") or []):
        w = f"skills[{i}]"
        need(s, ["name", "category"], w)
        if not isinstance(s, dict):
            continue
        if s.get("level") not in LEVELS:
            p.append(f"{w} ({s.get('name')}): level must be one of {', '.join(LEVELS)}")
        n = str(s.get("name", "")).lower()
        if n in seen:
            p.append(f"{w}: duplicate skill {s.get('name')!r}")
        seen.add(n)
    for i, a in enumerate(bank.get("achievements") or []):
        need(a, ["id", "text"], f"achievements[{i}]")
        if isinstance(a, dict) and a.get("id"):
            take(a["id"], f"achievements[{i}]")
    return p


def eligible(bank, conflicts=()):
    """The part of the bank tailoring may use (a deep copy). Excluded: items with reviewed: false,
    skills at level unreviewed, and bullets in a conflict that isn't resolved in their favour
    (conflicts: [{id, items: [{id}], chosen}]). A role or project left without bullets is excluded."""
    import copy
    bank = copy.deepcopy(bank)
    chosen = {c["id"]: c.get("chosen") for c in conflicts or []}

    def ok_bullet(b):
        if b.get("reviewed") is False:
            return False
        c = b.get("conflict")
        return c is None or chosen.get(c) == b["id"]

    for key in ("experience", "projects"):
        keep = []
        for sec in bank.get(key) or []:
            if sec.get("reviewed") is False:
                continue
            sec["bullets"] = [b for b in sec.get("bullets") or [] if ok_bullet(b)]
            if sec["bullets"]:
                keep.append(sec)
        bank[key] = keep
    bank["achievements"] = [a for a in bank.get("achievements") or [] if ok_bullet(a)]
    bank["skills"] = [s for s in bank.get("skills") or [] if s.get("level") != "unreviewed"]
    return bank


def pending(bank, conflicts=()):
    """What `coldstart resume review` lists: [(kind, id, label, source)]."""
    out = []
    for e in bank.get("experience") or []:
        if e.get("reviewed") is False:
            out.append(("role", e["id"], f"{e['org']} — {e['official_title']} ({e.get('dates', '')})", e.get("source")))
        for t in e.get("titles_seen") or []:
            if t["title"] not in e.get("approved_titles", []):
                out.append(("title", e["id"], f"{e['org']}: {t['title']!r} (add to approved_titles?)", t.get("source")))
    for p in bank.get("projects") or []:
        if p.get("reviewed") is False:
            out.append(("project", p["id"], p["name"], p.get("source")))
    for sid, (_, b) in bullet_index(bank).items():
        if b.get("reviewed") is False and not b.get("conflict"):
            out.append(("bullet", sid, plain(b["text"]), b.get("source")))
    for a in bank.get("achievements") or []:
        if a.get("reviewed") is False and not a.get("conflict"):
            out.append(("achievement", a["id"], plain(a["text"]), a.get("source")))
    for s in bank.get("skills") or []:
        if s.get("level") == "unreviewed":
            out.append(("skill", s["name"], f"{s['name']} ({s.get('category', '')})", s.get("source")))
    for c in conflicts or []:
        if not c.get("chosen"):
            out.append(("conflict", c["id"], f"{len(c['items'])} versions in {c['section']}", None))
    return out


def approve(bank, ids):
    """Mark items reviewed. ids: role / project / bullet / achievement ids, skill names (-> proficient),
    'title:<role id>:<title>' (-> approved_titles), or 'all-bullets'. Returns how many changed."""
    n = 0
    idx = bullet_index(bank)
    secs = {s["id"]: s for s in (bank.get("experience") or []) + (bank.get("projects") or [])}
    achs = {a["id"]: a for a in bank.get("achievements") or []}
    for i in ids:
        if i == "all-bullets":
            for _, b in idx.values():
                if b.get("reviewed") is False and not b.get("conflict"):
                    b["reviewed"], n = True, n + 1
        elif i.startswith("title:"):
            _, rid, title = i.split(":", 2)
            e = secs.get(rid)
            if e is None or not any(t["title"] == title for t in e.get("titles_seen") or []):
                raise BankError(f"no title {title!r} seen for role {rid!r}")
            if title not in e["approved_titles"]:
                e["approved_titles"].append(title)
                n += 1
        elif i in secs:
            secs[i]["reviewed"], n = True, n + 1
        elif i in idx:
            idx[i][1]["reviewed"], n = True, n + 1
        elif i in achs:
            achs[i]["reviewed"], n = True, n + 1
        else:
            s = next((s for s in bank.get("skills") or [] if s["name"].lower() == i.lower()), None)
            if s is None:
                raise BankError(f"nothing to approve called {i!r}")
            if s.get("level") == "unreviewed":
                s["level"], n = "proficient", n + 1
    return n


def load_checked(path, *, reviewed=True):
    """Load, validate and (by default) require reviewed: true. Raises BankError."""
    bank = load(path)
    problems = check(bank)
    if problems:
        raise BankError(f"{path} is invalid:\n  " + "\n  ".join(problems))
    if reviewed:
        require_reviewed(bank)
    return bank
