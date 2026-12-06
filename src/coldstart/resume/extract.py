"""`coldstart resume extract <pdf>`: PDF text -> LLM structuring -> resume/bank.yaml.

The LLM only sorts the resume's own text into fields. Code then assigns ids, derives `numbers`,
sets approved_titles = [official_title], every skill to 'proficient' and reviewed: false, and diffs
the result against the PDF: every bullet must appear in the PDF text (fuzzy >= 0.9), every other
field (names, titles, dates, skills) must appear exactly (ignoring spacing and punctuation), and
every link must be one of the PDF's own link targets. Any miss fails the extraction: no invented
content, even at this step.
"""
import re

from . import bank as B
from .textmatch import contains, similarity

BULLET_THRESHOLD = 0.9

_BULLET = {"type": "object", "properties": {"text": {"type": "string"},
                                           "tags": {"type": "array", "items": {"type": "string"}}},
           "required": ["text", "tags"]}
EXTRACT_SCHEMA = {
    "type": "object",
    "properties": {
        "header": {"type": "object", "properties": {
            "name": {"type": "string"}, "email": {"type": "string"}, "phone": {"type": "string"},
            "location": {"type": "string"},
            "links": {"type": "array", "items": {"type": "object", "properties": {
                "label": {"type": "string"}, "url": {"type": "string"}}, "required": ["label", "url"]}}},
            "required": ["name", "email", "phone", "location", "links"]},
        "education": {"type": "array", "items": {"type": "object", "properties": {
            "school": {"type": "string"}, "degree": {"type": "string"}, "location": {"type": "string"},
            "dates": {"type": "string"}}, "required": ["school", "degree", "location", "dates"]}},
        "experience": {"type": "array", "items": {"type": "object", "properties": {
            "org": {"type": "string"}, "official_title": {"type": "string"}, "dates": {"type": "string"},
            "location": {"type": "string"}, "link": {"type": "string"},
            "bullets": {"type": "array", "items": _BULLET}},
            "required": ["org", "official_title", "dates", "location", "bullets"]}},
        "projects": {"type": "array", "items": {"type": "object", "properties": {
            "name": {"type": "string"}, "link": {"type": "string"},
            "tags": {"type": "array", "items": {"type": "string"}},
            "bullets": {"type": "array", "items": _BULLET}}, "required": ["name", "link", "tags", "bullets"]}},
        "skills": {"type": "array", "items": {"type": "object", "properties": {
            "name": {"type": "string"}, "category": {"type": "string"}}, "required": ["name", "category"]}},
        "achievements": {"type": "array", "items": {"type": "object", "properties": {
            "text": {"type": "string"}}, "required": ["text"]}},
    },
    "required": ["header", "education", "experience", "projects", "skills", "achievements"],
}

EXTRACT_SYSTEM = """You convert the text of a resume into structured JSON. You COPY, you never write.
- Every bullet's text is copied verbatim from the resume text: same words, same numbers, same order. You may
  only fix spacing that PDF extraction broke ("Los Angeles,California" -> "Los Angeles, California") and
  drop a trailing link label such as "(GitHub)" or "- Demo | GitHub". Never shorten, merge, split or
  improve a bullet. A bullet that wraps across lines in the text is ONE bullet.
- org, official_title, dates, location, school, degree, skill names and project names: copied exactly.
- skills: one entry per comma-separated item, category = the label before the colon ("Languages",
  "Machine Learning", ...).
- tags: 2-5 short lowercase topic tags per bullet and project (e.g. "llm", "inference", "nlp", "rl",
  "mlops", "computer-vision"). Tags are metadata, never shown on the resume.
- links: use ONLY urls from the LINKS list. Header links get a label (LinkedIn, GitHub, Portfolio).
  A project's or role's link is the LINKS url that belongs to it, or "" if none clearly does.
- Do not include anything that is not in the resume text."""


def pdf_text(path):
    try:
        import pypdf
    except ImportError:
        raise B.BankError('pypdf is not installed: pip install -e ".[resume]"')
    return "\n".join(page.extract_text() or "" for page in pypdf.PdfReader(str(path)).pages)


def pdf_links(path):
    """Every URI link target in the PDF (mailto: excluded), in page order."""
    import pypdf
    out = []
    for page in pypdf.PdfReader(str(path)).pages:
        for a in page.get("/Annots") or []:
            a = a.get_object()
            uri = (a.get("/A") or {}).get("/URI")
            if uri and not str(uri).startswith("mailto:") and str(uri) not in out:
                out.append(str(uri))
    return out


def slug(s, n=24):
    return re.sub(r"[^a-z0-9]+", "-", (s or "").lower()).strip("-")[:n].strip("-") or "x"


def _unique(base, used):
    i, cand = 2, base
    while cand in used:
        cand, i = f"{base}-{i}", i + 1
    used.add(cand)
    return cand


def build_bank(raw):
    """Turn the LLM's structure into a bank: ids, numbers, approved_titles, levels, reviewed: false."""
    used = set()

    def bullets(sec_id, items):
        return [{"id": f"{sec_id}-b{i}", "text": " ".join(b["text"].split()),
                 "tags": [str(t).lower() for t in b.get("tags") or []], "numbers": B.numbers(b["text"])}
                for i, b in enumerate(items, 1)]

    h = raw.get("header") or {}
    bank = {"header": {"name": h.get("name", ""), "email": h.get("email", ""), "phone": h.get("phone", ""),
                       "location": h.get("location", ""),
                       "links": [{"label": l["label"], "url": l["url"]} for l in h.get("links") or []]},
            "education": [{k: e.get(k, "") for k in ("school", "degree", "location", "dates")}
                          for e in raw.get("education") or []],
            "experience": [], "projects": [], "skills": [], "achievements": []}
    for e in raw.get("experience") or []:
        eid = _unique(slug(e["org"]), used)
        entry = {"id": eid, "org": e["org"], "official_title": e["official_title"],
                 "approved_titles": [e["official_title"]], "dates": e["dates"], "location": e.get("location", "")}
        if e.get("link"):
            entry["link"] = e["link"]
        entry["bullets"] = bullets(eid, e.get("bullets") or [])
        bank["experience"].append(entry)
    for p in raw.get("projects") or []:
        pid = _unique(slug(p["name"]), used)
        bank["projects"].append({"id": pid, "name": p["name"], "link": p.get("link", ""),
                                 "tags": [str(t).lower() for t in p.get("tags") or []],
                                 "bullets": bullets(pid, p.get("bullets") or [])})
    seen = set()
    for s in raw.get("skills") or []:
        name = " ".join(str(s["name"]).split())
        if name and name.lower() not in seen:
            seen.add(name.lower())
            bank["skills"].append({"name": name, "category": s.get("category", ""), "level": "proficient"})
    for i, a in enumerate(raw.get("achievements") or [], 1):
        bank["achievements"].append({"id": f"ach-{i}", "text": " ".join(a["text"].split())})
    bank["reviewed"] = False
    return bank


def _url(u):
    return (u or "").strip().rstrip("/").lower()


def verify(bank, text, links):
    """Problems where the bank says something the PDF doesn't (empty = faithful)."""
    p = []
    allowed = {_url(u) for u in links}

    def exact(value, where):
        if value and not contains(text, value):
            p.append(f"{where}: {value!r} is not in the PDF text")

    def link(u, where):
        if u and _url(u) not in allowed:
            p.append(f"{where}: link {u!r} is not a link in the PDF")

    def bullet(b, where):
        r = similarity(B.plain(b["text"]), text)
        if r < BULLET_THRESHOLD:
            p.append(f"{where} ({b.get('id', '')}): not in the PDF text (best match {r:.2f} < "
                     f"{BULLET_THRESHOLD}): {b['text'][:90]!r}")

    h = bank["header"]
    for k in ("name", "email", "phone"):
        exact(h.get(k), f"header.{k}")
    for l in h.get("links") or []:
        link(l.get("url"), "header.links")
    for i, e in enumerate(bank["education"]):
        for k in ("school", "degree", "location", "dates"):
            exact(e.get(k), f"education[{i}].{k}")
    for e in bank["experience"]:
        for k in ("org", "official_title", "location", "dates"):
            exact(e.get(k), f"experience {e['id']}.{k}")
        link(e.get("link"), f"experience {e['id']}")
        for b in e["bullets"]:
            bullet(b, f"experience {e['id']}")
    for pr in bank["projects"]:
        exact(pr.get("name"), f"project {pr['id']}.name")
        link(pr.get("link"), f"project {pr['id']}")
        for b in pr["bullets"]:
            bullet(b, f"project {pr['id']}")
    for s in bank["skills"]:
        exact(s["name"], "skill")
        exact(s.get("category"), f"skill {s['name']}.category")
    for a in bank.get("achievements") or []:
        bullet(a, "achievement")
    return p


class ExtractionError(B.BankError):
    def __init__(self, problems, bank=None):
        super().__init__("extraction does not match the PDF:\n  " + "\n  ".join(problems))
        self.problems, self.bank = problems, bank


def extract(pdf, llm, out_path, *, force=False):
    """Structure the PDF into a bank, verify it against the PDF, write it. Raises ExtractionError
    (nothing written) if any field isn't in the PDF; refuses to overwrite an existing bank unless
    force (it may hold your review edits)."""
    from pathlib import Path
    out_path = Path(out_path)
    if out_path.exists() and not force:
        raise B.BankError(f"{out_path} already exists (it may hold your review edits); "
                          "pass --force to overwrite it")
    text, links = pdf_text(pdf), pdf_links(pdf)
    if not text.strip():
        raise B.BankError(f"{pdf}: no extractable text (a scanned PDF?)")
    user = ("LINKS (the only urls you may use):\n" + "\n".join(links or ["(none)"])
            + "\n\nRESUME TEXT:\n" + text)
    raw = llm.complete_json(EXTRACT_SYSTEM, user, EXTRACT_SCHEMA)
    bank = build_bank(raw)
    problems = verify(bank, text, links) + B.check(bank)
    if problems:
        raise ExtractionError(problems, bank)
    B.save(bank, out_path)
    return bank
