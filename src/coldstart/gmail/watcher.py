"""Inbox watcher: reads Gmail, updates the leads store. Never sends, labels or modifies mail.

Per mailbox, inside ONE transaction (committed with --apply, rolled back on a dry run):
  1. resolve leads' Gmail API thread ids
  2. detect bounces (mailer-daemon / postmaster DSNs) -> bounced + suppression list
  3. detect replies and auto-replies in known threads -> replied / your_move
  4. stamp mailboxes.last_sync_at
Files (data/bounced.txt) are only written after an --apply commit.
"""
import base64
import json
import os
import re
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from email.utils import getaddresses, parseaddr
from pathlib import Path
from typing import Callable, Optional

from ..store import importers, states as S

DAEMON_RE = re.compile(r"mailer-daemon|postmaster", re.I)
AUTO_SUBJECT_RE = re.compile(r"out of office|automatic reply|auto-reply|\booo\b", re.I)
EMAIL_RE = re.compile(r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+")
RECIPIENT_RE = re.compile(r"^(?:Final|Original)-Recipient:\s*rfc822;\s*(\S+)", re.I | re.M)
UNDELIVERED_RE = re.compile(
    r"(?:wasn't delivered to|could not be delivered to|delivery to the following recipients? failed"
    r"(?: permanently)?:?)\s*<?(" + EMAIL_RE.pattern + ")", re.I)
WARM_TO_YOUR_MOVE = {S.AWAITING_REPLY, S.STALLED, S.RESCHEDULING}
WAITING_ON_ARYAN = {S.REPLIED, S.YOUR_MOVE, S.STALLED, S.RESCHEDULING}     # an own reply moves these to awaiting_reply
CLASSIFY_LABELS = ("interview", "rejection", "question", "other")
LABEL_STATE = {"interview": S.INTERVIEWING, "rejection": S.CLOSED}


# ---- message helpers ------------------------------------------------------

def thread_hex(ref):
    """Gmail web UI decimal thread id -> API hex id."""
    return format(int(ref), "x")


def headers(msg):
    out = {}
    for h in msg.get("payload", {}).get("headers", []):
        out.setdefault(h["name"].lower(), h["value"])
    return out


def msg_time(msg):
    return datetime.fromtimestamp(int(msg["internalDate"]) / 1000)


def sender(msg):
    return parseaddr(headers(msg).get("from", ""))[1].lower()


def _walk(part):
    yield part
    for p in part.get("parts", []) or []:
        yield from _walk(p)


def _decode(data):
    return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4)).decode("utf-8", "replace")


def body_text(msg):
    """All decoded text in a message (every part with inline data)."""
    return "\n".join(_decode(p["body"]["data"]) for p in _walk(msg.get("payload", {}))
                     if p.get("body", {}).get("data"))


def failed_recipients(msg):
    """Addresses a DSN says failed: X-Failed-Recipients, else the DSN body, else the original's To."""
    h = headers(msg)
    if h.get("x-failed-recipients"):
        return _clean(a for _, a in getaddresses([h["x-failed-recipients"]]))
    text = body_text(msg)
    found = RECIPIENT_RE.findall(text) or UNDELIVERED_RE.findall(text)
    if found:
        return _clean(found)
    tos = []
    for p in _walk(msg.get("payload", {})):    # nested original message parts
        if p is msg.get("payload"):
            continue
        to = headers({"payload": p}).get("to")
        if to:
            tos += [a for _, a in getaddresses([to])]
    tos += re.findall(r"^To:\s*(.+)$", text, re.M)   # text/rfc822-headers bodies
    return _clean(a for t in tos for _, a in getaddresses([t]))   # per item: 3.13+ is strict


def _clean(addrs):
    out = []
    for a in addrs:
        a = a.strip().strip("<>.,;").lower()
        if EMAIL_RE.fullmatch(a) and a not in out:
            out.append(a)
    return out


def is_auto_reply(msg):
    h = headers(msg)
    return (h.get("auto-submitted", "no").strip().lower() != "no"
            or "x-autoreply" in h or "x-autorespond" in h
            or h.get("precedence", "").strip().lower() == "auto_reply"
            or bool(AUTO_SUBJECT_RE.search(h.get("subject", ""))))


def _parse_ts(s):
    if not s:
        return None
    return datetime.combine(date.fromisoformat(s), datetime.min.time()) if len(s) == 10 \
        else datetime.fromisoformat(s)


# ---- optional LLM classification ------------------------------------------

def gemini_classifier(out=print, key_env="GEMINI_API_KEY", on_error=None):
    """A classify(text) -> label|None callable, or None if the key (GEMINI_API_KEY) is not set.
    Any failure returns None: an LLM call must never fail the sync. on_error(api_error_dict) hears why."""
    key = os.environ.get(key_env)
    if not key:
        return None
    model = os.environ.get("GEMINI_MODEL", "gemini-2.5-flash")
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"

    def classify(text):
        prompt = ("Classify this reply to a job seeker's email as exactly one word: "
                  "interview (they want to schedule a call or interview), rejection, question, or other.\n\n"
                  + text[:4000])
        body = json.dumps({"contents": [{"parts": [{"text": prompt}]}]}).encode()
        req = urllib.request.Request(url, data=body, headers={
            "Content-Type": "application/json", "x-goog-api-key": key})
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                resp = json.load(r)
            word = resp["candidates"][0]["content"]["parts"][0]["text"].strip().lower()
            word = re.sub(r"[^a-z]", "", word.split()[0]) if word else ""
            return word if word in CLASSIFY_LABELS else "other"
        except Exception as e:
            out(f"  ! classify skipped ({type(e).__name__})")
            if on_error is not None:
                msg = str(e)
                if isinstance(e, urllib.error.HTTPError):
                    try:
                        msg = json.loads(e.read().decode("utf-8", "replace"))["error"]["message"]
                    except Exception:
                        pass
                on_error({"code": getattr(e, "code", None), "status": getattr(e, "reason", None),
                          "message": str(msg)[:300]})
            return None
    return classify


REJECTION_RE = re.compile(
    r"not to move forward|not (?:be )?mov(?:e|ing) forward|won't be moving forward|will not be moving forward|"
    r"decided to pursue other candidates|pursue other candidates|position has been filled|"
    r"(?:we've|we have) filled the (?:position|role)|no longer considering", re.I)
INTERVIEW_RE = re.compile(r"\bschedul\w*|\bavailability\b|\binterview\w*", re.I)


def keyword_classify(text):
    """The fallback when the LLM classifier can't answer: rejection phrases first (a rejection often
    mentions the interview process), then interview words, else other."""
    if REJECTION_RE.search(text or ""):
        return "rejection"
    if INTERVIEW_RE.search(text or ""):
        return "interview"
    return "other"


def default_classifier(out=print, key_env="GEMINI_API_KEY"):
    """What every sync uses: the Gemini classifier, and the keyword rules whenever it gives no answer
    (no key, API down, quota). Always returns interview | rejection | question | other."""
    llm = gemini_classifier(out=out, key_env=key_env)

    def classify(text):
        label = llm(text) if llm is not None else None
        return label if label in CLASSIFY_LABELS else keyword_classify(text)
    classify.uses_llm = llm is not None
    return classify


def classify_message(msg, classify=None):
    """What the sync makes of one inbound message, as one label: bounce (from a mailer daemon) |
    auto_reply (auto-reply headers / subject) | interview | rejection (the classifier's label) | reply.
    Mirrors process_thread's order; used by `coldstart eval replies`."""
    if DAEMON_RE.search(sender(msg)):
        return "bounce"
    if is_auto_reply(msg):
        return "auto_reply"
    label = None
    if classify is not None:
        try:
            label = classify(f"Subject: {headers(msg).get('subject', '')}\n\n{body_text(msg) or msg.get('snippet', '')}")
        except Exception:
            label = None
    return label if label in ("interview", "rejection") else "reply"


# ---- the sync -------------------------------------------------------------

@dataclass
class Stats:
    resolved: int = 0
    unresolved: int = 0
    bounces: int = 0
    replies: int = 0
    auto_replies: int = 0
    state_changes: int = 0
    notes: list = field(default_factory=list)

    def line(self):
        return (f"threads resolved {self.resolved}, unresolved {self.unresolved}; bounces {self.bounces}; "
                f"replies {self.replies}; auto-replies {self.auto_replies}; state changes {self.state_changes}")


class MailboxSync:
    def __init__(self, conn, gmail, mailbox, *, since=None, apply=False, today=None,
                 bounced_path="data/bounced.txt", classify: Optional[Callable] = None, out=print):
        """classify: interview | rejection | question | other for a reply's text. Every human reply is
        classified; without one given, the keyword rules (callers pass default_classifier())."""
        self.conn, self.gmail, self.mailbox = conn, gmail, mailbox
        self.apply, self.out = apply, out
        kw = classify

        def safe(text):              # a failing classifier falls back to the keywords
            try:
                label = kw(text) if kw is not None else None
            except Exception as e:
                self.log(f"! classifier failed ({type(e).__name__}); keyword rules used")
                label = None
            return label if label in CLASSIFY_LABELS else keyword_classify(text)
        self.classify = safe
        self.today = today or date.today()
        self.bounced_path = Path(bounced_path)
        row = conn.execute("SELECT address, last_sync_at FROM mailboxes WHERE name=?", (mailbox,)).fetchone()
        self.address = (row["address"] if row and row["address"] else gmail.profile()["emailAddress"]).lower()
        if since is None:
            since = (date.fromisoformat(row["last_sync_at"][:10]) - timedelta(days=1)
                     if row and row["last_sync_at"] else self.today - timedelta(days=30))
        self.since = since if isinstance(since, date) else date.fromisoformat(since)
        self.stats = Stats()
        self.suppress = []

    def log(self, msg):
        self.out(f"  {msg}")

    def _seen(self, message_id):
        return self.conn.execute("SELECT 1 FROM events WHERE gmail_message_id=?",
                                 (message_id,)).fetchone() is not None

    def _event(self, lead_id, type_, at, message_id=None, **detail):
        self.conn.execute(
            "INSERT INTO events(lead_id, type, at, detail, gmail_message_id) VALUES (?,?,?,?,?)",
            (lead_id, type_, at, json.dumps(detail), message_id))

    def _move(self, lead, new, at, note):
        S.transition(self.conn, lead["id"], new, at=at, note=note)
        self.stats.state_changes += 1
        self.log(f"state    {lead['company']}: {lead['state']} -> {new}")

    def _lead(self, lead_id):
        return self.conn.execute(
            "SELECT l.*, c.email FROM leads l LEFT JOIN contacts c ON c.id=l.contact_id WHERE l.id=?",
            (lead_id,)).fetchone()

    def _is_own(self, msg):
        return "SENT" in msg.get("labelIds", []) or sender(msg) == self.address

    # 1. thread ids
    def resolve_threads(self):
        terminal = tuple(S.TERMINAL)
        leads = self.conn.execute(
            f"""SELECT l.*, c.email FROM leads l JOIN contacts c ON c.id = l.contact_id
                WHERE l.mailbox=? AND l.gmail_thread_id IS NULL
                  AND l.state NOT IN ({','.join('?' * len(terminal))}) ORDER BY l.id""",
            (self.mailbox, *terminal)).fetchall()
        for lead in leads:
            ref = lead["thread_ref"] or ""
            if ref.isdigit():
                hx = thread_hex(ref)
                if self.gmail.get_thread(hx, format="minimal"):
                    self._set_thread(lead, hx, f"{ref} -> {hx} (confirmed)")
                    continue
                self.log(f"thread   {lead['company']}: {ref} -> {hx} not found; searching")
            query = f"in:sent to:{lead['email']}"
            if lead["origin"] == "cold":
                sent_on = self.conn.execute(
                    "SELECT min(at) FROM events WHERE lead_id=? AND type='sent'", (lead["id"],)
                ).fetchone()[0] or lead["last_activity_at"]
                if sent_on:
                    d = date.fromisoformat(sent_on[:10])
                    query += (f" after:{d - timedelta(days=1):%Y/%m/%d}"
                              f" before:{d + timedelta(days=2):%Y/%m/%d}")
            threads = list(dict.fromkeys(m["threadId"] for m in self.gmail.list_messages(query)))
            if len(threads) == 1:
                self._set_thread(lead, threads[0], f"found by search ({query})")
            else:
                self.stats.unresolved += 1
                self.log(f"UNRESOLVED {lead['company']}: {len(threads)} threads match `{query}`")

    def _set_thread(self, lead, thread_id, how):
        self.conn.execute("UPDATE leads SET gmail_thread_id=? WHERE id=?", (thread_id, lead["id"]))
        self.stats.resolved += 1
        self.log(f"thread   {lead['company']}: {how}")

    # 2. bounces
    def bounces(self):
        query = f"from:(mailer-daemon OR postmaster) after:{self.since:%Y/%m/%d}"
        for ref in self.gmail.list_messages(query):
            if self._seen(ref["id"]):
                continue
            self._handle_dsn(ref["id"], self.gmail.get_message(ref["id"], format="full"))

    def _handle_dsn(self, message_id, msg):
        at = msg_time(msg).isoformat(timespec="seconds")
        addrs = failed_recipients(msg)
        matched = False
        msg_id = message_id   # the UNIQUE id goes on the first event only
        for addr in addrs:
            rows = self.conn.execute(
                "SELECT l.id FROM leads l JOIN contacts c ON c.id=l.contact_id WHERE c.email=?",
                (addr,)).fetchall()
            for r in rows:
                matched = True
                lead = self._lead(r["id"])
                if addr not in self.suppress:
                    self.suppress.append(addr)
                if lead["state"] == S.BOUNCED:
                    self.log(f"bounce   {lead['company']} <{addr}>: already bounced")
                    continue
                self.stats.bounces += 1
                self.log(f"bounce   {lead['company']} <{addr}> ({at[:10]})")
                if S.can_transition(lead["state"], S.BOUNCED):
                    self._move(lead, S.BOUNCED, at, f"bounce detected for {addr}")
                else:
                    # a warm conversation can't be "bounced", but its contact is now unreachable:
                    # hand it back to Aryan to find another way in
                    if lead["state"] != S.YOUR_MOVE and S.can_transition(lead["state"], S.YOUR_MOVE):
                        self._move(lead, S.YOUR_MOVE, at, f"contact {addr} bounced; find another contact")
                    self.conn.execute("UPDATE leads SET next_action_at=? WHERE id=?",
                                      (self.today.isoformat(), lead["id"]))
                    self.log(f"         {lead['company']}: contact bounced; next action {self.today.isoformat()}")
                self._event(lead["id"], "bounce", at, msg_id, address=addr,
                            subject=headers(msg).get("subject"), mailbox=self.mailbox)
                msg_id = None
        if addrs and not matched:
            self.log(f"bounce   ignored: {', '.join(addrs)} is not a lead contact")
        elif not addrs:
            self.log(f"bounce   ignored: could not find the failed address in message {message_id}")

    # 3. replies
    def replies(self):
        terminal = tuple(S.TERMINAL)
        leads = self.conn.execute(
            f"""SELECT l.*, c.email FROM leads l LEFT JOIN contacts c ON c.id = l.contact_id
                WHERE l.mailbox=? AND l.gmail_thread_id IS NOT NULL
                  AND l.state NOT IN ({','.join('?' * len(terminal))}) ORDER BY l.id""",
            (self.mailbox, *terminal)).fetchall()
        for lead in leads:
            thread = self.gmail.get_thread(lead["gmail_thread_id"], format="metadata")
            if not thread:
                self.log(f"thread   {lead['company']}: {lead['gmail_thread_id']} no longer exists")
                continue
            self.reconcile(lead, thread)        # first: an unlabelled older reply decides before the own-reply rule
            self.process_thread(lead, thread, dsn=False)

    def process_thread(self, lead, thread, dsn=True):
        """Record new replies / auto-replies in one lead's thread (and, with dsn=True, bounce
        notices that Gmail threaded into it). Used by the sync and by the follow-up sender's
        fresh-thread check."""
        msgs = sorted(thread.get("messages", []), key=lambda m: int(m["internalDate"]))
        cutoff = self._cutoff(lead)
        latest_reply = None
        for m in msgs:
            if self._is_own(m) or self._seen(m["id"]):
                continue
            if DAEMON_RE.search(sender(m)):
                if dsn:   # the sync's bounce search covers these; a single-thread check must too
                    self._handle_dsn(m["id"], self.gmail.get_message(m["id"], format="full"))
                continue
            t = msg_time(m)
            if t < cutoff:
                continue
            h = headers(m)
            at = t.isoformat(timespec="seconds")
            detail = {"from": h.get("from"), "subject": h.get("subject"),
                      "snippet": m.get("snippet", ""), "mailbox": self.mailbox}
            if is_auto_reply(m):
                self.stats.auto_replies += 1
                self.log(f"auto     {lead['company']}: {h.get('subject', '')!r} ({at[:10]})")
                self._event(lead["id"], "auto_reply", at, m["id"], **detail)
                continue
            label = self._classify(m)
            detail["label"] = label
            self.stats.replies += 1
            self.log(f"reply    {lead['company']}: from {sender(m)} {h.get('subject', '')!r} ({at[:10]})"
                     + (f" [{label}]" if label else ""))
            self._event(lead["id"], "reply", at, m["id"], **detail)
            latest_reply = (at, label)
        if latest_reply:
            self._on_reply(lead, msgs, *latest_reply)
        self._own_reply(lead, msgs)

    def _cutoff(self, lead):
        """Messages before this are not new replies (already seen, or before the tracker's last activity)."""
        since_dt = datetime.combine(self.since, datetime.min.time())
        last_event = self.conn.execute(
            "SELECT max(at) FROM events WHERE lead_id=? AND type != 'note'", (lead["id"],)).fetchone()[0]
        # A warm lead's date-only last_activity_at comes from the hand-kept tracker and means "seen
        # through the end of that day". A cold lead's is the day the email went out, and event
        # times are exact, so those start the day.
        seen = _parse_ts(lead["last_activity_at"])
        if seen and len(lead["last_activity_at"]) == 10 and lead["origin"] != "cold":
            seen += timedelta(days=1)
        return max(c for c in (_parse_ts(last_event), seen, since_dt) if c)

    @staticmethod
    def _visible(msgs):
        return [m for m in sorted(msgs, key=lambda m: int(m["internalDate"])) if "DRAFT" not in m.get("labelIds", [])]

    def _inbound(self, m):
        return not self._is_own(m) and not DAEMON_RE.search(sender(m)) and not is_auto_reply(m)

    def _own_reply(self, lead, msgs):
        """The newest message in the thread is Aryan's own reply to someone: it isn't his move. Record it
        (a 'sent' event, source manual_reply), clear next_action_at, and a lead waiting on him goes to
        awaiting_reply (an interviewing lead keeps its state)."""
        msgs = self._visible(msgs)
        if len(msgs) < 2 or not self._is_own(msgs[-1]) or self._seen(msgs[-1]["id"]):
            return
        lead = self._lead(lead["id"])
        if lead["state"] not in WAITING_ON_ARYAN | {S.INTERVIEWING}:
            return
        if not any(self._inbound(m) for m in msgs[:-1]):
            return
        last = msgs[-1]
        at = msg_time(last).isoformat(timespec="seconds")
        self._event(lead["id"], "sent", at, last["id"], source="manual_reply",
                    subject=headers(last).get("subject"), mailbox=self.mailbox)
        if lead["state"] in WAITING_ON_ARYAN and S.can_transition(lead["state"], S.AWAITING_REPLY):
            self._move(lead, S.AWAITING_REPLY, at, "you replied in-thread")
        self.conn.execute("UPDATE leads SET next_action_at=NULL, last_activity_at=? WHERE id=?", (at, lead["id"]))
        self.log(f"         {lead['company']}: you replied last ({at[:10]}); nothing due")

    def reconcile(self, lead, thread):
        """Correct a lead the sync already handled: classify its newest inbound reply if that was never
        classified (older syncs only did so with --classify, and replies before the tracker cutoff were
        never recorded), apply the label, then the own-reply rule."""
        lead = self._lead(lead["id"])
        if lead["state"] not in (S.REPLIED, S.YOUR_MOVE):
            return
        msgs = self._visible(thread.get("messages", []))
        inbound = [m for m in msgs if self._inbound(m)]
        if inbound:
            m = inbound[-1]
            ev = self.conn.execute("SELECT id, detail FROM events WHERE gmail_message_id=?", (m["id"],)).fetchone()
            detail = json.loads(ev["detail"] or "{}") if ev else {}
            new = ev is None and msg_time(m) >= self._cutoff(lead)     # process_thread records new replies
            if not new and not detail.get("label"):
                label = self._classify(m)
                at = msg_time(m).isoformat(timespec="seconds")
                h = headers(m)
                if ev:
                    self.conn.execute("UPDATE events SET detail=? WHERE id=?",
                                      (json.dumps({**detail, "label": label, "reclassified": True}), ev["id"]))
                else:
                    self._event(lead["id"], "reply", at, m["id"], **{"from": h.get("from"), "subject": h.get("subject"),
                                "snippet": m.get("snippet", ""), "mailbox": self.mailbox, "label": label,
                                "reconciled": True})
                self.log(f"classify {lead['company']}: {h.get('subject', '')!r} ({at[:10]}) [{label}]")
                self._apply_label(lead, label, at)
        self._own_reply(lead, msgs)

    def _apply_label(self, lead, label, at):
        """rejection -> closed (nothing due); interview -> interviewing (due today); anything else ->
        your_move (due today)."""
        lead = self._lead(lead["id"])
        target = LABEL_STATE.get(label) or (S.INTERVIEWING if lead["state"] == S.INTERVIEWING else S.YOUR_MOVE)
        if lead["state"] != target and S.can_transition(lead["state"], target):
            self._move(lead, target, at, f"classified as {label}")
        if target != S.CLOSED:
            self.conn.execute("UPDATE leads SET next_action_at=? WHERE id=?", (self.today.isoformat(), lead["id"]))

    def _classify(self, m):
        """Every human reply gets a label (the classifier, else the keyword rules on its text)."""
        try:
            try:
                full = self.gmail.get_message(m["id"], format="full")
            except Exception:
                full = m   # fall back to the metadata copy (subject + snippet)
            text = f"Subject: {headers(full).get('subject', '')}\n\n{body_text(full) or m.get('snippet', '')}"
        except Exception:
            text = f"Subject: {headers(m).get('subject', '')}\n\n{m.get('snippet', '')}"
        return self.classify(text)

    def _on_reply(self, lead, msgs, at, label):
        """A new human reply: a cold lead becomes replied, then the label decides (rejection -> closed,
        interview -> interviewing, anything else -> your_move, due today). The own-reply rule runs after."""
        lead = self._lead(lead["id"])
        if lead["state"] in S.SENT_TYPE:
            self._move(lead, S.REPLIED, at, "reply detected")
        self.conn.execute("UPDATE leads SET last_activity_at=? WHERE id=?", (at, lead["id"]))
        self._apply_label(lead, label, at)
        lead = self._lead(lead["id"])
        if lead["next_action_at"]:
            self.log(f"         {lead['company']}: next action {lead['next_action_at']}")

    def run(self):
        mode = "APPLY" if self.apply else "DRY RUN (nothing is written; use --apply)"
        self.out(f"[{self.mailbox}] {self.address} since {self.since.isoformat()}: {mode}")
        self.conn.execute("BEGIN")
        try:
            self.resolve_threads()
            self.bounces()
            self.replies()
            self.conn.execute(
                "INSERT INTO mailboxes(name, address, last_sync_at) VALUES (?,?,?) "
                "ON CONFLICT(name) DO UPDATE SET last_sync_at=excluded.last_sync_at",
                (self.mailbox, self.address, datetime.now().isoformat(timespec="seconds")))
        except BaseException:
            self.conn.rollback()
            raise
        self._finish()
        self.out(f"[{self.mailbox}] {self.stats.line()}")
        return self.stats

    def _finish(self):
        """Commit (and write the suppression list) with --apply; roll back on a dry run."""
        if self.apply:
            self.conn.commit()
            for addr in self.suppress:
                importers._add_suppression(self.bounced_path, addr)
        else:
            self.conn.rollback()
            if self.suppress:
                self.log(f"would add to {self.bounced_path}: {', '.join(self.suppress)}")


def check_thread(conn, gmail, mailbox, lead_id, thread, *, apply, today=None,
                 bounced_path="data/bounced.txt", out=print):
    """Run the reply/bounce logic on one lead's already-fetched thread, in its own transaction.
    Returns the Stats. Used by the follow-up sender right before it sends."""
    s = MailboxSync(conn, gmail, mailbox, since=date(2000, 1, 1), apply=apply, today=today,
                    bounced_path=bounced_path, out=out)
    conn.execute("BEGIN")
    try:
        s.process_thread(s._lead(lead_id), thread)
    except BaseException:
        conn.rollback()
        raise
    s._finish()
    return s.stats


def sync_mailbox(conn, gmail, mailbox, **kw):
    return MailboxSync(conn, gmail, mailbox, **kw).run()
