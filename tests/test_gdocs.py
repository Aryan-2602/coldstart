"""Google Docs renderer: a fake Docs/Drive that applies batchUpdate requests to a fixture document
model (same index rules as Google Docs: 1-based, UTF-16, newline ends a paragraph). No network."""
import copy
import io
import json

import pytest

pytest.importorskip("pypdf")

from coldstart import config
from coldstart.resume import bank as B
from coldstart.resume import gdocs as G
from coldstart.resume import tailor as T

TEMPLATE = "TEMPLATE-DOC"
TNR = {"weightedFontFamily": {"fontFamily": "Times New Roman", "weight": 400},
       "fontSize": {"magnitude": 10, "unit": "PT"}}


def st(**kw):
    return {**copy.deepcopy(TNR), **kw}


GH = {"link": {"url": "https://gh/a"}}
TAB_PS = {"tabStops": [{"offset": {"magnitude": 540, "unit": "PT"}, "alignment": "END"}]}
BULLET_PS = {"indentFirstLine": {"magnitude": -0.5, "unit": "PT"}, "indentStart": {"magnitude": 18.75, "unit": "PT"}}

# (runs [(text, style)], bullet?)
FIXTURE = [
    ([("ARYAN MAHESHWARI", st(bold=True))], False),
    ([("PROFESSIONAL EXPERIENCE", st(bold=True))], False),
    ([("Acme AI", st(bold=True)), ("\tLos Angeles", st())], False),
    ([("AI Engineer", st(italic=True)), ("\tJan 2024-Present", st())], False),
    ([("Reduced latency by ", st()), ("23%", st(bold=True)), (" using Dialogflow (", st()),
      ("GitHub", st(**GH)), (")", st())], True),
    ([("Built a ", st()), ("retrieval", st(bold=True)), (" pipeline with 80% precision", st())], True),
    ([("Beta Labs", st(bold=True)), ("\tSan Francisco", st())], False),
    ([("ML Engineer", st(italic=True)), ("\tJun 2025-Present", st())], False),
    ([("Trained PPO agents across ", st()), ("500", st(bold=True)), (" runs", st())], True),
    ([("PROJECTS", st(bold=True))], False),
    ([("Inferno", st(bold=True)), (" (", st()), ("GitHub", st(link={"url": "https://gh/inferno"})), (")", st())], False),
    ([("Built Inferno, an inference engine with INT8 quantization", st())], True),
    ([("Added speculative decoding to Inferno", st())], True),
    ([("Clausewise", st(bold=True)), (" (", st()), ("GitHub", st(link={"url": "https://gh/clause"})), (")", st())],
     False),
    ([("Fine-tuned a model with ", st()), ("QLoRA", st(bold=True)), (" for 41-class classification", st())], True),
    ([("TECHNICAL SKILLS", st(bold=True))], False),
    ([("Languages:", st(bold=True)), (" Python, Go, Rust", st())], False),
    ([("Machine Learning:", st(bold=True)), (" PyTorch, vLLM", st())], False),
    ([("ACHIEVEMENTS", st(bold=True))], False),
    ([("Won 1st place", st())], True),
]

A1 = "Reduced latency by **23%** using Dialogflow ([GitHub](https://gh/a))"
A2 = "Built a **retrieval** pipeline with 80% precision"
B1 = "Trained PPO agents across **500** runs"
I1 = "Built Inferno, an inference engine with INT8 quantization"
I2 = "Added speculative decoding to Inferno"
C1 = "Fine-tuned a model with **QLoRA** for 41-class classification"


def bank():
    def b(i, t):
        return {"id": i, "text": t, "tags": [], "numbers": B.numbers(t)}
    return {
        "header": {"name": "Aryan Maheshwari", "email": "a@x.dev", "links": []},
        "education": [],
        "experience": [
            {"id": "acme", "org": "Acme AI", "official_title": "AI Engineer", "approved_titles": ["AI Engineer"],
             "dates": "Jan 2024-Present", "location": "Los Angeles", "bullets": [b("a1", A1), b("a2", A2)]},
            {"id": "beta", "org": "Beta Labs", "official_title": "ML Engineer",
             "approved_titles": ["ML Engineer", "Machine Learning Engineer"], "dates": "Jun 2025-Present",
             "location": "San Francisco", "bullets": [b("b1", B1)]}],
        "projects": [
            {"id": "inferno", "name": "Inferno", "link": "https://gh/inferno", "tags": [],
             "bullets": [b("i1", I1), b("i2", I2)]},
            {"id": "clausewise", "name": "Clausewise", "link": "https://gh/clause", "tags": [], "bullets": [b("c1", C1)]}],
        "skills": [{"name": "Python", "category": "Languages", "level": "expert"},
                   {"name": "Go", "category": "Languages", "level": "proficient"},
                   {"name": "Rust", "category": "Languages", "level": "proficient"},
                   {"name": "PyTorch", "category": "Machine Learning", "level": "proficient"},
                   {"name": "vLLM", "category": "Machine Learning", "level": "proficient"}],
        "achievements": [], "reviewed": True}


class FakeDoc:
    """Characters with styles; each "\\n" carries its paragraph's bullet flag. Index i = chars[i-1]."""

    def __init__(self, spec):
        self.chars = []
        for runs, bullet, *ps in spec:
            pstyle = ps[0] if ps else (BULLET_PS if bullet else (TAB_PS if any("\t" in t for t, _ in runs) else {}))
            for text, style in runs:
                self.chars += [{"c": c, "style": copy.deepcopy(style)} for c in text]
            self.chars.append({"c": "\n", "style": copy.deepcopy(runs[-1][1]), "bullet": bullet,
                               "pstyle": copy.deepcopy(pstyle)})

    def _para_nl(self, pos):
        for ch in self.chars[pos:]:
            if ch["c"] == "\n":
                return ch
        return {"bullet": False, "pstyle": {}}

    def _para_meta(self, pos):
        return self._para_nl(pos)["bullet"]

    def _newlines(self, s, e):
        """The newline chars of every paragraph overlapping [s, e)."""
        out, start = [], 1
        for i, ch in enumerate(self.chars, 1):
            if ch["c"] == "\n":
                if start < e and i + 1 > s:
                    out.append(ch)
                start = i + 1
        return out

    def insert(self, index, text):
        pos = index - 1
        assert 1 <= index <= len(self.chars), index
        src = self.chars[pos - 1] if pos > 0 and self.chars[pos - 1]["c"] != "\n" else self.chars[pos]
        nl = self._para_nl(pos)
        new = []
        for c in text:
            ch = {"c": c, "style": copy.deepcopy(src["style"])}
            if c == "\n":
                ch["bullet"], ch["pstyle"] = nl["bullet"], copy.deepcopy(nl.get("pstyle", {}))
            new.append(ch)
        self.chars[pos:pos] = new

    def delete(self, s, e):
        assert 1 <= s < e <= len(self.chars) + 1, (s, e)
        assert e <= len(self.chars), "can't delete the final newline"
        del self.chars[s - 1:e - 1]

    def style(self, s, e, text_style, fields):
        for ch in self.chars[s - 1:e - 1]:
            if fields == "*":
                ch["style"] = copy.deepcopy(text_style)
                continue
            for f in fields.split(","):
                if f in text_style:
                    ch["style"][f] = copy.deepcopy(text_style[f])
                else:
                    ch["style"].pop(f, None)

    def apply(self, req):
        (kind, r), = req.items()
        if kind == "insertText":
            self.insert(r["location"]["index"], r["text"])
        elif kind == "deleteContentRange":
            self.delete(r["range"]["startIndex"], r["range"]["endIndex"])
        elif kind == "updateTextStyle":
            self.style(r["range"]["startIndex"], r["range"]["endIndex"], r["textStyle"], r["fields"])
        elif kind == "createParagraphBullets":
            assert r["bulletPreset"] == "BULLET_DISC_CIRCLE_SQUARE"
            for nl in self._newlines(r["range"]["startIndex"], r["range"]["endIndex"]):
                nl["bullet"] = "new-list"
        elif kind == "deleteParagraphBullets":
            for nl in self._newlines(r["range"]["startIndex"], r["range"]["endIndex"]):
                nl["bullet"] = False
        elif kind == "updateParagraphStyle":
            for nl in self._newlines(r["range"]["startIndex"], r["range"]["endIndex"]):
                for f in r["fields"].split(","):
                    if f in r["paragraphStyle"]:
                        nl["pstyle"][f] = copy.deepcopy(r["paragraphStyle"][f])
                    else:
                        nl["pstyle"].pop(f, None)
        else:
            raise AssertionError(f"unexpected request {kind}")

    def lines(self):
        return "".join(c["c"] for c in self.chars).split("\n")[:-1]

    def para_chars(self, text):
        """The chars of the paragraph whose text is `text`."""
        i, cur = 0, []
        for ch in self.chars:
            if ch["c"] == "\n":
                if "".join(c["c"] for c in cur) == text:
                    return cur
                cur = []
            else:
                cur.append(ch)
        raise KeyError(text)

    def to_json(self):
        content, idx, cur, start = [{"endIndex": 1, "sectionBreak": {}}], 1, [], 1
        for ch in self.chars:
            cur.append(ch)
            if ch["c"] != "\n":
                continue
            elements, run_start, run = [], start, []
            for c in cur:
                if run and c["style"] != run[-1]["style"]:
                    elements.append(self._el(run_start, run))
                    run_start += len(run)
                    run = []
                run.append(c)
            elements.append(self._el(run_start, run))
            end = start + len(cur)
            para = {"elements": elements, "paragraphStyle": {"namedStyleType": "NORMAL_TEXT",
                                                             **copy.deepcopy(ch.get("pstyle") or {})}}
            if ch["bullet"]:
                para["bullet"] = {"listId": "kix.list1" if ch["bullet"] is True else ch["bullet"]}
            content.append({"startIndex": start, "endIndex": end, "paragraph": para})
            start, cur = end, []
        return {"documentId": "x", "body": {"content": content}}

    @staticmethod
    def _el(s, run):
        return {"startIndex": s, "endIndex": s + len(run),
                "textRun": {"content": "".join(c["c"] for c in run), "textStyle": copy.deepcopy(run[0]["style"])}}


def blank_pdf(n):
    import pypdf
    w = pypdf.PdfWriter()
    for _ in range(n):
        w.add_blank_page(612, 792)
    buf = io.BytesIO()
    w.write(buf)
    return buf.getvalue()


class FakeGoogle:
    def __init__(self, pages=lambda doc: 1):
        self.docs = {TEMPLATE: FakeDoc(FIXTURE)}
        self.calls, self.requests, self.pages, self.n = [], [], pages, 0

    def copy(self, file_id, name, parent):
        self.n += 1
        new = f"copy-{self.n}"
        self.docs[new] = copy.deepcopy(self.docs[file_id])
        self.calls.append(("copy", file_id, name, parent))
        return new

    def get(self, doc_id):
        self.calls.append(("get", doc_id))
        return self.docs[doc_id].to_json()

    def batch_update(self, doc_id, requests):
        self.calls.append(("batch_update", doc_id))
        self.requests.append(requests)
        for r in requests:
            self.docs[doc_id].apply(r)

    def export_pdf(self, file_id):
        self.calls.append(("export_pdf", file_id))
        return blank_pdf(self.pages(self.docs[file_id]))

    def delete(self, file_id):
        self.calls.append(("delete", file_id))

    def folder(self, name):
        self.calls.append(("folder", name))
        return "folder-1"


WRITES = ("batch_update", "delete")


@pytest.fixture
def cfg():
    return config.merge({"resume": {"template_doc_id": TEMPLATE, "max_bullets_per_role": 3, "max_projects": 3}})


def selection(cfg, **over):
    sel = {"title_choice": {"acme": "AI Engineer", "beta": "ML Engineer"},
           "bullets": {"acme": [{"bank_id": "a1", "text": A1}, {"bank_id": "a2", "text": A2}],
                       "beta": [{"bank_id": "b1", "text": B1}],
                       "inferno": [{"bank_id": "i1", "text": I1}, {"bank_id": "i2", "text": I2}],
                       "clausewise": [{"bank_id": "c1", "text": C1}]},
           "projects": ["inferno", "clausewise"], "skills": ["Python", "Go", "Rust", "PyTorch", "vLLM"]}
    sel.update(over)
    return sel


def apply(sel, g=None):
    g = g or FakeGoogle()
    doc = copy.deepcopy(g.docs[TEMPLATE])
    layout = G.map_layout(doc.to_json(), bank())
    assert layout.problems == []
    reqs = G.build_requests(layout, bank(), sel)
    for r in reqs:
        doc.apply(r)
    return doc, reqs


def run(cfg, tmp_path, g, sel, **kw):
    return G.render(g, cfg["resume"], bank(), sel, company="Acme", day=__import__("datetime").date(2026, 12, 9),
                    out_path=tmp_path / "out.pdf", original_pdf=None,
                    fidelity=kw.pop("fidelity", lambda o, p, **k: []), ats=lambda pdf, sel: [],
                    out=lambda *_: None, **kw)


# ---- the template is never written -------------------------------------------------

def test_no_write_ever_targets_the_template(cfg, tmp_path):
    g = FakeGoogle(pages=lambda doc: 2 if sum(c.get("bullet", False) for c in doc.chars) > 6 else 1)
    sel = selection(cfg, title_choice={"acme": "AI Engineer", "beta": "Machine Learning Engineer"})
    res = run(cfg, tmp_path, g, sel)
    writes = [c for c in g.calls if c[0] in WRITES]
    assert writes and all(c[1] != TEMPLATE for c in writes)
    assert [c[1] for c in g.calls if c[0] == "copy"] == [TEMPLATE, TEMPLATE]       # copied, never edited
    assert res.doc_id == "copy-2" and g.docs[TEMPLATE].lines() == FakeDoc(FIXTURE).lines()


@pytest.mark.parametrize("method, args", [("batch_update", (TEMPLATE, [])), ("delete", (TEMPLATE,))])
def test_guard_refuses_template_writes(method, args):
    g = G.Guarded(FakeGoogle(), TEMPLATE)
    with pytest.raises(G.TemplateWriteError):
        getattr(g, method)(*args)


def test_render_base_copies_without_any_write(cfg, tmp_path):
    g = FakeGoogle()
    doc_id, _, problems = G.render_base(g, cfg["resume"], day=__import__("datetime").date(2026, 12, 9),
                                        out_path=tmp_path / "b.pdf", original_pdf=None,
                                        fidelity=lambda o, p, strict: [] if strict else ["not strict"])
    assert problems == [] and not [c for c in g.calls if c[0] in WRITES] and doc_id == "copy-1"


# ---- edits, applied back to front ----------------------------------------------------

def test_unchanged_selection_makes_no_requests(cfg):
    doc, reqs = apply(selection(cfg))
    assert reqs == [] and doc.lines() == FakeDoc(FIXTURE).lines()


def test_back_to_front_edits_produce_the_right_text(cfg):
    sel = selection(cfg, title_choice={"acme": "AI Engineer", "beta": "Machine Learning Engineer"},
                    projects=["clausewise", "inferno"], skills=["Rust", "Python", "PyTorch"])
    sel["bullets"]["acme"] = [{"bank_id": "a2", "text": A2}]                     # a1 dropped
    sel["bullets"]["beta"] = [{"bank_id": "b1", "text": "Trained PPO agents across **500** closed-loop runs"}]
    doc, reqs = apply(sel)
    assert doc.lines() == [
        "ARYAN MAHESHWARI", "PROFESSIONAL EXPERIENCE",
        "Acme AI\tLos Angeles", "AI Engineer\tJan 2024-Present",
        "Built a retrieval pipeline with 80% precision",
        "Beta Labs\tSan Francisco", "Machine Learning Engineer\tJun 2025-Present",
        "Trained PPO agents across 500 closed-loop runs",
        "PROJECTS",
        "Clausewise (GitHub)", "Fine-tuned a model with QLoRA for 41-class classification",
        "Inferno (GitHub)", "Built Inferno, an inference engine with INT8 quantization",
        "Added speculative decoding to Inferno",
        "TECHNICAL SKILLS", "Languages: Rust, Python", "Machine Learning: PyTorch",
        "ACHIEVEMENTS", "Won 1st place"]
    # bullet paragraphs stay bullets; the appended one was split from a bullet
    assert [ch["bullet"] for ch in doc.chars if ch["c"] == "\n"][10:14] == [True, False, True, True]
    # the title keeps its italic style, the tab and date are untouched
    title = doc.para_chars("Machine Learning Engineer\tJun 2025-Present")
    assert all(c["style"].get("italic") for c in title[:25]) and not title[26]["style"].get("italic")
    # the moved project header carries its own link
    head = doc.para_chars("Clausewise (GitHub)")
    assert {c["style"].get("link", {}).get("url") for c in head[12:18]} == {"https://gh/clause"}
    assert all(c["style"].get("bold") for c in head[:10])
    # the skills label stays bold, the list doesn't
    langs = doc.para_chars("Languages: Rust, Python")
    assert all(c["style"].get("bold") for c in langs[:10]) and not any(c["style"].get("bold") for c in langs[11:])
    layout = G.map_layout(FakeDoc(FIXTURE).to_json(), bank())
    ops = G.build_ops(layout, bank(), sel)
    anchors = [o.anchor for o in sorted(ops, key=lambda o: o.anchor, reverse=True)]
    assert reqs[:len(ops[0].requests)] != [] and anchors == sorted(anchors, reverse=True)
    first = max(ops, key=lambda o: o.anchor)
    assert reqs[:len(first.requests)] == first.requests                         # the last edit goes first


def test_replaced_bullet_gets_bold_and_link_at_the_right_offsets(cfg):
    new = "Using Dialogflow, reduced latency by **23%** ([GitHub](https://gh/a))"
    sel = selection(cfg)
    sel["bullets"]["acme"][0]["text"] = new
    doc, reqs = apply(sel)
    chars = doc.para_chars(B.plain(new))
    text = "".join(c["c"] for c in chars)
    bold = "".join(c["c"] for c in chars if c["style"].get("bold"))
    linked = "".join(c["c"] for c in chars if c["style"].get("link"))
    assert bold == "23%" and text.index("23%") == B.parse_markup(new)[1][0][0]
    assert linked == "GitHub" and {c["style"]["link"]["url"] for c in chars if c["style"].get("link")} == {"https://gh/a"}
    assert all(c["style"]["weightedFontFamily"]["fontFamily"] == "Times New Roman" for c in chars)   # inherited
    styles = [r["updateTextStyle"] for r in reqs if "updateTextStyle" in r]
    assert styles and {s["fields"] for s in styles} <= {"bold,link", "bold", "link"}
    assert all(set(s["textStyle"]) <= {"bold", "link"} for s in styles)                         # never fonts/sizes


def test_removing_a_project_removes_its_header_and_bullets_only(cfg):
    sel = selection(cfg, projects=["inferno"])
    del sel["bullets"]["clausewise"]
    doc, _ = apply(sel)
    before = FakeDoc(FIXTURE).lines()
    gone = ["Clausewise (GitHub)", "Fine-tuned a model with QLoRA for 41-class classification"]
    assert doc.lines() == [l for l in before if l not in gone]


def test_dropping_a_bullet_deletes_only_that_paragraph(cfg):
    sel = selection(cfg)
    sel["bullets"]["inferno"] = [{"bank_id": "i2", "text": I2}]
    doc, reqs = apply(sel)
    assert "Built Inferno, an inference engine with INT8 quantization" not in doc.lines()
    assert [list(r) for r in reqs] == [["deleteContentRange"]]                 # nothing retyped


def test_doc_that_does_not_match_the_bank_is_refused(cfg, tmp_path):
    b = bank()
    b["experience"][0]["bullets"][0]["text"] = "Something the doc doesn't say at all, about Kubernetes"
    layout = G.map_layout(FakeDoc(FIXTURE).to_json(), b)
    assert any("bullet not in the bank" in p for p in layout.problems)


# ---- the 1-page loop -----------------------------------------------------------------

def test_one_page_loop_drops_bullets_in_fresh_copies(cfg, tmp_path):
    bullets = lambda doc: sum(c.get("bullet", False) for c in doc.chars if c["c"] == "\n")
    g = FakeGoogle(pages=lambda doc: 2 if bullets(doc) > 5 else 1)               # template has 7
    res = run(cfg, tmp_path, g, selection(cfg))
    assert [d for _, d in res.dropped] == ["i2", "a2"]                          # lowest-ranked first
    assert [c[1] for c in g.calls if c[0] == "delete"] == ["copy-1", "copy-2"]
    assert res.doc_id == "copy-3" and bullets(g.docs["copy-3"]) == 5 and (tmp_path / "out.pdf").exists()


def test_one_page_loop_gives_up_after_five_drops(cfg, tmp_path):
    g = FakeGoogle(pages=lambda doc: 2)
    with pytest.raises(G.GDocsError, match="pages"):
        run(cfg, tmp_path, g, selection(cfg))
    assert not (tmp_path / "out.pdf").exists()


def test_fidelity_problems_are_returned_not_hidden(cfg, tmp_path):
    res = run(cfg, tmp_path, FakeGoogle(), selection(cfg), fidelity=lambda o, p: ["font X 11pt is not used"])
    assert res.problems == ["font X 11pt is not used"]


# ---- fidelity check -------------------------------------------------------------------

DOC_TYP = """#set page(paper: "us-letter", margin: (left: {left}pt, rest: 40pt))
#set text(font: "{font}", size: 10pt)
= Aryan
#for i in range(12) [Line {{i}}: built an inference engine with batching and quantization. \\ ]
"""


def typst_pdf(tmp_path, font="Libertinus Serif", left=50):
    typst = pytest.importorskip("typst")
    pytest.importorskip("pdfplumber")
    p = tmp_path / f"d{font[:3]}{left}.typ"
    p.write_text(DOC_TYP.format(font=font, left=left))
    return typst.compile(str(p))


def test_fidelity_passes_on_an_identical_structure(tmp_path):
    from coldstart.resume import fidelity as F
    a, b = typst_pdf(tmp_path), typst_pdf(tmp_path)
    assert F.check(a, b, strict=True) == [] and F.check(a, b) == []


def test_fidelity_fails_on_a_different_font(tmp_path):
    from coldstart.resume import fidelity as F
    problems = F.check(typst_pdf(tmp_path), typst_pdf(tmp_path, font="New Computer Modern"))
    assert any("is not used in the original" in p for p in problems)


def test_fidelity_fails_on_a_0_6pt_margin_change(tmp_path):
    from coldstart.resume import fidelity as F
    problems = F.check(typst_pdf(tmp_path), typst_pdf(tmp_path, left=50.6))
    assert any(p.startswith("left edge") for p in problems)
    assert F.check(typst_pdf(tmp_path), typst_pdf(tmp_path, left=50.4)) == []


# ---- markup recovery and the critic ---------------------------------------------------

def test_markup_recovered_from_bold_font_and_link_annotations(tmp_path):
    typst = pytest.importorskip("typst")
    pytest.importorskip("pdfplumber")
    from coldstart.resume import markup as M
    (tmp_path / "r.typ").write_text('#set text(font: "Libertinus Serif")\n'
                                    'Reduced latency by *23*% using Dialogflow (#link("https://gh/a")[GitHub])\n')
    pdf = tmp_path / "r.pdf"
    pdf.write_bytes(typst.compile(str(tmp_path / "r.typ")))
    b = {"header": {}, "experience": [{"id": "e", "bullets": [{"id": "e-b1", "text": B.plain(A1),
                                                                 "numbers": ["23"]}]}],
         "projects": [], "achievements": [], "reviewed": True, "skills": [{"name": "Go", "level": "expert"}]}
    b, changed, missing = M.merge(b, pdf)
    assert changed == ["e-b1"] and missing == []
    assert b["experience"][0]["bullets"][0]["text"] == A1.replace("**23%**", "**23**%")
    assert b["reviewed"] is True and b["skills"][0]["level"] == "expert"          # edits kept


def test_markup_merge_leaves_edited_bullets_alone(tmp_path):
    typst = pytest.importorskip("typst")
    pytest.importorskip("pdfplumber")
    from coldstart.resume import markup as M
    (tmp_path / "r.typ").write_text("Reduced latency by *23%* using Dialogflow\n")
    pdf = tmp_path / "r.pdf"
    pdf.write_bytes(typst.compile(str(tmp_path / "r.typ")))
    b = {"header": {}, "experience": [{"id": "e", "bullets": [{"id": "e-b1", "text": "Text I rewrote myself"}]}],
         "projects": [], "achievements": []}
    b, changed, missing = M.merge(b, pdf)
    assert changed == [] and missing == ["e-b1"] and b["experience"][0]["bullets"][0]["text"] == "Text I rewrote myself"


def test_critic_checks_markup_and_ignores_urls_for_numbers(cfg):
    assert B.numbers(A1) == ["23"]
    vocab = T.vocab_for(bank(), [])
    ok = "Using Dialogflow, reduced latency by **23%** ([GitHub](https://gh/a))"
    assert T.rewrite_violations("a1", A1, ok, vocab) == []
    bolder = "Reduced **latency** by **23%** using Dialogflow ([GitHub](https://gh/a))"
    assert [v.rule for v in T.rewrite_violations("a1", A1, bolder, vocab)] == ["bold_not_in_original"]
    linked = "Reduced latency by **23%** using [Dialogflow](https://evil.example) ([GitHub](https://gh/a))"
    assert [v.rule for v in T.rewrite_violations("a1", A1, linked, vocab)] == ["link_not_in_original"]


# ---- stray fonts (the template's own Calibri newline after "PROJECTS") ------------------------

CALIBRI = {"weightedFontFamily": {"fontFamily": "Calibri", "weight": 400}, "fontSize": {"magnitude": 8, "unit": "PT"}}


def stray_google(**kw):
    g = FakeGoogle(**kw)
    doc = g.docs[TEMPLATE]
    i = next(k for k, ch in enumerate(doc.chars) if ch["c"] == "\n" and "".join(
        c["c"] for c in doc.chars[k - 8:k]) == "PROJECTS")
    doc.chars[i]["style"] = copy.deepcopy(CALIBRI)
    return g


def families(doc):
    return {(ch["style"].get("weightedFontFamily") or {}).get("fontFamily") for ch in doc.chars}


def test_stray_calibri_run_is_restyled_after_every_render(cfg, tmp_path):
    g = stray_google()
    assert "Calibri" in families(g.docs[TEMPLATE])
    assert G.template_fonts(g.docs[TEMPLATE].to_json()) == {"Times New Roman"}
    res = run(cfg, tmp_path, g, selection(cfg, title_choice={"acme": "ML Engineer", "beta": "ML Engineer"}))
    assert families(g.docs[res.doc_id]) == {"Times New Roman"}
    assert "Calibri" in families(g.docs[TEMPLATE])                 # the template itself is never written
    assert not [c for c in g.calls if c[0] in WRITES and c[1] == TEMPLATE]
    sizes = {ch["style"]["fontSize"]["magnitude"] for ch in g.docs[res.doc_id].chars}
    assert 8 in sizes                                              # only the family changes, not the size


def test_render_base_cleans_the_stray_run_too(cfg, tmp_path):
    g = stray_google()
    G.render_base(g, cfg["resume"], day=__import__("datetime").date(2026, 12, 9), out_path=tmp_path / "b.pdf",
                  original_pdf=None, fidelity=lambda o, p, strict: [])
    assert families(g.docs["copy-1"]) == {"Times New Roman"}


def test_fidelity_fails_on_a_foreign_font_on_whitespace():
    from coldstart.resume import fidelity as F
    tnr = {("TimesNewRomanPSMT", 10.0)}
    o = F.Profile(612, 792, 1, 36, 30, 576, 760, tnr, 11.5, {36.0}, tnr | {("Calibri", 8.0)})
    r = F.Profile(612, 792, 1, 36, 30, 576, 760, tnr, 11.5, {36.0}, tnr | {("Calibri", 8.0)})
    assert F.compare(o, r) == ["font Calibri 8.0pt is not used in the original (on whitespace)"]
    r.all_fonts = set(tnr)
    assert F.compare(o, r) == [] and F.compare(o, r, strict=True) == []


def test_whitespace_run_in_a_style_the_template_never_uses_takes_its_paragraphs_text_style():
    g = FakeGoogle()
    doc = copy.deepcopy(g.docs[TEMPLATE])
    combos = G.template_combos(doc.to_json())
    # the Easley case: a bullet's newline was Bold 4pt in the template; after an edit it's Regular 4pt
    i = next(k for k, ch in enumerate(doc.chars) if ch["c"] == "\n" and ch.get("bullet"))
    doc.chars[i]["style"] = st(fontSize={"magnitude": 4, "unit": "PT"})
    reqs = G.stray_whitespace_requests(doc.to_json(), combos)
    assert len(reqs) == 1 and reqs[0]["updateTextStyle"]["textStyle"]["fontSize"]["magnitude"] == 10
    for r in reqs:
        doc.apply(r)
    assert G.stray_whitespace_requests(doc.to_json(), combos) == []
    assert doc.chars[i]["style"]["fontSize"]["magnitude"] == 10
