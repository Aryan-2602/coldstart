"""Text matching shared by extraction, suggestions and the ATS check: normalization and a fuzzy
"does this passage appear in that text" test that tolerates PDF line breaks and lost spaces."""
import re
import unicodedata
from difflib import SequenceMatcher

BULLET_CHARS_RE = re.compile(r"[●•▪◦·■□➢►✓]")
TOKEN_RE = re.compile(r"[a-z0-9]+")


def norm(s):
    s = unicodedata.normalize("NFKC", s or "").lower()
    s = BULLET_CHARS_RE.sub(" ", s)
    return " ".join(s.split())


def alnum(s):
    """Only letters and digits: "Los Angeles,California" == "Los Angeles, California"."""
    return "".join(TOKEN_RE.findall(norm(s)))


def tokens(s):
    return TOKEN_RE.findall(norm(s))


def contains(hay, needle):
    """Exact containment, ignoring case, spacing and punctuation."""
    n = alnum(needle)
    return bool(n) and n in alnum(hay)


def similarity(needle, hay):
    """Best SequenceMatcher ratio of the needle against any window of the haystack (word tokens,
    punctuation dropped). 1.0 when it appears verbatim."""
    if contains(hay, needle):
        return 1.0
    nt, ht = tokens(needle), tokens(hay)
    if not nt or not ht:
        return 0.0
    n, nset, k, best = " ".join(nt), set(nt), len(nt), 0.0
    for size in range(max(1, k - 3), k + 4):
        for i in range(0, max(1, len(ht) - size + 1)):
            win = ht[i:i + size]
            if len(nset & set(win)) < 0.6 * len(nset):
                continue
            best = max(best, SequenceMatcher(None, n, " ".join(win), autojunk=False).ratio())
    return best


def fuzzy_in(needle, hay, threshold=0.9):
    return similarity(needle, hay) >= threshold


def has_term(text, term):
    """Whole-word, case-insensitive phrase match (works for "C++", "Node.js", "Vertex AI")."""
    return re.search(r"(?<![A-Za-z0-9])" + re.escape(term.lower()) + r"(?![A-Za-z0-9+#])",
                     (text or "").lower()) is not None


def verbatim(text, term):
    """`term` appears in `text` exactly (same case), as whole words."""
    return bool(term) and re.search(r"(?<![A-Za-z0-9])" + re.escape(term) + r"(?![A-Za-z0-9])",
                                    text or "") is not None
