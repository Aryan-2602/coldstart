"""One full page through the Google Doc (component 6 v2): plan with the layout model, render, verify.

  1. geometry: layout.calibrate(template doc, the passing base export)
  2. skills: the 1-3 line scheme that frees the most lines without dropping a JD-matching skill
  3. optimize.plan: the best units for a line total that puts the bottom in [97% fill, capacity]
  4. render into a fresh copy (structure.build_plan_requests), stray-font cleanup, export
  5. measure the real export: 1 page and the bottom inside [min, capacity]? Overflow -> re-plan one
     line shorter (the lowest-value unit goes); underfill -> one line longer (the next best comes in).
     At most 5 iterations, each in a fresh copy.
  6. fidelity + ATS. If the plan added a block that isn't on the template and fidelity fails, the plan
     is redone with template blocks only (once).
"""
import io
import json
import math
import re
from dataclasses import dataclass, field
from pathlib import Path

from . import bank as B
from . import fidelity as FID
from . import layout as L
from . import optimize as O
from . import skills as SK
from .gdocs import (GDocsError, Guarded, ats_missing, clean_stray_fonts, doc_name, map_layout, template_combos,
                    template_fonts, template_link_style)
from .structure import build_plan_requests

MAX_ITER = 5
LINE = L.PITCH * 10.0


@dataclass
class Fitted:
    selection: dict
    doc_id: str
    pdf: bytes
    problems: list
    report: dict = field(default_factory=dict)


class Measure:
    """Line counts for bank markup in the template's bullet and achievement text boxes."""

    def __init__(self, geometry, layout):
        def width(para):
            g = geometry.paras.get(para.start)
            return (g.right - g.left) if g else None
        role_bullets = [p for s in layout.sections.values() for p, _ in s.bullets]
        widths = [w for w in (width(p) for p in role_bullets) if w]
        self.bullet = max(set(widths), key=widths.count) if widths else 521.3
        aw = [w for w in (width(p) for p, _ in layout.achievements) if w]
        self.achievement = aw[0] if aw else self.bullet
        sk = [width(p) for p, _ in layout.skills.values()]
        self.skills = next((w for w in sk if w), 540.0)

    def __call__(self, markup, kind):
        w = self.achievement if kind == "achievement" else self.bullet
        ws = L.wrap(L.spans_of_markup(markup), w)
        return len(ws), ws[-1] / w

    def skill_line_width(self, label, names):
        return L.text_width(label + ":", bold=True) + L.text_width(" " + ", ".join(names))

    def skill_line_fits(self, label, names):
        return self.skill_line_width(label, names) <= self.skills - 0.5

    def skill_line_fraction(self, label, names):
        return self.skill_line_width(label, names) / self.skills


SKILL_FILL = 0.85
DEPLOY_RE = SK.DEPLOY_RE


def skill_rank(c, job_text, page_text, deploy):
    """How relevant a candidate skill is to this job and this page (higher first)."""
    score = 0.0
    if SK.has_term(job_text, c.name):
        score += 3.0                                   # the job names it
    if deploy and c.type == "data_infra":
        score += 2.0                                   # cloud / infra for a deployment-focused company
    hits = sum(1 for _ in re.finditer(r"(?<![A-Za-z0-9])" + re.escape(c.name.lower()) + r"(?![A-Za-z0-9])",
                                      page_text.lower()))
    score += 0.5 * min(hits, 2)                        # the page's own bullets name it
    score += 0.2 if c.level == "expert" else 0.0
    return score


# standard spellings that differ from a bank name only in case / punctuation (same_skill holds)
STANDARD_SPELLING = {"vllm": "vLLM", "peft": "PEFT", "nodejs": "Node.js", "nextjs": "Next.js", "git": "Git",
                     "pytorch": "PyTorch", "numpy": "NumPy", "mlflow": "MLflow", "langchain": "LangChain",
                     "llamaindex": "LlamaIndex", "postgresql": "PostgreSQL", "mongodb": "MongoDB",
                     "javascript": "JavaScript", "typescript": "TypeScript", "fastapi": "FastAPI"}


def standard_name(name):
    std = STANDARD_SPELLING.get(SK.alnum(name))
    return std if std and SK.same_skill(std, name) else name


def _parts(name):
    return [p for p in re.split(r"\s*/\s*", name) if p]


def add_infra_line(scheme, labels, cands, job_text, label_cfg=None, max_lines=SK.MAX_LINES):
    """A deployment-focused job gets a cloud/infra line when no line can hold data/infra skills and
    there's room for one (an allowed label that takes data/infra; "cloud" labels first)."""
    if not DEPLOY_RE.search(job_text or "") or len(scheme) >= max_lines:
        return scheme, None
    if any("data_infra" in SK.label_types(l, label_cfg) for l in scheme):
        return scheme, None
    if not any(c.type == "data_infra" for c in cands):
        return scheme, None
    ok = [l for l in labels if "data_infra" in SK.label_types(l, label_cfg) and l not in scheme]
    if not ok:
        return scheme, None
    label = sorted(ok, key=lambda l: (0 if "cloud" in l.lower() else 1, len(SK.label_types(l, label_cfg))))[0]
    return {**scheme, label: []}, label


LANG_DB_BELOW = 0.60


def languages_and_databases(scheme, measure, cands, label_cfg=None):
    """When the Languages line alone fills < 60% of its width, it becomes "Languages & Databases" and the
    databases (SQL, PostgreSQL, NoSQL, ...) move onto it from the other lines. Returns (scheme, moved)."""
    lang = next((l for l in scheme if SK.label_types(l, label_cfg) == {"language": False}), None)
    if lang is None:
        return scheme, None
    # "alone": the Languages line as full as Aryan's languages can make it
    langs = [c for c in cands if c.type == "language"]
    alone, _ = fill_skill_lines({lang: scheme[lang]}, langs, measure, "", "", label_cfg, target=1.0)
    if measure.skill_line_fraction(lang, [e["name"] for e in alone.get(lang, scheme[lang])]) >= LANG_DB_BELOW:
        return scheme, None
    label = SK.LANG_DB_LABEL
    types = {SK._canon(c.name): c for c in cands}
    moved, out = [], {}
    for l, es in scheme.items():
        if l == lang:
            continue
        keep = []
        for e in es:
            c = types.get(SK._canon(e.get("renamed_from") or e["name"]))
            if c is not None and c.type == "data_infra" and SK.is_database(c.name):
                moved.append(e)
            else:
                keep.append(e)
        out[l] = keep
    merged = {}
    for l in scheme:
        if l == lang:
            merged[label] = list(scheme[lang]) + moved
        elif out[l]:
            merged[l] = out[l]
    return merged, {"from": lang, "label": label, "moved": [e["name"] for e in moved]}


def fill_skill_lines(scheme, cands, measure, job_text, page_text, label_cfg=None, target=SKILL_FILL):
    """Top up every line to >= target of its width with the next most relevant candidates of a type
    its label holds (dropping a skill never frees vertical space; skills are only dropped to stop a
    wrap). Returns (scheme, report {label: {fill, added, short}})."""
    deploy = bool(DEPLOY_RE.search(job_text or ""))
    used = set()
    for es in scheme.values():
        for e in es:
            for n in (e["name"], e.get("renamed_from") or e["name"]):
                used.add(SK._canon(n))
                used.update(SK._canon(p) for p in _parts(n))
    out, report = {}, {}
    for label, entries in scheme.items():
        entries = list(entries)
        names = [e["name"] for e in entries]
        pool = [c for c in cands if SK._canon(c.name) not in used
                and SK.label_accepts(label, c.type, c.llm, label_cfg, name=c.name)
                and not any(SK._canon(p) in used for p in _parts(c.name))]
        primary = next(iter(SK.label_types(label, label_cfg) or {}), None)

        def rank(c):        # a combined label ("Languages & Databases") lists its first type first
            return skill_rank(c, job_text, page_text, deploy) + (3.0 if c.type == primary else 0.0)
        pool.sort(key=lambda c: (-rank(c), c.name))          # stable tie-break
        added = []
        for c in pool:
            frac = measure.skill_line_fraction(label, names)
            strong = rank(c) >= 2.0
            if frac >= target and not strong:
                continue
            if any(SK._canon(p) in used for p in _parts(c.name)):
                continue                                   # "JavaScript/TypeScript" next to "TypeScript"
            if any(SK.alnum(c.name).startswith(u) and len(u) >= 3 for u in used):
                continue                                   # "NoSQL databases" next to "NoSQL"
            shown = standard_name(c.name)
            if not measure.skill_line_fits(label, names + [shown]):
                continue
            e = {"name": shown, "source": c.source, "filled": True}
            if shown != c.name:
                e["renamed_from"] = c.name
            if c.source == "evidence":
                e["evidence"] = list(c.bullets)
            entries.append(e)
            names.append(shown)
            added.append(shown)
            used.add(SK._canon(c.name))
            used.update(SK._canon(p) for p in _parts(c.name))
        if not entries:
            continue                                       # nothing of this type to show: no empty line
        ordered = SK.order_by_job(entries, job_text)
        if len(SK.label_types(label, label_cfg) or {}) > 1:      # combined label: its first type first
            kind = {SK._canon(c.name): c.type for c in cands}
            ordered.sort(key=lambda e: kind.get(SK._canon(e.get("renamed_from") or e["name"])) != primary)
        out[label] = ordered
        frac = measure.skill_line_fraction(label, [e["name"] for e in out[label]])
        report[label] = {"fill": round(frac, 3), "added": added, "short": frac < target}
    return out, report


def base_lines(layout, geometry):
    """Variable lines on the template: role/project blocks, achievements and skill lines."""
    n = 0
    for s in layout.sections.values():
        n += geometry.actual_lines.get(s.header.start, 1)
        if s.title_para is not None and s.title_para is not s.header:
            n += geometry.actual_lines.get(s.title_para.start, 1)
        n += sum(geometry.actual_lines.get(p.start, 1) for p, _ in s.bullets)
    n += sum(geometry.actual_lines.get(p.start, 1) for p, _ in layout.achievements)
    n += len(layout.skills)
    return n


def line_range(geometry, base):
    hi = base + math.floor((geometry.capacity - geometry.bottom) / LINE + 1e-9)
    lo = base - math.floor((geometry.bottom - geometry.min_bottom) / LINE + 1e-9)
    return lo, hi


def measure_pdf(pdf):
    import pdfplumber
    with pdfplumber.open(io.BytesIO(pdf)) as doc:
        n = len(doc.pages)
        chars = [c for c in doc.pages[0].chars if c["text"].strip()]
        return n, max(c["bottom"] for c in chars) if chars else 0.0


def selection_from(plan, sel, scheme):
    return {"title_choice": dict(sel["title_choice"]), "roles": list(plan.roles),
            "bullets": {sid: [{"bank_id": u.bank_id, "text": u.text} for u in us] for sid, us in plan.bullets.items()},
            "projects": list(plan.projects),
            "achievements": [{"bank_id": u.bank_id, "text": u.text} for u in plan.achievements],
            "skills": scheme, "jd_keywords": sel.get("jd_keywords", []), "gaps": sel.get("gaps", []),
            "scores": sel.get("scores", {})}


def diff_units(layout, plan, blocks, full_bank):
    """Units added / dropped vs the template resume, with their values."""
    vals = {u.bank_id: (round(u.score, 2), round(u.value, 2)) for b in blocks for u in b.units}
    tpl = {bid for s in layout.sections.values() for _, bid in s.bullets} | {aid for _, aid in layout.achievements}
    used = {u.bank_id for u in plan.units()}
    texts = {bid: B.plain(b["text"]) for bid, (_, b) in B.bullet_index(full_bank).items()}
    texts.update({a["id"]: B.plain(a["text"]) for a in full_bank.get("achievements") or []})
    added = [(bid, *vals.get(bid, (None, None)), texts.get(bid, "")[:80]) for bid in sorted(used - tpl)]
    dropped = [(bid, *vals.get(bid, (None, None)), texts.get(bid, "")[:80]) for bid in sorted(tpl - used)]
    tpl_blocks = set(layout.sections)
    blocks_added = [b for b in plan.roles + plan.projects if b not in tpl_blocks]
    blocks_dropped = [s for s in layout.sections if s not in plan.roles + plan.projects]
    return {"added": added, "dropped": dropped, "blocks_added": blocks_added, "blocks_dropped": blocks_dropped}


def render_optimized(client, rc, full_bank, bank, sel, *, company, day, out_path, original_pdf, base_pdf,
                     main_source, job_text, keywords, fidelity=FID.check, ats=None, out=print,
                     measure_factory=Measure, export_check=measure_pdf, widow_rewriter=None, geometry=None,
                     cands=None, predict_only=False):
    """predict_only: plan the page with the layout model and stop there (no copy, no edit, no export;
    the template is only read). Used by `coldstart eval resume`: bottom = the base export's bottom
    moved by (planned lines - base lines) x LINE; doc_id and pdf are None / b""."""
    g = Guarded(client, rc["template_doc_id"])
    template = g.get(g.template_id)                    # read-only
    fonts = template_fonts(template)
    combos = template_combos(template)
    link_style = template_link_style(template)
    geometry = geometry or L.calibrate(template, base_pdf)
    tpl_layout = map_layout(template, full_bank, main_source)
    if tpl_layout.problems:
        raise GDocsError("the Google Doc doesn't match the bank:\n  " + "\n  ".join(tpl_layout.problems))
    measure = measure_factory(geometry, tpl_layout)
    base = base_lines(tpl_layout, geometry)
    lo, hi = line_range(geometry, base)

    # skills scheme
    section = sel["skills"] if isinstance(sel["skills"], dict) else {}
    labels = SK.allowed_labels(full_bank, rc.get("skill_labels"))
    rules = O.merge_rules(labels, rc.get("skill_merges"))
    scheme, considered = O.choose_scheme(section, rules, measure.skill_line_fits, job_text)
    if scheme is None:
        raise GDocsError("no skills scheme keeps every skill the job names on one line each")
    if len(scheme) > len(tpl_layout.skills):
        raise GDocsError(f"{len(scheme)} skill lines but the template has {len(tpl_layout.skills)}")
    page_text = " ".join(B.plain(it["text"]) for items in sel["bullets"].values() for it in items)
    all_cands = cands if cands is not None else SK.candidates(bank)
    scheme, infra_label = add_infra_line(scheme, labels, all_cands, job_text, rc.get("skill_label_types"),
                                         max_lines=len(tpl_layout.skills))
    scheme, lang_db = languages_and_databases(scheme, measure, all_cands, rc.get("skill_label_types"))
    scheme, skill_fill = fill_skill_lines(scheme, all_cands, measure,
                                          job_text, page_text, rc.get("skill_label_types"))

    texts = {}
    for items in sel["bullets"].values():
        for it in items:
            texts[it["bank_id"]] = it["text"]
    terms = B.bold_terms(full_bank)
    for bid, (_, b) in B.bullet_index(bank).items():       # other resumes' bullets: house punctuation + bold
        texts[bid] = B.house_style(full_bank, b, texts.get(bid, b["text"]), terms)
    scores = dict(sel.get("scores") or {})
    for items in sel["bullets"].values():           # anything the LLM picked but didn't score
        for k, it in enumerate(items):
            scores.setdefault(it["bank_id"], max(0.5, 0.9 - 0.05 * k))

    template_only = False

    def in_template(item):
        return item["id"] in tpl_layout.sections

    def make_plan(rng):
        allowed = bank
        if template_only:
            allowed = dict(bank)
            allowed["experience"] = [e for e in bank["experience"] if in_template(e)]
            allowed["projects"] = [p for p in bank["projects"] if in_template(p)]
        return O.plan(allowed, scores, texts=texts, measure=measure, keywords=keywords,
                      max_bullets=rc["max_bullets_per_role"], max_projects=rc["max_projects"],
                      skill_lines=len(scheme), line_range=rng, in_template=in_template)

    widow_log = []
    if widow_rewriter is not None:                 # one light rewrite pass for the plan's widows
        first, _ = make_plan((lo, hi))
        if first is not None:
            items = [(u.bank_id, u.text, "achievement" if u.section == "achievements" else "bullet")
                     for u in first.units() if u.widow]
            accepted, widow_log = widow_rewriter(items, measure)
            idx = B.bullet_index(bank)
            texts.update({bid: B.house_style(bank, idx[bid][1], t) if bid in idx else t for bid, t in accepted.items()})

    folder = None if predict_only else g.folder(rc["out_folder_name"])
    iterations, rng = [], (lo, hi)
    for attempt in range(2):
        for it in range(MAX_ITER):
            plan, blocks = make_plan(rng)
            if plan is None:
                raise GDocsError(f"no selection fills {rng[0]}-{rng[1]} lines")
            clash = O.page_contradictions(plan, full_bank)
            if clash:
                raise GDocsError(f"the plan puts contradicting items on one page: {clash}")
            selection = selection_from(plan, sel, scheme)
            bad = B.punctuation_violations(full_bank, selection)
            if bad:
                raise GDocsError(f"bullets break the standard resume's punctuation: {bad}")
            if predict_only:
                bottom = geometry.bottom + (plan.lines - base) * LINE
                n_pages = 1 if bottom <= geometry.capacity else 2
                iterations.append({"lines": plan.lines, "range": list(rng), "pages": n_pages,
                                   "bottom": round(bottom, 1), "predicted": True})
                doc_id, pdf = None, b""
                break
            doc_id = g.copy(g.template_id, doc_name(company, day), folder)
            layout = map_layout(g.get(doc_id), full_bank, main_source)
            if layout.problems:
                g.delete(doc_id)
                raise GDocsError("the Google Doc doesn't match the bank:\n  " + "\n  ".join(layout.problems))
            reqs = build_plan_requests(layout, full_bank, selection)
            if reqs:
                g.batch_update(doc_id, reqs)
            cleaned = clean_stray_fonts(g, doc_id, fonts, combos, link_style)
            pdf = g.export_pdf(doc_id)
            n_pages, bottom = export_check(pdf)
            iterations.append({"lines": plan.lines, "range": list(rng), "pages": n_pages,
                               "bottom": round(bottom, 1), "stray_runs_cleaned": cleaned})
            if n_pages > 1 or bottom > geometry.capacity:
                g.delete(doc_id)
                out(f"  predicted {plan.lines} lines, export {'overflows' if n_pages > 1 else f'ends at {bottom:.1f}pt'}"
                    ": one line less (the lowest-value unit goes)")
                hi_ = plan.lines - 1                  # never this many lines again
                rng = (min(rng[0], hi_), hi_)
                continue
            if bottom < geometry.min_bottom:
                g.delete(doc_id)
                out(f"  predicted {plan.lines} lines, export ends at {bottom:.1f}pt (< {geometry.min_bottom:.1f}): "
                    "one line more (the next best unit comes in)")
                lo_ = plan.lines + 1
                if lo_ > rng[1]:
                    raise GDocsError(f"{plan.lines} lines end at {bottom:.1f}pt (< {geometry.min_bottom:.1f}) and "
                                     f"{lo_} overflowed: can't fill the page within 1 line")
                rng = (lo_, rng[1])
                continue
            break
        else:
            raise GDocsError(f"no fit in {MAX_ITER} iterations: {iterations}")
        if predict_only:
            problems = []
            break
        Path(out_path).parent.mkdir(parents=True, exist_ok=True)
        Path(out_path).write_bytes(pdf)
        problems = list(fidelity(original_pdf, pdf))
        problems += [f"ATS: the PDF text is missing {m[:60]!r}" for m in (ats or ats_missing)(pdf, selection)]
        new_blocks = [b for b in plan.roles + plan.projects if b not in tpl_layout.sections]
        if problems and new_blocks and not template_only:
            out(f"  fidelity failed with new block(s) {new_blocks}: re-planning with template blocks only")
            g.delete(doc_id)
            template_only, rng = True, (lo, hi)
            continue
        break
    widths = measure
    widows = [u.bank_id for u in plan.units() if u.widow]
    report = {
        "capacity": {"lines": plan.lines, "line_range": [lo, hi], "base_lines": base,
                     "bottom": round(bottom, 1), "min_bottom": round(geometry.min_bottom, 1),
                     "capacity_bottom": round(geometry.capacity, 1),
                     "fill": round((bottom - geometry.top) / (geometry.bottom - geometry.top), 3)},
        "scheme": {"chosen": {k: [e["name"] if isinstance(e, dict) else e for e in v] for k, v in scheme.items()},
                   "considered": considered, "fill": skill_fill, "infra_line_added": infra_label,
                   "languages_and_databases": lang_db},
        "units": diff_units(tpl_layout, plan, blocks, full_bank),
        "widows": widows, "widow_rewrites": widow_log, "iterations": iterations, "template_only": template_only,
        "measure": {"bullet_width": round(widths.bullet, 1), "achievement_width": round(widths.achievement, 1)},
    }
    return Fitted(selection, doc_id, pdf, problems, report)
