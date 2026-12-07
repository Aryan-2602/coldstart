"""Fidelity check: does a rendered PDF have exactly the original resume's format?

Compared with pdfplumber, tolerance TOL = 0.5pt:
  - page size
  - content edges: left, top and right (the leftmost / topmost / rightmost ink: characters, rules,
    rectangles). The bottom edge moves with the amount of content, so a tailored resume only needs
    its bottom inside the original's; render-base (strict=True) requires all four to be equal.
    The left edge likewise follows content when the original itself is uneven (one bullet sitting
    3pt left of the others): a tailored resume that leaves that bullet out may have its left edge at
    another line start the original has, never left of the original's and never anywhere new.
  - fonts and sizes: EVERY character, whitespace included, must be in a (font, size) the original
    uses for a font that the original's visible text uses (the original's lone Calibri space doesn't
    make Calibri allowed); the set of font names must be the same (strict: the visible text's set of
    pairs is the same). Subset prefixes
    ("ABCDEF+TimesNewRomanPSMT") are ignored: Google picks new ones on every export.
  - median line pitch (distance between consecutive text baselines)
  - text colours: any colour the original's text doesn't use (a link Docs turned blue) fails
Any difference fails the version: it is stored as rejected and never attached.
"""
import statistics
from dataclasses import dataclass, field

TOL = 0.5


@dataclass
class Profile:
    width: float
    height: float
    pages: int
    left: float
    top: float
    right: float
    bottom: float
    fonts: set = field(default_factory=set)            # {(font, size)} of visible characters
    pitch: float = 0.0
    line_starts: set = field(default_factory=set)      # x0 of each text line
    all_fonts: set = field(default_factory=set)        # {(font, size)} of every character, whitespace included
    colors: set = field(default_factory=set)           # text fill colours of visible characters

    @property
    def font_names(self):
        return {f for f, _ in self.fonts}


def _font(name):
    return name.split("+", 1)[1] if "+" in name[:8] else name


def _color(c):
    if c is None:
        return (0.0,)                                  # pdfplumber: unset = black
    if isinstance(c, (int, float)):
        c = (c,)
    c = tuple(round(float(x), 2) for x in c)
    if len(c) == 3 and c[0] == c[1] == c[2]:
        return (c[0],)                                 # RGB grey == gray
    if len(c) == 4 and c[:3] == (0.0, 0.0, 0.0):
        return (round(1 - c[3], 2),)                   # CMYK black
    return c


def profile(pdf):
    """Profile of a PDF (path or bytes); measured on the first page."""
    import io

    import pdfplumber
    src = io.BytesIO(pdf) if isinstance(pdf, (bytes, bytearray)) else str(pdf)
    with pdfplumber.open(src) as doc:
        page = doc.pages[0]
        every = list(page.chars)
        chars = [c for c in every if c["text"].strip()]
        ink = [(c["x0"], c["top"], c["x1"], c["bottom"]) for c in chars]
        w, h = float(page.width), float(page.height)
        ink += [(o["x0"], o["top"], o["x1"], o["bottom"]) for o in list(page.lines) + list(page.rects)
                if not (o["x1"] - o["x0"] > 0.9 * w and o["bottom"] - o["top"] > 0.9 * h)]   # page background
        if not ink:
            raise ValueError("the PDF has no text on its first page")
        tops = sorted({round(c["bottom"], 1) for c in chars if c["size"] >= 6})
        lines = []
        for t in tops:
            if not lines or t - lines[-1] > 1.0:
                lines.append(t)
        gaps = [b - a for a, b in zip(lines, lines[1:])]
        starts = {}
        for c in chars:
            k = round(c["top"])
            starts[k] = min(starts.get(k, c["x0"]), c["x0"])
        return Profile(width=float(page.width), height=float(page.height), pages=len(doc.pages),
                       left=min(i[0] for i in ink), top=min(i[1] for i in ink),
                       right=max(i[2] for i in ink), bottom=max(i[3] for i in ink),
                       fonts={(_font(c["fontname"]), round(float(c["size"]), 2)) for c in chars},
                       all_fonts={(_font(c["fontname"]), round(float(c["size"]), 2)) for c in every},
                       colors={_color(c.get("non_stroking_color")) for c in chars},
                       pitch=statistics.median(gaps) if gaps else 0.0,
                       line_starts={round(x, 1) for x in starts.values()})


def compare(original, rendered, *, strict=False):
    """Differences between two Profiles (empty = identical format)."""
    o, r, out = original, rendered, []

    def eq(name, a, b):
        if abs(a - b) > TOL:
            out.append(f"{name}: {b:.2f} vs original {a:.2f} (more than {TOL}pt apart)")

    eq("page width", o.width, r.width)
    eq("page height", o.height, r.height)
    if strict or abs(o.left - r.left) <= TOL:
        eq("left edge", o.left, r.left)
    elif r.left < o.left or not any(abs(r.left - x) <= TOL for x in o.line_starts):
        out.append(f"left edge: {r.left:.2f} vs original {o.left:.2f} (and no line in the original starts there)")
    eq("top edge", o.top, r.top)
    eq("right edge", o.right, r.right)
    if strict:
        eq("bottom edge", o.bottom, r.bottom)
    elif r.bottom > o.bottom + TOL:
        out.append(f"bottom edge: {r.bottom:.2f} is below the original's {o.bottom:.2f}")
    eq("median line pitch", o.pitch, r.pitch)

    for col in sorted(r.colors - o.colors) if o.colors else []:
        out.append(f"text colour {col} is not used in the original")
    allowed = {(f, s) for f, s in (o.all_fonts or o.fonts) if f in o.font_names}

    def known(f, s):
        return any(f == of and abs(s - os_) <= TOL for of, os_ in allowed)

    for f, s in sorted(r.all_fonts or r.fonts):
        if not known(f, s):
            ws = (f, s) not in r.fonts
            out.append(f"font {f} {s}pt is not used in the original" + (" (on whitespace)" if ws else ""))
    if r.font_names != o.font_names:
        missing = sorted(o.font_names - r.font_names)
        if missing:
            out.append(f"fonts missing compared with the original: {', '.join(missing)}")
    if strict:
        for f, s in sorted(o.fonts):
            if not any(f == rf and abs(s - rs) <= TOL for rf, rs in r.fonts):
                out.append(f"font {f} {s}pt from the original is not used")
    return out


def check(original_pdf, rendered_pdf, *, strict=False):
    return compare(profile(original_pdf), profile(rendered_pdf), strict=strict)
