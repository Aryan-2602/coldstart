"""`coldstart` command line.

  coldstart db init
  coldstart import
  coldstart due [--date YYYY-MM-DD]
  coldstart show <company>
  coldstart list [--state S]
  coldstart move <lead_id> <state> [--note TEXT] [--reopen]
  coldstart set-next <lead_id> <YYYY-MM-DD>
  coldstart verify-contact <email>
  coldstart auth <personal|usc>
  coldstart sync [--mailbox M] [--since YYYY-MM-DD] [--apply] [--classify]
  coldstart followups [--dry-run] [--limit N] [--now ISO]
  coldstart report
  coldstart schedule install|uninstall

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
    gauth.authorize(conn, a.mailbox)


def cmd_sync(a, conn):
    from .gmail.client import GmailClient
    from .gmail.watcher import gemini_classifier, sync_mailbox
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
    classify = None
    if a.classify:
        classify = gemini_classifier()
        if classify is None:
            print("--classify: GEMINI_API_KEY is not set; skipping classification")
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


def cmd_followups(a, conn):
    from .config import ConfigError
    from .followup.run import FollowupRun
    from .gmail.client import GmailClient
    try:
        cfg = _load_cfg()
    except ConfigError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2

    def factory(mb):
        creds = gauth.load_credentials(mb)
        if mb == cfg["sender"]["mailbox"] and cfg["sender"]["mode"] == "draft" and not a.dry_run:
            gauth.require_scope(creds, gauth.COMPOSE, mb, "draft mode")
        return GmailClient(creds, mb)

    now = datetime.fromisoformat(a.now) if a.now else None
    boxes = [m for m in gauth.MAILBOXES if gauth.is_authorized(m)]
    report = FollowupRun(conn, cfg, gmail_factory=factory, mailboxes=boxes, now=now, dry_run=a.dry_run,
                         limit=a.limit, logs_dir=str(LOGS), bounced_path=a.bounced).run()
    return 1 if report.errors else 0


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
    au.set_defaults(fn=cmd_auth)

    sy = sub.add_parser("sync", help="read Gmail: thread ids, bounces, replies (dry run unless --apply)")
    sy.add_argument("--mailbox", choices=gauth.MAILBOXES)
    sy.add_argument("--since", type=lambda s: date.fromisoformat(s).isoformat(),
                    help="look back to this date (default: last sync, or 30 days)")
    sy.add_argument("--apply", action="store_true", help="write changes (default is a dry run)")
    sy.add_argument("--classify", action="store_true",
                    help="label replies with Gemini (needs GEMINI_API_KEY; GEMINI_MODEL optional)")
    sy.add_argument("--bounced", default=str(BOUNCED_TXT))
    sy.set_defaults(fn=cmd_sync)

    fu = sub.add_parser("followups", help="sync, then send due follow-ups (one run)")
    fu.add_argument("--dry-run", action="store_true", help="print every planned email; send and write nothing")
    fu.add_argument("--limit", type=int, help="send at most N follow-ups")
    fu.add_argument("--now", help="pretend it is this ISO time (Pacific if no offset)")
    fu.add_argument("--bounced", default=str(BOUNCED_TXT))
    fu.set_defaults(fn=cmd_followups)

    rp = sub.add_parser("report", help="show what the last follow-up run did")
    rp.set_defaults(fn=cmd_report)

    sc = sub.add_parser("schedule", help="install/uninstall the launchd agent for weekday follow-up runs")
    sc.add_argument("action", choices=["install", "uninstall"])
    sc.set_defaults(fn=cmd_schedule)
    return p


def main(argv=None):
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
