"""`coldstart resume merge`: fold Aryan's other resumes (resume/*.pdf) into bank.yaml, with provenance.

Each PDF is extracted like the main one (LLM sorts the text; code verifies every field against that
PDF; anything not in it is dropped and reported) and its bold/link markup recovered. Then, per item:

  - same role (org match) / same project (name match): its bullets join that section's pool
      * >= 0.9 similar, same numbers, no contradiction -> the same bullet (the PDF goes into `also_in`)
      * contradicts a bullet of the STANDARD resume (bank main_source) on a metric, the team or the
        stack (contradict.py) -> kept for the record, reviewed: false,
        "# excluded: contradicts standard resume (...)": the standard resume wins, automatically
      * contradicts another resume's bullet that is still in play -> resume/conflicts.yaml; the new
        one is held out until Aryan sets `chosen:` (never chosen automatically)
      * otherwise -> a new alternative bullet, reviewed: false
    a different title for the same org is recorded in `titles_seen` for review (never auto-approved)
  - a new role / project -> added with reviewed: false (approved_titles = [official_title])
  - achievements: same rules as bullets
  - skills only on other resumes -> level: unreviewed; every resume's skills-line labels go into
    `skill_categories` (the labels a tailored skills section may use)

Existing items keep every edit (titles, levels, reviewed and its trailing note, text); an item Aryan
excluded never comes back. A PDF whose sha256 matches its last merge (bank.merged_sources) is skipped
entirely, so anything Aryan deleted from the bank stays deleted. Skill "names" longer than 4 words are parsing junk and are dropped.
Re-running is idempotent.
"""
import copy
from pathlib import Path

from . import bank as B
from . import extract as X
from . import contradict as C
from . import markup as M
from .skills import same_skill
from .textmatch import alnum, similarity

DUP = 0.9

CONFLICTS_HEADER = """# Conflicting versions of the same achievement (component 6 bank merge).
# Two of your resumes describe the same thing with different numbers. NEITHER version is used until you
# pick one: set `chosen:` to the id of the correct item. Nothing is chosen automatically.
"""


def _sim(a, b):
    a, b = B.plain(a), B.plain(b)
    return max(similarity(a, b), similarity(b, a))


def _same_org(a, b):
    x, y = alnum(a), alnum(b)
    return bool(x and y) and (x == y or x.startswith(y) or y.startswith(x))


def extract_pdf(pdf, llm):
    """(bank-shaped dict of verified items with markup, dropped problems). Items the verifier
    flags are removed, never kept."""
    text, links = X.pdf_text(pdf), X.pdf_links(pdf)
    if not text.strip():
        raise B.BankError(f"{pdf}: no extractable text")
    user = ("LINKS (the only urls you may use):\n" + "\n".join(links or ["(none)"])
            + "\n\nRESUME TEXT:\n" + text)
    raw = llm.complete_json(X.EXTRACT_SYSTEM, user, X.EXTRACT_SCHEMA)
    bank = X.build_bank(raw)
    problems = X.verify(bank, text, links)
    bad = " ".join(problems)
    for key in ("experience", "projects"):
        keep = []
        for sec in bank[key]:
            if f"{'experience' if key == 'experience' else 'project'} {sec['id']}." in bad:
                continue                                   # its org/title/dates/name isn't in the PDF
            sec["bullets"] = [b for b in sec["bullets"] if f"({b['id']})" not in bad]
            if sec["bullets"]:
                keep.append(sec)
        bank[key] = keep
    bank["achievements"] = [a for a in bank["achievements"] if f"({a['id']})" not in bad]
    bank["skills"] = [s for s in bank["skills"] if f"{s['name']!r} is not" not in bad]
    try:
        stream = M._char_stream(pdf)
        for _, b in list(B.bullet_index(bank).values()) + [(None, a) for a in bank["achievements"]]:
            new = M.recover(B.plain(b["text"]), stream)
            if new is not None and B.plain(new) == B.plain(b["text"]):
                b["text"] = new
            b["numbers"] = B.numbers(b["text"])
    except ImportError:
        pass
    return bank, problems


def _ids(bank):
    out = {s["id"] for s in (bank.get("experience") or []) + (bank.get("projects") or [])}
    out |= set(B.bullet_index(bank)) | {a["id"] for a in bank.get("achievements") or []}
    return out


def _unique(base, used):
    i, cand = 2, base
    while cand in used:
        cand, i = f"{base}-{i}", i + 1
    used.add(cand)
    return cand


class Merger:
    def __init__(self, bank, conflicts, main_source, comments=None):
        self.bank = copy.deepcopy(bank)
        self.conflicts = copy.deepcopy(conflicts or [])
        self.used = _ids(self.bank)
        self.main = main_source
        self.added = set()
        # reviewed-line notes by item id (from bank.yaml's trailing comments)
        self.comments = {o[1]: c for (o, k), c in (comments or {}).items() if k == "reviewed" and o}
        self.report = {"same": 0, "added_bullets": [], "added_roles": [], "added_projects": [],
                       "added_achievements": [], "added_skills": [], "conflicts": [], "titles_seen": [],
                       "excluded": [], "conflicts_dropped": [], "junk_skills": [], "unchanged": [], "policy_excluded": []}
        self._stamp(main_source)
        self._drop_junk_skills()

    def _drop_junk_skills(self):
        keep = []
        for s in self.bank.get("skills") or []:
            if is_junk_skill(s["name"]) and s.get("level") == "unreviewed":
                self.report["junk_skills"].append(s["name"])
                continue
            keep.append(s)
        self.bank["skills"] = keep

    def _stamp(self, src):
        """Existing items without provenance come from the main resume."""
        self.bank.setdefault("main_source", src)
        for sec in (self.bank.get("experience") or []) + (self.bank.get("projects") or []):
            sec.setdefault("source", src)
            for b in sec.get("bullets") or []:
                b.setdefault("source", src)
        for a in self.bank.get("achievements") or []:
            a.setdefault("source", src)
        for s in self.bank.get("skills") or []:
            s.setdefault("source", src)
        cats = self.bank.setdefault("skill_categories", [])
        for c in dict.fromkeys(s.get("category") for s in self.bank.get("skills") or [] if s.get("category")):
            if not any(x["label"] == c for x in cats):
                cats.append({"label": c, "source": src})

    def _conflict_for(self, a_id, b_id):
        return next((c for c in self.conflicts if {i["id"] for i in c["items"]} >= {a_id, b_id}), None)

    def _is_main(self, item):
        return item.get("source") == self.main or self.main in (item.get("also_in") or [])

    def _excluded(self, item):
        return item.get("reviewed") is False and B.excluded_by_aryan(self._note(item))

    def _note(self, item):
        return (item.get("_comments") or {}).get("reviewed") or self.comments.get(item.get("id"))

    def _pool(self, pool, items, section, src, prefix, *, project=False):
        """Merge bullets `items` into the list `pool` (in place). Existing items are never changed
        (their reviewed values and notes stay as they are); only new items are judged:
          - the same bullet (>= 0.9 similar, same numbers) -> nothing new (`also_in` gets the PDF)
          - contradicts a standard-resume item -> added, reviewed: false, "# excluded: contradicts
            standard resume (...)"
          - contradicts another non-standard item that's still in play -> both to conflicts.yaml
            (the new one is held out until chosen; an existing approved one stays as it is)
          - otherwise -> a new alternative, reviewed: false"""
        for nb in items:
            best, score = None, 0.0
            for ob in pool:
                r = _sim(ob["text"], nb["text"])
                if r > score:
                    best, score = ob, r
            if (best is not None and score >= DUP and B.numbers(best["text"]) == B.numbers(nb["text"])
                    and not C.contradictions(best["text"], nb["text"], same_project=project)):
                if best.get("source") != src and src not in (best.get("also_in") or []):
                    best.setdefault("also_in", []).append(src)
                self.report["same"] += 1
                continue
            new = self._new_bullet(nb, prefix, src, pool)
            against_main, against_other = [], []
            for ob in pool:
                if ob.get("source") == src:
                    continue                          # one resume doesn't contradict itself
                why = C.contradictions(ob["text"], new["text"], same_project=project)
                if not why:
                    continue
                if self._is_main(ob):
                    against_main.append((ob, why))
                elif (ob["id"] in self.added and not self._excluded(ob)) or (
                        ob["id"] not in self.added and ob.get("reviewed") is not False):
                    against_other.append((ob, why))           # still in play: Aryan has to choose
            pool.append(new)
            self.added.add(new["id"])
            if against_main:
                ob, why = against_main[0]
                new["_comments"] = {"reviewed": f"excluded: contradicts standard resume ({ob['id']}: {why[0]})"}
                self.report["excluded"].append((new["id"], ob["id"], why[0]))
                continue
            if against_other:
                have = {c["id"] for c in self.conflicts}
                cid = next(f"conflict-{n}" for n in range(1, 999) if f"conflict-{n}" not in have)
                c = {"id": cid, "section": section, "kind": "bullet", "chosen": None,
                     "why": sorted({w for _, ws in against_other for w in ws}), "items": []}
                for b in [new] + [ob for ob, _ in against_other]:
                    c["items"].append({"id": b["id"], "source": b.get("source"), "text": B.plain(b["text"])})
                    if b["id"] in self.added:
                        b["conflict"] = cid           # held out until chosen; existing items keep their review
                self.conflicts.append(c)
                self.report["conflicts"].append(cid)
                continue
            self.report["added_bullets"].append(new["id"])

    def policy_pass(self):
        """Standing policy, applied to every item already in the bank too: an item from another resume
        that contradicts a standard-resume item in its pool is excluded (reviewed: false, "# excluded:
        contradicts standard resume (...)"), even if it was approved; the standard version wins."""
        pools = [(s["bullets"], key == "projects") for key in ("experience", "projects")
                 for s in self.bank.get(key) or []]
        pools.append((self.bank.get("achievements") or [], False))
        for pool, project in pools:
            std = [b for b in pool if self._is_main(b)]
            for b in pool:
                if self._is_main(b) or self._excluded(b):
                    continue
                for s_ in std:
                    why = C.contradictions(s_["text"], b["text"], same_project=project)
                    if why:
                        was = b.get("reviewed")
                        b["reviewed"] = False
                        b["_comments"] = {"reviewed": f"excluded: contradicts standard resume ({s_['id']}: {why[0]})"}
                        self.report["policy_excluded"].append((b["id"], s_["id"], why[0], was))
                        break

    def clean_conflicts(self):
        """Drop unresolved conflicts whose every item Aryan has already excluded (nothing left to choose)."""
        idx = {bid: b for bid, (_, b) in B.bullet_index(self.bank).items()}
        idx.update({a["id"]: a for a in self.bank.get("achievements") or []})
        keep = []
        for c in self.conflicts:
            items = [idx.get(i["id"]) for i in c["items"]]
            if not c.get("chosen") and all(x is None or self._excluded(x) for x in items):
                for x in items:
                    if x is not None and x.get("conflict") == c["id"]:
                        x.pop("conflict")
                self.report["conflicts_dropped"].append(c["id"])
                continue
            keep.append(c)
        self.conflicts = keep

    def _new_bullet(self, nb, prefix, src, pool):
        n = len(pool) + 1
        while f"{prefix}-{n}" in self.used or f"{prefix}-b{n}" in self.used:
            n += 1
        bid = f"{prefix}-{n}" if prefix == "ach" else f"{prefix}-b{n}"
        self.used.add(bid)
        return {"id": bid, "text": nb["text"],
                "tags": nb.get("tags") or [], "numbers": B.numbers(nb["text"]), "source": src, "reviewed": False}

    def add(self, other, src):
        bank = self.bank
        for e in other["experience"]:
            hit = next((x for x in bank["experience"] if _same_org(x["org"], e["org"])), None)
            if hit is None:
                eid = _unique(e["id"], self.used)
                new = {k: v for k, v in e.items() if k != "bullets"}
                new.update({"id": eid, "approved_titles": [e["official_title"]], "source": src, "reviewed": False,
                            "bullets": []})
                bank["experience"].append(new)
                self._pool(new["bullets"], e["bullets"], eid, src, eid)
                self.report["added_roles"].append(eid)
                continue
            if e["official_title"] not in hit["approved_titles"] and not any(
                    t["title"] == e["official_title"] for t in hit.get("titles_seen") or []):
                hit.setdefault("titles_seen", []).append({"title": e["official_title"], "source": src})
                self.report["titles_seen"].append((hit["id"], e["official_title"]))
            self._pool(hit["bullets"], e["bullets"], hit["id"], src, hit["id"])
        for p in other["projects"]:
            hit = next((x for x in bank["projects"] if _same_org(x["name"], p["name"])), None)
            if hit is None:
                pid = _unique(p["id"], self.used)
                new = {k: v for k, v in p.items() if k != "bullets"}
                new.update({"id": pid, "source": src, "reviewed": False, "bullets": []})
                bank["projects"].append(new)
                self._pool(new["bullets"], p["bullets"], pid, src, pid, project=True)
                self.report["added_projects"].append(pid)
                continue
            self._pool(hit["bullets"], p["bullets"], hit["id"], src, hit["id"], project=True)
        ach = bank.setdefault("achievements", [])
        before = {a["id"] for a in ach}
        self._pool(ach, other.get("achievements") or [], "achievements", src, "ach")
        self.report["added_achievements"] += [a["id"] for a in ach if a["id"] not in before and not a.get("conflict")]
        cats = bank.setdefault("skill_categories", [])
        for s in other["skills"]:
            if s.get("category") and not any(alnum(x["label"]) == alnum(s["category"]) for x in cats):
                cats.append({"label": s["category"], "source": src})
            if is_junk_skill(s["name"]):
                self.report["junk_skills"].append(s["name"])
                continue
            if any(same_skill(x["name"], s["name"]) for x in bank["skills"]):
                continue
            bank["skills"].append({"name": s["name"], "category": s.get("category", ""), "level": "unreviewed",
                                   "source": src})
            self.report["added_skills"].append(s["name"])
        return self


def sources_in(bank):
    out = set()
    for x in ((bank.get("experience") or []) + (bank.get("projects") or []) + (bank.get("achievements") or [])
              + (bank.get("skills") or []) + [b for _, b in B.bullet_index(bank).values()]):
        out.add(x.get("source"))
        out.update(x.get("also_in") or [])
    return out - {None}


def is_junk_skill(name):
    """A skill "name" longer than 4 words is a parsing artefact ("proficient in relational (PostgreSQL) and NoSQL
    databases"), not a skill."""
    return len(str(name).split()) > 4


def load_conflicts(path):
    path = Path(path)
    if not path.exists():
        return []
    return (B._yaml().safe_load(path.read_text()) or {}).get("conflicts") or []


def save_conflicts(path, conflicts):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(CONFLICTS_HEADER + B._yaml().safe_dump({"conflicts": conflicts}, sort_keys=False,
                                                           allow_unicode=True, width=1000))


def merge_pdfs(bank, conflicts, pdfs, llm, *, main_source, out=print, comments=None):
    m = Merger(bank, conflicts, main_source, comments)
    merged = m.bank.setdefault("merged_sources", {})
    seen = sources_in(m.bank)
    for pdf in pdfs:
        name, sha = Path(pdf).name, B.sha256_file(pdf)
        if merged.get(name) == sha or (name not in merged and name in seen):
            merged[name] = sha
            out(f"{name}: unchanged since it was merged; skipped (anything you removed from the bank stays removed)")
            m.report["unchanged"].append(name)
            continue
        other, problems = extract_pdf(pdf, llm)
        out(f"{Path(pdf).name}: {len(other['experience'])} roles, {len(other['projects'])} projects, "
            f"{sum(len(s['bullets']) for s in other['experience'] + other['projects'])} bullets, "
            f"{len(other['achievements'])} achievements, {len(other['skills'])} skills"
            + (f"; dropped {len(problems)} field(s) not found verbatim in the PDF" if problems else ""))
        for p in problems:
            out(f"    dropped: {p}")
        m.add(other, name)
        merged[name] = sha
    m.policy_pass()
    m.clean_conflicts()
    return m
