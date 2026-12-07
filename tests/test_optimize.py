"""Component 6 v2: the one-page optimizer and the structural Docs edits (fake Docs, fake geometry)."""
import copy
import datetime
import math

import pytest

pytest.importorskip("pypdf")

from coldstart import config
from coldstart.resume import bank as B
from coldstart.resume import fill as F
from coldstart.resume import gdocs as G
from coldstart.resume import layout as L
from coldstart.resume import optimize as O
from coldstart.resume import structure as S
from test_gdocs import BULLET_PS, FIXTURE, TAB_PS, TEMPLATE, FakeDoc, FakeGoogle, bank as gbank

CHARS = 60          # the fake layout: a bullet takes ceil(len / 60) lines


def lines_of(text):
    return max(1, math.ceil(len(B.plain(text)) / CHARS))


class FakeMeasure:
    def __init__(self, geometry=None, layout=None):
        self.bullet = self.achievement = 521.3

    def __call__(self, markup, kind):
        n = lines_of(markup)
        last = len(B.plain(markup)) - (n - 1) * CHARS
        return n, last / CHARS

    def skill_line_fits(self, label, names):
        return len(label + ": " + ", ".join(names)) <= 40

    def skill_line_fraction(self, label, names):
        return len(label + ": " + ", ".join(names)) / 40


def b(i, t):
    return {"id": i, "text": t, "tags": [], "numbers": B.numbers(t)}


LONG = "Shipped a retrieval evaluation harness in Python covering 12 ranking metrics across 4 datasets"


def bank2():
    bk = gbank()
    bk["experience"][0]["bullets"] += [b("a3", "Built Python retrieval services handling 40 requests per second"),
                                       b("a4", LONG)]
    bk["experience"][1]["bullets"] += [b("b2", "Tuned PPO policies for 3 simulated vehicles"),
                                       b("b3", "Wrote Python data loaders for 2 sensor formats")]
    bk["experience"].append({"id": "dawn", "org": "Dawn Digitech", "official_title": "Data Intern",
                             "approved_titles": ["Data Intern"], "dates": "May 2022-July 2022", "location": "Mumbai",
                             "source": "MLE Resume.pdf",
                             "bullets": [b("d1", "Built Python ETL pipelines processing 2 million rows per day")]})
    bk["achievements"] = [{"id": "ach-1", "text": "Won 1st place"},
                          {"id": "ach-2", "text": "Won the 2023 Python retrieval challenge among 40 teams"}]
    for s in bk["skills"]:
        s["source"] = "main.pdf"
    bk["main_source"] = "main.pdf"
    bk["skill_categories"] = [{"label": "Languages", "source": "main.pdf"},
                              {"label": "Machine Learning", "source": "main.pdf"},
                              {"label": "Languages & ML", "source": "SDE Resume.pdf"}]
    return bk


def geometry_for(doc_json):
    paras = G.paragraphs(doc_json)
    geo, actual, y = {}, {}, 0.0
    for p in paras:
        n = lines_of(p.body) if p.is_bullet else 1
        geo[p.start] = L.ParaGeom(left=54.7 if p.is_bullet else 36.0, right=576.0, lines=n)
        actual[p.start] = n
        y += n * 11.5
    return L.Geometry(geo, top=y - 717.0, bottom=y, actual_lines=actual)     # a page-sized fill window


def fake_export(g, capacity):
    """(pages, bottom) of the most recent copy, from the fake line model."""
    def check(pdf):
        doc_id = max((k for k in g.docs if k.startswith("copy-")), key=lambda k: int(k.split("-")[1]))
        n = sum(lines_of(t) if t else 1 for t in g.docs[doc_id].lines())
        bottom = n * 11.5
        return (2 if bottom > capacity + 30 else 1), bottom
    return check


@pytest.fixture
def cfg():
    return config.merge({"resume": {"template_doc_id": TEMPLATE, "max_bullets_per_role": 4, "max_projects": 3}})


def llm_sel(**over):
    sel = {"title_choice": {"acme": "AI Engineer", "beta": "ML Engineer"},
           "bullets": {"acme": [{"bank_id": "a1", "text": gbank()["experience"][0]["bullets"][0]["text"]}],
                       "beta": [{"bank_id": "b1", "text": gbank()["experience"][1]["bullets"][0]["text"]}]},
           "projects": ["inferno"],
           "skills": {"Languages": [{"name": "Python", "source": "bank"}, {"name": "Go", "source": "bank"}],
                      "Machine Learning": [{"name": "PyTorch", "source": "bank"}]},
           "scores": {"a1": 0.9, "a2": 0.4, "a3": 0.8, "a4": 0.7, "b1": 0.8, "b2": 0.3, "b3": 0.6, "i1": 0.9,
                      "i2": 0.5, "c1": 0.6, "ach-1": 0.5, "ach-2": 0.7, "inferno": 0.9, "clausewise": 0.5,
                      "acme": 0.9, "beta": 0.8, "dawn": 0.6, "d1": 0.7},
           "jd_keywords": ["Python", "retrieval"], "gaps": []}
    sel.update(over)
    return sel


def render(cfg, tmp_path, bk, sel, g=None, **kw):
    g = g or FakeGoogle()
    tpl = g.docs[TEMPLATE].to_json()
    geo = geometry_for(tpl)
    monkey = kw.pop("geometry", geo)
    orig = F.L.calibrate
    F.L.calibrate = lambda doc, pdf: monkey
    try:
        res = F.render_optimized(g, cfg["resume"], bk, B.eligible(bk), sel, company="Distyl",
                                 day=datetime.date(2026, 12, 6), out_path=tmp_path / "out.pdf", original_pdf=None,
                                 base_pdf=None, main_source="main.pdf", job_text="Python retrieval",
                                 keywords=["Python", "retrieval"], fidelity=kw.pop("fidelity", lambda o, p: []),
                                 ats=lambda pdf, sel: [], out=lambda *_: None, measure_factory=FakeMeasure,
                                 export_check=fake_export(g, monkey.capacity), **kw)
    finally:
        F.L.calibrate = orig
    return res, g, geo


# ---- the optimizer ------------------------------------------------------------------------------

def test_optimizer_fills_an_underfilled_page_and_never_exceeds_it(cfg, tmp_path):
    bk = bank2()
    res, g, geo = render(cfg, tmp_path, bk, llm_sel())
    rep = res.report["capacity"]
    assert geo.min_bottom <= rep["bottom"] <= geo.capacity, rep
    assert rep["fill"] >= 0.97 and res.report["iterations"][-1]["pages"] == 1
    # the LLM's own pick (1 bullet per role, 1 project) would have left the page short
    short = sum(lines_of(t) if t else 1 for t in FakeDoc(FIXTURE).lines()) - 3
    assert short * 11.5 < geo.min_bottom
    sel = res.selection
    assert all(len(sel["bullets"][r]) >= 1 for r in ("acme", "beta"))          # every shown role keeps a bullet
    assert all(len(v) <= 4 for v in sel["bullets"].values())
    assert not [c for c in g.calls if c[0] in ("batch_update", "delete") and c[1] == TEMPLATE]


def test_overflow_replans_one_line_shorter(cfg, tmp_path):
    bk = bank2()
    g = FakeGoogle()
    geo = geometry_for(g.docs[TEMPLATE].to_json())
    real = fake_export(g, geo.capacity)
    calls = []

    def first_overflows(pdf):
        n, bottom = real(pdf)
        calls.append(bottom)
        return (2, bottom) if len(calls) == 1 else (n, bottom)

    orig = F.L.calibrate
    F.L.calibrate = lambda doc, pdf: geo
    try:
        res = F.render_optimized(g, cfg["resume"], bk, B.eligible(bk), llm_sel(), company="Distyl",
                                 day=datetime.date(2026, 12, 6), out_path=tmp_path / "o.pdf", original_pdf=None,
                                 base_pdf=None, main_source="main.pdf", job_text="Python", keywords=["Python"],
                                 fidelity=lambda o, p: [], ats=lambda pdf, sel: [], out=lambda *_: None,
                                 measure_factory=FakeMeasure, export_check=first_overflows)
    finally:
        F.L.calibrate = orig
    it = res.report["iterations"]
    assert it[0]["pages"] == 2 and it[1]["range"][1] == it[0]["range"][1] - 1 and len(it) == 2
    assert [c[0] for c in g.calls].count("copy") == 2                   # a fresh copy per iteration


def test_skills_scheme_3_to_2_lines_frees_a_line_the_optimizer_fills(cfg):
    section = {"Languages": [{"name": "Python"}], "Machine Learning": [{"name": "PyTorch"}],
               "Generative AI": [{"name": "LangChain"}]}
    rules = O.merge_rules(["Languages", "Machine Learning", "Generative AI", "ML & GenAI"],
                          [{"label": "ML & GenAI", "parts": ["Machine Learning", "Generative AI"]}])
    scheme, considered = O.choose_scheme(section, rules, lambda l, ns: len(l + ": " + ", ".join(ns)) <= 40,
                                         "Python and PyTorch")
    assert list(scheme) == ["Languages", "ML & GenAI"]
    assert [e["name"] for e in scheme["ML & GenAI"]] == ["PyTorch", "LangChain"]       # JD match first
    bk = bank2()
    kw = dict(scores=llm_sel()["scores"], texts={}, measure=FakeMeasure(), keywords=["Python"], max_bullets=4,
              max_projects=3, in_template=lambda e: e["id"] != "dawn")
    three, _ = O.plan(B.eligible(bk), skill_lines=3, line_range=(14, 14), **kw)
    two, _ = O.plan(B.eligible(bk), skill_lines=2, line_range=(14, 14), **kw)
    assert three.lines == two.lines == 14
    assert sum(u.lines for u in two.units()) == sum(u.lines for u in three.units()) + 1
    assert two.value > three.value


def test_scheme_never_drops_a_jd_matching_skill():
    section = {"Languages": [{"name": "Python"}, {"name": "TypeScript"}],
               "Machine Learning": [{"name": "PyTorch"}, {"name": "Reinforcement Learning"}]}
    rules = [("Languages & ML", ["Languages", "Machine Learning"])]
    fits = lambda l, ns: len(l + ": " + ", ".join(ns)) <= 50                              # noqa: E731
    scheme, considered = O.choose_scheme(section, rules, fits, "Python, TypeScript, PyTorch, Reinforcement Learning")
    assert list(scheme) == ["Languages", "Machine Learning"]                              # the merge would drop one
    assert any(c[0] == ["Languages & ML"] and c[3] is False for c in considered)


def test_roles_keep_template_order_and_a_new_role_goes_by_date():
    bk = bank2()
    order = [e["id"] for e in O.role_order(bk, lambda e: e["id"] != "dawn")]
    assert order == ["acme", "beta", "dawn"]


# ---- structural edits ------------------------------------------------------------------------------

def families(doc, chars=None):
    return {(ch["style"].get("weightedFontFamily") or {}).get("fontFamily") for ch in (chars or doc.chars)}


def test_cloned_role_and_bullet_paragraphs_use_only_template_fonts_and_styles(cfg):
    bk = bank2()
    g = FakeGoogle()
    doc = copy.deepcopy(g.docs[TEMPLATE])
    layout = G.map_layout(doc.to_json(), bk, "main.pdf")
    assert layout.problems == []
    sel = {"title_choice": {"acme": "AI Engineer", "beta": "ML Engineer", "dawn": "Data Intern"},
           "roles": ["acme", "beta", "dawn"],
           "bullets": {"acme": [{"bank_id": "a1", "text": bk["experience"][0]["bullets"][0]["text"]},
                                {"bank_id": "a3", "text": bk["experience"][0]["bullets"][2]["text"]}],
                       "beta": [{"bank_id": "b1", "text": bk["experience"][1]["bullets"][0]["text"]}],
                       "dawn": [{"bank_id": "d1", "text": "Built **Python** ETL pipelines processing 2 million rows per day"}],
                       "inferno": [{"bank_id": "i1", "text": bk["projects"][0]["bullets"][0]["text"]}]},
           "projects": ["inferno"], "achievements": [{"bank_id": "ach-1", "text": "Won 1st place"}],
           "skills": {"Languages & ML": [{"name": "Python"}, {"name": "PyTorch"}]}}
    for r in S.build_plan_requests(layout, bk, sel):
        doc.apply(r)
    lines = doc.lines()
    # dawn (oldest) goes last: a new block is cloned before beta's slot and takes beta, beta's old slot
    # takes dawn
    j = lines.index("Beta Labs\tSan Francisco")
    assert lines[j + 1] == "ML Engineer\tJun 2025-Present" and lines[j + 2] == "Trained PPO agents across 500 runs"
    i = lines.index("Dawn Digitech\tMumbai")
    assert i == j + 3
    assert lines[i + 1] == "Data Intern\tMay 2022-July 2022"
    assert lines[i + 2] == "Built Python ETL pipelines processing 2 million rows per day"
    assert "Clausewise (GitHub)" not in lines and "Languages & ML: Python, PyTorch" in lines
    assert not any(l.startswith("Machine Learning:") for l in lines)
    assert families(doc) == families(g.docs[TEMPLATE]) == {"Times New Roman"}
    nls = [ch for ch in doc.chars if ch["c"] == "\n"]
    paras = doc.lines()
    by = dict(zip(paras, nls))
    for hdr in ("Beta Labs\tSan Francisco", "Dawn Digitech\tMumbai"):
        assert by[hdr]["pstyle"] == TAB_PS and not by[hdr]["bullet"]           # cloned headers keep the tab stop
    assert by["ML Engineer\tJun 2025-Present"]["pstyle"]["tabStops"] == TAB_PS["tabStops"]
    new_b = by["Trained PPO agents across 500 runs"]                            # the cloned block's bullet
    assert new_b["bullet"] == "new-list" and {k: new_b["pstyle"][k] for k in BULLET_PS} == BULLET_PS
    assert by["Built Python ETL pipelines processing 2 million rows per day"]["bullet"] is True   # existing list
    # the new bullet's bold run is exactly the markup's, in the template's own text style otherwise
    chars = doc.para_chars("Built Python ETL pipelines processing 2 million rows per day")
    assert "".join(c["c"] for c in chars if c["style"].get("bold")) == "Python"
    assert all(c["style"]["fontSize"]["magnitude"] == 10 for c in chars)
    hdr = doc.para_chars("Dawn Digitech\tMumbai")
    assert all(c["style"].get("bold") for c in hdr[:len("Dawn Digitech")])
    title = doc.para_chars("Data Intern\tMay 2022-July 2022")
    assert all(c["style"].get("italic") for c in title[:len("Data Intern")])


def test_more_bullets_split_an_existing_bullet_of_the_same_block(cfg):
    bk = bank2()
    g = FakeGoogle()
    doc = copy.deepcopy(g.docs[TEMPLATE])
    layout = G.map_layout(doc.to_json(), bk, "main.pdf")
    t = {bid: x["text"] for bid, (_, x) in B.bullet_index(bk).items()}
    sel = {"title_choice": {}, "roles": ["acme", "beta"],
           "bullets": {"acme": [{"bank_id": k, "text": t[k]} for k in ("a1", "a2", "a3", "a4")],
                       "beta": [{"bank_id": "b1", "text": t["b1"]}],
                       "inferno": [{"bank_id": "i1", "text": t["i1"]}], "clausewise": [{"bank_id": "c1", "text": t["c1"]}]},
           "projects": ["inferno", "clausewise"], "achievements": None,
           "skills": {"Languages": ["Python", "Go", "Rust"], "Machine Learning": ["PyTorch", "vLLM"]}}
    for r in S.build_plan_requests(layout, bk, sel):
        doc.apply(r)
    lines = doc.lines()
    a4 = lines.index(LONG)
    nl = [ch for ch in doc.chars if ch["c"] == "\n"][a4]
    assert nl["bullet"] is True and nl["pstyle"] == BULLET_PS           # same list as the block's bullets
    assert lines[a4 + 1] == "Beta Labs\tSan Francisco"


# ---- widow rewrites --------------------------------------------------------------------------------

def test_widow_rewrite_must_pass_the_critic_and_the_judge():
    from coldstart.resume import tailor as T
    from coldstart.writer.llm import FakeLLM
    bk = bank2()
    long = bk["experience"][0]["bullets"][3]["text"]               # 94 chars: 2 lines, last one short
    assert FakeMeasure()(long, "bullet")[0] == 2
    short = "Shipped a retrieval eval harness covering 12 ranking metrics in 4 sets"          # 61: last line 1 char
    shorter = "Shipped a retrieval harness: 12 ranking metrics, 4 datasets"                     # 1 line
    dropped = "Shipped a retrieval harness covering ranking metrics across 4 datasets"           # loses "12"
    for text, expect in ((short, "still_a_widow"), (dropped, "number_dropped")):
        acc, log = T.widow_rewrites(FakeLLM({"rewrites": [{"bank_id": "a4", "text": text}]}), None, bk,
                                    [("a4", long, "bullet")], FakeMeasure())
        assert acc == {} and expect in log[0][1]
    judge_ok = {"bullets": [{"bank_id": "a4", "meaning_preserved": {"score": 5, "reason": "trimmed"}}],
                "renames": [], "relevance": {"score": 3, "reason": "n/a"}}
    writer = FakeLLM({"rewrites": [{"bank_id": "a4", "text": shorter}]}, judge_ok)
    writer.responses = [{"rewrites": [{"bank_id": "a4", "text": shorter}]}, judge_ok]
    acc, log = T.widow_rewrites(writer, None, bk, [("a4", long, "bullet")], FakeMeasure())
    assert acc == {"a4": shorter} and log == [("a4", "rewritten")]
    judge_no = {**judge_ok, "bullets": [{"bank_id": "a4", "meaning_preserved": {"score": 3, "reason": "lost scope"}}]}
    writer.responses = [{"rewrites": [{"bank_id": "a4", "text": shorter}]}, judge_no]
    acc, log = T.widow_rewrites(writer, None, bk, [("a4", long, "bullet")], FakeMeasure())
    assert acc == {} and log == [("a4", "rejected by the judge")]


def test_two_versions_of_one_achievement_never_share_the_page():
    from coldstart.resume.contradict import achievement_groups, exclusive_pairs
    bk = bank2()
    acme = bk["experience"][0]
    v1 = "Built hybrid coach selection engine evaluating 15+ attributes, improving match accuracy by 25%"
    v2 = "Designed a hybrid coach selection backend service scoring 15+ attributes to lift match accuracy by 25%"
    acme["bullets"] += [b("a5", v1), b("a6", v2)]
    g = achievement_groups(acme["bullets"])
    assert g["a5"] == g["a6"] and g["a1"] != g["a5"]
    assert "a6" in exclusive_pairs(acme["bullets"])["a5"]
    scores = {**llm_sel()["scores"], "a5": 1.0, "a6": 1.0}
    plan, _ = O.plan(B.eligible(bk), scores, texts={}, measure=FakeMeasure(), keywords=[], max_bullets=4,
                     max_projects=3, skill_lines=2, line_range=(0, 40), in_template=lambda e: e["id"] != "dawn")
    ids = [u.bank_id for u in plan.bullets["acme"]]
    assert ("a5" in ids) != ("a6" in ids)


def test_a_long_highly_relevant_bullet_beats_several_short_weak_ones():
    long_ = Unit = O.Unit
    blocks = [O.Block("project", "inferno", 1, False, 1, 4, [O.Unit("inferno", "i1", "x", 3, 0.95)]),
              O.Block("project", "tq", 1, False, 1, 4, [O.Unit("tq", f"t{i}", "x", 1, 0.5) for i in range(3)])]
    O.value_units(blocks, [], {})
    plan = O.solve(blocks, skill_lines=0, line_range=(4, 4), max_projects=1)
    assert plan.projects == ["inferno"]



# ---- skills lines are filled, never left short --------------------------------------------------------

def fill_cands():
    from coldstart.resume.skills import Candidate
    def c(n, t, llm=False, src="bank"):
        return Candidate(n, "", src, type=t, llm=llm, level="proficient")
    return [c("Python", "language"), c("Go", "language"), c("Java", "language"), c("SQL", "language"),
            c("TypeScript", "language"), c("C++", "language"),
            c("AWS", "data_infra"), c("GCP", "data_infra"), c("Docker", "data_infra"), c("Redis", "data_infra"),
            c("PostgreSQL", "data_infra"), c("LangChain", "framework", True), c("Flask", "framework"),
            c("Pinecone", "data_infra", src="evidence")]


def test_a_short_skills_line_is_filled_with_the_next_relevant_candidates_of_its_type():
    scheme = {"Languages": [{"name": "Python", "source": "bank"}],
              "Cloud & Infra": [{"name": "Redis", "source": "bank"}]}
    out, rep = F.fill_skill_lines(scheme, fill_cands(), FakeMeasure(),
                                  "We deploy production AI systems on GCP.", "Deployed on AWS with Docker")
    langs = [e["name"] for e in out["Languages"]]
    assert langs[0] == "Python" and set(langs) <= {"Python", "Go", "Java", "SQL", "TypeScript", "C++"}
    assert rep["Languages"]["fill"] >= 0.85 and not rep["Languages"]["short"]
    infra = [e["name"] for e in out["Cloud & Infra"]]
    # deployment-focused: GCP (named by the job) first, then AWS/Docker (on the page)
    assert infra[0] == "GCP" and {"AWS", "Docker"} <= set(infra)
    assert "PostgreSQL" not in langs and "Flask" not in infra and "LangChain" not in infra   # types respected
    assert all(FakeMeasure().skill_line_fits(l, [e["name"] for e in es]) for l, es in out.items())


def test_a_line_that_runs_out_of_candidates_is_reported_short():
    scheme = {"Generative AI": [{"name": "LangChain", "source": "bank"}]}
    out, rep = F.fill_skill_lines(scheme, fill_cands(), FakeMeasure(), "LLM apps", "")
    assert [e["name"] for e in out["Generative AI"]] == ["LangChain"] and rep["Generative AI"]["short"]


def test_deployment_jobs_get_an_infra_line_with_standard_spellings_and_no_part_duplicates():
    from coldstart.resume.skills import Candidate
    cands = fill_cands() + [Candidate("VLLM", "", "bank", type="framework", llm=True),
                            Candidate("JavaScript/TypeScript", "", "bank", type="language")]
    scheme = {"Languages": [{"name": "Python", "source": "bank"}, {"name": "TypeScript", "source": "bank"}],
              "Generative AI": [{"name": "LangChain", "source": "bank"}]}
    labels = ["Languages", "Machine Learning", "Generative AI", "Infrastructure/Cloud", "Cloud & Infra", "Databases"]
    job = "Distyl deploys production AI systems for enterprises."
    with_infra, label = F.add_infra_line(scheme, labels, cands, job)
    assert label == "Infrastructure/Cloud" and list(with_infra)[-1] == "Infrastructure/Cloud"
    assert F.add_infra_line(scheme, labels, cands, "We write papers about LLMs.")[1] is None   # not deployment-focused
    out, rep = F.fill_skill_lines(with_infra, cands, FakeMeasure(), job, "Deployed on AWS with Docker")
    infra = [e["name"] for e in out["Infrastructure/Cloud"]]
    assert infra[:2] == ["AWS", "Docker"] or set(infra[:3]) >= {"AWS", "Docker"}
    genai = {e["name"]: e for e in out["Generative AI"]}
    assert "vLLM" in genai and genai["vLLM"]["renamed_from"] == "VLLM" and "VLLM" not in genai
    assert "JavaScript/TypeScript" not in [e["name"] for e in out["Languages"]]          # TypeScript is listed


def test_tailored_skill_lines_always_read_label_colon_space_items(cfg):
    spec = copy.deepcopy(FIXTURE)
    i = next(k for k, (runs, *_) in enumerate(spec) if runs[0][0] == "Machine Learning:")
    spec[i] = ([("Machine Learning:", spec[i][0][0][1]), ("PyTorch, vLLM", spec[i][0][1][1])], False)   # no space
    doc = FakeDoc(spec)
    bk = bank2()
    layout = G.map_layout(doc.to_json(), bk, "main.pdf")
    sel = {"title_choice": {}, "roles": ["acme", "beta"], "bullets": {
        "acme": [{"bank_id": "a1", "text": bk["experience"][0]["bullets"][0]["text"]},
                 {"bank_id": "a2", "text": bk["experience"][0]["bullets"][1]["text"]}],
        "beta": [{"bank_id": "b1", "text": bk["experience"][1]["bullets"][0]["text"]}],
        "inferno": [{"bank_id": "i1", "text": bk["projects"][0]["bullets"][0]["text"]},
                    {"bank_id": "i2", "text": bk["projects"][0]["bullets"][1]["text"]}],
        "clausewise": [{"bank_id": "c1", "text": bk["projects"][1]["bullets"][0]["text"]}]},
        "projects": ["inferno", "clausewise"], "achievements": None,
        "skills": {"Languages": ["Python", "Go"], "Machine Learning": ["PyTorch", "vLLM", "JAX"]}}
    for r in S.build_plan_requests(layout, bk, sel):
        doc.apply(r)
    assert "Machine Learning: PyTorch, vLLM, JAX" in doc.lines() and "Languages: Python, Go" in doc.lines()
    label = doc.para_chars("Machine Learning: PyTorch, vLLM, JAX")
    assert all(c["style"].get("bold") for c in label[:len("Machine Learning:")])
    assert not any(c["style"].get("bold") for c in label[len("Machine Learning:"):])


def test_links_take_the_template_link_style():
    blue = {"color": {"rgbColor": {"red": 0.07, "green": 0.33, "blue": 0.8}}}
    g = FakeGoogle()
    tpl = g.docs[TEMPLATE]
    for ch in tpl.chars:
        if ch["style"].get("link"):
            ch["style"]["underline"] = True                       # the original: black + underlined
    style = G.template_link_style(tpl.to_json())
    assert style == {"underline": True}
    doc = copy.deepcopy(tpl)
    for ch in doc.chars:
        if ch["style"].get("link"):
            ch["style"]["foregroundColor"] = blue                 # what Docs does to a newly set link
            ch["style"].pop("underline")
    reqs = G.link_style_requests(doc.to_json(), style)
    assert reqs and all(r["updateTextStyle"]["fields"] == "foregroundColor,underline" for r in reqs)
    for r in reqs:
        doc.apply(r)
    linked = [ch for ch in doc.chars if ch["style"].get("link")]
    assert all(ch["style"].get("underline") is True and "foregroundColor" not in ch["style"] for ch in linked)
    assert G.link_style_requests(doc.to_json(), style) == []


def test_fidelity_fails_on_a_text_colour_the_original_does_not_use():
    from coldstart.resume import fidelity as F
    tnr = {("TimesNewRomanPSMT", 10.0)}
    o = F.Profile(612, 792, 1, 36, 30, 576, 760, tnr, 11.5, {36.0}, tnr, {(0.0,)})
    r = F.Profile(612, 792, 1, 36, 30, 576, 760, tnr, 11.5, {36.0}, tnr, {(0.0,), (0.07, 0.33, 0.8)})
    assert F.compare(o, r) == ["text colour (0.07, 0.33, 0.8) is not used in the original"]
    assert F._color((0, 0, 0)) == F._color(None) == F._color(0) == (0.0,)


def test_little_bold_bullets_get_the_standard_bold_convention():
    from coldstart.resume import bank as BB
    bk = bank2()
    bk["experience"][0]["bullets"][0]["text"] = "Deployed on **AWS** with **MLflow** tracking"   # standard: bolds these
    other = {"id": "x", "source": "SDE Resume.pdf",
             "text": "Containerized services with Docker on AWS, tracked in MLflow, achieving 4× faster training "
                     "and 25% lower cost across 500+ runs in 1.3s ([GitHub](https://gh/x))."}
    out = BB.house_style(bk, other, other["text"])
    assert out == ("Containerized services with Docker on **AWS**, tracked in **MLflow**, achieving **4x** faster "
                   "training and **25%** lower cost across **500+** runs in **1.3s** ([GitHub](https://gh/x))")
    bolded = BB.markup_bold(out)
    assert "Docker" not in bolded                                   # not bold in the standard resume: never bolded
    rich = {"id": "y", "source": "SDE Resume.pdf", "text": "Built **retrieval pipelines** handling 40 requests"}
    assert BB.house_style(bk, rich, rich["text"]) == rich["text"]   # >= 5% bold already: left alone
    std = bk["experience"][0]["bullets"][1]
    assert BB.house_style(bk, std, "Kept 4× as written.") == "Kept 4× as written."   # standard bullets untouched


def test_a_short_languages_line_becomes_languages_and_databases():
    from coldstart.resume import skills as SK
    scheme = {"Languages": [{"name": "Python", "source": "bank"}],
              "Cloud & Infra": [{"name": "AWS", "source": "bank"}, {"name": "PostgreSQL", "source": "bank"},
                                {"name": "Redis", "source": "bank"}]}
    few_langs = [c for c in fill_cands() if c.type != "language" or c.name == "Python"]
    # with all of fill_cands' languages the line can be filled alone: nothing changes
    assert F.languages_and_databases(scheme, FakeMeasure(), fill_cands())[1] is None
    out, info = F.languages_and_databases(scheme, FakeMeasure(), few_langs)
    assert list(out) == ["Languages & Databases", "Cloud & Infra"]
    assert [e["name"] for e in out["Languages & Databases"]] == ["Python", "PostgreSQL", "Redis"]
    assert [e["name"] for e in out["Cloud & Infra"]] == ["AWS"] and info["moved"] == ["PostgreSQL", "Redis"]
    assert SK.label_accepts("Languages & Databases", "data_infra", False, name="PostgreSQL")
    assert not SK.label_accepts("Languages & Databases", "data_infra", False, name="AWS")
    assert SK.label_accepts("Languages & Databases", "language", False)
    # a Languages line that's already >= 60% full stays as it is
    full = {"Languages": [{"name": n} for n in ("Python", "Go", "Java", "SQL", "C++")], "Cloud & Infra": scheme["Cloud & Infra"]}
    assert F.languages_and_databases(full, FakeMeasure(), fill_cands())[1] is None
    from coldstart.resume.skills import Candidate
    more = few_langs + [Candidate("Rust", "", "bank", type="language"), Candidate("NoSQL", "", "bank", type="data_infra"),
                        Candidate("NoSQL databases", "", "bank", type="data_infra")]
    class Wide(FakeMeasure):
        def skill_line_fits(self, label, names):
            return len(label + ": " + ", ".join(names)) <= 80

        def skill_line_fraction(self, label, names):
            return len(label + ": " + ", ".join(names)) / 80
    filled, rep = F.fill_skill_lines(out, more, Wide(), "deploy", "")
    names = [e["name"] for e in filled["Languages & Databases"]]
    assert "AWS" not in names and names.index("Rust") < names.index("PostgreSQL")    # languages first
    assert not ("NoSQL" in names and "NoSQL databases" in names)
    assert "Languages & Databases" in SK.allowed_labels({"skills": []})


# ---- contradictions never share a page; determinism; curated house bold -------------------------------

def test_two_approved_items_with_contradicting_claims_never_share_the_page():
    bk = bank2()
    acme = bk["experience"][0]
    acme["bullets"] += [b("a5", "Integrated 6 classification models into one evaluation pipeline"),
                        b("a6", "Split the platform into 6 microservices behind an API gateway")]
    scores = {**llm_sel()["scores"], "a5": 1.0, "a6": 1.0}
    plan, _ = O.plan(B.eligible(bk), scores, texts={}, measure=FakeMeasure(), keywords=[], max_bullets=4,
                     max_projects=3, skill_lines=2, line_range=(0, 40), in_template=lambda e: e["id"] != "dawn")
    ids = [u.bank_id for u in plan.bullets["acme"]]
    assert ("a5" in ids) != ("a6" in ids)
    assert O.page_contradictions(plan, bk) == []


def test_same_lead_and_bank_give_the_same_selection(cfg, tmp_path):
    import json as _json
    sel_a = render(cfg, tmp_path, bank2(), llm_sel())[0].selection
    sel_b = render(cfg, tmp_path, bank2(), llm_sel())[0].selection
    assert _json.dumps(sel_a, sort_keys=True) == _json.dumps(sel_b, sort_keys=True)
    # equal values break ties by bank id, whatever order the bank lists them in
    tie = {k: 0.5 for k in llm_sel()["scores"]}
    flipped = bank2()
    flipped["experience"][0]["bullets"].reverse()
    one = render(cfg, tmp_path, bank2(), llm_sel(scores=tie))[0].selection
    two = render(cfg, tmp_path, flipped, llm_sel(scores=tie))[0].selection
    assert one["bullets"] == two["bullets"]


def test_tailoring_asks_the_model_for_temperature_0_and_a_seed(monkeypatch):
    pytest.importorskip("google.genai")
    from coldstart.writer import llm as LLM
    seen = {}

    class FakeModels:
        def generate_content(self, model, contents, config):
            seen["temperature"], seen["seed"] = config.temperature, config.seed
            return type("R", (), {"text": "{}"})()

    class FakeClient:
        models = FakeModels()
    monkeypatch.setenv("GEMINI_MODEL", "m")
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    monkeypatch.setattr("google.genai.Client", lambda api_key: FakeClient())
    c = config.merge({})
    model = LLM.from_config(c, temperature=c["resume"]["llm_temperature"], seed=c["resume"]["llm_seed"])
    model.complete_json("s", "u", {"type": "object"})
    assert seen == {"temperature": 0.0, "seed": 7}


def test_house_bold_uses_the_standard_resumes_tech_names():
    from coldstart.resume import bank as BB
    bk = bank2()
    bk["skills"].append({"name": "Docker", "category": "Generative AI", "level": "proficient"})
    bk["experience"][0]["bullets"][0]["text"] = "Trained models on NVIDIA CUDA clusters"     # plain, not bold
    other = {"id": "x", "source": "SDE Resume.pdf",
             "text": "Containerized services with Docker and Kubernetes on NVIDIA GPUs"}
    out = BB.house_style(bk, other, other["text"])
    assert out == "Containerized services with **Docker** and Kubernetes on **NVIDIA** GPUs"   # Kubernetes: not
    std = bk["experience"][0]["bullets"][0]                                                   # on the standard resume
    assert BB.house_style(bk, std, std["text"]) == std["text"]


def test_predict_only_plans_the_page_without_copying_editing_or_exporting(cfg, tmp_path):
    bk = bank2()
    res, g, geo = render(cfg, tmp_path, bk, llm_sel(), predict_only=True)
    assert [c[0] for c in g.calls if c[0] in ("copy", "batch_update", "delete", "export_pdf", "folder")] == []
    assert res.doc_id is None and res.problems == [] and not (tmp_path / "out.pdf").exists()
    it = res.report["iterations"][-1]
    assert it["predicted"] and it["pages"] == 1 and res.report["capacity"]["bottom"] <= geo.capacity
