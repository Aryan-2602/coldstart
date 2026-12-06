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
