"""Bank v2 merge: provenance, the standard resume wins contradictions, review notes survive, junk
skills go. FakeLLM extraction, Typst PDFs built from the same structure."""
import re

import pytest

pytest.importorskip("yaml")
pytest.importorskip("pypdf")

from coldstart import cli
from coldstart.resume import bank as B
from coldstart.resume import contradict as C
from coldstart.resume import merge as MG
from coldstart.resume import tailor as T
from coldstart.writer.llm import FakeLLM
from test_resume import EDU, LATENCY, make_bank, rcfg  # noqa: F401 (fixture)
from test_writer import cfg  # noqa: F401 (fixture)

MAIN = "main.pdf"
LATENCY_25 = LATENCY.replace("23%", "25%")                      # contradicts the standard resume's 23%
LATENCY_REWORDED = LATENCY.replace("Reduced", "Cut")             # the same bullet
NEW_AGIE = "Designed prompt evaluation suites for 3 enterprise chatbot deployments"
TEAM_MAIN = "Led cross-functional team of 8 engineers to design and deploy a sports simulation platform"
TEAM_INTERNS = "Led team of 8 interns in developing a production-ready sports simulation platform"
DAWN = "Built ETL pipelines in Python processing 2 million rows per day for retail analytics"
EDU_CHROMA = "Built a RAG tutoring platform with Chroma and FastAPI over 10,000 pages of textbooks"
EDU_AWS = "Deployed the RAG tutoring platform backend on AWS Fargate with sub-2s query latency"
EDU_AZURE = "Deployed the RAG tutoring platform backend on Azure App Services with sub-2s query latency"
JUNK = "proficient in relational (PostgreSQL) and NoSQL databases"


def esc(s):
    return re.sub(r"([#*_$<>@`\\\[\]~])", r"\\\1", s)


def pdf_of(tmp_path, raw, name):
    typst = pytest.importorskip("typst")
    out = ['#set page(paper: "us-letter")', "= Sam Lee", "sam\\@example.com", "", "== Experience"]
    for e in raw["experience"]:
        out += [esc(f"{e['org']}, {e['location']}") + " \\", esc(f"{e['official_title']}, {e['dates']}")]
        out += ["- " + esc(b["text"]) for b in e["bullets"]] + [""]
    out.append("== Projects")
    for p in raw["projects"]:
        out += [esc(p["name"])] + ["- " + esc(b["text"]) for b in p["bullets"]] + [""]
    out.append("== Skills")
    cats = {}
    for s in raw["skills"]:
        cats.setdefault(s["category"], []).append(s["name"])
    out += [esc(f"{c}: {', '.join(n)}") + " \\" for c, n in cats.items()]
    src, p = tmp_path / (name + ".typ"), tmp_path / name
    text = "\n".join(out) + "\n"
    if p.exists() and src.exists() and src.read_text() == text:
        return p                     # the same resume: keep the same bytes (Typst stamps the build time)
    src.write_text(text)
    p.write_bytes(typst.compile(str(src)))
    return p


def raw(agie=(LATENCY_25, LATENCY_REWORDED, NEW_AGIE), convexia=(TEAM_INTERNS,), edu=(), skills=None, dawn=True):
    exp = [{"org": "AGIE AI", "official_title": "ML Engineer", "dates": "January 2024-November 2024",
            "location": "Mumbai, India", "bullets": [{"text": b, "tags": []} for b in agie]},
           {"org": "Convexia", "official_title": "AI Engineer", "dates": "March 2025-September 2025",
            "location": "San Francisco, California", "bullets": [{"text": b, "tags": []} for b in convexia]}]
    if dawn:
        exp.append({"org": "Dawn Digitech", "official_title": "Data Engineering Intern", "dates": "May 2022-July 2022",
                    "location": "Mumbai, India", "bullets": [{"text": DAWN, "tags": ["etl"]}]})
    return {"header": {"name": "Sam Lee", "email": "sam@example.com", "phone": "", "location": "", "links": []},
            "education": [], "experience": exp,
            "projects": [{"name": "EduMate.ai", "link": "", "tags": [], "bullets": [{"text": b, "tags": []} for b in edu]}]
            if edu else [],
            "skills": skills if skills is not None else [
                {"name": "PostgreSQL", "category": "Databases"}, {"name": "Redis", "category": "Databases"},
                {"name": "Python", "category": "Languages"}, {"name": JUNK, "category": "Languages"}],
            "achievements": []}


def main_bank():
    bk = make_bank()
    conv = next(e for e in bk["experience"] if e["id"] == "convexia")
    conv["bullets"].append({"id": "convexia-b3", "text": TEAM_MAIN, "tags": [], "numbers": B.numbers(TEAM_MAIN)})
    return bk


def run_merge(tmp_path, pdfs, bank=None, conflicts=None, comments=None):
    """pdfs: [(name, raw)]."""
    files, outs = [], []
    for name, r in pdfs:
        files.append(pdf_of(tmp_path, r, name))
        outs.append(r)
    llm = FakeLLM(*outs)
    llm.responses = list(outs)
    return MG.merge_pdfs(bank or main_bank(), conflicts or [], files, llm, main_source=MAIN,
                         out=lambda *_: None, comments=comments)


def by_text(bank, text):
    return next(b for _, b in B.bullet_index(bank).values() if B.plain(b["text"]) == text)


# ---- detection ---------------------------------------------------------------------------------

def test_digits_in_names_and_versions_are_not_metrics():
    a = "Fine-tuned Qwen2.5-0.5B with GPT-4 labels and MobileNetV2 features, reaching 75.2% accuracy"
    b = "Fine-tuned Qwen2.5-1.5B with GPT-3.5 labels and MobileNetV3 features, reaching 75.2% accuracy"
    assert [m[1] for m in C.metrics(a)] == ["75.2"]
    assert C.contradictions(a, b) == []
    assert C.contradictions(a, b.replace("75.2%", "78%")) == ["metric (accuracy): 75.2% vs 78%"]


def test_team_composition_and_stack_claims():
    assert C.contradictions(TEAM_MAIN, TEAM_INTERNS) == ["team: 8 engineers vs 8 interns"]
    assert C.contradictions(TEAM_MAIN, TEAM_MAIN.replace("8", "3"))[0].startswith("team size")
    assert C.contradictions(EDU, EDU_CHROMA, same_project=True) == ["stack (vector database): pinecone vs chroma"]
    assert C.contradictions(EDU_AWS, EDU_AZURE, same_project=True) == ["stack (cloud): aws vs azure"]
    assert C.contradictions(EDU, EDU_AWS, same_project=True) == []          # different slots: compatible


# ---- policy ---------------------------------------------------------------------------------------

def test_standard_resume_wins_and_the_other_version_is_excluded_with_a_note(tmp_path):
    m = run_merge(tmp_path, [("MLE Resume.pdf", raw())])
    bank = m.bank
    main_lat = next(b for _, b in B.bullet_index(bank).values() if b["id"] == "agie-b1")
    assert main_lat["also_in"] == ["MLE Resume.pdf"] and "reviewed" not in main_lat     # reworded copy collapsed
    lat25 = by_text(bank, LATENCY_25)
    assert lat25["reviewed"] is False and "conflict" not in lat25
    interns = by_text(bank, TEAM_INTERNS)
    assert interns["reviewed"] is False
    assert m.conflicts == []                                           # nothing for Aryan to choose
    elig = B.eligible(bank, m.conflicts)
    texts = [B.plain(b["text"]) for _, b in B.bullet_index(elig).values()]
    assert LATENCY in texts and TEAM_MAIN in texts and LATENCY_25 not in texts
    path = tmp_path / "bank.yaml"
    B.save(bank, path)
    notes = B.comments_of(path)
    assert notes[(("bullets", lat25["id"]), "reviewed")].startswith("excluded: contradicts standard resume (agie-b1")
    assert "team: 8 engineers vs 8 interns" in notes[(("bullets", interns["id"]), "reviewed")]
    pend = [x[2] for x in B.pending(B.load(path), [], notes)]
    assert NEW_AGIE in pend and LATENCY_25 not in pend                  # decided items aren't pending


def test_only_non_standard_contradictions_go_to_conflicts_yaml(tmp_path):
    m = run_merge(tmp_path, [("MLE Resume.pdf", raw(edu=(EDU_AWS,), dawn=False)),
                             ("AI Engineer Resume.pdf", raw(edu=(EDU_AZURE,), dawn=False))])
    assert len(m.conflicts) == 1
    c = m.conflicts[0]
    assert c["section"] == "edumate" and c["chosen"] is None and c["why"] == ["stack (cloud): aws vs azure"]
    assert {i["source"] for i in c["items"]} == {"MLE Resume.pdf", "AI Engineer Resume.pdf"}
    elig = B.eligible(m.bank, m.conflicts)
    texts = [B.plain(b["text"]) for _, b in B.bullet_index(elig).values()]
    assert EDU_AZURE not in texts                                      # held out until chosen
    # Pinecone vs Chroma against the standard resume: excluded, not a conflict
    m2 = run_merge(tmp_path, [("MLE Resume.pdf", raw(edu=(EDU_CHROMA,), dawn=False))])
    assert m2.conflicts == [] and by_text(m2.bank, EDU_CHROMA)["reviewed"] is False


def test_remerge_keeps_reviews_and_notes_and_excluded_items_never_flip(tmp_path):
    path = tmp_path / "bank.yaml"
    m = run_merge(tmp_path, [("MLE Resume.pdf", raw())])
    B.save(m.bank, path)
    bank = B.load(path)
    new = by_text(bank, NEW_AGIE)
    new["reviewed"] = True
    dawn = next(e for e in bank["experience"] if e["org"] == "Dawn Digitech")
    B.save(bank, path)
    lines = path.read_text().split("\n")
    for i, l in enumerate(lines):                       # Aryan's own notes, written by hand
        if l == f"- id: {dawn['id']}":
            j = next(k for k in range(i, len(lines)) if lines[k].startswith("  reviewed:"))
            lines[j] = "  reviewed: false   # EXCLUDED by Aryan: never use this role"
        if l.strip() == f"- id: {new['id']}":
            j = next(k for k in range(i, len(lines)) if lines[k].strip().startswith("reviewed:"))
            lines[j] = lines[j] + "   # approved by Aryan (numbers confirmed)"
    path.write_text("\n".join(lines))
    before = path.read_text()
    notes = B.comments_of(path)
    again = run_merge(tmp_path, [("MLE Resume.pdf", raw())], bank=B.load(path), conflicts=m.conflicts, comments=notes)
    B.save(again.bank, path)
    assert path.read_text() == before                                   # nothing changed, notes included
    assert again.report["unchanged"] == ["MLE Resume.pdf"]
    with pytest.raises(B.BankError, match="excluded"):
        B.approve(B.load(path), [dawn["id"]], notes)
    bk = B.load(path)
    B.approve(bk, ["all-bullets"], notes)
    assert by_text(bk, LATENCY_25)["reviewed"] is False                  # "excluded:" note: never flips


def test_junk_skill_strings_are_dropped(tmp_path):
    bk = main_bank()
    bk["skills"].append({"name": "backend frameworks like FastAPI and Flask", "category": "Languages",
                         "level": "unreviewed", "source": "old.pdf"})
    m = run_merge(tmp_path, [("MLE Resume.pdf", raw())], bank=bk)
    names = [s["name"] for s in m.bank["skills"]]
    assert JUNK not in names and "backend frameworks like FastAPI and Flask" not in names
    assert "Redis" in names and {"Languages", "Databases"} <= {c["label"] for c in m.bank["skill_categories"]}
    assert set(m.report["junk_skills"]) == {JUNK, "backend frameworks like FastAPI and Flask"}
    assert MG.is_junk_skill("CI/CD (GitHub Actions, Jenkins)") is False


def test_unreviewed_role_and_skills_are_excluded_until_approved(tmp_path):
    m = run_merge(tmp_path, [("MLE Resume.pdf", raw())])
    elig = B.eligible(m.bank, m.conflicts)
    assert "Dawn Digitech" not in [e["org"] for e in elig["experience"]]
    assert "Redis" not in [s["name"] for s in elig["skills"]]
    dawn = next(e for e in m.bank["experience"] if e["org"] == "Dawn Digitech")
    B.approve(m.bank, [dawn["id"], dawn["bullets"][0]["id"], "Redis"])
    elig = B.eligible(m.bank, m.conflicts)
    assert "Dawn Digitech" in [e["org"] for e in elig["experience"]]
    _, user = T.tailor_prompt({"resume": {"max_bullets_per_role": 4, "max_projects": 3, "skill_labels": []}},
                              elig, {"company": "Acme", "title": None}, "Python")
    assert "25%" not in user and "8 interns" not in user


def test_cli_merge_and_review(rcfg, tmp_path, monkeypatch, capsys):
    B.save(main_bank(), rcfg["resume"]["bank_path"])
    rcfg["resume"]["conflicts_path"] = str(tmp_path / "conflicts.yaml")
    pdf = pdf_of(tmp_path, raw(), "MLE Resume.pdf")
    monkeypatch.setattr(cli, "_load_cfg", lambda: rcfg)
    monkeypatch.setattr("coldstart.writer.llm.from_config", lambda cfg, **kw: FakeLLM(raw()))
    assert cli.main(["--db", str(tmp_path / "t.db"), "resume", "merge", str(pdf)]) == 0
    out = capsys.readouterr().out
    assert "added roles: 1" in out and "contradicts standard resume" in out and "junk skill strings dropped" in out
    assert cli.main(["--db", str(tmp_path / "t.db"), "resume", "review"]) == 0
    out = capsys.readouterr().out
    assert "New roles (1):" in out and "Dawn Digitech" in out and "Redis" in out and "8 interns" not in out


def test_items_deleted_from_the_bank_are_not_re_added_from_an_unchanged_pdf(tmp_path):
    path = tmp_path / "bank.yaml"
    m = run_merge(tmp_path, [("MLE Resume.pdf", raw())])
    bank = m.bank
    bank["skills"] = [s for s in bank["skills"] if s["name"] != "Redis"]          # Aryan deletes a skill
    agie = next(e for e in bank["experience"] if e["id"] == "agie")
    agie["bullets"] = [b for b in agie["bullets"] if B.plain(b["text"]) != NEW_AGIE]   # ... and a bullet
    B.save(bank, path)
    again = run_merge(tmp_path, [("MLE Resume.pdf", raw())], bank=B.load(path), comments=B.comments_of(path))
    assert "Redis" not in [s["name"] for s in again.bank["skills"]]
    assert NEW_AGIE not in [B.plain(b["text"]) for _, b in B.bullet_index(again.bank).values()]
    # a CHANGED pdf is merged again (new content can arrive)
    changed = raw(agie=(LATENCY_25, LATENCY_REWORDED, NEW_AGIE, "Wrote 2 internal RAG demos"))
    third = run_merge(tmp_path, [("MLE Resume.pdf", changed)], bank=again.bank)
    assert "Wrote 2 internal RAG demos" in [B.plain(b["text"]) for _, b in B.bullet_index(third.bank).values()]


def test_versions_of_one_achievement_are_recognised_across_resumes():
    a = "Developed LLM-based NLP pipelines to semantically index insights from 500+ nuclear energy and SMR-related documents"
    b = "Transformed 500+ SMR and nuclear energy policy documents into structured analytical datasets"
    c = "Aggregated 10+ public funding sources into reproducible research pipelines, reducing manual analysis time by 60%"
    assert C.same_achievement(a, b) and not C.same_achievement(a, c)
    pairs = C.exclusive_pairs([{"id": "x", "text": a}, {"id": "y", "text": b}, {"id": "z", "text": c}])
    assert pairs == {"x": {"y"}, "y": {"x"}, "z": set()}


# ---- punctuation: the standard resume's convention ---------------------------------------------------

def test_bullets_from_other_resumes_drop_the_final_period_and_the_critic_asserts_it(rcfg, tmp_path):
    m = run_merge(tmp_path, [("MLE Resume.pdf", raw(agie=(NEW_AGIE + ".",), convexia=()))])
    bank = m.bank
    new = by_text(bank, NEW_AGIE + ".")
    assert B.standard_final_period(bank) is False
    styled = NEW_AGIE.replace(" 3 ", " **3** ")                          # house bold: a number
    assert B.house_style(bank, new, new["text"]) == styled
    assert B.house_style(bank, new, "Cut costs by **28%.**") == "Cut costs by **28%**"
    assert B.house_style(bank, new, "Scaled on AWS Fargate..") == "Scaled on AWS Fargate"
    main = next(b for _, b in B.bullet_index(bank).values() if b["id"] == "agie-b1")
    assert B.house_style(bank, main, "Kept as written.") == "Kept as written."      # standard resume: untouched
    new["reviewed"] = True
    out = {"title_choice": [], "bullets": [{"section_id": "agie", "bank_id": new["id"], "text": new["text"]}],
           "projects": [], "skills": ["Python"], "jd_keywords": [], "gaps": []}
    v, _ = T.selection_checks(rcfg, B.eligible(bank), T.normalize(out), "Python")
    assert "trailing_period" in [x.rule for x in v]
    fixed = T.house_style(B.eligible(bank), T.normalize(out))
    assert fixed["bullets"]["agie"][0]["text"] == styled
    v, _ = T.selection_checks(rcfg, B.eligible(bank), fixed, "Python")
    assert "trailing_period" not in [x.rule for x in v]
    assert T.rewrite_violations(new["id"], new["text"], NEW_AGIE, set()) == []      # not a rephrase
    assert T.rewrite_violations(new["id"], B.house_style(bank, new, new["text"]), styled, set()) == []


# ---- same number, different thing --------------------------------------------------------------------

SIX_MODELS = "Built end-to-end evaluation pipeline integrating 6 classification machine learning models with MLflow tracking"
SIX_SERVICES = "Built modular infrastructure integrating 6 microservices with MLflow, structured logging, and API gateways"


def test_same_number_counting_a_different_thing_contradicts():
    assert C.contradictions(SIX_MODELS, SIX_SERVICES) == ["count: 6 models vs 6 microservices"]
    assert C.contradictions(SIX_MODELS, "Compared 6 predictive models on toxicity data") == []       # same kind
    assert C.contradictions("Indexed 500+ documents", "Parsed 500+ SMR and nuclear energy reports") == []
    assert C.contradictions("Evaluated 15+ features", "Scored 15+ attributes") == []
    assert C.contradictions("10,000+ pages of textbooks", "10,000+ page ingestion with sub-2s latency") == []


def test_policy_pass_excludes_an_approved_item_that_contradicts_the_standard_resume(tmp_path):
    bk = main_bank()
    conv = next(e for e in bk["experience"] if e["id"] == "convexia")
    conv["bullets"].append({"id": "convexia-b1x", "text": SIX_MODELS, "tags": [], "numbers": B.numbers(SIX_MODELS)})
    conv["bullets"].append({"id": "convexia-b8", "text": SIX_SERVICES, "tags": [], "numbers": B.numbers(SIX_SERVICES),
                            "source": "SDE Resume.pdf", "reviewed": True})
    path = tmp_path / "bank.yaml"
    B.save(bk, path)
    lines = path.read_text().split("\n")
    i = next(k for k, l in enumerate(lines) if l.strip() == "- id: convexia-b8")
    j = next(k for k in range(i, len(lines)) if lines[k].strip().startswith("reviewed:"))
    lines[j] += "   # approved by Aryan (numbers confirmed)"
    path.write_text("\n".join(lines))
    m = MG.merge_pdfs(B.load(path), [], [], FakeLLM(), main_source=MAIN, out=lambda *_: None,
                      comments=B.comments_of(path))
    assert m.report["policy_excluded"] == [("convexia-b8", "convexia-b1x", "count: 6 models vs 6 microservices", True)]
    B.save(m.bank, path)
    b8 = by_text(B.load(path), SIX_SERVICES)
    assert b8["reviewed"] is False
    assert B.comments_of(path)[(("bullets", "convexia-b8"), "reviewed")].startswith(
        "excluded: contradicts standard resume (convexia-b1x: count: 6 models vs 6 microservices")
    again = MG.merge_pdfs(B.load(path), [], [], FakeLLM(), main_source=MAIN, out=lambda *_: None,
                          comments=B.comments_of(path))
    assert again.report["policy_excluded"] == []                         # already excluded: nothing changes
