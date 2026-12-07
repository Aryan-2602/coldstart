"""MIME construction and delivery for in-thread follow-ups (send or draft)."""
import base64
import re
from email.message import EmailMessage
from pathlib import Path

from ..gmail.watcher import headers, sender

COLDSTART_HEADER = "X-Coldstart"     # on every message Coldstart sends; shadow mode tells them apart by it
RE_PREFIX = re.compile(r"^\s*(re|fwd?)\s*:\s*", re.I)


def visible_messages(thread):
    """Thread messages in time order, ignoring unsent drafts."""
    msgs = [m for m in thread.get("messages", []) if "DRAFT" not in m.get("labelIds", [])]
    return sorted(msgs, key=lambda m: int(m["internalDate"]))


def is_own(msg, address):
    return "SENT" in msg.get("labelIds", []) or sender(msg) == address.lower()


def reply_subject(subject):
    s = subject or ""
    while RE_PREFIX.match(s):
        s = RE_PREFIX.sub("", s, count=1)
    return f"Re: {s}".rstrip()


def reply_headers(thread):
    """(subject, in_reply_to, references) for a reply to the last message in the thread."""
    msgs = visible_messages(thread)
    first, last = headers(msgs[0]), headers(msgs[-1])
    mid = last.get("message-id")
    refs = " ".join(x for x in (last.get("references"), mid) if x) or None
    return reply_subject(first.get("subject")), mid, refs


def build_mime(*, from_addr, to, subject, body, in_reply_to=None, references=None, attachment=None,
               kind="email"):
    """kind goes in the X-Coldstart header: first_email | followup | report."""
    msg = EmailMessage()
    msg[COLDSTART_HEADER] = kind
    msg["From"] = from_addr
    msg["To"] = to
    msg["Subject"] = subject
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to
    if references:
        msg["References"] = references
    msg.set_content(body)
    if attachment:
        p = Path(attachment)
        msg.add_attachment(p.read_bytes(), maintype="application", subtype="pdf", filename=p.name)
    return msg


def encode(msg):
    return base64.urlsafe_b64encode(msg.as_bytes()).decode()


def deliver(gmail, msg, thread_id, mode):
    """Send or draft. Returns {"id": message id, "threadId": thread id or None}."""
    raw = encode(msg)
    if mode == "draft":
        r = gmail.create_draft(raw, thread_id)
        m = r.get("message", {})
        return {"id": m.get("id") or r.get("id"), "threadId": m.get("threadId") or thread_id}
    if mode == "send":
        r = gmail.send_message(raw, thread_id)
        return {"id": r["id"], "threadId": r.get("threadId") or thread_id}
    raise ValueError(f"unknown mode {mode!r}")


class Pacer:
    """Random [min_gap, max_gap] pause before every delivery attempt except the first one this
    Pacer makes, and up to max_retries retries. Shared by follow-ups and new emails, so one
    `coldstart run` keeps the gaps across both."""

    def __init__(self, cfg, sleep, rand):
        p = cfg["pacing"]
        self.attempts = 1 + p["max_retries"]
        self.gap = (p["min_gap_seconds"], p["max_gap_seconds"])
        self.sleep, self.rand = sleep, rand
        self.started = False

    def deliver(self, gmail, msg, thread_id, mode):
        """(response, None) on success, (None, last exception) after all attempts fail."""
        err = None
        for _ in range(self.attempts):
            if self.started:
                self.sleep(self.rand(*self.gap))
            self.started = True
            try:
                return deliver(gmail, msg, thread_id, mode), None
            except Exception as e:     # retry, then the caller logs and moves on
                err = e
        return None, err
