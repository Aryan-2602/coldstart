"""Recover the original resume's bold runs and links into bank bullets as **bold** / [text](url).

The PDF's characters carry their font (a "Bold" font name means bold) and its link annotations carry
rectangles + urls. Each bank bullet's plain text is located in the page's character stream (letters
and digits only, so spacing and punctuation differences don't matter), its characters take the bold
flag and link url of the PDF characters they align to, and contiguous runs become markup.

`merge` rewrites only the bullets whose plain text is unchanged; every other field of bank.yaml
(approved_titles, skill levels, reviewed, your edits to bullet text) is kept as it is.
"""
import unicodedata

from . import bank as B


def _char_stream(pdf_path):
    """[(char, bold, url)] in reading order for every page."""
    import pdfplumber
    out = []
    with pdfplumber.open(str(pdf_path)) as pdf:
        for page in pdf.pages:
            links = [(h["x0"], h["top"], h["x1"], h["bottom"], h.get("uri"))
                     for h in page.hyperlinks if h.get("uri") and not h["uri"].startswith("mailto:")]
            chars = sorted(page.chars, key=lambda c: (round(c["top"]), c["x0"]))
            for c in chars:
                cx, cy = (c["x0"] + c["x1"]) / 2, (c["top"] + c["bottom"]) / 2
                url = next((u for x0, t, x1, b, u in links if x0 - 0.5 <= cx <= x1 + 0.5 and t - 0.5 <= cy <= b + 0.5),
                           None)
                out.append((c["text"], "bold" in c["fontname"].lower(), url))
    return out


def _key(ch):
    ch = unicodedata.normalize("NFKC", ch).lower()
    return ch if len(ch) == 1 and ch.isalnum() else "".join(c for c in ch if c.isalnum())


def _flags_for(text, stream_keys, stream):
    """Per-character (bold, url) for `text`, or None if it isn't in the stream."""
    keys = [(_key(c), i) for i, c in enumerate(text)]
    needle = "".join(k for k, _ in keys if k)
    if not needle:
        return None
    hay = "".join(k for k, _ in stream_keys)
    at = hay.find(needle)
    if at < 0:
        return None
    flags = [None] * len(text)
    j = at
    for k, i in keys:
        if k:
            _, si = stream_keys[j]
            flags[i] = (stream[si][1], stream[si][2])
            j += 1
    # spaces/punctuation take a flag only when both neighbours share it
    for i in range(len(text)):
        if flags[i] is None:
            prev = next((flags[x] for x in range(i - 1, -1, -1) if flags[x] is not None), None)
            nxt = next((flags[x] for x in range(i + 1, len(text)) if flags[x] is not None and _key(text[x])), None)
            flags[i] = prev if prev == nxt and prev is not None else (False, None)
    return flags


def _emit(text, flags):
    """Contiguous (bold, url) runs -> markup. Whitespace at a bold run's edges stays outside the **."""
    out, i = [], 0
    while i < len(text):
        j = i
        while j < len(text) and flags[j] == flags[i]:
            j += 1
        seg, (bold, url) = text[i:j], flags[i]
        lead = seg[:len(seg) - len(seg.lstrip())]
        trail = seg[len(seg.rstrip()):]
        core = seg.strip()
        if core and url:
            core = f"[{core}]({url})"
        if core and bold:
            core = f"**{core}**"
        out.append(lead + core + trail if core else seg)
        i = j
    return "".join(out)


def recover(text, stream):
    """The bullet with markup, or None if it can't be located in the PDF."""
    # one entry per letter/digit: a ligature glyph ("fl") expands to its letters
    keys = [(k, i) for i, (c, _, _) in enumerate(stream)
            for k in unicodedata.normalize("NFKC", c).lower() if k.isalnum()]
    flags = _flags_for(text, keys, stream)
    if flags is None:
        return None
    return _emit(text, flags)


def merge(bank, pdf_path):
    """Add markup to every bullet/achievement whose plain text is found in the PDF. Returns
    (bank, changed ids, not found ids). Bullets you've edited (not in the PDF) are left alone."""
    stream = _char_stream(pdf_path)
    changed, missing = [], []
    items = [b for _, b in B.bullet_index(bank).values()] + list(bank.get("achievements") or [])
    for b in items:
        base = B.plain(b["text"])
        new = recover(base, stream)
        if new is None:
            missing.append(b["id"])
            continue
        if B.plain(new) != base:          # never change the words, only add markup
            missing.append(b["id"])
            continue
        if new != b["text"]:
            b["text"] = new
            changed.append(b["id"])
        if "numbers" in b:
            b["numbers"] = B.numbers(b["text"])
    return bank, changed, missing
