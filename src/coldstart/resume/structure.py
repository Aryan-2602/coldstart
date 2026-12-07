"""Structural edits for an optimized plan (component 6 v2): roles, projects, achievements and skill
lines may be added, removed, moved or merged, and every new paragraph is cloned from an existing one.

  - a new bullet in a block: split an existing bullet paragraph of that block (inherits its list,
    indent and paragraph style), then set only bold / link runs
  - a new role or project block: its paragraphs are inserted right before an existing block header of
    the same kind, so they inherit that header's paragraph style (tab stops included: the Docs API
    can't set those). The title paragraph then gets the template title paragraph's style, and the
    bullet paragraphs are made bullets ("●" preset) with the template bullet paragraph's exact
    paragraph style (indents included); every text run gets the template run's text style.
  - a block whose content changes gets its header / title text runs rebuilt from that slot's own
    runs (org in the org run's style, "\\t" + location in the location run's style, ...)
  - a removed skill line: its paragraph is deleted; a renamed label: only the label text is replaced
Nothing is written here: these are batchUpdate requests, processed back to front (gdocs.build_requests).
"""
from . import bank as B
from .gdocs import (Op, _markup_requests, _range, _replace, _fill_slot, copy_header, delete_paras, u16)

PSTYLE_WRITABLE = ("namedStyleType", "alignment", "lineSpacing", "direction", "spacingMode", "spaceAbove",
                   "spaceBelow", "borderBetween", "borderTop", "borderBottom", "borderLeft", "borderRight",
                   "indentFirstLine", "indentStart", "indentEnd", "keepLinesTogether", "keepWithNext",
                   "avoidWidowAndOrphan", "shading")
BULLET_PRESET = "BULLET_DISC_CIRCLE_SQUARE"


def writable(pstyle):
    return {k: v for k, v in (pstyle or {}).items() if k in PSTYLE_WRITABLE}


def _style_of(para, pred):
    r = next((r for r in para.runs if r.text.replace("\n", "") and pred(r)), None)
    return dict((r or para.runs[0]).style)


def role_header_runs(pattern, org, location):
    """[(text, style)]: org in the pattern's first run style, "\\t"+location in its tab run's style."""
    org_st = _style_of(pattern, lambda r: True)
    tab_st = _style_of(pattern, lambda r: "\t" in r.text)
    org_st.pop("link", None)
    tab_st.pop("link", None)
    return [(org, org_st)] + ([("\t" + location, tab_st)] if location else [])


def title_runs(pattern, title, dates):
    t_st = _style_of(pattern, lambda r: True)
    d_st = _style_of(pattern, lambda r: "\t" in r.text or any(c.isdigit() for c in r.text))
    return [(title, t_st), ("\t" + dates, d_st)]


def project_header_runs(pattern, name, link):
    name_st = _style_of(pattern, lambda r: True)
    name_st.pop("link", None)
    runs = [(name, name_st)]
    linked = next((r for r in pattern.runs if r.style.get("link")), None)
    if link and linked is not None:
        plain = _style_of(pattern, lambda r: r.text.strip() in ("(", " (", ")") or "(" in r.text)
        plain.pop("link", None)
        ls = dict(linked.style)
        ls["link"] = {"url": link}
        runs += [(" (", plain), (linked.text.replace("\n", "").strip() or "GitHub", ls), (")", plain)]
    return runs


def own_runs(para):
    return [(r.text.replace("\n", ""), dict(r.style)) for r in para.runs if r.text.replace("\n", "")]


def runs_requests(start, runs):
    reqs, pos = [], start
    for t, st in runs:
        n = u16(t)
        if n:
            reqs.append({"updateTextStyle": {"range": _range(pos, pos + n), "textStyle": st, "fields": "*"}})
        pos += n
    return reqs


def rewrite_para(para, runs, what):
    text = "".join(t for t, _ in runs)
    s = para.start
    return Op(s, _replace(s, para.content_end, text) + runs_requests(s, runs), what)


def bullet_base_style(pattern_bullet):
    st = _style_of(pattern_bullet, lambda r: not r.style.get("link") and not r.style.get("bold"))
    for k in ("bold", "link", "italic", "underline"):
        st.pop(k, None)
    return st


def new_block(before, paras, what):
    """Insert paragraphs before the header paragraph `before`. paras: [(kind, payload, pattern Para)]:
    kind "header" | "title" with payload [(text, style)] runs, or "bullet" with payload markup."""
    s = before.start
    texts = [("".join(t for t, _ in p) if k != "bullet" else B.plain(p)) for k, p, _ in paras]
    reqs = [{"insertText": {"location": {"index": s}, "text": "".join(t + "\n" for t in texts)}}]
    pos = s
    for (kind, payload, pat), text in zip(paras, texts):
        n = u16(text)
        rng = _range(pos, pos + n + 1)
        if kind in ("header", "title"):
            reqs += runs_requests(pos, payload)
            if kind == "title":
                ps = writable(pat.pstyle)
                if ps:
                    reqs.append({"updateParagraphStyle": {"range": rng, "paragraphStyle": ps,
                                                          "fields": ",".join(ps)}})
        else:
            if n:
                reqs.append({"updateTextStyle": {"range": _range(pos, pos + n), "textStyle": bullet_base_style(pat),
                                                 "fields": "*"}})
                reqs += _markup_requests(pos, payload)
            reqs.append({"createParagraphBullets": {"range": rng, "bulletPreset": BULLET_PRESET}})
            ps = writable(pat.pstyle)
            if ps:
                reqs.append({"updateParagraphStyle": {"range": rng, "paragraphStyle": ps, "fields": ",".join(ps)}})
        pos += n + 1
    return Op(s, reqs, what)


def _slot_items(sel, sid):
    return sel["bullets"].get(sid, [])


def build_plan_ops(layout, bank, sel):
    """Every edit for an optimized selection:
    sel = {title_choice, roles: [ids], bullets: {sid: [{bank_id, text}]}, projects: [ids],
           achievements: [{bank_id, text}], skills: {label: [names or entries]}}."""
    ops, creations = [], []
    bank_text = {bid: b["text"] for bid, (_, b) in B.bullet_index(bank).items()}
    bank_text.update({a["id"]: a["text"] for a in bank.get("achievements") or []})
    exps = {e["id"]: e for e in bank["experience"]}
    projs = {p["id"]: p for p in bank["projects"]}
    secs = layout.sections

    # ---- experience -------------------------------------------------------------------------
    slots = [s for s in secs.values() if s.kind == "experience"]
    roles = list(sel.get("roles") or [s.id for s in slots])
    n_new = max(0, len(roles) - len(slots))
    if n_new and slots:
        # insert the new slots right before the slot of the first role (in page order) that has to move
        moved = next((i for i, r in enumerate(roles) if i >= len(slots) or slots[i].id != r), len(slots) - 1)
        at = min(moved, len(slots) - 1)
        anchor = slots[at]
        hdr_pat, title_pat = anchor.header, anchor.title_para or anchor.header
        bullet_pat = anchor.bullets[0][0]
        new_paras = []
        for k in range(n_new):
            r = exps[roles[at + k]]
            items = _slot_items(sel, r["id"])
            own = secs.get(r["id"])
            runs = (own_runs(own.header) if own is not None
                    else role_header_runs(hdr_pat, r["org"], r.get("location", "")))
            new_paras.append(("header", runs, hdr_pat))
            title = sel["title_choice"].get(r["id"], r["official_title"])
            new_paras.append(("title", title_runs(title_pat, title, r["dates"]), title_pat))
            new_paras += [("bullet", it["text"], bullet_pat) for it in items]
        creations.append(new_block(anchor.header, new_paras, f"{n_new} new role block(s) before {anchor.id}"))
        fill = roles[:at] + roles[at + n_new:]
    else:
        fill = roles
    for slot, rid in zip(slots, fill):
        r = exps[rid]
        title = sel["title_choice"].get(rid, r["official_title"])
        if rid == slot.id:
            if slot.title_para is not None and title != slot.title_text:
                p = slot.title_para
                off = p.body.rfind(slot.title_text) if "\u000b" in p.body else p.body.find(slot.title_text)
                s, e = p.at(off), p.at(off + len(slot.title_text))
                ops.append(Op(s, _replace(s, e, title), f"title {slot.title_text!r} -> {title!r}"))
        else:
            src = secs.get(rid)
            if src is not None:
                ops.append(copy_header(slot.header, src.header))
            else:
                op = rewrite_para(slot.header, role_header_runs(slot.header, r["org"], r.get("location", "")),
                                  f"header {r['org']!r}")
                if op:
                    ops.append(op)
            if slot.title_para is not None and slot.title_para is not slot.header:
                op = rewrite_para(slot.title_para, title_runs(slot.title_para, title, r["dates"]), f"title {title!r}")
                if op:
                    ops.append(op)
        _fill_slot(ops, slot.bullets, _slot_items(sel, rid), bank_text, layout.body_end)
    for slot in slots[len(fill):]:                     # never happens for template roles (they're kept)
        ops.append(delete_paras(slot.header, slot.last, layout.body_end))

    # ---- projects -----------------------------------------------------------------------------
    pslots = [s for s in secs.values() if s.kind == "project"]
    chosen = list(sel["projects"])
    n_new = max(0, len(chosen) - len(pslots))
    pfill = chosen
    if n_new and pslots:
        anchor = pslots[-1]
        bullet_pat = anchor.bullets[0][0]
        new_paras = []
        for k in range(n_new):
            p = projs[chosen[len(pslots) - 1 + k]]
            own = secs.get(p["id"])
            runs = own_runs(own.header) if own is not None else project_header_runs(anchor.header, p["name"], p.get("link"))
            new_paras.append(("header", runs, anchor.header))
            new_paras += [("bullet", it["text"], bullet_pat) for it in _slot_items(sel, p["id"])]
        creations.append(new_block(anchor.header, new_paras, f"{n_new} new project block(s)"))
        pfill = chosen[:len(pslots) - 1] + chosen[len(pslots) - 1 + n_new:]
    for i, slot in enumerate(pslots):
        if i >= len(pfill):
            ops.append(delete_paras(slot.header, slot.last, layout.body_end))
            continue
        pid = pfill[i]
        if pid != slot.id:
            src = secs.get(pid)
            if src is not None:
                ops.append(copy_header(slot.header, src.header))
            else:
                p = projs[pid]
                op = rewrite_para(slot.header, project_header_runs(slot.header, p["name"], p.get("link")),
                                  f"project header {p['name']!r}")
                if op:
                    ops.append(op)
        _fill_slot(ops, slot.bullets, _slot_items(sel, pid), bank_text, layout.body_end)

    # ---- achievements ---------------------------------------------------------------------------
    if layout.achievements and sel.get("achievements") is not None:
        _fill_slot(ops, layout.achievements, sel["achievements"], bank_text, layout.body_end)

    # ---- skill lines ------------------------------------------------------------------------------
    from .skills import lines as skill_lines
    want = list(skill_lines(bank, sel["skills"]).items())
    have = list(layout.skills.items())
    for i, (cat, (p, k)) in enumerate(have):
        if i >= len(want):
            ops.append(delete_paras(p, p, layout.body_end))
            continue
        label, names = want[i]
        new = ", ".join(names)
        reqs = []
        colon = p.body.index(":")
        if p.body[colon + 1:k] != " ":
            k, new = colon + 1, " " + new                # always "Label: items" (one space after the colon)
        if p.body[k:] != new:
            s = p.at(k)
            reqs += (_replace(s, p.content_end, new) if p.content_end > s
                     else [{"insertText": {"location": {"index": s}, "text": new}}])
        if label != cat:                                 # the label text only (it keeps its bold run)
            s, e = p.at(0), p.at(p.body.index(":"))
            reqs += _replace(s, e, label)
        if reqs:
            ops.append(Op(p.at(0), reqs, f"skills line {i + 1}: {label}"))
    return ops + creations


def build_plan_requests(layout, bank, sel):
    ops = sorted(build_plan_ops(layout, bank, sel), key=lambda o: o.anchor, reverse=True)
    return [r for o in ops for r in o.requests]
