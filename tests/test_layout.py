"""Layout model: font-metric line wrapping, calibrated against the real base export.

The calibration test uses Aryan's own template (resume/out/template.json, saved by `resume render-base`)
and base export; both are git-ignored, so it skips where they don't exist."""
import json
from pathlib import Path

import pytest

pytest.importorskip("fontTools")
pytest.importorskip("pdfplumber")

from coldstart.resume import layout as L

ROOT = Path(__file__).resolve().parents[1]
TEMPLATE_JSON = ROOT / "resume" / "out" / "template.json"


def fonts_or_skip():
    try:
        L._font(False, False)
    except L.LayoutError as e:
        pytest.skip(str(e))


def base_pdf():
    pdfs = sorted((ROOT / "resume" / "out").glob("base-check_*.pdf"))
    return pdfs[-1] if pdfs else None


def test_wrap_breaks_at_spaces_and_measures_bold_wider():
    fonts_or_skip()
    regular = L.text_width("retrieval pipeline")
    assert L.text_width("retrieval pipeline", bold=True) > regular
    spans = [L.Span("alpha beta gamma delta")]
    one = L.wrap(spans, 1000)
    assert len(one) == 1
    narrow = max(L.text_width("alpha beta"), L.text_width("gamma delta")) + 1
    assert len(L.wrap(spans, narrow)) == 2                  # "alpha beta" / "gamma delta"
    assert abs(L.wrap(spans, narrow)[0] - L.text_width("alpha beta")) < 1e-6   # trailing space not counted


@pytest.mark.skipif(not TEMPLATE_JSON.exists() or base_pdf() is None,
                    reason="needs resume/out/template.json and a base-check export (private, git-ignored)")
def test_predicted_line_counts_equal_the_base_export_for_every_paragraph():
    fonts_or_skip()
    from coldstart.resume.gdocs import paragraphs
    doc = json.loads(TEMPLATE_JSON.read_text())
    geo = L.calibrate(doc, base_pdf())
    counts, bottom = L.predict(doc, geo)
    mismatches = [(p.body[:50], geo.actual_lines[p.start], counts[p.start]) for p in paragraphs(doc)
                  if p.start in geo.actual_lines and counts[p.start] != geo.actual_lines[p.start]]
    assert mismatches == []
    assert sum(geo.actual_lines.values()) == 59
    assert abs(bottom - geo.bottom) <= L.CAPACITY_SLACK
