"""Dynamic skills section: add / remove / reorder / rename, from evidence only. FakeLLM, no network."""
import copy
import datetime

import pytest

pytest.importorskip("yaml")
pytest.importorskip("pypdf")

from coldstart import cli
from coldstart.resume import bank as B
from coldstart.resume import gdocs as G
from coldstart.resume import skills as SK
from coldstart.resume import tailor as T
from coldstart.writer.llm import FakeLLM
from test_resume import EDU, JD, JUDGE_OK, good_output, make_bank, rcfg  # noqa: F401 (fixture)
from test_writer import cfg  # noqa: F401 (fixture)


@pytest.fixture
def gcfg():
    from coldstart import config
    from test_gdocs import TEMPLATE
    return config.merge({"resume": {"template_doc_id": TEMPLATE, "max_bullets_per_role": 3, "max_projects": 3}})

EVIDENCE_OUT = {"skills": [
    {"name": "Pinecone", "category": "Generative AI", "bullet_ids": ["edumate-b1"]},
    {"name": "FastAPI", "category": "Generative AI", "bullet_ids": ["edumate-b1"]},
    {"name": "QLoRA", "category": "Machine Learning", "bullet_ids": ["clausewise-b1"]},
    {"name": "PPO", "category": "Machine Learning", "bullet_ids": ["convexia-b2"]},
    {"name": "Kubernetes", "category": "Languages", "bullet_ids": ["edumate-b1"]},      # not in that bullet
    {"name": "pinecone", "category": "Generative AI", "bullet_ids": ["edumate-b1"]},    # wrong case: not verbatim
]}


def evidence(bank=None):
    bank = bank or make_bank()
    kept, rejected = SK.build_evidence(bank, FakeLLM(EVIDENCE_OUT))
    return bank, kept, rejected


def item(name, cat, source="bank", renamed_from=None):
    d = {"category": cat, "name": name, "source": source}
    if renamed_from:
        d["renamed_from"] = renamed_from
    return d


BASE = [item("Python", "Languages"), item("vLLM", "Machine Learning"), item("Docker", "Generative AI")]


def check(cfg, skills, bank=None, ev=None, jd=JD):
    bank = bank or make_bank()
    ev = evidence(bank)[1] if ev is None else ev
    cands = SK.candidates(bank, ev)
    return T.selection_checks(cfg, bank, T.normalize(good_output(skills=skills)), jd, cands), bank, cands


def rules(v):
    return [x.rule for x in v]


# ---- evidence -------------------------------------------------------------------------

def test_link_labels_are_not_evidence_and_acronym_forms_match_bank_skills():
    bank = make_bank()
    bank["skills"].append({"name": "GCP", "category": "Generative AI", "level": "proficient"})
    bank["projects"][2]["bullets"][0]["text"] = EDU + " on Google Cloud Platform (GCP) ([GitHub](https://github.com/x/y))"
    kept, rejected = SK.build_evidence(bank, FakeLLM({"skills": [
        {"name": "GitHub", "category": "Languages", "bullet_ids": ["edumate-b1"]},
        {"name": "Google Cloud Platform (GCP)", "category": "Generative AI", "bullet_ids": ["edumate-b1"]}]}))
    assert ("GitHub", "not verbatim in any cited bullet") in rejected
    assert kept[0]["status"] == "in bank"
    cands = SK.candidates(bank, kept)
    assert [c.name for c in cands if "GCP" in c.name] == ["GCP"] and SK.find(cands, "GCP").bullets == ["edumate-b1"]


def test_evidence_keeps_only_verbatim_names_and_records_bullet_ids():
    _, kept, rejected = evidence()
    by = {e["name"]: e for e in kept}
    assert by["Pinecone"]["bullets"] == ["edumate-b1"] and by["Pinecone"]["status"] == "candidate"
    assert by["QLoRA"]["bullets"] == ["clausewise-b1"] and by["PPO"]["bullets"] == ["convexia-b2"]
    assert "Kubernetes" not in by and ("Kubernetes", "not verbatim in any cited bullet") in rejected
    assert ("pinecone", "not verbatim in any cited bullet") in rejected


def test_skills_evidence_yaml_lists_each_skill_with_its_bullet_ids(rcfg, tmp_path, monkeypatch, capsys):
    B.save(make_bank(), rcfg["resume"]["bank_path"])
    rcfg["resume"]["skills_evidence_path"] = str(tmp_path / "skills_evidence.yaml")
    monkeypatch.setattr(cli, "_load_cfg", lambda: rcfg)
    monkeypatch.setattr("coldstart.writer.llm.from_config", lambda cfg, **kw: FakeLLM(EVIDENCE_OUT))
    assert cli.main(["--db", str(tmp_path / "t.db"), "resume", "check"]) == 0
    out = capsys.readouterr().out
    data = B._yaml().safe_load((tmp_path / "skills_evidence.yaml").read_text())
    rows = {s["name"]: s for s in data["skills"]}
    assert rows["Pinecone"] == {"name": "Pinecone", "category": "Generative AI", "status": "candidate",
                                "bullets": ["edumate-b1"]}
    assert rows["FastAPI"]["status"] == "candidate" and rows["PPO"]["bullets"] == ["convexia-b2"]
    assert data["bank_sha256"] == B.sha256_file(rcfg["resume"]["bank_path"])
    assert "Pinecone [edumate-b1]" in out and "dropped 'Kubernetes'" in out
    # a hand-added entry that no bullet names is ignored on load
    data["skills"].append({"name": "Kubernetes", "category": "Languages", "bullets": ["edumate-b1"]})
    (tmp_path / "skills_evidence.yaml").write_text(B._yaml().safe_dump(data))
    kept, notes = SK.load_evidence(tmp_path / "skills_evidence.yaml", make_bank())
    assert "Kubernetes" not in [e["name"] for e in kept] and any("Kubernetes" in n for n in notes)


# ---- add / remove ------------------------------------------------------------------------

def test_evidenced_pinecone_can_be_added_but_jd_only_kubernetes_cannot(rcfg):
    (v, gaps), bank, cands = check(rcfg, BASE + [item("Pinecone", "Generative AI", "evidence")])
    assert v == []
    (v, gaps), _, _ = check(rcfg, BASE + [item("Kubernetes", "Languages", "evidence")])
    assert rules(v) == ["skill_not_evidenced"] and "gap" in str(v[0])
    assert gaps["missing"] == ["Kubernetes"]
    sel = T.complete(bank, T.normalize(good_output(skills=BASE + [item("Pinecone", "Generative AI", "evidence")])),
                     rcfg, cands, JD)
    assert sel["skills"]["Generative AI"] == [{"name": "Docker", "source": "bank"},
                                              {"name": "Pinecone", "source": "evidence", "evidence": ["edumate-b1"]}]
    d = SK.diff(bank, sel["skills"])
    assert d["Generative AI"]["added"] == [("Pinecone", ["edumate-b1"])]
    assert d["Languages"]["removed"] == ["Go"] and d["Machine Learning"]["removed"] == ["PyTorch"]


def test_without_evidence_a_skill_only_in_a_bullet_is_not_a_candidate(rcfg):
    (v, _), _, cands = check(rcfg, BASE + [item("Pinecone", "Generative AI", "evidence")], ev=[])
    assert rules(v) == ["skill_not_evidenced"] and SK.find(cands, "Pinecone") is None


def test_familiar_rust_is_excluded_even_if_the_jd_asks_and_a_bullet_names_it(rcfg):
    bank = make_bank()
    bank["skills"].append({"name": "Rust", "category": "Languages", "level": "familiar"})
    bank["projects"][0]["bullets"][0]["text"] += " and a Rust tokenizer"
    llm = FakeLLM({"skills": [{"name": "Rust", "category": "Languages", "bullet_ids": ["inferno-b1"]}]})
    kept, _ = SK.build_evidence(bank, llm)
    assert kept == [{"name": "Rust", "category": "Languages", "bullets": ["inferno-b1"], "status": "excluded: familiar"}]
    cands = SK.candidates(bank, kept)
    assert SK.find(cands, "Rust") is None
    jd = JD + " Rust is a plus."
    out = good_output(skills=BASE + [item("Rust", "Languages", "evidence")], jd_keywords=["Python", "Rust"])
    v, gaps = T.selection_checks(rcfg, bank, T.normalize(out), jd, cands)
    assert rules(v) == ["familiar_skill"] and gaps["familiar_only"] == ["Rust"]
    out = good_output(skills=BASE + [item("Rust", "Languages", renamed_from="Python")])
    assert rules(T.selection_checks(rcfg, bank, T.normalize(out), jd, cands)[0]) == ["familiar_skill"]
    block = T.tailor_prompt(rcfg, bank, {"company": "Acme", "title": None}, jd, cands=cands)[1].split("CANDIDATE SKILLS")[1]
    assert "- Rust" not in block and "- Python" in block


# ---- renames ---------------------------------------------------------------------------------

def vllm_bank():
    bank = make_bank()
    next(s for s in bank["skills"] if s["name"] == "vLLM")["name"] = "VLLM"
    bank["skills"] += [{"name": "Reinforcement Learning", "category": "Machine Learning", "level": "proficient"},
                       {"name": "LLM Fine-Tuning", "category": "Machine Learning", "level": "proficient"},
                       {"name": "PeFT", "category": "Machine Learning", "level": "proficient"}]
    return bank


def test_vllm_to_vllm_passes_deterministically_and_with_the_judge(rcfg):
    bank = vllm_bank()
    skills = [item("Python", "Languages"), item("vLLM", "Machine Learning", renamed_from="VLLM"),
              item("Docker", "Generative AI")]
    (v, _), _, cands = check(rcfg, skills, bank)
    assert v == []
    sel = T.complete(bank, T.normalize(good_output(skills=skills)), rcfg, cands, JD)
    assert SK.renames(sel["skills"]) == [("VLLM", "vLLM")]
    judge = FakeLLM({**JUDGE_OK, "renames": [{"from": "VLLM", "to": "vLLM",
                                              "same_skill": {"score": 5, "reason": "casing"}}]})
    _, jv = T.judge_check(judge, bank, sel, JD)
    assert jv == [] and "VLLM -> vLLM" in judge.calls[0]["user"]
    # the same name written with new casing and no renamed_from is recorded as a rename too
    (v, _), _, _ = check(rcfg, [item("Python", "Languages"), item("vLLM", "Machine Learning"),
                                item("Docker", "Generative AI")], bank)
    assert v == []


def test_broadening_rename_fails(rcfg):
    bank = vllm_bank()
    (v, _), _, _ = check(rcfg, BASE + [item("Robotics", "Machine Learning", renamed_from="Reinforcement Learning")],
                         bank)
    assert rules(v) == ["rename_changes_skill"]
    (v, _), _, _ = check(rcfg, BASE + [item("Reinforcement Learning for Robotics", "Machine Learning",
                                            renamed_from="Reinforcement Learning")], bank)
    assert rules(v) == ["rename_adds_skill"]
    # a rename that passes the code checks still needs the judge's 5
    skills = BASE + [item("Deep Reinforcement Learning", "Machine Learning", renamed_from="Reinforcement Learning")]
    (v, _), _, cands = check(rcfg, skills, bank)
    assert v == []
    sel = T.complete(bank, T.normalize(good_output(skills=skills)), rcfg, cands, JD)
    judge = FakeLLM({**JUDGE_OK, "renames": [{"from": "Reinforcement Learning", "to": "Deep Reinforcement Learning",
                                              "same_skill": {"score": 2, "reason": "narrower, different claim"}},
                                             {"from": "VLLM", "to": "vLLM", "same_skill": {"score": 5, "reason": "casing"}}]})
    assert rules(T.judge_check(judge, bank, sel, JD)[1]) == ["rename_meaning_changed"]
    assert rules(T.judge_check(FakeLLM(JUDGE_OK), bank, sel, JD)[1]) == ["judge_missing_rename"] * 2


def test_rename_of_a_non_candidate_fails(rcfg):
    (v, _), _, _ = check(rcfg, BASE + [item("K8s", "Languages", renamed_from="Kubernetes")])
    assert rules(v) == ["rename_of_non_candidate"]
    (v, _), _, _ = check(rcfg, BASE + [item("Golang", "Languages", renamed_from="Go")])     # Go is familiar
    assert rules(v) == ["familiar_skill"]


def test_rename_may_name_tools_only_if_they_are_candidates(rcfg):
    bank = vllm_bank()
    ok = BASE + [item("Fine-tuning (QLoRA, PEFT)", "Machine Learning", renamed_from="LLM Fine-Tuning")]
    (v, _), _, _ = check(rcfg, ok, bank)
    assert v == []
    (v, _), _, _ = check(rcfg, ok, bank, ev=[])          # QLoRA not evidenced -> not allowed
    assert rules(v) == ["rename_adds_skill"] and "QLoRA" in str(v[0])


def test_code_decides_labels_and_lines_and_jd_matches_come_first(rcfg):
    (v, sec), bank, cands = check(rcfg, [item("Python", "Languages"), item("vLLM", "Machine Learning")])
    assert v == []                                     # no layout failure is ever sent back to the LLM
    sel = T.complete(bank, T.normalize(good_output(skills=[item("Python", "Generative AI")])), rcfg, cands,
                     "Research on retrieval.")
    assert list(sel["skills"]) == ["Languages"]        # the LLM's category is ignored: code picks the label
    v, sec = SK.resolve(bank, cands, [item("Python", "?"), item("vLLM", "?"), item("Docker", "?"),
                                      item("PyTorch", "?")], labels=["A", "B", "C", "D"],
                        label_cfg={"A": ["language"], "B": ["framework"], "C": ["data_infra"], "D": ["ml_method"]},
                        job_text="Python research")
    assert v == [] and len(sec) <= SK.MAX_LINES and "A" in sec      # the line the job names is kept
    skills = [item("Docker", "x"), item("Pinecone", "x", "evidence"), item("Python", "x"), item("PyTorch", "x"),
              item("vLLM", "x")]
    jd = "Research on retrieval. We use Pinecone."
    sel = T.complete(bank, T.normalize(good_output(skills=skills)), rcfg, cands, jd)
    assert SK.lines(bank, sel["skills"]) == {"Languages": ["Python"], "Machine Learning": ["PyTorch", "vLLM"],
                                             "Generative AI": ["Pinecone", "Docker"]}


def test_prompt_lists_candidates_but_leaves_layout_to_code(rcfg):
    bank, kept, _ = evidence()
    system, user = T.tailor_prompt(rcfg, bank, {"company": "Acme", "title": None}, JD, cands=SK.candidates(bank, kept))
    block = user.split("CANDIDATE SKILLS")[1]
    assert "- Pinecone  [source: evidence]  evidence: edumate-b1" in block and "- Go " not in block
    assert "LABELS" not in block and "ORIGINAL LINES" not in block
    assert "Code decides the lines" in system and "category" not in str(T.TAILOR_SCHEMA["properties"]["skills"])


# ---- layout: a wrapping skills line drops skills before bullets ---------------------------------

def test_wrapping_skills_line_drops_skills_before_bullets(gcfg, tmp_path):
    cfg = gcfg
    from test_gdocs import FakeGoogle, run, selection
    sel = selection(cfg, skills={
        "Languages": [{"name": "Python", "source": "bank"}, {"name": "Go", "source": "bank"},
                      {"name": "Rust", "source": "bank"}],
        "Machine Learning": [{"name": "vLLM", "source": "bank"}, {"name": "PyTorch", "source": "bank"}]})

    def long_langs(doc):
        return any(line.startswith("Languages:") and line.count(",") >= 2 for line in doc.lines())

    g = FakeGoogle(pages=lambda doc: 2 if long_langs(doc) else 1)
    seen = []

    def wraps(pdf, lines):
        seen.append(copy.deepcopy(lines))
        return ["Languages"] if len(lines["Languages"]) > 2 else []

    res = run(cfg, tmp_path, g, sel, wraps=wraps)
    assert res.dropped_skills == [("Languages", "Rust")] and res.dropped == []
    assert seen[0]["Languages"] == ["Python", "Go", "Rust"] and seen[-1]["Languages"] == ["Python", "Go"]
    assert "Languages: Python, Go" in g.docs[res.doc_id].lines()
    assert "Machine Learning: vLLM, PyTorch" in g.docs[res.doc_id].lines()
    assert [c[0] for c in g.calls].count("copy") == 2          # one fresh copy per re-render


def test_single_skill_line_that_still_wraps_is_an_error(gcfg, tmp_path):
    cfg = gcfg
    from test_gdocs import FakeGoogle, run, selection
    sel = selection(cfg, skills={"Languages": [{"name": "Python", "source": "bank"}],
                                 "Machine Learning": [{"name": "vLLM", "source": "bank"}]})
    with pytest.raises(G.GDocsError, match="still wraps"):
        run(cfg, tmp_path, FakeGoogle(), sel, wraps=lambda pdf, lines: ["Languages"])


def test_skill_line_wraps_reads_the_pdf(tmp_path):
    typst = pytest.importorskip("typst")
    pytest.importorskip("pdfplumber")
    short = ["Python", "Go"]
    long = [f"Library{i:02d}" for i in range(40)]
    (tmp_path / "s.typ").write_text('#set page(paper: "us-letter")\n'
                                    f"*Languages:* {', '.join(short)}\n\n*Machine Learning:* {', '.join(long)}\n")
    pdf = typst.compile(str(tmp_path / "s.typ"))
    assert G.skill_line_wraps(pdf, {"Languages": short, "Machine Learning": long}) == ["Machine Learning"]


def test_a_line_too_long_for_one_line_is_trimmed_by_code_not_sent_back(rcfg):
    bank, kept, _ = evidence()
    many = BASE + [item(n, "x", "evidence") for n in ("QLoRA", "PPO")] + [item("PyTorch", "x")]
    (v, _), _, cands = check(rcfg, many, bank, kept)
    assert v == []
    notes = []
    _, sec = SK.resolve(bank, cands, many, job_text=JD, labels=SK.allowed_labels(bank),
                        label_cfg=rcfg["resume"]["skill_label_types"], notes=notes)
    budget = max(SK.line_budgets(bank).values())
    assert all(len(SK.line_text(c, [e["name"] for e in es])) <= SK.LINE_SLACK * budget for c, es in sec.items())
    assert any("fits on one line" in n for n in notes)


def test_left_edge_may_follow_content_only_to_an_original_line_start():
    from coldstart.resume import fidelity as F
    o = F.Profile(612, 792, 1, 32.2, 30, 576, 760, {("Times", 10.0)}, 12.0, {32.2, 35.2, 36.0})

    def r(left):
        return F.Profile(612, 792, 1, left, 30, 576, 700, {("Times", 10.0)}, 12.0, {left})

    assert F.compare(o, r(35.2)) == []                       # the uneven bullet was left out
    assert F.compare(o, r(35.2), strict=True) != []
    assert F.compare(o, r(33.7)) != [] and F.compare(o, r(31.0)) != []



# ---- skill types and labels (default mapping) ------------------------------------------------------

def test_default_label_types_put_each_skill_on_a_line_that_takes_its_type():
    bank = make_bank()
    bank["skills"] += [{"name": "PostgreSQL", "category": "Languages", "level": "proficient"},
                       {"name": "Reinforcement Learning", "category": "Machine Learning", "level": "proficient"},
                       {"name": "LangChain", "category": "Generative AI", "level": "proficient"}]
    _, kept, _ = evidence(bank)
    cands = SK.candidates(bank, kept)
    labels = SK.allowed_labels(bank) + ["Cloud & Infra"]
    v, sec = SK.resolve(bank, cands, [item("PostgreSQL", "Languages"), item("Pinecone", "Machine Learning", "evidence"),
                                      item("Docker", "Generative AI")], labels=labels)
    assert v == []                                       # no wrong label is possible: code picks it
    for lab, es in sec.items():
        for e in es:
            c = SK.find(cands, e["name"])
            assert SK.label_accepts(lab, c.type, c.llm, name=c.name), (lab, e["name"])
    v, sec = SK.resolve(bank, cands, [item("Python", "x"), item("Reinforcement Learning", "x"),
                                      item("LangChain", "x")], labels=labels)
    assert v == [] and list(sec) == ["Languages", "Machine Learning", "Generative AI"]
    assert SK.label_accepts("Generative AI", "framework", True) and not SK.label_accepts("Generative AI", "framework", False)
    assert SK.label_accepts("Systems & Tools", "tool", False) and SK.label_accepts("Libraries/Frameworks", "framework", False)


def test_every_skill_gets_a_type_and_guesses_are_flagged(tmp_path):
    bank = make_bank()
    bank["skills"].append({"name": "Quantum Widgets", "category": "Tools", "level": "proficient"})
    bank["skills"][0]["type"] = "language"                    # already set: kept
    got = SK.assign_types(bank)
    by = {n: (t, c) for n, t, c in got}
    assert "Python" not in by and by["PyTorch"] == ("framework", True) and by["Docker"] == ("data_infra", True)
    assert by["Quantum Widgets"][1] is False
    assert all(s.get("type") in SK.TYPES for s in bank["skills"])
    B.save(bank, tmp_path / "bank.yaml")
    notes = B.comments_of(tmp_path / "bank.yaml")
    assert notes[(("skills", "Quantum Widgets"), "type")] == "type guessed: check it"
    assert (("skills", "PyTorch"), "type") not in notes
    assert B.check(B.load(tmp_path / "bank.yaml")) == []


def test_deployment_focused_jobs_get_a_cloud_infra_line_from_code(rcfg):
    rcfg["resume"]["skill_label_types"] = {}
    bank = make_bank()
    bank["skills"].append({"name": "AWS", "category": "Generative AI", "level": "proficient"})
    _, kept, _ = evidence(bank)
    cands = SK.candidates(bank, kept)
    no_infra = [item("Python", "x"), item("vLLM", "x"), item("PyTorch", "x")]
    rcfg["resume"]["skill_labels"] = ["Cloud & Infra"]
    jd = "We deploy production AI systems for enterprises."
    v, _ = T.selection_checks(rcfg, bank, T.normalize(good_output(skills=no_infra)), jd, cands)
    assert v == []                                        # never a failure the LLM must fix
    sel = T.complete(bank, T.normalize(good_output(skills=no_infra)), rcfg, cands, jd)
    assert "Cloud & Infra" in sel["skills"] and len(sel["skills"]) <= SK.MAX_LINES
    assert {"AWS", "Docker"} <= {e["name"] for e in sel["skills"]["Cloud & Infra"]}
    sel = T.complete(bank, T.normalize(good_output(skills=no_infra)), rcfg, cands, "Research on LLM reasoning.")
    assert "Cloud & Infra" not in sel["skills"]
