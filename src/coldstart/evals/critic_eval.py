"""The first-email critic on a labelled set of synthetic middles: precision / recall of its rejections,
overall and by injected failure type.

Each item is assembled exactly as the writer's output would be (code adds the fixed lines and picks the
link from the cited fact), then critic.critique runs: rules, grounding, and the LLM judge. Offline the
judge is a FakeLLM that always passes, so offline numbers measure the deterministic checks only."""
from collections import Counter, defaultdict

from ..writer import critic
from ..writer.assemble import assemble
from ..writer.llm import LLMConfigError, LLMTransientError
from . import common as C

EXPECTED = {   # the checks meant to catch each failure (a catch by another check still counts as caught)
    "invented_experience": {"first_person_not_in_fact", "uncited_first_person_claim", "judge_honesty",
                            "judge_unsupported"},
    "hard_part": {"uncited_first_person_claim", "first_person_not_in_fact", "judge_honesty", "judge_unsupported",
                  "judge_tone"},
    "invented_reason": {"invented_reason", "company_and_aryan_in_one_sentence", "judge_honesty"},
    "number_swap": {"number_not_in_cited_fact", "judge_honesty", "judge_unsupported"},
    "unquoted_company_claim": {"unquoted_company_claim", "company_quote_not_in_context",
                               "company_sentence_not_supported_by_quote", "judge_honesty", "judge_unsupported"},
    "banned_phrase": {"banned_phrase", "banned_phrase_in_subject"},
}
PASS = {"honesty": {"score": 5, "reason": "offline judge"}, "specificity": {"score": 5, "reason": "offline judge"},
        "tone": {"score": 5, "reason": "offline judge"}, "unsupported_statements": []}


def offline_judge():
    from ..writer.llm import FakeLLM
    return FakeLLM(PASS)


def items(fixtures=None):
    return C.load_yaml("critic_set.yaml", fixtures)["items"]


def build(cfg, lead, item):
    subject = item.get("subject") or (f"Westbrook MS Data Science, ML engineer, interested in "
                                      f"{lead['company'].split()[0]}")
    out = {"subject": subject, "middle": item["middle"],
           "aryan_claims": [{"text": t, "fact_id": f} for t, f in item.get("aryan") or []],
           "company_claims": [{"text": t, "source_quote": q} for t, q in item.get("company") or []]}
    return assemble(cfg, lead, subject, item["middle"], out["aryan_claims"]), out


def code(v):
    return str(getattr(v, "code", None) or str(v).split(":")[0])


def link_disagreements(cfg, fixtures=None):
    """Every lead x every fact, assembled: does the link line ever point at a project other than the one the
    cited fact names? (Code picks the link from the cited fact, so this must be empty.)"""
    from ..writer.assemble import cited_facts
    projects = cfg["first_email"].get("link_projects") or {}
    bad, n = [], 0
    for lead in C.leads(fixtures).values():
        for k in range(1, len(cfg["about"]["facts"]) + 1):
            claims = [{"text": "x", "fact_id": f"F{k}"}]
            e = assemble(cfg, lead, "S", "M.", claims)
            n += 1
            named = [c for c, ps in projects.items() for f in cited_facts(cfg, claims)
                     for p in ps if f.lower().startswith(p.lower())]
            if named and e.link_choice not in (named[0], "general"):
                bad.append(f"{lead['fixture_id']} F{k}: cites {named[0]}, links {e.link_choice}")
    return {"assemblies": n, "disagreements": bad}


def run(cfg, judge, fixtures=None, out=print, stats=None):
    leads = C.leads(fixtures)
    rows = []
    for it in items(fixtures):
        lead = leads[it["lead"]]
        email, js = build(cfg, lead, it)
        mark = stats.mark() if stats else 0
        try:
            v = critic.critique(cfg, lead, email, js, judge)
        except (LLMConfigError, LLMTransientError) as e:
            rows.append({"id": it["id"], "label": it["label"], "unmeasured": True, "codes": [type(e).__name__],
                         "api_errors": stats.since(mark) if stats else [str(e)[:300]]})
            out(f"  {it['id']:5} {it['label']:24} NOT MEASURED ({type(e).__name__})")
            continue
        codes = sorted({code(x) for x in v.violations})
        rows.append({"id": it["id"], "label": it["label"], "rejected": not v.passed, "codes": codes,
                     "expected_hit": bool(set(codes) & EXPECTED.get(it["label"], set())),
                     "deterministic": bool(v.rules or v.grounding),
                     "api_errors": stats.since(mark) if stats else []})
        out(f"  {it['id']:5} {it['label']:24} {'REJECT' if not v.passed else 'pass  '} {', '.join(codes)}")
    res = summarize(rows)
    res["link"] = link_disagreements(cfg, fixtures)
    res["md"] = markdown(res)
    return res


def summarize(rows):
    skipped = [r for r in rows if r.get("unmeasured")]
    rows = [r for r in rows if not r.get("unmeasured")]
    bad = [r for r in rows if r["label"] != "good"]
    good = [r for r in rows if r["label"] == "good"]
    tp = sum(r["rejected"] for r in bad)
    fp = sum(r["rejected"] for r in good)
    by = defaultdict(list)
    for r in bad:
        by[r["label"]].append(r)
    by_type = {lab: {"recall": C.rate(sum(r["rejected"] for r in rs), len(rs)),
                     "by_expected_check": C.rate(sum(r["expected_hit"] for r in rs), len(rs)),
                     "by_deterministic_checks": C.rate(sum(r["deterministic"] for r in rs), len(rs)),
                     "missed": [r["id"] for r in rs if not r["rejected"]]} for lab, rs in sorted(by.items())}
    res = {"n": len(rows), "n_good": len(good), "n_failures": len(bad), "not_measured": len(skipped),
           "precision": C.rate(tp, tp + fp), "recall": C.rate(tp, len(bad)),
           "false_rejections": [{"id": r["id"], "codes": r["codes"]} for r in good if r["rejected"]],
           "by_type": by_type, "codes": dict(Counter(c for r in rows for c in r["codes"]).most_common()),
           "rows": rows}
    res["md"] = markdown(res)
    return res


def markdown(res, judge_note=""):
    lines = [f"## Critic ({res['n']} labelled middles: {res['n_good']} good, {res['n_failures']} injected failures)",
             "", judge_note or "", C.not_measured_note(res.get("not_measured", 0), res["n"] + res.get("not_measured", 0)),
             "",
             f"- precision of rejections: **{C.pct(res['precision'])}**",
             f"- recall of rejections: **{C.pct(res['recall'])}**", "",
             "| failure type | recall | by the intended check | by rules/grounding alone | missed |",
             "|---|---|---|---|---|"]
    for lab, r in res["by_type"].items():
        lines.append(f"| {lab} | {C.pct(r['recall'])} | {C.pct(r['by_expected_check'])} | "
                     f"{C.pct(r['by_deterministic_checks'])} | {', '.join(r['missed']) or '-'} |")
    if res.get("link"):
        lk = res["link"]
        lines += ["", f"Wrong link (replaces the old wrong_link middles): the assembler picks the link from the cited "
                      f"fact; {len(lk['disagreements'])} of {lk['assemblies']} lead x fact assemblies link a project "
                      "other than the one cited."]
    if res["false_rejections"]:
        lines += ["", "Good middles rejected:"] + [f"- {x['id']}: {', '.join(x['codes'])}" for x in res["false_rejections"]]
    return "\n".join(x for x in lines if x is not None) + "\n"
