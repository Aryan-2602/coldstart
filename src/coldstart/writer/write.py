"""Write -> critique -> rewrite (up to llm.max_rewrites) for one lead. Every attempt is stored.

The LLM returns only {subject, middle, link_choice, aryan_claims, company_claims}; code assembles
the email around it (assemble.py). A passing attempt is `approved`; failing attempts are
`rejected` with their violations, and the next attempt is told exactly what failed.
"""
import json
from dataclasses import dataclass, field
from datetime import datetime

from ..style.lint import Violation
from . import critic
from .assemble import assemble, middle_budget
from .llm import LLMConfigError

WRITER_SCHEMA = {
    "type": "object",
    "properties": {
        "subject": {"type": "string"},
        "middle": {"type": "string"},
        "link_choice": {"type": "string", "enum": ["default", "nlp", "general"]},
        "aryan_claims": {"type": "array", "items": {
            "type": "object", "properties": {"text": {"type": "string"}, "fact_id": {"type": "string"}},
            "required": ["text", "fact_id"]}},
        "company_claims": {"type": "array", "items": {
            "type": "object", "properties": {"text": {"type": "string"}, "source_quote": {"type": "string"}},
            "required": ["text", "source_quote"]}},
    },
    "required": ["subject", "middle", "link_choice", "aryan_claims", "company_claims"],
}

WRITER_SYSTEM = """You write ONLY the subject line and the middle of a short cold email from Aryan, a job seeker,
to someone at a company. Code writes everything else (greeting, the opener sentence before your middle,
a link line, the ask, and the sign-off), so do not write any of those.

The middle is a hook plus 1-2 connecting sentences that tie ONE or TWO of Aryan's facts to what this company
builds or is hiring for. It continues directly after the opener sentence.

Hard rules:
- Every statement about Aryan must restate one numbered fact as written. Cite it in aryan_claims with the
  exact text you used from the middle and its fact id (e.g. "F2").
- No opinions, lessons, feelings or experiences that are not in the facts. Lines like "the hard part was...",
  "I learned...", "I love..." are forbidden.
- Statements about the company come only from COMPANY CONTEXT. Cite each in company_claims with the exact
  text you used and a verbatim source_quote copied from the context.
- If unsure, leave it out. Shorter and true beats longer and vague.
- Style: no em dashes, no exclamation marks, none of the banned phrases. At most one number in the middle,
  and only a number that appears in a fact you cite.
- link_choice: "nlp" for NLP, fine-tuning, legal or document AI; "general" for non-technical recipients or
  broad fits; otherwise "default"."""


@dataclass
class Attempt:
    number: int
    status: str
    subject: str = ""
    body: str = ""
    middle: str = ""
    link_choice: str = ""
    output: dict = field(default_factory=dict)
    verdict: critic.Verdict = None
    draft_id: int = None

    @property
    def violations(self):
        return self.verdict.violations if self.verdict else []


@dataclass
class Result:
    lead_id: int
    attempts: list

    @property
    def final(self):
        return self.attempts[-1]

    @property
    def approved(self):
        return self.final.status == "approved"


def writer_prompt(cfg, lead, feedback=None):
    lo, hi = middle_budget(cfg, lead)
    fe, style = cfg["first_email"], cfg["style"]
    user = (f"COMPANY: {lead['company']}\n"
            f"RECIPIENT: {lead['name'] or lead['email']}, {lead['title'] or 'title unknown'} "
            f"(kind: {lead['recipient_kind'] or 'recruiter'})\n"
            f"COMPANY CONTEXT (the only source for company statements):\n{lead['company_context'] or '(none)'}\n\n"
            f"FACTS ABOUT ARYAN (the only source for statements about him):\n"
            f"{critic.facts_block(cfg['about']['facts'])}\n\n"
            f"OPENER (already written, your middle follows it): {fe['opener']}\n"
            f"MIDDLE LENGTH: {lo}-{hi} words.\n"
            f"SUBJECT: {fe['subject_rule']}.\n"
            f"BANNED PHRASES: {', '.join(style['banned_phrases'])}\n"
            f"BANNED CHARACTERS: {' '.join(style['banned_chars'])}")
    if feedback:
        prev, problems = feedback
        user += ("\n\nYOUR PREVIOUS ATTEMPT FAILED REVIEW. Previous output:\n" + json.dumps(prev, ensure_ascii=False)
                 + "\nFix every one of these problems:\n" + "\n".join(f"- {p}" for p in problems))
    return WRITER_SYSTEM, user


def _store(conn, lead_id, a):
    v = a.verdict
    cur = conn.execute(
        """INSERT INTO drafts(lead_id, attempt, subject, body, middle, link_choice, claims_json, lint_json,
               grounding_json, judge_json, status, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
        (lead_id, a.number, a.subject, a.body, a.middle, a.link_choice,
         json.dumps({"aryan_claims": a.output.get("aryan_claims", []),
                     "company_claims": a.output.get("company_claims", [])}, ensure_ascii=False),
         json.dumps([str(x) for x in v.rules], ensure_ascii=False),
         json.dumps([str(x) for x in v.grounding], ensure_ascii=False),
         json.dumps({"result": v.judge, "violations": [str(x) for x in v.judge_violations]}, ensure_ascii=False),
         a.status, datetime.now().isoformat(timespec="seconds")))
    conn.commit()
    return cur.lastrowid


class ComposeAborted(Exception):
    """A non-retryable API error stopped the run. `error` is the LLMConfigError (with .env_var),
    `result` holds this lead's attempts, the last of which is stored with status 'error'."""

    def __init__(self, error, result):
        super().__init__(str(error))
        self.error, self.result = error, result


def write_lead(conn, cfg, lead, writer, judge=None, *, store=True):
    """Run the write/critique loop for one lead (a row with lead + contact columns).

    Content failures (rules, grounding, judge scores, unparseable output) are fed back for up to
    llm.max_rewrites rewrites. A non-retryable API error (LLMConfigError) from the writer or judge
    is stored as an `error` draft and raises ComposeAborted at once: no rewrite is spent on it."""
    judge = judge or writer
    attempts, feedback = [], None
    for n in range(1, 2 + cfg["llm"]["max_rewrites"]):
        system, user = writer_prompt(cfg, lead, feedback)
        fatal = None
        try:
            out = writer.complete_json(system, user, WRITER_SCHEMA)
            if not isinstance(out.get("middle"), str) or not isinstance(out.get("subject"), str):
                raise ValueError("missing subject or middle")
        except LLMConfigError as e:
            fatal = e
            a = Attempt(n, "error", verdict=critic.Verdict(rules=[Violation("writer_api_error", str(e))]))
        except Exception as e:
            a = Attempt(n, "rejected", verdict=critic.Verdict(
                rules=[Violation("writer_failed", f"{type(e).__name__}: {e}")]))
        else:
            email = assemble(cfg, lead, out["subject"], out["middle"], out.get("link_choice"))
            try:
                verdict = critic.critique(cfg, lead, email, out, judge)
                status = "approved" if verdict.passed else "rejected"
            except LLMConfigError as e:
                fatal, status = e, "error"
                verdict = getattr(e, "verdict", None) or critic.Verdict()
                verdict.judge_violations = [Violation("judge_api_error", str(e))]
            a = Attempt(n, status, email.subject, email.body, email.middle, email.link_choice, out, verdict)
        if store:
            a.draft_id = _store(conn, lead["id"], a)
        attempts.append(a)
        if fatal:
            raise ComposeAborted(fatal, Result(lead["id"], attempts))
        if a.status == "approved":
            break
        feedback = (a.output, [str(x) for x in a.violations])
    return Result(lead["id"], attempts)


LEAD_SQL = """SELECT l.*, c.email, c.name, c.first_name, c.title, c.verified_via FROM leads l
              JOIN contacts c ON c.id = l.contact_id"""


def lead_row(conn, lead_id):
    return conn.execute(LEAD_SQL + " WHERE l.id = ?", (lead_id,)).fetchone()


def leads_to_write(conn):
    """Cold, verified leads with no approved/pending/sent draft yet."""
    return conn.execute(
        LEAD_SQL + """ WHERE l.origin='cold' AND l.state='verified' AND NOT EXISTS (
            SELECT 1 FROM drafts d WHERE d.lead_id = l.id AND d.status IN ('approved','pending','sent'))
            ORDER BY l.id""").fetchall()
