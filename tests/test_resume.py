"""Component 6: resume tailoring. FakeLLM only, fixture PDFs built here with Typst, no network."""
import base64
import copy
import email
import email.policy
import io
import json

import pytest

pytest.importorskip("yaml")
pytest.importorskip("pypdf")

from coldstart import cli, config
from coldstart.resume import bank as B
from coldstart.resume import extract as X
from coldstart.resume import render as R
from coldstart.resume import skills as SK
from coldstart.resume import suggest as G
from coldstart.resume import tailor as T
from coldstart.resume import versions as V
from coldstart.writer import write
from coldstart.writer.llm import FakeLLM, LLMConfigError
from test_followup import FakeSender, cold, make_run, sent_thread
from test_writer import NewSender, add_verified, approve, cfg, conn, send_new  # noqa: F401 (fixtures)

LATENCY = "Reduced chatbot response latency by 23% (1.3s to 1.0s) by integrating Dialogflow with Vertex AI"
RETRIEVAL = "Built an embedding-based retrieval pipeline achieving 80% precision@k for startup discovery"
CICD = "Cut CI/CD runtime by 30% by modularizing training and evaluation workflows"
RL = "Trained PPO and SAC agents for vehicle navigation across 500 closed-loop test runs"
INFERNO = "Built Inferno, an LLM inference engine with INT8 KV cache quantization and continuous batching"
CLAUSE = "Fine-tuned Qwen2.5-0.5B with QLoRA for 41-class legal clause classification"
EDU = "Built a RAG tutoring platform with Pinecone and FastAPI over 10,000 pages of textbooks"

JD = ("We are hiring an ML Engineer. You will build retrieval and LLM inference systems in Python and Go, "
      "deploy on Kubernetes, and care about latency.")


def make_bank(**kw):
    bank = {
        "header": {"name": "Sam Lee", "email": "sam@example.com", "phone": "(555) 010-0000",
                   "location": "Los Angeles, California",
                   "links": [{"label": "GitHub", "url": "https://github.com/samlee"}]},
        "education": [{"school": "University of Southern California", "degree": "MS in Applied Data Science",
                       "location": "Los Angeles, California", "dates": "December 2026"}],
        "experience": [
            {"id": "agie", "org": "AGIE AI", "official_title": "AI Engineer",
             "approved_titles": ["AI Engineer", "ML Engineer"], "dates": "January 2024-November 2024",
             "location": "Mumbai, India",
             "bullets": [{"id": "agie-b1", "text": LATENCY, "tags": ["llm"], "numbers": B.numbers(LATENCY)},
                         {"id": "agie-b2", "text": RETRIEVAL, "tags": ["retrieval"], "numbers": B.numbers(RETRIEVAL)}]},
            {"id": "convexia", "org": "Convexia", "official_title": "AI Engineer", "approved_titles": ["AI Engineer"],
             "dates": "March 2025-September 2025", "location": "San Francisco, California",
             "bullets": [{"id": "convexia-b1", "text": CICD, "tags": ["mlops"], "numbers": B.numbers(CICD)},
                         {"id": "convexia-b2", "text": RL, "tags": ["rl"], "numbers": B.numbers(RL)}]},
        ],
        "projects": [
            {"id": "inferno", "name": "Inferno", "link": "https://github.com/samlee/inferno", "tags": ["inference"],
             "bullets": [{"id": "inferno-b1", "text": INFERNO, "tags": ["llm"], "numbers": B.numbers(INFERNO)}]},
            {"id": "clausewise", "name": "Clausewise", "link": "", "tags": ["nlp"],
             "bullets": [{"id": "clausewise-b1", "text": CLAUSE, "tags": ["nlp"], "numbers": B.numbers(CLAUSE)}]},
            {"id": "edumate", "name": "EduMate.ai", "link": "", "tags": ["rag"],
             "bullets": [{"id": "edumate-b1", "text": EDU, "tags": ["rag"], "numbers": B.numbers(EDU)}]},
        ],
        "skills": [{"name": "Python", "category": "Languages", "level": "expert"},
                   {"name": "Go", "category": "Languages", "level": "familiar"},
                   {"name": "PyTorch", "category": "Machine Learning", "level": "proficient"},
                   {"name": "vLLM", "category": "Machine Learning", "level": "proficient"},
                   {"name": "Docker", "category": "Generative AI", "level": "proficient"}],
        "achievements": [{"id": "ach-1", "text": "Won 1st place among 100+ teams at an LA hackathon"}],
        "reviewed": True,
    }
    bank.update(kw)
    return bank


def good_output(**over):
    out = {"title_choice": [{"exp_id": "agie", "title": "ML Engineer"}, {"exp_id": "convexia", "title": "AI Engineer"}],
           "bullets": [{"section_id": "agie", "bank_id": "agie-b2", "text": RETRIEVAL},
                       {"section_id": "agie", "bank_id": "agie-b1",
                        "text": "Integrated Dialogflow with Vertex AI, reducing chatbot response latency by 23% "
                                "(1.3s to 1.0s)"},
                       {"section_id": "convexia", "bank_id": "convexia-b1", "text": CICD},
                       {"section_id": "inferno", "bank_id": "inferno-b1", "text": INFERNO}],
           "projects": ["inferno", "edumate"],
           "skills": ["Python", "vLLM", "PyTorch", "Docker"],
           "jd_keywords": ["Python", "Go", "Kubernetes", "retrieval", "latency"],
           "gaps": ["Kubernetes"]}
    out.update(over)
    return out


JUDGE_OK = {"bullets": [{"bank_id": "agie-b1", "meaning_preserved": {"score": 5, "reason": "reordered only"}}],
            "relevance": {"score": 4, "reason": "retrieval + inference"}}


@pytest.fixture
def rcfg(cfg, tmp_path):
    cfg["resume"].update({"bank_path": str(tmp_path / "bank.yaml"), "out_dir": str(tmp_path / "out"),
                          "suggestions_path": str(tmp_path / "sugg.yaml"), "template": str(tmp_path / "none.typ"),
                          "renderer": "typst",
                          # the fixture bank files vLLM/PyTorch under Machine Learning and Docker under
                          # Generative AI; the default label->type mapping is tested in test_skills
                          "skill_label_types": {"Languages": ["language"], "Machine Learning": ["ml_method", "framework"],
                                                "Generative AI": ["framework", "data_infra"]}})
    return cfg


def lead_row(company="Acme"):
    return {"id": 1, "company": company, "title": "ML Engineer", "company_context": ""}


def checks(cfg, out, bank=None):
    return T.selection_checks(cfg, bank or make_bank(), T.normalize(out), JD)


def rules(cfg, out, bank=None):
    return [v.rule for v in checks(cfg, out, bank)[0]]


# ---- extraction -------------------------------------------------------------

RESUME_TYP = """
#set page(paper: "us-letter")
= Sam Lee
Los Angeles, California | (555) 010-0000 | sam@example.com | #link("https://github.com/samlee")[GitHub]

== Experience
AGIE AI, Mumbai, India \\ AI Engineer, January 2024-November 2024
- %s
- %s

== Projects
Inferno #link("https://github.com/samlee/inferno")[(GitHub)]
- %s

== Skills
Languages: Python, Go
""".replace("@", "\\@") % (LATENCY, RETRIEVAL.replace("@", "\\@"), INFERNO)


@pytest.fixture
def resume_pdf(tmp_path):
    typst = pytest.importorskip("typst")
    (tmp_path / "r.typ").write_text(RESUME_TYP)
    path = tmp_path / "resume.pdf"
    path.write_bytes(typst.compile(str(tmp_path / "r.typ"), root=str(tmp_path)))
    return path


def raw_structure(extra_bullet=None):
    agie = [{"text": LATENCY, "tags": ["llm"]}, {"text": RETRIEVAL, "tags": ["retrieval"]}]
    if extra_bullet:
        agie.append({"text": extra_bullet, "tags": []})
    return {"header": {"name": "Sam Lee", "email": "sam@example.com", "phone": "(555) 010-0000",
                       "location": "Los Angeles, California",
                       "links": [{"label": "GitHub", "url": "https://github.com/samlee"}]},
            "education": [],
            "experience": [{"org": "AGIE AI", "official_title": "AI Engineer", "dates": "January 2024-November 2024",
                            "location": "Mumbai, India", "bullets": agie}],
            "projects": [{"name": "Inferno", "link": "https://github.com/samlee/inferno", "tags": ["inference"],
                          "bullets": [{"text": INFERNO, "tags": ["llm"]}]}],
            "skills": [{"name": "Python", "category": "Languages"}, {"name": "Go", "category": "Languages"}],
            "achievements": []}


def test_extraction_writes_an_unreviewed_bank_that_matches_the_pdf(resume_pdf, tmp_path):
    out = tmp_path / "bank.yaml"
    bank = X.extract(resume_pdf, FakeLLM(raw_structure()), out)
    loaded = B.load(out)
    assert loaded == bank and loaded["reviewed"] is False and B.check(loaded) == []
    agie = loaded["experience"][0]
    assert agie["id"] == "agie-ai" and agie["approved_titles"] == ["AI Engineer"]
    assert agie["bullets"][0] == {"id": "agie-ai-b1", "text": LATENCY, "tags": ["llm"],
                                  "numbers": ["23", "1.3", "1.0"]}
    assert {s["level"] for s in loaded["skills"]} == {"proficient"}
    assert loaded["projects"][0]["link"] == "https://github.com/samlee/inferno"


def test_extraction_rejects_a_bullet_that_is_not_in_the_pdf(resume_pdf, tmp_path):
    out = tmp_path / "bank.yaml"
    invented = "Deployed models on Kubernetes serving 2M requests per day"
    with pytest.raises(X.ExtractionError) as ei:
        X.extract(resume_pdf, FakeLLM(raw_structure(invented)), out)
    assert any("not in the PDF text" in p and "Kubernetes" in p for p in ei.value.problems)
    assert not out.exists()                                       # nothing written


def test_extraction_rejects_a_light_rewrite_and_a_foreign_link(resume_pdf, tmp_path):
    raw = raw_structure()
    raw["experience"][0]["bullets"][0]["text"] = LATENCY.replace("23%", "25%").replace("Reduced", "Slashed")
    raw["projects"][0]["link"] = "https://github.com/someone-else/inferno"
    raw["skills"].append({"name": "Kubernetes", "category": "Languages"})
    with pytest.raises(X.ExtractionError) as ei:
        X.extract(resume_pdf, FakeLLM(raw), tmp_path / "bank.yaml")
    text = "\n".join(ei.value.problems)
    assert "not in the PDF text" in text and "not a link in the PDF" in text and "'Kubernetes'" in text


def test_extraction_tolerates_pdf_line_breaks(resume_pdf):
    text = X.pdf_text(resume_pdf)
    assert X.similarity(LATENCY, text) >= 0.9 and X.similarity(INFERNO, text) >= 0.9


def test_extract_refuses_to_overwrite_a_reviewed_bank(resume_pdf, tmp_path):
    out = tmp_path / "bank.yaml"
    out.write_text("reviewed: true\n")
    with pytest.raises(B.BankError, match="--force"):
        X.extract(resume_pdf, FakeLLM(raw_structure()), out)


def test_check_flags_schema_problems():
    bank = make_bank()
    bank["skills"][0]["level"] = "guru"
    bank["experience"][0]["approved_titles"] = ["ML Engineer"]          # official title missing
    bank["experience"][1]["bullets"][0]["numbers"] = ["31"]
    p = "\n".join(B.check(bank))
    assert "level must be one of" in p and "must include the official title" in p and "don't match the text" in p
    assert B.check(make_bank()) == []


# ---- the review gate --------------------------------------------------------

def test_tailor_refuses_while_unreviewed(rcfg, conn, tmp_path, monkeypatch, capsys):
    B.save(make_bank(reviewed=False), rcfg["resume"]["bank_path"])
    with pytest.raises(B.BankError, match="review resume/bank.yaml \\(titles, skill levels\\), then set reviewed: true"):
        B.load_checked(rcfg["resume"]["bank_path"])
    lead = add_verified(conn)
    monkeypatch.setattr(cli, "_load_cfg", lambda: rcfg)
    llm = FakeLLM(good_output())
    monkeypatch.setattr("coldstart.writer.llm.from_config", lambda cfg, **kw: llm)
    rc = cli.main(["--db", str(tmp_path / "t.db"), "resume", "tailor", str(lead["id"])])
    assert rc == 1 and "then set reviewed: true" in capsys.readouterr().err and llm.calls == []


# ---- the critic -------------------------------------------------------------

def test_good_selection_passes(rcfg):
    v, gaps = checks(rcfg, good_output())
    assert v == []
    assert gaps["missing"] == ["Kubernetes"] and gaps["familiar_only"] == ["Go"]


def test_title_must_be_an_approved_title(rcfg):
    bad = good_output(title_choice=[{"exp_id": "agie", "title": "Senior ML Engineer"}])
    assert rules(rcfg, bad) == ["title_not_approved"]
    ok = good_output(title_choice=[{"exp_id": "agie", "title": "ML Engineer"}])   # in approved_titles
    assert rules(rcfg, ok) == []
    assert rules(rcfg, good_output(title_choice=[{"exp_id": "agie", "title": "ml engineer"}])) == \
        ["title_not_approved"]                                                    # exact match only


def with_rewrite(text, bank_id="agie-b1"):
    out = good_output()
    for b in out["bullets"]:
        if b["bank_id"] == bank_id:
            b["text"] = text
    return out


@pytest.mark.parametrize("text, expected", [
    (LATENCY.replace("23%", "25%"), ["number_dropped", "number_added_or_changed"]),
    (LATENCY + " on Kubernetes", ["new_term"]),
    (LATENCY.replace(" (1.3s to 1.0s)", ""), ["number_dropped", "number_dropped"]),
    ("Reduced chatbot response latency by 23% (1.3s to 1.0s) by integrating Dialogflow with Vertex AI, "
     "improving engagement for every pilot customer across the platform", ["rewrite_too_long"]),
    (LATENCY.replace("Dialogflow", "Rasa"), ["new_term"]),
    (LATENCY.replace("Dialogflow", "kubernetes"), ["new_term"]),                    # lower-case tech names too
])
def test_rewrites_that_change_facts_fail(rcfg, text, expected):
    assert rules(rcfg, with_rewrite(text)) == expected


def test_bullet_must_exist_and_belong_to_its_section(rcfg):
    rcfg["resume"]["max_bullets_per_role"] = 3
    out = good_output()
    out["bullets"].append({"section_id": "agie", "bank_id": "convexia-b2", "text": RL})
    out["bullets"].append({"section_id": "agie", "bank_id": "made-up", "text": "x"})
    assert rules(rcfg, out) == ["too_many_bullets", "bullet_wrong_section", "unknown_bullet"]


def test_familiar_skill_is_never_selected_and_missing_keywords_are_gaps(rcfg):
    out = good_output(skills=["Python", "Go", "Kubernetes", "vLLM", "Docker"])
    v, gaps = checks(rcfg, out)
    assert [x.rule for x in v] == ["familiar_skill", "skill_not_evidenced"]
    assert "Kubernetes" in gaps["missing"] and "never add it" in str(v[1])
    sel = T.complete(make_bank(), T.normalize(out), rcfg)
    names = SK.names(make_bank(), sel["skills"])
    assert "Python" in names and "Go" not in names and "Kubernetes" not in names


def test_keywords_not_in_the_job_text_are_ignored(rcfg):
    _, gaps = checks(rcfg, good_output(jd_keywords=["Python", "Rust"]))
    assert gaps["keywords"] == ["Python"] and gaps["not_in_job_text"] == ["Rust"] and gaps["missing"] == []


def test_code_gives_every_role_a_bullet_and_projects_are_bounded(rcfg):
    out = good_output(projects=["inferno"])
    out["bullets"] = [b for b in out["bullets"] if b["section_id"] != "convexia"]
    assert rules(rcfg, out) == ["project_count"]              # a role without bullets is not the LLM's to fix
    out["scores"] = [{"id": "convexia-b2", "score": 0.9}]
    sel = T.complete(make_bank(), T.normalize(out), rcfg)
    assert [b["bank_id"] for b in sel["bullets"]["convexia"]] == ["convexia-b2"]   # its best-scored bullet


def test_tailor_loop_feeds_violations_back_then_passes(rcfg):
    bad = with_rewrite(LATENCY.replace("23%", "25%"))
    writer, judge = FakeLLM(bad, good_output()), FakeLLM(JUDGE_OK)
    r = T.tailor_lead(rcfg, make_bank(), lead_row(), JD, writer, judge)
    assert [a.status for a in r.attempts] == ["rejected", "approved"]
    assert "'25'" in writer.calls[1]["user"] and "FAILED REVIEW" in writer.calls[1]["user"]
    assert len(judge.calls) == 2 and "Integrated Dialogflow" in judge.calls[1]["user"]
    assert r.final.selection["gaps"] == ["Kubernetes"]


def test_judge_meaning_change_or_low_relevance_fails(rcfg):
    judge = FakeLLM({"bullets": [{"bank_id": "agie-b1", "meaning_preserved": {"score": 4, "reason": "adds scope"}}],
                     "relevance": {"score": 2, "reason": "weak"}})
    r = T.tailor_lead(rcfg, make_bank(), lead_row(), JD, FakeLLM(good_output()), judge)
    assert r.final.status == "rejected"
    assert [v.rule for v in r.final.violations] == ["meaning_changed", "low_relevance"]


def test_unchanged_bullets_need_no_meaning_score(rcfg):
    out = good_output()
    out["bullets"][1]["text"] = LATENCY
    judge = FakeLLM({"bullets": [], "relevance": {"score": 3, "reason": "ok"}})
    assert T.tailor_lead(rcfg, make_bank(), lead_row(), JD, FakeLLM(out), judge).approved


def test_config_error_aborts_without_rewrites(rcfg):
    writer = FakeLLM(LLMConfigError("model not found", "GEMINI_MODEL", 404))
    with pytest.raises(T.TailorAborted) as ei:
        T.tailor_lead(rcfg, make_bank(), lead_row(), JD, writer, FakeLLM(JUDGE_OK))
    assert len(writer.calls) == 1 and ei.value.error.env_var == "GEMINI_MODEL"


# ---- rendering --------------------------------------------------------------

@pytest.fixture
def typst():
    return pytest.importorskip("typst")


def selection(rcfg, out=None):
    return T.complete(make_bank(), T.normalize(out or good_output()), rcfg)


def test_render_is_one_page_and_passes_the_ats_check(rcfg, typst, tmp_path):
    path = tmp_path / "out" / "acme_2026-12-09.pdf"
    sel, dropped = R.render(make_bank(), selection(rcfg), path=path)
    pages, text = R.pdf_pages_and_text(path.read_bytes())
    assert pages == 1 and dropped == []
    for heading in ("EDUCATION", "EXPERIENCE", "PROJECTS", "TECHNICAL SKILLS", "ACHIEVEMENTS"):
        assert heading in text
    assert R.ats_missing(text, R.document(make_bank(), sel)) == []
    assert "ML Engineer" in text and "Kubernetes" not in text and "Go," not in text


def long_bank(n_roles):
    bank = make_bank()
    filler = ("Designed and maintained data pipelines and evaluation tooling for model training, with code review, "
              "documentation, testing and on-call support across several product teams in the organization")
    bank["experience"] = [
        {"id": f"r{i}", "org": f"Org {i}", "official_title": "Engineer", "approved_titles": ["Engineer"],
         "dates": "2020-2021", "location": "Remote",
         "bullets": [{"id": f"r{i}-b{j}", "text": f"{filler} ({chr(65 + j)})", "tags": [], "numbers": []}
                     for j in range(3)]} for i in range(n_roles)]
    return bank


def test_overflow_drops_the_lowest_ranked_bullets_until_it_fits(rcfg, typst, tmp_path):
    # grow the resume one bullet at a time until it just spills onto a second page
    bank = long_bank(7)
    sel = {"title_choice": {}, "projects": ["inferno", "clausewise"], "skills": ["Python"],
           "bullets": {"inferno": [{"bank_id": "inferno-b1", "text": INFERNO}],
                       "clausewise": [{"bank_id": "clausewise-b1", "text": CLAUSE}]}}
    order = [(e["id"], b) for j in range(3) for e in bank["experience"] for b in e["bullets"][j:j + 1]]
    for sid, b in order:
        sel["bullets"].setdefault(sid, []).append({"bank_id": b["id"], "text": b["text"]})
        pages, _ = R.pdf_pages_and_text(R.compile_pdf(R.document(bank, sel)))
        if pages > 1:
            break
    assert pages == 2
    path = tmp_path / "o.pdf"
    fitted, dropped = R.render(bank, sel, path=path)
    assert 1 <= len(dropped) <= 5 and R.pdf_pages_and_text(path.read_bytes())[0] == 1
    assert all(bid.endswith(("-b1", "-b2")) for _, bid in dropped)         # lowest-ranked go first
    assert all(len(v) >= 1 for v in fitted["bullets"].values())


def test_render_fails_when_it_cannot_fit(rcfg, typst, tmp_path):
    bank = long_bank(12)
    sel = {"title_choice": {}, "projects": ["inferno", "clausewise"], "skills": ["Python"],
           "bullets": {e["id"]: [{"bank_id": b["id"], "text": b["text"]} for b in e["bullets"]]
                       for e in bank["experience"]}}
    with pytest.raises(R.RenderError, match=r"still \d pages after dropping 5"):
        R.render(bank, sel, path=tmp_path / "o.pdf")
    assert not (tmp_path / "o.pdf").exists()


def test_out_path_never_overwrites(tmp_path):
    from datetime import date
    p1 = R.out_path(tmp_path, "Snorkel AI", date(2026, 12, 9))
    assert p1.name == "snorkel-ai_2026-12-09.pdf"
    p1.write_bytes(b"x")
    assert R.out_path(tmp_path, "Snorkel AI", date(2026, 12, 9)).name == "snorkel-ai_2026-12-09_2.pdf"


# ---- CLI tailor + show --------------------------------------------------------

def test_cli_tailor_renders_stores_and_show_explains(rcfg, conn, typst, tmp_path, monkeypatch, capsys):
    B.save(make_bank(), rcfg["resume"]["bank_path"])
    lead = add_verified(conn, context="Acme builds retrieval and LLM inference systems.")
    (tmp_path / "jd.txt").write_text(JD)
    monkeypatch.setattr(cli, "_load_cfg", lambda: rcfg)
    llm = FakeLLM(good_output())
    llm.responses = [good_output(), JUDGE_OK]
    monkeypatch.setattr("coldstart.writer.llm.from_config", lambda cfg, **kw: llm)
    rc = cli.main(["--db", str(tmp_path / "t.db"), "resume", "tailor", str(lead["id"]), "--jd", str(tmp_path / "jd.txt")])
    out = capsys.readouterr().out
    assert rc == 0, out
    assert "attempt 1: APPROVED" in out and "gaps (in the job, not in your bank; never added): Kubernetes" in out
    row = V.latest(conn, lead["id"])
    assert row["status"] == "passed" and row["sha256"] == B.sha256_file(row["path"])
    assert row["bank_sha256"] == B.sha256_file(rcfg["resume"]["bank_path"])
    assert json.loads(row["selection_json"])["title_choice"]["agie"] == "ML Engineer"
    cli.main(["--db", str(tmp_path / "t.db"), "resume", "show", str(lead["id"])])
    shown = capsys.readouterr().out
    assert "AGIE AI: ML Engineer   (official: AI Engineer)" in shown
    assert f"~ {LATENCY}" in shown and f"- {RL}" in shown and "[Clausewise] - project left out" in shown
    assert "  Languages: Python\n    - Go\n" in shown and "  Generative AI: Docker\n" in shown


# ---- attachments ------------------------------------------------------------

def tailored(conn, rcfg, lead_id, tmp_path):
    path = tmp_path / "out" / "companya_2026-12-09.pdf"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"%PDF-1.4 tailored")
    V.store(conn, lead_id, status="passed", path=path, bank_sha256="b", selection={}, critic={}, gaps={})
    return path


def attached(m):
    return [(p.get_filename(), p.get_payload(decode=True)) for p in m.iter_attachments()]


def test_send_new_attaches_the_tailored_resume_and_records_it(rcfg, conn, tmp_path):
    rcfg["resume"]["tailor"] = True
    (lead,) = approve(conn, rcfg, 1)
    path = tailored(conn, rcfg, lead["id"], tmp_path)
    g = NewSender()
    rep = send_new(conn, rcfg, g, tmp_path)
    (m,) = g.new_emails()
    assert attached(m) == [("companya_2026-12-09.pdf", b"%PDF-1.4 tailored")]
    assert rep.sent[0]["attachment"] == path.name
    ev = conn.execute("SELECT detail FROM events WHERE lead_id=? AND type='sent'", (lead["id"],)).fetchone()
    assert json.loads(ev["detail"])["attachment"] == str(path)


def test_tailor_false_attaches_the_base_resume(rcfg, conn, tmp_path):
    (lead,) = approve(conn, rcfg, 1)
    tailored(conn, rcfg, lead["id"], tmp_path)                        # exists, but tailor = false
    g = NewSender()
    send_new(conn, rcfg, g, tmp_path)
    (m,) = g.new_emails()
    assert attached(m) == [("resume.pdf", b"%PDF-1.4 fake")]
    ev = conn.execute("SELECT detail FROM events WHERE lead_id=? AND type='sent'", (lead["id"],)).fetchone()
    assert json.loads(ev["detail"])["attachment"] == rcfg["sender"]["resume_path"]


def test_tampered_or_missing_tailored_file_falls_back_to_base(rcfg, conn, tmp_path):
    rcfg["resume"]["tailor"] = True
    (lead,) = approve(conn, rcfg, 1)
    path = tailored(conn, rcfg, lead["id"], tmp_path)
    path.write_bytes(b"%PDF-1.4 edited by hand")
    assert V.for_new_email(conn, rcfg, lead["id"]).name == "resume.pdf"
    path.unlink()
    assert V.for_new_email(conn, rcfg, lead["id"]).name == "resume.pdf"


def set_sent_attachment(conn, lid, path):
    with conn:
        conn.execute("UPDATE events SET detail=? WHERE lead_id=? AND type='sent'",
                     (json.dumps({"attachment": str(path)}), lid))


def test_followup_attaches_the_same_file_as_the_first_email(rcfg, conn, tmp_path):
    from test_followup import NOW as FU_NOW
    lid = cold(conn, "CompanyA", "jo@companya.dev", name="Jo Doe", thread="t1")
    path = tmp_path / "out" / "companya_2026-11-25.pdf"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"%PDF-1.4 the one that was sent")
    set_sent_attachment(conn, lid, path)
    g = FakeSender({"t1": sent_thread("t1")})
    rep = make_run(conn, rcfg, g, tmp_path, now=FU_NOW).run()
    ((m, thread_id),) = g.followups()
    assert attached(m) == [("companya_2026-11-25.pdf", b"%PDF-1.4 the one that was sent")]
    ev = conn.execute("SELECT detail FROM events WHERE lead_id=? AND type='followup_sent'", (lid,)).fetchone()
    assert json.loads(ev["detail"])["attachment"] == str(path) and len(rep.sent) == 1


def test_followup_without_a_recorded_attachment_uses_the_base_resume(rcfg, conn, tmp_path):
    from test_followup import NOW as FU_NOW
    cold(conn, "CompanyA", "jo@companya.dev", name="Jo Doe", thread="t1")
    g = FakeSender({"t1": sent_thread("t1")})
    make_run(conn, rcfg, g, tmp_path, now=FU_NOW).run()
    ((m, _),) = g.followups()
    assert [f for f, _ in attached(m)] == ["resume.pdf"]


def test_followup_skips_when_the_first_emails_file_is_gone(rcfg, conn, tmp_path):
    from test_followup import NOW as FU_NOW
    lid = cold(conn, "CompanyA", "jo@companya.dev", name="Jo Doe", thread="t1")
    set_sent_attachment(conn, lid, tmp_path / "gone.pdf")
    g = FakeSender({"t1": sent_thread("t1")})
    rep = make_run(conn, rcfg, g, tmp_path, now=FU_NOW).run()
    assert g.followups() == [] and "gone.pdf is missing" in rep.skipped[-1].reason


def test_v5_db_migrates_to_resume_versions(tmp_path):
    from coldstart.store import db
    c = db.init_db(db.connect(str(tmp_path / "m.db")))
    c.execute("DROP TABLE resume_versions")
    c.execute("DROP TABLE resume_base_checks")
    c.execute("PRAGMA user_version = 5")
    c.commit()
    db.init_db(c)
    assert db.schema_version(c) == db.LATEST == 12
    assert c.execute("SELECT count(*) FROM resume_versions").fetchone()[0] == 0
    assert "gdoc_id" in {r[1] for r in c.execute("PRAGMA table_info(resume_versions)")}
    assert c.execute("SELECT count(*) FROM resume_base_checks").fetchone()[0] == 0


# ---- suggestions --------------------------------------------------------------

def test_suggest_keeps_only_quoted_new_entries():
    sources = [("https://github.com/samlee/ocr", "zage_ocr: OCR pipeline for scanned PDFs. Cut parsing errors by 35%."),
               ("linkedin-export:Skills.csv#1", "Name: Terraform")]
    out = {"bullets": [
        {"target_id": "agie", "text": "Built an OCR pipeline for scanned PDFs, cutting parsing errors by 35%",
         "source_url": "https://github.com/samlee/ocr", "quote": "OCR pipeline for scanned PDFs. Cut parsing errors by 35%."},
        {"target_id": "agie", "text": "Cut parsing errors by 50%", "source_url": "https://github.com/samlee/ocr",
         "quote": "Cut parsing errors by 35%."},                                         # number not in quote
        {"target_id": "agie", "text": RETRIEVAL, "source_url": "https://github.com/samlee/ocr",
         "quote": "OCR pipeline"},                                                       # already in the bank
        {"target_id": "agie", "text": "Led a team of 20", "source_url": "https://example.com", "quote": "Led"}],
        "projects": [], "skills": [
            {"name": "Terraform", "category": "Tools", "source_url": "linkedin-export:Skills.csv#1", "quote": "Terraform"},
            {"name": "Rust", "category": "Languages", "source_url": "linkedin-export:Skills.csv#1", "quote": "Rust"}]}
    keep, dropped = G.suggest(make_bank(), sources, FakeLLM(out))
    assert [b["text"][:12] for b in keep["bullets"]] == ["Built an OCR"]
    assert [s["name"] for s in keep["skills"]] == ["Terraform"] and len(dropped) == 4


def test_linkedin_export_and_site_text(tmp_path):
    (tmp_path / "Skills.csv").write_text("Name\nPython\nTerraform\n")
    assert G.linkedin_sources(tmp_path) == [("linkedin-export:Skills.csv#1", "Name: Python"),
                                            ("linkedin-export:Skills.csv#2", "Name: Terraform")]
    pages = {"https://me.dev": '<html><script>x</script><p>Hi, I build <b>Inferno</b>.</p><a href="/about">a</a></html>',
             "https://me.dev/about": "<p>About me</p>"}
    src = G.site_sources("https://me.dev", fetch=lambda u, h=None: pages[u])
    assert src == [("https://me.dev", "Hi, I build Inferno . a"), ("https://me.dev/about", "About me")]
