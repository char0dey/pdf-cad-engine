# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Quazar Digital OÜ
"""Engine 1.9: a PDF page over the memory limit only because of dot dust — zero-length strokes and
strokes shorter than the line width or 0.25 mm, the way a Windows printer driver draws dot hatches
(PROD 2026-12-03) — loses the dust instead of being refused (`cad_engine.complexity.assess_pdf`).

Unit tests use a small ``max_bytes`` so a few thousand dots put a page over the limit; the CLI tests
use the real limit (a million dots)."""

from __future__ import annotations

import time
from collections import Counter

import ezdxf
import pytest

from cad_engine import complexity
from cad_engine.complexity import (
    MAX_PAGE_BYTES,
    PATH_BYTES,
    SEGMENT_BYTES,
    assess_pdf,
    check_pdf_complexity,
    page_cost,
)
from cad_engine.errors import BudgetExceeded, InputError

import make_sample
from conftest import run_engine

UNIT = PATH_BYTES + SEGMENT_BYTES  # one single-segment path
MM = 72 / 25.4  # points per millimetre
SMALL = 500 * UNIT  # a limit a few thousand dots go over


def _open(path):
    import pymupdf

    return pymupdf.open(path)


def _content(doc) -> bytes:
    return b"".join(doc.xref_stream(x) for x in doc[0].get_contents())


def _strokes(dxf_path) -> list[float]:
    """The length of every polyline (pdf2dxf writes a stroked segment as an LWPOLYLINE)."""
    import math

    msp = ezdxf.readfile(dxf_path).modelspace()
    assert {e.dxftype() for e in msp} == {"LWPOLYLINE"}
    return [math.dist(*(p[:2] for p in e.get_points())) for e in msp]


def _xs(doc) -> list[float]:
    """The x of the first point of every straight segment the page draws (x is not flipped)."""
    return [round(item[1].x, 1) for d in doc[0].get_drawings() for item in d["items"] if item[0] == "l"]


@pytest.fixture(scope="session")
def million_dots_pdf(gen):
    # over the real limit: 1 030 000 paths ≈ 1.6 GB of get_drawings(); 30 000 without the dots
    return make_sample.build_dot_dust_pdf(gen / "million_dots.pdf", dots=1_000_000, lines=30_000)


@pytest.fixture(scope="session")
def dense_pdf(gen):
    # 1.5 million real lines (3.6 pt, width 0.1 pt): over the limit with no dust at all
    return make_sample.build_dense_lines_pdf(gen / "dense_lines_dust.pdf", 1_500_000)


# -- the synthetic page (task 1.1) ---------------------------------------------------------------
def test_million_dots_are_over_the_limit_fifty_thousand_are_not(million_dots_pdf, gen):
    small = make_sample.build_dot_dust_pdf(gen / "dots_50k.pdf", dots=50_000, lines=2_000)
    with _open(million_dots_pdf) as doc:
        assert page_cost(doc, doc[0]).bytes > MAX_PAGE_BYTES
    with _open(small) as doc:
        assert page_cost(doc, doc[0]).bytes < MAX_PAGE_BYTES


# -- the rule (D2) ----------------------------------------------------------------------------------
def test_zero_length_dots_and_short_strokes_are_dust(gen):
    path = make_sample.build_dot_dust_pdf(gen / "rule.pdf", dots=3_000, short=1_000, lines=200)
    with _open(path) as doc:
        result = assess_pdf(doc, max_bytes=SMALL)
        assert result.dust == [4_000] and result.dust_removed == 4_000
        assert result.costs == [complexity.PageCost(200, 200)]
        assert _content(doc).count(b" S\n") == 4_200  # counting cuts nothing


def test_line_width_follows_q_and_Q(gen):
    # strokes 1 mm long: under a 2 mm pen they are dots, under 0.5 mm they are lines
    stroke = 1 * MM

    def strokes(x0: int) -> bytes:
        return b"".join(b"%d %d m %.4f %d l S\n" % (x0, y, x0 + stroke, y) for y in range(100, 110))

    extra = (b"%.4f w\n" % (2 * MM) + strokes(100)
             + b"q %.4f w\n" % (0.5 * MM) + strokes(300) + b"Q\n"
             + strokes(500))  # after Q the 2 mm pen again
    path = make_sample.build_dot_dust_pdf(gen / "widths.pdf", dots=1_000, lines=10, extra=extra)
    with _open(path) as doc:
        result = assess_pdf(doc, max_bytes=SMALL, cut=True)
        assert result.dust == [1_000 + 20]
        xs = Counter(_xs(doc))
    assert xs[300.0] == 10 and xs[100.0] == 0 and xs[500.0] == 0


def test_page_scale_is_applied(gen):
    # Ghostscript draws in 1/300 in units under "0.229718 0 0 0.229718 0 0 cm"; pen 0.1 mm
    scale = 0.229718
    tenth, mm = 1.3, 1 * MM / scale  # 0.105 mm (longer than the pen) and 1 mm on the sheet
    extra = b"".join(b"1000 %d m %.4f %d l S\n" % (y, 1000 + tenth, y) for y in range(100, 120))
    extra += b"".join(b"3000 %d m %.4f %d l S\n" % (y, 3000 + mm, y) for y in range(100, 120))
    path = make_sample.build_dot_dust_pdf(gen / "scale.pdf", dots=1_000, lines=10, scale=scale,
                                          width=0.1 * MM, extra=extra)
    with _open(path) as doc:
        result = assess_pdf(doc, max_bytes=SMALL, cut=True)
        assert result.dust == [1_000 + 20]
        xs = Counter(_xs(doc))
    assert xs[round(1000 * scale, 1)] == 0
    assert xs[round(3000 * scale, 1)] == 20


KEPT = [
    b"100 100 m 100.1 100 l 100.2 100 l S",  # two segments
    b"200 100 m 200.1 100 l h S",  # closed
    b"300 100 m 300.1 100 l s",  # closed and stroked
    b"400 100 m 400.1 100 l 400.1 100.1 l f",  # a tiny fill
    b"1.5 w 500 100 m 501.5 100 l S 0.24 w",  # as long as the pen is wide
    b"600 100 m 700 100 l 700 100 m 700.1 100 l S",  # continues a long line
    b"800 100 10 10 re\n\n800 100 m 800 100 l S",  # continues a rectangle, two line breaks
    b"BT /F1 9 Tf (a 1 1 m 1 1 l S and Q) Tj ET",  # operators inside a string
]


def test_what_only_looks_like_dust_stays(gen):
    extra = b"\n".join(KEPT) + b"\n"
    path = make_sample.build_dot_dust_pdf(gen / "kept.pdf", dots=1_000, lines=10, extra=extra)
    with _open(path) as doc:
        result = assess_pdf(doc, max_bytes=SMALL, cut=True)
        assert result.dust == [1_000]
        content = _content(doc)
    for snippet in KEPT:
        assert snippet in content, snippet


def test_continuation_across_content_streams(gen):
    # the page's second stream starts with a dot that continues the path the first one left open
    import pymupdf

    path = make_sample.build_dot_dust_pdf(gen / "two_streams_src.pdf", dots=1_000, lines=10)
    with _open(path) as doc:
        page = doc[0]
        first = doc.xref_stream(page.get_contents()[0]) + b"900 100 m 950 100 l\n"
        doc.update_stream(page.get_contents()[0], first)
        second = doc.get_new_xref()
        doc.update_object(second, "<< >>")
        doc.update_stream(second, b"950 100 m 950 100 l S\n", new=True)
        doc.xref_set_key(page.xref, "Contents", f"[{page.get_contents()[0]} 0 R {second} 0 R]")
        doc.save(gen / "two_streams.pdf")
    with pymupdf.open(gen / "two_streams.pdf") as doc:
        result = assess_pdf(doc, max_bytes=SMALL)
    assert result.dust == [1_000]


def test_form_dust_counts_every_insertion(gen):
    path = make_sample.build_dot_dust_pdf(gen / "form_dust.pdf", dots=20_000, lines=50, form_calls=100)
    with _open(path) as doc:
        assert page_cost(doc, doc[0]).bytes > MAX_PAGE_BYTES
        result = assess_pdf(doc)
    assert result.dust_removed == 2_000_000
    assert result.costs == [complexity.PageCost(5_000, 5_000)]


@pytest.mark.parametrize(("width", "short_is_dust"), [(0.24, False), (0.5, True)])
def test_forms_use_their_own_width_and_no_sheet_rule(gen, width, short_is_dust):
    # in a form the 0.25 mm rule does not apply: 0.3 pt strokes go only under a wider pen of the form
    path = make_sample.build_dot_dust_pdf(gen / f"form_rule_{width}.pdf", dots=1_000, short=100,
                                          lines=10, width=width, form_calls=2)
    with _open(path) as doc:
        result = assess_pdf(doc, max_bytes=SMALL)
    assert result.dust == [2 * (1_000 + (100 if short_is_dust else 0))]


# -- limits, budget, refusal -------------------------------------------------------------------
def test_page_within_the_limit_is_not_scanned(gen, monkeypatch):
    def boom(*_a, **_k):
        raise AssertionError("scanned a page within the limit")

    monkeypatch.setattr(complexity._DustScan, "scan", boom)
    path = make_sample.build_dot_dust_pdf(gen / "dots_50k_unscanned.pdf", dots=50_000, lines=2_000)
    with _open(path) as doc:
        result = assess_pdf(doc, cut=True)
    assert result.dust_removed is None and result.dust == [0]
    assert result.costs == [complexity.PageCost(52_000, 52_000)]


def test_spent_budget_stops_the_scan(gen):
    class Countdown:
        calls = 0

        def check(self):
            self.calls += 1
            if self.calls > 1:  # the page check passes, the scanner's first check does not
                raise BudgetExceeded("time budget of 1 ms exceeded")

    path = make_sample.build_dot_dust_pdf(gen / "budget.pdf", dots=150_000, lines=10)
    budget = Countdown()
    with _open(path) as doc, pytest.raises(BudgetExceeded):
        assess_pdf(doc, budget=budget, max_bytes=SMALL)
    assert budget.calls == 2


def test_real_lines_are_refused_early(dense_pdf):
    with _open(dense_pdf) as doc:
        started = time.perf_counter()
        page_cost(doc, doc[0])
        count = time.perf_counter() - started
        started = time.perf_counter()
        with pytest.raises(InputError) as exc:
            check_pdf_complexity(doc)
        refusal = time.perf_counter() - started
        scan = complexity._DustScan(page=True)
        started = time.perf_counter()
        scan.scan(doc.xref_stream(doc[0].get_contents()[0]), cut=False)
        full = time.perf_counter() - started
    assert exc.value.code == "too_complex"
    assert str(exc.value).startswith(
        "page 1 is too complex to convert: about 1500000 paths and 1500000 segments")
    assert "without" not in str(exc.value)  # no dust found
    assert scan.dust == 0
    assert refusal - count < full / 2  # stopped after a part of the content, not a full pass


def test_refusal_text_reports_the_page_without_dust(gen):
    path = make_sample.build_dot_dust_pdf(gen / "not_enough.pdf", dots=1_000, lines=2_000)
    with _open(path) as doc, pytest.raises(InputError) as exc:
        assess_pdf(doc, max_bytes=SMALL)
    assert str(exc.value) == (
        "page 1 is too complex to convert: about 3000 paths and 3000 segments (limit ~0 MB of drawing data "
        "per page); without 1000 dots about 2000 paths and 2000 segments")


# -- the commands ------------------------------------------------------------------------------
def test_pdf2dxf_converts_the_page_without_its_dots(gen, tmp_path):
    path = make_sample.build_dot_dust_pdf(gen / "dots_and_lines.pdf", dots=1_000_000, lines=2_000)
    out = tmp_path / "dots.dxf"
    run = run_engine("pdf2dxf", "--in", path, "--out", out, "--budget-ms", 90_000)
    assert run.returncode == 0, run.stderr
    assert run.meta["dust_removed"] == 1_000_000
    assert "removed 1000000 dots" in run.stderr and "dust=1000000" in run.stderr
    lengths = _strokes(out)
    assert len(lengths) == 2_000 and min(lengths) > 10  # 36 pt lines, no dot among them


def test_pdf2dxf_form_dots_gone_from_every_insertion(gen, tmp_path):
    path = make_sample.build_dot_dust_pdf(gen / "form_dust_cli.pdf", dots=20_000, lines=50, form_calls=100)
    out = tmp_path / "form.dxf"
    run = run_engine("pdf2dxf", "--in", path, "--out", out, "--budget-ms", 90_000)
    assert run.returncode == 0, run.stderr
    assert run.meta["dust_removed"] == 2_000_000
    lengths = _strokes(out)
    assert len(lengths) == 5_000 and min(lengths) > 10


def test_pdf2dxf_page_within_the_limit_keeps_its_dots(gen, tmp_path):
    path = make_sample.build_dot_dust_pdf(gen / "dots_kept.pdf", dots=5_000, lines=200)
    out = tmp_path / "kept.dxf"
    run = run_engine("pdf2dxf", "--in", path, "--out", out)
    assert run.returncode == 0, run.stderr
    assert run.meta["dust_removed"] is None
    assert "dust=None" in run.stderr
    assert run.meta["entities"] > 200  # the dots are converted as before (1.8.0)


def test_cut_mode_drops_halftone_dots(gen, tmp_path, monkeypatch):
    from cad_engine.budget import Budget
    from cad_engine.cli import new_meta
    from cad_engine.pdf2dxf import Options, convert

    monkeypatch.setattr(complexity, "MAX_PAGE_BYTES", SMALL)
    path = make_sample.build_dusty_logo_pdf(gen / "dusty_logo.pdf")
    meta = new_meta()
    convert(str(path), str(tmp_path / "logo.dxf"), budget=Budget(None), meta=meta,
            options=Options(cut=True, units="inch"))
    assert meta["dust_removed"] == 2_000
    assert meta["contours"] == 4  # the same contours as the clean logo (test_cut_mode)


def test_probe_counts_without_the_dots(million_dots_pdf):
    started = time.perf_counter()
    run = run_engine("probe-pdf", "--in", million_dots_pdf, "--budget-ms", 10_000)
    elapsed = time.perf_counter() - started
    assert run.returncode == 0, run.stderr
    meta = run.meta
    assert (meta["vector_paths"], meta["vector_segments"]) == (30_000, 30_000)
    assert meta["dust_removed"] == 1_000_000
    assert meta["has_vectors"] is True and meta["suggested_purpose"] == "cad"
    assert elapsed < 10


def test_probe_meta_without_dust_is_null(gen):
    path = make_sample.build_dot_dust_pdf(gen / "probe_small.pdf", dots=1_000, lines=100)
    run = run_engine("probe-pdf", "--in", path)
    assert run.returncode == 0, run.stderr
    assert run.meta["dust_removed"] is None
    assert run.meta["vector_paths"] == 1_100
