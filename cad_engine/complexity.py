# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Quazar Digital OÜ
"""How heavy a PDF page is for ``page.get_drawings()`` — counted before calling it (engine 1.3).

PyMuPDF builds every path of a page in memory in one go, and past the engine's address-space
limit it crashes in C (SIGSEGV) instead of raising ``MemoryError``. On 2026-11-10 a one-page plan
with ~760 000 vector fragments did that twice in production; with 4 GB it took two minutes only
to be refused for having over 500 000 entities. So ``probe-pdf`` and ``pdf2dxf`` count the page
first and refuse it with ``too_complex``.

The count reads the page's decompressed content streams and Form XObjects (each form times the
number of times it is drawn, nested forms included) and counts operators with a regular
expression on the bytes:

* paths — the painting operators ``S s f F f* B B* b b*``: one ``get_drawings()`` entry each;
* segments — ``l c v y re``: one ``items`` entry each.

Literal and hex strings, comments and inline images are cut out first, so their bytes are not
mistaken for operators. ``n`` (end a clipping path without painting) is not counted: such paths
are not drawings.

Since engine 1.6 the sum over all pages (paths + segments) is also reported by ``probe-pdf``
(``vector_paths`` / ``vector_segments``): the service sends a PDF whose conversion would not fit
the synchronous time budget to the background queue by it.

Since engine 1.9 a page over the limit is counted once more without its "dust" (`assess_pdf`):
single-segment strokes of zero length, shorter than the line width or shorter than 0.25 mm on the
sheet — dot hatches and shading a Windows printer driver drew dot by dot (PROD 2026-12-03: 5.6
and 7.6 million paths, 80-95 % of them dots). When the page fits without them, ``pdf2dxf`` cuts
them out of the content before ``get_drawings()`` and reports how many (``dust_removed``);
otherwise the page is refused as before. A page within the limit is never scanned.

Memory of ``get_drawings()`` measured on the servers (PyMuPDF 1.26.7, 2026-11-10): about
1.25 KB per path plus 0.37 KB per segment (100k / 200k / 400k one-segment paths: +164 / +326 /
+648 MB; 400k / 1.6M segments in ten paths: +149 / +587 MB).
"""

from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass

from cad_engine.errors import InputError

#: Bytes ``get_drawings()`` takes per path and per segment (see the module docstring).
PATH_BYTES = 1280
SEGMENT_BYTES = 380
#: The share of the engine's 2 GB address space one page may take in ``get_drawings()``: the rest
#: is the interpreter, the libraries and the DXF being built from these paths.
MAX_PAGE_BYTES = 1200 * 1024 * 1024
#: Nested forms deeper than this are not followed (real drawings use one or two levels).
MAX_FORM_DEPTH = 8

_DELIM_BEFORE = rb"(?<![^\s\[\]\(\)<>{}/%])"
_DELIM_AFTER = rb"(?=[\s\[\]\(\)<>{}/%]|$)"
# one pass for both kinds: a 40 MB content stream is read once, not twice
_OPERATOR = re.compile(_DELIM_BEFORE + rb"(f\*|B\*|b\*|re|S|s|f|F|B|b|l|c|v|y)" + _DELIM_AFTER)
_PAINT_OPS = (b"S", b"s", b"f", b"F", b"f*", b"B", b"B*", b"b", b"b*")
_SEGMENT_OPS = (b"l", b"c", b"v", b"y", b"re")
_FORM_CALL = re.compile(rb"/([^\s/\[\]\(\)<>{}%]+)\s+Do" + _DELIM_AFTER)

_ESCAPE = re.compile(rb"\\.", re.DOTALL)
_LITERAL = re.compile(rb"\([^()]*\)")
_HEX = re.compile(rb"<(?!<)[0-9A-Fa-f\s]*>")
_COMMENT = re.compile(rb"%[^\r\n]*")
_INLINE_IMAGE = re.compile(rb"(?<![^\s])BI\s.*?\sID\s.*?\sEI(?=\s|$)", re.DOTALL)


@dataclass(frozen=True)
class PageCost:
    paths: int
    segments: int

    @property
    def bytes(self) -> int:
        return self.paths * PATH_BYTES + self.segments * SEGMENT_BYTES

    def __add__(self, other: PageCost) -> PageCost:
        return PageCost(self.paths + other.paths, self.segments + other.segments)

    def __sub__(self, other: PageCost) -> PageCost:
        return PageCost(max(self.paths - other.paths, 0), max(self.segments - other.segments, 0))

    def times(self, k: int) -> PageCost:
        return PageCost(self.paths * k, self.segments * k)


def _strip(content: bytes) -> bytes:
    """Content without strings, comments and inline image data. Each pass copies the content, so
    it runs only when its opening byte is there at all (a vector-only stream has none)."""
    if b"BI" in content:
        content = _INLINE_IMAGE.sub(b" ", content)
    if b"(" in content:
        if b"\\" in content:
            content = _ESCAPE.sub(b"", content)
        # literal strings nest: peel the innermost level until none is left (a few passes in practice)
        for _ in range(16):
            stripped = _LITERAL.sub(b" ", content)
            if stripped == content:
                break
            content = stripped
    if b"<" in content:
        content = _HEX.sub(b" ", content)
    if b"%" in content:
        content = _COMMENT.sub(b" ", content)
    return content


def content_cost(content: bytes) -> tuple[PageCost, dict[bytes, int]]:
    """Paths and segments drawn by one content stream, and how often it draws each named XObject."""
    text = _strip(content)
    calls: dict[bytes, int] = {}
    for m in _FORM_CALL.finditer(text):
        calls[m.group(1)] = calls.get(m.group(1), 0) + 1
    ops = Counter(_OPERATOR.findall(text))
    return PageCost(sum(ops[o] for o in _PAINT_OPS), sum(ops[o] for o in _SEGMENT_OPS)), calls


@dataclass
class _PageForms:
    """``page_cost`` with what the dust pass needs again: reading a 285 MB content twice costs
    seconds."""

    cost: PageCost
    content_bytes: int
    #: 0 = the page, else a form's xref → {XObject name: times drawn}
    calls: dict[int, dict[bytes, int]]
    #: invoker xref (0 = the page) → {name: form xref}
    children: dict[int, dict[bytes, int]]


def _page_forms(doc, page) -> _PageForms:
    content = page.read_contents() or b""
    content_bytes = len(content)
    own, calls = content_cost(content)
    del content
    # Form XObjects of the page and of its forms: invoker xref (0 = the page) → {name: xref}
    children: dict[int, dict[bytes, int]] = {}
    for xref, name, invoker, _bbox in page.get_xobjects():
        if doc.xref_get_key(xref, "Subtype")[1] != "/Form":
            continue
        children.setdefault(invoker, {})[name.encode("latin-1", "replace")] = xref
    all_calls: dict[int, dict[bytes, int]] = {0: calls}
    memo: dict[int, PageCost] = {}

    def form_cost(xref: int, depth: int, path: frozenset[int]) -> PageCost:
        if xref in memo:
            return memo[xref]
        if depth > MAX_FORM_DEPTH or xref in path:
            return PageCost(0, 0)
        cost, form_calls = content_cost(doc.xref_stream(xref) or b"")
        all_calls[xref] = form_calls
        for name, k in form_calls.items():
            child = children.get(xref, {}).get(name)
            if child is not None:
                cost = cost + form_cost(child, depth + 1, path | {xref}).times(k)
        memo[xref] = cost
        return cost

    total = own
    for name, k in calls.items():
        xref = children.get(0, {}).get(name)
        if xref is not None:
            total = total + form_cost(xref, 1, frozenset()).times(k)
    return _PageForms(total, content_bytes, all_calls, children)


def page_cost(doc, page) -> PageCost:
    """What ``page.get_drawings()`` would build, without building it."""
    return _page_forms(doc, page).cost


def iter_page_costs(doc, budget=None):
    """``page_cost`` of every page in order, checking the budget before each page."""
    for pno in range(doc.page_count):
        if budget is not None:
            budget.check()
        yield page_cost(doc, doc[pno])


def pdf_costs(doc, budget=None) -> list[PageCost]:
    """``page_cost`` of every page: one pass over the PDF (engine 1.6)."""
    return list(iter_page_costs(doc, budget))


def total_cost(costs: list[PageCost]) -> PageCost:
    """The whole PDF: the work ``pdf2dxf`` does grows with the sum over its pages (engine 1.6)."""
    return sum(costs, PageCost(0, 0))


def check_pdf_complexity(doc, *, budget=None, max_bytes: int = MAX_PAGE_BYTES) -> list[PageCost]:
    """Refuse the PDF (``too_complex``) when any page would take more than ``max_bytes`` in
    ``get_drawings()`` even without its dust; otherwise return the cost of every page — without
    the dust for a page saved by it (`assess_pdf`) — so the caller does not count again. The
    refusal comes at the first such page, before the rest is counted. Nothing is cut."""
    return assess_pdf(doc, budget=budget, max_bytes=max_bytes).costs


# -- engine 1.9: dot dust ----------------------------------------------------------------------
#: 0.25 mm on the sheet in points: a stroke shorter than this on the page is a dot at any drawing
#: scale.
DUST_MIN_PT = 0.25 / 25.4 * 72
#: Scanner tokens between time-budget (and early-refusal) checks: about 0.3 s of the loop.
DUST_CHECK_EVERY = 100_000
#: The early refusal projects the dust of the whole content only after this share of its bytes.
DUST_PROJECT_AFTER = 0.10

# A token starts after whitespace or the end of another token, never inside a name, a string, an
# array or a comment that just opened.
_TOKEN_BEFORE = rb"(?<![^\s\]\)>}])"
_NUM = rb"([-+]?(?:\d+\.?\d*|\.\d+))"
# group 1-4: a whole single-segment stroke "x0 y0 m x1 y1 l S"; 5: q; 6: Q; 7: w; 8-13: cm.
# Literal strings (one level), comments and inline images match without a group and are skipped,
# so their bytes are not read as operators.
_DUST_TOKEN = re.compile(
    _TOKEN_BEFORE + rb"(?:" + _NUM + rb"\s+" + _NUM + rb"\s+m\s+" + _NUM + rb"\s+" + _NUM + rb"\s+l\s+S"
    + rb"|(q)|(Q)|" + _NUM + rb"\s+w|" + (_NUM + rb"\s+") * 6 + rb"cm)" + _DELIM_AFTER
    + rb"|\((?:[^()\\]|\\.)*\)|%[^\r\n]*|(?<![^\s])BI\s.*?\sID\s.*?\sEI(?=\s|$)",
    re.DOTALL,
)
_STROKE, _PUSH, _POP, _WIDTH, _CM = 4, 5, 6, 7, 13
_WHITESPACE = frozenset(b" \t\r\n\f\x00")
_TOKEN_END = frozenset(b" \t\r\n\f\x00[]()<>{}/%")
#: Path construction: a stroke after one of these continues that path.
_PATH_OPS = frozenset((b"m", b"l", b"c", b"v", b"y", b"re", b"h"))
_S = ord("S")


def _token_before(data: bytes, end: int) -> bytes:
    """The token that ends before ``end`` (b"" at the start of the content)."""
    i = end - 1
    while i >= 0 and data[i] in _WHITESPACE:
        i -= 1
    j = i
    while j >= 0 and data[j] not in _TOKEN_END:
        j -= 1
    return data[j + 1:i + 1]


class _Hopeless(Exception):
    """The dust of the content, projected from the part scanned, cannot bring the page under the
    limit: the scan stops early (design D4)."""

    def __init__(self, projected: int) -> None:
        super().__init__(projected)
        self.projected = projected


class _DustScan:
    """The dust of one content: the page's content streams in order, or one form. The state
    (line width, CTM scale, the q/Q stack) carries over from one stream to the next.

    On the page the line width starts at the PDF default 1.0 and the scale at 1, and a stroke
    shorter than 0.25 mm on the sheet is dust. In a form both are unknown (they come from where it
    is drawn): the width starts at 0, so only a ``w`` of the form itself counts, and the 0.25 mm
    rule does not apply — a form drawn enlarged would lose real lines."""

    def __init__(self, *, page: bool, budget=None, need: int = 0, total_bytes: int = 0) -> None:
        self.width = 1.0 if page else 0.0
        self.scale = 1.0
        self.min_pt = DUST_MIN_PT if page else 0.0
        self.stack: list[tuple[float, float]] = []
        self.budget = budget
        self.need = need
        self.total_bytes = total_bytes
        self.done_bytes = 0
        self.dust = 0
        self.last_builds_path = False

    def _check(self, pos: int, dust: int) -> None:
        if self.budget is not None:
            self.budget.check()
        if self.need > 0 and self.total_bytes > 0:
            done = self.done_bytes + pos
            if done >= DUST_PROJECT_AFTER * self.total_bytes:
                projected = (self.dust + dust) * self.total_bytes // done
                if projected * 2 < self.need:
                    raise _Hopeless(projected)

    def scan(self, data: bytes, *, cut: bool) -> bytearray | None:
        """Count the dust of ``data`` (one stream); with ``cut`` also return ``data`` without it."""
        out = bytearray() if cut else None
        view = memoryview(data) if cut else None
        pos = 0
        dust = 0
        width, scale, min_pt, stack = self.width, self.scale, self.min_pt, self.stack
        hypot = math.hypot
        n = 0
        check_at = DUST_CHECK_EVERY
        for m in _DUST_TOKEN.finditer(data):
            n += 1
            if n >= check_at:
                check_at += DUST_CHECK_EVERY
                self._check(m.end(), dust)
            kind = m.lastindex
            if kind == _STROKE:
                x0, y0, x1, y1 = m.group(1, 2, 3, 4)
                if x0 != x1 or y0 != y1:
                    length = hypot(float(x1) - float(x0), float(y1) - float(y0))
                    if length > 0 and length >= width and length * scale >= min_pt:
                        continue
                start = m.start()
                # a whole path: the token before it does not build a path ("S" is the usual one)
                if not (start >= 3 and data[start - 2] == _S and data[start - 1] in _WHITESPACE
                        and data[start - 3] in _TOKEN_END):
                    before = _token_before(data, start)
                    if before in _PATH_OPS or (not before and self.last_builds_path):
                        continue
                dust += 1
                if out is not None:
                    out += view[pos:start]
                    pos = m.end()
            elif kind == _WIDTH:
                width = float(m.group(_WIDTH))
            elif kind == _PUSH:
                stack.append((width, scale))
            elif kind == _POP:
                if stack:
                    width, scale = stack.pop()
            elif kind == _CM:
                a, b, c, d = (float(v) for v in m.group(8, 9, 10, 11))
                scale *= math.sqrt(abs(a * d - b * c))
        self.width, self.scale = width, scale
        self.dust += dust
        self.done_bytes += len(data)
        tail = _token_before(data, len(data))
        self.last_builds_path = tail in _PATH_OPS or (not tail and self.last_builds_path)
        if out is not None:
            out += view[pos:]
            view.release()
        return out


@dataclass(frozen=True)
class PdfComplexity:
    """`assess_pdf`: the cost of every page — without the dust for a page saved by it — and the
    dust strokes per page (forms times their insertions; 0 where the filter did not run)."""

    costs: list[PageCost]
    dust: list[int]
    filtered: bool

    @property
    def dust_removed(self) -> int | None:
        """The dust removed (or to remove) over the PDF; ``None`` when no page needed the filter."""
        return sum(self.dust) if self.filtered else None


def _too_complex(pno: int, cost: PageCost, max_bytes: int, *, dust: int = 0,
                 projected: bool = False) -> InputError:
    # Node (src/lib/cad/input-summary.ts) parses the text up to "segments": keep it as it is
    message = (f"page {pno + 1} is too complex to convert: about {cost.paths} paths and "
               f"{cost.segments} segments (limit ~{max_bytes // (1024 * 1024)} MB of drawing data per page)")
    if dust:
        rest = cost - PageCost(dust, dust)
        about = "~" if projected else ""
        note = " (projected)" if projected else ""
        message += (f"; without {about}{dust} dots{note} about {rest.paths} paths and "
                    f"{rest.segments} segments")
    return InputError("too_complex", message)


def _without_dust(doc, page, forms: _PageForms, pno: int, *, budget, max_bytes: int,
                  cut: bool) -> tuple[PageCost, int]:
    """A page over the limit: its cost without the dust of its content and of the forms it draws
    (times their insertions), and that dust. With ``cut`` the dust is removed from the document.
    Raises ``too_complex`` when the page is over the limit even without it."""
    need = -(-(forms.cost.bytes - max_bytes) // (PATH_BYTES + SEGMENT_BYTES))
    cuts: dict[int, bytearray] = {}
    memo: dict[int, int] = {}

    def form_dust(xref: int, depth: int, path: frozenset[int]) -> int:
        if xref in memo:
            return memo[xref]
        if depth > MAX_FORM_DEPTH or xref in path or xref not in forms.calls:
            return 0
        scan = _DustScan(page=False, budget=budget)
        out = scan.scan(doc.xref_stream(xref) or b"", cut=cut)
        if out is not None and scan.dust:
            cuts[xref] = out
        total = scan.dust
        for name, k in forms.calls[xref].items():
            child = forms.children.get(xref, {}).get(name)
            if child is not None:
                total += k * form_dust(child, depth + 1, path | {xref})
        memo[xref] = total
        return total

    # forms first: usually small, and their dust lowers what the page itself must give
    from_forms = 0
    for name, k in forms.calls[0].items():
        child = forms.children.get(0, {}).get(name)
        if child is not None:
            from_forms += k * form_dust(child, 1, frozenset())
    scan = _DustScan(page=True, budget=budget, need=need - from_forms, total_bytes=forms.content_bytes)
    try:
        for xref in page.get_contents():
            before = scan.dust
            out = scan.scan(doc.xref_stream(xref) or b"", cut=cut)
            if out is not None and scan.dust > before:
                cuts[xref] = out
    except _Hopeless as stop:
        raise _too_complex(pno, forms.cost, max_bytes, dust=from_forms + stop.projected,
                           projected=True) from None
    dust = from_forms + scan.dust
    cost = forms.cost - PageCost(dust, dust)
    if cost.bytes > max_bytes:
        raise _too_complex(pno, forms.cost, max_bytes, dust=dust)
    if cut:
        for xref in list(cuts):
            # not compressed: the document is only read from here on
            doc.update_stream(xref, bytes(cuts.pop(xref)), compress=False)
        # the real count of what is left (a few seconds on a cut page)
        cost = page_cost(doc, page)
        if cost.bytes > max_bytes:
            raise _too_complex(pno, forms.cost, max_bytes, dust=dust)
    return cost, dust


def assess_pdf(doc, *, budget=None, max_bytes: int = MAX_PAGE_BYTES, cut: bool = False) -> PdfComplexity:
    """The cost of every page as ``check_pdf_complexity`` (engine 1.9): a page over ``max_bytes`` is
    counted without its dust and refused only when it is over the limit even so. With ``cut`` the
    dust of such a page is removed from ``doc`` (``pdf2dxf``); without it nothing changes
    (``probe-pdf``). The refusal comes at the first such page."""
    costs: list[PageCost] = []
    dust: list[int] = []
    filtered = False
    for pno in range(doc.page_count):
        if budget is not None:
            budget.check()
        page = doc[pno]
        forms = _page_forms(doc, page)
        cost, removed = forms.cost, 0
        if cost.bytes > max_bytes:
            cost, removed = _without_dust(doc, page, forms, pno, budget=budget, max_bytes=max_bytes, cut=cut)
            filtered = True
        costs.append(cost)
        dust.append(removed)
    return PdfComplexity(costs, dust, filtered)
