"""Fill exactly one page with the most relevant content (component 6 v2).

Units, each with a predicted line count (layout.py) and a value:
  - skill lines: a scheme of 1-3 lines (choose_scheme), chosen first: the one that frees the most
    lines without dropping a skill the job names
  - two versions of one achievement (the bank keeps alternatives from several resumes;
    contradict.same_achievement) are never on the page together
  - role blocks: header + title (2 lines) + 1..max_bullets_per_role bullets; every role on the
    template resume is always shown with >= 1 bullet; other (approved) roles may be added; roles are
    in reverse-chronological order
  - project blocks: header (1 line) + 1..max bullets; min(2, n) .. max_projects projects
  - achievements: 1..n one-bullet units
  - everything else (header, education, headings, spacers) is fixed

value(bullet) = the tailor LLM's relevance score (0-1) x the lines it fills (the page is a fixed
                number of lines: this maximises relevance per line, so one long highly relevant
                bullet isn't traded for several short, weaker ones)
              + 0.05 recency (newest role) + 0.05 if it has a number
              + 0.10 per job keyword it is the best-scored bullet to cover
              - 0.20 if its last line is a widow (< 20% of the line)
A group knapsack (DP over blocks x total lines) picks the plan with the highest value whose total
lines put the page bottom inside [97% fill, capacity]. The caller renders, measures the real export,
and re-plans with one line less (overflow) or more (underfill), at most 5 times.
"""
import re
from dataclasses import dataclass, field

from . import bank as B
from .textmatch import has_term

WIDOW = 0.20
WIDOW_PENALTY = 0.20
RECENCY = 0.05
QUANT = 0.05
KEYWORD = 0.10
BLOCK_BONUS = 0.30            # x the block's own score, for the header line it costs
MONTHS = {m: i for i, m in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct",
                                       "nov", "dec"], 1)}


@dataclass
class Unit:
    section: str
    bank_id: str
    text: str
    lines: int
    score: float
    value: float = 0.0
    widow: bool = False
    excludes: frozenset = frozenset()      # versions of the same achievement: never on the page together


@dataclass
class Block:
    kind: str                     # role | project | achievements
    id: str
    header_lines: int
    mandatory: bool
    min_units: int
    max_units: int
    units: list
    bonus: float = 0.0
    score: float = 0.0
    in_template: bool = True


@dataclass
class Plan:
    roles: list                   # role ids, in page order
    bullets: dict                 # section id -> [Unit] in page order
    projects: list
    achievements: list            # [Unit]
    lines: int                    # predicted variable lines (blocks + skills)
    value: float
    skill_lines: int = 0
    chosen: dict = field(default_factory=dict)        # block id -> [Unit]

    def units(self):
        return [u for us in self.chosen.values() for u in us]


def start_key(dates):
    """Sort key for a role's start date: "June 2025-Present" -> (2025, 6)."""
    first = re.split(r"\s*[-–—]\s*", dates or "", maxsplit=1)[0]
    y = re.search(r"(19|20)\d\d", first)
    m = re.search(r"[A-Za-z]{3}", first)
    return (int(y.group(0)) if y else 0, MONTHS.get(m.group(0).lower(), 0) if m else 0)


def end_key(dates):
    parts = re.split(r"\s*[-–—]\s*", dates or "", maxsplit=1)
    last = parts[-1]
    if re.search(r"present|current|now", last, re.I):
        return (9999, 12)
    return start_key(last)


def keyword_bonus(units, keywords):
    """+KEYWORD to the best-scored unit covering each job keyword."""
    bonus = {}
    for k in keywords or []:
        hits = [u for u in units if has_term(B.plain(u.text), k)]
        if hits:
            best = min(hits, key=lambda u: (-u.score, u.bank_id))     # ties: lowest bank id
            bonus[best.bank_id] = bonus.get(best.bank_id, 0.0) + KEYWORD
    return bonus


def value_units(blocks, keywords, recency_rank):
    allu = [u for b in blocks for u in b.units]
    kb = keyword_bonus(allu, keywords)
    for b in blocks:
        for u in b.units:
            u.value = (u.score * u.lines + (RECENCY * recency_rank.get(b.id, 0.0))
                       + (QUANT if B.numbers(u.text) else 0.0) + kb.get(u.bank_id, 0.0)
                       - (WIDOW_PENALTY if u.widow else 0.0))
        b.units.sort(key=lambda u: (-u.value, u.bank_id))      # stable tie-break: bank id


def _block_options(b, max_lines):
    """{lines: (value, [units])}: the best subset of b's units (min..max of them, at most one per
    achievement group) for each line total, header included; plus {0: (0, [])} if optional."""
    from itertools import combinations
    out = {} if b.mandatory else {0: (0.0, [])}
    units = b.units
    for k in range(max(b.min_units, 1), min(b.max_units, len(units)) + 1):
        for combo in combinations(units, k):
            ids = {u.bank_id for u in combo}
            if any(u.excludes & ids for u in combo):
                continue
            total = sum(u.lines for u in combo) + b.header_lines
            if total > max_lines:
                continue
            val = round(sum(u.value for u in combo) + b.bonus, 9)
            ids = sorted(u.bank_id for u in combo)
            if total not in out:
                out[total] = (val, list(combo))
                continue
            best_val, best = out[total]
            if val > best_val or (val == best_val and ids < sorted(u.bank_id for u in best)):
                out[total] = (val, list(combo))
    return out


def page_contradictions(plan, bank):
    """Pairs of units on the planned page that contradict each other (must be empty before a render)."""
    from .contradict import contradictions
    out = []
    projects = {p["id"] for p in bank.get("projects") or []}
    for sid, units in plan.chosen.items():
        for i, a in enumerate(units):
            for b in units[i + 1:]:
                why = contradictions(a.text, b.text, same_project=sid in projects)
                if why:
                    out.append((a.bank_id, b.bank_id, why[0]))
    return out


def solve(blocks, *, skill_lines, line_range, min_projects=0, max_projects=99):
    """Group knapsack. line_range = (lo, hi) for the total variable lines (skills included).
    Returns the best Plan, or None if nothing fits."""
    lo, hi = line_range
    budget = hi - skill_lines
    states = {(0, 0): (0.0, {})}                 # (lines, n_projects) -> (value, {block: units})
    for b in blocks:
        opts = _block_options(b, budget)
        nxt = {}
        for (l, np_), (v, ch) in states.items():
            for ol, (ov, us) in opts.items():
                nl = l + ol
                nn = np_ + (1 if b.kind == "project" and ol else 0)
                if nl > budget or nn > max_projects:
                    continue
                val = round(v + ov, 9)
                key = (nl, nn)
                if key not in nxt or nxt[key][0] < val:     # ties keep the first: blocks come in a fixed order
                    nxt[key] = (val, {**ch, b.id: us} if ol else ch)
        states = nxt
    good = [(v, l, ch) for (l, n), (v, ch) in states.items()
            if lo <= l + skill_lines <= hi and n >= min_projects]
    if not good:
        return None
    def ids(ch):
        return tuple(sorted(u.bank_id for us in ch.values() for u in us))
    best_v = max(x[0] for x in good)
    top = [x for x in good if x[0] == best_v]
    v, l, ch = min(top, key=lambda x: (-x[1], ids(x[2])))      # ties: more lines, then lowest bank ids
    roles = [b.id for b in blocks if b.kind == "role" and b.id in ch]
    projects = [b.id for b in blocks if b.kind == "project" and b.id in ch]
    ach = ch.get("achievements", [])
    bullets = {}
    for b in blocks:
        if b.kind in ("role", "project") and b.id in ch:
            bullets[b.id] = ch[b.id]
    return Plan(roles, bullets, projects, ach, l + skill_lines, v, skill_lines, ch)


# ---- building the blocks from the bank -----------------------------------------------------------

def role_order(bank, in_template):
    """Roles on the template keep the template's order (Aryan's own, reverse-chronological); an added
    role goes before the first template role that ended (then started) earlier than it."""
    tpl = [e for e in bank["experience"] if in_template(e)]
    out = list(tpl)
    for e in sorted((e for e in bank["experience"] if not in_template(e)),
                    key=lambda e: (end_key(e.get("dates")), start_key(e.get("dates"))), reverse=True):
        k = (end_key(e.get("dates")), start_key(e.get("dates")))
        at = next((i for i, x in enumerate(out) if (end_key(x.get("dates")), start_key(x.get("dates"))) < k),
                  len(out))
        out.insert(at, e)
    return out


def build_blocks(bank, scores, *, texts, measure, max_bullets, in_template):
    """bank: the eligible bank. scores: id -> 0..1. texts: bank_id -> markup to use (rewrites).
    measure(markup, kind) -> (lines, last line fraction). in_template(item) -> bool."""
    blocks = []

    from .contradict import exclusive_pairs
    excl = {}
    for sec in bank.get("experience") or []:
        excl.update(exclusive_pairs(sec["bullets"]))
    for sec in bank.get("projects") or []:
        excl.update(exclusive_pairs(sec["bullets"], project=True))
    excl.update(exclusive_pairs(bank.get("achievements") or []))

    def unit(sec, b, kind):
        text = texts.get(b["id"], b["text"])
        lines, last = measure(text, kind)
        u = Unit(sec, b["id"], text, lines, float(scores.get(b["id"], 0.3)), widow=lines > 1 and last < WIDOW)
        u.excludes = frozenset(excl.get(b["id"], ()))
        return u

    for e in role_order(bank, in_template):
        tpl = in_template(e)
        blocks.append(Block("role", e["id"], 2, tpl, 1, max_bullets, [unit(e["id"], b, "bullet") for b in e["bullets"]],
                            bonus=0.0 if tpl else BLOCK_BONUS * float(scores.get(e["id"], 0.0)),
                            score=float(scores.get(e["id"], 0.0)), in_template=tpl))
    for p in bank["projects"]:
        blocks.append(Block("project", p["id"], 1, False, 1, max_bullets,
                            [unit(p["id"], b, "bullet") for b in p["bullets"]],
                            bonus=BLOCK_BONUS * float(scores.get(p["id"], 0.0)), score=float(scores.get(p["id"], 0.0)),
                            in_template=in_template(p)))
    ach = bank.get("achievements") or []
    if ach:
        blocks.append(Block("achievements", "achievements", 0, True, 1, len(ach),
                            [unit("achievements", a, "achievement") for a in ach]))
    return blocks


def recency(bank):
    roles = sorted(bank["experience"], key=lambda e: (end_key(e.get("dates")), start_key(e.get("dates"))),
                   reverse=True)
    n = max(len(roles) - 1, 1)
    return {e["id"]: 1.0 - i / n for i, e in enumerate(roles)}


def plan(bank, scores, *, texts, measure, keywords, max_bullets, max_projects, skill_lines, line_range,
         in_template):
    blocks = build_blocks(bank, scores, texts=texts, measure=measure, max_bullets=max_bullets,
                          in_template=in_template)
    value_units(blocks, keywords, recency(bank))
    n_proj = len(bank["projects"])
    # projects in page order by value (best first)
    projs = sorted([b for b in blocks if b.kind == "project"],
                   key=lambda b: (-(b.bonus + max((u.value for u in b.units), default=0)), b.id))
    ordered = [b for b in blocks if b.kind == "role"] + projs + [b for b in blocks if b.kind == "achievements"]
    return solve(ordered, skill_lines=skill_lines, line_range=line_range,
                 min_projects=min(2, n_proj), max_projects=max_projects), ordered


# ---- skills: the scheme of 1-3 lines -----------------------------------------------------------------

def merge_rules(allowed_labels, configured):
    """[(merged label, [part labels])]: configured ones ({label, parts}) plus any allowed label of the
    form "A & B" whose parts are allowed labels."""
    out = [(r["label"], list(r["parts"])) for r in configured or [] if r.get("label") and r.get("parts")]
    for lab in allowed_labels:
        parts = [p.strip() for p in re.split(r"\s*&\s*", lab)]
        if len(parts) > 1 and all(p in allowed_labels for p in parts) and not any(x[0] == lab for x in out):
            out.append((lab, parts))
    return out


def _fit(label, entries, fits, job_text):
    """Keep entries (JD-matching first, already ordered) while the line fits; None if a JD-matching
    entry would have to go."""
    from .skills import jd_match
    keep = []
    for e in entries:
        if fits(label, [x["name"] for x in keep + [e]]):
            keep.append(e)
        elif jd_match(e, job_text):
            return None
    return keep


def choose_scheme(section, rules, fits, job_text):
    """section: {label: [entries]} from the tailor (ordered lines). Returns (scheme, considered)
    where scheme = {label: [entries]} with the fewest lines that keeps every JD-matching skill on
    one line each; considered = [(scheme labels, lines, kept skills, valid)]."""
    from .skills import order_by_job
    candidates = [dict(section)]
    frontier = [dict(section)]
    while frontier:
        cur = frontier.pop()
        for label, parts in rules:
            if all(p in cur for p in parts) and label not in cur:
                new, done = {}, False
                for k, v in cur.items():
                    if k in parts:
                        if not done:
                            new[label] = order_by_job([e for p in parts for e in cur[p]], job_text)
                            done = True
                    else:
                        new[k] = v
                if list(new) not in [list(c) for c in candidates]:
                    candidates.append(new)
                    frontier.append(new)
    considered, best = [], None
    for c in candidates:
        fitted = {}
        ok = True
        for label, entries in c.items():
            keep = _fit(label, entries, fits, job_text)
            if keep is None or not keep:
                ok = False
                break
            fitted[label] = keep
        n_kept = sum(len(v) for v in fitted.values()) if ok else 0
        considered.append((list(c), len(c), n_kept, ok))
        if ok and (best is None or (len(fitted), -n_kept) < (len(best), -sum(len(v) for v in best.values()))):
            best = fitted
    return best, considered
