"""Bank v2: merging other resumes with provenance, conflicts and per-item review. FakeLLM, Typst PDFs."""
import pytest

pytest.importorskip("yaml")
pytest.importorskip("pypdf")

from coldstart import cli
from coldstart.resume import bank as B
from coldstart.resume import merge as MG
from coldstart.resume import tailor as T
from coldstart.writer.llm import FakeLLM
from test_resume import INFERNO, LATENCY, RETRIEVAL, make_bank, rcfg  # noqa: F401 (fixture)
from test_writer import cfg  # noqa: F401 (fixture)

LATENCY_25 = LATENCY.replace("23%", "25%")                      # same achievement, different number
LATENCY_REWORDED = LATENCY.replace("Reduced", "Cut")             # >= 0.9: the same bullet
DAWN = "Built ETL pipelines in Python processing 2 million rows per day for retail analytics"
NEW_AGIE = "Designed prompt evaluation suites for 3 enterprise chatbot deployments"

OTHER_TYP = """#set page(paper: "us-letter")
= Sam Lee
sam@example.com

== Experience
AGIE AI, Mumbai, India \\\\ ML Engineer, January 2024-November 2024
- %s
- %s
- %s

Dawn Digitech, Mumbai, India \\\\ Data Engineering Intern, May 2022-July 2022
- %s

== Projects
Inferno
- %s

== Skills
Databases: PostgreSQL, Redis \\\\
Languages: Python
"""


def other_pdf(tmp_path, bullets=(LATENCY_25, LATENCY_REWORDED, NEW_AGIE), name="MLE Resume.pdf"):
    typst = pytest.importorskip("typst")
    (tmp_path / "o.typ").write_text(OTHER_TYP.replace("@", "\\@") % (*bullets, DAWN, INFERNO))
    p = tmp_path / name
    p.write_bytes(typst.compile(str(tmp_path / "o.typ")))
    return p


def other_raw(bullets=(LATENCY_25, LATENCY_REWORDED, NEW_AGIE)):
    return {"header": {"name": "Sam Lee", "email": "sam@example.com", "phone": "", "location": "", "links": []},
            "education": [],
            "experience": [
                {"org": "AGIE AI", "official_title": "ML Engineer", "dates": "January 2024-November 2024",
                 "location": "Mumbai, India", "bullets": [{"text": b, "tags": []} for b in bullets]},
                {"org": "Dawn Digitech", "official_title": "Data Engineering Intern", "dates": "May 2022-July 2022",
                 "location": "Mumbai, India", "bullets": [{"text": DAWN, "tags": ["etl"]}]}],
            "projects": [{"name": "Inferno", "link": "", "tags": [], "bullets": [{"text": INFERNO, "tags": []}]}],
            "skills": [{"name": "PostgreSQL", "category": "Databases"}, {"name": "Redis", "category": "Databases"},
                       {"name": "Python", "category": "Languages"}],
            "achievements": []}


def merged(tmp_path, bank=None, conflicts=None):
    bank = bank or make_bank()
    return MG.merge_pdfs(bank, conflicts or [], [other_pdf(tmp_path)], FakeLLM(other_raw()),
                         main_source="main.pdf", out=lambda *_: None)


def test_duplicates_collapse_and_new_items_are_unreviewed(tmp_path):
    m = merged(tmp_path)
    bank = m.bank
    agie = next(e for e in bank["experience"] if e["id"] == "agie")
    orig = next(b for b in agie["bullets"] if b["id"] == "agie-b1")
    assert orig["source"] == "main.pdf" and orig["also_in"] == ["MLE Resume.pdf"]   # the reworded copy collapsed
    assert orig["conflict"] == "conflict-1"                                          # the 25% copy conflicts
    new = [b for b in agie["bullets"] if b.get("source") == "MLE Resume.pdf"]
    assert [B.plain(b["text"]) for b in new if not b.get("conflict")] == [NEW_AGIE]
    assert all(b["reviewed"] is False for b in new)
    inferno = next(p for p in bank["projects"] if p["id"] == "inferno")
    assert len(inferno["bullets"]) == 1 and inferno["bullets"][0]["also_in"] == ["MLE Resume.pdf"]
    dawn = next(e for e in bank["experience"] if e["org"] == "Dawn Digitech")
    assert dawn["reviewed"] is False and dawn["approved_titles"] == ["Data Engineering Intern"]
    assert "titles_seen" not in agie                         # ML Engineer was already approved for agie
    bank2 = make_bank()
    next(e for e in bank2["experience"] if e["id"] == "agie")["approved_titles"] = ["AI Engineer"]
    agie2 = next(e for e in merged(tmp_path, bank2).bank["experience"] if e["id"] == "agie")
    assert agie2["titles_seen"] == [{"title": "ML Engineer", "source": "MLE Resume.pdf"}]
    assert agie2["approved_titles"] == ["AI Engineer"]       # seen, never auto-approved
    sk = {s["name"]: s for s in bank["skills"]}
    assert sk["Redis"]["level"] == "unreviewed" and sk["Python"]["level"] == "expert"   # edits kept
    assert {c["label"] for c in bank["skill_categories"]} >= {"Languages", "Machine Learning", "Generative AI",
                                                              "Databases"}
    assert B.check(bank) == []
    # idempotent
    again = MG.merge_pdfs(bank, m.conflicts, [other_pdf(tmp_path)], FakeLLM(other_raw()), main_source="main.pdf",
                          out=lambda *_: None)
    assert again.bank == bank and again.conflicts == m.conflicts


def test_numeric_conflict_goes_to_conflicts_yaml_and_neither_is_used(tmp_path):
    m = merged(tmp_path)
    assert len(m.conflicts) == 1
    c = m.conflicts[0]
    assert c["chosen"] is None and c["section"] == "agie"
    assert {i["source"] for i in c["items"]} == {"main.pdf", "MLE Resume.pdf"}
    assert sorted(i["numbers"][0] for i in c["items"]) == ["23", "25"]
    MG.save_conflicts(tmp_path / "conflicts.yaml", m.conflicts)
    assert MG.load_conflicts(tmp_path / "conflicts.yaml") == m.conflicts
    elig = B.eligible(m.bank, m.conflicts)
    texts = [B.plain(b["text"]) for _, b in B.bullet_index(elig).values()]
    assert LATENCY not in texts and LATENCY_25 not in texts and RETRIEVAL in texts
    # Aryan picks one -> only that one is used
    c["chosen"] = next(i["id"] for i in c["items"] if i["source"] == "main.pdf")
    texts = [B.plain(b["text"]) for _, b in B.bullet_index(B.eligible(m.bank, m.conflicts)).values()]
    assert LATENCY in texts and LATENCY_25 not in texts


def test_unreviewed_role_and_skills_are_excluded_until_approved(tmp_path):
    m = merged(tmp_path)
    elig = B.eligible(m.bank, m.conflicts)
    assert "Dawn Digitech" not in [e["org"] for e in elig["experience"]]
    assert "Redis" not in [s["name"] for s in elig["skills"]]
    assert NEW_AGIE not in [B.plain(b["text"]) for _, b in B.bullet_index(elig).values()]
    dawn = next(e for e in m.bank["experience"] if e["org"] == "Dawn Digitech")
    kinds = {k for k, *_ in B.pending(m.bank, m.conflicts)}
    assert kinds == {"role", "bullet", "skill", "conflict"}       # ML Engineer is already approved for agie
    B.approve(m.bank, [dawn["id"], dawn["bullets"][0]["id"], "Redis"])
    elig = B.eligible(m.bank, m.conflicts)
    assert "Dawn Digitech" in [e["org"] for e in elig["experience"]]
    assert next(s for s in elig["skills"] if s["name"] == "Redis")["level"] == "proficient"


def test_tailoring_runs_on_the_eligible_bank_only(rcfg, tmp_path):
    m = merged(tmp_path)
    elig = B.eligible(m.bank, m.conflicts)
    _, user = T.tailor_prompt(rcfg, elig, {"company": "Acme", "title": None}, "Python retrieval")
    assert "Dawn Digitech" not in user and "25%" not in user and "agie-b1" not in user


def test_cli_merge_and_review(rcfg, tmp_path, monkeypatch, capsys):
    B.save(make_bank(), rcfg["resume"]["bank_path"])
    rcfg["resume"]["conflicts_path"] = str(tmp_path / "conflicts.yaml")
    pdf = other_pdf(tmp_path)
    monkeypatch.setattr(cli, "_load_cfg", lambda: rcfg)
    monkeypatch.setattr("coldstart.writer.llm.from_config", lambda cfg: FakeLLM(other_raw()))
    assert cli.main(["--db", str(tmp_path / "t.db"), "resume", "merge", str(pdf)]) == 0
    out = capsys.readouterr().out
    assert "added roles: 1" in out and "conflicts: 1" in out
    assert (tmp_path / "conflicts.yaml").exists() and (tmp_path / "bank.pre-merge.yaml").exists()
    assert cli.main(["--db", str(tmp_path / "t.db"), "resume", "review"]) == 0
    out = capsys.readouterr().out
    assert "New roles (1):" in out and "Dawn Digitech" in out and "Conflicts" in out and "Redis" in out
    assert cli.main(["--db", str(tmp_path / "t.db"), "resume", "review", "--approve", "Redis"]) == 0
    assert next(s for s in B.load(rcfg["resume"]["bank_path"])["skills"] if s["name"] == "Redis")["level"] == "proficient"
