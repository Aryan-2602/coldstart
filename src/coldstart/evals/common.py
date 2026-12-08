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


def write_results(results, *, day=None, out_dir=None, header=""):
    """evals/results/<date>.md + .json. Several runs on one day overwrite that day's files."""
    out_dir = Path(out_dir or RESULTS)
    out_dir.mkdir(parents=True, exist_ok=True)
    day = (day or date.today()).isoformat()
    md = [f"# Coldstart evals – {day}", ""] + ([header, ""] if header else [])
    for name, r in results.items():
        md.append(r.get("md") or f"## {name}\n\n(no output)\n")
    (out_dir / f"{day}.md").write_text("\n".join(md).rstrip() + "\n")
    data = {name: {k: v for k, v in r.items() if k != "md"} for name, r in results.items()}
    (out_dir / f"{day}.json").write_text(json.dumps(clean({"date": day, **data}), indent=2, ensure_ascii=False) + "\n")
    return out_dir / f"{day}.md", out_dir / f"{day}.json"


def isnan(x):
    return isinstance(x, float) and math.isnan(x)
