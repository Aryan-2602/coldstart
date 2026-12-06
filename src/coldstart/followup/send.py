"""MIME construction and delivery for in-thread follow-ups (send or draft)."""
import base64
import re
from email.message import EmailMessage
from pathlib import Path

from ..gmail.watcher import headers, sender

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


def build_mime(*, from_addr, to, subject, body, in_reply_to=None, references=None, attachment=None):
    msg = EmailMessage()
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
    """Send or draft; returns the Gmail message id."""
    raw = encode(msg)
    if mode == "draft":
        r = gmail.create_draft(raw, thread_id)
        return r.get("message", {}).get("id") or r.get("id")
    if mode == "send":
        return gmail.send_message(raw, thread_id)["id"]
    raise ValueError(f"unknown mode {mode!r}")
