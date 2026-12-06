"""Generic, deterministic mail linter.

lint(text, cfg) -> list of Violations, where cfg is the merged outreach config (or any dict
with the same `style` / `followup` keys). Rules:
  - word count (whitespace-separated, greeting through sign-off) within [min_words, max_words]
  - no banned characters (e.g. em dash, "!")
  - no banned phrases (case-insensitive)
  - at most max_numbers digit groups ("15-minute" is one, "Jan 10" is one)
"""
import re
from dataclasses import dataclass

DIGITS_RE = re.compile(r"\d+(?:[.,:]\d+)*")


@dataclass(frozen=True)
class Violation:
    rule: str
    detail: str

    def __str__(self):
        return f"{self.rule}: {self.detail}"


def word_count(text):
    return len(text.split())


def lint(text, cfg, *, min_words=None, max_words=None, number_exempt=()):
    """min_words/max_words default to cfg["followup"]. Substrings in number_exempt (fixed lines
    written by code, e.g. "15-minute" in the ask) are removed before digit groups are counted;
    every other rule still applies to them."""
    style, fu = cfg.get("style", {}), cfg.get("followup", {})
    out = []
    n = word_count(text)
    lo = fu.get("min_words") if min_words is None else min_words
    hi = fu.get("max_words") if max_words is None else max_words
    if lo is not None and n < lo:
        out.append(Violation("too_short", f"{n} words < {lo}"))
    if hi is not None and n > hi:
        out.append(Violation("too_long", f"{n} words > {hi}"))
    for ch in style.get("banned_chars", []):
        if ch in text:
            out.append(Violation("banned_char", repr(ch)))
    low = text.lower()
    for phrase in style.get("banned_phrases", []):
        if phrase.lower() in low:
            out.append(Violation("banned_phrase", phrase))
    counted = text
    for fixed in number_exempt:
        counted = counted.replace(fixed, " ")
    nums = DIGITS_RE.findall(counted)
    cap = style.get("max_numbers")
    if cap is not None and len(nums) > cap:
        out.append(Violation("too_many_numbers", f"{len(nums)} > {cap}: {', '.join(nums)}"))
    return out


# ---- subjects -------------------------------------------------------------

# Words that name a role or the work; a subject without the company name must use one of these
# that also appears in the recipient's title or the company context.
ROLE_TERMS = {"engineer", "engineers", "engineering", "scientist", "scientists", "researcher", "research",
              "ml", "ai", "data", "nlp", "llm", "llms", "inference", "evaluation", "evaluations", "evals",
              "agents", "agent", "infrastructure", "platform", "applied", "deployed", "recommendation"}
# Subjects that describe the sender or a vague "role" instead of this company: only acceptable
# when they also name the company.
GENERIC_SUBJECT_RE = re.compile(
    r"\b(student|seeking|exploring|looking for|opportunit\w*|roles?|positions?|jobs?|openings?)\b", re.I)
WORD_RE = re.compile(r"[a-z0-9]+", re.I)


def company_names(company):
    """'Snorkel AI' -> {'snorkel ai', 'snorkel'}: the full name or its first word (3+ letters)."""
    company = (company or "").strip().lower()
    first = company.split()[0] if company else ""
    return {n for n in (company, first) if len(n) >= 3}


def lint_subject(subject, cfg, *, company, title="", context=""):
    """Subject rules: <= subject_max_words words; banned characters and phrases; names the company,
    or else uses a role word found in the title/context and isn't generic ("AI engineering role",
    "MS Data Science student ..." without the company name)."""
    style = cfg.get("style", {})
    out = []
    s = (subject or "").strip()
    if not s:
        return [Violation("empty_subject", "subject is empty")]
    n = word_count(s)
    cap = style.get("subject_max_words", 9)
    if n > cap:
        out.append(Violation("subject_too_long", f"{n} words > {cap}"))
    for ch in style.get("banned_chars", []):
        if ch in s:
            out.append(Violation("banned_char_in_subject", repr(ch)))
    for phrase in style.get("banned_phrases", []):
        if phrase.lower() in s.lower():
            out.append(Violation("banned_phrase_in_subject", phrase))
    low = s.lower()
    if any(re.search(rf"\b{re.escape(name)}\b", low) for name in company_names(company)):
        return out
    m = GENERIC_SUBJECT_RE.search(s)
    if m:
        out.append(Violation("generic_subject", f"{m.group(0)!r} without the company name ({company})"))
        return out
    available = ROLE_TERMS & {w.lower() for w in WORD_RE.findall(f"{title} {context}")}
    if not available & {w.lower() for w in WORD_RE.findall(s)}:
        out.append(Violation("subject_not_specific",
                             f"names neither {company} nor a role word from the title or context"))
    return out
