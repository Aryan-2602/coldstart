"""`coldstart send-new`: send approved first emails as new threads.

Before each send, in order:
  1. deliverability safeguard: >= bounce_threshold bounce notices in bounce_window_days caps the day
     at reduced_daily_cap
  2. daily / per-run caps (follow-ups and cap_exempt_emails don't count)
  3. no duplicates: Gmail sent mail + DB, compared dot-insensitively
  4. company cooldown: nobody else at the company (DB) or domain (Gmail sent) in company_cooldown_days
  5. the DB send gate (contact verified) - also enforced by the transition and the SQLite trigger
Then: send with the resume attached, paced; on success store the thread id, a 'sent' event, and move
verified -> sent with next_action_at = today + 7, which hands the lead to the follow-up sender.
"""
import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from email.utils import getaddresses
from pathlib import Path
from zoneinfo import ZoneInfo

from .. import addresses
from ..followup.select import Skip
from ..followup.send import Pacer, build_mime
from ..gmail.watcher import headers, msg_time
from ..reporting import publish
from ..resume import versions as resume_versions
from ..store import states as S
from ..style import word_count

BOUNCE_QUERY = '(from:mailer-daemon OR "Delivery Status Notification" OR "Address not found") newer_than:{days}d'
FOLLOWUP_DAYS = 7


@dataclass
class NewReport:
    when: datetime
    mode: str
    sent: list = field(default_factory=list)
    planned: list = field(default_factory=list)
    rejected: list = field(default_factory=list)
    skipped: list = field(default_factory=list)
    caps: list = field(default_factory=list)
    remaining: list = field(default_factory=list)
    errors: list = field(default_factory=list)

    @property
    def active(self):
        return bool(self.sent or self.errors)

    def markdown(self):
        d = self.when
        lines = [f"# Coldstart new emails – {d:%Y-%m-%d} {d:%H:%M} {d.tzname()} ({self.mode})", ""]
        lines += [f"> {c}" for c in self.caps] + ([""] if self.caps else [])

        def section(title, items):
            lines.append(f"## {title} ({len(items)})")
            lines.extend(items or ["- none"])
            lines.append("")
        rows = self.planned if self.mode == "dry run" else self.sent
        section("Would send" if self.mode == "dry run" else ("Sent" if self.mode == "send" else "Drafted"),
                [f"- {r['name']}, {r['company']} ({r['words']} words)" for r in rows])
        section("Rejected drafts", [f"- {r['company']} ({r['name']}), draft #{r['draft_id']}: {r['reasons']}"
                                    for r in self.rejected])
        section("Skipped", [f"- {s.company} ({s.contact}): {s.reason}" for s in self.skipped])
        section("Remaining queue", [f"- {r}" for r in self.remaining])
        if self.errors:
            section("Errors", [f"- {e}" for e in self.errors])
        return "\n".join(lines).rstrip() + "\n"


def _plan_text(p):
    return (f"---- planned new email: {p['company']} (draft #{p['draft_id']}) ----\n"
            f"To:         {p['to']}\nSubject:    {p['subject']}\nAttachment: {p['attachment']}\n"
            f"Words:      {p['words']}\n\n{p['body']}\n")


class SendNewRun:
    def __init__(self, conn, cfg, *, gmail, address, now=None, dry_run=False, limit=None, pacer=None,
                 out=print, logs_dir="data/logs", sleep=None, rand=None, only_drafts=None):
        import random
        import time
        self.conn, self.cfg, self.gmail = conn, cfg, gmail
        self.address = (address or "").lower()
        self.tz = ZoneInfo(cfg["schedule"]["tz"])
        now = now or datetime.now(self.tz)
        self.now = now.replace(tzinfo=self.tz) if now.tzinfo is None else now.astimezone(self.tz)
        self.today = self.now.date()
        self.dry_run, self.limit, self.out = dry_run, limit, out
        self.mode = "dry run" if dry_run else cfg["sender"]["mode"]
        self.pacer = pacer or Pacer(cfg, sleep or time.sleep, rand or random.uniform)
        self.logs_dir = Path(logs_dir)
        self.fe = cfg["first_email"]
        self.report = NewReport(self.now, self.mode)
        self._history = {}
        self._this_run = []      # (normalized address, company) sent or planned in this run
        self.only_drafts = None if only_drafts is None else set(only_drafts)   # the approval gate's pick

    def _now_iso(self):
        return self.now.replace(tzinfo=None).isoformat(timespec="seconds")

    # -- caps
    def daily_cap(self):
        cap = self.fe["max_new_per_day"]
        n = len(self.gmail.list_messages(BOUNCE_QUERY.format(days=self.fe["bounce_window_days"])))
        if n >= self.fe["bounce_threshold"]:
            cap = min(cap, self.fe["reduced_daily_cap"])
            self.report.caps.append(f"Deliverability safeguard: {n} bounce notices in the last "
                                    f"{self.fe['bounce_window_days']} days, so today is capped at {cap} new emails.")
            try:      # the dashboard counts trips per week; a read-only or older DB just isn't counted
                with self.conn:
                    self.conn.execute("INSERT OR IGNORE INTO safeguard_trips(day, kind, detail) VALUES (?, 'bounce', ?)",
                                      (self.today.isoformat(), f"{n} bounce notices, cap {cap}"))
            except Exception:
                pass
        return cap

    def sent_today(self):
        exempt = {addresses.norm(e) for e in self.fe.get("cap_exempt_emails", [])}
        rows = self.conn.execute(
            """SELECT c.email FROM events e JOIN leads l ON l.id = e.lead_id JOIN contacts c ON c.id = l.contact_id
               WHERE e.type = 'sent' AND l.origin = 'cold' AND substr(e.at, 1, 10) = ?
                 AND COALESCE(json_extract(e.detail, '$.source'), '') != 'manual_reply'""",
            (self.today.isoformat(),)).fetchall()
        return sum(1 for r in rows if addresses.norm(r["email"]) not in exempt)

    # -- duplicate / cooldown checks
    def gmail_history(self, email):
        """[(normalized recipient, datetime)] from Gmail sent mail to this address or its domain."""
        dom = addresses.domain(email)
        key = email.lower() if addresses.is_free(dom) else dom
        if key not in self._history:
            if addresses.is_free(dom):
                local = email.split("@")[0]
                queries = {f"in:sent to:{email}", f"in:sent to:{local.replace('.', '')}@{dom}"}
            else:
                queries = {f"in:sent to:{dom}"}
            seen, out = set(), []
            for q in sorted(queries):
                for ref in self.gmail.list_messages(q):
                    if ref["id"] in seen:
                        continue
                    seen.add(ref["id"])
                    m = self.gmail.get_message(ref["id"], format="metadata")
                    h = headers(m)
                    # one field at a time: Python 3.13+ getaddresses() rejects the whole list
                    # if any element is empty or malformed
                    for field in (h.get("to"), h.get("cc"), h.get("bcc")):
                        for _, a in getaddresses([field]) if field else []:
                            if "@" in a:
                                out.append((addresses.norm(a), msg_time(m)))
            self._history[key] = out
        return self._history[key]

    def check(self, lead):
        """Reason to skip, or None."""
        email, n = lead["email"], addresses.norm(lead["email"])
        dom = addresses.domain(email)
        days = self.fe["company_cooldown_days"]
        since = self.today - timedelta(days=days)
        for r in self.conn.execute(
                """SELECT l.id, l.company, c.email, max(e.at) AS last_sent FROM leads l
                   JOIN contacts c ON c.id = l.contact_id JOIN events e ON e.lead_id = l.id
                   WHERE e.type IN ('sent', 'followup_sent') AND l.id != ? GROUP BY l.id""", (lead["id"],)):
            if addresses.norm(r["email"]) == n:
                return f"already emailed {r['email']} (lead #{r['id']}, {r['last_sent'][:10]})"
            same_co = (r["company"] or "").lower() == lead["company"].lower() or (
                not addresses.is_free(dom) and addresses.domain(r["email"]) == dom)
            if same_co and r["last_sent"][:10] >= since.isoformat():
                return f"company cooldown: {r['email']} was emailed {r['last_sent'][:10]} (within {days} days)"
        for addr, when in self.gmail_history(email):
            if addr == n:
                return f"already emailed in Gmail on {when:%Y-%m-%d}"
        if not addresses.is_free(dom):
            for addr, when in self.gmail_history(email):
                if addresses.domain(addr) == dom and when.date() >= since:
                    return f"company cooldown: Gmail shows mail to {addr} on {when:%Y-%m-%d} (within {days} days)"
        for addr, company in self._this_run:
            if addr == n:
                return "duplicate of an earlier email in this run"
            if company.lower() == lead["company"].lower() or (
                    not addresses.is_free(dom) and addresses.domain(addr) == dom):
                return f"company cooldown: {addr} is already emailed in this run"
        if lead["verified_via"] is None:
            return "contact is not verified"
        return None

    # -- queue
    def queue(self):
        rows = self.conn.execute(
            """SELECT d.id AS draft_id, d.subject, d.body, l.*, c.email, c.name, c.verified_via
               FROM drafts d JOIN leads l ON l.id = d.lead_id JOIN contacts c ON c.id = l.contact_id
               WHERE d.status = 'approved' AND l.state = 'verified' AND l.origin = 'cold'
               ORDER BY d.id""").fetchall()
        return rows if self.only_drafts is None else [r for r in rows if r["draft_id"] in self.only_drafts]

    def rejected_outstanding(self):
        """Latest rejected draft of each verified lead that has no approved or sent draft."""
        return self.conn.execute(
            """SELECT d.id AS draft_id, d.lint_json, d.grounding_json, d.judge_json, l.company, c.name, c.email
               FROM drafts d JOIN leads l ON l.id = d.lead_id JOIN contacts c ON c.id = l.contact_id
               WHERE d.status = 'rejected' AND l.state = 'verified'
                 AND d.attempt = (SELECT max(attempt) FROM drafts d2 WHERE d2.lead_id = d.lead_id)
                 AND NOT EXISTS (SELECT 1 FROM drafts d3 WHERE d3.lead_id = d.lead_id
                                 AND d3.status IN ('approved', 'sent'))""").fetchall()

    def _record(self, row, resp, words, attachment):
        at = self._now_iso()
        self.conn.execute("BEGIN")
        self.conn.execute("UPDATE drafts SET status='sent', sent_message_id=? WHERE id=?", (resp["id"], row["draft_id"]))
        self.conn.execute("UPDATE leads SET gmail_thread_id=?, last_activity_at=? WHERE id=?",
                          (resp.get("threadId"), at, row["id"]))
        self.conn.execute(
            "INSERT INTO events(lead_id, type, at, detail, gmail_message_id) VALUES (?, 'sent', ?, ?, ?)",
            (row["id"], at, json.dumps({"subject": row["subject"], "draft_id": row["draft_id"], "words": words,
                                        "mode": self.mode, "attachment": str(attachment)}), resp["id"]))
        S.transition(self.conn, row["id"], S.SENT, at=at, note="first email")
        self.conn.execute("UPDATE leads SET next_action_at=? WHERE id=?",
                          ((self.today + timedelta(days=FOLLOWUP_DAYS)).isoformat(), row["id"]))
        self.conn.commit()

    def _skip(self, row, reason):
        self.report.skipped.append(Skip(row["id"], row["company"], row["name"] or row["email"], reason))

    def send(self):
        if self.cfg["schedule"]["weekdays_only"] and self.today.weekday() >= 5:
            self.report.caps.append(f"{self.today:%A}: weekdays_only is set, so a real run sends nothing today."
                                    + (" Showing what a weekday run would send." if self.dry_run else ""))
            if not self.dry_run:
                for row in self.queue():
                    self._skip(row, "weekend (weekdays_only)")
                return
        resume = Path(self.cfg["sender"]["resume_path"])
        if not resume.exists():
            self.report.errors.append(f"resume not found at {resume}; nothing sent")
            return
        cap = self.daily_cap()
        already = self.sent_today()
        allowed = max(0, min(cap - already, self.fe["max_new_per_run"]))
        if self.limit is not None:
            allowed = min(allowed, self.limit)
        self.report.caps.append(f"Caps: {already} new emails sent today, daily cap {cap}, "
                                f"per-run cap {self.fe['max_new_per_run']}"
                                + (f", --limit {self.limit}" if self.limit is not None else "")
                                + f": up to {allowed} this run.")
        done = 0
        for row in self.queue():
            if done >= allowed:
                self.report.remaining.append(f"{row['company']} ({row['name'] or row['email']}), draft #{row['draft_id']}")
                continue
            reason = self.check(row)
            if reason:
                self._skip(row, reason)
                continue
            words = word_count(row["body"])
            # the lead's tailored resume when [resume] tailor is on and one passed, else the base resume
            attachment = resume_versions.for_new_email(self.conn, self.cfg, row["id"])
            msg = build_mime(from_addr=self.address, to=row["email"], subject=row["subject"], body=row["body"],
                             attachment=attachment, kind="first_email")
            plan = {"name": row["name"] or row["email"], "company": row["company"], "to": row["email"],
                    "subject": row["subject"], "body": row["body"], "words": words, "draft_id": row["draft_id"],
                    "attachment": attachment.name, "attachment_path": str(attachment)}
            if self.dry_run:
                self.report.planned.append(plan)
                self._this_run.append((addresses.norm(row["email"]), row["company"]))
                done += 1
                continue
            resp, err = self.pacer.deliver(self.gmail, msg, None, self.mode)
            if resp is None:
                self.report.errors.append(f"{row['company']}: {self.mode} failed after {self.pacer.attempts} tries "
                                          f"({type(err).__name__}: {err})")
                continue
            self._record(row, resp, words, attachment)
            self._this_run.append((addresses.norm(row["email"]), row["company"]))
            done += 1
            self.report.sent.append(plan)
            self.out(f"{self.mode}: {plan['name']}, {plan['company']} ({words} words)")

    def finish(self, publish_report=True):
        for r in self.rejected_outstanding():
            reasons = json.loads(r["lint_json"] or "[]") + json.loads(r["grounding_json"] or "[]") + \
                json.loads(r["judge_json"] or "{}").get("violations", [])
            self.report.rejected.append({"draft_id": r["draft_id"], "company": r["company"],
                                         "name": r["name"] or r["email"], "reasons": "; ".join(reasons)})
        unwritten = self.conn.execute(
            """SELECT count(*) FROM leads l WHERE l.origin='cold' AND l.state='verified' AND NOT EXISTS
               (SELECT 1 FROM drafts d WHERE d.lead_id = l.id)""").fetchone()[0]
        if unwritten:
            self.report.remaining.append(f"{unwritten} verified lead(s) with no draft yet (run `coldstart compose --all-verified`)")
        md = self.report.markdown()
        if self.dry_run:
            for p in self.report.planned:
                self.out(_plan_text(p))
        self.out(md)
        if publish_report and not self.dry_run:
            publish(md, title="Coldstart new emails", today=self.today, logs_dir=self.logs_dir, gmail=self.gmail,
                    address=self.address, email=self.mode == "send", active=self.report.active, out=self.out)
        return self.report

    def run(self, publish_report=True):
        self.send()
        return self.finish(publish_report)
