"""The nodes. Each one calls the existing component code and returns a JSON-safe state update; a node
that raises records "node: error" and the run goes on where that's safe (a failed sync blocks sending,
since replies and bounces may be stale)."""
import functools
import json
from datetime import timedelta

from ..followup.run import FollowupRun
from ..gmail.watcher import sync_mailbox
from ..writer.send_new import SendNewRun


def _plain(x):
    return json.loads(json.dumps(x, default=lambda o: dict(o) if hasattr(o, "keys") else str(o)))


def guarded(name):
    def deco(fn):
        @functools.wraps(fn)
        def wrapped(state, deps):
            from langgraph.errors import GraphInterrupt
            deps.out(f"== {name}")
            try:
                upd = fn(state, deps) or {}
            except GraphInterrupt:
                raise
            except Exception as e:
                msg = f"{name}: {type(e).__name__}: {str(e)[:300]}"
                deps.out(f"  error: {msg}")
                upd = {"errors": [msg]}
                if name in ("sync", "safeguards"):
                    upd["blocked"] = [f"{name} failed: nothing is sent this run"]
            upd["done"] = [name]
            return _plain(upd)
        wrapped.node_name = name
        return wrapped
    return deco


def _today(deps):
    from zoneinfo import ZoneInfo
    from datetime import datetime
    tz = ZoneInfo(deps.cfg["schedule"]["tz"])
    now = deps.now or datetime.now(tz)
    now = now.replace(tzinfo=tz) if now.tzinfo is None else now.astimezone(tz)
    return now, now.date()


@guarded("sync")
def sync(state, deps):
    """Inbox watcher on every authorized mailbox (Gmail is only read; the DB is updated)."""
    conn = deps.connect()
    _, today = _today(deps)
    found, upd = [], {}
    for mb in deps.mailboxes:
        try:
            sync_mailbox(conn, deps.gmail(mb), mb, apply=True, today=today, bounced_path=deps.bounced_path,
                         classify=deps.classify,
                         out=lambda line: (found.append(" ".join(line.split())) if line.strip().startswith(
                             ("reply ", "auto ", "bounce ", "state ")) else None))
        except Exception as e:
            upd.setdefault("errors", []).append(f"sync {mb}: {type(e).__name__}: {e}")
            if mb == deps.cfg["sender"]["mailbox"]:
                upd.setdefault("blocked", []).append(f"sync of {mb} failed: nothing is sent this run")
    if deps.cfg["sender"]["mailbox"] not in deps.mailboxes:
        upd.setdefault("blocked", []).append(f"{deps.cfg['sender']['mailbox']} is not authorized")
    upd["sync"] = {"mailboxes": deps.mailboxes, "found": found}
    return upd


@guarded("safeguards")
def safeguards(state, deps):
    """Bounce safeguard + daily / per-run caps (send-new's own rules) -> state.caps."""
    conn = deps.connect()
    now, today = _today(deps)
    if state.get("blocked"):
        return {"caps": {"allowed": 0, "notes": list(state["blocked"])}}
    snr = SendNewRun(conn, deps.cfg, gmail=deps.gmail(deps.cfg["sender"]["mailbox"]),
                     address=deps.sender_address(conn), now=now, dry_run=True, out=lambda *_: None)
    cap, already = snr.daily_cap(), snr.sent_today()
    fe = deps.cfg["first_email"]
    allowed = max(0, min(cap - already, fe["max_new_per_run"]))
    notes = list(snr.report.caps)
    if deps.cfg["schedule"]["weekdays_only"] and today.weekday() >= 5:
        allowed = 0
        notes.append(f"{today:%A}: weekdays_only")
    notes.append(f"{already} new emails sent today, daily cap {cap}, per-run cap {fe['max_new_per_run']}: "
                 f"up to {allowed} this run")
    return {"caps": {"cap": cap, "sent_today": already, "allowed": allowed, "notes": notes}}


@guarded("followups")
def followups(state, deps):
    """Component 4 on the cold leads that are due (fresh-thread check before each)."""
    if state.get("blocked"):
        return {"skipped": [["followups", "; ".join(state["blocked"])]]}
    conn = deps.connect()
    now, _ = _today(deps)
    fu = FollowupRun(conn, deps.cfg, gmail_factory=deps.gmail, mailboxes=deps.mailboxes, now=now, classify=deps.classify,
                     dry_run=state.get("shadow", True), sleep=deps.sleep, rand=deps.rand, out=deps.out,
                     logs_dir=deps.logs_dir, bounced_path=deps.bounced_path)
    fu.use_gmail(deps.gmail(deps.cfg["sender"]["mailbox"]), deps.sender_address(conn))
    fu.mark_no_reply()
    fu.send_followups()
    rep = fu.finish(publish_report=False)
    return {"followups": {"md": rep.markdown(), "sent": rep.sent, "planned": [
        {k: p.get(k) for k in ("name", "company", "to", "words")} for p in rep.planned], "errors": rep.errors,
        "your_move": [dict(r) for r in rep.your_move]}}


@guarded("source")
def source(state, deps):
    """Component 7, on the configured RUNs only; accepted prospects wait for intake (status 'new')."""
    rc = deps.cfg["run"]
    if not rc.get("source", True) or state["run_number"] not in rc.get("source_runs", [1]):
        return {"skipped": [["source", f"RUN {state['run_number']} isn't in [run] source_runs"]]}
    from ..resume import bank as B, merge as MG
    from ..sourcing import run as SR
    conn = deps.connect()
    _, today = _today(deps)
    try:
        r = deps.cfg["resume"]
        bank = B.eligible(B.load(r["bank_path"]), MG.load_conflicts(r["conflicts_path"]))
    except Exception:
        bank = {"skills": [], "experience": [], "projects": []}
    llm = (deps.sourcing_llm_factory or deps.llm_factory)()
    rep = (deps.source or SR.run)(conn, deps.cfg, llm=llm, fetch=deps.fetch_factory(), bank=bank,
                                  dry_run=False, today=today, check=deps.check, out=deps.out, queue=False)
    return {"source": {"found": rep.get("found"), "dropped": rep.get("dropped"),
                       "accepted": rep.get("accepted", []), "new_roles": (rep.get("monitored") or {}).get("new", []),
                       "credits": rep.get("credits"), "top": [
                           {k: t[k] for k in ("company", "title", "score")} for t in rep.get("top", [])[:10]]}}


@guarded("intake")
def intake(state, deps):
    """`queue add` the prospects waiting from the source node (verification, duplicates, cooldowns)."""
    from ..sourcing import run as SR
    conn = deps.connect()
    _, today = _today(deps)
    res = SR.intake_new_prospects(conn, deps.cfg, check=deps.check, today=today)
    verified = conn.execute("SELECT count(*) FROM leads WHERE origin = 'cold' AND state = 'verified'").fetchone()[0]
    return {"intake": {**res, "verified_leads": verified}}


@guarded("compose")
def compose(state, deps):
    """Component 5 writer + critic for verified leads without a draft, up to the remaining cap."""
    from ..writer import write
    conn = deps.connect()
    allowed = (state.get("caps") or {}).get("allowed", 0)
    pending = conn.execute("""SELECT count(*) FROM drafts d JOIN leads l ON l.id = d.lead_id
                              WHERE d.status = 'approved' AND l.state = 'verified'""").fetchone()[0]
    room = max(0, allowed - pending)
    leads = write.leads_to_write(conn)[:room]
    model = deps.llm_factory() if leads else None
    out = {"written": [], "approved": 0, "rejected": 0, "error": 0, "room": room, "already_approved": pending}
    for lead in leads:
        try:
            r = write.write_lead(conn, deps.cfg, lead, model, store=True)
        except write.ComposeAborted as e:
            return {"compose": out, "errors": [f"compose: {e.error} (fix {e.error.env_var})"]}
        st = r.final.status
        out["written"].append({"lead_id": lead["id"], "company": lead["company"], "status": st})
        out["approved" if r.approved else ("error" if st == "error" else "rejected")] += 1
    return {"compose": out}


def _approved_queue(conn):
    return [dict(r) for r in conn.execute(
        """SELECT d.id AS draft_id, d.lead_id, d.subject, l.company, c.email FROM drafts d
           JOIN leads l ON l.id = d.lead_id JOIN contacts c ON c.id = l.contact_id
           WHERE d.status = 'approved' AND l.state = 'verified' AND l.origin = 'cold' ORDER BY d.id""")]


@guarded("tailor")
def tailor(state, deps):
    """Tailored resumes for approved drafts when [resume] tailor = true; a failure keeps the base resume."""
    if not deps.cfg["resume"].get("tailor"):
        return {"skipped": [["tailor", "[resume] tailor = false: the base resume is attached"]]}
    from ..resume import versions as V
    conn = deps.connect()
    out = {"tailored": [], "base_resume": []}
    for d in _approved_queue(conn):
        if V.tailored_for(conn, deps.cfg, d["lead_id"]):
            out["tailored"].append({"lead_id": d["lead_id"], "company": d["company"], "status": "already passed"})
            continue
        try:
            status = deps.tailor(conn, deps.cfg, d["lead_id"]) if deps.tailor else "error: no tailor configured"
        except Exception as e:
            status = f"error: {type(e).__name__}: {e}"
        if status in ("rejected", "error"):    # a bare status: the stored version says why
            status = V.failure_reason(V.latest(conn, d["lead_id"], status=None)) or status
        if status == "passed":
            out["tailored"].append({"lead_id": d["lead_id"], "company": d["company"], "status": status})
        else:
            out["base_resume"].append({"lead_id": d["lead_id"], "company": d["company"], "why": status})
    return {"tailor": out}


@guarded("approve")
def approve(state, deps):
    """auto: every approved draft passes. review: pause (interrupt) until `coldstart approve` / `reject`."""
    from langgraph.types import interrupt
    conn = deps.connect()
    drafts = _approved_queue(conn)
    mode = deps.cfg["run"]["approval"]
    ids = [d["draft_id"] for d in drafts]
    if mode == "auto" or not ids:
        return {"approval": {"mode": mode, "approved": ids, "rejected": []}}
    decision = interrupt({"drafts": drafts})            # resumed by Command(resume={...})
    rejected = [int(x) for x in decision.get("reject") or []]
    pick = decision.get("approve")
    approved = ids if pick == "all" else [int(x) for x in pick or [] if int(x) in ids]
    approved = [i for i in approved if i not in rejected]
    conn = deps.connect()
    with conn:
        for i in rejected:
            conn.execute("UPDATE drafts SET status = 'rejected' WHERE id = ? AND status = 'approved'", (i,))
    return {"approval": {"mode": mode, "approved": approved, "rejected": rejected}}


@guarded("send")
def send(state, deps):
    """send-new for the approved drafts (pacing, retries, attachments), within the caps. Shadow: plans only."""
    if state.get("blocked"):
        return {"skipped": [["send", "; ".join(state["blocked"])]]}
    conn = deps.connect()
    now, _ = _today(deps)
    ids = (state.get("approval") or {}).get("approved") or []
    snr = SendNewRun(conn, deps.cfg, gmail=deps.gmail(deps.cfg["sender"]["mailbox"]),
                     address=deps.sender_address(conn), now=now, dry_run=state.get("shadow", True),
                     only_drafts=ids, sleep=deps.sleep, rand=deps.rand, out=deps.out, logs_dir=deps.logs_dir)
    rep = snr.run(publish_report=False)
    keep = ("name", "company", "to", "subject", "words", "draft_id", "attachment")
    return {"send": {"md": rep.markdown(), "sent": [{k: p.get(k) for k in keep} for p in rep.sent],
                     "planned": [{k: p.get(k) for k in keep} for p in rep.planned], "errors": rep.errors}}


@guarded("report")
def report(state, deps):
    """The combined report: saved to data/logs, emailed to yourself (not in shadow: no Gmail writes)."""
    from ..reporting import publish
    from . import shadow as SH
    conn = deps.connect()
    now, today = _today(deps)
    shadow = state.get("shadow", True)
    md = [f"# Coldstart RUN {state['run_number']} – {today.isoformat()} {now:%H:%M %Z}"
          f" ({'SHADOW: no Gmail writes' if shadow else deps.cfg['sender']['mode']})", ""]
    md.append("Nodes: " + " → ".join(state.get("done", []) + ["report"]))
    for node, why in state.get("skipped", []):
        md.append(f"> skipped {node}: {why}")
    md.append("")
    upd = {}
    if shadow:   # first, so it's what you see: the point of a shadow run
        if state.get("blocked"):
            md += [f"## {SH.TITLE}", "", f"_not compared: {'; '.join(state['blocked'])}_", ""]
        else:
            planned = [{"to": p["to"], "company": p["company"]} for p in (state.get("send") or {}).get("planned", [])]
            fups = [{"to": p["to"], "company": p["company"]} for p in (state.get("followups") or {}).get("planned", [])
                    if p.get("to")]
            try:
                res = SH.compare(conn, deps.cfg, deps.gmail(deps.cfg["sender"]["mailbox"]), planned=planned,
                                 planned_followups=fups, address=deps.sender_address(conn), today=today,
                                 check=deps.check or (lambda e: {"verdict": "SEND", "reasons": []}))
                md.append(SH.markdown(res))
                upd["shadow_cmp"] = res
            except Exception as e:
                md += [f"## {SH.TITLE}", "", f"_comparison failed: {type(e).__name__}: {e}_", ""]
    caps = state.get("caps") or {}
    if caps:
        md += ["## Caps"] + [f"- {n}" for n in caps.get("notes", [])] + [""]
    sync_ = state.get("sync") or {}
    md += [f"## Replies and bounces ({len(sync_.get('found', []))})"] + [f"- {x}" for x in sync_.get("found", [])] \
        + (["- none"] if not sync_.get("found") else []) + [""]
    if state.get("followups"):
        md.append(state["followups"]["md"])
    if state.get("send"):
        md.append(state["send"]["md"])
    your_move = [f"- {r.get('company')} ({r.get('name') or r.get('email')}): {r.get('state')}, due "
                 f"{r.get('next_action_at')}" for r in (state.get("followups") or {}).get("your_move", [])]
    src = state.get("source") or {}
    your_move += [f"- {n['company']} (lead #{n['lead_id']}, {n['state']}): new role {n['title']} {n['url']}"
                  for n in src.get("new_roles", [])]
    md += [f"## Your move ({len(your_move)})"] + (your_move or ["- none"]) + [""]
    if src:
        md += ["## Sourcing", f"- found {src.get('found')}, dropped {src.get('dropped')}",
               f"- accepted {len(src.get('accepted', []))}; credits {src.get('credits')}", ""]
    it = state.get("intake") or {}
    if it:
        md += [f"## Intake: {len(it.get('queued', []))} queued, {len(it.get('refused', []))} refused"]
        md += [f"- refused {c} <{e}>: {why}" for c, e, why in it.get("refused", [])] + [""]
    cp = state.get("compose") or {}
    if cp:
        md += [f"## Compose: {cp['approved']} approved, {cp['rejected']} rejected, {cp['error']} error "
               f"(room for {cp['room']})", ""]
    tl = state.get("tailor") or {}
    if tl:
        md += [f"## Tailor: {len(tl.get('tailored', []))} tailored"] + \
              [f"- base resume for {x['company']} (lead #{x['lead_id']}): {x['why']}" for x in tl.get("base_resume", [])] + [""]
    ap = state.get("approval") or {}
    if ap:
        md += [f"## Approval ({ap['mode']}): {len(ap['approved'])} approved, {len(ap['rejected'])} rejected", ""]
    errs = state.get("errors", [])
    if errs:
        md += [f"## Errors ({len(errs)})"] + [f"- {e}" for e in errs] + [""]
    text = "\n".join(md).rstrip() + "\n"
    gmail = None if shadow else deps.gmail(deps.cfg["sender"]["mailbox"])
    publish(text, title=f"Coldstart RUN {state['run_number']}", today=today, logs_dir=deps.logs_dir, gmail=gmail,
            address=None if shadow else deps.sender_address(conn),
            email=(not shadow) and deps.cfg["sender"]["mode"] == "send", active=True, out=deps.out)
    upd["report"] = {"path": f"{deps.logs_dir}/last_run.md", "md": text}
    return upd


ORDER = ["sync", "safeguards", "followups", "source", "intake", "compose", "tailor", "approve", "send", "report"]
NODES = {"sync": sync, "safeguards": safeguards, "followups": followups, "source": source, "intake": intake,
         "compose": compose, "tailor": tailor, "approve": approve, "send": send, "report": report}
