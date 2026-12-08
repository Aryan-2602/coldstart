"""Inbound message classification on labelled synthetic messages: accuracy overall and per label,
plus the confusion pairs. Real mode uses the sync's own Gemini classifier (gemini_classifier);
offline, a classifier that never answers, so only the header / sender rules are measured."""
import base64
from collections import Counter

from ..gmail.watcher import classify_message
from . import common as C

LABELS = ("reply", "auto_reply", "bounce", "interview", "rejection")


def messages(fixtures=None):
    return C.load_yaml("replies.yaml", fixtures)["messages"]


def as_gmail(m):
    hs = [{"name": "From", "value": m["from"]}, {"name": "Subject", "value": m["subject"]}]
    hs += [{"name": k, "value": str(v)} for k, v in (m.get("headers") or {}).items()]
    data = base64.urlsafe_b64encode(m["body"].encode()).decode()
    return {"id": m["id"], "snippet": m["body"][:200],
            "payload": {"headers": hs, "mimeType": "text/plain", "body": {"data": data}}}


def run(classify, fixtures=None, out=print, stats=None):
    rows = []
    for m in messages(fixtures):
        answered = []
        mark = stats.mark() if stats else 0

        def tracked(text):             # the sync's classifier returns None when the API fails
            if stats:
                stats.calls += 1
            r = classify(text)
            answered.append(r is not None)
            return r
        got = classify_message(as_gmail(m), tracked if classify else None)
        rows.append({"id": m["id"], "label": m["label"], "got": got,
                     "unmeasured": bool(classify) and bool(answered) and not answered[-1],
                     "api_errors": stats.since(mark) if stats else []})
        out(f"  {m['id']:3} {m['label']:11} -> {got}{'' if got == m['label'] else '   MISS'}")
    return summarize(rows)


def summarize(rows):
    all_rows = rows
    rows = [r for r in rows if not r.get("unmeasured")]
    n = len(rows)
    res = {"n": n, "not_measured": len(all_rows) - n, "accuracy": C.rate(sum(r["label"] == r["got"] for r in rows), n),
           "by_label": {lab: C.rate(sum(r["got"] == lab for r in rows if r["label"] == lab),
                                    sum(r["label"] == lab for r in rows)) for lab in LABELS},
           "confusions": {f"{a} -> {b}": k for (a, b), k in Counter(
               (r["label"], r["got"]) for r in rows if r["label"] != r["got"]).most_common()},
           "rows": all_rows}
    res["md"] = markdown(res)
    return res


def markdown(res, note=""):
    lines = [f"## Replies ({res['n'] + res.get('not_measured', 0)} labelled synthetic messages)", "", note,
             C.not_measured_note(res.get("not_measured", 0), res["n"] + res.get("not_measured", 0)), "",
             f"- accuracy: **{C.pct(res['accuracy'])}**",
             "- by label: " + ", ".join(f"{k} {C.pct(v)}" for k, v in res["by_label"].items()),
             "- confusions: " + (", ".join(f"{k} ({v})" for k, v in res["confusions"].items()) or "none")]
    return "\n".join(lines) + "\n"
