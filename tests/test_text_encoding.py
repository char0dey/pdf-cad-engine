# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Quazar Digital OÜ
"""Engine 1.7.2: text encoding of DXF input (change cad-dxf-encoding).

The browser's DWG converter (dwgdxf 1.0.5 / ACadSharp 3.4.9) writes every DXF in UTF-8 but keeps
the DWG's version and code page: a DWG R2000 becomes AC1015 with ``$DWGCODEPAGE ansi_1252`` and
UTF-8 bytes. ezdxf read that as cp1252 (garbled text) and a byte cp1252 does not define became a
surrogate in a layer name, which PyMuPDF cannot write as a PDF layer: PROD 2026-11-28, dwg-to-pdf
503, ``TypeError: in method 'pdf_dict_put_text_string'`` in ``add_ocg``."""

from __future__ import annotations

from pathlib import Path

import ezdxf
import pymupdf
import pytest
from ezdxf import recover

from cad_engine import dxfio, text_encoding
from cad_engine.budget import Budget
from cad_engine.dxf2pdf import convert

import make_sample
from conftest import non_white_fraction, pixel_difference, run_engine

#: What `legacy_utf8` answers for each generated sample.
EXPECTED_UTF8 = {
    "cp1252": False, "utf8": True, "ascii": False, "no_header": True, "cyrillic": True,
    "mixed": False, "r2010_cp1251_layer": False, "truncated": True, "xref": True,
}


def ocg_names(pdf: Path) -> set[str]:
    with pymupdf.open(pdf) as doc:
        return {info["name"] for info in doc.get_ocgs().values()}


def texts(doc) -> list[str]:
    return [e.dxf.text for e in doc.modelspace().query("TEXT")]


def layer_names(doc) -> set[str]:
    return {layer.dxf.name for layer in doc.layers}


def dxf2pdf(src: Path, out: Path):
    run = run_engine("dxf2pdf", "--in", src, "--out", out)
    assert run.returncode == 0, run.stderr[-2000:]
    return run


# -- detection --------------------------------------------------------------------------------
def test_sample_kinds_are_all_covered():
    assert set(EXPECTED_UTF8) == set(make_sample.ENCODING_KINDS)


@pytest.mark.parametrize("kind", make_sample.ENCODING_KINDS)
def test_legacy_utf8_by_kind(encoding_dxf, kind):
    assert text_encoding.legacy_utf8(str(encoding_dxf(kind))) is EXPECTED_UTF8[kind]


def test_legacy_utf8_on_committed_fixtures(dwgdxf_utf8_dxf):
    fixtures = dwgdxf_utf8_dxf.parent
    assert text_encoding.legacy_utf8(str(dwgdxf_utf8_dxf)) is True
    for name in ("sample_plan.dxf", "AecObjects.dxf", "host_xref.dxf", "texts.dxf"):
        assert text_encoding.legacy_utf8(str(fixtures / name)) is False, name


def test_binary_dxf_is_left_alone(binary_dxf):
    assert text_encoding.legacy_utf8(str(binary_dxf)) is False


def _dxf(tmp_path: Path, name: str, body: bytes) -> str:
    path = tmp_path / name
    path.write_bytes(b"0\nSECTION\n2\nENTITIES\n0\nTEXT\n8\n0\n1\n" + body + b"\n0\nENDSEC\n0\nEOF\n")
    return str(path)


def test_chunk_boundaries(tmp_path, monkeypatch):
    """A lead byte at the end of one chunk is checked against the next chunk, even an ASCII one."""
    monkeypatch.setattr(text_encoding, "CHUNK_BYTES", 4)
    monkeypatch.setattr(text_encoding, "_legacy_cache", {})
    assert text_encoding.legacy_utf8(_dxf(tmp_path, "split.dxf", "Wände Größe".encode()))
    assert not text_encoding.legacy_utf8(_dxf(tmp_path, "lead.dxf", b"abc\xc3" + b"x" * 16))


def test_sequence_cut_at_the_end_still_counts_as_utf8(tmp_path):
    path = tmp_path / "cut.dxf"
    path.write_bytes(b"0\nSECTION\n2\nENTITIES\n0\nTEXT\n1\nW\xc3\xa4nde \xc3")
    assert text_encoding.legacy_utf8(str(path))


def test_real_code_page_bytes_are_not_utf8(tmp_path):
    assert not text_encoding.legacy_utf8(_dxf(tmp_path, "cp1252.dxf", "Größe Ø20 °C".encode("cp1252")))
    assert not text_encoding.legacy_utf8(_dxf(tmp_path, "cp1251.dxf", "Нижній план ВИСОТИ".encode("cp1251")))


def test_detection_is_cached_per_file(encoding_dxf, monkeypatch):
    path = str(encoding_dxf("utf8"))
    text_encoding.legacy_utf8(path)
    monkeypatch.setattr(text_encoding, "_detect", lambda p: pytest.fail("read again"))
    assert text_encoding.legacy_utf8(path) is True


# -- the stock behaviour the engine works around (fails when a library update changes it) -----
def test_stock_ezdxf_reads_dwgdxf_output_as_cp1252(dwgdxf_utf8_dxf):
    doc = ezdxf.readfile(dwgdxf_utf8_dxf)
    assert "WÃ¤nde" in layer_names(doc)
    assert any("\udc81" in name for name in layer_names(doc))  # Á = C3 81, 0x81 undefined in cp1252


def test_stock_pymupdf_refuses_a_surrogate_in_a_layer_name():
    with pymupdf.open() as doc:
        doc.new_page()
        with pytest.raises(TypeError, match="pdf_dict_put_text_string"):
            doc.add_ocg("bad\udcc3", config=-1, on=True)


# -- reading ---------------------------------------------------------------------------------
def test_dwgdxf_output_reads_right(dwgdxf_utf8_dxf):
    doc = dxfio.load_dxf(str(dwgdxf_utf8_dxf))
    assert {"Wände", "ÁNH"} <= layer_names(doc)
    assert texts(doc) == [make_sample.ENCODING_TEXT]
    assert text_encoding.utf8_text is True


def test_cyrillic_reads_right(encoding_dxf):
    doc = dxfio.load_dxf(str(encoding_dxf("cyrillic")))
    assert set(make_sample.CYRILLIC_LAYERS) <= layer_names(doc)
    assert texts(doc) == [make_sample.CYRILLIC_TEXT]


def test_real_cp1252_reads_as_before(encoding_dxf):
    doc = dxfio.load_dxf(str(encoding_dxf("cp1252")))
    assert set(make_sample.ENCODING_LAYERS) <= layer_names(doc)
    assert texts(doc) == [make_sample.ENCODING_TEXT]
    assert text_encoding.utf8_text is False


def test_no_header_reads_right(encoding_dxf):
    doc = dxfio.load_dxf(str(encoding_dxf("no_header")))
    assert [e.dxf.layer for e in doc.modelspace()] == [make_sample.ENCODING_LAYERS[0]] * 2
    assert texts(doc) == [make_sample.ENCODING_TEXT]


def test_truncated_file_recovers_in_utf8(encoding_dxf, capfd):
    stock = recover.detect_encoding
    doc = dxfio.load_dxf(str(encoding_dxf("truncated")))
    assert "loaded via" in capfd.readouterr().err  # the recover path, not the plain reader
    assert set(make_sample.ENCODING_LAYERS) <= layer_names(doc)
    assert texts(doc) == [make_sample.ENCODING_TEXT]
    assert recover.detect_encoding is stock


def test_mixed_file_reads_by_its_code_page(encoding_dxf):
    doc = dxfio.load_dxf(str(encoding_dxf("mixed")))
    assert "café" in texts(doc)  # the cp1252 line, read by the header as before 1.7.2
    assert text_encoding.utf8_text is False


# -- rendering -------------------------------------------------------------------------------
def test_incident_dwgdxf_output_converts(dwgdxf_utf8_dxf, tmp_path):
    out = tmp_path / "incident.pdf"
    run = dxf2pdf(dwgdxf_utf8_dxf, out)
    assert run.meta["utf8_legacy_text"] is True
    assert run.meta["layer_names_replaced"] == 0
    assert {"wände", "ánh"} <= ocg_names(out)  # ezdxf names PDF layers in lower case


def test_incident_preview(dwgdxf_utf8_dxf, tmp_path):
    out = tmp_path / "incident.png"
    run = run_engine("preview-dxf", "--in", dwgdxf_utf8_dxf, "--out", out)
    assert run.returncode == 0, run.stderr[-2000:]
    assert run.meta["utf8_legacy_text"] is True
    assert non_white_fraction(out) > 0


@pytest.mark.parametrize("kind", ["cyrillic", "no_header", "truncated"])
def test_utf8_kinds_convert(encoding_dxf, tmp_path, kind):
    out = tmp_path / f"{kind}.pdf"
    run = dxf2pdf(encoding_dxf(kind), out)
    assert run.meta["utf8_legacy_text"] is True
    assert run.meta["layer_names_replaced"] == 0
    if kind == "cyrillic":
        assert {"шар_а", "висоти"} <= ocg_names(out)


@pytest.mark.parametrize("kind", ["mixed", "r2010_cp1251_layer"])
def test_undecodable_layer_name_does_not_fail(encoding_dxf, tmp_path, kind):
    src = encoding_dxf(kind)
    out = tmp_path / f"{kind}.pdf"
    run = dxf2pdf(src, out)
    assert run.meta["utf8_legacy_text"] is False
    assert run.meta["layer_names_replaced"] == 1
    assert run.meta["skipped_entities"] == 0
    assert any(text_encoding.REPLACEMENT in name for name in ocg_names(out))
    with pymupdf.open(out) as doc:
        assert non_white_fraction(doc[0].get_pixmap(dpi=40).tobytes("png")) > 0.001
    png = tmp_path / f"{kind}.png"
    run = run_engine("preview-dxf", "--in", src, "--out", png)
    assert run.returncode == 0, run.stderr[-2000:]
    assert run.meta["layer_names_replaced"] == 1


def test_undecodable_layer_draws_its_entities(encoding_dxf, tmp_path):
    """The line and the text of the layer whose name had cp1251 bytes are on the page: removing
    them (a white drawing) leaves less ink."""
    out = tmp_path / "r2010.pdf"
    dxf2pdf(encoding_dxf("r2010_cp1251_layer"), out)
    with pymupdf.open(out) as doc:
        drawings = doc[0].get_drawings()
        assert len(drawings) >= 2  # the line and the text outlines
        oc = {d.get("layer") for d in drawings}
        assert any(name and text_encoding.REPLACEMENT in name for name in oc)


@pytest.mark.parametrize("kind", ["cp1252", "ascii"])
def test_old_path_renders_as_before(encoding_dxf, tmp_path, monkeypatch, kind):
    """Files 1.7.1 read right keep the same rendering: the decision is "no", and forcing the old
    reader gives the same pixels."""
    src = encoding_dxf(kind)
    new = tmp_path / f"{kind}_new.pdf"
    convert(str(src), str(new), budget=Budget(None), meta={})
    monkeypatch.setattr(text_encoding, "decide", lambda path: False)
    old = tmp_path / f"{kind}_old.pdf"
    convert(str(src), str(old), budget=Budget(None), meta={})
    assert not text_encoding.legacy_utf8(str(src))
    pngs = []
    for pdf in (new, old):
        with pymupdf.open(pdf) as doc:
            png = pdf.with_suffix(".png")
            doc[0].get_pixmap(dpi=60).save(png)
            pngs.append(png)
    assert pixel_difference(*pngs) == 0


def test_sample_plan_unchanged(sample_plan_dxf, tmp_path):
    run = dxf2pdf(sample_plan_dxf, tmp_path / "plan.pdf")
    assert run.meta["utf8_legacy_text"] is False
    assert run.meta["layer_names_replaced"] == 0


# -- content scan ----------------------------------------------------------------------------
@pytest.mark.parametrize("light", [False, True])
def test_missing_xref_name_reads_right(encoding_dxf, light):
    args = ["probe-dxf", "--in", encoding_dxf("xref")] + (["--light"] if light else [])
    run = run_engine(*args)
    assert run.returncode == 0, run.stderr[-2000:]
    assert run.meta["missing"]["xrefs"] == [f"{make_sample.XREF_NAME}.dwg"]
    assert run.meta["utf8_legacy_text"] is True
    assert run.meta["layer_names_replaced"] is None


# -- meta of the other commands --------------------------------------------------------------
def test_pdf_commands_have_no_encoding_facts(sample_plan_pdf, tmp_path):
    run = run_engine("pdf2dxf", "--in", sample_plan_pdf, "--out", tmp_path / "plan.dxf")
    assert run.returncode == 0, run.stderr[-2000:]
    assert run.meta["utf8_legacy_text"] is None
    assert run.meta["layer_names_replaced"] is None


# -- layer names -----------------------------------------------------------------------------
def test_pdf_layer_name():
    text_encoding.reset()
    assert text_encoding.pdf_layer_name("WALLS") == "WALLS"
    assert text_encoding.pdf_layer_name("Wände") == "Wände"
    assert text_encoding.pdf_layer_name("Ã\udc81NH") == "Ã�NH"
    assert text_encoding.pdf_layer_name("ã\udc81nh") == "ã�nh"  # the same layer for ezdxf
    assert text_encoding.layer_names_replaced() == 1
    text_encoding.reset()
    assert text_encoding.layer_names_replaced() == 0
