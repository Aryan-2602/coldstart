"""The skills section, tailored per company from evidence only: skills may be added, removed,
reordered or renamed, never invented.

Candidates (`candidates`):
  - bank.skills with level != familiar                                  (source: bank)
  - skills EVIDENCED in bank bullets: tool / library / platform / method names that appear VERBATIM in
    at least one cited bullet (Pinecone, MLflow, QLoRA, CUDA, PPO, ...)   (source: evidence)
    Built by an LLM pass at `coldstart resume check` time, verified by code, and cached in
    resume/skills_evidence.yaml so Aryan can see (and prune) it.
  - never: a bank skill at level familiar (even if a bullet names it), or anything only in the JD /
    company_context (those are gaps).

The tailor LLM returns, per ORIGINAL category label, [{name, source, renamed_from?}]. `resolve` checks
it against the candidates:
  - every name is a candidate, or a rename of one (renamed_from)
  - a rename only fixes spelling / casing / standard naming of the same skill: it shares a word with
    the original, or is its acronym, or differs only in punctuation/case; any tool it adds in
    parentheses must itself be a candidate ("LLM Fine-Tuning" -> "Fine-tuning (QLoRA, PEFT)"); the
    judge must also score it 5 ("Reinforcement Learning" -> "Robotics" fails)
  - each original category keeps >= 1 skill; within a category, skills the job names come first
    (enforced by code: a stable reorder, never a rejection)
Removing a skill is always fine.
"""
import copy
import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from ..style.lint import Violation
from . import bank as B
from .textmatch import alnum, has_term, tokens, verbatim

EVIDENCE_HEADER = """# Skills evidenced by your bullets (written by `coldstart resume check`; safe to edit or prune).
# Each skill's name appears verbatim in every bullet listed under it. Tailoring may ADD a skill from
# here to the skills section (status: candidate). Skills already in bank.yaml are listed for their
# evidence; a bank skill at level familiar is never added, even if a bullet names it.
# Re-run `coldstart resume check --force` after editing bank.yaml bullets.
"""

EVIDENCE_SCHEMA = {
    "type": "object",
    "properties": {
        "skills": {"type": "array", "items": {"type": "object", "properties": {
            "name": {"type": "string"}, "category": {"type": "string"},
            "bullet_ids": {"type": "array", "items": {"type": "string"}}},
            "required": ["name", "category", "bullet_ids"]}},
    },
    "required": ["skills"],
}

EVIDENCE_SYSTEM = """You list the technical skills Aryan's resume bullets NAME. You never infer.
- A skill is a tool, library, framework, platform, cloud service, model technique or method that is
  NAMED in a bullet: e.g. Pinecone, Cohere, MLflow, SHAP, QLoRA, Dialogflow, Vertex AI, CUDA, PPO, SAC,
  OCR, RAG, FastAPI, AWS. Not soft skills, not results, not generic words ("pipelines", "models",
  "accuracy", "latency"), not company or product names Aryan worked for, not model checkpoints.
- name: copied EXACTLY as written in the bullet (same spelling and case). If the bullet writes
  "Vertex AI", the name is "Vertex AI"; if it writes "(PPO, SAC" list PPO and SAC separately.
  Use the skill's own name without a vendor or wrapper word when that shorter name is in the text too:
  "NVIDIA CUDA" -> "CUDA", "HuggingFace Transformers" -> "Transformers".
- bullet_ids: every bullet id whose text contains that exact name.
- category: exactly one of the CATEGORIES given (no other label), the one that fits best: tools,
  platforms and cloud services go wherever the original skills list puts similar ones.
List every such skill, including ones already in the skills list."""

LINE_SLACK = 1.15      # a line clearly longer than this x the original's characters can't fit: the LLM re-chooses
RENAME_STOP = {"and", "of", "the", "for", "with", "in", "on", "a", "to"}


def _canon(s):
    a = alnum(s)
    return a[:-1] if len(a) > 3 and a.endswith("s") else a


def same_skill(a, b):
    """Same skill name up to case, punctuation, spacing and a plural s ("Vector Databases")."""
    return bool(alnum(a)) and _canon(a) == _canon(b)


MAX_LINES = 3
LANG_DB_LABEL = "Languages & Databases"           # used when Languages alone fills < 60% of its line
DEPLOY_RE = re.compile(r"deploy|production|infrastructure|\bcloud\b|\bscal|platform|mlops|operationali[sz]|"
                       r"\bops\b|reliab|kubernetes|serving", re.I)


def deployment_focused(job_text):
    return bool(DEPLOY_RE.search(job_text or ""))


def infra_line_violation(section, cands, job_text, label_cfg=None, labels=()):
    """A deployment-focused job must have a skills line that holds cloud/infra skills (when Aryan has any).
    The feedback names the label to use, the line to replace and the skills to put on it."""
    infra = [c.name for c in cands if c.type == "data_infra"]
    if not deployment_focused(job_text) or not infra:
        return None
    if any("data_infra" in label_types(l, label_cfg) for l in section):
        return None
    ok = [l for l in labels if "data_infra" in label_types(l, label_cfg)]
    label = sorted(ok, key=lambda l: 0 if "cloud" in l.lower() else 1)[0] if ok else "a data_infra label"
    lines = list(section)
    if len(lines) >= MAX_LINES:
        weakest = min(lines[1:] or lines, key=lambda l: (sum(jd_match(e, job_text) for e in section[l]),
                                                         len(section[l])))
        keep = [l for l in lines if l != weakest] + [label]
        how = f"use exactly these {MAX_LINES} labels: {', '.join(keep)} (replace {weakest!r})"
    else:
        how = f"add a {label!r} line"
    return Violation("missing_infra_line", f"this job is about deploying production systems: {how}, with "
                     f"cloud/infra skills from: {', '.join(infra[:12])}")


def categories(bank):
    """The original (main) resume's category labels, in order."""
    main = bank.get("main_source")
    return list(dict.fromkeys(s.get("category") for s in bank.get("skills") or []
                              if s.get("category") and (not main or s.get("source") in (None, main))))


def allowed_labels(bank, extra=()):
    """Labels a tailored skills line may use: the main resume's, every label any of Aryan's resumes
    uses (bank.skill_categories, from `resume merge`), and labels he pre-approves in config."""
    out = categories(bank) + [c["label"] for c in bank.get("skill_categories") or [] if c.get("label")]
    out += [x for x in extra or [] if x]
    out.append(LANG_DB_LABEL)
    return list(dict.fromkeys(out))


def familiar(bank):
    return [s["name"] for s in bank.get("skills") or [] if s.get("level") == "familiar"]


def is_familiar(bank, name):
    return any(same_skill(name, f) for f in familiar(bank))


@dataclass
class Candidate:
    name: str
    category: str
    source: str                                       # bank | evidence
    bullets: list = field(default_factory=list)       # evidence bullet ids
    type: str = ""                                    # language | framework | ml_method | data_infra | tool
    llm: bool = False                                 # a framework/library built for LLMs
    level: str = ""


def bullet_texts(bank):
    """bullet id -> plain text (role and project bullets)."""
    return {bid: B.plain(b["text"]) for bid, (_, b) in B.bullet_index(bank).items()}


def claim_text(markup):
    """A bullet's plain text without its link labels: "(GitHub)" after a bullet is a link, not a skill."""
    plain, _, links = B.parse_markup(markup)
    for s, e, _ in sorted(links, reverse=True):
        plain = plain[:s] + " " + plain[e:]
    return plain


def claim_texts(bank):
    return {bid: claim_text(b["text"]) for bid, (_, b) in B.bullet_index(bank).items()}


def _forms(name):
    """"Google Cloud Platform (GCP)" -> [the whole name, "Google Cloud Platform", "GCP"]."""
    m = re.fullmatch(r"\s*(.+?)\s*\(([^()]+)\)\s*", name or "")
    return [name] + ([m.group(1), m.group(2)] if m else [])


def bank_skill_for(bank, name):
    return next((s for s in bank.get("skills") or [] for f in _forms(name) if same_skill(s["name"], f)), None)


# ---- evidence ---------------------------------------------------------------------------

def validate_evidence(bank, entries):
    """Keep only entries whose name is verbatim in each kept bullet. Returns (kept, rejected) with
    kept = [{name, category, bullets, status}], rejected = [(name, reason)]."""
    texts, cats = claim_texts(bank), allowed_labels(bank)
    kept, rejected = [], []
    for e in entries:
        name = " ".join(str(e.get("name") or "").split())
        ids = [str(i) for i in (e.get("bullets") or e.get("bullet_ids") or [])]
        if not name:
            continue
        good = [i for i in dict.fromkeys(ids) if i in texts and verbatim(texts[i], name)]
        if not good:
            good = [i for i, t in texts.items() if verbatim(t, name)] if not ids else []
        if not good:
            rejected.append((name, "not verbatim in any cited bullet"))
            continue
        cat = e.get("category")
        if cat not in cats:
            cat = next((c for c in cats if alnum(c) == alnum(str(cat or ""))), None)
        if cat is None:
            rejected.append((name, f"category {e.get('category')!r} is not one of {cats}"))
            continue
        dup = next((k for k in kept if same_skill(k["name"], name)), None)
        if dup:
            dup["bullets"] += [i for i in good if i not in dup["bullets"]]
            continue
        bank_hit = bank_skill_for(bank, name)
        status = ("excluded: familiar" if bank_hit and bank_hit.get("level") == "familiar"
                  else "in bank" if bank_hit else "candidate")
        kept.append({"name": name, "category": bank_hit.get("category", cat) if bank_hit else cat,
                     "bullets": good, "status": status})
    return kept, rejected


def build_evidence(bank, llm):
    """LLM pass -> validated entries (kept, rejected)."""
    texts = bullet_texts(bank)
    user = ("CATEGORIES: " + " | ".join(allowed_labels(bank))
            + "\nSKILLS LIST (already on the resume, by category):\n"
            + "\n".join(f"  {c}: {', '.join(ns)}" for c, ns in original_lines(bank).items())
            + "\n\nBULLETS:\n" + "\n".join(f"[{i}] {t}" for i, t in texts.items()))
    schema = copy.deepcopy(EVIDENCE_SCHEMA)
    schema["properties"]["skills"]["items"]["properties"]["category"]["enum"] = allowed_labels(bank)
    out = llm.complete_json(EVIDENCE_SYSTEM, user, schema)
    return validate_evidence(bank, out.get("skills") or [])


def save_evidence(path, entries, bank_sha256):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {"bank_sha256": bank_sha256, "generated_at": datetime.now().isoformat(timespec="seconds"),
            "skills": [{"name": e["name"], "category": e["category"], "status": e["status"],
                        "bullets": e["bullets"]} for e in entries]}
    path.write_text(EVIDENCE_HEADER + B._yaml().safe_dump(data, sort_keys=False, allow_unicode=True, width=1000))


def load_evidence(path, bank, bank_sha256=None):
    """(entries, notes). Missing file -> ([], [note]). Entries are re-validated against the current
    bank, so a stale or hand-edited file can never add a skill a bullet doesn't name."""
    path = Path(path)
    if not path.exists():
        return [], [f"no {path}: run `coldstart resume check` to find skills your bullets name "
                    "(until then the skills section can only reorder/remove/rename bank skills)"]
    try:
        data = B._yaml().safe_load(path.read_text()) or {}
    except Exception as e:
        return [], [f"{path}: {e}; ignoring it"]
    notes = []
    if bank_sha256 and data.get("bank_sha256") != bank_sha256:
        notes.append(f"{path} was built from an older bank.yaml; re-run `coldstart resume check --force`")
    kept, rejected = validate_evidence(bank, data.get("skills") or [])
    notes += [f"{path}: ignoring {n!r}: {why}" for n, why in rejected]
    return kept, notes


def is_stale(path, bank_sha256):
    path = Path(path)
    if not path.exists():
        return True
    try:
        return (B._yaml().safe_load(path.read_text()) or {}).get("bank_sha256") != bank_sha256
    except Exception:
        return True


# ---- candidates ---------------------------------------------------------------------------

def candidates(bank, evidence=()):
    """Bank skills (not familiar) then evidenced skills (not in the bank at all)."""
    out = [Candidate(s["name"], s.get("category"), "bank", level=s.get("level", "")) for s in bank.get("skills") or []
           if s.get("level") != "familiar"]
    for e in evidence:
        b = bank_skill_for(bank, e["name"])
        if b is not None and b.get("level") == "familiar":
            continue
        hit = next((c for c in out if any(same_skill(c.name, f) for f in _forms(e["name"]))), None)
        if hit:
            hit.bullets += [i for i in e["bullets"] if i not in hit.bullets]
        elif b is None:
            out.append(Candidate(e["name"], e["category"], "evidence", list(e["bullets"])))
    for c in out:
        c.type, c.llm = skill_type(bank, c.name)
    return out


def find(cands, name):
    return next((c for c in cands if same_skill(c.name, name or "")), None)


def candidates_block(bank, cands, labels=None, label_cfg=None):
    """The tailor prompt's view: every candidate grouped by type (with the bullets that evidence it).
    Lines, labels and widths are code's decision (resolve), so the prompt doesn't show them."""
    lines = []
    lines.append("CANDIDATES by type:")
    for t in TYPES:
        cs = [c for c in cands if c.type == t]
        if not cs:
            continue
        lines.append(f"  {t}:")
        for c in cs:
            ev = f"  evidence: {', '.join(c.bullets)}" if c.bullets else ""
            lines.append(f"    - {c.name}  [source: {c.source}{'; for LLMs' if c.llm else ''}]{ev}")
    return "\n".join(lines)


def line_text(cat, names):
    return f"{cat}: " + ", ".join(names)


def line_budgets(bank):
    """category -> characters a line may have: the original's longest skills line (label included)
    fits on one line, and every line has the same width."""
    lens = {c: len(line_text(c, ns)) for c, ns in original_lines(bank).items()}
    return {c: max(lens.values()) for c in lens}


def original_lines(bank):
    """category -> names as on the original resume (familiar ones included: they are on it)."""
    out = {c: [] for c in categories(bank)}
    for s in bank.get("skills") or []:
        if s.get("category") in out:
            out[s["category"]].append(s["name"])
    return out


# ---- the tailored section -------------------------------------------------------------------

def _rename_ok(old, new):
    """A rename keeps the skill recognisably the same: same name up to case/punctuation, a shared
    word, or the acronym of the original."""
    if same_skill(old, new):
        return True
    ow = {w for w in tokens(old) if w not in RENAME_STOP}
    nw = {w for w in tokens(new) if w not in RENAME_STOP}
    if ow & nw:
        return True
    initials = "".join(w[0] for w in tokens(old) if w not in RENAME_STOP)
    return len(initials) > 1 and alnum(new) == initials


def _added_tools(old, new, vocab):
    from .tailor import new_terms
    return [t for t in new_terms(old, new, vocab) if alnum(t)]


def label_for(base, cats, label_cfg=None, used=()):
    """The line a skill goes on, decided by code: its bank category when that label is allowed and takes
    its type, else a line already in use that takes it, else the first allowed label that does."""
    def ok(l):
        return l in cats and (not base.type or label_accepts(l, base.type, base.llm, label_cfg, name=base.name))
    for l in [base.category, *used, *cats]:
        if l and ok(l):
            return l
    return None


def _line_rank(section, job_text, cats):
    return sorted(section, key=lambda l: (-sum(jd_match(e, job_text) for e in section[l]), -len(section[l]),
                                          cats.index(l) if l in cats else 99))


def resolve(bank, cands, items, *, job_text="", missing=(), vocab=(), labels=None, label_cfg=None, notes=None):
    """Check the LLM's skill picks [{name, source?, renamed_from?}] against the candidates and build the
    section {label: [{name, source, renamed_from?, evidence?}]}.

    The LLM only chooses WHICH skills (and spelling renames); layout is code's: each skill's label
    (label_for), at most MAX_LINES lines (the lines with the most job-matching skills win; skills of a
    dropped line move to a kept line that takes them), a cloud/infra line for deployment-focused jobs
    (filled from the infra candidates), and every line trimmed to the original's width. Violations are
    only about content (non-candidates, familiar skills, renames, duplicates); `notes` gets what code
    moved or dropped."""
    notes = notes if notes is not None else []
    out = []
    cats = list(labels) if labels else categories(bank)
    section = {}
    used = set()
    for it in items:
        name = " ".join(str(it.get("name") or "").split())
        rf = " ".join(str(it.get("renamed_from") or "").split()) or None
        if not name:
            continue
        base = find(cands, rf) if rf else find(cands, name)
        if base is None:
            what = rf or name
            if is_familiar(bank, what):
                out.append(Violation("familiar_skill", f"{what!r} is only 'familiar'; it is never listed"))
            elif rf:
                out.append(Violation("rename_of_non_candidate", f"{rf!r} -> {name!r}: {rf!r} is not a candidate skill"))
            else:
                gap = any(same_skill(name, m) or has_term(name, m) for m in missing)
                out.append(Violation("skill_not_evidenced", f"{name!r} is not a bank skill and no bullet names it"
                                     + (" (it's a gap: report it, never add it)" if gap else "")))
            continue
        renamed = name != base.name
        if renamed:
            if is_familiar(bank, name):
                out.append(Violation("familiar_skill", f"{base.name!r} -> {name!r}: {name!r} is only 'familiar'"))
                continue
            if not _rename_ok(base.name, name):
                out.append(Violation("rename_changes_skill", f"{base.name!r} -> {name!r}: a rename may only fix "
                                     "spelling, casing or standard naming of the same skill"))
                continue
            extra = [t for t in _added_tools(base.name, name, vocab) if find(cands, t) is None]
            if extra:
                out.append(Violation("rename_adds_skill", f"{base.name!r} -> {name!r} adds {extra}, "
                                     "which no bullet or bank skill supports"))
                continue
        if base.name in used:
            out.append(Violation("duplicate_skill", f"{base.name!r} is listed twice"))
            continue
        cat = label_for(base, cats, label_cfg, used=list(section))
        if cat is None:
            notes.append(f"{name}: no allowed label takes a {base.type} skill; left out")
            continue
        used.add(base.name)
        entry = {"name": name, "source": base.source, "_base": base}
        if renamed:
            entry["renamed_from"] = base.name
        if base.source == "evidence":
            entry["evidence"] = list(base.bullets)
        section.setdefault(cat, []).append(entry)

    infra_cands = [c for c in cands if c.type == "data_infra" and not is_database(c.name)]
    has_infra = any("data_infra" in label_types(l, label_cfg) and label_types(l, label_cfg)["data_infra"] != "db"
                    for l in section)
    want_infra = deployment_focused(job_text) and infra_cands and not has_infra
    infra_ok = [l for l in cats if label_types(l, label_cfg).get("data_infra") is False]
    infra_label = sorted(infra_ok, key=lambda l: (0 if "cloud" in l.lower() else 1, len(label_types(l, label_cfg))))[0] \
        if want_infra and infra_ok else None
    room = MAX_LINES - (1 if infra_label else 0)
    if len(section) > room:
        keep = _line_rank(section, job_text, cats)[:room]
        kept = {l: section[l] for l in section if l in keep}
        for l in [l for l in section if l not in keep]:
            for e in section[l]:
                b = e["_base"]
                home = next((k for k in kept if not b.type or label_accepts(k, b.type, b.llm, label_cfg, name=b.name)), None)
                if home:
                    kept[home].append(e)
                    notes.append(f"{e['name']}: moved from {l!r} to {home!r} (at most {MAX_LINES} lines)")
                else:
                    notes.append(f"{e['name']}: left out with the {l!r} line (at most {MAX_LINES} lines)")
        section = kept
    if infra_label:
        taken = {e["_base"].name for v in section.values() for e in v}
        section[infra_label] = [{"name": c.name, "source": c.source, "_base": c,
                                 **({"evidence": list(c.bullets)} if c.source == "evidence" else {})}
                                for c in infra_cands if c.name not in taken]
        notes.append(f"{infra_label}: added for a deployment-focused job")
    budget = max(line_budgets(bank).values(), default=120)
    ordered = {}
    for c in [l for l in cats if l in section] + [l for l in section if l not in cats]:
        es = order_by_job(section[c], job_text)
        while len(es) > 1 and len(line_text(c, [e["name"] for e in es])) > LINE_SLACK * budget:
            notes.append(f"{es[-1]['name']}: left out so the {c!r} line fits on one line")
            es = es[:-1]
        if es:
            ordered[c] = [{k: v for k, v in e.items() if k != "_base"} for e in es]
    return out, ordered


def jd_match(entry, job_text):
    return any(has_term(job_text, n) for n in (entry["name"], entry.get("renamed_from")) if n)


def order_by_job(entries, job_text):
    """Stable: skills the job names first, the rest after, each group in the LLM's order."""
    return [e for e in entries if jd_match(e, job_text)] + [e for e in entries if not jd_match(e, job_text)]


def renames(section):
    return [(e["renamed_from"], e["name"]) for es in section.values() for e in es if e.get("renamed_from")]


def lines(bank, skills):
    """{category: [display names]} from a tailored section (dict), or a legacy flat list of bank names."""
    if isinstance(skills, dict):
        return {c: [e["name"] if isinstance(e, dict) else str(e) for e in es] for c, es in skills.items()}
    cats = {s["name"].lower(): s.get("category") or "Skills" for s in bank.get("skills") or []}
    out = {}
    for x in skills or []:
        name = x["name"] if isinstance(x, dict) else str(x)
        cat = (x.get("category") if isinstance(x, dict) else None) or cats.get(name.lower(), "Skills")
        out.setdefault(cat, []).append(name)
    return out


def names(bank, skills):
    return [n for ns in lines(bank, skills).values() for n in ns]


def diff(bank, section, evidence=()):
    """Per category vs. the original line: kept, added [(name, bullet ids)], removed, renamed [(from, to)]."""
    orig = original_lines(bank)
    sec = section if isinstance(section, dict) else {c: [{"name": n} for n in ns]
                                                     for c, ns in lines(bank, section).items()}
    out = {}
    for cat in list(dict.fromkeys(list(orig) + list(sec))):
        es = sec.get(cat, [])
        bases = [e.get("renamed_from") or e["name"] for e in es]
        out[cat] = {
            "line": [e["name"] for e in es],
            "added": [(e["name"], e.get("evidence") or []) for e in es
                      if e.get("source") == "evidence" or not any(same_skill(b, o) for o in orig.get(cat, [])
                                                                    for b in [e.get("renamed_from") or e["name"]])],
            "removed": [o for o in orig.get(cat, []) if not any(same_skill(o, b) for b in bases)],
            "renamed": [(e["renamed_from"], e["name"]) for e in es if e.get("renamed_from")],
        }
    return out


# ---- skill types: which label may hold which skill ----------------------------------------------

TYPES = ("language", "framework", "ml_method", "data_infra", "tool")
# name (alnum) -> (type, built for LLMs?, certain?)
_T = {}
_NAMES = {}                                       # alnum -> display name


def _reg(type_, names, llm=False, certain=True):
    for n in names:
        _T[alnum(n)] = (type_, llm, certain)
        _NAMES.setdefault(alnum(n), n)


_reg("language", ["Python", "Java", "C++", "C", "C#", "TypeScript", "JavaScript", "JavaScript/TypeScript", "Rust",
                  "Go", "Golang", "Scala", "Kotlin", "Swift", "R", "SQL", "Bash", "MATLAB", "Julia"])
_reg("language", ["GraphQL"], certain=False)
_reg("framework", ["React", "Next.js", "Node.js", "Node,js", "FastAPI", "Flask", "Django", "NumPy", "Pandas",
                   "Scikit-learn", "TensorFlow", "PyTorch", "Keras", "JAX", "Matplotlib", "Seaborn",
                   "Matplotlib/Seaborn", "Statsmodels", "SHAP", "XGBoost", "LightGBM", "OpenCV", "Spark", "PySpark",
                   "Streamlit"])
_reg("framework", ["LangChain", "LangGraph", "LlamaIndex", "Transformers", "HuggingFace Transformers", "PEFT", "PeFT",
                   "vLLM", "VLLM", "DSPy", "Dialogflow", "Cohere", "OpenAI API"], llm=True)
_reg("framework", ["MCP", "Ollama"], llm=True, certain=False)
_reg("framework", ["Triton", "CUDA", "backend (FastAPI, Flask, Django)"], certain=False)
_reg("ml_method", ["Multi-Agent Systems", "LLM Fine-Tuning", "Fine-tuning", "Reinforcement Learning",
                   "Hyperparameter Tuning", "QLoRA", "LoRA", "PPO", "SAC", "RAG", "OCR", "RLHF", "DPO",
                   "Deep Learning", "NLP", "Computer Vision", "Speculative Decoding", "Quantization"])
_reg("ml_method", ["MLOps"], certain=False)
_reg("data_infra", ["PostgreSQL", "MySQL", "MongoDB", "Redis", "NoSQL", "NoSQL databases", "Vector Databases",
                    "Pinecone", "Chroma", "FAISS", "Weaviate", "AWS", "GCP", "Azure", "Vertex AI", "Docker",
                    "Kubernetes", "Terraform", "CI/CD", "CI/CD (GitHub Actions, Jenkins)", "Kafka", "Databricks",
                    "Snowflake", "Airflow", "BigQuery", "S3"])
_reg("data_infra", ["Data Pipelines"], certain=False)
_reg("tool", ["git", "Linux", "Claude Code", "Cursor", "MLflow", "Weights & Biases", "Jupyter", "GitHub Actions"])
_reg("tool", ["REST API’s", "REST APIs"], certain=False)


def guess_type(name):
    """(type, llm, certain) for a skill name: the table, else a cautious guess (certain=False)."""
    hit = _T.get(alnum(name))
    if hit:
        return hit
    n = name.lower()
    if any(w in n for w in ("database", "cloud", "aws", "sql", "kubernetes", "pipeline", "infra")):
        return ("data_infra", False, False)
    if any(w in n for w in ("learning", "tuning", "model", "retrieval", "agent")):
        return ("ml_method", False, False)
    if any(w in n for w in ("llm", "gpt", "lang")):
        return ("framework", True, False)
    return ("tool", False, False)


def skill_type(bank, name):
    """(type, llm) from bank.yaml's `type` (and `llm`) when set, else the table/guess."""
    s = next((s for s in bank.get("skills") or [] if same_skill(s["name"], name)), None)
    if s and s.get("type") in TYPES:
        return s["type"], bool(s.get("llm"))
    t, llm, _ = guess_type(name)
    return t, llm


def label_types(label, configured=None):
    """Which skill types a skills-line label may hold: a set of (type, llm-only?) predicates as
    {type: llm_only}. "A & B" labels take the union."""
    if configured and label in configured:
        return {t: False for t in configured[label]}
    out = {}
    for part in re.split(r"\s*(?:&|/|,|\band\b)\s*", label.lower()):
        p = part.strip()
        if not p:
            continue
        if "language" in p:
            out["language"] = False
        if p in ("ml", "machine learning") or "machine learning" in p or p == "ai/ml":
            out["ml_method"] = False
        if "generative" in p or "genai" in p or "llm" in p:
            out.setdefault("framework", True)              # frameworks built for LLMs only
        if "framework" in p or "librar" in p:
            out["framework"] = False
        infra_words = ("infra", "cloud", "devops", "mlops", "platform", "pipeline", "systems")
        if any(w in p for w in infra_words) or p in ("data", "data/infra"):
            out["data_infra"] = False
        elif "database" in p and "data_infra" not in out:
            out["data_infra"] = "db"                       # databases only (not AWS / Docker)
        if "tool" in p or "system" in p:
            out["tool"] = False
            out.setdefault("data_infra", False)
    return out


DB_RE = re.compile(r"sql|postgres|mysql|mongo|redis|database|sqlite|dynamo|cassandra|elasticsearch|neo4j", re.I)


def is_database(name):
    return bool(DB_RE.search(name or ""))


def label_accepts(label, type_, llm, configured=None, name=None):
    ok = label_types(label, configured)
    if not ok:
        return True                                   # a label we can't read: don't block it
    if type_ not in ok:
        return False
    if ok[type_] == "db":
        return name is None or is_database(name)
    return not ok[type_] or llm


def assign_types(bank):
    """Give every bank skill without a `type` one from the table/guess. Returns [(name, type, certain)]."""
    out = []
    for s in bank.get("skills") or []:
        if s.get("type") in TYPES:
            continue
        t, llm, certain = guess_type(s["name"])
        s["type"] = t
        if llm:
            s["llm"] = True
        if not certain:
            s["_comments"] = {"type": "type guessed: check it"}
        out.append((s["name"], t, certain))
    return out


VENDORS = ["NVIDIA", "HuggingFace", "Hugging Face", "Google Cloud Platform", "Amazon Web Services", "OpenAI",
           "Anthropic", "Tesla T4", "Vertex AI", "SageMaker"]


def tech_names(bank):
    """Tech / platform names the STANDARD resume uses anywhere (bullets or its skills lines): the
    curated list house bold may apply to bullets from un-bolded resumes. Methods (ml_method) excluded."""
    from . import bank as B
    from .tailor import TECH_TERMS
    std_text = " ".join(B.plain(b["text"]) for _, b in B.bullet_index(bank).values() if B.from_standard(bank, b))
    std_skills = [s for s in bank.get("skills") or [] if B.from_standard(bank, s)]
    names = set()
    for s in std_skills:
        if (s.get("type") or guess_type(s["name"])[0]) != "ml_method":
            names.add(s["name"])
            std = _NAMES.get(alnum(s["name"]))
            if std:
                names.add(std)                             # VLLM -> vLLM, Node,js -> Node.js
    vocab = [n for k, n in _NAMES.items() if _T[k][0] != "ml_method"] + VENDORS
    vocab += [s["name"] for s in bank.get("skills") or [] if (s.get("type") or "") != "ml_method"]
    for n in vocab:
        if verbatim(std_text, n):
            names.add(n)
    for t in TECH_TERMS:                                   # lower-case vocabulary, as the standard resume spells it
        m = re.search(r"(?<![A-Za-z0-9])" + re.escape(t) + r"(?![A-Za-z0-9+#])", std_text, re.I)
        if m and any(c.isupper() for c in m.group(0)):
            names.add(m.group(0))
    return sorted((n for n in names if len(n) > 1 and not is_generic(n)), key=len, reverse=True)


def is_generic(name):
    """Names that are also ordinary words or too vague to bold on their own."""
    return name.lower() in {"data pipelines", "rest api’s", "rest apis", "nosql databases", "cursor", "git", "c"}
