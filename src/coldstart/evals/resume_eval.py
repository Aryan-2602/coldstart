"""The resume tailor on 5 synthetic job descriptions x N runs: grounding pass rate (the deterministic
selection critic), approval rate (critic + meaning judge), 1-page rate and fill (bottom vs the original's
755.2pt), determinism (the same selection every run) and contradicting items on one page (must be 0).

Real mode: your reviewed bank, the real LLM, and the page planned by the layout model against your
template (`render_optimized(predict_only=True)`: the template is only read; no copy, edit or export).
Offline: the synthetic bank in fixtures/resume_bank.yaml, a FakeLLM selection, and a simple line
estimate instead of the layout model."""
import json
import math

from ..resume import bank as B
from ..resume import skills as SK
from ..resume import tailor as T
from ..resume.contradict import contradictions
from . import common as C

PAGE_BOTTOM = 755.2       # the original's last text bottom (pt); fill is measured against it


def jds(fixtures=None):
    return C.load_yaml("jds.yaml", fixtures)["jds"]


def offline_bank(fixtures=None):
    return C.load_yaml("resume_bank.yaml", fixtures)


def offline_llm(bank):
    """Selection: every role's first 2 bullets and the first 2 projects, unchanged; all bank skills.
    Judge: nothing rewritten, relevance 4."""
    from ..writer.llm import FakeLLM

    def respond(system, user):
        if system.startswith("You tailor"):
            bullets = [{"section_id": e["id"], "bank_id": b["id"], "text": b["text"]}
                       for e in bank["experience"] for b in e["bullets"][:2]]
            bullets += [{"section_id": p["id"], "bank_id": b["id"], "text": b["text"]}
                        for p in bank["projects"][:2] for b in p["bullets"][:1]]
            return {"title_choice": [{"exp_id": e["id"], "title": e["approved_titles"][0]} for e in bank["experience"]],
                    "bullets": bullets, "projects": [p["id"] for p in bank["projects"][:2]],
                    "skills": [{"category": s["category"], "name": s["name"], "source": "bank"} for s in bank["skills"]],
                    "jd_keywords": ["Python"], "gaps": [],
                    "scores": [{"id": b["bank_id"], "score": 0.6} for b in bullets]}
        return {"bullets": [], "renames": [], "relevance": {"score": 4, "reason": "offline judge"}}
    return FakeLLM(respond)


def offline_fit(full_bank, bank, sel, job_text, keywords, cands):
    """A stand-in for the layout model: ~95 characters a bullet line, 11.5pt lines from 36pt."""
    lines = 6 + 2 * len(sel["title_choice"]) + 2 * len(sel["projects"])
    lines += sum(max(1, math.ceil(len(B.plain(it["text"])) / 95)) for its in sel["bullets"].values() for it in its)
    lines += len({s.get("category") for s in sel["skills"]}) if isinstance(sel["skills"], list) else len(sel["skills"])
    bottom = 36 + lines * 11.5
    return {"selection": sel, "pages": 1 if bottom <= PAGE_BOTTOM + 3 else 2, "bottom": round(bottom, 1),
            "fill": round((bottom - 36) / (PAGE_BOTTOM - 36), 3), "estimate": "offline line estimate"}


def real_fit(client, cfg, base_pdf, original, today):
    """The layout model on your template (read-only)."""
    from ..resume import fill as F

    def fit(full_bank, bank, sel, job_text, keywords, cands):
        res = F.render_optimized(client, cfg["resume"], full_bank, bank, sel, company="eval", day=today,
                                 out_path=None, original_pdf=original, base_pdf=base_pdf,
                                 main_source=original.name, job_text=job_text, keywords=keywords, cands=cands,
                                 out=lambda *_: None, predict_only=True)
        cap, it = res.report["capacity"], res.report["iterations"][-1]
        return {"selection": res.selection, "pages": it["pages"], "bottom": cap["bottom"], "fill": cap["fill"],
                "estimate": "layout model"}
    return fit


def page_contradictions(sel, bank):
    """Pairs of selected items (bullets of one section, or achievements) that contradict each other."""
    projects = {p["id"] for p in bank.get("projects") or []}
    groups = [(sid, its) for sid, its in sel["bullets"].items()] + [("achievements", sel.get("achievements") or [])]
    out = []
    for sid, its in groups:
        for i, a in enumerate(its):
            for b in its[i + 1:]:
                if contradictions(B.plain(a["text"]), B.plain(b["text"]), same_project=sid in projects):
                    out.append((a["bank_id"], b["bank_id"]))
    return out


def canonical(sel):
    skills = sel["skills"]
    if isinstance(skills, dict):
        skills = {k: [e["name"] if isinstance(e, dict) else e for e in v] for k, v in skills.items()}
    else:
        skills = sorted(f"{s.get('category')}:{s.get('name')}" for s in skills)
    return json.dumps({"titles": sel["title_choice"], "projects": sel["projects"], "skills": skills,
                       "bullets": {k: [b["bank_id"] for b in v] for k, v in sel["bullets"].items()}}, sort_keys=True)


def run(cfg, full_bank, bank, llm_factory, fit=None, runs=3, cands=None, fixtures=None, out=print, sleep=None,
        stats=None):
    cands = SK.candidates(bank) if cands is None else cands
    rows = []
    for jd in jds(fixtures):
        lead = {"id": 0, "company": jd["company"], "title": jd["title"], "company_context": ""}
        src = T.source_text(lead, jd["text"])
        for k in range(runs):
            mark = stats.mark() if stats else 0
            model = llm_factory()
            r = T.tailor_lead(cfg, bank, lead, src, model, sleep=sleep, cands=cands)
            final = r.final
            row = {"jd": jd["id"], "run": k + 1, "attempts": len(r.attempts), "status": final.status,
                   "unmeasured": final.status == "error",
                   "grounded": bool(final.verdict) and not final.verdict.selection,
                   "approved": r.approved, "codes": sorted({str(v).split(":")[0] for v in final.violations}),
                   "gaps": (final.gaps or {}).get("missing", []) if final.gaps else []}
            sel = final.selection
            if r.approved and fit is not None:
                try:
                    f = fit(full_bank, bank, sel, src, (final.gaps or {}).get("keywords", []), cands)
                    sel = f["selection"]
                    row.update(pages=f["pages"], bottom=f["bottom"], fill=f["fill"], estimate=f["estimate"])
                except Exception as e:
                    row.update(pages=None, fit_error=f"{type(e).__name__}: {str(e)[:200]}")
            if sel:
                row["contradictions"] = page_contradictions(sel, full_bank)
                row["selection"] = canonical(sel)
            row["api_errors"] = stats.since(mark) if stats else []
            rows.append(row)
            out(f"  {jd['id']} run {k + 1}: {final.status}"
                + (f", {row.get('pages')} page(s), fill {row.get('fill')}" if "pages" in row else "")
                + (f" ({', '.join(row['codes'])})" if row["codes"] else "")
                + (f" fit error: {row['fit_error']}" if row.get("fit_error") else ""))
    return summarize(rows, runs)


def summarize(rows, runs):
    all_rows = rows
    rows = [r for r in rows if not r.get("unmeasured")]
    n = len(rows)
    by_jd = {}
    for r in rows:
        by_jd.setdefault(r["jd"], []).append(r)
    fitted = [r for r in rows if r.get("pages") is not None]
    same = [k for k, rs in by_jd.items() if len({r.get("selection") for r in rs}) == 1 and rs[0].get("selection")]
    from collections import Counter
    res = {"jds": len({r["jd"] for r in all_rows}), "runs": runs, "n": n, "not_measured": len(all_rows) - n,
           "grounding_pass": C.rate(sum(r["grounded"] for r in rows), n),
           "approved": C.rate(sum(r["approved"] for r in rows), n),
           "one_page": C.rate(sum(r["pages"] == 1 for r in fitted), len(fitted)),
           "fit_errors": [{"jd": r["jd"], "run": r["run"], "error": r["fit_error"]} for r in rows if r.get("fit_error")],
           "fill": {"mean": C.mean([r["fill"] for r in fitted]), "min": min((r["fill"] for r in fitted), default=None),
                    "bottom_mean": C.mean([r["bottom"] for r in fitted]), "page_bottom": PAGE_BOTTOM,
                    "estimate": fitted[0]["estimate"] if fitted else None},
           "deterministic": C.rate(len(same), len(by_jd)),
           "nondeterministic_jds": sorted(set(by_jd) - set(same)),
           "contradictions_on_page": sum(len(r.get("contradictions") or []) for r in rows),
           "violation_codes": dict(Counter(c for r in rows for c in r["codes"]).most_common(10)),
           "gaps": dict(Counter(g for r in rows for g in r["gaps"]).most_common(10)),
           "rows": [{k: v for k, v in r.items() if k != "selection"} for r in all_rows]}
    res["md"] = markdown(res)
    return res


def markdown(res, note=""):
    f = res["fill"]
    lines = [f"## Resume ({res['jds']} synthetic job descriptions x {res['runs']} runs)", "", note, "",
             C.not_measured_note(res.get("not_measured", 0), res["n"] + res.get("not_measured", 0)),
             f"- grounding pass rate (deterministic selection critic, final attempt): **{C.pct(res['grounding_pass'])}**",
             f"- approved (critic + meaning judge): **{C.pct(res['approved'])}**",
             f"- 1-page rate: **{C.pct(res['one_page'])}** ({f['estimate'] or 'no page fitted'})",
             f"- fill: mean {f['mean']}, min {f['min']}; mean bottom {f['bottom_mean']}pt vs {f['page_bottom']}pt",
             f"- determinism (identical selection in every run): **{C.pct(res['deterministic'])}**"
             + (f"; differs: {', '.join(res['nondeterministic_jds'])}" if res["nondeterministic_jds"] else ""),
             f"- contradicting items on one page: **{res['contradictions_on_page']}**",
             f"- most frequent violations: " + (", ".join(f"{k} ({v})" for k, v in res["violation_codes"].items())
                                                 or "none")]
    if res["fit_errors"]:
        lines += [f"- page planning failed {len(res['fit_errors'])}x: {res['fit_errors'][0]['error']}"]
    return "\n".join(lines) + "\n"
