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


# ---- trailing comments (Aryan's review notes survive every save) ---------------------------------

OWNER_KEYS = ("id", "name", "label", "title")
EXCLUDED_MARKERS = ("excluded by aryan", "excluded:")
_KEY_RE = re.compile(r"^(\s*)(- )?([A-Za-z_][\w-]*):(.*)$")


def _split_comment(rest):
    """' value   # note' -> ('value', 'note'); a '#' inside quotes doesn't count."""
    q = None
    for i, c in enumerate(rest):
        if q:
            if c == q:
                q = None
        elif c in "'\"":
            q = c
        elif c == "#" and (i == 0 or rest[i - 1] in " \t"):
            return rest[:i].rstrip(), rest[i + 1:].strip()
    return rest, None


def _walk_lines(text):
    """Yield (line index, owner, key, comment): owner = (list key, id/name/label/title of the item)."""
    stack, last_key = [], {}          # stack: [(dash indent, owner)]; last_key: indent -> key
    for n, line in enumerate(text.split("\n")):
        m = _KEY_RE.match(line)
        if not m or line.lstrip().startswith("#"):
            continue
        ind, dash, key, rest = len(m.group(1)), m.group(2), m.group(3), m.group(4)
        val, comment = _split_comment(rest)
        if dash:
            while stack and stack[-1][0] >= ind:
                stack.pop()
            parent = last_key.get(ind)            # PyYAML puts "- " at the parent key's indent
            owner = (parent, val.strip().strip("'\"")) if key in OWNER_KEYS else (parent, f"@{n}")
            stack.append((ind, owner))
            last_key[ind + 2] = key
            yield n, owner, key, comment
            continue
        while stack and stack[-1][0] + 2 > ind:
            stack.pop()
        owner = stack[-1][1] if stack and stack[-1][0] + 2 == ind else None
        last_key[ind] = key
        yield n, owner, key, comment


def read_comments(text):
    """{(owner, key): comment} for every `key: value  # comment` line."""
    return {(o, k): c for _, o, k, c in _walk_lines(text) if c and o is not None and not str(o[1]).startswith("@")}


def _attach(text, comments):
    lines = text.split("\n")
    for n, o, k, c in list(_walk_lines(text)):
        note = comments.get((o, k))
        if note and c is None:
            lines[n] = f"{lines[n]}   # {note}"
    return "\n".join(lines)


def _pop_overrides(obj, parent=None, out=None):
    """Collect and remove items' `_comments` ({key: note}) -> {(owner, key): note}."""
    out = {} if out is None else out
    if isinstance(obj, dict):
        notes = obj.pop("_comments", None)
        if notes:
            ownk = next((k for k in OWNER_KEYS if k in obj), None)
            if ownk:
                for k, v in notes.items():
                    out[((parent, str(obj[ownk])), k)] = v
        for k, v in obj.items():
            _pop_overrides(v, k, out)
    elif isinstance(obj, list):
        for x in obj:
            _pop_overrides(x, parent, out)
    return out


def comments_of(path):
    path = Path(path)
    return read_comments(path.read_text()) if path.exists() else {}


def excluded_by_aryan(comment):
    return bool(comment) and any(m in comment.lower() for m in EXCLUDED_MARKERS)


def save(bank, path):
    """Write the bank, keeping every trailing comment the file already has (matched by item id/name
    and key) plus any new `_comments` on items."""
    import copy
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    bank = copy.deepcopy(bank)
    comments = comments_of(path)
    comments.update(_pop_overrides(bank))
    path.write_text(_attach(dump(bank), comments))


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
        if "type" in s and s["type"] not in ("language", "framework", "ml_method", "data_infra", "tool"):
            p.append(f"{w} ({s.get('name')}): type must be language | framework | ml_method | data_infra | tool")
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
    lost = {i["id"] for c in conflicts or [] if c.get("chosen") for i in c.get("items") or []
            if i["id"] != c["chosen"]}

    def ok_bullet(b):
        if b.get("reviewed") is False or b["id"] in lost:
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


def pending(bank, conflicts=(), comments=None):
    """What `coldstart resume review` lists: [(kind, id, label, source)]. Items whose reviewed note
    says they were excluded are decided, not pending."""
    notes = {o[1]: c for (o, k), c in (comments or {}).items() if k == "reviewed" and o}

    def decided(x):
        return excluded_by_aryan(notes.get(x.get("id")) or (x.get("_comments") or {}).get("reviewed"))
    out = []
    for e in bank.get("experience") or []:
        if e.get("reviewed") is False and not decided(e):
            out.append(("role", e["id"], f"{e['org']} — {e['official_title']} ({e.get('dates', '')})", e.get("source")))
        for t in e.get("titles_seen") or []:
            if t["title"] not in e.get("approved_titles", []):
                out.append(("title", e["id"], f"{e['org']}: {t['title']!r} (add to approved_titles?)", t.get("source")))
    for p in bank.get("projects") or []:
        if p.get("reviewed") is False and not decided(p):
            out.append(("project", p["id"], p["name"], p.get("source")))
    for sid, (_, b) in bullet_index(bank).items():
        if b.get("reviewed") is False and not b.get("conflict") and not decided(b):
            out.append(("bullet", sid, plain(b["text"]), b.get("source")))
    for a in bank.get("achievements") or []:
        if a.get("reviewed") is False and not a.get("conflict") and not decided(a):
            out.append(("achievement", a["id"], plain(a["text"]), a.get("source")))
    for s in bank.get("skills") or []:
        if s.get("level") == "unreviewed":
            out.append(("skill", s["name"], f"{s['name']} ({s.get('category', '')})", s.get("source")))
    for c in conflicts or []:
        if not c.get("chosen"):
            out.append(("conflict", c["id"], f"{len(c['items'])} versions in {c['section']}", None))
    return out


FINAL_PERIOD_RE = re.compile(r"\.+(?=(?:\*\*)?\s*$)")


def from_standard(bank, item):
    main = bank.get("main_source")
    return not main or item.get("source") in (None, main) or main in (item.get("also_in") or [])


def ends_with_period(text):
    return bool(FINAL_PERIOD_RE.search(text.rstrip()))


def standard_final_period(bank):
    """Does the standard resume end its bullets with a period? (majority of its bullets)"""
    main = [b for _, b in bullet_index(bank).values() if from_standard(bank, b)]
    with_p = sum(ends_with_period(plain(b["text"])) for b in main)
    return with_p * 2 > len(main)


BOLD_MIN = 0.05
NUMBER_BOLD_RE = re.compile(r"(?<![A-Za-z0-9.\-/_])\d[\d,]*(?:\.\d+)?(?:%|x|\+|ms\b|s\b)?\+?(?![A-Za-z0-9])")


def _bold_ratio(text):
    p, bold, _ = parse_markup(text)
    return sum(e - s for s, e in bold) / max(1, len(p.strip()))


def bold_terms(bank):
    """Names house bold may set in bold, longest first: tool / tech / method names the standard resume
    sets in bold, plus the tech / platform names it uses anywhere (skills.tech_names: Docker, NVIDIA,
    CUDA, AWS, GCP, FastAPI, PostgreSQL, React, ...)."""
    from .skills import _T, same_skill
    from .tailor import TECH_TERMS, _named
    from .textmatch import alnum
    skills = [s["name"] for s in bank.get("skills") or []]
    out = set()
    for _, b in bullet_index(bank).values():
        if not from_standard(bank, b):
            continue
        for t in (x.strip(" ,;:()[]") for span in markup_bold(b["text"]) for x in span.split(",")):
            if not t or not re.search(r"[A-Za-z]", t) or "(" in t or ")" in t:
                continue
            if " " not in t and re.fullmatch(r"[A-Z][a-z-]+(?:ed|ing)", t):
                continue                                   # a sentence-initial verb ("Fine-tuned"), not a name
            words = t.split()
            named = all(_named(w, first=False) for w in words)
            known = (alnum(t) in _T or t.lower() in TECH_TERMS or any(same_skill(t, sname) for sname in skills))
            if named or known:
                out.add(t)
    from .skills import tech_names
    out.update(tech_names(bank))          # the curated tech / platform names the standard resume uses
    return sorted(out, key=len, reverse=True)


def apply_house_bold(bank, text, terms=None):
    """Bold numbers with their unit and the standard resume's bold tech names; nothing else. Keeps
    existing bold and links; never bolds inside a link."""
    from .markup import _emit
    p, bold, links = parse_markup(text)
    p = p.replace("×", "x")
    flags = [[False, None] for _ in p]
    for s, e in bold:
        for i in range(s, e):
            flags[i][0] = True
    in_link = [False] * len(p)
    for s, e, url in links:
        for i in range(s, e):
            flags[i][1] = url
            in_link[i] = True

    def mark(s, e):
        if any(in_link[s:e]):
            return
        for i in range(s, e):
            flags[i][0] = True
    for m in NUMBER_BOLD_RE.finditer(p):
        mark(m.start(), m.end())
    for t in (terms if terms is not None else bold_terms(bank)):
        for m in re.finditer(r"(?<![A-Za-z0-9])" + re.escape(t) + r"(?![A-Za-z0-9])", p):
            mark(m.start(), m.end())
    return _emit(p, [tuple(f) for f in flags])


def house_style(bank, item, text, terms=None):
    """`text` in the standard resume's conventions, for bullets taken from other resumes (the standard
    resume's own bullets are left exactly as Aryan wrote them):
      - final punctuation: no final period when the standard resume's bullets have none
      - bold: a bullet with little bold (< 5% of its characters) gets the standard convention: numbers
        with their unit (4x, 25%, 500+, 1.3s) and tech names the standard resume bolds; "×" -> "x"."""
    if from_standard(bank, item):
        return text
    if not standard_final_period(bank):
        text = FINAL_PERIOD_RE.sub("", text.rstrip())
    if _bold_ratio(text) < BOLD_MIN:
        text = apply_house_bold(bank, text, terms)
    elif "×" in text:
        text = text.replace("×", "x")
    return text


def punctuation_violations(bank, sel):
    """Selected bullets from other resumes that break the standard resume's final-punctuation convention."""
    if standard_final_period(bank):
        return []
    idx = {bid: b for bid, (_, b) in bullet_index(bank).items()}
    idx.update({a["id"]: a for a in bank.get("achievements") or []})
    out = []
    items = [it for its in (sel.get("bullets") or {}).values() for it in its] + list(sel.get("achievements") or [])
    for it in items:
        b = idx.get(it["bank_id"])
        if b is not None and not from_standard(bank, b) and ends_with_period(it["text"]):
            out.append(it["bank_id"])
    return out


def approve(bank, ids, comments=None):
    """Mark items reviewed. ids: role / project / bullet / achievement ids, skill names (-> proficient),
    'title:<role id>:<title>' (-> approved_titles), or 'all-bullets'. Returns how many changed.
    An item whose reviewed note marks it excluded ("EXCLUDED by Aryan", "excluded: ...") never flips
    back to true: approving it explicitly is an error, all-bullets skips it."""
    notes = {o[1]: c for (o, k), c in (comments or {}).items() if k == "reviewed" and o}

    def locked(x):
        return x.get("reviewed") is False and excluded_by_aryan(notes.get(x.get("id")))
    n = 0
    idx = bullet_index(bank)
    secs = {s["id"]: s for s in (bank.get("experience") or []) + (bank.get("projects") or [])}
    achs = {a["id"]: a for a in bank.get("achievements") or []}
    for i in ids:
        if i == "all-bullets":
            for _, b in idx.values():
                if b.get("reviewed") is False and not b.get("conflict") and not locked(b):
                    b["reviewed"], n = True, n + 1
        elif i.startswith("title:"):
            _, rid, title = i.split(":", 2)
            e = secs.get(rid)
            if e is None or not any(t["title"] == title for t in e.get("titles_seen") or []):
                raise BankError(f"no title {title!r} seen for role {rid!r}")
            if title not in e["approved_titles"]:
                e["approved_titles"].append(title)
                n += 1
        elif i in secs or i in idx or i in achs:
            x = secs.get(i) or (idx[i][1] if i in idx else achs[i])
            if locked(x):
                raise BankError(f"{i} is excluded ({notes[i]}); edit bank.yaml yourself to bring it back")
            x["reviewed"], n = True, n + 1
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
