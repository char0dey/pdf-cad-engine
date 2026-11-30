# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Quazar Digital OÜ
"""Reading DXF input: signature sniffing (DXF / binary DXF / DWG) and loading
with ezdxf, falling back to ``ezdxf.recover`` for damaged files."""

from __future__ import annotations

import io
import re
import sys
from contextlib import contextmanager
from typing import TYPE_CHECKING

from cad_engine.errors import InputError

if TYPE_CHECKING:
    from ezdxf.document import Drawing

SNIFF_BYTES = 64 * 1024
BINARY_DXF_SENTINEL = b"AutoCAD Binary DXF\r\n\x1a\x00"
# DWG files start with the version string: AC1012 ... AC1032 (R13+), AC1.40 ... AC2.10 (very old).
_DWG_SIGNATURE = re.compile(rb"^AC(?:10\d\d|\d\.\d\d)")
# An ASCII DXF has a "0 / SECTION" group pair near the start (after optional 999 comments).
_ASCII_SECTION = re.compile(rb"(?m)^[ \t]*0[ \t]*\r?\n[ \t]*SECTION[ \t]*\r?$")
# VIEWPORT group 90 bit «Turns the viewport off» (DXF reference, AcDbViewport status flags).
VIEWPORT_OFF = 0x20000

#: How many viewports `restore_viewport_status` gave a status in the drawing `load_dxf` read last
#: (meta ``viewports_restored``); reset by `load_dxf`.
viewports_restored = 0


def sniff(head: bytes) -> str | None:
    """Classify the first bytes of a file: ``'ascii'``, ``'binary'``, ``'dwg'`` or None."""
    if _DWG_SIGNATURE.match(head):
        return "dwg"
    if head.startswith(BINARY_DXF_SENTINEL):
        return "binary"
    if head.startswith(b"\xef\xbb\xbf"):
        head = head[3:]
    if _ASCII_SECTION.search(head):
        return "ascii"
    return None


def sniff_file(path: str) -> str | None:
    with open(path, "rb") as fp:
        return sniff(fp.read(SNIFF_BYTES))


def check_dxf_signature(path: str) -> str:
    """Reject DWG and non-DXF files before ezdxf touches them."""
    kind = sniff_file(path)
    if kind == "dwg":
        raise InputError("dwg_not_dxf", "the file is a DWG drawing, not DXF")
    if kind is None:
        raise InputError("unsupported_input", "the file is not a DXF drawing")
    return kind


def repair_truncated(data: bytes) -> bytes | None:
    """Close an ASCII DXF whose end is cut off; None if it is not truncated.

    Drops the incomplete last line and the possibly incomplete last object (back
    to the last ``0`` group code), then appends ``ENDSEC`` (if needed) and ``EOF``,
    so ezdxf.recover keeps everything that was read. Assumes group codes on even
    lines, which holds for files written by CAD programs.
    """
    if data.rstrip().endswith(b"EOF"):
        return None
    lines = data.split(b"\n")[:-1]  # the last element is either empty or a partial line
    last_zero = None
    for i in range((len(lines) - 2) // 2 * 2, -1, -2):  # pairs (code, value), backwards
        if lines[i].strip() == b"0":
            last_zero = i
            break
    if last_zero is None:
        return None
    kept = [line.rstrip(b"\r") for line in lines[:last_zero]]
    closes_section = len(kept) >= 2 and kept[-2].strip() == b"0" and kept[-1].strip() == b"ENDSEC"
    tail = [b"  0", b"EOF"] if closes_section else [b"  0", b"ENDSEC", b"  0", b"EOF"]
    eol = b"\r\n" if b"\r\n" in data[:4096] else b"\n"
    return eol.join(kept + tail) + eol


def drop_broken_block_refs(doc: Drawing) -> int:
    """Delete block references (INSERT) without a block name or whose block is not defined; returns
    how many. Every block lookup of such an INSERT raises (extents, rendering), so one of them failed
    the whole drawing. ``ezdxf.recover`` deletes them in its audit (``Insert.audit``), ``ezdxf.readfile``
    does not audit. Seen in a DXF the browser's DWG converter (dwgdxf 1.0.5) wrote from an AutoCAD 2018
    drawing: PROD 2026-11-12, dxf2pdf «DXFTypeError: name has to be a string, got NoneType»."""
    broken = []
    for entity in doc.entitydb.values():
        if entity.is_alive and entity.dxftype() == "INSERT":
            name = entity.dxf.get("name")
            if not isinstance(name, str) or name not in doc.blocks:
                broken.append(entity)
    for entity in broken:  # model space, paper space or a block definition: all are block records
        owner = doc.entitydb.get(entity.dxf.get("owner"))
        if owner is not None and owner.dxftype() == "BLOCK_RECORD":
            owner.delete_entity(entity)
        else:
            doc.entitydb.delete_entity(entity)
    if broken:
        print(f"cad-engine: {len(broken)} block reference(s) without a block definition dropped",
              file=sys.stderr)
    return len(broken)


def _shows_itself(vp) -> bool:
    """The paper-space «sheet» viewport looks at itself: view centre = viewport centre and view
    height = viewport height (scale 1). AutoCAD's overall viewport and ezdxf's main one do."""
    height, view_height = vp.dxf.get("height"), vp.dxf.get("view_height")
    centre, view_centre = vp.dxf.get("center"), vp.dxf.get("view_center_point")
    if not height or view_height is None or centre is None or view_centre is None:
        return False
    tol = 1e-6 * abs(height)
    return (abs(view_height - height) <= tol and abs(centre[0] - view_centre[0]) <= tol
            and abs(centre[1] - view_centre[1]) <= tol)


def restore_viewport_status(doc: Drawing) -> int:
    """Give a status (group 68) to the viewports of every paper-space layout where none has one;
    returns how many viewports got one. The browser's DWG converter (dwgdxf 1.0.5 / ACadSharp 3.4.9)
    writes VIEWPORT without 68 (it writes the id, 69); ezdxf reads the missing status as 0, and its
    frontend (like `dxf2pdf.drawn_viewports`) draws only status > 0, so no sheet of a DWG showed its
    viewports: PROD 2026-11-23, dwg-to-pdf, a title-block sheet came out as an empty frame.

    Per layout, only when no viewport has a status (a file that writes it is left alone): the sheet
    viewport — id 1, else the one that looks at itself (`_shows_itself`), else none — gets 1; the
    rest, by id (without an id in file order), get 2, 3, …, except a viewport whose flags say it is
    off (`VIEWPORT_OFF`), which gets 0 and is not drawn."""
    restored = 0
    for layout in doc.layouts:
        if layout.is_modelspace:
            continue
        viewports = [e for e in layout if e.dxftype() == "VIEWPORT"]
        if not viewports or any(vp.dxf.get("status") is not None for vp in viewports):
            continue
        sheet = next((vp for vp in viewports if vp.dxf.get("id") == 1), None)
        if sheet is None:
            sheet = next((vp for vp in viewports if _shows_itself(vp)), None)
        rest = [vp for vp in viewports if vp is not sheet]
        # sorted() is stable: viewports without an id keep their file order, after the numbered ones
        rest = sorted(rest, key=lambda vp: (vp.dxf.get("id") is None, vp.dxf.get("id") or 0))
        if sheet is not None:
            sheet.dxf.status = 1
        status = 2
        for vp in rest:
            if (vp.dxf.get("flags") or 0) & VIEWPORT_OFF:
                vp.dxf.status = 0
            else:
                vp.dxf.status = status
                status += 1
        restored += len(viewports)
    if restored:
        print(f"cad-engine: {restored} viewport(s) had no status (code 68); restored by id",
              file=sys.stderr)
    return restored


def _restore_viewports(doc: Drawing) -> None:
    global viewports_restored
    viewports_restored = restore_viewport_status(doc)

def load_dxf(path: str) -> Drawing:
    """Load a DXF (ASCII or binary); damaged files go through ezdxf.recover. Block references that
    point at no block are dropped and viewports without a status get one either way
    (``drop_broken_block_refs``, ``restore_viewport_status``). The engine's ezdxf fixes
    (``ezdxf_fixes``) are installed here, before anything reads the drawing, and the safety net's
    log (``entity_guard``) starts afresh for this drawing. A text DXF before R2007 whose text is
    UTF-8 is read as UTF-8 (``text_encoding.legacy_utf8``, 1.7.2). The viewport filter of ezdxf
    gets its margin and the culling boxes start afresh (``viewport_cull``, 1.8.0)."""
    import ezdxf

    from cad_engine import entity_guard, ezdxf_fixes, text_encoding, viewport_cull

    global viewports_restored
    ezdxf_fixes.apply()
    viewport_cull.install()
    viewport_cull.reset()
    entity_guard.reset()
    text_encoding.reset()
    viewports_restored = 0
    kind = check_dxf_signature(path)
    utf8 = text_encoding.decide(path)
    try:
        doc = ezdxf.readfile(path, encoding="utf-8") if utf8 else ezdxf.readfile(path)
    except MemoryError:
        raise
    except Exception as exc:  # any parse failure gets a recovery attempt
        print(f"cad-engine: DXF read failed ({type(exc).__name__}: {exc}); trying recover", file=sys.stderr)
        return _recover_dxf(path, kind, utf8)
    drop_broken_block_refs(doc)
    _restore_viewports(doc)
    return doc


@contextmanager
def _recover_as_utf8(utf8: bool):
    """``ezdxf.recover`` has no encoding argument: it takes the encoding from ``$ACADVER`` /
    ``$DWGCODEPAGE`` (``recover.detect_encoding``). For a pre-R2007 DXF in UTF-8 that function
    answers ``utf8`` while the block runs. The stock detector still reads the stream up to the header
    variables, as before: the stream is one branch of an ``itertools.tee``, and a branch left unread
    would keep every tag of the file in memory."""
    if not utf8:
        yield
        return
    from ezdxf import recover

    stock = recover.detect_encoding

    def detect_encoding(tags):
        stock(tags)
        return "utf8"

    recover.detect_encoding = detect_encoding
    try:
        yield
    finally:
        recover.detect_encoding = stock


def _recover_dxf(path: str, kind: str, utf8: bool = False) -> Drawing:
    """``ezdxf.recover`` (its audit drops broken block references too), after closing a truncated file;
    in UTF-8 when `load_dxf` decided so (`_recover_as_utf8`)."""
    from ezdxf import recover

    attempts = []
    if kind == "ascii":
        with open(path, "rb") as fp:
            repaired = repair_truncated(fp.read())
        if repaired is not None:
            attempts.append(("truncated file closed", lambda: recover.read(io.BytesIO(repaired))))
    attempts.append(("recover", lambda: recover.readfile(path)))

    last_exc: Exception | None = None
    for label, attempt in attempts:
        try:
            with _recover_as_utf8(utf8):
                doc, auditor = attempt()
        except MemoryError:
            raise
        except Exception as exc:
            print(f"cad-engine: DXF {label} failed ({type(exc).__name__}: {exc})", file=sys.stderr)
            last_exc = exc
            continue
        print(
            f"cad-engine: DXF loaded via {label}: {len(auditor.fixes)} fixes, "
            f"{len(auditor.errors)} unrecoverable errors",
            file=sys.stderr,
        )
        drop_broken_block_refs(doc)  # normally nothing left after the audit; cheap insurance
        _restore_viewports(doc)
        return doc
    raise InputError("unsupported_input", "the DXF file is damaged and cannot be read") from last_exc


def extents_mm_factor(doc: Drawing) -> float:
    """Factor from drawing units ($INSUNITS) to mm; unitless drawings count as mm."""
    from ezdxf import units

    try:
        code = int(doc.units or 0)
        return units.conversion_factor(code, units.MM) if code else 1.0
    except (ValueError, KeyError, TypeError):
        return 1.0
