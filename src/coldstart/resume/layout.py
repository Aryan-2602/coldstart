"""Line-accurate layout model of the resume Google Doc.

Horizontal: each line's width is measured with the real font metrics (fontTools on the Times New Roman
TTFs, or the metric-identical Tinos / Liberation Serif), bold and italic runs included, and words are
wrapped greedily at spaces like Docs does. A paragraph's text box (left x of its text, right edge) is
taken from the template paragraph it is (or was cloned from), measured once in the base export.

Vertical: a line is 1.15 x its largest font size tall (Docs single spacing for Times New Roman: 10pt
-> 11.5pt, the 5pt spacer paragraphs -> 5.75pt). The page's text starts at the original's first
line and must end by the original's last bottom (755.2pt) + 3pt.

`calibrate(doc, pdf)` measures the template + base export; `predict(doc, geometry)` returns the line
count of every paragraph and the predicted bottom. The calibration test asserts the prediction equals
the base export's actual line count for every paragraph (59 lines).
"""
import functools
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from .textmatch import alnum

PITCH = 1.15                  # line height / font size (Times New Roman, single spacing)
CAPACITY_SLACK = 3.0
FILL = 0.97                   # the page must be at least this full (bottom >= top + FILL x height)
DEFAULT_SIZE = 12.0           # NORMAL_TEXT's size when a run doesn't set one

FONT_DIRS = [os.environ.get("COLDSTART_FONT_DIR", ""), "/System/Library/Fonts/Supplemental",
             "/Library/Fonts", str(Path.home() / "Library/Fonts"), "/usr/share/fonts/truetype/msttcorefonts",
             "/usr/share/fonts/truetype/liberation", "/usr/share/fonts/truetype/croscore",
             "/usr/share/fonts/truetype/liberation2", "C:/Windows/Fonts"]
FONT_FILES = {   # (bold, italic) -> candidate file names, metric-identical families
    (False, False): ["Times New Roman.ttf", "times.ttf", "Tinos-Regular.ttf", "LiberationSerif-Regular.ttf"],
    (True, False): ["Times New Roman Bold.ttf", "timesbd.ttf", "Tinos-Bold.ttf", "LiberationSerif-Bold.ttf"],
    (False, True): ["Times New Roman Italic.ttf", "timesi.ttf", "Tinos-Italic.ttf", "LiberationSerif-Italic.ttf"],
    (True, True): ["Times New Roman Bold Italic.ttf", "timesbi.ttf", "Tinos-BoldItalic.ttf",
                   "LiberationSerif-BoldItalic.ttf"],
}


class LayoutError(Exception):
    pass


@functools.lru_cache(maxsize=None)
def _font(bold, italic):
    try:
        from fontTools.ttLib import TTFont
    except ImportError:
        raise LayoutError('fontTools is not installed: pip install -e ".[resume]"')
    for d in FONT_DIRS:
        for name in FONT_FILES[(bold, italic)]:
            p = Path(d) / name if d else None
            if p and p.exists():
                f = TTFont(str(p), lazy=True)
                cmap = f.getBestCmap()
                hmtx = f["hmtx"].metrics
                upm = f["head"].unitsPerEm
                return cmap, hmtx, upm
    raise LayoutError("no Times New Roman / Tinos / Liberation Serif TTF found; set COLDSTART_FONT_DIR")


@functools.lru_cache(maxsize=None)
def char_width(ch, bold, italic, size):
    cmap, hmtx, upm = _font(bool(bold), bool(italic))
    g = cmap.get(ord(ch))
    if g is None:
        g = cmap.get(ord("?"))
    return hmtx[g][0] * size / upm


def text_width(text, bold=False, italic=False, size=10.0):
    return sum(char_width(c, bold, italic, size) for c in text)


@dataclass
class Span:
    text: str
    bold: bool = False
    italic: bool = False
    size: float = 10.0


def spans_of(runs):
    """Docs runs (gdocs.Run) -> Spans; newlines dropped."""
    out = []
    for r in runs:
        t = r.text.replace("\n", "")
        if not t:
            continue
        st = r.style or {}
        size = float((st.get("fontSize") or {}).get("magnitude") or DEFAULT_SIZE)
        out.append(Span(t, bool(st.get("bold")), bool(st.get("italic")), size))
    return out


def spans_of_markup(markup, size=10.0, base_bold=False):
    """Bank markup (**bold**, [text](url)) -> Spans."""
    from . import bank as B
    plain, bold, _ = B.parse_markup(markup)
    flags = [base_bold] * len(plain)
    for s, e in bold:
        for i in range(s, e):
            flags[i] = True
    out = []
    for i, c in enumerate(plain):
        if out and out[-1].bold == flags[i]:
            out[-1].text += c
        else:
            out.append(Span(c, flags[i], False, size))
    return out


WORD_RE = re.compile(r"[^ ]+ *|[ ]+")


def _pieces(spans):
    """[(word incl. trailing spaces, [(chars, span)])]: break opportunities after spaces."""
    flat = [(c, s) for s in spans for c in s.text]
    text = "".join(c for c, _ in flat)
    out, i = [], 0
    for m in WORD_RE.finditer(text):
        out.append(flat[i:i + len(m.group(0))])
        i += len(m.group(0))
    return out


def _w(chars):
    return sum(char_width(c, s.bold, s.italic, s.size) for c, s in chars)


def wrap(spans, width):
    """Greedy Docs-style wrap at spaces. Returns [line widths] (trailing spaces excluded)."""
    widths, cur = [], []
    for piece in _pieces(spans):
        trial = cur + piece
        if cur and _w(cur_strip(trial)) > width + 1e-6:
            widths.append(_w(cur_strip(cur)))
            cur = piece
        else:
            cur = trial
    widths.append(_w(cur_strip(cur)))
    return widths


def cur_strip(chars):
    k = len(chars)
    while k and chars[k - 1][0] == " ":
        k -= 1
    return chars[:k]


def line_count(spans, width):
    return len(wrap(spans, width)) if any(s.text.strip() for s in spans) else 1


def line_height(spans, newline_size=None):
    sizes = [s.size for s in spans if s.text] + ([newline_size] if newline_size else [])
    return PITCH * max(sizes or [DEFAULT_SIZE])


# ---- calibration against the base export -------------------------------------------------------

@dataclass
class ParaGeom:
    left: float               # x where the paragraph's text starts (after any bullet glyph)
    right: float              # the text box's right edge
    lines: int                # lines in the base export


@dataclass
class Geometry:
    paras: dict               # template paragraph start index -> ParaGeom
    top: float                # top of the first line
    bottom: float             # bottom of the last line (the capacity)
    page_height: float = 792.0
    actual_lines: dict = field(default_factory=dict)

    @property
    def capacity(self):
        return self.bottom + CAPACITY_SLACK

    @property
    def min_bottom(self):
        return self.top + FILL * (self.bottom - self.top)


def pdf_lines(pdf):
    """[(top, bottom, x0, x1, text, first_char_font)] of every text line, in reading order."""
    import io

    import pdfplumber
    src = io.BytesIO(pdf) if isinstance(pdf, (bytes, bytearray)) else str(pdf)
    with pdfplumber.open(src) as doc:
        out = []
        for page in doc.pages:
            for l in page.extract_text_lines(return_chars=True):
                ch = [c for c in l["chars"] if c["text"].strip()]
                out.append((l["top"], l["bottom"], l["x0"], l["x1"], l["text"], ch))
        return out


def align(paras, lines):
    """Map PDF lines to doc paragraphs by their letters/digits. Returns {para index: [line indexes]}."""
    out, j = {}, 0
    for i, p in enumerate(paras):
        want = alnum(p.body)
        if not want:
            continue
        got, idx = "", []
        while j < len(lines) and len(got) < len(want):
            nxt = got + alnum(lines[j][4])
            if not want.startswith(nxt):
                break
            got, idx, j = nxt, idx + [j], j + 1
        if got != want:
            raise LayoutError(f"can't align the PDF with paragraph {p.body[:60]!r}")
        out[i] = idx
    return out


def _text_left(line, para):
    """x where the paragraph's text starts on this line (skips a bullet glyph and the tab after it)."""
    chars = line[5]
    if para.bullet and chars and not alnum(chars[0]["text"]):
        chars = chars[1:]
    return chars[0]["x0"] if chars else line[2]


def calibrate(doc, pdf):
    from .gdocs import paragraphs
    paras = paragraphs(doc)
    lines = pdf_lines(pdf)
    m = align(paras, lines)
    page_right = 576.0
    geo = {}
    for i, p in enumerate(paras):
        if i not in m:
            continue
        ls = [lines[k] for k in m[i]]
        lefts = [_text_left(l, p) for l in ls]
        left = min(lefts[1:]) if len(lefts) > 1 else lefts[0]
        geo[p.start] = ParaGeom(left=round(left, 2), right=page_right, lines=len(ls))
    return Geometry(geo, top=min(l[0] for l in lines), bottom=max(l[1] for l in lines),
                    actual_lines={p.start: len(m[i]) for i, p in enumerate(paras) if i in m})


def para_lines(para, g):
    """Predicted line count of a doc paragraph using its geometry."""
    spans = spans_of(para.runs)
    if "\t" in para.body:                       # tab-stop header lines never wrap on this resume
        return 1
    if not alnum(para.body):
        return 1
    return line_count(spans, g.right - g.left)


def predict(doc, geometry, source_of=None):
    """{paragraph start: lines}, predicted bottom. source_of maps a paragraph start to the template
    paragraph start whose geometry it uses (clones); default: its own start."""
    from .gdocs import paragraphs
    paras = paragraphs(doc)
    counts, y = {}, geometry.top
    for p in paras:
        src = (source_of or {}).get(p.start, p.start)
        g = geometry.paras.get(src)
        spans = spans_of(p.runs)
        nl = next((float((r.style.get("fontSize") or {}).get("magnitude") or DEFAULT_SIZE)
                   for r in p.runs if "\n" in r.text), None)
        if g is None:                           # empty spacer paragraph
            counts[p.start] = 1 if not alnum(p.body) else None
            y += line_height(spans, nl if not alnum(p.body) else None)
            continue
        n = para_lines(p, g)
        counts[p.start] = n
        y += n * line_height(spans)
    return counts, y
