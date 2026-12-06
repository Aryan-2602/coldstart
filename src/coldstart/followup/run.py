"""One `coldstart followups` run: sync, mark no_reply, send follow-ups, report.

Order:
  1. sync every authorized mailbox (component 3), applied unless --dry-run
  2. followup_1 leads past no_reply_after_days with no reply -> no_reply (no email)
  3. eligible cold `sent` leads -> fresh thread check -> compose -> send/draft, paced
  4. report: printed, saved to data/logs/<date>.md, and in send mode emailed to the sender

A dry run writes nothing (DB, logs, bounce list) and sends nothing.
"""
import json
import random
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from ..gmail.auth import AuthError
from ..gmail.watcher import check_thread, msg_time, sender, sync_mailbox
from ..store import states as S
from . import select
from .compose import ComposeError, compose
from .send import build_mime, deliver, is_own, reply_headers, visible_messages


@dataclass
class Report:
    when: datetime
    mode: str                      # "send" | "draft" | "dry run"
    sent: list = field(default_factory=list)       # dicts: name, company, words, mode
    planned: list = field(default_factory=list)    # dry run: full emails
    skipped: list = field(default_factory=list)    # select.Skip
    found: list = field(default_factory=list)      # replies / bounces lines from syncs
    no_reply: list = field(default_factory=list)
    your_move: list = field(default_factory=list)
    notes: list = field(default_factory=list)
    errors: list = field(default_factory=list)

    @property
    def active(self):
        return bool(self.sent or self.found or self.no_reply or self.errors)

    def markdown(self):
        d = self.when
        lines = [f"# Coldstart follow-ups – {d:%Y-%m-%d} {d:%H:%M} {d.tzname()} ({self.mode})", ""]
        for n in self.notes:
            lines.append(f"> {n}")
        if self.notes:
            lines.append("")

        def section(title, items):
            lines.append(f"## {title} ({len(items)})")
            lines.extend(items or ["- none"])
            lines.append("")
        if self.mode == "dry run":
            section("Would send", [f"- {p['name']}, {p['company']} ({p['words']} words)" for p in self.planned])
        else:
            section("Sent" if self.mode == "send" else "Drafted",
                    [f"- {s['name']}, {s['company']} ({s['words']} words)" for s in self.sent])
        section("Skipped", [f"- {s.company} ({s.contact}): {s.reason}" for s in self.skipped])
        section("Replies and bounces found", [f"- {x}" for x in self.found])
        section("Marked no_reply", [f"- {x}" for x in self.no_reply])
        section("Your move", [f"- {r['company']} ({r['name'] or r['email']}): {r['state']}, due {r['next_action_at']}"
                              for r in self.your_move])
        if self.errors:
            section("Errors", [f"- {e}" for e in self.errors])
        return "\n".join(lines).rstrip() + "\n"


def _plan_text(p):
    return (f"---- planned email: {p['company']} ----\n"
            f"To:          {p['to']}\nSubject:     {p['subject']}\nThread:      {p['thread_id']}\n"
            f"In-Reply-To: {p['in_reply_to']}\nAttachment:  {p['attachment']}\n"
            f"Words:       {p['words']} (variant {p['variant'] + 1})\nLint:        {p['lint']}\n\n"
            f"{p['body']}\n")


class FollowupRun:
    def __init__(self, conn, cfg, *, gmail_factory, mailboxes, now=None, dry_run=False, limit=None,
                 sleep=time.sleep, rand=random.uniform, out=print, logs_dir="data/logs",
                 bounced_path="data/bounced.txt"):
        self.conn, self.cfg = conn, cfg
        self.factory, self.mailboxes = gmail_factory, list(mailboxes)
        self.tz = ZoneInfo(cfg["schedule"]["tz"])
        now = now or datetime.now(self.tz)
        self.now = now.replace(tzinfo=self.tz) if now.tzinfo is None else now.astimezone(self.tz)
        self.today = self.now.date()
        self.dry_run, self.limit = dry_run, limit
        self.sleep, self.rand, self.out = sleep, rand, out
        self.logs_dir, self.bounced_path = Path(logs_dir), bounced_path
        self.mode = "dry run" if dry_run else cfg["sender"]["mode"]
        self.report = Report(self.now, self.mode)
        self.mailbox = cfg["sender"]["mailbox"]
        self.gmail = None
        self.address = None

    # -- helpers
    def _collect(self, line):
        self.out(line)
        s = line.strip()
        if s.startswith(("reply ", "auto ", "state ")) or (s.startswith("bounce ") and "ignored" not in s):
            self.report.found.append(" ".join(s.split()))

    def _now_iso(self):
        return self.now.replace(tzinfo=None).isoformat(timespec="seconds")

    # -- steps
    def sync(self):
        for mb in self.mailboxes:
            try:
                client = self.factory(mb)
                sync_mailbox(self.conn, client, mb, apply=not self.dry_run, today=self.today,
                             bounced_path=self.bounced_path, out=self._collect)
                if mb == self.mailbox:
                    self.gmail = client
            except AuthError as e:
                self.report.errors.append(str(e))
                self.out(f"error: {e}")
        if self.gmail is None and self.mailbox not in self.mailboxes:
            self.report.errors.append(f"{self.mailbox} is not authorized: run `coldstart auth {self.mailbox}`")
        if self.gmail is not None:
            row = self.conn.execute("SELECT address FROM mailboxes WHERE name=?", (self.mailbox,)).fetchone()
            self.address = (row["address"] if row and row["address"]
                            else self.gmail.profile()["emailAddress"]).lower()

    def _fresh(self, lead):
        """Fetch the thread; returns (thread, foreign msgs, own msgs) or None if it's gone."""
        thread = self.gmail.get_thread(lead["gmail_thread_id"], format="metadata")
        if not thread:
            return None
        msgs = visible_messages(thread)
        own = [m for m in msgs if is_own(m, self.address)]
        foreign = [m for m in msgs if not is_own(m, self.address)]
        return thread, foreign, own

    def _skip(self, lead, reason):
        self.report.skipped.append(select.Skip(lead["id"], lead["company"], lead["name"] or lead["email"], reason))

    def _handle_foreign(self, lead, thread, foreign):
        check_thread(self.conn, self.gmail, self.mailbox, lead["id"], thread, apply=not self.dry_run,
                     today=self.today, bounced_path=self.bounced_path, out=self._collect)
        who = ", ".join(sorted({sender(m) for m in foreign}))
        self._skip(lead, f"thread has a message from {who}")

    def mark_no_reply(self):
        for lead in select.no_reply_candidates(self.conn, self.cfg, self.today):
            fresh = self._fresh(lead)
            if fresh and fresh[1]:
                self._handle_foreign(lead, fresh[0], fresh[1])
                continue
            label = f"{lead['company']} ({lead['name'] or lead['email']})"
            if not self.dry_run:
                S.transition(self.conn, lead["id"], S.NO_REPLY, at=self._now_iso(),
                             note="no reply to the follow-up")
            self.report.no_reply.append(label + (" (would mark)" if self.dry_run else ""))

    def _record_followup(self, lead, message_id, at, detail):
        self.conn.execute("BEGIN")
        self.conn.execute(
            "INSERT INTO events(lead_id, type, at, detail, gmail_message_id) VALUES (?, 'followup_sent', ?, ?, ?)",
            (lead["id"], at, json.dumps(detail), message_id))
        S.transition(self.conn, lead["id"], S.FOLLOWUP_1, at=at, note=f"follow-up ({detail.get('source', self.mode)})")
        nxt = (datetime.fromisoformat(at).date()
               + timedelta(days=self.cfg["followup"]["no_reply_after_days"])).isoformat()
        self.conn.execute("UPDATE leads SET next_action_at=?, last_activity_at=? WHERE id=?",
                          (nxt, at, lead["id"]))
        self.conn.commit()

    def send_followups(self):
        eligible, skipped = select.candidates(self.conn, self.cfg, self.today)
        self.report.skipped.extend(skipped)
        weekend = self.cfg["schedule"]["weekdays_only"] and self.today.weekday() >= 5
        if weekend:
            self.report.notes.append(f"{self.today:%A}: weekdays_only is set, so a real run sends nothing today."
                                     + (" Showing what a weekday run would send." if self.dry_run else ""))
            if not self.dry_run:
                for lead in eligible:
                    self._skip(lead, "weekend (weekdays_only)")
                return
        resume = Path(self.cfg["sender"]["resume_path"])
        if not resume.exists():
            self.report.errors.append(f"resume not found at {resume}; nothing sent")
            return
        attempts = 1 + self.cfg["pacing"]["max_retries"]
        gap = (self.cfg["pacing"]["min_gap_seconds"], self.cfg["pacing"]["max_gap_seconds"])
        delivered = 0
        for i, lead in enumerate(eligible):
            if self.limit is not None and delivered >= self.limit:
                self._skip(lead, f"--limit {self.limit} reached")
                continue
            fresh = self._fresh(lead)
            if fresh is None:
                self._skip(lead, f"Gmail thread {lead['gmail_thread_id']} no longer exists")
                continue
            thread, foreign, own = fresh
            if foreign:
                self._handle_foreign(lead, thread, foreign)
                continue
            if len(own) >= 2:
                m = own[1]
                at = msg_time(m).isoformat(timespec="seconds")
                if not self.dry_run:
                    self._record_followup(lead, m["id"], at, {"source": "external"})
                self._skip(lead, f"already followed up in Gmail on {at[:10]} "
                                 + ("(would record as followup_1)" if self.dry_run else "(recorded as followup_1)"))
                continue
            try:
                c = compose(lead, self.cfg)
            except ComposeError as e:
                self._skip(lead, f"composed text fails lint: {e}")
                continue
            subject, in_reply_to, refs = reply_headers(thread)
            msg = build_mime(from_addr=self.address, to=lead["email"], subject=subject, body=c.text,
                             in_reply_to=in_reply_to, references=refs, attachment=resume)
            plan = {"name": lead["name"] or lead["email"], "company": lead["company"], "to": lead["email"],
                    "subject": subject, "thread_id": lead["gmail_thread_id"], "in_reply_to": in_reply_to,
                    "attachment": resume.name, "words": c.words, "variant": c.variant, "lint": "ok",
                    "body": c.text}
            if self.dry_run:
                self.report.planned.append(plan)
                delivered += 1
                continue
            msg_id, err = None, None
            for attempt in range(attempts):
                if delivered or attempt:      # pace every send after the first
                    self.sleep(self.rand(*gap))
                try:
                    msg_id = deliver(self.gmail, msg, lead["gmail_thread_id"], self.mode)
                    break
                except Exception as e:     # one retry, then log and move on
                    err = e
            if msg_id is None:
                self.report.errors.append(f"{lead['company']}: {self.mode} failed after {attempts} tries "
                                          f"({type(err).__name__}: {err})")
                continue
            self._record_followup(lead, msg_id, self._now_iso(),
                                  {"mode": self.mode, "words": c.words, "variant": c.variant, "subject": subject})
            delivered += 1
            self.report.sent.append({k: plan[k] for k in ("name", "company", "words")} | {"mode": self.mode})
            self.out(f"{self.mode}: {plan['name']}, {plan['company']} ({c.words} words)")

    def finish(self):
        self.report.your_move = [dict(r) for r in select.your_move(self.conn, self.today)]
        md = self.report.markdown()
        if self.dry_run:
            for p in self.report.planned:
                self.out(_plan_text(p))
            self.out(md)
            return self.report
        self.out(md)
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        day_log = self.logs_dir / f"{self.today.isoformat()}.md"
        with day_log.open("a") as f:
            f.write(md + "\n")
        (self.logs_dir / "last_run.md").write_text(md)
        marker = self.logs_dir / f"{self.today.isoformat()}.emailed"
        # three scheduled runs a day: email the report when something happened, or once a day
        if self.mode == "send" and self.gmail is not None and (self.report.active or not marker.exists()):
            try:
                msg = build_mime(from_addr=self.address, to=self.address,
                                 subject=f"Coldstart follow-ups – {self.today.isoformat()}", body=md)
                deliver(self.gmail, msg, None, "send")
                marker.touch()
            except Exception as e:
                self.out(f"error: could not email the report ({type(e).__name__}: {e})")
                with day_log.open("a") as f:
                    f.write(f"_report email failed: {type(e).__name__}_\n\n")
        return self.report

    def run(self):
        self.sync()
        if self.gmail is not None:
            self.mark_no_reply()
            self.send_followups()
        else:
            self.report.notes.append(f"Nothing sent: the {self.mailbox} mailbox is unavailable.")
        return self.finish()
