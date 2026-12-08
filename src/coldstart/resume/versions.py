"""resume_versions rows, and which resume file an email attaches.

  - a new first email attaches the lead's latest passing tailored resume when [resume] tailor = true
    and the file is still on disk with the recorded sha256; otherwise sender.resume_path
  - the 'sent' event records the attached file; a follow-up attaches that SAME file
"""
import json
from datetime import datetime
from pathlib import Path

from . import bank as B


def store(conn, lead_id, *, status, path=None, bank_sha256, selection, critic, gaps, gdoc_id=None):
    sha = B.sha256_file(path) if path else None
    with conn:
        cur = conn.execute(
            """INSERT INTO resume_versions(lead_id, status, path, sha256, bank_sha256, selection_json,
                   critic_json, gaps_json, created_at, gdoc_id) VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (lead_id, status, str(path) if path else None, sha, bank_sha256,
             json.dumps(selection, ensure_ascii=False), json.dumps(critic, ensure_ascii=False),
             json.dumps(gaps, ensure_ascii=False), datetime.now().isoformat(timespec="seconds"), gdoc_id))
    return cur.lastrowid


def store_base_check(conn, *, template_doc_id, original_sha256, doc_id, path, problems):
    with conn:
        return conn.execute(
            """INSERT INTO resume_base_checks(template_doc_id, original_sha256, doc_id, path, passed,
                   problems_json, created_at) VALUES (?,?,?,?,?,?,?)""",
            (template_doc_id, original_sha256, doc_id, str(path), int(not problems),
             json.dumps(problems, ensure_ascii=False), datetime.now().isoformat(timespec="seconds"))).lastrowid


def base_check_passed(conn, template_doc_id, original_sha256):
    """Has `resume render-base` passed for this template and this original PDF (latest run)?"""
    row = conn.execute("""SELECT passed FROM resume_base_checks WHERE template_doc_id = ? AND original_sha256 = ?
                          ORDER BY id DESC LIMIT 1""", (template_doc_id, original_sha256)).fetchone()
    return bool(row and row["passed"])


def base_check_path(conn, template_doc_id, original_sha256):
    """The export of the latest passing base check (the layout model calibrates against it)."""
    row = conn.execute("""SELECT path FROM resume_base_checks WHERE template_doc_id = ? AND original_sha256 = ?
                          AND passed = 1 ORDER BY id DESC LIMIT 1""", (template_doc_id, original_sha256)).fetchone()
    return Path(row["path"]) if row and row["path"] else None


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
    row = conn.execute("SELECT detail FROM events WHERE lead_id = ? AND type = 'sent' "
                       "AND COALESCE(json_extract(detail, '$.source'), '') != 'manual_reply' ORDER BY id DESC LIMIT 1",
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


def _codes(violations, limit=3):
    """'code: message' strings -> 'code (message), ...' trimmed to the first few."""
    vs = [str(v) for v in violations or []]
    out = "; ".join(v if len(v) <= 160 else v[:157] + "..." for v in vs[:limit])
    return out + (f"; +{len(vs) - limit} more" if len(vs) > limit else "")


def failure_reason(row):
    """Why a tailored version didn't pass, by stage: 'critic: ...', 'fidelity: ...', 'page: ...' (render /
    layout: it doesn't fit one page), 'llm error: ...'. None for a passed version."""
    if row is None or row["status"] == "passed":
        return None
    try:
        critic = json.loads(row["critic_json"] or "null")
    except ValueError:
        critic = None
    if row["status"] == "error":
        last = (critic or [[]])[-1] if isinstance(critic, list) else []
        return "llm error" + (f": {_codes(last)}" if last else "")
    if not isinstance(critic, dict):
        return row["status"]
    if critic.get("fidelity"):
        return f"fidelity: {_codes(critic['fidelity'])}"
    if critic.get("render"):
        return f"page: {str(critic['render'])[:200]}"
    attempts = [a for a in critic.get("attempts") or [] if a]
    if attempts:
        last = attempts[-1]
        vs = list(last.get("selection") or []) + [str(v) for v in last.get("judge_violations") or []]
        if vs:
            return f"critic ({len(attempts)} attempt{'s' if len(attempts) > 1 else ''}): {_codes(vs)}"
    return row["status"]
