# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Quazar Digital OÜ
"""Engine 1.8.0: a sheet viewport draws only the part of model space it shows (change
cad-viewport-culling). PROD 2026-11-30: a 9.5 MB DXF with seven sheets rendered its model eight
times — 78 s on TEST, ≈ 98 s on PROD, 504. The result must stay the same pixel for pixel."""

from __future__ import annotations

import inspect
import time
from pathlib import Path

import ezdxf
import numpy as np
import pymupdf
import pytest
from test_viewport_status import ACADSHARP_DXF

from cad_engine import entity_guard, viewport_cull
from cad_engine.budget import Budget
from cad_engine.dxf2pdf import convert
from cad_engine.dxfio import load_dxf

import make_sample
from conftest import FIXTURES, run_engine

OFF = {viewport_cull.ENV: "0"}


def render(src: Path, out: Path, **kwargs) -> dict:
    meta: dict = {}
    convert(str(src), str(out), budget=Budget(None), meta=meta, layouts=True, **kwargs)
    return meta


def pages(pdf: Path) -> list[np.ndarray]:
    with pymupdf.open(pdf) as doc:
        return [np.frombuffer(p.get_pixmap(dpi=100, alpha=False).samples, dtype=np.uint8).copy() for p in doc]


def differing(a: Path, b: Path) -> list[int]:
    """Pixels per page that differ by more than 40 of 255 (spec: none)."""
    pa, pb = pages(a), pages(b)
    assert len(pa) == len(pb)
    return [int((np.abs(x.astype(int) - y.astype(int)) > 40).sum()) if x.shape == y.shape else -1
            for x, y in zip(pa, pb, strict=True)]


@pytest.fixture(scope="session")
def sheets_dxf(gen):
    built: dict = {}

    def make(**kw) -> Path:
        key = tuple(sorted(kw.items()))
        if key not in built:
            name = "_".join(f"{k}{v}" for k, v in key) or "default"
            built[key] = make_sample.build_viewport_sheets_dxf(gen / f"vp_sheets_{name}.dxf", **kw)
        return built[key]

    return make


@pytest.fixture(scope="session")
def edge_dxf(gen) -> Path:
    return make_sample.build_mtext_edge_dxf(gen / "mtext_edge.dxf")


# -- the ezdxf this depends on -----------------------------------------------------------------
def test_ezdxf_viewport_filter_is_what_viewport_cull_wraps():
    """Sentinel: `viewport_cull` wraps `pipeline.filter_vp_entities(msp, limits, bbox_cache)`, which
    `RenderPipeline2d.draw_viewport` looks up by module name, and replaces `Cache._get_key`. A new
    ezdxf that changes either: review `cad_engine/viewport_cull.py` before raising the pin."""
    from ezdxf import bbox
    from ezdxf.addons.drawing import pipeline

    original = getattr(pipeline.filter_vp_entities, "__wrapped__", pipeline.filter_vp_entities)
    assert list(inspect.signature(original).parameters) == ["msp", "limits", "bbox_cache"]
    assert "filter_vp_entities(" in inspect.getsource(pipeline.RenderPipeline2d.draw_viewport)
    assert "_get_key" in vars(bbox.Cache)


def test_ezdxf_still_takes_mtext_box_from_groups_42_43():
    """Sentinel: ezdxf's box of MTEXT comes from groups 42/43 (``rect_width`` / ``rect_height``) —
    the reason for `text_reach`. If this fails, ezdxf measures MTEXT itself now: `text_reach` may be
    kept (it only widens) but the test of the edge case should be revisited."""
    doc = ezdxf.new()
    m = doc.modelspace().add_mtext("{\\H20;LONG ROOM LABEL}",
                                   dxfattribs={"char_height": 2.5, "insert": (0, 0)})
    m.dxf.rect_width, m.dxf.rect_height = 0.5, 0.2
    box = ezdxf.bbox.extents([m], fast=True)
    assert box.size.x == pytest.approx(0.5)


# -- reach of text, the cache ------------------------------------------------------------------
def _mtext(text: str, height: float = 2.0):
    return ezdxf.new().modelspace().add_mtext(text, dxfattribs={"char_height": height, "insert": (10, 20)})


@pytest.mark.parametrize("text, height, expected", [
    ("ABCD", 2.0, (4 + 2) * 2.0 * 1.2),  # no inline codes
    ("{\\H2.5;ABCD}", 1.0, (4 + 2) * 2.5 * 1.2),  # absolute inline height
    ("{\\H1.5x;ABCD}", 2.0, (4 + 2) * 3.0 * 1.2),  # relative: 1.5 × 2.0
    ("{\\W2;AB}", 1.0, (2 + 2) * 1.0 * 2.0 * 1.2),  # wide characters
    ("", 2.0, 2 * 2.0 * 1.2),  # empty: still a small square around the point
])
def test_text_reach_mtext(text, height, expected):
    assert viewport_cull.text_reach(_mtext(text, height)) == pytest.approx(expected)


def test_text_reach_text_and_other():
    msp = ezdxf.new().modelspace()
    assert viewport_cull.text_reach(msp.add_text("ROOM", height=3)) == pytest.approx((4 + 2) * 3 * 1.2)
    assert viewport_cull.text_reach(msp.add_line((0, 0), (1, 1))) == 0.0


def test_insert_box_grows_by_its_attributes():
    doc = ezdxf.new()
    blk = doc.blocks.new("B")
    blk.add_circle((0, 0), 1)
    blk.add_attdef("T", (0, 0), dxfattribs={"height": 5})
    ref = doc.modelspace().add_blockref("B", (100, 100))
    ref.add_attrib("T", "A LONG NAME", (102, 100), dxfattribs={"height": 5})
    box = viewport_cull._culling_box(ref, ezdxf.bbox.extents([ref], fast=True))
    reach = (11 + 2) * 5 * 1.2
    assert box.extmin.x <= 102 - reach and box.extmax.x >= 102 + reach


def test_entity_whose_box_raises_is_kept(gen, monkeypatch):
    """An entity ezdxf raises on while measuring gets an empty box: ezdxf never leaves such an entity
    out, so the safety net decides at render time (spec: «Помилка на габариті одного об'єкта»)."""
    doc = load_dxf(str(make_sample.build_viewport_sheets_dxf(gen / "vp_raise.dxf", grid=2, sheets=1)))
    msp = doc.modelspace()
    victim = next(e for e in msp if e.dxftype() == "MTEXT")
    real = entity_guard.entity_extents
    monkeypatch.setattr(entity_guard, "entity_extents",
                        lambda e, **kw: None if e is victim else real(e, **kw))
    cache = viewport_cull.cache_for(doc)
    assert not cache.get(victim).has_data
    from ezdxf.addons.drawing import pipeline
    far_away = (1e6, 1e6, 1e6 + 1, 1e6 + 1)
    assert list(pipeline.filter_vp_entities(msp, far_away, cache)) == [victim]


def test_install_is_idempotent():
    from ezdxf.addons.drawing import pipeline

    viewport_cull.install()
    first = pipeline.filter_vp_entities
    viewport_cull.install()
    assert pipeline.filter_vp_entities is first
    assert not hasattr(first.__wrapped__, "__wrapped__")


def test_hatch_box_is_cached(gen):
    doc = ezdxf.new()
    hatch = doc.modelspace().add_hatch()
    hatch.paths.add_polyline_path([(0, 0), (10, 0), (10, 10)], is_closed=True)
    path = gen / "hatch_cache.dxf"
    doc.saveas(path)
    loaded = load_dxf(str(path))
    cache = viewport_cull.cache_for(loaded)
    box = cache.get(next(iter(loaded.modelspace())))
    assert box is not None and box.has_data


# -- the same picture --------------------------------------------------------------------------
def _with_sheets() -> list[Path]:
    """Committed DXF fixtures (every one, with or without sheets) and the ACadSharp sample."""
    found = sorted(FIXTURES.glob("*.dxf"))
    return found + ([ACADSHARP_DXF] if ACADSHARP_DXF.exists() else [])


@pytest.mark.parametrize("src", _with_sheets(), ids=lambda p: p.name)
def test_committed_fixtures_render_the_same(src, tmp_path, monkeypatch):
    from cad_engine.errors import InputError

    try:
        on = render(src, tmp_path / "on.pdf")
    except InputError as exc:  # a refused drawing (AEC, underlay only …) is refused the same way
        monkeypatch.setenv(viewport_cull.ENV, "0")
        with pytest.raises(InputError) as again:
            render(src, tmp_path / "off.pdf")
        assert again.value.code == exc.code
        return
    monkeypatch.setenv(viewport_cull.ENV, "0")
    off = render(src, tmp_path / "off.pdf")
    assert on["page_size_mm"] == off["page_size_mm"] and on["layouts"] == off["layouts"]
    assert differing(tmp_path / "on.pdf", tmp_path / "off.pdf") == [0] * on["pages"]


@pytest.mark.parametrize("src", _with_sheets(), ids=lambda p: p.name)
def test_model_extents_from_the_cache_are_the_measured_ones(src):
    """`_model_extents` takes the extents from the culling boxes: the same as measuring the whole
    model space at once (the page size of `--page auto` depends on them)."""
    doc = load_dxf(str(src))
    measured = entity_guard.extents(doc.modelspace())
    cached = viewport_cull.model_extents(doc)
    assert cached.has_data == measured.has_data
    if measured.has_data:
        assert tuple(cached.extmin) == pytest.approx(tuple(measured.extmin))
        assert tuple(cached.extmax) == pytest.approx(tuple(measured.extmax))


@pytest.mark.parametrize("kw", [
    {"mode": "tile"}, {"mode": "full"}, {"mode": "tile", "strip": False}, {"mode": "tile", "off": True},
], ids=lambda kw: "-".join(f"{k}={v}" for k, v in kw.items()))
def test_synthetic_sheets_render_the_same(sheets_dxf, kw, tmp_path, monkeypatch):
    src = sheets_dxf(grid=8, sheets=3, **kw)
    on = render(src, tmp_path / "on.pdf")
    assert on["pages"] == 4  # model + three sheets
    monkeypatch.setenv(viewport_cull.ENV, "0")
    render(src, tmp_path / "off.pdf")
    assert differing(tmp_path / "on.pdf", tmp_path / "off.pdf") == [0, 0, 0, 0]


def test_label_reaching_into_a_zoomed_viewport_is_drawn(edge_dxf, tmp_path, monkeypatch):
    """Spec «Підпис частково заходить у вікно» and «Збільшене вікно на деталь»."""
    render(edge_dxf, tmp_path / "on.pdf")
    monkeypatch.setenv(viewport_cull.ENV, "0")
    render(edge_dxf, tmp_path / "off.pdf")
    assert differing(tmp_path / "on.pdf", tmp_path / "off.pdf") == [0, 0]


def test_without_the_text_reach_the_label_is_lost(edge_dxf, tmp_path, monkeypatch):
    """Proof that the comparison above catches a loss: ezdxf's own MTEXT box (groups 42/43) is
    wholly out of the window even with the margin."""
    monkeypatch.setenv(viewport_cull.ENV, "0")
    render(edge_dxf, tmp_path / "off.pdf")
    monkeypatch.delenv(viewport_cull.ENV)
    monkeypatch.setattr(viewport_cull, "text_reach", lambda entity: 0.0)
    render(edge_dxf, tmp_path / "bare.pdf")
    lost = differing(tmp_path / "bare.pdf", tmp_path / "off.pdf")
    assert lost[0] == 0 and lost[1] > 1000


def test_switch_off_via_the_cli(sheets_dxf, tmp_path):
    """Spec «Вимкнений відбір»: the engine says so on stderr and draws as 1.7.2."""
    src = sheets_dxf(grid=4, sheets=2, mode="tile")
    args = ("dxf2pdf", "--in", src, "--layouts", "--budget-ms", 60_000)
    off = run_engine(*args, "--out", tmp_path / "off.pdf", env=OFF)
    on = run_engine(*args, "--out", tmp_path / "on.pdf")
    assert off.returncode == 0 and on.returncode == 0
    assert "viewport culling off" in off.stderr and "viewport culling off" not in on.stderr
    assert differing(tmp_path / "on.pdf", tmp_path / "off.pdf") == [0, 0, 0]


# -- faster where it helps, not slower where it does not ---------------------------------------
def _timed(src: Path, out: Path, monkeypatch, *, off: bool) -> float:
    if off:
        monkeypatch.setenv(viewport_cull.ENV, "0")
    else:
        monkeypatch.delenv(viewport_cull.ENV, raising=False)
    started = time.perf_counter()
    render(src, out)
    return time.perf_counter() - started


def test_sheets_on_parts_of_the_plan_render_faster(sheets_dxf, tmp_path, monkeypatch):
    src = sheets_dxf(grid=24, sheets=4, mode="tile")
    slow = _timed(src, tmp_path / "off.pdf", monkeypatch, off=True)
    fast = _timed(src, tmp_path / "on.pdf", monkeypatch, off=False)
    assert slow / fast >= 1.4, (slow, fast)


@pytest.mark.parametrize("kw", [{"mode": "full", "sheets": 2}, {"mode": "tile", "sheets": 0}],
                         ids=["full-view sheets", "no sheets"])
def test_no_slowdown_where_culling_does_not_help(sheets_dxf, kw, tmp_path, monkeypatch):
    src = sheets_dxf(grid=16, **kw)
    _timed(src, tmp_path / "warm.pdf", monkeypatch, off=False)  # fonts, imports
    before = _timed(src, tmp_path / "off.pdf", monkeypatch, off=True)
    after = _timed(src, tmp_path / "on.pdf", monkeypatch, off=False)
    assert after <= before * 1.10 + 0.3, (before, after)


# -- counting sheet viewports (the service weighs them for the background decision) ------------
def _drawn_after_load(src: Path) -> int:
    """What the renderer draws: `dxf2pdf.drawn_viewports` of every sheet after `load_dxf`
    (which restores missing statuses)."""
    from cad_engine.dxf2pdf import drawn_viewports

    doc = load_dxf(str(src))
    return sum(len(drawn_viewports(layout)) for layout in doc.layouts if not layout.is_modelspace)


def _status_kinds():
    return list(make_sample.VIEWPORT_KINDS)


@pytest.mark.parametrize("kind", _status_kinds())
def test_scan_counts_the_viewports_the_renderer_draws(gen, kind):
    from cad_engine.scan import scan_dxf

    src = make_sample.build_viewport_status_dxf(gen / f"count_{kind}.dxf", kind)
    assert scan_dxf(str(src)).layout_viewports == _drawn_after_load(src)


@pytest.mark.parametrize("kw, expected", [
    ({"sheets": 3, "off": True}, 3),  # spec: id 1 + id 2 without status on 3 sheets, one off → 3
    ({"sheets": 3, "off": True, "strip": False}, 3),  # statuses written by ezdxf (AutoCAD-like)
    ({"sheets": 7}, 7),
    ({"sheets": 0}, 0),
])
def test_scan_counts_sheet_viewports(sheets_dxf, kw, expected):
    from cad_engine.scan import scan_dxf

    src = sheets_dxf(grid=2, **kw)
    assert scan_dxf(str(src)).layout_viewports == expected == _drawn_after_load(src)


@pytest.mark.parametrize("src", _with_sheets(), ids=lambda p: p.name)
def test_scan_count_matches_the_renderer_on_fixtures(src):
    from cad_engine.scan import scan_dxf

    try:
        drawn = _drawn_after_load(src)
    except Exception:
        pytest.skip("not loadable by itself")
    assert scan_dxf(str(src)).layout_viewports == drawn


def test_scan_counts_autocad_statuses():
    """Statuses 1, 2, 3, 0 on one sheet: the sheet itself, two drawn, one off → 2."""
    from cad_engine.scan import drawn_sheet_viewports

    vps = [{68: "1", 69: "1"}, {68: "2", 69: "2"}, {68: "3", 69: "3"}, {68: "0", 69: "4"}]
    assert drawn_sheet_viewports(vps) == 2
    # no status anywhere: id 1 is the sheet, the flagged one is off
    vps = [{69: "1"}, {69: "2"}, {69: "3", 90: str(0x20000)}]
    assert drawn_sheet_viewports(vps) == 1
    # no status, no id 1, nothing looks at itself: all drawn (as restore_viewport_status)
    assert drawn_sheet_viewports([{69: "5"}, {69: "6"}]) == 2


@pytest.mark.parametrize("light", [False, True], ids=["full", "light"])
def test_probe_and_render_report_layout_viewports(sheets_dxf, tmp_path, light):
    src = sheets_dxf(grid=2, sheets=3, off=True)
    probe = run_engine("probe-dxf", "--in", src, *(["--light"] if light else []))
    assert probe.returncode == 0 and probe.meta["layout_viewports"] == 3
    rendered = run_engine("dxf2pdf", "--in", src, "--out", tmp_path / "o.pdf", "--layouts")
    assert rendered.meta["layout_viewports"] == 3


def test_pdf_commands_have_no_layout_viewports(sample_plan_pdf, tmp_path):
    run = run_engine("probe-pdf", "--in", sample_plan_pdf)
    assert run.meta["layout_viewports"] is None
