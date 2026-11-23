# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Quazar Digital OÜ
"""Engine 1.7.1: viewports written without a status (group 68), as the browser's DWG converter
(dwgdxf 1.0.5 / ACadSharp) writes them, get one by id, so sheets show model space through them.
PROD 2026-11-23: a dwg-to-pdf sheet with a title block came out as an empty frame."""

from __future__ import annotations

from pathlib import Path

import ezdxf
import numpy as np
import pymupdf
import pytest

from cad_engine import dxfio
from cad_engine.budget import Budget
from cad_engine.dxf2pdf import convert
from cad_engine.probe import probe_dxf

import make_sample
from conftest import run_engine

#: The dwgdxf output of ACadSharp's own sample drawing, kept in the service repository (not in the
#: engine's public one: there the test is skipped).
ACADSHARP_DXF = Path(__file__).resolve().parents[3] / "tests/fixtures/dwg/acadsharp-sample-AC1015.dwgdxf-1.0.5.dxf"


@pytest.fixture(scope="session")
def vp_dxf(gen):
    """Factory: `make_sample.build_viewport_status_dxf` into the session dir, cached by kind."""
    built: dict = {}

    def make(kind: str) -> Path:
        if kind not in built:
            built[kind] = make_sample.build_viewport_status_dxf(gen / f"viewports_{kind}.dxf", kind)
        return built[kind]

    return make


@pytest.fixture
def without_fix(monkeypatch):
    """Engine 1.7.0: nothing restores the statuses."""
    monkeypatch.setattr(dxfio, "restore_viewport_status", lambda doc: 0)


def render(src: Path, out: Path) -> dict:
    meta: dict = {}
    convert(str(src), str(out), budget=Budget(None), meta=meta, layouts=True)
    return meta


def statuses(doc) -> dict:
    return {layout.name: [(vp.dxf.get("id"), vp.dxf.get("status")) for vp in layout if vp.dxftype() == "VIEWPORT"]
            for layout in doc.layouts if not layout.is_modelspace}


def page_paths(pdf: Path, index: int) -> int:
    """Vector paths drawn on a page: the grid lines a viewport shows add to the frame and title."""
    with pymupdf.open(pdf) as doc:
        return len(doc[index].get_drawings())


def page_pixels(pdf: Path, index: int) -> np.ndarray:
    with pymupdf.open(pdf) as doc:
        pix = doc[index].get_pixmap(dpi=50, alpha=False)
        return np.frombuffer(pix.samples, dtype=np.uint8).copy()


# -- the restore itself ------------------------------------------------------------------------
@pytest.mark.parametrize("kind, expected, count", [
    ("stamp", {"Sheet": [(1, 1), (3, 2)]}, 2),
    ("viewports_only", {"Sheet": [(1, 1), (3, 2)]}, 2),
    ("three_sheets", {name: [(1, 1), (3, 2)] for name in ("S1", "S2", "S3")}, 6),
    ("off", {"Sheet": [(1, 1), (3, 2), (4, 0)]}, 3),
    ("no_id", {"Sheet": [(None, 1), (None, 2)]}, 2),  # the sheet viewport found by its view of itself
    ("single", {"Sheet": [(3, 2)]}, 1),  # no sheet viewport: the only one is drawn
    ("empty_view", {"Sheet": [(1, 1), (3, 2)]}, 2),
    ("autocad", {"Sheet": [(1, 1), (3, 2), (4, 0)]}, 0),  # statuses written: left alone
])
def test_statuses_are_restored_by_id(vp_dxf, kind, expected, count):
    doc = ezdxf.readfile(vp_dxf(kind))
    if kind != "autocad":
        assert all(status is None for vps in statuses(doc).values() for _, status in vps)
    assert dxfio.restore_viewport_status(doc) == count
    assert statuses(doc) == expected


def test_a_drawing_without_sheets_is_left_alone(sample_plan_dxf):
    doc = dxfio.load_dxf(str(sample_plan_dxf))
    assert dxfio.viewports_restored == 0
    assert dxfio.restore_viewport_status(doc) == 0


def test_load_dxf_restores_and_counts(vp_dxf):
    doc = dxfio.load_dxf(str(vp_dxf("stamp")))
    assert dxfio.viewports_restored == 2
    assert statuses(doc) == {"Sheet": [(1, 1), (3, 2)]}
    dxfio.load_dxf(str(vp_dxf("autocad")))
    assert dxfio.viewports_restored == 0  # reset per drawing


def test_the_recover_path_restores_too(vp_dxf):
    """A damaged file goes through ezdxf.recover: the statuses are restored there as well."""
    doc = dxfio._recover_dxf(str(vp_dxf("stamp")), "ascii")
    assert dxfio.viewports_restored == 2
    assert statuses(doc) == {"Sheet": [(1, 1), (3, 2)]}


# -- the PDF -------------------------------------------------------------------------------------
def test_without_the_fix_the_sheet_is_an_empty_frame(vp_dxf, tmp_path, without_fix):
    """The incident as engine 1.7.0 drew it — and the guard on ezdxf: once ezdxf draws viewports
    without a status by itself, this test fails and the restore can go."""
    meta = render(vp_dxf("stamp"), tmp_path / "out.pdf")
    assert meta["pages"] == 2
    blank = page_paths(tmp_path / "out.pdf", 1)
    render(vp_dxf("empty_view"), tmp_path / "empty.pdf")
    assert page_paths(tmp_path / "empty.pdf", 1) == blank  # the same as a viewport on nothing


def test_the_sheet_shows_the_viewport(vp_dxf, tmp_path, monkeypatch):
    meta = render(vp_dxf("stamp"), tmp_path / "fixed.pdf")
    assert (meta["pages"], meta["layouts"], meta["viewports_restored"]) == (2, ["Sheet"], 2)
    monkeypatch.setattr(dxfio, "restore_viewport_status", lambda doc: 0)
    render(vp_dxf("stamp"), tmp_path / "old.pdf")
    # the 22 grid lines the detail viewport looks at
    assert page_paths(tmp_path / "fixed.pdf", 1) >= page_paths(tmp_path / "old.pdf", 1) + 20
    # the model page does not change
    assert np.array_equal(page_pixels(tmp_path / "fixed.pdf", 0), page_pixels(tmp_path / "old.pdf", 0))


def test_a_sheet_of_viewports_only_is_no_longer_dropped(vp_dxf, tmp_path, monkeypatch):
    meta = render(vp_dxf("viewports_only"), tmp_path / "fixed.pdf")
    assert (meta["pages"], meta["layouts"]) == (2, ["Sheet"])
    assert page_paths(tmp_path / "fixed.pdf", 1) >= 20
    monkeypatch.setattr(dxfio, "restore_viewport_status", lambda doc: 0)
    meta = render(vp_dxf("viewports_only"), tmp_path / "old.pdf")
    assert (meta["pages"], meta["layouts"]) == (1, [])


def test_every_sheet_of_three(vp_dxf, tmp_path):
    meta = render(vp_dxf("three_sheets"), tmp_path / "out.pdf")
    assert (meta["pages"], meta["layouts"], meta["viewports_restored"]) == (4, ["S1", "S2", "S3"], 6)
    render(vp_dxf("stamp"), tmp_path / "stamp.pdf")
    stamp = page_paths(tmp_path / "stamp.pdf", 1)
    assert [page_paths(tmp_path / "out.pdf", i) for i in (1, 2, 3)] == [stamp] * 3


def test_an_off_viewport_is_not_drawn(vp_dxf, tmp_path):
    render(vp_dxf("off"), tmp_path / "off.pdf")
    render(vp_dxf("stamp"), tmp_path / "stamp.pdf")
    assert page_paths(tmp_path / "off.pdf", 1) == page_paths(tmp_path / "stamp.pdf", 1)


def test_viewports_without_ids(vp_dxf, tmp_path):
    meta = render(vp_dxf("no_id"), tmp_path / "out.pdf")
    render(vp_dxf("stamp"), tmp_path / "stamp.pdf")
    assert (meta["pages"], meta["viewports_restored"]) == (2, 2)
    assert page_paths(tmp_path / "out.pdf", 1) == page_paths(tmp_path / "stamp.pdf", 1)


def test_a_single_viewport_without_a_sheet_viewport_is_drawn(vp_dxf, tmp_path):
    meta = render(vp_dxf("single"), tmp_path / "out.pdf")
    assert (meta["pages"], meta["layouts"], meta["viewports_restored"]) == (2, ["Sheet"], 1)
    assert page_paths(tmp_path / "out.pdf", 1) >= 20


def test_a_viewport_on_nothing_gives_an_empty_field(vp_dxf, tmp_path):
    meta = render(vp_dxf("empty_view"), tmp_path / "out.pdf")
    render(vp_dxf("stamp"), tmp_path / "stamp.pdf")
    assert meta["pages"] == 2
    assert 0 < page_paths(tmp_path / "out.pdf", 1) < page_paths(tmp_path / "stamp.pdf", 1)


def test_autocad_statuses_give_the_same_pdf(vp_dxf, tmp_path, monkeypatch):
    meta = render(vp_dxf("autocad"), tmp_path / "new.pdf")
    assert meta["viewports_restored"] == 0
    monkeypatch.setattr(dxfio, "restore_viewport_status", lambda doc: 0)
    render(vp_dxf("autocad"), tmp_path / "old.pdf")
    for i in (0, 1):
        assert np.array_equal(page_pixels(tmp_path / "new.pdf", i), page_pixels(tmp_path / "old.pdf", i))


# -- probe and CLI ---------------------------------------------------------------------------------
def test_probe_lists_a_sheet_of_viewports_only(vp_dxf):
    meta: dict = {}
    probe_dxf(str(vp_dxf("viewports_only")), budget=Budget(None), meta=meta)
    assert (meta["layouts"], meta["viewports_restored"], meta["empty"]) == (["Sheet"], 2, False)


def test_cli_meta(vp_dxf, sample_plan_dxf, tmp_path):
    run = run_engine("dxf2pdf", "--in", vp_dxf("stamp"), "--out", tmp_path / "out.pdf", "--layouts")
    assert run.returncode == 0, run.stderr
    assert (run.meta["pages"], run.meta["viewports_restored"]) == (2, 2)
    assert "2 viewport(s) had no status" in run.stderr
    run = run_engine("dxf2pdf", "--in", sample_plan_dxf, "--out", tmp_path / "plan.pdf")
    assert run.returncode == 0, run.stderr
    assert run.meta["viewports_restored"] == 0
    assert "had no status" not in run.stderr


# -- the real converter output --------------------------------------------------------------------
@pytest.mark.skipif(not ACADSHARP_DXF.is_file(), reason="the dwgdxf fixture lives in the service repository")
def test_acadsharp_sample_gets_its_sheets(tmp_path, monkeypatch):
    meta = render(ACADSHARP_DXF, tmp_path / "fixed.pdf")
    assert meta["pages"] == 4
    assert meta["viewports_restored"] == 6
    assert len(meta["layouts"]) == 3
    with pymupdf.open(tmp_path / "fixed.pdf") as pdf:
        for page in list(pdf)[1:]:
            assert len(page.get_drawings()) > 0
    monkeypatch.setattr(dxfio, "restore_viewport_status", lambda doc: 0)
    meta = render(ACADSHARP_DXF, tmp_path / "old.pdf")
    assert meta["pages"] == 1  # engine 1.7.0: every sheet dropped
