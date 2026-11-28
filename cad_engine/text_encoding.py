# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Quazar Digital OÜ
"""Text encoding of DXF input (engine 1.7.2): UTF-8 in pre-R2007 DXF, PDF-safe layer names.

A DXF before R2007 (``$ACADVER`` < AC1021, or no header at all) declares its text encoding with
``$DWGCODEPAGE`` (``ANSI_1252`` …) and ezdxf decodes it so. The browser's DWG converter on the
PDFConvert site (dwgdxf 1.0.5 / ACadSharp 3.4.9) writes every DXF in UTF-8 but keeps the DWG's
version and code page, so each DWG R2000/R2004 with non-ASCII text came out garbled
(``Größe`` → ``GrÃ¶ÃŸe``). Bytes the code page does not define (``Á`` = C3 81 in cp1252) became
surrogates (``errors="surrogateescape"``), and a layer name with one failed the PDF: PyMuPDF
cannot write it as an optional-content group name (PROD 2026-11-28, ``TypeError`` in ``add_ocg``).

- `legacy_utf8`: a text DXF before R2007 whose non-ASCII bytes are all valid UTF-8 is read as
  UTF-8 (``dxfio.load_dxf``, its ``ezdxf.recover`` fallback and ``scan`` use it). Text in a real
  single-byte code page is practically never valid UTF-8, so those files keep the old path.
- `pdf_layer_name`: characters that could not be decoded (surrogates) become U+FFFD in the PDF
  layer name, whatever the file's encoding; `layer_names_replaced` counts the layers (meta
  ``layer_names_replaced``), `reset` starts the count afresh for a drawing.
"""

from __future__ import annotations

import codecs
import os
import re
import sys

#: First DXF version whose text is UTF-8 by definition (AutoCAD 2007).
UTF8_FROM_VERSION = "AC1021"
CHUNK_BYTES = 1 << 20
_SURROGATES = re.compile("[\ud800-\udfff]")
#: What a character that could not be decoded becomes in a PDF layer name.
REPLACEMENT = "\ufffd"

_legacy_cache: dict[tuple[str, int, int], bool] = {}
_safe_names: dict[str, str] = {}
_replaced: set[str] = set()

#: Whether the DXF read last was a pre-R2007 DXF read as UTF-8 (meta ``utf8_legacy_text``);
#: None until a reader decided (`decide`), reset by `reset`.
utf8_text: bool | None = None


def legacy_utf8(path: str) -> bool:
    """True when ``path`` is a text DXF before R2007 that holds non-ASCII bytes, all of them valid
    UTF-8 — the file is then read as UTF-8 instead of by ``$DWGCODEPAGE``. A multi-byte sequence
    cut off at the very end (a truncated file) does not count against it. Cached per file."""
    try:
        st = os.stat(path)
    except OSError:
        return False
    key = (os.path.abspath(path), st.st_size, st.st_mtime_ns)
    if key not in _legacy_cache:
        _legacy_cache[key] = _detect(path)
        if _legacy_cache[key]:
            print("cad-engine: pre-R2007 DXF holds UTF-8 text; read as UTF-8", file=sys.stderr)
    return _legacy_cache[key]


def _detect(path: str) -> bool:
    from cad_engine.dxfio import sniff_file

    if sniff_file(path) != "ascii":
        return False
    try:
        from ezdxf.filemanagement import dxf_file_info

        if dxf_file_info(path).version >= UTF8_FROM_VERSION:
            return False  # UTF-8 already
    except Exception:  # an unreadable header: ezdxf falls back to its defaults (cp1252)
        pass
    decoder = codecs.getincrementaldecoder("utf-8")("strict")
    non_ascii = False
    with open(path, "rb") as fp:
        while chunk := fp.read(CHUNK_BYTES):
            if chunk.isascii() and not decoder.getstate()[0]:
                continue  # nothing pending: an ASCII chunk is valid UTF-8 as it is
            non_ascii = True
            try:
                decoder.decode(chunk)  # final=False: an incomplete sequence at the end of the file is kept, not an error
            except UnicodeDecodeError:
                return False
    return non_ascii


def decide(path: str) -> bool:
    """`legacy_utf8` for a reader of ``path`` (``load_dxf``, ``scan``), recorded for the meta."""
    global utf8_text
    utf8_text = legacy_utf8(path)
    return utf8_text


def pdf_layer_name(name: str) -> str:
    """The layer name as a PDF optional-content group can hold it: surrogates (bytes the reader
    could not decode) become U+FFFD; such layers are counted for the meta."""
    safe = _safe_names.get(name)
    if safe is None:
        safe = name if name.isascii() else _SURROGATES.sub(REPLACEMENT, name)
        _safe_names[name] = safe
    if safe != name:
        _replaced.add(name.lower())
    return safe


def layer_names_replaced() -> int:
    """Layers (case-insensitive, as ezdxf names PDF layers) whose PDF name lost characters."""
    return len(_replaced)


def reset() -> None:
    """Start afresh for a drawing (``dxfio.load_dxf``): the decision and the layer-name count."""
    global utf8_text
    utf8_text = None
    _safe_names.clear()
    _replaced.clear()
