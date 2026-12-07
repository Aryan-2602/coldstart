"""Render a tailored resume through Aryan's own Google Doc, so the format is IDENTICAL to his resume.

  1. drive.files.copy(template_doc_id) -> "Resume – <Company> – <date>" in the out folder. The template
     itself is never written: every write goes through Guarded, which raises TemplateWriteError for it.
  2. documents.get the copy and map it to the bank (map_layout): a role/project is found by its header
     paragraph (org / project name), each bullet paragraph by its text (markup stripped, fuzzy >= 0.9),
     each skills line by its "<Category>:" label.
  3. One documents.batchUpdate, its edits processed from the END of the document backwards so earlier
     indexes stay valid (build_requests):
       - replace a bullet: insert the new plain text after the old text's first character (so it
         inherits that paragraph's own character style), delete the old text, then set ONLY bold and
         link (clear both, then bold spans and links from the **…** / [text](url) markup)
       - drop a bullet / project: delete its whole paragraph range (a project's header + bullets)
       - more bullets than a slot has, or a project moved: new paragraphs are made only by splitting an
         existing paragraph of the same kind (which copies its paragraph style); a moved project's
         header text runs are copied with their original text styles. No paragraph style is ever made up.
       - title swap: replace only the title text on the role's title line (tab + date untouched)
       - skills: replace the comma list after each "<Category>:" label (label untouched)
  4. drive.files.export(application/pdf) -> resume/out/<company>_<date>.pdf. Each skills line must
     fit on ONE line: if one wraps, drop its least relevant (last) skill and redo in a fresh copy,
     before any bullet is dropped. Then it must be exactly 1 page, else drop the lowest-ranked bullet
     and redo in a fresh copy (<= 5 times).
  5. fidelity.check against the original PDF; any difference fails the version.
"""
import io
import re
from dataclasses import dataclass, field

from . import bank as B
from . import fidelity as FID
from . import skills as SK
from .render import RenderError, drop_lowest
from .textmatch import alnum, norm, similarity

FOLDER_MIME = "application/vnd.google-apps.folder"
BULLET_GLYPH_RE = re.compile(r"^[ \t]*[●•▪◦·■➢►–-][ \t]*")
MATCH_THRESHOLD = 0.9


class TemplateWriteError(Exception):
    """Something tried to write to the template doc. This must never happen."""


class GDocsError(RenderError):
    pass


def u16(s):
    """Google Docs indexes count UTF-16 code units."""
    return len(s.encode("utf-16-le")) // 2


# ---- clients -------------------------------------------------------------------

class GoogleClients:
    """Thin wrapper over the Docs and Drive APIs (google-api-python-client)."""

    def __init__(self, creds):
        from googleapiclient.discovery import build
        self.docs = build("docs", "v1", credentials=creds, cache_discovery=False)
        self.drive = build("drive", "v3", credentials=creds, cache_discovery=False)

    def copy(self, file_id, name, parent):
        body = {"name": name, **({"parents": [parent]} if parent else {})}
        return self.drive.files().copy(fileId=file_id, body=body, fields="id",
                                       supportsAllDrives=True).execute()["id"]

    def get(self, doc_id):
        return self.docs.documents().get(documentId=doc_id).execute()

    def batch_update(self, doc_id, requests):
        return self.docs.documents().batchUpdate(documentId=doc_id, body={"requests": requests}).execute()

    def export_pdf(self, file_id):
        return self.drive.files().export(fileId=file_id, mimeType="application/pdf").execute()

    def delete(self, file_id):
        return self.drive.files().delete(fileId=file_id, supportsAllDrives=True).execute()

    def folder(self, name):
        q = f"mimeType='{FOLDER_MIME}' and name='{name.replace(chr(39), chr(92) + chr(39))}' and trashed=false"
        hits = self.drive.files().list(q=q, fields="files(id,name)", spaces="drive").execute().get("files", [])
        if hits:
            return hits[0]["id"]
        return self.drive.files().create(body={"name": name, "mimeType": FOLDER_MIME}, fields="id").execute()["id"]


class Guarded:
    """Every write goes through here, and none may target the template doc."""

    WRITES = ("batch_update", "delete")

    def __init__(self, client, template_id):
        if not template_id:
            raise GDocsError("set [resume] template_doc_id (the id in your resume Google Doc's URL)")
        self.client, self.template_id = client, template_id

    def _guard(self, file_id):
        if file_id == self.template_id:
            raise TemplateWriteError(f"refusing to write to the template doc {file_id}")

    def copy(self, file_id, name, parent):
        new_id = self.client.copy(file_id, name, parent)
        assert new_id != self.template_id, "a copy must be a new document"
        return new_id

    def get(self, doc_id):
        return self.client.get(doc_id)

    def export_pdf(self, file_id):
        return self.client.export_pdf(file_id)

    def folder(self, name):
        return self.client.folder(name)

    def batch_update(self, doc_id, requests):
        self._guard(doc_id)
        return self.client.batch_update(doc_id, requests)

    def delete(self, file_id):
        self._guard(file_id)
        return self.client.delete(file_id)


# ---- document structure ------------------------------------------------------------

@dataclass
class Run:
    start: int
    end: int
    text: str
    style: dict


@dataclass
class Para:
    start: int
    end: int
    text: str                    # includes the trailing "\n"
    runs: list
    bullet: bool
    pstyle: dict = field(default_factory=dict)

    @property
    def body(self):
        return self.text[:-1] if self.text.endswith("\n") else self.text

    @property
    def lead(self):
        """Python length of a typed bullet glyph + spacing at the start ("●\t"), else 0."""
        m = BULLET_GLYPH_RE.match(self.body)
        return m.end() if m and (self.bullet or m.group(0).strip()) else 0

    @property
    def is_bullet(self):
        return self.bullet or bool(re.match(r"^[ \t]*[●•▪◦·■➢►]", self.body))

    def at(self, offset):
        """Doc index of a Python offset into this paragraph's text."""
        return self.start + u16(self.text[:offset])

    @property
    def content_end(self):
        return self.at(len(self.body))


def paragraphs(doc):
    out = []

    def walk(content):
        for el in content or []:
            if "paragraph" in el:
                p, runs, text = el["paragraph"], [], ""
                for e in p.get("elements", []):
                    if "textRun" in e:
                        t, st = e["textRun"].get("content", ""), e["textRun"].get("textStyle", {})
                    else:   # inline objects, page breaks...: keep their index width
                        t, st = "￼" * (e["endIndex"] - e["startIndex"]), {}
                    runs.append(Run(e["startIndex"], e["endIndex"], t, st))
                    text += t
                out.append(Para(el["startIndex"], el["endIndex"], text, runs, bool(p.get("bullet")),
                                p.get("paragraphStyle") or {}))
            elif "table" in el:
                for row in el["table"].get("tableRows", []):
                    for cell in row.get("tableCells", []):
                        walk(cell.get("content"))
            elif "tableOfContents" in el:
                walk(el["tableOfContents"].get("content"))

    walk(doc["body"]["content"])
    return sorted(out, key=lambda p: p.start)


@dataclass
class Section:
    kind: str
    id: str
    header: Para
    title_para: Para = None
    title_text: str = ""
    bullets: list = field(default_factory=list)       # [(Para, bank_id)]

    @property
    def last(self):
        return self.bullets[-1][0] if self.bullets else (self.title_para or self.header)


@dataclass
class Layout:
    sections: dict                 # id -> Section, in document order
    skills: dict                   # category -> (Para, offset just after "<Category>:" + spacing)
    body_end: int
    problems: list
    achievements: list = field(default_factory=list)      # [(Para, achievement id)]


def in_template(item, main_source):
    """Is this bank item on the main resume (so it must be found in the template doc)?"""
    if main_source is None:
        return True
    return item.get("source") in (None, main_source) or main_source in (item.get("also_in") or [])


def map_layout(doc, bank, main_source=None):
    """Map the doc to the bank. With main_source, only items that come from the main resume (no
    `source`, or that file) must be found; items merged from other resumes may be absent."""
    paras = paragraphs(doc)
    problems, sections, used = [], {}, set()
    body_end = max(p.end for p in paras) if paras else 1
    wanted = [("experience", e["id"], e["org"], e) for e in bank["experience"]] + \
             [("project", p["id"], p["name"], p) for p in bank["projects"]]
    for kind, sid, name, entry in wanted:
        hit = next((i for i, p in enumerate(paras) if i not in used and not p.is_bullet
                    and alnum(name) and alnum(p.body).startswith(alnum(name))), None)
        if hit is None:
            if in_template(entry, main_source):
                problems.append(f"{kind} {sid}: no header paragraph starting with {name!r}")
            continue
        used.add(hit)
        sec = Section(kind, sid, paras[hit])
        j = hit + 1
        if kind == "experience":
            titles = [entry["official_title"]] + [t for t in entry["approved_titles"] if t != entry["official_title"]]
            head = paras[hit].body
            cands = []
            if "\u000b" in head:
                cands.append(paras[hit])
            if hit + 1 < len(paras) and not paras[hit + 1].is_bullet:
                cands.append(paras[hit + 1])
            for cand in cands:
                t = next((t for t in titles if t in cand.body.split("\u000b")[-1]), None)
                if t:
                    sec.title_para, sec.title_text = cand, t
                    break
            if sec.title_para is None:
                problems.append(f"experience {sid}: title line with {entry['official_title']!r} not found")
            elif sec.title_para is not paras[hit]:
                j = hit + 2
        bank_bullets = entry.get("bullets") or []
        while j < len(paras) and paras[j].is_bullet:
            p = paras[j]
            text = p.body[p.lead:]
            scored = sorted(((similarity(B.plain(b["text"]), text), b["id"]) for b in bank_bullets), reverse=True)
            if scored and scored[0][0] >= MATCH_THRESHOLD:
                sec.bullets.append((p, scored[0][1]))
            else:
                problems.append(f"{kind} {sid}: bullet not in the bank: {text[:70]!r}")
            j += 1
        if not sec.bullets:
            problems.append(f"{kind} {sid}: no bullet paragraphs found under {name!r}")
        sections[sid] = sec
    order = sorted(sections.values(), key=lambda s: s.header.start)
    sections = {s.id: s for s in order}
    skills = {}
    for cat in dict.fromkeys(s.get("category") for s in bank["skills"]
                             if s.get("category") and in_template(s, main_source)):
        p = next((p for p in paras if not p.is_bullet and norm(p.body).startswith(norm(cat) + ":")), None)
        if p is None:
            problems.append(f"skills: no line starting with {cat + ':'!r}")
            continue
        k = p.body.index(":") + 1
        while k < len(p.body) and p.body[k] in " \t":
            k += 1
        skills[cat] = (p, k)
    skills = dict(sorted(skills.items(), key=lambda kv: kv[1][0].start))
    achievements = []
    head = next((i for i, p in enumerate(paras) if not p.is_bullet and norm(p.body).startswith("achievement")), None)
    if head is not None:
        bank_ach = bank.get("achievements") or []
        j = head + 1
        while j < len(paras) and paras[j].is_bullet:
            text = paras[j].body[paras[j].lead:]
            scored = sorted(((similarity(B.plain(a["text"]), text), a["id"]) for a in bank_ach), reverse=True)
            if scored and scored[0][0] >= MATCH_THRESHOLD:
                achievements.append((paras[j], scored[0][1]))
            j += 1
    return Layout(sections, skills, body_end, problems, achievements)


# ---- requests ------------------------------------------------------------------------

def _range(s, e):
    return {"startIndex": s, "endIndex": e}


def _markup_requests(start, markup):
    """Set ONLY bold and link on the text at `start`: clear both, then the markup's spans."""
    plain, bold, links = B.parse_markup(markup)
    n = u16(plain)
    if not n:
        return []
    reqs = [{"updateTextStyle": {"range": _range(start, start + n), "textStyle": {"bold": False},
                                 "fields": "bold,link"}}]
    for s, e in bold:
        reqs.append({"updateTextStyle": {"range": _range(start + u16(plain[:s]), start + u16(plain[:e])),
                                         "textStyle": {"bold": True}, "fields": "bold"}})
    for s, e, url in links:
        reqs.append({"updateTextStyle": {"range": _range(start + u16(plain[:s]), start + u16(plain[:e])),
                                         "textStyle": {"link": {"url": url}}, "fields": "link"}})
    return reqs


def _replace(s, e, new):
    """Replace doc range [s, e) (non-empty) with `new`, which inherits the style of the old first char."""
    n = u16(new)
    if not n:
        return [{"deleteContentRange": {"range": _range(s, e)}}]
    reqs = [{"insertText": {"location": {"index": s + 1}, "text": new}}]
    if e > s + 1:
        reqs.append({"deleteContentRange": {"range": _range(s + 1 + n, e + n)}})
    reqs.append({"deleteContentRange": {"range": _range(s, s + 1)}})
    return reqs


@dataclass
class Op:
    anchor: int
    requests: list
    what: str


def replace_bullet(para, markup):
    s = para.at(para.lead)
    plain = B.plain(markup)
    return Op(s, _replace(s, para.content_end, plain) + _markup_requests(s, markup), f"replace bullet at {s}")


def delete_paras(first, last, body_end):
    s, e = first.start, last.end
    if e >= body_end:              # the document's final newline can't be deleted
        s, e = s - 1, e - 1
    return Op(s, [{"deleteContentRange": {"range": _range(s, e)}}], f"delete {s}-{e}")


def append_bullets(after, markups):
    """New bullet paragraphs after `after`, made by splitting it (so they copy its paragraph style).
    A typed glyph prefix is copied with its original run's text style."""
    at = after.content_end
    lead_text = after.body[:after.lead]
    lead_run = next((r for r in after.runs if r.text.strip()), None) if lead_text.strip() else None
    pieces, reqs, pos = [], [], at + 1
    for m in markups:
        pieces.append(lead_text + B.plain(m))
    text = "".join("\n" + p for p in pieces)
    reqs.append({"insertText": {"location": {"index": at}, "text": text}})
    for m in markups:
        if lead_run is not None:
            reqs.append({"updateTextStyle": {"range": _range(pos, pos + u16(lead_text)),
                                             "textStyle": lead_run.style, "fields": "*"}})
        body_at = pos + u16(lead_text)
        reqs += _markup_requests(body_at, m)
        pos = body_at + u16(B.plain(m)) + 1
    return Op(at, reqs, f"append {len(markups)} bullet(s) at {at}")


def copy_header(target, source):
    """Make `target` header paragraph's text a copy of `source`'s text runs, each with its own style."""
    runs = []
    for r in source.runs:
        t = r.text.replace("\n", "")
        if t:
            runs.append((t, r.style))
    text = "".join(t for t, _ in runs)
    s = target.start
    reqs = _replace(s, target.content_end, text)
    pos = s
    for t, st in runs:
        reqs.append({"updateTextStyle": {"range": _range(pos, pos + u16(t)), "textStyle": st, "fields": "*"}})
        pos += u16(t)
    return Op(s, reqs, f"header {source.body[:30]!r} at {s}")


def _fill_slot(ops, slot_bullets, items, bank_text, body_end):
    """Put `items` [{bank_id, text}] into a section's bullet paragraphs, in order.

    If every item is an unchanged bank bullet already in this section, in the same order, the other
    paragraphs are simply deleted (nothing is retyped). Otherwise items fill the paragraphs in order:
    changed text is replaced, extra paragraphs deleted, missing ones appended by splitting."""
    ids = [bid for _, bid in slot_bullets]
    kept = [it["bank_id"] for it in items]
    unchanged = all(it["text"].strip() == bank_text.get(it["bank_id"], "").strip() for it in items)
    if unchanged and all(k in ids for k in kept) and [i for i in ids if i in kept] == kept:
        for para, bid in slot_bullets:
            if bid not in kept:
                ops.append(delete_paras(para, para, body_end))
        return
    for k, it in enumerate(items[:len(slot_bullets)]):
        para, bid = slot_bullets[k]
        unchanged = bid == it["bank_id"] and it["text"].strip() == bank_text.get(bid, "").strip()
        if not unchanged:
            ops.append(replace_bullet(para, it["text"]))
    if len(items) > len(slot_bullets):
        ops.append(append_bullets(slot_bullets[-1][0], [it["text"] for it in items[len(slot_bullets):]]))
    elif len(items) < len(slot_bullets):
        ops.append(delete_paras(slot_bullets[len(items)][0], slot_bullets[-1][0], body_end))


def build_ops(layout, bank, sel):
    """Every edit as an Op; caller sorts them back-to-front."""
    ops = []
    bank_text = {bid: b["text"] for bid, (_, b) in B.bullet_index(bank).items()}
    exps = {e["id"]: e for e in bank["experience"]}
    for sid, sec in layout.sections.items():
        if sec.kind != "experience":
            continue
        title = sel["title_choice"].get(sid, exps[sid]["official_title"])
        if sec.title_para is not None and title != sec.title_text:
            p = sec.title_para
            off = p.body.rfind(sec.title_text) if "\u000b" in p.body else p.body.find(sec.title_text)
            s, e = p.at(off), p.at(off + len(sec.title_text))
            ops.append(Op(s, _replace(s, e, title), f"title {sec.title_text!r} -> {title!r}"))
        _fill_slot(ops, sec.bullets, sel["bullets"].get(sid, []), bank_text, layout.body_end)
    slots = [s for s in layout.sections.values() if s.kind == "project"]
    chosen = [p for p in sel["projects"] if p in layout.sections]
    for i, slot in enumerate(slots):
        if i >= len(chosen):
            ops.append(delete_paras(slot.header, slot.last, layout.body_end))
            continue
        src = layout.sections[chosen[i]]
        if src.id != slot.id:
            ops.append(copy_header(slot.header, src.header))
        _fill_slot(ops, slot.bullets, sel["bullets"].get(src.id, []), bank_text, layout.body_end)
    by_cat = SK.lines(bank, sel["skills"])
    for cat, (p, k) in layout.skills.items():
        names = by_cat.get(cat, [])
        if not names:
            ops.append(delete_paras(p, p, layout.body_end))
            continue
        new = ", ".join(names)
        if p.body[k:] != new:
            s = p.at(k)
            ops.append(Op(s, _replace(s, p.content_end, new) if p.content_end > s
                          else [{"insertText": {"location": {"index": s}, "text": new}}], f"skills {cat}"))
    return ops


def build_requests(layout, bank, sel):
    ops = sorted(build_ops(layout, bank, sel), key=lambda o: o.anchor, reverse=True)
    return [r for o in ops for r in o.requests]


# ---- stray fonts ---------------------------------------------------------------------------

def _family(style):
    return (style.get("weightedFontFamily") or {}).get("fontFamily")       # None = inherited


def template_fonts(doc):
    """Font families the template's visible text uses (None = the inherited default). A family that
    only ever styles whitespace (the template's own Calibri newline after "PROJECTS") is not in it."""
    return {_family(r.style) for p in paragraphs(doc) for r in p.runs if r.text.strip()}


def stray_font_requests(doc, fonts):
    """Re-style every run whose font family isn't in `fonts` with the family of the nearest run before
    it that is (whitespace runs included; the text and size are untouched). [] when clean."""
    reqs, last_ok = [], None
    runs = [r for p in paragraphs(doc) for r in p.runs]
    first_ok = next((_family(r.style) for r in runs if _family(r.style) in fonts), None)
    for r in runs:
        fam = _family(r.style)
        if fam in fonts:
            last_ok = fam
            continue
        good = last_ok if last_ok is not None or None in fonts else first_ok
        ts = {} if good is None else {"weightedFontFamily": {"fontFamily": good}}
        reqs.append({"updateTextStyle": {"range": _range(r.start, r.end), "textStyle": ts,
                                         "fields": "weightedFontFamily"}})
    return reqs


def _combo(style):
    size = (style.get("fontSize") or {}).get("magnitude")
    return (_family(style), float(size) if size is not None else None, bool(style.get("bold")),
            bool(style.get("italic")))


def template_combos(doc):
    """Every (family, size, bold, italic) the template's runs use, whitespace runs included."""
    return {_combo(r.style) for p in paragraphs(doc) for r in p.runs}


def stray_whitespace_requests(doc, combos):
    """A whitespace run (a paragraph's newline included: the PDF draws it as a space) whose
    (family, size, bold, italic) the template never uses takes the style of its paragraph's nearest
    visible run. The text's own size sets the line height, so nothing moves."""
    reqs = []
    for p in paragraphs(doc):
        visible = [r for r in p.runs if r.text.strip()]
        if not visible:
            continue                                   # spacer paragraphs keep their own size
        for i, r in enumerate(p.runs):
            if r.text.strip() or _combo(r.style) in combos:
                continue
            src = next((x for x in reversed(p.runs[:i]) if x.text.strip()), visible[0])
            st = {k: src.style[k] for k in ("bold", "italic", "fontSize", "weightedFontFamily") if k in src.style}
            reqs.append({"updateTextStyle": {"range": _range(r.start, r.end), "textStyle": st,
                                             "fields": "bold,italic,fontSize,weightedFontFamily"}})
    return reqs


def template_link_style(doc):
    """{foregroundColor?, underline?} of the template's link runs (the most common one). The original's
    links are black (inherited) and underlined; Docs makes a newly set link blue unless told otherwise."""
    from collections import Counter
    import json as _json
    seen = Counter(_json.dumps({k: r.style.get(k) for k in ("foregroundColor", "underline") if k in r.style},
                               sort_keys=True)
                   for p in paragraphs(doc) for r in p.runs if r.style.get("link"))
    if not seen:
        return None
    return _json.loads(seen.most_common(1)[0][0])


def link_style_requests(doc, link_style):
    """Every link run takes the template's link colour and underline (fields cleared where the
    template inherits them)."""
    if link_style is None:
        return []
    want = {k: link_style.get(k) for k in ("foregroundColor", "underline")}
    reqs = []
    for p in paragraphs(doc):
        for r in p.runs:
            if not r.style.get("link"):
                continue
            have = {k: r.style.get(k) for k in ("foregroundColor", "underline")}
            if have != want:
                reqs.append({"updateTextStyle": {"range": _range(r.start, r.end),
                                                 "textStyle": {k: v for k, v in want.items() if v is not None},
                                                 "fields": "foregroundColor,underline"}})
    return reqs


def clean_stray_fonts(g, doc_id, fonts, combos=None, link_style=None):
    doc = g.get(doc_id)
    reqs = stray_font_requests(doc, fonts) + link_style_requests(doc, link_style)
    if combos:
        reqs += stray_whitespace_requests(doc, combos)
    if reqs:
        g.batch_update(doc_id, reqs)
    return len(reqs)


# ---- render ------------------------------------------------------------------------------

def pages(pdf_bytes):
    import pypdf
    return len(pypdf.PdfReader(io.BytesIO(pdf_bytes)).pages)


def pdf_text(pdf_bytes):
    import pypdf
    return "\n".join(p.extract_text() or "" for p in pypdf.PdfReader(io.BytesIO(pdf_bytes)).pages)


def ats_missing(pdf_bytes, sel):
    t = "".join(norm(pdf_text(pdf_bytes)).split())
    want = [B.plain(it["text"]) for items in sel["bullets"].values() for it in items]
    return [w for w in want if "".join(norm(w).split()) not in t]


def skill_line_wraps(pdf_bytes, lines):
    """Categories whose "<Category>: a, b, c" line doesn't fit on one PDF line: the text line that
    starts with the label holds less than the whole list (the rest wrapped onto the next line)."""
    import pdfplumber
    with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
        texts = [alnum(l["text"]) for page in pdf.pages for l in page.extract_text_lines()]
    out = []
    for cat, ns in lines.items():
        if not ns:
            continue
        want = alnum(cat + ": " + ", ".join(ns))
        got = next((t for t in texts if t.startswith(alnum(cat))), None)
        if got is not None and len(got) + 2 < len(want):
            out.append(cat)
    return out


def drop_skill(sel, cat):
    """Drop the least relevant (last) skill on a category's line; None if only one is left."""
    sk = sel["skills"]
    if isinstance(sk, dict):
        if len(sk.get(cat, [])) <= 1:
            return None
        e = sk[cat].pop()
        return e["name"] if isinstance(e, dict) else str(e)
    return None


@dataclass
class GDocsResult:
    selection: dict
    dropped: list
    doc_id: str
    pdf: bytes
    problems: list          # fidelity + ATS; empty = passed
    dropped_skills: list = field(default_factory=list)     # [(category, name)] dropped so a line fits


def doc_name(company, day):
    return f"Resume – {company} – {day.isoformat()}"


def render(client, rc, bank, sel, *, company, day, out_path, original_pdf, max_drops=5,
           fidelity=FID.check, ats=None, wraps=None, max_skill_drops=12, out=print, layout_bank=None,
           main_source=None):
    import json
    from pathlib import Path
    g = Guarded(client, rc["template_doc_id"])
    folder = g.folder(rc["out_folder_name"])
    sel = json.loads(json.dumps(sel))
    fonts = template_fonts(g.get(g.template_id))           # read-only
    dropped, dropped_skills = [], []
    wraps = wraps or skill_line_wraps
    while True:
        doc_id = g.copy(g.template_id, doc_name(company, day), folder)
        doc = g.get(doc_id)
        layout = map_layout(doc, layout_bank or bank, main_source)
        if layout.problems:
            g.delete(doc_id)
            raise GDocsError("the Google Doc doesn't match the bank:\n  " + "\n  ".join(layout.problems))
        reqs = build_requests(layout, bank, sel)
        if reqs:
            g.batch_update(doc_id, reqs)
        clean_stray_fonts(g, doc_id, fonts)
        pdf = g.export_pdf(doc_id)
        # a skills line that wraps loses its least relevant skill first, before any bullet goes
        wrapped = wraps(pdf, SK.lines(bank, sel["skills"]))
        if wrapped:
            g.delete(doc_id)
            cat = wrapped[0]
            name = drop_skill(sel, cat) if len(dropped_skills) < max_skill_drops else None
            if name is None:
                raise GDocsError(f"the {cat!r} skills line still wraps"
                                 + (f" after dropping {len(dropped_skills)} skills" if dropped_skills else ""))
            dropped_skills.append((cat, name))
            out(f"  {cat} line wraps: dropped {name!r}, re-rendering in a fresh copy")
            continue
        n = pages(pdf)
        if n == 1:
            break
        g.delete(doc_id)                      # never the template: Guarded checks
        if len(dropped) >= max_drops:
            raise GDocsError(f"still {n} pages after dropping {len(dropped)} bullets")
        d = drop_lowest(sel, bank)
        if d is None:
            raise GDocsError(f"{n} pages and every section is down to one bullet")
        dropped.append((d[0], d[1]["bank_id"]))
        out(f"  {n} pages: dropped {d[1]['bank_id']}, re-rendering in a fresh copy")
    Path(out_path).parent.mkdir(parents=True, exist_ok=True)
    Path(out_path).write_bytes(pdf)
    problems = list(fidelity(original_pdf, pdf))
    problems += [f"ATS: the PDF text is missing {m[:60]!r}" for m in (ats or ats_missing)(pdf, sel)]
    return GDocsResult(sel, dropped, doc_id, pdf, problems, dropped_skills)


def render_base(client, rc, *, day, out_path, original_pdf, fidelity=FID.check):
    """Copy the template with NO content changes (only the stray-font cleanup every render gets),
    export it, compare with the original (strict)."""
    from pathlib import Path
    g = Guarded(client, rc["template_doc_id"])
    folder = g.folder(rc["out_folder_name"])
    fonts = template_fonts(g.get(g.template_id))
    doc_id = g.copy(g.template_id, f"Resume – base check – {day.isoformat()}", folder)
    clean_stray_fonts(g, doc_id, fonts)
    pdf = g.export_pdf(doc_id)
    Path(out_path).parent.mkdir(parents=True, exist_ok=True)
    Path(out_path).write_bytes(pdf)
    problems = list(fidelity(original_pdf, pdf, strict=True))
    if pages(pdf) != 1:
        problems.append(f"the export has {pages(pdf)} pages, not 1")
    return doc_id, pdf, problems
