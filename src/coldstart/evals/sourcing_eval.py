"""Lead scoring against your own labels: evals/fixtures/sourcing_labels.csv (git-ignored) holds ~30 real
roles you labelled good / bad by hand (role text only, no contact data). Reports precision@10 and the
AUC of score vs label. Missing file: skipped with a note (sourcing_labels.example.csv shows the format).

Columns: company, title, location, description, label (good|bad); optional: posted_at, source, startup."""
import csv
from pathlib import Path

from ..sourcing.roles import Role
from ..sourcing.score import location_drop, score_roles, seniority_drop
from . import common as C

LABELS_FILE = "sourcing_labels.csv"


def load(path):
    rows = []
    with open(path, newline="") as f:
        for r in csv.DictReader(f):
            label = (r.get("label") or "").strip().lower()
            if label not in ("good", "bad"):
                continue
            st = (r.get("startup") or "").strip().lower()
            rows.append((Role(company=r["company"].strip(), title=r["title"].strip(),
                              source=(r.get("source") or "ats").strip() or "ats",
                              location=(r.get("location") or "").strip(),
                              description=(r.get("description") or "").strip(),
                              posted_at=(r.get("posted_at") or "").strip(),
                              startup=True if st in ("1", "true", "yes") else False if st in ("0", "false", "no") else None),
                         label == "good"))
    return rows


def run(cfg, llm, bank, path=None, fixtures=None, out=print, today=None):
    path = Path(path or Path(fixtures or C.FIXTURES) / LABELS_FILE)
    if not path.exists():
        shown = f"evals/fixtures/{path.name}"          # no home-directory paths in committed results
        note = (f"skipped: {shown} not found. Label ~30 real roles by hand (role text only, no contact data) in "
                f"that file; see sourcing_labels.example.csv for the columns.")
        return {"skipped": True, "note": note, "md": f"## Sourcing\n\n{note}\n"}
    data = load(path)
    roles, labels = [r for r, _ in data], [y for _, y in data]
    scored = score_roles(llm, roles, bank, cfg, today=today)
    by_role = {id(s.role): s for s in scored}
    rows = []
    for r, y in data:
        s = by_role[id(r)]
        drop = seniority_drop(r.title, cfg["sourcing"].get("seniority_max", "mid")) or location_drop(r)
        rows.append({"company": r.company, "title": r.title, "label": "good" if y else "bad", "score": s.score,
                     "fit_category": s.parts.get("fit_category"), "evidence": s.parts.get("evidence"),
                     "filtered": drop or None})
        out(f"  {s.score:.3f} {'good' if y else 'bad '} {r.company}: {r.title}" + (f" [would be dropped: {drop}]" if drop else ""))
    scores = [r["score"] for r in rows]
    res = {"skipped": False, "n": len(rows), "n_good": sum(labels),
           "precision_at_10": C.precision_at(scores, labels, 10),
           "auc": C.auc(scores, labels),
           "good_dropped_by_filters": [f"{r['company']}: {r['title']} ({r['filtered']})" for r in rows
                                       if r["filtered"] and r["label"] == "good"],
           "rows": rows}
    res["md"] = markdown(res)
    return res


def markdown(res, note=""):
    lines = [f"## Sourcing ({res['n']} hand-labelled roles, {res['n_good']} good)", "", note, "",
             f"- precision@10: **{C.pct(res['precision_at_10'])}**",
             f"- AUC (score vs label): **{res['auc']}**",
             f"- good roles the filters would drop: {len(res['good_dropped_by_filters'])}"]
    lines += [f"  - {x}" for x in res["good_dropped_by_filters"]]
    return "\n".join(lines) + "\n"
