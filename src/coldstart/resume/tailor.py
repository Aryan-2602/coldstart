"""`coldstart resume tailor <lead_id>`: select + lightly rephrase from the reviewed bank -> critic -> rewrite.

The LLM returns a SELECTION, never free text:
  {title_choice: {exp_id: title}, bullets: {section_id: [{bank_id, text}]}, projects: [proj_id, ...],
   skills: {category: [{name, source, renamed_from?}]}, jd_keywords: [...], gaps: [...]}
(on the wire it is lists of objects, which JSON-schema output handles better; `normalize` turns it
into the dict form above, which is what is stored.)

Critic, all violations collected, same rewrite loop and API-error handling as the first-email writer:
  - every role's title is in its approved_titles (exact match)
  - every bullet's bank_id exists and belongs to that section; a rewrite keeps every number (same
    values) and adds none, adds no proper noun / tool / tech name absent from the original, and is at
    most 1.15x the original's length
  - 1..max_bullets_per_role bullets per role, 2..max_projects projects
  - skills: candidates only (bank skills not at familiar, or skills a bullet names verbatim; see
    skills.py), renames only of the same skill, every original category kept, JD matches first
  - an LLM judge (separate call): meaning_preserved 1-5 per rewritten bullet (pass = 5 for all),
    relevance to the JD 1-5 (pass >= 3), and same_skill 5 for every skill rename
  - gaps (JD keywords the bank doesn't cover) are computed by code, reported, never added
"""
import json
import re
from dataclasses import dataclass, field

from ..style.lint import Violation
from ..writer.llm import LLMConfigError, LLMTransientError, RetryingLLM
from . import bank as B
from . import skills as SK
from .textmatch import alnum, has_term, norm

LENGTH_FACTOR = 1.15

TAILOR_SCHEMA = {
    "type": "object",
    "properties": {
        "title_choice": {"type": "array", "items": {"type": "object", "properties": {
            "exp_id": {"type": "string"}, "title": {"type": "string"}}, "required": ["exp_id", "title"]}},
        "bullets": {"type": "array", "items": {"type": "object", "properties": {
            "section_id": {"type": "string"}, "bank_id": {"type": "string"}, "text": {"type": "string"}},
            "required": ["section_id", "bank_id", "text"]}},
        "projects": {"type": "array", "items": {"type": "string"}},
        "skills": {"type": "array", "items": {"type": "object", "properties": {
            "category": {"type": "string"}, "name": {"type": "string"},
            "source": {"type": "string", "enum": ["bank", "evidence"]},
            "renamed_from": {"type": "string"}}, "required": ["category", "name", "source"]}},
        "jd_keywords": {"type": "array", "items": {"type": "string"}},
        "gaps": {"type": "array", "items": {"type": "string"}},
        "scores": {"type": "array", "items": {"type": "object", "properties": {
            "id": {"type": "string"}, "score": {"type": "number"}}, "required": ["id", "score"]}},
    },
    "required": ["title_choice", "bullets", "projects", "skills", "jd_keywords", "gaps", "scores"],
}

TAILOR_SYSTEM = """You tailor Aryan's resume to one job by SELECTING from his reviewed bullet bank. You never
write new content.
- title_choice: for EVERY role, one title copied exactly from that role's APPROVED TITLES.
- bullets: for EVERY role, 1 to {max_bullets} bullets from that role, most relevant first; for each chosen
  project, its bullets (1 to {max_bullets}). Give section_id and the bullet's bank_id. text is the bank text,
  either unchanged or LIGHTLY rephrased to put the most relevant part first. A rephrase must:
    * keep EVERY number exactly (23% stays 23%, 1.3s stays 1.3s), and add no number;
    * add no tool, technology, company, product or other proper noun that isn't in that bullet
      (do not add "Kubernetes" because the job wants it);
    * not change what was done, by whom, or how much; be at most 15% longer than the original.
  When in doubt, keep the bank text unchanged.
  Bank text marks the original resume's formatting: **bold** and [link text](url). Keep that markup on
  the words you keep; never bold a phrase that isn't bold in the bank and never add a link.
- projects: {min_projects} to {max_projects} project ids, most relevant first.
- scores: EVERY bullet id, role id, project id and achievement id in the bank, each with its relevance
  to this job from 0 (irrelevant) to 1 (exactly what they need). Code uses these to fill one page.
- skills: the TECHNICAL SKILLS section, rebuilt for this job from CANDIDATE SKILLS only, as 1 to 3
  lines. category = the line's label, copied exactly from ALLOWED LABELS ({categories}). For each skill
  give category, name and source (bank | evidence, as listed).
    * ADD evidence skills the job asks for or that fit it; REMOVE the ones least relevant to the job;
      put skills the job names first in each category.
    * each line's label decides which skill TYPES it may hold (see LABELS): never put a skill under a
      label for another type (PostgreSQL is not a Language, Pinecone is not Machine Learning, Docker is
      not Generative AI). Pick the 1-3 labels whose types best cover what the job needs.
    * if the job is about deploying / running production systems, one line must be a cloud/infra label
      (type data_infra: AWS, GCP, Docker, ...).
    * each line must still fit on ONE line: keep it no longer than the original line's characters.
    * RENAME only to fix spelling, casing or the standard name of the SAME skill, and then give
      renamed_from = the candidate's name exactly (VLLM -> vLLM, PeFT -> PEFT, Node,js -> Node.js;
      "LLM Fine-Tuning" -> "Fine-tuning (QLoRA, PEFT)" only because QLoRA and PeFT are candidates).
      Never broaden or change the claim ("Reinforcement Learning" -> "Robotics" is wrong).
    * NEVER a skill that is not a candidate, even if the job wants it: that is a gap.
- jd_keywords: the job's key skills/technologies, copied from the JOB text.
- gaps: jd_keywords Aryan does not have in the bank. Report them; never add them anywhere."""

JUDGE_SCHEMA = {
    "type": "object",
    "properties": {
        "bullets": {"type": "array", "items": {"type": "object", "properties": {
            "bank_id": {"type": "string"},
            "meaning_preserved": {"type": "object", "properties": {
                "score": {"type": "integer"}, "reason": {"type": "string"}}, "required": ["score", "reason"]}},
            "required": ["bank_id", "meaning_preserved"]}},
        "renames": {"type": "array", "items": {"type": "object", "properties": {
            "from": {"type": "string"}, "to": {"type": "string"},
            "same_skill": {"type": "object", "properties": {
                "score": {"type": "integer"}, "reason": {"type": "string"}}, "required": ["score", "reason"]}},
            "required": ["from", "to", "same_skill"]}},
        "relevance": {"type": "object", "properties": {"score": {"type": "integer"}, "reason": {"type": "string"}},
                      "required": ["score", "reason"]},
    },
    "required": ["bullets", "renames", "relevance"],
}

JUDGE_SYSTEM = """You check a tailored resume against the original bullets it was selected from. Be strict.
- For EACH rewritten bullet, meaning_preserved 1-5: 5 only if the rewrite claims exactly what the original
  claims (same work, same scope, same results, same tools) and only reorders or trims wording. Any added
  claim, inflated scope ("led" for "built", "production" when the original doesn't say it), changed result,
  or added tool -> 3 or lower.
- For EACH skill rename, same_skill 1-5: 5 only if the new name is the same skill spelled, cased or
  named in its standard form (VLLM -> vLLM), or names tools that are part of it ("LLM Fine-Tuning" ->
  "Fine-tuning (QLoRA, PEFT)"). A broader, narrower or different skill ("Reinforcement Learning" ->
  "Robotics") -> 2 or lower.
- relevance 1-5: how well the selected bullets, projects and skills match the JOB (5 = the strongest
  honest selection from this bank; judge the selection, not whether Aryan is a perfect fit)."""

# tech names the job may tempt a rewrite into adding; any of these (or a bank skill, or a JD keyword)
# appearing in a rewrite but not in its original is a violation
TECH_TERMS = {
    "kubernetes", "k8s", "docker", "terraform", "ansible", "helm", "spark", "pyspark", "kafka", "airflow",
    "dbt", "snowflake", "databricks", "bigquery", "redshift", "hadoop", "flink", "pytorch",
    "tensorflow", "keras", "jax", "onnx", "tensorrt", "triton", "cuda", "vllm", "sglang", "llama",
    "langchain", "langgraph", "llamaindex", "openai", "anthropic", "claude", "gpt-4", "gemini", "aws",
    "gcp", "azure", "sagemaker", "vertex ai", "s3", "ec2", "postgresql", "postgres", "mysql",
    "mongodb", "redis", "elasticsearch", "pinecone", "weaviate", "faiss", "chroma", "graphql",
    "grpc", "react", "next.js", "node.js", "typescript", "javascript", "java", "scala", "go", "golang",
    "rust", "c++", "c#", "sql", "nosql", "linux", "mlflow", "wandb", "weights & biases",
    "kubeflow", "fastapi", "flask", "django", "scikit-learn", "sklearn", "xgboost", "lightgbm",
    "pandas", "numpy", "hugging face", "huggingface", "transformers", "lora", "qlora", "rlhf", "dpo",
}
WORD_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9+#./&-]*[A-Za-z0-9+#]|[A-Za-z0-9]")


_has = has_term


def _named(word, first):
    """Does this token look like a name (proper noun, product, acronym, versioned model)?"""
    w = word.strip(".-/")
    if not w:
        return False
    if any(c.isdigit() for c in w) and any(c.isalpha() for c in w):
        return True                                   # Qwen2.5, INT8, GPT-4
    if any(c in w for c in "+#") or ("." in w and w[0].isalpha()):
        return True                                   # C++, C#, Node.js
    if w[0].isupper() and any(c.isupper() for c in w[1:]):
        return True                                   # vLLM-style mixed case, MLflow, AWS
    if any(c.isupper() for c in w[1:]):
        return True
    return w[0].isupper() and not first               # a capitalized word mid-sentence


def new_terms(original, rewrite, vocab):
    """Names/tech terms in the rewrite that the original doesn't contain."""
    out, orig = [], alnum(original)
    words = WORD_RE.findall(rewrite)
    for i, w in enumerate(words):
        if _named(w, first=(i == 0)) and alnum(w) not in orig and w not in out:
            out.append(w)
    for t in vocab:
        if _has(rewrite, t) and not _has(original, t) and alnum(t) not in orig:
            if not any(alnum(t) == alnum(x) for x in out):
                out.append(t)
    return out


def _same_but_period(a, b):
    """Same words: only final punctuation, bold or "×"/"x" differ (house style, not a rephrase)."""
    def k(t):
        return B.FINAL_PERIOD_RE.sub("", B.plain(t).replace("×", "x").rstrip())
    return k(a) == k(b)


def house_style(bank, sel):
    """Bullets from other resumes take the standard resume's final punctuation (in place)."""
    idx = {bid: b for bid, (_, b) in B.bullet_index(bank).items()}
    terms = B.bold_terms(bank)
    for items in sel["bullets"].values():
        for it in items:
            if it["bank_id"] in idx:
                it["text"] = B.house_style(bank, idx[it["bank_id"]], it["text"], terms)
    return sel


def _same_markup_but_period(a, b):
    def k(t):
        return B.FINAL_PERIOD_RE.sub("", t.replace("×", "x").rstrip())
    return k(a) == k(b)


def rewrite_violations(bank_id, original, rewrite, vocab):
    if rewrite.strip() == original.strip() or _same_markup_but_period(original, rewrite):
        return []
    out = []
    bold = [norm(x) for x in B.markup_bold(original)]
    for x in B.markup_bold(rewrite):
        if not any(norm(x) in o for o in bold):
            out.append(Violation("bold_not_in_original", f"{bank_id}: {x!r} is not bold in the original"))
    for u in B.markup_urls(rewrite):
        if u not in B.markup_urls(original):
            out.append(Violation("link_not_in_original", f"{bank_id}: {u!r} is not linked in the original"))
    original, rewrite = B.plain(original), B.plain(rewrite)
    if norm(rewrite) == norm(original):
        return out
    on, nn = set(B.numbers(original)), set(B.numbers(rewrite))
    for x in sorted(on - nn):
        out.append(Violation("number_dropped", f"{bank_id}: {x!r} is in the original but not the rewrite"))
    for x in sorted(nn - on):
        out.append(Violation("number_added_or_changed", f"{bank_id}: {x!r} is not in the original "
                                                        f"(original numbers: {sorted(on) or 'none'})"))
    for t in new_terms(original, rewrite, vocab):
        out.append(Violation("new_term", f"{bank_id}: {t!r} is not in the original bullet"))
    if len(rewrite.strip()) > LENGTH_FACTOR * len(original.strip()):
        out.append(Violation("rewrite_too_long", f"{bank_id}: {len(rewrite.strip())} chars > "
                                                 f"{LENGTH_FACTOR}x the original's {len(original.strip())}"))
    return out


def normalize(out):
    """Wire format (lists) -> stored selection (dicts, in the LLM's order)."""
    sel = {"title_choice": {}, "bullets": {}, "projects": [], "skills": [], "jd_keywords": [], "gaps": []}
    for t in out.get("title_choice") or []:
        sel["title_choice"][str(t.get("exp_id"))] = t.get("title")
    for b in out.get("bullets") or []:
        sel["bullets"].setdefault(str(b.get("section_id")), []).append(
            {"bank_id": str(b.get("bank_id")), "text": " ".join(str(b.get("text", "")).split())})
    for k in ("projects", "jd_keywords", "gaps"):
        sel[k] = [str(x) for x in out.get(k) or []]
    sel["scores"] = {}
    for x in out.get("scores") or []:
        try:
            sel["scores"][str(x.get("id"))] = min(1.0, max(0.0, float(x.get("score"))))
        except (TypeError, ValueError, AttributeError):
            continue
    for x in out.get("skills") or []:
        if isinstance(x, dict):
            sel["skills"].append({k: x.get(k) for k in ("category", "name", "source", "renamed_from")
                                  if x.get(k) not in (None, "")})
        else:                              # a bare name (older wire format): resolved like any name
            sel["skills"].append({"name": str(x)})
    return sel


def coverage(bank, keywords):
    """(missing, familiar_only): JD keywords the bank doesn't have at all, and ones it has only at
    level 'familiar' (so they are never listed)."""
    skills = B.skill_index(bank)
    texts = [B.plain(b["text"]) for _, b in B.bullet_index(bank).values()]
    texts += [p["name"] for p in bank.get("projects") or []]
    texts += sorted({s["category"] for s in skills.values() if s.get("category")})
    missing, familiar = [], []
    for k in keywords:
        if not k.strip():
            continue
        hit = [s for s in skills.values() if alnum(s["name"]) == alnum(k) or _has(s["name"], k)]
        if hit and all(s["level"] == "familiar" for s in hit):   # never listed, even if a bullet names it
            familiar.append(k)
        elif not hit and not any(_has(t, k) for t in texts):
            missing.append(k)
    return missing, familiar


def vocab_for(bank, missing):
    return TECH_TERMS | {str(s["name"]).lower() for s in bank.get("skills") or []} | {m.lower() for m in missing}


def selection_checks(cfg, bank, sel, source_text, cands=None):
    """Deterministic critic. Returns (violations, gaps) where gaps = {"missing", "familiar_only"}.
    cands: skills.candidates(bank, evidence); default = bank skills only."""
    rc = cfg["resume"]
    max_b, max_p = rc["max_bullets_per_role"], rc["max_projects"]
    out = []
    secs = B.sections(bank)
    bullets = B.bullet_index(bank)
    exps = {e["id"]: e for e in bank["experience"]}
    projs = {p["id"]: p for p in bank["projects"]}
    # keywords must come from the job text; gaps are recomputed by code, whatever the LLM said
    kws = [k for k in sel["jd_keywords"] if k.strip() and _has(source_text, k)]
    dropped = [k for k in sel["jd_keywords"] if k not in kws]
    missing, familiar = coverage(bank, kws)
    gaps = {"missing": missing, "familiar_only": familiar, "keywords": kws, "not_in_job_text": dropped}
    vocab = vocab_for(bank, missing)

    for eid, title in sel["title_choice"].items():
        if eid not in exps:
            out.append(Violation("unknown_role", f"title_choice: no role {eid!r}"))
        elif title not in exps[eid]["approved_titles"]:
            out.append(Violation("title_not_approved", f"{eid}: {title!r} is not one of "
                                                       f"{exps[eid]['approved_titles']}"))
    n_p = len(projs)
    lo_p = min(2, n_p)
    if not lo_p <= len(sel["projects"]) <= max_p:
        out.append(Violation("project_count", f"{len(sel['projects'])} projects; choose {lo_p} to {max_p}"))
    if len(set(sel["projects"])) != len(sel["projects"]):
        out.append(Violation("duplicate_project", ", ".join(sel["projects"])))
    for pid in sel["projects"]:
        if pid not in projs:
            out.append(Violation("unknown_project", repr(pid)))
    for sid, items in sel["bullets"].items():
        if sid not in secs:
            out.append(Violation("unknown_section", f"{sid!r} is not a role or project id"))
            continue
        if sid in projs and sid not in sel["projects"]:
            out.append(Violation("unselected_project_bullets", f"{sid}: bullets for a project not in projects"))
        if len(items) > max_b:
            out.append(Violation("too_many_bullets", f"{sid}: {len(items)} > {max_b}"))
        seen = set()
        for it in items:
            bid = it["bank_id"]
            if bid in seen:
                out.append(Violation("duplicate_bullet", f"{sid}: {bid}"))
            seen.add(bid)
            if bid not in bullets:
                out.append(Violation("unknown_bullet", f"{sid}: no bank bullet {bid!r}"))
                continue
            owner, b = bullets[bid]
            if owner != sid:
                out.append(Violation("bullet_wrong_section", f"{bid} belongs to {owner}, not {sid}"))
                continue
            out += rewrite_violations(bid, B.house_style(bank, b, b["text"]), it["text"], vocab)
    for eid in exps:
        if not sel["bullets"].get(eid):
            out.append(Violation("role_without_bullets", f"{eid}: choose 1 to {max_b} bullets"))
    for bid in B.punctuation_violations(bank, sel):
        out.append(Violation("trailing_period", f"{bid}: the standard resume's bullets don't end with a period"))
    if not sel["skills"]:
        out.append(Violation("no_skills", "rebuild the skills section from CANDIDATE SKILLS"))
    else:
        cands = SK.candidates(bank) if cands is None else cands
        sv, section = SK.resolve(bank, cands, sel["skills"], job_text=source_text, missing=missing, vocab=vocab,
                                 labels=SK.allowed_labels(bank, rc.get("skill_labels")),
                                 label_cfg=rc.get("skill_label_types"))
        out += sv
        infra = SK.infra_line_violation(section, cands, source_text, rc.get("skill_label_types"),
                                        SK.allowed_labels(bank, rc.get("skill_labels")))
        if infra:
            out.append(infra)
    return out, gaps


def complete(bank, sel, cfg, cands=None, source_text=""):
    """Fill what the LLM may omit: an unchosen title -> the official one; a chosen project with no
    bullets -> its bank bullets verbatim (up to max_bullets_per_role). Skills become the checked
    section {category: [{name, source, renamed_from?, evidence?}]}, JD-matching skills first."""
    sel = json.loads(json.dumps(sel))
    for e in bank["experience"]:
        sel["title_choice"].setdefault(e["id"], e["official_title"])
    projs = {p["id"]: p for p in bank["projects"]}
    for pid in sel["projects"]:
        if pid in projs and not sel["bullets"].get(pid):
            sel["bullets"][pid] = [{"bank_id": b["id"], "text": b["text"]}
                                   for b in projs[pid]["bullets"][:cfg["resume"]["max_bullets_per_role"]]]
    if isinstance(sel["skills"], list):
        cands = SK.candidates(bank) if cands is None else cands
        sel["skills"] = SK.resolve(bank, cands, sel["skills"], job_text=source_text, vocab=vocab_for(bank, []),
                                   labels=SK.allowed_labels(bank, cfg["resume"].get("skill_labels")),
                                   label_cfg=cfg["resume"].get("skill_label_types"))[1]
    return sel


def rewritten(bank, sel):
    """[(bank_id, original, rewrite)] for bullets whose text was changed."""
    idx = {bid: b["text"] for bid, (_, b) in B.bullet_index(bank).items()}
    idx.update({a["id"]: a["text"] for a in bank.get("achievements") or []})
    return [(it["bank_id"], B.plain(idx[it["bank_id"]]), B.plain(it["text"]))
            for items in sel["bullets"].values() for it in items
            if it["bank_id"] in idx and it["text"].strip() != idx[it["bank_id"]].strip()
            and not _same_but_period(it["text"], idx[it["bank_id"]])]


def judge_check(judge, bank, sel, source_text):
    changed = rewritten(bank, sel)
    ren = SK.renames(sel["skills"]) if isinstance(sel["skills"], dict) else []
    chosen = [f"- [{it['bank_id']}] {B.plain(it['text'])}" for items in sel["bullets"].values() for it in items]
    user = ("JOB:\n" + source_text + "\n\nSELECTED BULLETS:\n" + "\n".join(chosen)
            + "\n\nPROJECTS: " + ", ".join(sel["projects"])
            + "\nSKILLS:\n" + "\n".join(f"  {c}: {', '.join(ns)}" for c, ns in SK.lines(bank, sel["skills"]).items())
            + "\n\nREWRITTEN BULLETS (original -> rewrite):\n"
            + ("\n".join(f"[{bid}]\n  original: {o}\n  rewrite:  {r}" for bid, o, r in changed) or "(none)")
            + "\n\nSKILL RENAMES (from -> to):\n"
            + ("\n".join(f"  {a} -> {b}" for a, b in ren) or "(none)"))
    try:
        r = judge.complete_json(JUDGE_SYSTEM, user, JUDGE_SCHEMA)
        relevance = int(r["relevance"]["score"])
        scores = {str(b["bank_id"]): (int(b["meaning_preserved"]["score"]), b["meaning_preserved"].get("reason", ""))
                  for b in r.get("bullets") or []}
        rscores = {(SK._canon(x.get("from", "")), SK._canon(x.get("to", ""))):
                   (int(x["same_skill"]["score"]), x["same_skill"].get("reason", "")) for x in r.get("renames") or []}
    except (LLMConfigError, LLMTransientError):
        raise
    except Exception as e:
        return {"error": f"{type(e).__name__}: {e}"}, [Violation("judge_failed", f"{type(e).__name__}: {e}")]
    out = []
    for bid, _, _ in changed:
        if bid not in scores:
            out.append(Violation("judge_missing_bullet", f"{bid}: rewritten but not scored"))
        elif scores[bid][0] < 5:
            out.append(Violation("meaning_changed", f"{bid}: {scores[bid][0]}/5: {scores[bid][1]}"))
    for a, b in ren:
        got = rscores.get((SK._canon(a), SK._canon(b)))
        if got is None:
            out.append(Violation("judge_missing_rename", f"{a!r} -> {b!r}: not scored"))
        elif got[0] < 5:
            out.append(Violation("rename_meaning_changed", f"{a!r} -> {b!r}: {got[0]}/5: {got[1]}"))
    if relevance < 3:
        out.append(Violation("low_relevance", f"{relevance}/5: {r['relevance'].get('reason', '')}"))
    return r, out


@dataclass
class Verdict:
    selection: list = field(default_factory=list)
    judge: dict = None
    judge_violations: list = field(default_factory=list)

    @property
    def violations(self):
        return self.selection + self.judge_violations

    @property
    def passed(self):
        return not self.violations

    def as_json(self):
        return {"passed": self.passed, "selection": [str(v) for v in self.selection],
                "judge": self.judge, "judge_violations": [str(v) for v in self.judge_violations]}


@dataclass
class Attempt:
    number: int
    status: str          # approved | rejected | error
    output: dict = field(default_factory=dict)
    selection: dict = None
    gaps: dict = None
    verdict: Verdict = None

    @property
    def violations(self):
        return self.verdict.violations if self.verdict else []


@dataclass
class Result:
    lead_id: int
    attempts: list

    @property
    def final(self):
        return self.attempts[-1]

    @property
    def approved(self):
        return self.final.status == "approved"


class TailorAborted(Exception):
    def __init__(self, error, result):
        super().__init__(str(error))
        self.error, self.result = error, result


def bank_block(bank):
    lines = ["ROLES:"]
    for e in bank["experience"]:
        lines.append(f"[{e['id']}] {e['org']} ({e['dates']}). APPROVED TITLES: "
                     + " | ".join(e["approved_titles"]))
        lines += [f"  [{b['id']}] {b['text']}" for b in e["bullets"]]
    lines.append("PROJECTS:")
    for p in bank["projects"]:
        lines.append(f"[{p['id']}] {p['name']}")
        lines += [f"  [{b['id']}] {b['text']}" for b in p["bullets"]]
    if bank.get("achievements"):
        lines.append("ACHIEVEMENTS:")
        lines += [f"  [{a['id']}] {a['text']}" for a in bank["achievements"]]
    return "\n".join(lines)


def source_text(lead, jd_text):
    parts = []
    if jd_text and jd_text.strip():
        parts.append(jd_text.strip())
    if lead is not None and (lead["company_context"] or "").strip():
        parts.append(f"About {lead['company']}: {lead['company_context'].strip()}")
    return "\n\n".join(parts)


def tailor_prompt(cfg, bank, lead, src, feedback=None, cands=None):
    rc = cfg["resume"]
    cands = SK.candidates(bank) if cands is None else cands
    system = TAILOR_SYSTEM.format(max_bullets=rc["max_bullets_per_role"], max_projects=rc["max_projects"],
                                  min_projects=min(2, len(bank["projects"])),
                                  categories=" / ".join(SK.allowed_labels(bank, rc.get("skill_labels"))))
    user = (f"COMPANY: {lead['company']}\nRECIPIENT TITLE: {lead['title'] or 'unknown'}\n\n"
            f"JOB:\n{src}\n\nBULLET BANK:\n{bank_block(bank)}\n\n"
            f"CANDIDATE SKILLS (nothing else may be listed):\n"
            f"{SK.candidates_block(bank, cands, SK.allowed_labels(bank, rc.get('skill_labels')), rc.get('skill_label_types'))}")
    if feedback:
        prev, problems = feedback
        user += ("\n\nYOUR PREVIOUS SELECTION FAILED REVIEW. Previous output:\n" + json.dumps(prev, ensure_ascii=False)
                 + "\nFix every one of these problems:\n" + "\n".join(f"- {p}" for p in problems))
    return system, user


def tailor_lead(cfg, bank, lead, src, writer, judge=None, *, sleep=None, cands=None):
    """Select -> critique -> rewrite, up to llm.max_rewrites rewrites. Content failures are fed back;
    an LLMConfigError raises TailorAborted at once; a persistent transient error ends with status
    'error'. Nothing is stored here (see versions.store)."""
    if not src.strip():
        raise B.BankError("no job text: give --jd FILE or set the lead's company_context")
    judge = RetryingLLM(judge or writer, sleep=sleep)
    writer = RetryingLLM(writer, sleep=sleep)
    attempts, feedback = [], None
    for n in range(1, 2 + cfg["llm"]["max_rewrites"]):
        system, user = tailor_prompt(cfg, bank, lead, src, feedback, cands)
        fatal = transient = None
        try:
            out = writer.complete_json(system, user, TAILOR_SCHEMA)
            sel = house_style(bank, normalize(out))
        except LLMConfigError as e:
            fatal, a = e, Attempt(n, "error", verdict=Verdict([Violation("writer_api_error", str(e))]))
        except LLMTransientError as e:
            transient, a = e, Attempt(n, "error", verdict=Verdict([Violation("writer_unavailable", str(e))]))
        except Exception as e:
            a = Attempt(n, "rejected", verdict=Verdict([Violation("writer_failed", f"{type(e).__name__}: {e}")]))
        else:
            v = Verdict()
            v.selection, gaps = selection_checks(cfg, bank, sel, src, cands)
            full = complete(bank, sel, cfg, cands, src)
            full["gaps"] = gaps["missing"]
            try:
                v.judge, v.judge_violations = judge_check(judge, bank, full, src)
                status = "approved" if v.passed else "rejected"
            except (LLMConfigError, LLMTransientError) as e:
                status = "error"
                fatal, transient = (e, None) if isinstance(e, LLMConfigError) else (None, e)
                v.judge = {"error": str(e)}
                v.judge_violations = [Violation("judge_api_error" if fatal else "judge_unavailable", str(e))]
            a = Attempt(n, status, out, full, gaps, v)
        attempts.append(a)
        if fatal:
            raise TailorAborted(fatal, Result(lead["id"], attempts))
        if transient or a.status == "approved":
            break
        feedback = (a.output, [str(x) for x in a.violations])
    return Result(lead["id"], attempts)


# ---- widow rewrites (component 6 v2) ------------------------------------------------------------

WIDOW_SCHEMA = {"type": "object", "properties": {"rewrites": {"type": "array", "items": {
    "type": "object", "properties": {"bank_id": {"type": "string"}, "text": {"type": "string"}},
    "required": ["bank_id", "text"]}}}, "required": ["rewrites"]}

WIDOW_SYSTEM = """Each bullet below wraps so that its LAST LINE holds only a word or two (a widow). Shorten
each one just enough to lose that last line: drop or tighten a few words. Rules:
- keep EVERY number exactly; add no number, tool, technology, company or other name;
- keep the meaning: same work, same scope, same results;
- keep the **bold** and [text](url) markup on the words you keep; never bold anything new;
- the result must be SHORTER than the original. If you can't, return the original unchanged."""


def widow_rewrites(writer, judge, bank, items, measure, *, sleep=None):
    """items: [(bank_id, markup, kind)] whose last line is a widow. Returns (accepted {bank_id: markup},
    log [(bank_id, outcome)]). A rewrite is used only if it passes the same critic as any rephrase
    (numbers, new terms, markup, length), loses the widow, and the judge scores its meaning 5/5."""
    if not items:
        return {}, []
    writer = RetryingLLM(writer, sleep=sleep)
    judge = RetryingLLM(judge or writer, sleep=sleep)
    vocab = vocab_for(bank, [])
    user = "BULLETS:\n" + "\n".join(f"[{bid}] {text}" for bid, text, _ in items)
    try:
        out = writer.complete_json(WIDOW_SYSTEM, user, WIDOW_SCHEMA)
    except (LLMConfigError, LLMTransientError) as e:
        return {}, [(bid, f"not rewritten: {e}") for bid, _, _ in items]
    got = {str(r.get("bank_id")): " ".join(str(r.get("text", "")).split()) for r in out.get("rewrites") or []}
    cands, log = {}, []
    for bid, text, kind in items:
        new = got.get(bid)
        if not new or new.strip() == text.strip():
            log.append((bid, "kept: no shorter version"))
            continue
        v = rewrite_violations(bid, text, new, vocab)
        if len(B.plain(new)) >= len(B.plain(text)):
            v.append(Violation("not_shorter", bid))
        lines_old, last_old = measure(text, kind)
        lines_new, last_new = measure(new, kind)
        if lines_new >= lines_old and last_new < 0.2:
            v.append(Violation("still_a_widow", bid))
        if v:
            log.append((bid, "rejected: " + "; ".join(str(x) for x in v)))
            continue
        cands[bid] = new
    if not cands:
        return {}, log
    sel = {"bullets": {"widows": [{"bank_id": bid, "text": t} for bid, t in cands.items()]}, "projects": [],
           "skills": {}}
    try:
        r, jv = judge_check(judge, bank, sel, "(shortening only; relevance is not being judged here)")
    except (LLMConfigError, LLMTransientError) as e:
        return {}, log + [(bid, f"not judged: {e}") for bid in cands]
    if any(x.rule == "judge_failed" for x in jv):
        return {}, log + [(bid, "rejected: the judge failed") for bid in cands]
    bad = {x.detail.split(":")[0] for x in jv if x.rule in ("meaning_changed", "judge_missing_bullet")}
    accepted = {bid: t for bid, t in cands.items() if bid not in bad}
    log += [(bid, "rewritten" if bid in accepted else "rejected by the judge") for bid in cands]
    return accepted, log
