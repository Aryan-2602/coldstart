"""Do two bullets from the same role / project pool contradict each other?

Compared on three kinds of claims, after dropping digits that belong to names and versions
(GPT-4, Qwen2.5-0.5B, MobileNetV2, INT8, p50, F1, r=8):
  - metric values: a percentage / multiplier / duration attached to the same measured thing
    ("classification accuracy by 20%" vs "classification accuracy (F1) by 18%")
  - team composition: "team of 8 engineers" vs "team of 8 interns", or "3 interns" vs "5 interns"
  - the same number counting a different thing: "6 microservices" vs "6 classification models"
    (nouns of one kind agree: documents = reports, features = attributes, ...)
  - stack claims: different tools for the same slot (vector DB: Pinecone vs Chroma; cloud: AWS vs Azure)
Metric and stack claims are compared only when the two bullets are about the same work (they share
the measured thing / enough content words); a project is one piece of work, so its stack is always
compared.
"""
import re

from . import bank as B

STOP = {"a", "an", "the", "and", "or", "of", "to", "in", "on", "for", "by", "with", "across", "from", "via", "at",
        "over", "into", "using", "while", "as", "than", "more", "less", "up", "per", "under", "through", "its",
        "their", "his", "is", "was", "were", "be", "that", "this", "which", "all", "each", "every", "both"}
VERBS = {"reduced", "reducing", "reduce", "improved", "improving", "improve", "increased", "increasing",
         "increase", "decreased", "decreasing", "cut", "cutting", "lowered", "lowering", "achieving", "achieved",
         "attaining", "boosted", "boosting", "raising", "raised", "enabling", "delivering", "faster", "lower",
         "higher", "better", "built", "developed", "led", "leading", "reaching", "reached", "delivered"}
TEAM = {"engineers", "engineer", "interns", "intern", "developers", "developer", "members", "member", "people",
        "scientists", "students", "analysts", "designers", "researchers"}
STACK = {
    "vector database": ["pinecone", "chroma", "chromadb", "weaviate", "faiss", "milvus", "qdrant", "pgvector"],
    "cloud": {"aws": ["aws", "amazon web services", "fargate", "sagemaker", "lambda", "ec2", "s3"],
              "azure": ["azure"], "gcp": ["gcp", "google cloud", "vertex ai"]},
    "embeddings": ["cohere", "openai embeddings", "sentence-transformers", "bge", "e5"],
}
UNIT_RE = re.compile(r"^(\d+(?:[.,]\d+)*)\s*(%|x|×|ms|s|k|m)?\+?$", re.I)
NAME_RE = re.compile(r"[A-Za-z]")


def _tokens(text):
    return re.findall(r"[A-Za-z0-9][A-Za-z0-9.,%×+=/'’-]*", B.plain(text))


def _is_name(tok):
    """GPT-4, Qwen2.5-0.5B, MobileNetV2, INT8, p50/p95, F1, r=8, T4: a name/version, not a metric."""
    t = tok.strip(".,")
    return bool(NAME_RE.match(t)) and any(c.isdigit() for c in t)


def _word(tok):
    return re.sub(r"[^a-z]", "", tok.lower())


def metrics(text):
    """[(kind, value, key words)]: kind percent | multiplier | duration | count. The key is the measured
    thing: content words within 3 words before / 2 after the number, inside its clause."""
    out = []
    for clause in re.split(r"[,;:]|\b(?:and|while|whereas)\b", B.plain(text)):
        toks = [t.strip(".,;:()") for t in _tokens(clause)]
        for i, t in enumerate(toks):
            if not t or _is_name(t):
                continue
            m = UNIT_RE.match(t)
            if not m:
                continue
            value, unit = m.group(1).replace(",", ""), (m.group(2) or "").lower()
            nxt = toks[i + 1].lower() if i + 1 < len(toks) else ""
            if not unit and nxt in ("%", "x", "×", "ms", "s", "seconds", "percent"):
                unit = {"seconds": "s", "percent": "%"}.get(nxt, nxt)
            kind = {"%": "percent", "x": "multiplier", "×": "multiplier", "ms": "duration", "s": "duration"}.get(unit)
            if kind == "duration" and unit == "ms":
                value = str(float(value) / 1000)
            if kind:
                def keyed(ws):
                    return {w for w in (_word(x) for x in ws) if w and w not in STOP and w not in VERBS and len(w) > 2}
                key = keyed(toks[max(0, i - 3):i]) | keyed(toks[i + 1:i + 3])
                out.append((kind, value, frozenset(key)))
    # counts ("500+ nuclear energy and SMR-related documents", "8 interns"): what follows, across "and"
    toks = [t.strip(".,;:()") for t in _tokens(text)]
    for i, t in enumerate(toks):
        m = UNIT_RE.match(t) if t and not _is_name(t) else None
        if not m or m.group(2):
            continue
        nxt = toks[i + 1].lower() if i + 1 < len(toks) else ""
        if nxt in ("%", "x", "×", "ms", "s", "seconds", "percent"):
            continue
        nouns = {w for w in (_word(x) for x in toks[i + 1:i + 6]) if w and w not in STOP and len(w) > 1}
        if nouns:
            out.append(("count", m.group(1).replace(",", ""), frozenset(nouns)))
    return out


# counted nouns that name the same kind of thing ("500+ documents" = "500+ reports")
SAME_KIND = [{"documents", "reports", "filings", "papers", "files", "pdfs"}, {"models", "classifiers", "estimators"},
             {"sources", "sites", "websites", "feeds"}, {"runs", "tests", "trials", "episodes", "simulations"},
             {"features", "attributes", "variables", "signals"}, {"campaigns", "pilots", "deployments", "clients"},
             {"pages", "textbooks"}, {"teams", "participants"}]


def _kind(noun):
    n = noun.lower()
    for i, group in enumerate(SAME_KIND):
        if n in group or n.rstrip("s") + "s" in group:
            return f"group{i}"
    return n.rstrip("s")


def counted(text):
    """[(value, head noun)]: what each bare count counts, the first plural noun within 5 words
    ("6 classification machine learning models" -> models; "6 microservices" -> microservices)."""
    toks = [t.strip(".,;:()") for t in _tokens(text)]
    out = []
    for i, t in enumerate(toks):
        m = UNIT_RE.match(t) if t and not _is_name(t) else None
        if not m or m.group(2):
            continue
        for w in toks[i + 1:i + 6]:
            if not re.fullmatch(r"[A-Za-z][A-Za-z'’-]*", w):
                break                                  # "sub-2s", "GPT-4": not a counted noun
            wl = _word(w)
            if wl in ("%", "x") or not wl:
                break
            if len(wl) > 3 and wl.endswith("s") and not wl.endswith("ss") and wl not in STOP and wl not in TEAM:
                out.append((m.group(1).replace(",", ""), wl))
                break
            if wl in TEAM:
                break                                  # teams are compared by the team rule
    return out


def counted_noun_contradictions(a, b):
    """The same number counting a different thing: "6 microservices" vs "6 models"."""
    out = []
    for va, na in counted(a):
        for vb, nb in counted(b):
            if va == vb and _kind(na) != _kind(nb):
                if any(v == va and _kind(n) == _kind(nb) for v, n in counted(a)):
                    continue
                if any(v == vb and _kind(n) == _kind(na) for v, n in counted(b)):
                    continue
                out.append(f"count: {va} {na} vs {vb} {nb}")
    return out


def stack(text):
    """slot -> set of tools named (cloud collapses to the provider)."""
    t = " " + re.sub(r"[^a-z0-9.+-]+", " ", B.plain(text).lower()) + " "
    out = {}
    for slot, tools in STACK.items():
        if isinstance(tools, dict):
            hit = {prov for prov, names in tools.items() if any(f" {n} " in t for n in names)}
        else:
            hit = {n for n in tools if f" {n} " in t}
        if hit:
            out[slot] = hit
    return out


def content_words(text):
    return {w for w in (_word(t) for t in _tokens(text) if not _is_name(t))
            if w and w not in STOP and w not in VERBS and len(w) > 3}


def overlap(a, b):
    x, y = content_words(a), content_words(b)
    return len(x & y) / max(1, min(len(x), len(y)))


SAME_WORK = 0.35


def contradictions(a, b, *, same_project=False):
    """Human-readable reasons two bullets contradict (empty = compatible)."""
    out = []
    ma, mb = metrics(a), metrics(b)
    for kind, va, ka in ma:
        if kind == "count":
            continue
        for kind2, vb, kb in mb:
            if kind2 != kind or not (ka & kb) or va == vb:
                continue
            if any(k3 == kind and v3 == va and (k & kb) for k3, v3, k in mb):
                continue                                    # b also states a's value for this thing
            if any(k3 == kind and v3 == vb and (k & ka) for k3, v3, k in ma):
                continue
            what = " ".join(sorted(ka & kb))
            out.append(f"metric ({what}): {va}{'%' if kind == 'percent' else ''} vs {vb}{'%' if kind == 'percent' else ''}")
    out += counted_noun_contradictions(a, b)
    teams_a = [(v, sorted(k & TEAM)[0]) for kind, v, k in ma if kind == "count" and k & TEAM]
    teams_b = [(v, sorted(k & TEAM)[0]) for kind, v, k in mb if kind == "count" and k & TEAM]
    for va, na in teams_a:
        for vb, nb in teams_b:
            if va == vb and na.rstrip("s") != nb.rstrip("s"):
                out.append(f"team: {va} {na} vs {vb} {nb}")
            elif va != vb and na.rstrip("s") == nb.rstrip("s"):
                out.append(f"team size: {va} {na} vs {vb} {nb}")
    if same_project or overlap(a, b) >= SAME_WORK:
        sa, sb = stack(a), stack(b)
        for slot in sa.keys() & sb.keys():
            if not (sa[slot] & sb[slot]):
                out.append(f"stack ({slot}): {', '.join(sorted(sa[slot]))} vs {', '.join(sorted(sb[slot]))}")
    return list(dict.fromkeys(out))


SAME_ACHIEVEMENT = 0.5


def same_achievement(a, b):
    """Two versions of one achievement (the bank keeps alternatives from several resumes): they share
    a stated result (the same value for the same measured thing, or the same team) or most of their
    content words."""
    for kind, va, ka in metrics(a):
        for kind2, vb, kb in metrics(b):
            if kind == kind2 and va == vb and (ka & kb or kind == "count" and float(va) >= 100):
                return True                     # same result, or the same distinctive count (500+ documents)
    return overlap(a, b) >= SAME_ACHIEVEMENT


def exclusive_pairs(bullets, project=False):
    """{bullet id: {ids it must not share the page with}}: two versions of one achievement, or two
    items whose claims contradict (pairwise, not transitive: a bullet that states two results excludes
    each version of either, but those versions don't exclude each other)."""
    out = {b["id"]: set() for b in bullets}
    for i, a in enumerate(bullets):
        for b in bullets[i + 1:]:
            if same_achievement(a["text"], b["text"]) or contradictions(a["text"], b["text"], same_project=project):
                out[a["id"]].add(b["id"])
                out[b["id"]].add(a["id"])
    return out


def achievement_groups(bullets):
    """{bullet id: group id}: union of same_achievement pairs."""
    parent = {b["id"]: b["id"] for b in bullets}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x
    for i, a in enumerate(bullets):
        for b in bullets[i + 1:]:
            if same_achievement(a["text"], b["text"]):
                parent[find(a["id"])] = find(b["id"])
    return {k: find(k) for k in parent}
