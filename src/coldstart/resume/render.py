"""Render a selection to a 1-page, ATS-safe PDF with Typst (renderer = "typst").

This is an APPROXIMATE format: its own template, not Aryan's Google Doc. The default renderer is
gdocs.py, which edits a copy of the original Google Doc so the format is identical.

  - template: resume/template.typ if present, else the packaged template.typ
  - output: resume/out/<company-slug>_<YYYY-MM-DD>.pdf (a _2, _3 suffix rather than overwrite a file
    an email may already have attached)
  - exactly 1 page (pypdf); if longer, drop the lowest-ranked bullet and re-render, up to 5 times
  - ATS check: the PDF's extracted text contains every section heading and every bullet's text
"""
import json
import re
import shutil
import tempfile
from pathlib import Path

from . import bank as B
from .textmatch import norm

HEADINGS = {"education": "EDUCATION", "experience": "EXPERIENCE", "projects": "PROJECTS",
            "skills": "TECHNICAL SKILLS", "achievements": "ACHIEVEMENTS"}
PACKAGED_TEMPLATE = Path(__file__).with_name("template.typ")
MAX_DROPS = 5


class RenderError(Exception):
    pass


def _link_label(url):
    u = re.sub(r"^https?://(www\.)?", "", url or "").rstrip("/")
    return re.sub(r"\.git$", "", u)


def document(bank, sel):
    """The data the template renders: everything comes from the bank or the (checked) selection."""
    h = bank["header"]
    projs = {p["id"]: p for p in bank["projects"]}
    by_cat, order = {}, []
    cats = {s["name"]: s.get("category") or "Skills" for s in bank["skills"]}
    for name in sel["skills"]:
        c = cats.get(name, "Skills")
        if c not in by_cat:
            by_cat[c] = []
            order.append(c)
        by_cat[c].append(name)
    return {
        "headings": {k: v for k, v in HEADINGS.items()},
        "header": {"name": h["name"],
                   "contact": [x for x in (h.get("location"), h.get("phone"), h.get("email")) if x],
                   "links": [{"label": _link_label(l["url"]), "url": l["url"]} for l in h.get("links") or []]},
        "education": [{k: e.get(k) or "" for k in ("school", "degree", "location", "dates")}
                      for e in bank["education"]],
        "experience": [{"org": e["org"], "title": sel["title_choice"].get(e["id"], e["official_title"]),
                        "location": e.get("location") or "", "dates": e["dates"],
                        "bullets": [B.plain(it["text"]) for it in sel["bullets"].get(e["id"], [])]}
                       for e in bank["experience"]],
        "projects": [{"name": projs[pid]["name"], "link": projs[pid].get("link") or "",
                      "link_label": _link_label(projs[pid].get("link")),
                      "bullets": [B.plain(it["text"]) for it in sel["bullets"].get(pid, [])]}
                     for pid in sel["projects"] if pid in projs],
        "skills": [{"category": c, "names": by_cat[c]} for c in order],
        "achievements": [B.plain(a["text"]) for a in bank.get("achievements") or []],
    }


def compile_pdf(data, template=None):
    try:
        import typst
    except ImportError:
        raise RenderError('typst is not installed: pip install -e ".[resume]"')
    template = Path(template) if template and Path(template).exists() else PACKAGED_TEMPLATE
    with tempfile.TemporaryDirectory() as tmp:
        shutil.copy(template, Path(tmp) / "main.typ")
        (Path(tmp) / "data.json").write_text(json.dumps(data, ensure_ascii=False))
        try:
            return typst.compile(str(Path(tmp) / "main.typ"), root=tmp)
        except Exception as e:
            raise RenderError(f"typst failed: {e}") from e


def pdf_pages_and_text(pdf_bytes):
    import io

    import pypdf
    r = pypdf.PdfReader(io.BytesIO(pdf_bytes))
    return len(r.pages), "\n".join(p.extract_text() or "" for p in r.pages)


def _squash(s):
    return "".join(norm(s).split())


def ats_missing(text, data):
    """Headings and bullets missing from the PDF's extracted text (spacing-insensitive)."""
    t = _squash(text)
    want = [data["headings"][k] for k in ("education", "experience", "projects", "skills")]
    if data["achievements"]:
        want.append(data["headings"]["achievements"])
    want += [b for e in data["experience"] for b in e["bullets"]]
    want += [b for p in data["projects"] for b in p["bullets"]]
    return [w for w in want if _squash(w) not in t]


def drop_lowest(sel, bank):
    """Remove the lowest-ranked bullet: the last-ranked bullet among sections that still have more
    than one (deepest rank first; on a tie, the section furthest down the resume). None if nothing
    can go without emptying a section."""
    order = [e["id"] for e in bank["experience"]] + list(sel["projects"])
    cands = [(len(sel["bullets"].get(s, [])), i, s) for i, s in enumerate(order)
             if len(sel["bullets"].get(s, [])) > 1]
    if not cands:
        return None
    _, _, sid = max(cands)
    return sid, sel["bullets"][sid].pop()


def out_path(out_dir, company, day):
    base = re.sub(r"[^a-z0-9]+", "-", (company or "company").lower()).strip("-") or "company"
    p = Path(out_dir) / f"{base}_{day.isoformat()}.pdf"
    i = 2
    while p.exists():
        p = Path(out_dir) / f"{base}_{day.isoformat()}_{i}.pdf"
        i += 1
    return p


def render(bank, sel, *, path, template=None, max_drops=MAX_DROPS):
    """Render to `path`. Returns (selection actually rendered, dropped [(section, bullet)]).
    Raises RenderError if it can't fit on one page in max_drops drops, or the ATS check fails."""
    sel = json.loads(json.dumps(sel))
    dropped = []
    while True:
        data = document(bank, sel)
        pdf = compile_pdf(data, template)
        pages, text = pdf_pages_and_text(pdf)
        if pages == 1:
            break
        if len(dropped) >= max_drops:
            raise RenderError(f"still {pages} pages after dropping {len(dropped)} bullets")
        d = drop_lowest(sel, bank)
        if d is None:
            raise RenderError(f"{pages} pages and every section is down to one bullet")
        dropped.append((d[0], d[1]["bank_id"]))
    missing = ats_missing(text, data)
    if missing:
        raise RenderError("ATS check: the PDF text is missing " + "; ".join(repr(m[:60]) for m in missing))
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(pdf)
    return sel, dropped
