# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Quazar Digital OÜ
"""A sheet viewport draws only the part of model space it shows (1.8.0).

ezdxf draws model space once for every viewport of a sheet and clips it to the viewport
afterwards (`RenderPipeline2d.draw_viewport` → `filter_vp_entities` passes every entity when no
bounding-box cache is given). A drawing with seven sheets rendered its model eight times: PROD
2026-11-30, dwg-to-pdf, 9.5 MB DXF, 78 s on TEST / ≈ 98 s on PROD → 504.

With a cache ezdxf leaves out the entities whose box lies wholly outside the viewport's window
onto model space. Two things keep the result the same as without it:

- the window is widened by ``VIEWPORT_PAD`` of its longer side (`install`): ezdxf's own box of
  text is a guess (TEXT / ATTRIB, text inside blocks);
- the box of a text entity (`text_reach`) covers the whole text at its largest character height
  around the insertion point. ezdxf takes the box of MTEXT from groups 42/43, which the browser's
  DWG converter writes hundreds of times too small, and ignores inline ``\\H`` heights.

The cache is filled once per drawing, one entity at a time (`cache_for`): an entity ezdxf raises
on gets an empty box, which ezdxf never leaves out (the safety net decides at render time), instead
of the whole viewport failing on the first such entity. The same per-entity boxes give the extents
of model space (`model_extents`), so they are measured once.

``CAD_ENGINE_VIEWPORT_CULL=0`` switches it off: no cache, every viewport draws all of model space,
as in 1.7.2.
"""

from __future__ import annotations

import os
import re
import sys
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ezdxf.document import Drawing
    from ezdxf.math import BoundingBox

ENV = "CAD_ENGINE_VIEWPORT_CULL"
#: Share of the longer side of a viewport's window it is widened by on every side. PROD file
#: 2026-11-30: 0.05 still lost an MTEXT 45 units away from a 435-unit window, 0.15 lost nothing.
VIEWPORT_PAD = 0.15
#: Width of one character in character heights, with room for wide fonts.
CHAR_WIDTH = 1.2
_HEIGHT_CODE = re.compile(r"\\H(\d*\.?\d+)(x?);", re.IGNORECASE)
_WIDTH_CODE = re.compile(r"\\W(\d*\.?\d+)(x?);", re.IGNORECASE)
TEXT_TYPES = frozenset({"TEXT", "ATTRIB", "ATTDEF", "MTEXT"})

_installed = False
_doc_id: int | None = None
_cache = None
_model_box = None


def enabled() -> bool:
    return os.environ.get(ENV, "").strip() != "0"


def install() -> None:
    """Widen the window ezdxf filters model space by (once per process). Without a cache the
    wrapper passes everything through, as ezdxf does."""
    global _installed
    if _installed:
        return
    from ezdxf.addons.drawing import pipeline

    original = pipeline.filter_vp_entities

    def filter_vp_entities(msp, limits, bbox_cache=None):
        if bbox_cache is None:
            return original(msp, limits, None)
        x0, y0, x1, y1 = limits
        pad = VIEWPORT_PAD * max(x1 - x0, y1 - y0)
        return original(msp, (x0 - pad, y0 - pad, x1 + pad, y1 + pad), bbox_cache)

    filter_vp_entities.__wrapped__ = original  # type: ignore[attr-defined]
    pipeline.filter_vp_entities = filter_vp_entities
    _installed = True


def reset() -> None:
    """A new drawing (`dxfio.load_dxf`): forget the boxes of the previous one."""
    global _doc_id, _cache, _model_box
    _doc_id = _cache = _model_box = None
    if not enabled():
        print(f"cad-engine: viewport culling off ({ENV}=0)", file=sys.stderr)


def _largest(text: str, code: re.Pattern, base: float) -> float:
    """The largest of ``base`` and the inline values of ``code`` (absolute, or ``x`` = × base)."""
    largest = base
    for value, relative in code.findall(text):
        try:
            v = float(value)
        except ValueError:
            continue
        largest = max(largest, v * base if relative else v)
    return largest


def text_reach(entity) -> float:
    """Half the side of a square around the insertion point that holds the whole text, whatever
    its alignment, rotation or inline formatting; 0 for an entity that is not text."""
    kind = entity.dxftype()
    if kind == "MTEXT":
        height = float(entity.dxf.get("char_height", 0) or 0)
        raw = entity.text or ""
        height = _largest(raw, _HEIGHT_CODE, height)
        width = max(1.0, _largest(raw, _WIDTH_CODE, 1.0))
        try:
            chars = len(entity.plain_text(split=False))
        except Exception:  # broken inline codes: count the raw text
            chars = len(raw)
    elif kind in ("TEXT", "ATTRIB", "ATTDEF"):
        height = float(entity.dxf.get("height", 0) or 0)
        width = max(1.0, float(entity.dxf.get("width", 1) or 1))
        chars = len(entity.dxf.get("text", "") or "")
    else:
        return 0.0
    return (chars + 2) * abs(height) * width * CHAR_WIDTH


def _square(entity, reach: float) -> list[tuple[float, float]]:
    point = entity.dxf.get("insert")
    if point is None or reach <= 0:
        return []
    if entity.dxftype() != "MTEXT":  # TEXT / ATTRIB / ATTDEF: the insertion point is in OCS
        try:
            point = entity.ocs().to_wcs(point)
        except Exception:
            pass
    x, y = float(point[0]), float(point[1])
    return [(x - reach, y - reach), (x + reach, y + reach)]


def _culling_box(entity, box: BoundingBox | None) -> BoundingBox:
    """ezdxf's box of the entity, grown by the reach of its text (its own, or its attributes')."""
    from ezdxf.math import BoundingBox

    if box is None or not box.has_data:
        return BoundingBox()  # unknown: ezdxf keeps it in every viewport
    grown = BoundingBox((box.extmin, box.extmax))
    if entity.dxftype() in TEXT_TYPES:
        grown.extend(_square(entity, text_reach(entity)))
    elif entity.dxftype() == "INSERT":
        for attrib in getattr(entity, "attribs", ()):
            grown.extend(_square(attrib, text_reach(attrib)))
    return grown


def _new_cache():
    """ezdxf's cache, which also keeps the box of a HATCH: it stores none for HATCH because the
    boundary paths of one hatch share its handle while ezdxf measures them, but only this module
    stores boxes here, one per model-space entity."""
    from ezdxf import bbox

    class CullCache(bbox.Cache):
        def _get_key(self, entity):
            if entity.dxftype() == "HATCH":
                key = entity.dxf.handle
                return None if key in (None, "0") else key
            return super()._get_key(entity)

    return CullCache()


def _fill(doc: Drawing) -> None:
    global _doc_id, _cache, _model_box
    from ezdxf.math import BoundingBox

    from cad_engine import entity_guard

    cache = _new_cache()
    model = BoundingBox()
    for entity in doc.modelspace():
        box = entity_guard.entity_extents(entity)
        if box is not None and box.has_data:
            model.extend((box.extmin, box.extmax))
        cache.store(entity, _culling_box(entity, box))
    _doc_id, _cache, _model_box = id(doc), cache, model


def cache_for(doc: Drawing):
    """The bounding-box cache of the drawing's model space for ``Frontend(bbox_cache=…)``, filled
    on first use; None when culling is off."""
    if not enabled():
        return None
    if _doc_id != id(doc):
        _fill(doc)
    return _cache


def model_extents(doc: Drawing) -> BoundingBox:
    """Extents of model space (as ``entity_guard.extents``), from the same per-entity boxes as
    the culling cache; measured anew when culling is off."""
    from cad_engine import entity_guard

    if not enabled():
        return entity_guard.extents(doc.modelspace())
    if _doc_id != id(doc):
        _fill(doc)
    return _model_box
