"""resume_versions rows, and which resume file an email attaches.

  - a new first email attaches the lead's latest passing tailored resume when [resume] tailor = true
    and the file is still on disk with the recorded sha256; otherwise sender.resume_path
  - the 'sent' event records the attached file; a follow-up attaches that SAME file
"""
import json
from datetime import datetime
from pathlib import Path

from . import bank as B


def store(conn, lead_id, *, status, path=None, bank_sha256, selection, critic, gaps):
    sha = B.sha256_file(path) if path else None
    with conn:
        cur = conn.execute(
            """INSERT INTO resume_versions(lead_id, status, path, sha256, bank_sha256, selection_json,
                   critic_json, gaps_json, created_at) VALUES (?,?,?,?,?,?,?,?,?)""",
            (lead_id, status, str(path) if path else None, sha, bank_sha256,
             json.dumps(selection, ensure_ascii=False), json.dumps(critic, ensure_ascii=False),
             json.dumps(gaps, ensure_ascii=False), datetime.now().isoformat(timespec="seconds")))
    return cur.lastrowid


def latest(conn, lead_id, status="passed"):
    q = "SELECT * FROM resume_versions WHERE lead_id = ?" + (" AND status = ?" if status else "")
    args = (lead_id, status) if status else (lead_id,)
    return conn.execute(q + " ORDER BY id DESC LIMIT 1", args).fetchone()


def tailored_for(conn, cfg, lead_id):
    """The lead's latest passing tailored resume if tailoring is on and the file is intact, else None."""
    if not cfg.get("resume", {}).get("tailor"):
        return None
    row = latest(conn, lead_id)
    if row is None or not row["path"] or not Path(row["path"]).exists():
        return None
    if row["sha256"] and B.sha256_file(row["path"]) != row["sha256"]:
        return None
    return Path(row["path"])


def for_new_email(conn, cfg, lead_id):
    return tailored_for(conn, cfg, lead_id) or Path(cfg["sender"]["resume_path"])


def sent_attachment(conn, lead_id):
    """The file the lead's first email attached, from its 'sent' event (None for older sends)."""
    row = conn.execute("SELECT detail FROM events WHERE lead_id = ? AND type = 'sent' ORDER BY id DESC LIMIT 1",
                       (lead_id,)).fetchone()
    if row is None or not row["detail"]:
        return None
    try:
        a = json.loads(row["detail"]).get("attachment")
    except (ValueError, AttributeError):
        return None
    return Path(a) if a else None


def for_followup(conn, cfg, lead_id):
    """(path, problem): the first email's attachment, or the base resume for sends that predate this
    record. problem is set when the recorded file is gone (the follow-up must not swap it)."""
    a = sent_attachment(conn, lead_id)
    if a is None:
        return Path(cfg["sender"]["resume_path"]), None
    if not a.exists():
        return a, f"the first email's attachment {a} is missing"
    return a, None
