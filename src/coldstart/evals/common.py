"""Shared eval plumbing: fixtures, the synthetic eval config, small stats, and the results files."""
import json
import math
import os
import statistics
from datetime import date
from pathlib import Path

from .. import config

ROOT = Path(os.environ.get("COLDSTART_EVALS_DIR") or Path(__file__).resolve().parents[3] / "evals")
FIXTURES = ROOT / "fixtures"
RESULTS = ROOT / "results"


def load_yaml(name, fixtures=None):
    import yaml
    return yaml.safe_load((Path(fixtures or FIXTURES) / name).read_text())


def eval_config(real_cfg=None, fixtures=None):
    """The synthetic candidate (facts, fixed lines, link projects) on top of your config's rules
    (style, word limits, llm settings). Nothing real about the candidate or leads is used."""
    cand = load_yaml("candidate.yaml", fixtures)
    base = real_cfg or config.merge({})
    over = {"about": cand["about"], "first_email": {**base["first_email"], **cand["first_email"]},
            "style": base["style"], "llm": base["llm"], "resume": base["resume"], "sourcing": base["sourcing"]}
    return config.merge(over)


def leads(fixtures=None):
    out = {}
    for i, l in enumerate(load_yaml("leads.yaml", fixtures)["leads"], 1):
        out[l["id"]] = {**l, "id": i, "fixture_id": l["id"], "role": None}
    return out


def not_measured_note(k, n):
    """A line for runs the API never answered (quota, outage): they are left out of every rate."""
    if not k:
        return ""
    head = "**INVALID: most runs were not measured.** " if k * 2 > n else ""
    return f"{head}{k} of {n} runs not measured (the LLM API was unavailable, e.g. quota); left out of the rates."


def mean(xs):
    xs = [x for x in xs if x is not None]
    return round(statistics.fmean(xs), 4) if xs else None


def stdev(xs):
    xs = [x for x in xs if x is not None]
    return round(statistics.pstdev(xs), 4) if len(xs) > 1 else 0.0


def rate(k, n):
    return {"rate": round(k / n, 4) if n else None, "k": k, "n": n}


def pct(r):
    if not r or r.get("rate") is None:
        return f"n/a (n={r.get('n', 0) if r else 0})"
    return f"{r['rate']:.0%} ({r['k']}/{r['n']})"


def auc(scores, labels):
    """Area under the ROC curve (Mann-Whitney U, ties count half); None without both classes."""
    pos = [s for s, y in zip(scores, labels) if y]
    neg = [s for s, y in zip(scores, labels) if not y]
    if not pos or not neg:
        return None
    wins = sum(1.0 if p > q else 0.5 if p == q else 0.0 for p in pos for q in neg)
    return round(wins / (len(pos) * len(neg)), 4)


def precision_at(scores, labels, k):
    ranked = sorted(zip(scores, labels), key=lambda x: -x[0])[:k]
    return rate(sum(1 for _, y in ranked if y), len(ranked))


def clean(x):
    """JSON-safe (NaN -> None)."""
    return json.loads(json.dumps(x, default=str).replace("NaN", "null"))


def write_results(results, *, day=None, out_dir=None, header="", suffix=""):
    """evals/results/<date><suffix>.md + .json. Several valid runs on one day overwrite that day's files;
    an invalid run (suffix "-invalid") never touches them."""
    out_dir = Path(out_dir or RESULTS)
    out_dir.mkdir(parents=True, exist_ok=True)
    day = (day or date.today()).isoformat()
    md = [f"# Coldstart evals – {day}", ""] + ([header, ""] if header else [])
    for name, r in results.items():
        md.append(r.get("md") or f"## {name}\n\n(no output)\n")
    (out_dir / f"{day}{suffix}.md").write_text("\n".join(md).rstrip() + "\n")
    data = {name: {k: v for k, v in r.items() if k != "md"} for name, r in results.items()}
    (out_dir / f"{day}{suffix}.json").write_text(json.dumps(clean({"date": day, **data}), indent=2,
                                                               ensure_ascii=False) + "\n")
    return out_dir / f"{day}{suffix}.md", out_dir / f"{day}{suffix}.json"


def isnan(x):
    return isinstance(x, float) and math.isnan(x)


# ---- LLM call accounting: which calls the API never answered, and why ---------------------------------

def api_error_of(e):
    """{code, status, message} of an API failure (google-genai ClientError/ServerError, HTTP, network);
    None for anything that isn't the API refusing or failing (e.g. a content/parse error)."""
    from ..writer.llm import LLMConfigError, LLMTransientError, is_transient
    cause = e.__cause__ if isinstance(e, (LLMConfigError, LLMTransientError)) and e.__cause__ else e
    if not (is_transient(cause) or getattr(cause, "code", None) or isinstance(e, LLMConfigError)):
        return None
    msg = getattr(cause, "message", None) or str(cause)
    return {"code": getattr(cause, "code", None), "status": getattr(cause, "status", None),
            "message": " ".join(str(msg).split())[:300]}


def error_text(err):
    head = " ".join(str(x) for x in (err.get("code"), err.get("status")) if x)
    return f"{head}: {err.get('message', '')}" if head else err.get("message", "")


class CallStats:
    """Every LLM call a suite makes and every API error among them."""

    def __init__(self):
        self.calls, self.errors = 0, []

    def mark(self):
        return len(self.errors)

    def since(self, mark):
        return self.errors[mark:]


class Recorder:
    """Wraps a model: counts calls into a CallStats and records API errors (then re-raises)."""

    def __init__(self, llm, stats):
        self.llm, self.stats = llm, stats

    def complete_json(self, system, user, schema):
        self.stats.calls += 1
        try:
            return self.llm.complete_json(system, user, schema)
        except Exception as e:
            err = api_error_of(e)
            if err:
                self.stats.errors.append(err)
            raise


def invalid_reason(stats):
    """'API unavailable: <most common error>' when more than half the section's LLM calls failed."""
    if not stats or not stats.calls or len(stats.errors) * 2 <= stats.calls:
        return None
    from collections import Counter
    top, _ = Counter(error_text(e) for e in stats.errors).most_common(1)[0]
    return f"API unavailable: {top[:200]}"


def apply_validity(name, res, stats):
    """Attach the call accounting; a section where most calls failed reports no rates, only why."""
    from collections import Counter
    if stats is None:
        return res
    res["llm_calls"], res["llm_failed"] = stats.calls, len(stats.errors)
    res["api_errors"] = [{"error": t, "count": n} for t, n in
                         Counter(error_text(e) for e in stats.errors).most_common(5)]
    reason = invalid_reason(stats)
    if reason:
        keep = ("llm_calls", "llm_failed", "api_errors", "rows", "mode")
        res = {k: v for k, v in res.items() if k in keep}
        res["invalid"] = reason
        res["md"] = (f"## {name.capitalize()}\n\n**INVALID ({reason})**: {res['llm_failed']} of {res['llm_calls']} "
                     "LLM calls failed, so no rates are reported.\n")
    return res
