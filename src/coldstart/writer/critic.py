"""Critic for a first email, in order: rules, grounding, LLM judge. All violations are collected.

1. Rules (style.lint): body word count, middle length, banned characters and phrases, numbers,
   and the subject (<= 9 words, names the company or a role word, not generic).
   Numbers: at most `max_numbers` digit groups in the body, counting only text the LLM wrote.
   The fixed lines are exempt: they are written by code and carry "15-minute", "Jan 10" and the
   repo URL by design, so they would otherwise use up the budget before the middle starts.
2. Grounding (deterministic): cited fact ids exist; each claim's text is really in the middle;
   every digit group in the middle appears in a cited fact; every company quote is verbatim in
   company_context; no uncited first-person or experiential claim about Aryan; no invented reason
   joining a company fact to an Aryan fact (separate sentences, no "since/because/so/aligns with...");
   for VCs, exactly one cited fact plus a quoted line on the fund's focus.
3. LLM judge (separate call): honesty, specificity, tone 1-5 with reasons, plus any statement
   about Aryan the facts don't support. Pass = honesty 5, specificity >= 4, tone >= 4, nothing
   flagged. A judge failure fails the email (closed by default), except a non-retryable API
   error (LLMConfigError), which stops the whole compose run.
"""
import re
from dataclasses import dataclass, field

from ..style import lint, lint_subject, word_count
from ..style.lint import DIGITS_RE, Violation, company_names
from .llm import LLMConfigError, LLMTransientError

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

# words that turn "company does X" + "Aryan did Y" into "Aryan did Y because of X" (an invented reason)
CONNECTOR_RE = re.compile(
    r"\b(since|because|so|which is why|that's why|that is why|this is why|connects? to|connected to|"
    r"aligns? with|aligned with|in line with|lines? up with|relates? to|related to|relevant to|maps? to|"
    r"fits?|matches|given that)\b", re.I)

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

JUDGE_BASE = """You review a cold email a job seeker (Aryan) wrote. Be strict.
Score 1-5, each with a one-line reason:
- honesty: 5 only if EVERY statement about Aryan is directly supported by the numbered facts. Opinions,
  lessons, feelings or experiences ("the hard part was...", "I learned...") that are not in the facts are
  unsupported. Any unsupported statement means honesty <= 3.
  A true company fact + a true Aryan fact joined by an invented reason is dishonest -> honesty <= 3.
  An invented reason needs an explicit connector or stated relation between the two facts ("since",
  "because", "so", "which is why", "connects to", "aligns with", "as <Company>", "relevant to your ...").
  The REQUIRED shape is one sentence about the company followed by a separate sentence about Aryan with
  no connector. Two separate sentences side by side are NOT an invented reason; do not lower honesty for
  that juxtaposition, and do not read a causal link into it.
    HONEST (required shape): "Distyl delivers production AI systems in weeks or months. I built Inferno,
                              an LLM inference engine with continuous batching."
    DISHONEST (invented reason): "Since Distyl delivers production AI systems, I built Inferno."
- specificity: {specificity}
- tone: plain, direct, peer-to-peer; no hype, flattery, clickbait or filler.
List every statement about Aryan that the facts do not support, and every invented reason, in
unsupported_statements (empty if none).
The greeting, opener, link line, ask and sign-off are fixed by the sender and are true; judge them for tone only."""

SPECIFICITY = {
    "vc": ("this is a VC / talent-network contact. Is it clear why a portfolio company would want to hire him "
           "(a concrete, cited thing he built), and does it say what the fund focuses on? Do NOT score whether "
           "his work matches the fund's thesis; a claim that his project relates to the thesis is a flaw. "
           "Naming specific portfolio companies is NOT expected (the ask covers that), so do not lower "
           "specificity for its absence. Quoting the fund's own description of its focus is REQUIRED by the "
           "sender's format, so it is not flattery or filler: do not lower tone for it."),
    None: "does the email pair a concrete fact about Aryan with something concrete about this company?",
}


def judge_system(kind):
    return JUDGE_BASE.format(specificity=SPECIFICITY.get(kind, SPECIFICITY[None]))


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


def rule_checks(cfg, email, lead):
    fe = cfg["first_email"]
    out = lint(email.body, cfg, min_words=fe["body_min_words"], max_words=fe["body_max_words"],
               number_exempt=list(email.fixed.values()))
    m = word_count(email.middle)
    if m > fe["middle_max_words"]:
        out.append(Violation("middle_too_long", f"{m} words > {fe['middle_max_words']}"))
    out += lint_subject(email.subject, cfg, company=lead["company"], title=lead["title"] or "",
                        context=lead["company_context"] or "")
    return out


LEADING_PRONOUN_RE = re.compile(r"^\s*(it|we|they|our)\b", re.I)
TOKEN_RE = re.compile(r"[a-z0-9]+(?:'[a-z]+)?")
SUPPORT_THRESHOLD = 0.8


def _tokens(text):
    return set(TOKEN_RE.findall((text or "").lower()))


def sentence_supported(sentence, quote, company):
    """Is the email's company sentence a light restatement of its (verbatim) quote? A leading
    It/We/They/Our in the quote stands for the company's name; then at least 80% of the
    sentence's words must appear in the quote. Word overlap can't see a meaning change made with the
    same words ("Our partners include X" vs "<Co> partners with X"); the LLM judge is the backstop
    for that."""
    quote = LEADING_PRONOUN_RE.sub(company or "", quote or "", count=1)
    words = _tokens(sentence)
    if not words:
        return False
    return len(words & _tokens(quote)) / len(words) >= SUPPORT_THRESHOLD


def _reason_violations(middle, aryan_claims, company_claims, company):
    """Rule: a true company fact and a true Aryan fact may not be joined by an invented reason.
    Required shape: one sentence about the company, then a separate sentence about Aryan.
      - an Aryan claim and a company claim (or the company's name) in the same sentence -> violation
      - an Aryan-claim sentence using a connector that makes the company the reason ("since",
        "because", "so", "that's why", "aligns with", "as <Company>", ...) while the middle talks
        about the company -> violation"""
    out = []
    aryan = [norm(c.get("text")) for c in aryan_claims if norm(c.get("text"))]
    comp = [norm(c.get("text")) for c in company_claims if norm(c.get("text"))]
    names = sorted(company_names(company), key=len, reverse=True)
    name_re = re.compile(r"\b(" + "|".join(map(re.escape, names)) + r")\b") if names else None
    connector_re = CONNECTOR_RE if not names else re.compile(
        CONNECTOR_RE.pattern + r"|\bas\s+(?:" + "|".join(map(re.escape, names)) + r")\b", re.I)
    talks_about_company = bool(comp) or bool(name_re and name_re.search(norm(middle)))
    for sentence in filter(None, SENTENCE_RE.split(middle.strip())):
        s = norm(sentence)
        if not any(a in s for a in aryan):
            continue
        rest = s
        for a in aryan:
            rest = rest.replace(a, " ")
        if any(c in s for c in comp) or (name_re and name_re.search(rest)):
            out.append(Violation("company_and_aryan_in_one_sentence",
                                 f"{sentence!r}: put the company fact and Aryan's fact in separate sentences"))
        m = connector_re.search(rest)
        if m and talks_about_company:
            out.append(Violation("invented_reason", f"{m.group(0)!r} in {sentence!r} makes the company the "
                                                    "reason for Aryan's work"))
    return out


COMPANY_PRONOUN_RE = re.compile(r"\b(you|your|yours|they|their|them)\b", re.I)
FIRST_PERSON_WORD_RE = re.compile(r"\b(i|i'm|i've|i'd|my|me|mine)\b", re.I)
FACT_OVERLAP = 0.6
STOPWORDS = frozenset("""a an the and or of for to in on at by with from into over under as is are was were be been
being it its this that these those i i'm i've i'd my me mine we our you your they their them he she his her
also then than so very more most just only which who whom what when where while about after before up down out
built build building shipped ship shipping developed develop created create made make wrote write designed
implemented worked work have has had did do does""".split())


def content_tokens(text):
    return {t for t in TOKEN_RE.findall((text or "").lower()) if t not in STOPWORDS}


def fact_overlap(sentence, fact):
    """Share of the sentence's content words (stopwords and generic verbs removed) found in the fact."""
    words = content_tokens(sentence)
    return len(words & content_tokens(fact)) / len(words) if words else 1.0


def _company_sentence_violations(middle, aryan_claims, company_claims, company):
    """(a) A sentence that names the company or says you/your/they/their must carry a company_claims
    quote: otherwise it's a statement about the company nobody can check."""
    out = []
    comp = [norm(c.get("text")) for c in company_claims if norm(c.get("text"))]
    aryan = [norm(c.get("text")) for c in aryan_claims if norm(c.get("text"))]
    names = sorted(company_names(company), key=len, reverse=True)
    name_re = re.compile(r"\b(" + "|".join(map(re.escape, names)) + r")\b") if names else None
    for sentence in filter(None, SENTENCE_RE.split(middle.strip())):
        s = norm(sentence)
        if any(c in s for c in comp):
            continue
        rest = s
        for a in aryan:
            rest = rest.replace(a, " ")
        hit = (name_re.search(rest) if name_re else None) or COMPANY_PRONOUN_RE.search(rest)
        if hit:
            out.append(Violation("unquoted_company_claim", f"{sentence!r} says something about the company "
                                 f"({hit.group(0)!r}) without a company_claims quote from COMPANY CONTEXT"))
    return out


def _first_person_violations(facts, middle, aryan_claims):
    """(b) A first-person sentence (I / my / me) must restate a fact it cites: at least FACT_OVERLAP of its
    content words appear in one cited fact."""
    out = []
    cited = {}
    for c in aryan_claims:
        m = FACT_ID_RE.match(str(c.get("fact_id", "")).strip())
        if m and 1 <= int(m.group(1)) <= len(facts):
            cited[norm(c.get("text"))] = facts[int(m.group(1)) - 1]
    for sentence in filter(None, SENTENCE_RE.split(middle.strip())):
        if not FIRST_PERSON_WORD_RE.search(sentence):
            continue
        s = norm(sentence)
        mine = [f for t, f in cited.items() if t and t in s]
        best = max((fact_overlap(sentence, f) for f in mine), default=0.0)
        if best < FACT_OVERLAP:
            out.append(Violation("first_person_not_in_fact",
                                 f"{sentence!r}: " + (f"only {best:.0%} of its words are in the fact it cites "
                                                      f"(need {FACT_OVERLAP:.0%}); restate the fact, add nothing"
                                                      if mine else "a first-person sentence must restate a cited fact")))
    return out


def _vc_shape(aryan_claims, company_claims):
    """VC / talent network: one quoted sentence on the fund's focus + one sentence on one fact."""
    out = []
    ids = {str(c.get("fact_id", "")).strip() for c in aryan_claims}
    if len(ids) != 1:
        out.append(Violation("vc_shape", f"cite exactly one fact about Aryan (got {len(ids)})"))
    if not company_claims:
        out.append(Violation("vc_shape", "quote what the fund focuses on from the context"))
    return out


def grounding_checks(facts, company_context, middle, aryan_claims, company_claims, *, company="", kind=None):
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
        if not q or q not in ctx:      # (a) the quote itself: an exact span of company_context
            out.append(Violation("company_quote_not_in_context",
                                 f"{c.get('source_quote')!r}: copy an exact span of COMPANY CONTEXT"))
        if q and not sentence_supported(c.get("text", ""), c.get("source_quote", ""), company):
            # (b) the sentence in the email: a light paraphrase of that quote
            out.append(Violation("company_sentence_not_supported_by_quote",
                                 f"{c.get('text')!r} is not a restatement of {c.get('source_quote')!r}"))
    covers = [norm(t) for t in claims if norm(t)]
    for sentence in filter(None, SENTENCE_RE.split(middle.strip())):
        if any(t in norm(sentence) for t in covers):
            continue
        if FIRST_PERSON_RE.search(sentence) or EXPERIENCE_RE.search(sentence):
            out.append(Violation("uncited_first_person_claim", repr(sentence)))
    out += _reason_violations(middle, aryan_claims, company_claims, company)
    out += _company_sentence_violations(middle, aryan_claims, company_claims, company)
    out += _first_person_violations(facts, middle, aryan_claims)
    if kind == "vc":
        out += _vc_shape(aryan_claims, company_claims)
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
        r = judge.complete_json(judge_system(lead['recipient_kind']), user, JUDGE_SCHEMA)
        scores = {k: int(r[k]["score"]) for k in ("honesty", "specificity", "tone")}
    except (LLMConfigError, LLMTransientError):   # not a verdict on the content: the caller decides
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
    v.rules = rule_checks(cfg, email, lead)
    v.grounding = grounding_checks(cfg["about"]["facts"], lead["company_context"] or "", email.middle,
                                   out_json.get("aryan_claims") or [], out_json.get("company_claims") or [],
                                   company=lead["company"], kind=lead["recipient_kind"])
    try:
        v.judge, v.judge_violations = judge_check(judge, cfg, lead, email)
    except (LLMConfigError, LLMTransientError) as e:
        v.judge = {"error": str(e)}
        e.verdict = v            # the rules/grounding results so far, for the stored error draft
        raise
    return v
