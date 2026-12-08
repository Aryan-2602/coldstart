"""`coldstart` command line.

  coldstart db init
  coldstart import
  coldstart due [--date YYYY-MM-DD]
  coldstart show <company>
  coldstart list [--state S]
  coldstart move <lead_id> <state> [--note TEXT] [--reopen]
  coldstart set-next <lead_id> <YYYY-MM-DD>
  coldstart verify-contact <email>
  coldstart auth <personal|usc> [--scopes resume]
  coldstart sync [--mailbox M] [--since YYYY-MM-DD] [--apply] [--classify]
  coldstart followups [--dry-run] [--limit N] [--now ISO]
  coldstart report
  coldstart schedule install|uninstall
  coldstart queue add --csv FILE
  coldstart compose <lead_id|--all-verified> [--redo] [--dry-run]
  coldstart outbox [--status S] | outbox show <draft_id>
  coldstart send-new [--dry-run] [--limit N] [--now ISO]
  coldstart run [--dry-run] [--limit N] [--now ISO]
  coldstart resume extract [PDF] [--force] | check | suggest [--github U] [--site URL] [--linkedin-export DIR]
  coldstart resume tailor <lead_id> [--jd FILE] | show <lead_id> | markup [PDF] | render-base

DB path: data/coldstart.db, or $COLDSTART_DB.
"""
import argparse
import json
import sys
from datetime import date, datetime
from pathlib import Path

from .store import db, importers, states as S
from .verify import checker
from .gmail import auth as gauth

DATA = Path("data")
RECRUITERS_CSV = DATA / "Recruiter Emails Tracker - Recruiters.csv"
THREADS_CSV = DATA / "thread_ids.csv"
OUTREACH_CSV = DATA / "outreach_tracker.csv"
BOUNCED_TXT = DATA / "bounced.txt"
LOGS = DATA / "logs"


# ---- queries (importable for tests) ---------------------------------------

def due_leads(conn, on=None):
    on = (on or date.today()).isoformat() if not isinstance(on, str) else on
    terminal = tuple(S.TERMINAL)
    rows = conn.execute(
        f"""SELECT l.id, l.company, c.name AS contact, c.email, l.state, l.mailbox, l.thread_ref,
                   l.next_action_at
            FROM leads l LEFT JOIN contacts c ON c.id = l.contact_id
            WHERE l.next_action_at IS NOT NULL AND l.next_action_at <= ?
              AND l.state NOT IN ({','.join('?' * len(terminal))})
            ORDER BY l.next_action_at, l.company COLLATE NOCASE""",
        (on, *terminal)).fetchall()
    return [{**dict(r), "action": S.DUE_ACTION.get(r["state"], "manual")} for r in rows]


def set_next(conn, lead_id, day):
    day = date.fromisoformat(day).isoformat()
    with conn:
        cur = conn.execute("UPDATE leads SET next_action_at=?, updated_at=? WHERE id=?",
                           (day, datetime.now().isoformat(timespec="seconds"), lead_id))
        if cur.rowcount == 0:
            raise KeyError(f"no lead with id {lead_id}")
        conn.execute("INSERT INTO events(lead_id, type, at, detail) VALUES (?, 'note', ?, ?)",
                     (lead_id, datetime.now().isoformat(timespec="seconds"),
                      json.dumps({"next_action_at": day})))


def find_leads(conn, company):
    return conn.execute(
        "SELECT l.*, c.name AS contact, c.title AS contact_title, c.email, c.trust, c.verified_via "
        "FROM leads l LEFT JOIN contacts c ON c.id = l.contact_id "
        "WHERE l.company LIKE ? ORDER BY l.company", (f"%{company}%",)).fetchall()


# ---- output ---------------------------------------------------------------

def _table(rows, cols):
    if not rows:
        print("(none)")
        return
    w = {c: max(len(c), *(len(str(r[c] if r[c] is not None else "")) for r in rows)) for c in cols}
    print("  ".join(c.ljust(w[c]) for c in cols))
    for r in rows:
        print("  ".join(str(r[c] if r[c] is not None else "").ljust(w[c]) for c in cols).rstrip())


# ---- commands -------------------------------------------------------------

def cmd_db(a, conn):
    print(f"initialized {a.db}")


def cmd_import(a, conn):
    r = importers.import_recruiters(conn, a.recruiters, a.threads)
    print(f"recruiters: {r['created']} created, {r['updated']} updated")
    o = importers.import_outreach(conn, a.outreach, a.bounced)
    print(f"outreach:   {o['created']} created, {o['updated']} updated, {o['bounced']} bounced")


def cmd_due(a, conn):
    rows = due_leads(conn, a.date)
    print(f"due on or before {a.date or date.today().isoformat()}: {len(rows)}")
    _table(rows, ["id", "next_action_at", "company", "contact", "state", "mailbox", "thread_ref", "action"])


def cmd_show(a, conn):
    rows = find_leads(conn, a.company)
    if not rows:
        print(f"no lead matching {a.company!r}")
        return 1
    for r in rows:
        print(f"#{r['id']} {r['company']} [{r['state']}] origin={r['origin']} mailbox={r['mailbox']}")
        for k in ("role", "contact", "contact_title", "email", "trust", "verified_via", "thread_ref",
                  "next_action_at", "last_activity_at", "source", "subject", "highlights", "notes"):
            if r[k]:
                print(f"  {k:16} {r[k]}".replace("\n", "\n" + " " * 19))
        for e in conn.execute("SELECT type, at, detail FROM events WHERE lead_id=? ORDER BY id",
                              (r["id"],)):
            print(f"  - {e['at']} {e['type']} {e['detail'] or ''}")
        print()


def cmd_list(a, conn):
    q = ("SELECT l.id, l.company, c.name AS contact, l.origin, l.state, l.mailbox, l.next_action_at "
         "FROM leads l LEFT JOIN contacts c ON c.id = l.contact_id")
    args = ()
    if a.state:
        q, args = q + " WHERE l.state = ?", (a.state,)
    _table(conn.execute(q + " ORDER BY l.state, l.company COLLATE NOCASE", args).fetchall(),
           ["id", "company", "contact", "origin", "state", "mailbox", "next_action_at"])


def cmd_move(a, conn):
    fn = S.reopen if a.reopen else S.transition
    try:
        fn(conn, a.lead_id, a.state, note=a.note)
    except (S.IllegalTransition, KeyError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    print(f"lead {a.lead_id} -> {a.state}")


def cmd_set_next(a, conn):
    try:
        set_next(conn, a.lead_id, a.date)
    except (KeyError, ValueError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    print(f"lead {a.lead_id} next action on {a.date}")


def cmd_verify_contact(a, conn):
    row = conn.execute("SELECT id, email, verified_via FROM contacts WHERE email = ?",
                       (a.email,)).fetchone()
    if row is None:
        print(f"error: no contact {a.email}", file=sys.stderr)
        return 1
    use_dns = checker.dns_available()
    r = checker.check(row["email"], checker.load_set(a.suppress if Path(a.suppress).exists() else None),
                      set(), use_dns)
    print(f"{r['verdict']} {r['email']} {', '.join(r['reasons'])} (MX {'on' if use_dns else 'off'})")
    if r["verdict"] == "SEND":
        with conn:
            conn.execute("UPDATE contacts SET verified_via='checker', verified_at=? WHERE id=?",
                         (datetime.now().isoformat(timespec="seconds"), row["id"]))
        print("contact marked verified (checker)")
        return 0
    print("left unverified" + (f" (already verified via {row['verified_via']})" if row["verified_via"] else ""))
    return 1


def cmd_auth(a, conn):
    gauth.authorize(conn, a.mailbox, extra_scopes=a.scopes or ())


def cmd_sync(a, conn):
    from .gmail.client import GmailClient
    from .gmail.watcher import default_classifier, sync_mailbox
    if a.mailbox:
        boxes = [a.mailbox]
    else:
        boxes = [m for m in gauth.MAILBOXES if gauth.is_authorized(m)]
        for m in gauth.MAILBOXES:
            if m not in boxes:
                n = conn.execute("SELECT count(*) FROM leads WHERE mailbox=?", (m,)).fetchone()[0]
                print(f"[{m}] not authorized; skipping {n} leads (run `coldstart auth {m}`)")
        if not boxes:
            print("error: no mailbox is authorized: run `coldstart auth personal`", file=sys.stderr)
            return 2
    classify = default_classifier(out=lambda *_: None)   # every reply is classified (keyword rules if no LLM)
    if not classify.uses_llm:
        print("note: GEMINI_API_KEY is not set: replies are classified by keyword rules only")
    rc = 0
    for m in boxes:
        try:
            gmail = GmailClient(gauth.load_credentials(m), m)
            sync_mailbox(conn, gmail, m, since=a.since, apply=a.apply, bounced_path=a.bounced,
                         classify=classify)
        except gauth.AuthError as e:   # one mailbox failing must not stop the other
            print(f"error: {e}", file=sys.stderr)
            rc = 2
    return rc


def _load_cfg():
    from . import config
    return config.load()


def _gmail_factory(cfg, dry_run):
    from .gmail.client import GmailClient

    def factory(mb):
        creds = gauth.load_credentials(mb)
        if mb == cfg["sender"]["mailbox"] and cfg["sender"]["mode"] == "draft" and not dry_run:
            gauth.require_scope(creds, gauth.COMPOSE, mb, "draft mode")
        return GmailClient(creds, mb)
    return factory


def _cfg_or_exit():
    from .config import ConfigError
    try:
        return _load_cfg()
    except ConfigError as e:
        print(f"error: {e}", file=sys.stderr)
        return None


def _sender_address(conn, cfg, gmail):
    row = conn.execute("SELECT address FROM mailboxes WHERE name=?", (cfg["sender"]["mailbox"],)).fetchone()
    return row["address"] if row and row["address"] else gmail.profile()["emailAddress"]


def cmd_followups(a, conn):
    from .followup.run import FollowupRun
    if (cfg := _cfg_or_exit()) is None:
        return 2
    now = datetime.fromisoformat(a.now) if a.now else None
    boxes = [m for m in gauth.MAILBOXES if gauth.is_authorized(m)]
    from .gmail.watcher import default_classifier
    report = FollowupRun(conn, cfg, gmail_factory=_gmail_factory(cfg, a.dry_run), mailboxes=boxes, now=now,
                         classify=default_classifier(out=lambda *_: None),
                         dry_run=a.dry_run, limit=a.limit, logs_dir=str(LOGS), bounced_path=a.bounced).run()
    return 1 if report.errors else 0


def cmd_send_new(a, conn):
    from .writer.send_new import SendNewRun
    if (cfg := _cfg_or_exit()) is None:
        return 2
    gmail = _gmail_factory(cfg, a.dry_run)(cfg["sender"]["mailbox"])
    now = datetime.fromisoformat(a.now) if a.now else None
    report = SendNewRun(conn, cfg, gmail=gmail, address=_sender_address(conn, cfg, gmail), now=now,
                        dry_run=a.dry_run, limit=a.limit, logs_dir=str(LOGS)).run()
    return 1 if report.errors else 0


def _graph_deps(cfg, a, shadow):
    """Real Gmail / LLM / HTTP / Docs behind the graph's nodes."""
    from . import queue
    from .graph.deps import Deps
    from .sourcing import http
    from .writer import llm
    from .writer.llm import RetryingLLM, fallback_from_config

    def tailor(conn, cfg_, lead_id):
        """'passed', or why not: the critic violation, fidelity problem or page overflow it failed on."""
        import contextlib
        import io
        from types import SimpleNamespace
        from .resume import versions as V
        before = V.latest(conn, lead_id, status=None)
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            rc = _resume_tailor(SimpleNamespace(arg=str(lead_id), args=[str(lead_id)], jd=None), conn, cfg_,
                                cfg_["resume"])
        row = V.latest(conn, lead_id, status=None)
        if row is None or (before is not None and row["id"] == before["id"]):   # stopped before storing one
            lines = [x.removeprefix("error: ") for x in err.getvalue().splitlines() if x.strip()]
            return f"exit {rc}: {lines[0][:240]}" if lines else f"exit {rc}"
        return "passed" if row["status"] == "passed" and rc == 0 else (V.failure_reason(row) or row["status"])

    def sourcing_llm():
        seed = cfg["resume"].get("llm_seed")
        return RetryingLLM(llm.from_config(cfg, temperature=0.0, seed=seed), retries=4, jitter=True,
                           fallback=fallback_from_config(cfg, temperature=0.0, seed=seed))
    deps = Deps(cfg=cfg, db_path=a.db, gmail_factory=_gmail_factory(cfg, shadow),
                mailboxes=[m for m in gauth.MAILBOXES if gauth.is_authorized(m)],
                now=datetime.fromisoformat(a.now) if getattr(a, "now", None) else None,
                llm_factory=lambda: llm.writer_from_config(cfg), fetch_factory=http.Fetcher, tailor=tailor,
                check=queue.default_checker(getattr(a, "bounced", str(BOUNCED_TXT))), logs_dir=str(LOGS),
                bounced_path=getattr(a, "bounced", str(BOUNCED_TXT)))
    deps.sourcing_llm_factory = sourcing_llm
    from .gmail.watcher import default_classifier
    deps.classify = default_classifier(out=lambda *_: None)
    return deps


def _print_run_status(status, state, thread):
    if status == "already_done":
        print(f"{thread} already finished today (nodes: {', '.join(state.get('done', []))}); nothing redone. "
              f"`coldstart report` shows its report.")
    elif status == "waiting_approval":
        print(f"{thread} is waiting for approval ([run] approval = review): "
              f"`coldstart approve --all`, `coldstart approve <draft_id> ...` or `coldstart reject <draft_id>`")
    elif status == "nothing_waiting":
        print("no RUN is waiting for approval today")
    else:
        print(f"{thread}: {status}; nodes {' -> '.join(state.get('done', []))}"
              + (f"; {len(state.get('errors', []))} error(s)" if state.get("errors") else ""))
        rep = (state.get("report") or {}).get("md")
        if rep:
            print("\n" + rep)


def cmd_run(a, conn):
    """One scheduled RUN through the LangGraph graph (component 8): sync -> safeguards -> followups ->
    source -> intake -> compose -> tailor -> approve -> send -> report."""
    from .graph import build as G
    if (cfg := _cfg_or_exit()) is None:
        return 2
    shadow = True if (a.shadow or a.dry_run) else cfg["run"]["shadow"]
    deps = _graph_deps(cfg, a, shadow)
    status, state, thread = G.start(deps, run_number=a.run_number, shadow=shadow)
    _print_run_status(status, state, thread)
    return 1 if state and state.get("errors") else 0


def cmd_approve(a, conn):
    from .graph import build as G
    if (cfg := _cfg_or_exit()) is None:
        return 2
    deps = _graph_deps(cfg, a, cfg["run"]["shadow"])
    if a.cmd == "reject":
        decision = {"approve": [], "reject": a.draft_ids}
    elif a.all:
        decision = {"approve": "all", "reject": []}
    elif a.draft_ids:
        decision = {"approve": a.draft_ids, "reject": []}
    else:
        waiting = G.waiting_threads(deps)
        if not waiting:
            print("no RUN is waiting for approval today")
            return 0
        for tid, drafts in waiting:
            print(f"{tid} is waiting on {len(drafts)} draft(s):")
            for d in drafts:
                print(f"  #{d['draft_id']}  {d['company']} <{d['email']}>  {d['subject']}")
        print("approve with `coldstart approve --all` or `coldstart approve <id> ...`; `coldstart reject <id>`")
        return 0
    status, state, thread = G.resume(deps, decision, thread=a.thread)
    _print_run_status(status, state or {}, thread)
    return 0


def cmd_queue(a, conn):
    from . import queue
    if (cfg := _cfg_or_exit()) is None:
        return 2
    results = queue.add_csv(conn, cfg, a.csv, suppress_path=a.bounced)
    for r in results:
        if r.ok:
            print(f"added   row {r.row}: {r.company} <{r.email}> -> lead #{r.lead_id} (verified)")
        else:
            print(f"refused row {r.row}: {r.company or '?'} <{r.email or '?'}>: {r.reason}")
    ok = sum(r.ok for r in results)
    print(f"{ok} added, {len(results) - ok} refused")
    return 0


def _print_attempt(a, out=print):
    v = a.verdict
    out(f"  attempt {a.number}: {a.status.upper()}" + (f" (draft #{a.draft_id})" if a.draft_id else ""))
    if a.body:
        out(f"  Subject: {a.subject}   [{len(a.body.split())} words, middle {len(a.middle.split())}, link {a.link_choice}]")
        out("    " + a.body.replace("\n", "\n    "))
    j = (v.judge or {}) if v else {}
    if "honesty" in j:
        for k in ("honesty", "specificity", "tone"):
            out(f"  judge {k:11} {j[k]['score']}/5  {j[k].get('reason', '')}")
        if j.get("unsupported_statements"):
            out(f"  judge unsupported: {j['unsupported_statements']}")
    claims = a.output.get("aryan_claims", []) + a.output.get("company_claims", [])
    for c in claims:
        out(f"  claim: {c.get('text')!r} <- {c.get('fact_id') or 'quote: ' + repr(c.get('source_quote'))}")
    for x in a.violations:
        out(f"  ✗ {x}")
    if a.status == "approved":
        out("  ✓ rules, grounding and judge all pass")


def cmd_compose(a, conn):
    from .writer import llm, write
    if (cfg := _cfg_or_exit()) is None:
        return 2
    try:
        model = llm.writer_from_config(cfg)
    except llm.LLMError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    if a.all_verified:
        leads = write.leads_to_write(conn, redo=a.redo)
    elif a.lead_id is not None:
        row = write.lead_row(conn, a.lead_id)
        if row is None or row["origin"] != "cold" or row["state"] != "verified":
            print(f"error: lead {a.lead_id} is not a cold lead in state verified", file=sys.stderr)
            return 1
        leads = [row]
    else:
        print("error: give a lead id or --all-verified", file=sys.stderr)
        return 2
    if not leads:
        print("nothing to write: no verified cold leads without a draft")
    approved = errored = 0
    for lead in leads:
        print(f"== lead #{lead['id']} {lead['company']} <{lead['email']}> ({lead['recipient_kind']})"
              + ("  [dry run: drafts not stored]" if a.dry_run else ""))
        if a.redo and not a.dry_run:
            n = write.supersede(conn, lead["id"])
            if n:
                print(f"  superseded {n} earlier approved draft(s)")
        try:
            result = write.write_lead(conn, cfg, lead, model, store=not a.dry_run)
        except write.ComposeAborted as e:
            for att in e.result.attempts:
                _print_attempt(att)
            print(f"\nerror: {e.error}  (run stopped; no rewrites spent; fix {e.error.env_var} and re-run)",
                  file=sys.stderr)
            return 2
        for att in result.attempts:
            _print_attempt(att)
        approved += result.approved
        if result.final.status == "error":
            errored += 1
            print(f"  ! API unavailable after retries; lead #{lead['id']} left for the next run")
        print()
    print(f"{approved} approved, {len(leads) - approved - errored} rejected, {errored} error")
    return 0


def cmd_outbox(a, conn):
    if a.action == "show":
        if a.draft_id is None:
            print("error: outbox show <draft_id>", file=sys.stderr)
            return 2
        d = conn.execute("""SELECT d.*, l.company, c.email FROM drafts d JOIN leads l ON l.id = d.lead_id
                            JOIN contacts c ON c.id = l.contact_id WHERE d.id = ?""", (a.draft_id,)).fetchone()
        if d is None:
            print(f"error: no draft {a.draft_id}", file=sys.stderr)
            return 1
        print(f"draft #{d['id']} lead #{d['lead_id']} {d['company']} <{d['email']}> attempt {d['attempt']}: "
              f"{d['status']}  ({d['created_at']})")
        print(f"Subject: {d['subject']}\n\n{d['body']}\n")
        print(f"middle: {d['middle']!r}\nlink: {d['link_choice']}")
        for label, col in (("claims", "claims_json"), ("rules", "lint_json"), ("grounding", "grounding_json"),
                           ("judge", "judge_json")):
            print(f"\n{label}:\n{json.dumps(json.loads(d[col] or 'null'), indent=2, ensure_ascii=False)}")
        if d["sent_message_id"]:
            print(f"\nsent as Gmail message {d['sent_message_id']}")
        return 0
    q = """SELECT d.id, d.lead_id, d.attempt, d.status, d.subject, d.created_at, l.company FROM drafts d
           JOIN leads l ON l.id = d.lead_id"""
    args = ()
    if a.status:
        q, args = q + " WHERE d.status = ?", (a.status,)
    _table(conn.execute(q + " ORDER BY d.id", args).fetchall(),
           ["id", "lead_id", "company", "attempt", "status", "subject", "created_at"])


def cmd_report(a, conn):
    p = LOGS / "last_run.md"
    if not p.exists():
        print("no run recorded yet (dry runs are not saved)")
        return 1
    print(p.read_text(), end="")


def cmd_schedule(a, conn):
    from .config import ConfigError
    from .followup import schedule
    if a.action == "uninstall":
        return schedule.uninstall()
    try:
        cfg = _load_cfg()
    except ConfigError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    return schedule.install(cfg, Path.cwd())


# ---- resume (component 6) -------------------------------------------------

def _llm_or_exit(cfg, **kw):
    from .writer import llm
    try:
        return llm.from_config(cfg, **kw)
    except llm.LLMError as e:
        print(f"error: {e}", file=sys.stderr)
        return None


def cmd_resume(a, conn):
    from .resume import bank as B
    if (cfg := _cfg_or_exit()) is None:
        return 2
    rc = cfg["resume"]
    a.args = a.arg if isinstance(a.arg, list) else ([a.arg] if a.arg else [])
    a.arg = a.args[0] if a.args else None
    try:
        return {"extract": _resume_extract, "check": _resume_check, "suggest": _resume_suggest,
                "tailor": _resume_tailor, "show": _resume_show, "markup": _resume_markup,
                "render-base": _resume_render_base, "merge": _resume_merge,
                "review": _resume_review}[a.action](a, conn, cfg, rc)
    except B.BankError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1


def _resume_extract(a, conn, cfg, rc):
    from .resume import extract as X
    pdf = Path(a.arg or cfg["sender"]["resume_path"])
    if not pdf.exists():
        print(f"error: no PDF at {pdf}", file=sys.stderr)
        return 1
    if (model := _llm_or_exit(cfg)) is None:
        return 2
    from .writer.llm import RetryingLLM
    try:
        bank = X.extract(pdf, RetryingLLM(model), rc["bank_path"], force=a.force)
    except X.ExtractionError as e:
        print(f"error: {e}\nnothing written.", file=sys.stderr)
        return 1
    n_b = sum(len(s["bullets"]) for s in bank["experience"] + bank["projects"])
    print(f"wrote {rc['bank_path']}: {len(bank['experience'])} roles, {len(bank['projects'])} projects, "
          f"{n_b} bullets, {len(bank['skills'])} skills; every field verified against {pdf.name}")
    print("next: review titles (approved_titles) and skill levels, then set reviewed: true")
    return 0


def _resume_check(a, conn, cfg, rc):
    from .resume import bank as B
    bank = B.load(rc["bank_path"])
    problems = B.check(bank)
    for p in problems:
        print(f"  {p}")
    if problems:
        print(f"{rc['bank_path']}: {len(problems)} problem(s)")
        return 1
    print(f"{rc['bank_path']}: valid; reviewed: {str(bank['reviewed']).lower()}")
    if not bank["reviewed"]:
        print(B.REVIEW_MSG)
    from .resume import skills as SK
    typed = SK.assign_types(bank)
    if typed:
        B.save(bank, rc["bank_path"])
        print(f"typed {len(typed)} skill(s) (language | framework | ml_method | data_infra | tool):")
        for name, t, certain in typed:
            print(f"  {name}: {t}" + ("" if certain else "   <- a guess: check it (marked in bank.yaml)"))
        bank = B.load(rc["bank_path"])
    return _resume_evidence(a, cfg, rc, bank)


def _resume_evidence(a, cfg, rc, bank):
    """Find (LLM) and verify (code) the skills the bullets name -> skills_evidence.yaml. Runs when the
    file is missing, was built from another bank.yaml, or with --force."""
    from .resume import bank as B, skills as SK
    path, sha = rc["skills_evidence_path"], B.sha256_file(rc["bank_path"])
    if SK.is_stale(path, sha) or a.force:
        if (model := _llm_or_exit(cfg)) is None:
            print(f"(skills evidence not built: {path} needs the LLM)")
            return 2
        from .writer.llm import LLMError, RetryingLLM
        try:
            kept, rejected = SK.build_evidence(bank, RetryingLLM(model))
        except LLMError as e:
            print(f"error: skills evidence: {e}", file=sys.stderr)
            return 2
        SK.save_evidence(path, kept, sha)
        print(f"wrote {path}: {len(kept)} skills named in your bullets")
        for n, why in rejected:
            print(f"  dropped {n!r}: {why}")
    entries, notes = SK.load_evidence(path, bank, sha)
    for n in notes:
        print(f"note: {n}")
    for status in ("candidate", "in bank", "excluded: familiar"):
        hits = [e for e in entries if e["status"] == status]
        if hits:
            print(f"  {status} ({len(hits)}): " + ", ".join(f"{e['name']} [{', '.join(e['bullets'])}]" for e in hits))
    return 0


def _resume_suggest(a, conn, cfg, rc):
    from .resume import bank as B, suggest as G
    bank = B.load_checked(rc["bank_path"], reviewed=False)
    gh, site = a.github or rc.get("github"), a.site or rc.get("site")
    if not (gh or site or a.linkedin_export):
        print("error: give --github USER, --site URL and/or --linkedin-export DIR", file=sys.stderr)
        return 2
    import urllib.error
    sources = []
    try:
        if gh:
            sources += G.github_sources(gh)
        if site:
            sources += G.site_sources(site)
    except (urllib.error.URLError, TimeoutError, ValueError) as e:
        print(f"error: fetching sources failed: {e}", file=sys.stderr)
        return 1
    if a.linkedin_export:
        sources += G.linkedin_sources(a.linkedin_export)
    print(f"read {len(sources)} source(s)")
    if (model := _llm_or_exit(cfg)) is None:
        return 2
    from .writer.llm import RetryingLLM
    keep, dropped = G.suggest(bank, sources, RetryingLLM(model))
    G.write(keep, rc["suggestions_path"])
    for d in dropped:
        print(f"  dropped: {d}")
    print(f"wrote {rc['suggestions_path']}: {len(keep['bullets'])} bullets, {len(keep['projects'])} projects, "
          f"{len(keep['skills'])} skills (nothing added to the bank: move entries by hand)")
    return 0


def _gdocs_client(cfg):
    from .resume.gdocs import GoogleClients
    mb = cfg["resume"]["gdocs_mailbox"]
    creds = gauth.load_credentials(mb)
    for sc in (gauth.DOCS, gauth.DRIVE):
        gauth.require_scope(creds, sc, mb, "rendering the resume through Google Docs")
    return GoogleClients(creds)


def _resume_markup(a, conn, cfg, rc):
    """Recover bold runs and links from the PDF into bank bullets (**bold**, [text](url))."""
    import shutil

    from .resume import bank as B, markup as M
    pdf = Path(a.arg or cfg["sender"]["resume_path"])
    bank = B.load_checked(rc["bank_path"], reviewed=False)
    backup = Path(str(rc["bank_path"]) + ".bak")
    shutil.copy(rc["bank_path"], backup)
    bank, changed, missing = M.merge(bank, pdf)
    B.save(bank, rc["bank_path"])
    print(f"{rc['bank_path']}: markup added to {len(changed)} bullet(s); backup in {backup}")
    for m in missing:
        print(f"  left as is (its text isn't in {pdf.name}): {m}")
    print("approved_titles, skill levels, reviewed and every other field are unchanged")
    return 0


def _resume_merge(a, conn, cfg, rc):
    import shutil

    from .resume import bank as B, merge as MG
    main = Path(cfg["sender"]["resume_path"])
    pdfs = [Path(x) for x in a.args] if a.args else sorted(
        p for p in Path(rc["bank_path"]).parent.glob("*.pdf") if p.resolve() != main.resolve())
    if not pdfs:
        print("no other resume PDFs found")
        return 0
    bank = B.load_checked(rc["bank_path"], reviewed=False)
    if (model := _llm_or_exit(cfg)) is None:
        return 2
    from .writer.llm import RetryingLLM
    conflicts = MG.load_conflicts(rc["conflicts_path"])
    m = MG.merge_pdfs(bank, conflicts, pdfs, RetryingLLM(model), main_source=bank.get("main_source") or main.name,
                      comments=B.comments_of(rc["bank_path"]))
    problems = B.check(m.bank)
    if problems:
        print("error: the merged bank is invalid (nothing written):\n  " + "\n  ".join(problems), file=sys.stderr)
        return 1
    backup = Path(rc["bank_path"]).with_suffix(".pre-merge.yaml")
    shutil.copy(rc["bank_path"], backup)
    B.save(m.bank, rc["bank_path"])
    MG.save_conflicts(rc["conflicts_path"], m.conflicts)
    r = m.report
    print(f"\nwrote {rc['bank_path']} (backup: {backup}) and {rc['conflicts_path']}")
    print(f"  same as a bullet already in the bank: {r['same']}")
    for k in ("added_roles", "added_projects", "added_bullets", "added_achievements", "added_skills"):
        print(f"  {k.replace('_', ' ')}: {len(r[k])}" + (f"  ({', '.join(map(str, r[k]))})" if r[k] else ""))
    for bid, other, why in r["excluded"]:
        print(f"  excluded {bid}: contradicts standard resume ({other}: {why})")
    for bid, other, why, was in r["policy_excluded"]:
        print(f"  excluded {bid}: contradicts standard resume ({other}: {why})"
              + ("  [it was approved: the standard resume wins]" if was is True else ""))
    if r["conflicts_dropped"]:
        print(f"  conflicts dropped (you had already excluded every item): {', '.join(r['conflicts_dropped'])}")
    if r["junk_skills"]:
        print(f"  junk skill strings dropped (> 4 words): {'; '.join(r['junk_skills'])}")
    print(f"  conflicts: {len(set(r['conflicts']))}; titles seen: "
          + (", ".join(f"{i}: {t}" for i, t in r["titles_seen"]) or "none"))
    print("next: `coldstart resume review` (unreviewed items are left out of tailoring until approved)")
    return 0


def _resume_review(a, conn, cfg, rc):
    from .resume import bank as B, merge as MG
    bank = B.load_checked(rc["bank_path"], reviewed=False)
    conflicts = MG.load_conflicts(rc["conflicts_path"])
    notes = B.comments_of(rc["bank_path"])
    if a.approve:
        n = B.approve(bank, a.approve, notes)
        problems = B.check(bank)
        if problems:
            print("error: " + "; ".join(problems), file=sys.stderr)
            return 1
        B.save(bank, rc["bank_path"])
        print(f"approved {n} item(s)")
    items = B.pending(bank, conflicts, notes)
    if not items:
        print("nothing waiting for review")
        return 0
    labels = {"role": "New roles", "project": "New projects", "title": "Titles seen on other resumes",
              "bullet": "New bullets (alternatives in a role's pool)", "achievement": "New achievements",
              "skill": "Skills only on other resumes (level: unreviewed)", "conflict": "Conflicts (resume/conflicts.yaml)"}
    for kind, title in labels.items():
        rows = [x for x in items if x[0] == kind]
        if not rows:
            continue
        print(f"\n{title} ({len(rows)}):")
        for _, i, label, src in rows:
            print(f"  [{i}] {label}" + (f"   <- {src}" if src else ""))
    print("\nLeft out of tailoring until approved. Approve with `coldstart resume review --approve ID ...`, "
          "or edit bank.yaml (reviewed: true / level). Conflicts: set `chosen:` in conflicts.yaml.")
    return 0


def _resume_render_base(a, conn, cfg, rc):
    """Copy the template doc with NO changes, export it, and compare with the original PDF."""
    from datetime import date as _date

    from .resume import bank as B, gdocs, versions as V
    original = Path(cfg["sender"]["resume_path"])
    if not original.exists():
        print(f"error: no original resume PDF at {original}", file=sys.stderr)
        return 1
    if not rc["template_doc_id"]:
        print("error: set [resume] template_doc_id (from your resume Google Doc's URL)", file=sys.stderr)
        return 2
    client = _gdocs_client(cfg)
    out = Path(rc["out_dir"]) / f"base-check_{_date.today().isoformat()}.pdf"
    try:
        doc_id, pdf, problems = gdocs.render_base(client, rc, day=_date.today(), out_path=out, original_pdf=original)
    except gdocs.TemplateWriteError:
        raise
    except Exception as e:
        print(f"error: Google Docs/Drive call failed: {type(e).__name__}: {e}", file=sys.stderr)
        return 1
    V.store_base_check(conn, template_doc_id=rc["template_doc_id"], original_sha256=B.sha256_file(original),
                       doc_id=doc_id, path=out, problems=problems)
    print(f"copied the template (content unchanged) -> https://docs.google.com/document/d/{doc_id}/edit")
    print(f"exported {out}")
    copy_doc = client.get(doc_id)
    tpl = Path(out).with_name("template.json")          # the layout model calibrates against this + the export
    tpl.write_text(json.dumps(copy_doc))
    if Path(rc["bank_path"]).exists():
        layout = gdocs.map_layout(copy_doc, B.load(rc["bank_path"]), Path(cfg["sender"]["resume_path"]).name)
        n = sum(len(s.bullets) for s in layout.sections.values())
        print(f"mapped to the bank: {len(layout.sections)} sections, {n} bullets, {len(layout.skills)} skill lines")
        for p in layout.problems:
            print(f"  ! {p}")
    if problems:
        print("FAILED: the copy's export differs from your resume PDF:")
        for p in problems:
            print(f"  - {p}")
        print("tailoring stays blocked until render-base passes")
        return 1
    print("PASSED: identical page size, content edges, fonts and sizes, and line pitch; tailoring is allowed")
    return 0


def _print_tailor_attempt(att):
    print(f"  attempt {att.number}: {att.status.upper()}")
    for v in att.violations:
        print(f"    - {v}")


def _resume_tailor(a, conn, cfg, rc):
    from datetime import date as _date

    from .resume import bank as B, render as R, tailor as T, versions as V
    from .writer import write
    if a.arg is None or not a.arg.isdigit():
        print("error: resume tailor <lead_id>", file=sys.stderr)
        return 2
    full_bank = B.load_checked(rc["bank_path"])       # refuses while reviewed: false
    from .resume import merge as MG
    bank = B.eligible(full_bank, MG.load_conflicts(rc["conflicts_path"]))   # unreviewed / conflicting items left out
    lead = write.lead_row(conn, int(a.arg))
    if lead is None:
        print(f"error: no lead {a.arg}", file=sys.stderr)
        return 1
    jd = Path(a.jd).read_text() if a.jd else ""
    src = T.source_text(lead, jd)
    from .resume import skills as SK
    evidence, notes = SK.load_evidence(rc["skills_evidence_path"], bank, B.sha256_file(rc["bank_path"]))
    for n in notes:
        print(f"note: {n}")
    cands = SK.candidates(bank, evidence)
    original = Path(cfg["sender"]["resume_path"])
    if rc["renderer"] == "gdocs":
        if not rc["template_doc_id"]:
            print("error: set [resume] template_doc_id (from your resume Google Doc's URL)", file=sys.stderr)
            return 2
        if not original.exists() or not V.base_check_passed(conn, rc["template_doc_id"], B.sha256_file(original)):
            print("error: `coldstart resume render-base` has not passed for this template and "
                  f"{original}; it must pass before any tailoring", file=sys.stderr)
            return 2
    if (model := _llm_or_exit(cfg, temperature=rc["llm_temperature"], seed=rc["llm_seed"])) is None:
        return 2
    bank_sha = B.sha256_file(rc["bank_path"])
    print(f"== lead #{lead['id']} {lead['company']}  (job text: {'--jd ' + a.jd if a.jd else 'company_context'})")
    try:
        result = T.tailor_lead(cfg, bank, lead, src, model, cands=cands)
    except T.TailorAborted as e:
        for att in e.result.attempts:
            _print_tailor_attempt(att)
        V.store(conn, lead["id"], status="error", bank_sha256=bank_sha, selection=None,
                critic=[[str(v) for v in x.violations] for x in e.result.attempts], gaps=None)
        print(f"\nerror: {e.error}  (fix {e.error.env_var} and re-run)", file=sys.stderr)
        return 2
    for att in result.attempts:
        _print_tailor_attempt(att)
    final = result.final
    critic = {"attempts": [x.verdict.as_json() if x.verdict else None for x in result.attempts], "jd": a.jd}
    if not result.approved:
        V.store(conn, lead["id"], status=final.status, bank_sha256=bank_sha, selection=final.selection,
                critic=critic, gaps=final.gaps)
        print(f"not tailored: {final.status}; sends keep using the base resume")
        return 1
    path = R.out_path(rc["out_dir"], lead["company"], _date.today())
    gdoc_id, problems, dropped_skills, dropped = None, [], [], []
    from .resume import layout as LY
    try:
        if rc["renderer"] == "gdocs":
            from .resume import fill
            base_pdf = V.base_check_path(conn, rc["template_doc_id"], B.sha256_file(original))
            if base_pdf is None or not base_pdf.exists():
                print("error: the base-check export is missing; re-run `coldstart resume render-base`", file=sys.stderr)
                return 2

            def widows(items, measure):
                accepted, log = T.widow_rewrites(model, None, bank, items, measure)
                for bid, outcome in log:
                    print(f"  widow {bid}: {outcome}")
                return accepted, log

            res = fill.render_optimized(_gdocs_client(cfg), rc, full_bank, bank, final.selection,
                                        company=lead["company"], day=_date.today(), out_path=path,
                                        original_pdf=original, base_pdf=base_pdf, main_source=original.name,
                                        job_text=src, keywords=(final.gaps or {}).get("keywords", []),
                                        widow_rewriter=widows, cands=cands)
            sel, gdoc_id, problems = res.selection, res.doc_id, res.problems
            critic["optimizer"] = res.report
            _print_optimizer(res.report)
        else:
            sel, dropped = R.render(bank, final.selection, path=path, template=rc.get("template"))
            print("note: renderer = typst: APPROXIMATE FORMAT (not your Google Doc)")
    except (R.RenderError, LY.LayoutError) as e:
        V.store(conn, lead["id"], status="rejected", bank_sha256=bank_sha, selection=final.selection,
                critic={**critic, "render": str(e)}, gaps=final.gaps)
        print(f"error: render failed: {e}", file=sys.stderr)
        return 1
    critic["dropped_to_fit"] = dropped
    critic["skills_dropped_to_fit"] = dropped_skills
    critic["renderer"] = rc["renderer"] + ("" if rc["renderer"] == "gdocs" else " (approximate format)")
    if problems:
        critic["fidelity"] = problems
        vid = V.store(conn, lead["id"], status="rejected", path=path, bank_sha256=bank_sha, selection=sel,
                      critic=critic, gaps=final.gaps, gdoc_id=gdoc_id)
        print(f"error: {path} (version #{vid}) differs from your resume's format, so it won't be attached:",
              file=sys.stderr)
        for p in problems:
            print(f"  - {p}", file=sys.stderr)
        return 1
    vid = V.store(conn, lead["id"], status="passed", path=path, bank_sha256=bank_sha, selection=sel,
                  critic=critic, gaps=final.gaps, gdoc_id=gdoc_id)
    print(f"wrote {path} (version #{vid}, 1 page, "
          + ("format identical to your resume, " if rc["renderer"] == "gdocs" else "")
          + "ATS text check passed"
          + (f", {critic['optimizer']['capacity']['fill']:.1%} full" if critic.get("optimizer") else "")
          + (f", dropped {len(dropped)} bullet(s) to fit" if dropped else "")
          + (f", dropped {len(dropped_skills)} skill(s) so every skills line fits" if dropped_skills else "") + ")"
          + (f"\n  Google Doc: https://docs.google.com/document/d/{gdoc_id}/edit" if gdoc_id else ""))
    _print_gaps(final.gaps)
    if not rc["tailor"]:
        print("note: [resume] tailor = false, so send-new still attaches the base resume")
    return 0


def _print_optimizer(rep, out=print):
    c = rep["capacity"]
    out(f"Page: {c['lines']} lines (template {c['base_lines']}, allowed {c['line_range'][0]}-{c['line_range'][1]}); "
        f"bottom {c['bottom']}pt of {c['capacity_bottom']}pt (min {c['min_bottom']}pt), {c['fill']:.1%} full")
    out("Skills scheme: " + " | ".join(f"{k}: {', '.join(v)}" for k, v in rep["scheme"]["chosen"].items()))
    if rep["scheme"].get("infra_line_added"):
        out(f"  added a {rep['scheme']['infra_line_added']!r} line: deployment-focused job, no line held cloud/infra skills")
    ld = rep["scheme"].get("languages_and_databases")
    if ld:
        out(f"  {ld['from']!r} filled < 60% alone: now {ld['label']!r}"
            + (f", with {', '.join(ld['moved'])} moved onto it" if ld["moved"] else ""))
    for label, f in (rep["scheme"].get("fill") or {}).items():
        out(f"  {label}: {f['fill']:.0%} of the line"
            + (f"; filled with {', '.join(f['added'])}" if f["added"] else "")
            + ("  (ran out of candidates of this type)" if f["short"] else ""))
    other = [f"{'+'.join(l)} ({n} lines, {'ok' if ok else 'drops a JD skill'})"
             for l, n, _, ok in rep["scheme"]["considered"] if l != list(rep["scheme"]["chosen"])]
    if other:
        out("  also considered: " + "; ".join(other))
    u = rep["units"]
    if u["blocks_added"] or u["blocks_dropped"]:
        out(f"Blocks added: {', '.join(u['blocks_added']) or 'none'}; dropped: {', '.join(u['blocks_dropped']) or 'none'}")
    for title, key in (("Units added", "added"), ("Units dropped", "dropped")):
        if u[key]:
            out(f"{title} (score / value):")
            for bid, sc, val, text in u[key]:
                out(f"  {bid}  {sc} / {val}  {text}")
    if rep.get("widow_rewrites"):
        out("Widows: " + "; ".join(f"{b}: {o}" for b, o in rep["widow_rewrites"]))
    if rep.get("widows"):
        out("Widows left (penalised): " + ", ".join(rep["widows"]))
    if len(rep.get("iterations") or []) > 1:
        out("Iterations: " + "; ".join(f"{i['lines']} lines -> {i['pages']}p, {i['bottom']}pt" for i in rep["iterations"]))


def _print_gaps(gaps):
    if not gaps:
        return
    print("gaps (in the job, not in your bank; never added): " + (", ".join(gaps["missing"]) or "none"))
    if gaps.get("familiar_only"):
        print("familiar only (in the bank, not listed): " + ", ".join(gaps["familiar_only"]))


def _resume_show(a, conn, cfg, rc):
    from .resume import bank as B, versions as V
    from .resume.textmatch import norm
    if a.arg is None or not a.arg.isdigit():
        print("error: resume show <lead_id>", file=sys.stderr)
        return 2
    row = V.latest(conn, int(a.arg), status=None)
    if row is None:
        print(f"lead {a.arg}: no tailored resume (sends use {cfg['sender']['resume_path']})")
        return 0
    print(f"version #{row['id']} lead #{row['lead_id']}: {row['status']}  ({row['created_at']})")
    if row["path"]:
        print(f"file: {row['path']}")
    if row["gdoc_id"]:
        print(f"Google Doc: https://docs.google.com/document/d/{row['gdoc_id']}/edit")
    bank = B.load(rc["bank_path"])
    if row["bank_sha256"] != B.sha256_file(rc["bank_path"]):
        print("note: bank.yaml has changed since this version was made")
    sel = json.loads(row["selection_json"] or "null")
    if not sel:
        print(row["critic_json"])
        return 0
    idx = B.bullet_index(bank)
    secs = B.sections(bank)
    print("\nTitles:")
    for e in bank["experience"]:
        t = sel["title_choice"].get(e["id"], e["official_title"])
        print(f"  {e['org']}: {t}" + ("" if t == e["official_title"] else f"   (official: {e['official_title']})"))
    print("\nBullets vs. the bank (= keep, ~ rephrased, - left out):")
    for sid, (kind, s) in secs.items():
        if kind == "project" and sid not in sel["projects"]:
            print(f"  [{s['name']}] - project left out")
            continue
        if kind == "experience" and "roles" in sel and sid not in sel["roles"]:
            print(f"  [{s['org']}] - role not shown" + ("  (unreviewed)" if s.get("reviewed") is False else ""))
            continue
        print(f"  [{s.get('org') or s.get('name')}]")
        chosen = {it["bank_id"]: it["text"] for it in sel["bullets"].get(sid, [])}
        for b in s["bullets"]:
            if b["id"] not in chosen:
                print(f"    - {b['text']}")
            elif norm(chosen[b["id"]]) == norm(b["text"]):
                print(f"    = {b['text']}")
            else:
                print(f"    ~ {b['text']}\n      -> {chosen[b['id']]}")
    if sel.get("achievements") is not None:
        print("  [Achievements]")
        chosen = {it["bank_id"]: it["text"] for it in sel["achievements"]}
        for x in bank.get("achievements") or []:
            if x["id"] not in chosen:
                print(f"    - {x['text']}")
            elif norm(chosen[x["id"]]) == norm(x["text"]):
                print(f"    = {x['text']}")
            else:
                print(f"    ~ {x['text']}\n      -> {chosen[x['id']]}")
    from .resume import skills as SK
    texts = SK.bullet_texts(bank)
    print("\nSkills vs. the base resume (+ added, - removed, ~ renamed):")
    for cat, d in SK.diff(bank, sel["skills"]).items():
        print(f"  {cat}: {', '.join(d['line']) or '(line removed)'}")
        for name, ids in d["added"]:
            print(f"    + {name}" + (f"   evidence: {', '.join(ids)}" if ids else "   (bank skill)"))
            for i in ids:
                if i in texts:
                    print(f"        [{i}] {texts[i][:110]}{'...' if len(texts[i]) > 110 else ''}")
        for a_, b_ in d["renamed"]:
            print(f"    ~ {a_} -> {b_}")
        if d["removed"]:
            print(f"    - {', '.join(d['removed'])}")
    critic = json.loads(row["critic_json"] or "{}")
    if critic.get("optimizer"):
        print()
        _print_optimizer(critic["optimizer"])
    if critic.get("skills_dropped_to_fit"):
        print("Skills dropped so their line fits: " + ", ".join(f"{n} ({c})" for c, n in critic["skills_dropped_to_fit"]))
    if critic.get("dropped_to_fit"):
        print("Dropped to fit one page: " + ", ".join(b for _, b in critic["dropped_to_fit"]))
    print()
    _print_gaps(json.loads(row["gaps_json"] or "null"))
    return 0


def cmd_source(a, conn):
    from .resume import bank as B, merge as MG
    from .sourcing import http, run as SR
    if (cfg := _cfg_or_exit()) is None:
        return 2
    if a.action == "report":
        SR.print_report(SR.last_report(conn))           # --last (the default): the latest run, dry or real
        return 0
    if (model := _llm_or_exit(cfg, temperature=0.0, seed=cfg["resume"].get("llm_seed"))) is None:
        return 2
    from .writer.llm import RetryingLLM, fallback_from_config
    fallback = fallback_from_config(cfg, temperature=0.0, seed=cfg["resume"].get("llm_seed"))
    # 429 / 500 / 503: 5 tries with exponential backoff + jitter, then the fallback model once
    model = RetryingLLM(model, retries=4, jitter=True, fallback=fallback)
    retry_ids = None
    if a.retry_failed:
        retry_ids = SR.failed_batch_ids(SR.last_report(conn))
        if not retry_ids:
            print("no failed HN batches in the last run")
            return 0
        print(f"retrying {len(retry_ids)} comments from the last run's failed HN batches")
    rc = cfg["resume"]
    try:
        bank = B.eligible(B.load(rc["bank_path"]), MG.load_conflicts(rc["conflicts_path"]))
    except B.BankError:
        bank = {"skills": [], "experience": [], "projects": []}
    from . import queue
    sources = tuple(a.only) if a.only else ("hn", "ats", "monitored")
    print(f"== source run{' (dry run: no paid lookups, nothing written)' if a.dry_run else ''}: {', '.join(sources)}")
    try:
        rep = SR.run(conn, cfg, llm=model, fetch=http.Fetcher(), bank=bank, dry_run=a.dry_run,
                     check=queue.default_checker(a.bounced), sources=sources, retry_ids=retry_ids)
    except SR.Interrupted as e:
        print("\ninterrupted (Ctrl-C): partial report of what finished\n")
        SR.print_report(e.report)
        return 130
    print()
    SR.print_report(rep)
    return 0


def cmd_watchlist(a, conn):
    from .sourcing import http, watchlist as W
    if (cfg := _cfg_or_exit()) is None:
        return 2
    path = cfg["sourcing"]["watchlist_file"]
    companies = W.load(path)
    fetch = http.Fetcher(timeout=10)
    if a.action == "list":
        for c in companies:
            print(f"  {c['name']:30} {c.get('domain', ''):25} {c.get('ats') or '-':10} {c.get('board_token') or '-'}")
        print(f"{len(companies)} companies, {sum(1 for c in companies if c.get('ats'))} with a public board")
        return 0
    if a.action == "add":
        if not a.name:
            print("error: watchlist add <name> --domain d [--ats ...] [--token ...]", file=sys.stderr)
            return 2
        e = W.add(companies, a.name, a.domain or "", a.ats, a.token, fetch=fetch)
        W.save(path, companies)
        print(f"{e['name']}: " + (f"{e['ats']} board {e['board_token']!r}" if e.get("ats") else
                                  "no public Greenhouse/Lever/Ashby board found (kept, not polled)"))
        return 0
    if a.action == "detect":
        # fill ats_cache for the companies in the DB (monitored) and watchlist entries without a board,
        # so later runs (dry runs included) read the cache instead of probing
        from .sourcing import boards as BD, monitor as M
        leads = M.db_leads(conn)
        todo = [{"name": l["company"], "domain": l["domain"]} for l in leads.values()]
        todo += [c for c in companies if not c.get("ats")]
        found, rep = BD.resolve(conn, fetch, todo, label="detect",
                                budget=cfg["sourcing"].get("step_budget_seconds", 90) * 4)
        print(f"{len(todo)} companies: {rep['cached']} already cached, {rep['detected']} probed; "
              f"{len(found)} with a board, {len(rep['no_board'])} without, {len(rep['errors'])} errors, "
              f"{len(rep['skipped'])} skipped (time budget: run it again)")
        return 0
    if a.action == "prune":
        kept, removed = W.prune(companies)
        W.save(path, kept)
        for name, why in removed:
            print(f"  removed {name}: {why}")
        print(f"{len(removed)} removed, {len(kept)} kept")
        return 0
    # import
    if not a.csv:
        print("error: watchlist import --csv FILE (columns: name, domain)", file=sys.stderr)
        return 2
    from .sourcing import monitor as M
    leads = M.db_leads(conn)

    def in_db(name, domain):
        from .sourcing.roles import Role
        return M.lead_for(conn, Role(company=name, title="", source="ats", domain=domain), leads) is not None
    rep = W.import_csv(companies, a.csv, fetch, in_db)
    W.save(path, companies)
    for name, ats, token in rep["added"]:
        print(f"  added   {name:30} {ats}:{token}")
    for name in rep["no_board"]:
        print(f"  no board {name:29} (kept; add --ats/--token by hand if it has one)")
    for name, why in rep["skipped"]:
        print(f"  skipped {name:30} {why}")
    print(f"{len(rep['added'])} with a board, {len(rep['no_board'])} without a detectable board, "
          f"{len(rep['skipped'])} skipped")
    return 0


def build_parser():
    p = argparse.ArgumentParser(prog="coldstart")
    p.add_argument("--db", default=None, help="SQLite path (default $COLDSTART_DB or data/coldstart.db)")
    sub = p.add_subparsers(dest="cmd", required=True)

    d = sub.add_parser("db", help="database management")
    d.add_argument("action", choices=["init"])
    d.set_defaults(fn=cmd_db)

    i = sub.add_parser("import", help="import recruiter tracker + outreach tracker (idempotent)")
    i.add_argument("--recruiters", default=str(RECRUITERS_CSV))
    i.add_argument("--threads", default=str(THREADS_CSV))
    i.add_argument("--outreach", default=str(OUTREACH_CSV))
    i.add_argument("--bounced", default=str(BOUNCED_TXT))
    i.set_defaults(fn=cmd_import)

    du = sub.add_parser("due", help="leads whose next action is due")
    du.add_argument("--date", default=None, type=lambda s: date.fromisoformat(s).isoformat())
    du.set_defaults(fn=cmd_due)

    s = sub.add_parser("show", help="show leads for a company (substring match)")
    s.add_argument("company")
    s.set_defaults(fn=cmd_show)

    l = sub.add_parser("list", help="list leads")
    l.add_argument("--state", choices=S.STATES)
    l.set_defaults(fn=cmd_list)

    m = sub.add_parser("move", help="transition a lead to a new state")
    m.add_argument("lead_id", type=int)
    m.add_argument("state", choices=S.STATES)
    m.add_argument("--note")
    m.add_argument("--reopen", action="store_true", help="explicitly move out of a terminal state")
    m.set_defaults(fn=cmd_move)

    n = sub.add_parser("set-next", help="set when the next action on a lead is due")
    n.add_argument("lead_id", type=int)
    n.add_argument("date")
    n.set_defaults(fn=cmd_set_next)

    v = sub.add_parser("verify-contact", help="run the verify checker; SEND marks the contact verified")
    v.add_argument("email")
    v.add_argument("--suppress", default=str(BOUNCED_TXT))
    v.set_defaults(fn=cmd_verify_contact)

    au = sub.add_parser("auth", help="sign in to a mailbox (opens a browser)")
    au.add_argument("mailbox", choices=gauth.MAILBOXES)
    au.add_argument("--scopes", action="append", choices=sorted(gauth.SCOPE_SETS),
                    help="also grant: resume = Google Docs + Drive (copy, edit and export the resume doc)")
    au.set_defaults(fn=cmd_auth)

    sy = sub.add_parser("sync", help="read Gmail: thread ids, bounces, replies (dry run unless --apply)")
    sy.add_argument("--mailbox", choices=gauth.MAILBOXES)
    sy.add_argument("--since", type=lambda s: date.fromisoformat(s).isoformat(),
                    help="look back to this date (default: last sync, or 30 days)")
    sy.add_argument("--apply", action="store_true", help="write changes (default is a dry run)")
    sy.add_argument("--classify", action="store_true",
                    help="(no-op: every reply is classified now, Gemini with a keyword fallback)")
    sy.add_argument("--bounced", default=str(BOUNCED_TXT))
    sy.set_defaults(fn=cmd_sync)

    fu = sub.add_parser("followups", help="sync, then send due follow-ups (one run)")
    fu.add_argument("--dry-run", action="store_true", help="print every planned email; send and write nothing")
    fu.add_argument("--limit", type=int, help="send at most N follow-ups")
    fu.add_argument("--now", help="pretend it is this ISO time (Pacific if no offset)")
    fu.add_argument("--bounced", default=str(BOUNCED_TXT))
    fu.set_defaults(fn=cmd_followups)

    sn = sub.add_parser("send-new", help="send approved first emails as new threads")
    sn.add_argument("--dry-run", action="store_true", help="print every planned email; send and write nothing")
    sn.add_argument("--limit", type=int)
    sn.add_argument("--now", help="pretend it is this ISO time (Pacific if no offset)")
    sn.set_defaults(fn=cmd_send_new)

    rn = sub.add_parser("run", help="one scheduled RUN through the orchestration graph (component 8)")
    rn.add_argument("--run-number", type=int, choices=[1, 2, 3],
                    help="RUN 1/2/3 (default: from the Pacific hour 6/7/8, like the schedule)")
    rn.add_argument("--shadow", action="store_true", help="everything except Gmail writes (no send, no draft)")
    rn.add_argument("--dry-run", action="store_true", help="same as --shadow")
    rn.add_argument("--limit", type=int)
    rn.add_argument("--now")
    rn.add_argument("--bounced", default=str(BOUNCED_TXT))
    rn.set_defaults(fn=cmd_run)

    qu = sub.add_parser("queue", help="add Apollo leads for first emails")
    qu.add_argument("action", choices=["add"])
    qu.add_argument("--csv", required=True)
    qu.add_argument("--bounced", default=str(BOUNCED_TXT))
    qu.set_defaults(fn=cmd_queue)

    co = sub.add_parser("compose", help="write + critique first emails and store them in the outbox")
    co.add_argument("lead_id", nargs="?", type=int)
    co.add_argument("--all-verified", action="store_true")
    co.add_argument("--dry-run", action="store_true", help="write and critique, but don't store drafts")
    co.add_argument("--redo", action="store_true",
                    help="rewrite leads that already have an approved draft; the old one becomes superseded")
    co.set_defaults(fn=cmd_compose)

    ob = sub.add_parser("outbox", help="list drafts, or `outbox show <id>`")
    ob.add_argument("action", nargs="?", choices=["list", "show"], default="list")
    ob.add_argument("draft_id", nargs="?", type=int)
    ob.add_argument("--status", choices=["pending", "approved", "rejected", "sent", "error", "superseded"])
    ob.set_defaults(fn=cmd_outbox)

    ap = sub.add_parser("approve", help="approve drafts of a RUN paused for review ([run] approval = review)")
    ap.add_argument("draft_ids", nargs="*", type=int)
    ap.add_argument("--all", action="store_true")
    ap.add_argument("--thread", help="the RUN's thread id (default: today's waiting RUN)")
    ap.set_defaults(fn=cmd_approve)
    rj = sub.add_parser("reject", help="reject drafts of a RUN paused for review")
    rj.add_argument("draft_ids", nargs="+", type=int)
    rj.add_argument("--thread")
    rj.add_argument("--all", action="store_true", help=argparse.SUPPRESS)
    rj.set_defaults(fn=cmd_approve)

    rp = sub.add_parser("report", help="show what the last run did")
    rp.set_defaults(fn=cmd_report)

    rs = sub.add_parser("resume", help="resume bank and tailoring (component 6)")
    rs.add_argument("action", choices=["extract", "check", "suggest", "tailor", "show", "markup", "render-base",
                                       "merge", "review"])
    rs.add_argument("arg", nargs="*", help="extract/markup: PDF path; tailor/show: lead id; "
                                           "merge: PDFs (default: resume/*.pdf except the main one)")
    rs.add_argument("--approve", nargs="+", metavar="ID",
                    help="review: approve these ids (role/project/bullet/achievement id, skill name, or "
                         "'title:<role id>:<title>'); 'all-bullets' approves every pending bullet")
    rs.add_argument("--force", action="store_true",
                    help="extract: overwrite an existing bank.yaml; check: rebuild skills_evidence.yaml")
    rs.add_argument("--jd", help="tailor: job description file")
    rs.add_argument("--github", help="suggest: GitHub user")
    rs.add_argument("--site", help="suggest: personal site URL")
    rs.add_argument("--linkedin-export", help="suggest: folder of LinkedIn's data export")
    rs.set_defaults(fn=cmd_resume)

    so = sub.add_parser("source", help="find roles + contacts and feed them to `queue add` (component 7)")
    so.add_argument("action", choices=["run", "report"])
    so.add_argument("--dry-run", action="store_true", help="no paid lookups; write no prospects or leads")
    so.add_argument("--only", action="append", choices=["hn", "ats", "monitored"],
                    help="only this source (repeatable)")
    so.add_argument("--bounced", default=str(BOUNCED_TXT))
    so.add_argument("--retry-failed", action="store_true", help="run: re-run only the last run's failed HN batches")
    so.add_argument("--last", action="store_true", help="report: the latest run (the default)")
    so.set_defaults(fn=cmd_source)

    wl = sub.add_parser("watchlist", help="companies whose public job boards `source run` polls")
    wl.add_argument("action", choices=["add", "import", "prune", "detect", "list"])
    wl.add_argument("--csv", help="import: CSV with name, domain columns")
    wl.add_argument("name", nargs="?")
    wl.add_argument("--domain")
    wl.add_argument("--ats", choices=["greenhouse", "lever", "ashby"])
    wl.add_argument("--token", help="the board token (probed when not given)")
    wl.set_defaults(fn=cmd_watchlist)

    ds = sub.add_parser("dashboard", help="local dashboard: funnel, reply rates, quality, your move (component 9)")
    ds.add_argument("--port", type=int, default=8765)
    ds.set_defaults(fn=cmd_dashboard)
    ev = sub.add_parser("eval", help="evals on synthetic fixtures -> evals/results/<date>.md (component 9)")
    ev.add_argument("suite", nargs="?", default="all",
                    choices=["critic", "writer", "resume", "sourcing", "replies", "all"])
    ev.add_argument("--runs", type=int, default=3, help="runs per lead / job description (default 3)")
    ev.add_argument("--offline", action="store_true", help="FakeLLMs and the synthetic bank: no network")
    ev.set_defaults(fn=cmd_eval)
    sc = sub.add_parser("schedule", help="install/uninstall the launchd agent for weekday `coldstart run`s")
    sc.add_argument("action", choices=["install", "uninstall"])
    sc.set_defaults(fn=cmd_schedule)
    return p


def cmd_dashboard(a, conn):
    """Component 9: the dashboard on http://127.0.0.1:<port> (read-only on the DB)."""
    try:
        from .dashboard.app import serve
    except ImportError:
        print('error: pip install -e ".[dashboard]"', file=sys.stderr)
        return 2
    cfg = _cfg_or_exit()
    base = Path(cfg["sender"]["resume_path"]).name if cfg and cfg["sender"].get("resume_path") else None
    print(f"Coldstart dashboard: http://127.0.0.1:{a.port}  (DB {a.db}, read-only; Ctrl-C stops it)")
    try:
        serve(a.db, port=a.port, base_resume_name=base)
    except KeyboardInterrupt:
        pass
    return 0


def _eval_env(cfg, conn, names):
    """The real-mode pieces each suite needs (the configured LLM, your bank, your template read-only).
    Every LLM call uses GEMINI_EVAL_API_KEY when it is set, so evals can't use up the production quota."""
    from .evals.runner import Env
    from .writer import llm
    from .writer.llm import RetryingLLM, fallback_from_config
    env = Env(real_cfg=cfg)
    key = env.key_env = llm.eval_key_env(cfg)
    env.llm_factory = lambda: llm.writer_from_config(cfg, key_env=key)
    env.judge_factory = lambda: llm.writer_from_config(cfg, key_env=key)
    rc = cfg["resume"]
    env.tailor_llm_factory = lambda: llm.from_config(cfg, temperature=rc["llm_temperature"], seed=rc["llm_seed"],
                                                     key_env=key)
    if "sourcing" in names:
        env.sourcing_llm = RetryingLLM(llm.from_config(cfg, temperature=0.0, seed=rc.get("llm_seed"), key_env=key),
                                       retries=4, jitter=True,
                                       fallback=fallback_from_config(cfg, temperature=0.0, key_env=key))
    if "replies" in names:
        from .gmail.watcher import gemini_classifier
        env.classifier_factory = lambda on_error: gemini_classifier(out=lambda *_: None, key_env=key,
                                                                    on_error=on_error)
    if {"resume", "sourcing"} & set(names):
        from .resume import bank as B, merge as MG, skills as SK, versions as V
        try:
            env.full_bank = B.load_checked(rc["bank_path"])
            env.bank = B.eligible(env.full_bank, MG.load_conflicts(rc["conflicts_path"]))
            evidence, _ = SK.load_evidence(rc["skills_evidence_path"], env.bank, B.sha256_file(rc["bank_path"]))
            env.cands = SK.candidates(env.bank, evidence)
        except B.BankError as e:
            print(f"note: resume/sourcing evals need your reviewed bank: {e}", file=sys.stderr)
        original = Path(cfg["sender"]["resume_path"])
        if "resume" in names and rc["renderer"] == "gdocs" and rc["template_doc_id"] and original.exists():
            base_pdf = V.base_check_path(conn, rc["template_doc_id"], B.sha256_file(original))
            if base_pdf is not None and base_pdf.exists():
                from datetime import date as _date
                from .evals.resume_eval import real_fit
                env.fit = real_fit(_gdocs_client(cfg), cfg, base_pdf, original, _date.today())
            else:
                print("note: no passing `resume render-base` export: the resume eval skips page fill", file=sys.stderr)
    return env


def cmd_eval(a, conn):
    """Component 9: evals on synthetic fixtures -> evals/results/<date>.md + .json."""
    from .evals import runner
    names = list(runner.SUITES) if a.suite == "all" else [a.suite]
    env = None
    if not a.offline:
        if (cfg := _cfg_or_exit()) is None:
            return 2
        from .writer import llm as _llm
        key = _llm.eval_key_env(cfg)
        if _llm_or_exit(cfg, key_env=key) is None:
            print("(or run with --offline: FakeLLMs, no network)", file=sys.stderr)
            return 2
        print(f"LLM key: {key}" + ("" if key == _llm.EVAL_KEY_ENV else
                                   f" (set {_llm.EVAL_KEY_ENV} to keep evals off the production quota)"))
        env = _eval_env(cfg, conn, names)
    results, md, js = runner.run(names, runs=a.runs, offline=a.offline, env=env, out=print)
    bad = [n for n, r in results.items() if r.get("invalid")]
    print(f"\nwrote {md} and {js}")
    if bad:
        print(f"INVALID: {', '.join(bad)} (most LLM calls failed: {results[bad[0]]['invalid']}); the day's "
              "results file was not replaced", file=sys.stderr)
        return 1
    return 0


def load_env(path=".env"):
    """Load KEY=VALUE pairs from .env into os.environ. Variables already set in the shell win."""
    try:
        from dotenv import load_dotenv
    except ImportError:   # optional at runtime; declared as a dependency
        return False
    return load_dotenv(Path(path), override=False)


def main(argv=None):
    load_env()
    a = build_parser().parse_args(argv)
    a.db = a.db or db.db_path()
    conn = db.connect(a.db)
    try:
        db.init_db(conn)   # idempotent; avoids "no such table" on a fresh path
        return a.fn(a, conn) or 0
    except gauth.AuthError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
