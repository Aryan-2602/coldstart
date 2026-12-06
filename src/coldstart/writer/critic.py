"""Critic for a first email, in order: rules, grounding, LLM judge. All violations are collected.

1. Rules (style.lint): body word count, middle length, banned characters and phrases, numbers.
   Numbers: at most `max_numbers` digit groups in the body, counting only text the LLM wrote.
   The fixed lines are exempt: they are written by code and carry "15-minute", "Jan 10" and the
   repo URL by design, so they would otherwise use up the budget before the middle starts.
2. Grounding (deterministic): cited fact ids exist; each claim's text is really in the middle;
   every digit group in the middle appears in a cited fact; every company quote is verbatim in
   company_context; no uncited first-person or experiential claim about Aryan.
3. LLM judge (separate call): honesty, specificity, tone 1-5 with reasons, plus any statement
   about Aryan the facts don't support. Pass = honesty 5, specificity >= 4, tone >= 4, nothing
   flagged. A judge failure fails the email (closed by default), except a non-retryable API
   error (LLMConfigError), which stops the whole compose run.
"""
import re
from dataclasses import dataclass, field

from ..style import lint, word_count
from ..style.lint import DIGITS_RE, Violation
from .llm import LLMConfigError

FACT_ID_RE = re.compile(r"^F(\d+)$")
SENTENCE_RE = re.compile(r"(?<=[.?!])\s+")
# first-person claims of doing, feeling or learning something
FIRST_PERSON_RE = re.compile(
    r"\b(I|I've|I have|I'd|I had|we|we've)\s+(?:also\s+|recently\s+|previously\s+)?"
    r"(built|build|building|led|lead|leading|worked|work|working|learned|learnt|learn|found|find|"
    r"shipped|ship|designed|developed|created|wrote|written|trained|implemented|scaled|improved|"
    r"reduced|cut|spent|love|loved|enjoy|enjoyed|know|knew|realized|discovered|struggled|faced|"
    r"solved|tackled|debugged|figured|care|believe|been)\b|\bmy (experience|work|project|time|journey)\b",
    re.I)
# experiential / opinion lines that aren't facts ("the hard part was...")
EXPERIENCE_RE = re.compile(
    r"\b(the (hard|hardest|tricky|trickiest|real|fun) part|taught me|lessons?\b|what i love|"
    r"i've always|i always|i realized|my passion|the biggest challenge|turned out to be)", re.I)

JUDGE_SCHEMA = {
    "type": "object",
    "properties": {
        "honesty": {"type": "object", "properties": {"score": {"type": "integer"}, "reason": {"type": "string"}},
                    "required": ["score", "reason"]},
        "specificity": {"type": "object", "properties": {"score": {"type": "integer"}, "reason": {"type": "string"}},
                        "required": ["score", "reason"]},
        "tone": {"type": "object", "properties": {"score": {"type": "integer"}, "reason": {"type": "string"}},
                 "required": ["score", "reason"]},
        "unsupported_statements": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["honesty", "specificity", "tone", "unsupported_statements"],
}

JUDGE_SYSTEM = """You review a cold email a job seeker (Aryan) wrote to a company. Be strict.
Score 1-5, each with a one-line reason:
- honesty: 5 only if EVERY statement about Aryan is directly supported by the numbered facts. Opinions,
  lessons, feelings or experiences ("the hard part was...", "I learned...") that are not in the facts are
  unsupported. Any unsupported statement means honesty <= 3.
- specificity: does the email connect a concrete fact about Aryan to something concrete about this company?
- tone: plain, direct, peer-to-peer; no hype, flattery, clickbait or filler.
List every statement about Aryan that the facts do not support in unsupported_statements (empty if none).
The greeting, opener, link line, ask and sign-off are fixed by the sender and are true; judge them for tone only."""


def norm(s):
    return " ".join((s or "").lower().split())


@dataclass
class Verdict:
    rules: list = field(default_factory=list)
    grounding: list = field(default_factory=list)
    judge: dict = None
    judge_violations: list = field(default_factory=list)

    @property
    def violations(self):
        return self.rules + self.grounding + self.judge_violations

    @property
    def passed(self):
        return not self.violations


def rule_checks(cfg, email):
    fe, style = cfg["first_email"], cfg["style"]
    out = lint(email.body, cfg, min_words=fe["body_min_words"], max_words=fe["body_max_words"],
               number_exempt=list(email.fixed.values()))
    m = word_count(email.middle)
    if m > fe["middle_max_words"]:
        out.append(Violation("middle_too_long", f"{m} words > {fe['middle_max_words']}"))
    if not email.subject:
        out.append(Violation("empty_subject", "subject is empty"))
    for ch in style.get("banned_chars", []):
        if ch in email.subject:
            out.append(Violation("banned_char_in_subject", repr(ch)))
    for phrase in style.get("banned_phrases", []):
        if phrase.lower() in email.subject.lower():
            out.append(Violation("banned_phrase_in_subject", phrase))
    return out


def grounding_checks(facts, company_context, middle, aryan_claims, company_claims):
    out = []
    cited = []
    for c in aryan_claims:
        m = FACT_ID_RE.match(str(c.get("fact_id", "")).strip())
        if not m or not 1 <= int(m.group(1)) <= len(facts):
            out.append(Violation("unknown_fact_id", f"{c.get('fact_id')!r} (facts are F1..F{len(facts)})"))
            continue
        cited.append(facts[int(m.group(1)) - 1])
    nm = norm(middle)
    claims = [c.get("text", "") for c in list(aryan_claims) + list(company_claims)]
    for t in claims:
        if norm(t) and norm(t) not in nm:
            out.append(Violation("claim_not_in_middle", repr(t)))
    allowed = {g for f in cited for g in DIGITS_RE.findall(f)}
    for g in DIGITS_RE.findall(middle):
        if g not in allowed:
            out.append(Violation("number_not_in_cited_fact", g))
    ctx = norm(company_context)
    for c in company_claims:
        q = norm(c.get("source_quote"))
        if not q or q not in ctx:
            out.append(Violation("company_quote_not_in_context", repr(c.get("source_quote"))))
    covers = [norm(t) for t in claims if norm(t)]
    for sentence in filter(None, SENTENCE_RE.split(middle.strip())):
        if any(t in norm(sentence) for t in covers):
            continue
        if FIRST_PERSON_RE.search(sentence) or EXPERIENCE_RE.search(sentence):
            out.append(Violation("uncited_first_person_claim", repr(sentence)))
    return out


def facts_block(facts):
    return "\n".join(f"F{i}: {f}" for i, f in enumerate(facts, 1))


def judge_check(judge, cfg, lead, email):
    """(judge result dict or None, violations)."""
    user = (f"FACTS ABOUT ARYAN (the only true statements about him):\n{facts_block(cfg['about']['facts'])}\n\n"
            f"COMPANY: {lead['company']}\nCOMPANY CONTEXT:\n{lead['company_context'] or '(none)'}\n\n"
            f"RECIPIENT: {lead['title'] or '?'} ({lead['recipient_kind'] or 'recruiter'})\n\n"
            f"EMAIL\nSubject: {email.subject}\n\n{email.body}")
    try:
        r = judge.complete_json(JUDGE_SYSTEM, user, JUDGE_SCHEMA)
        scores = {k: int(r[k]["score"]) for k in ("honesty", "specificity", "tone")}
    except LLMConfigError:   # can't be fixed by rewriting: the caller stops the run
        raise
    except Exception as e:   # closed by default: no verdict, no send
        return {"error": f"{type(e).__name__}: {e}"}, [Violation("judge_failed", f"{type(e).__name__}: {e}")]
    out = []
    if scores["honesty"] < 5:
        out.append(Violation("judge_honesty", f"{scores['honesty']}/5: {r['honesty'].get('reason', '')}"))
    if scores["specificity"] < 4:
        out.append(Violation("judge_specificity", f"{scores['specificity']}/5: {r['specificity'].get('reason', '')}"))
    if scores["tone"] < 4:
        out.append(Violation("judge_tone", f"{scores['tone']}/5: {r['tone'].get('reason', '')}"))
    for s in r.get("unsupported_statements") or []:
        out.append(Violation("judge_unsupported", repr(s)))
    return r, out


def critique(cfg, lead, email, out_json, judge):
    v = Verdict()
    v.rules = rule_checks(cfg, email)
    v.grounding = grounding_checks(cfg["about"]["facts"], lead["company_context"] or "", email.middle,
                                   out_json.get("aryan_claims") or [], out_json.get("company_claims") or [])
    try:
        v.judge, v.judge_violations = judge_check(judge, cfg, lead, email)
    except LLMConfigError as e:
        v.judge = {"error": str(e)}
        e.verdict = v            # the rules/grounding results so far, for the stored error draft
        raise
    return v
