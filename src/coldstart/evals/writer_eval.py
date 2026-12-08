"""The first-email writer on the 10 synthetic leads x N runs: first-attempt pass rate, final pass rate
(within llm.max_rewrites rewrites), judge score stability across runs, and word counts.

Nothing is stored (write_lead(store=False)); offline, the writer is a FakeLLM that returns each lead's
good middle from critic_set.yaml and the judge always passes."""
import json

from ..style import word_count
from ..writer import write
from . import common as C
from .critic_eval import PASS, items

DIMS = ("honesty", "specificity", "tone")


def offline_llm(fixtures=None):
    """Writer + judge in one fake: the writer gets the lead's good middle, the judge passes."""
    from ..writer.llm import FakeLLM
    good = {}
    leads = C.leads(fixtures)
    for it in items(fixtures):
        if it["label"] == "good" and it["lead"] not in good:
            lead = leads[it["lead"]]
            good[lead["company"]] = {
                "subject": f"Westbrook MS Data Science, ML engineer, interested in {lead['company'].split()[0]}",
                "middle": it["middle"], "aryan_claims": [{"text": t, "fact_id": f} for t, f in it["aryan"]],
                "company_claims": [{"text": t, "source_quote": q} for t, q in it["company"]]}

    def respond(system, user):
        if system.startswith("You write ONLY the subject"):
            company = user.split("\n", 1)[0].removeprefix("COMPANY: ").strip()
            return json.loads(json.dumps(good[company]))
        return PASS
    return FakeLLM(respond)


def run(cfg, writer_factory, runs=3, fixtures=None, out=print, sleep=None, stats=None):
    rows = []
    for fid, lead in C.leads(fixtures).items():
        for k in range(runs):
            mark = stats.mark() if stats else 0
            model = writer_factory()
            r = write.write_lead(None, cfg, lead, model, store=False, sleep=sleep)
            first, final = r.attempts[0], r.final
            judge = (final.verdict.judge or {}) if final.verdict else {}
            scores = {d: (judge.get(d) or {}).get("score") for d in DIMS} if isinstance(judge, dict) else {}
            rows.append({"lead": fid, "run": k + 1, "unmeasured": final.status == "error",
                         "first_pass": first.status == "approved",
                         "final_pass": r.approved, "attempts": len(r.attempts), "status": final.status,
                         "scores": scores, "words": word_count(final.body) if final.body else None,
                         "codes": sorted({str(v).split(":")[0] for a in r.attempts for v in a.violations})})
            rows[-1]["api_errors"] = stats.since(mark) if stats else []
            out(f"  {fid} run {k + 1}: {final.status} after {len(r.attempts)} attempt(s)"
                f"{' (' + ', '.join(rows[-1]['codes']) + ')' if rows[-1]['codes'] else ''}")
    return summarize(rows, runs)


def summarize(rows, runs):
    all_rows = rows
    rows = [r for r in rows if not r.get("unmeasured")]
    n = len(rows)
    per_lead = {}
    for r in rows:
        per_lead.setdefault(r["lead"], []).append(r)
    spread = {d: C.mean([C.stdev([r["scores"].get(d) for r in rs]) for rs in per_lead.values()]) for d in DIMS}
    words = [r["words"] for r in rows if r["final_pass"] and r["words"]]
    from collections import Counter
    res = {"leads": len({r["lead"] for r in all_rows}), "runs": runs, "n": n,
           "not_measured": len(all_rows) - n,
           "first_attempt_pass": C.rate(sum(r["first_pass"] for r in rows), n),
           "final_pass": C.rate(sum(r["final_pass"] for r in rows), n),
           "mean_attempts": C.mean([r["attempts"] for r in rows]),
           "judge_score_stdev_across_runs": spread,
           "judge_score_mean": {d: C.mean([r["scores"].get(d) for r in rows]) for d in DIMS},
           "leads_with_mixed_outcomes": sorted(k for k, rs in per_lead.items()
                                               if len({r["final_pass"] for r in rs}) > 1),
           "words": {"mean": C.mean(words), "min": min(words) if words else None, "max": max(words) if words else None},
           "violation_codes": dict(Counter(c for r in rows for c in r["codes"]).most_common(10)),
           "rows": all_rows}
    res["md"] = markdown(res)
    return res


def markdown(res, note=""):
    sd, mu, w = res["judge_score_stdev_across_runs"], res["judge_score_mean"], res["words"]
    lines = [f"## Writer ({res['leads']} synthetic leads x {res['runs']} runs)", "", note, "",
             C.not_measured_note(res.get("not_measured", 0), res["n"] + res.get("not_measured", 0)),
             f"- first-attempt pass rate: **{C.pct(res['first_attempt_pass'])}**",
             f"- final pass rate (after up to 2 rewrites): **{C.pct(res['final_pass'])}**; "
             f"mean attempts {res['mean_attempts']}",
             "- judge scores, mean (stdev across runs of the same lead): " + ", ".join(
                 f"{d} {mu[d]} ({sd[d]})" for d in DIMS),
             f"- leads whose outcome changed between runs: {', '.join(res['leads_with_mixed_outcomes']) or 'none'}",
             f"- words in passing emails: mean {w['mean']}, range {w['min']}-{w['max']}",
             f"- most frequent violations: " + (", ".join(f"{k} ({v})" for k, v in res["violation_codes"].items())
                                                 or "none")]
    return "\n".join(lines) + "\n"
