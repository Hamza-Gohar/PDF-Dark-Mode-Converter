"""Unified pikepdf vector + pypdfium2 raster PDF dark-mode converter."""

from __future__ import annotations

import copy
import io
import math
import re
from collections import OrderedDict
from dataclasses import dataclass, field, replace
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

import numpy as np
import pikepdf
import pypdfium2 as pdfium
from PIL import Image
from pikepdf import ContentStreamInlineImage, ContentStreamInstruction, Name, Operator, PdfImage

from .colors import RGB, Theme, _linear_to_srgb_scalar, ensure_contrast, get_theme, map_color, rgb_to_hex, rgb_to_oklch_scalar, wcag_contrast, wcag_luminance
from .enhancer import (
    DocumentEnhancePlan,
    PageEnhancePlan,
    PageGeometryMeta,
    _to_visual_bbox,
    _to_visual_pt,
    _visual_dims,
    analyze_document_enhancement,
    apply_outlines_to_pdf,
    inject_page_links,
)
from .images import (
    adapt_photo_pil,
    adapt_scan_or_diagram_pil,
    adapt_watermark_pil,
    analyze_watermark_image_metrics,
    classify_pil_image,
    estimate_smask_nonzero_alpha,
    has_bright_glare,
    make_pdf_image_xobject,
)
from .progress import ProgressUpdate

Matrix = Tuple[float, float, float, float, float, float]
BBox = Tuple[float, float, float, float]
Segment = Tuple[Tuple[float, float], Tuple[float, float]]
IDENTITY: Matrix = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)


def _mat_mul(m1: Matrix, m2: Matrix) -> Matrix:
    """Multiply PDF row-vector affine matrices: point @ m1 @ m2."""
    a1, b1, c1, d1, e1, f1 = m1
    a2, b2, c2, d2, e2, f2 = m2
    return (
        a1 * a2 + b1 * c2,
        a1 * b2 + b1 * d2,
        c1 * a2 + d1 * c2,
        c1 * b2 + d1 * d2,
        e1 * a2 + f1 * c2 + e2,
        e1 * b2 + f1 * d2 + f2,
    )


def _xf_pt(x: float, y: float, m: Matrix) -> Tuple[float, float]:
    a, b, c, d, e, f = m
    return (a * x + c * y + e, b * x + d * y + f)


def _xf_bbox(pts: Sequence[Tuple[float, float]], m: Matrix) -> BBox:
    if not pts:
        return (0.0, 0.0, 0.0, 0.0)
    xs: List[float] = []
    ys: List[float] = []
    for x, y in pts:
        tx, ty = _xf_pt(x, y, m)
        xs.append(tx)
        ys.append(ty)
    return (min(xs), min(ys), max(xs), max(ys))


def _intersect_bbox(b1: BBox, b2: BBox) -> BBox:
    x0 = max(b1[0], b2[0])
    y0 = max(b1[1], b2[1])
    x1 = min(b1[2], b2[2])
    y1 = min(b1[3], b2[3])
    if x1 <= x0 or y1 <= y0:
        return (x0, y0, x0, y0)
    return (x0, y0, x1, y1)


def _union_bbox(b1: BBox, b2: BBox) -> BBox:
    return (min(b1[0], b2[0]), min(b1[1], b2[1]), max(b1[2], b2[2]), max(b1[3], b2[3]))


def _bbox_area(b: BBox) -> float:
    return max(0.0, b[2] - b[0]) * max(0.0, b[3] - b[1])


def _point_in_bbox(px: float, py: float, b: BBox, tol: float = 0.5) -> bool:
    return (b[0] - tol) <= px <= (b[2] + tol) and (b[1] - tol) <= py <= (b[3] + tol)


def _norm_box(box: Sequence[Any]) -> BBox:
    vals = [float(v) for v in box]
    return (min(vals[0], vals[2]), min(vals[1], vals[3]), max(vals[0], vals[2]), max(vals[1], vals[3]))


def _get_page_boxes(page: pikepdf.Page) -> Tuple[BBox, BBox]:
    """Return (crop_bbox, union_media_crop_bbox) respecting inherited /Parent boxes."""
    media = _norm_box(page.mediabox)
    crop = _norm_box(page.cropbox)
    return crop, _union_bbox(media, crop)


def _effective_resources(page: pikepdf.Page) -> Optional[pikepdf.Dictionary]:
    """Return page /Resources, walking /Parent pages tree if inherited."""
    cur: Any = page.obj if hasattr(page, "obj") else page
    while cur is not None:
        if "/Resources" in cur:
            return cur["/Resources"]
        cur = cur.get("/Parent")
    return None


def _clone_resource_dict(res: Optional[pikepdf.Dictionary]) -> pikepdf.Dictionary:
    """Shallow-copy a /Resources dictionary and its mutable sub-dictionaries."""
    if res is None:
        return pikepdf.Dictionary()
    res_copy = copy.copy(res)
    for sub in ("/XObject", "/ExtGState", "/Shading", "/ColorSpace", "/Pattern", "/Font", "/Properties"):
        if sub in res_copy and isinstance(res_copy[sub], pikepdf.Dictionary):
            res_copy[Name(sub)] = copy.copy(res_copy[sub])
    return res_copy


def _fmt(v: float) -> float:
    return round(float(v), 5)


class _LRUCache(OrderedDict):
    """Bounded LRU cache preventing memory growth across large documents."""

    def __init__(self, maxsize: int = 32) -> None:
        super().__init__()
        self.maxsize = maxsize

    def get_item(self, key: Any) -> Any:
        if key not in self:
            return None
        self.move_to_end(key)
        return self[key]

    def put_item(self, key: Any, val: Any) -> None:
        self[key] = val
        self.move_to_end(key)
        while len(self) > self.maxsize:
            self.popitem(last=False)


@dataclass
class PaintedSurface:
    bbox: BBox
    mapped_rgb: RGB
    orig_Y: float


class _SurfaceIndex:
    """Spatial 2D grid index wrapping Z-ordered PaintedSurface records with exact reverse lookup semantics."""

    def __init__(self, initial: PaintedSurface, cell_size: float = 24.0, tol: float = 0.5) -> None:
        self._surfaces: List[PaintedSurface] = [initial]
        self._cell = cell_size
        self._tol = tol
        self._grid: Dict[Tuple[int, int], List[int]] = {}
        self._overflow: List[int] = []

    def append(self, surf: PaintedSurface) -> None:
        idx = len(self._surfaces)
        self._surfaces.append(surf)
        bx0, by0, bx1, by1 = surf.bbox
        if bx1 < bx0 or by1 < by0:
            return
        tol = self._tol
        cell = self._cell
        cx0 = math.floor((bx0 - tol) / cell)
        cy0 = math.floor((by0 - tol) / cell)
        cx1 = math.floor((bx1 + tol) / cell)
        cy1 = math.floor((by1 + tol) / cell)
        nx = cx1 - cx0 + 1
        ny = cy1 - cy0 + 1
        if nx <= 0 or ny <= 0:
            return
        if nx * ny > 128:
            self._overflow.append(idx)
            return
        grid = self._grid
        for gx in range(cx0, cx1 + 1):
            for gy in range(cy0, cy1 + 1):
                key = (gx, gy)
                bucket = grid.get(key)
                if bucket is None:
                    grid[key] = [idx]
                else:
                    bucket.append(idx)

    def __len__(self) -> int:
        return len(self._surfaces)

    def __getitem__(self, item: Any) -> Any:
        return self._surfaces[item]

    def lookup(self, px: float, py: float) -> PaintedSurface:
        gx = math.floor(px / self._cell)
        gy = math.floor(py / self._cell)
        best_idx = 0
        tol = self._tol
        surfaces = self._surfaces
        bucket = self._grid.get((gx, gy))
        if bucket:
            for idx in reversed(bucket):
                if _point_in_bbox(px, py, surfaces[idx].bbox, tol=tol):
                    best_idx = idx
                    break
        for idx in reversed(self._overflow):
            if idx <= best_idx:
                break
            if _point_in_bbox(px, py, surfaces[idx].bbox, tol=tol):
                best_idx = idx
                break
        return surfaces[best_idx]


class _BBoxIndex:
    """Spatial 2D grid index for O(1) non-watermark content overlap checks."""

    def __init__(self, cell_size: float = 24.0, tol: float = 1.0) -> None:
        self._items: List[Tuple[int, BBox]] = []
        self._cell = cell_size
        self._tol = tol
        self._grid: Dict[Tuple[int, int], List[int]] = {}
        self._overflow: List[int] = []

    def add(self, elem_id: int, bbox: BBox) -> None:
        bx0, by0, bx1, by1 = bbox
        if bx1 <= bx0 or by1 <= by0:
            return
        idx = len(self._items)
        self._items.append((elem_id, bbox))
        tol = self._tol
        cell = self._cell
        cx0 = math.floor((bx0 - tol) / cell)
        cy0 = math.floor((by0 - tol) / cell)
        cx1 = math.floor((bx1 + tol) / cell)
        cy1 = math.floor((by1 + tol) / cell)
        nx = cx1 - cx0 + 1
        ny = cy1 - cy0 + 1
        if nx <= 0 or ny <= 0:
            return
        if nx * ny > 160:
            self._overflow.append(idx)
            return
        grid = self._grid
        for gx in range(cx0, cx1 + 1):
            for gy in range(cy0, cy1 + 1):
                key = (gx, gy)
                bucket = grid.get(key)
                if bucket is None:
                    grid[key] = [idx]
                else:
                    bucket.append(idx)

    def overlaps(self, bbox: BBox, exclude_ids: set[int]) -> bool:
        bx0, by0, bx1, by1 = bbox
        if bx1 <= bx0 or by1 <= by0:
            return False
        tol = self._tol
        cell = self._cell
        cx0 = math.floor((bx0 - tol) / cell)
        cy0 = math.floor((by0 - tol) / cell)
        cx1 = math.floor((bx1 + tol) / cell)
        cy1 = math.floor((by1 + tol) / cell)

        def _hits(item_idx: int) -> bool:
            eid, ob = self._items[item_idx]
            if eid in exclude_ids:
                return False
            return not (ob[2] + tol < bx0 or bx1 + tol < ob[0] or ob[3] + tol < by0 or by1 + tol < ob[1])

        if (cx1 - cx0 + 1) * (cy1 - cy0 + 1) > 160:
            for i in range(len(self._items)):
                if _hits(i):
                    return True
            return False

        seen: set[int] = set()
        for gx in range(cx0, cx1 + 1):
            for gy in range(cy0, cy1 + 1):
                for idx in self._grid.get((gx, gy), ()):
                    if idx not in seen:
                        seen.add(idx)
                        if _hits(idx):
                            return True
        for idx in self._overflow:
            if _hits(idx):
                return True
        return False


@dataclass
class ColorSpec:
    kind: str
    n_comp: int = 3
    extra: Any = None


@dataclass
class GState:
    ctm: Matrix
    clip_bbox: BBox
    fill_cs: ColorSpec = field(default_factory=lambda: ColorSpec("DeviceGray", 1))
    stroke_cs: ColorSpec = field(default_factory=lambda: ColorSpec("DeviceGray", 1))
    raw_fill: Optional[RGB] = (0.0, 0.0, 0.0)
    raw_stroke: Optional[RGB] = (0.0, 0.0, 0.0)
    emitted_rg: Optional[RGB] = None
    emitted_RG: Optional[RGB] = None
    ca: float = 1.0
    CA: float = 1.0
    bm_alpha_cap: float = 1.0
    bm_name: Optional[str] = None
    group_alpha_mult: float = 1.0
    group_CA_mult: float = 1.0
    tr: int = 0
    line_width: float = 1.0
    font_size: float = 12.0
    tz: float = 100.0
    tl: float = 0.0
    tm: Matrix = IDENTITY
    tlm: Matrix = IDENTITY
    font_is_type3: bool = False

    def clone(self) -> "GState":
        return GState(
            ctm=self.ctm,
            clip_bbox=self.clip_bbox,
            fill_cs=self.fill_cs,
            stroke_cs=self.stroke_cs,
            raw_fill=self.raw_fill,
            raw_stroke=self.raw_stroke,
            emitted_rg=self.emitted_rg,
            emitted_RG=self.emitted_RG,
            ca=self.ca,
            CA=self.CA,
            bm_alpha_cap=self.bm_alpha_cap,
            bm_name=self.bm_name,
            group_alpha_mult=self.group_alpha_mult,
            group_CA_mult=self.group_CA_mult,
            tr=self.tr,
            line_width=self.line_width,
            font_size=self.font_size,
            tz=self.tz,
            tl=self.tl,
            tm=self.tm,
            tlm=self.tlm,
            font_is_type3=self.font_is_type3,
        )


def _cmyk_to_rgb(c: float, m: float, y: float, k: float) -> RGB:
    c = max(0.0, min(1.0, c))
    m = max(0.0, min(1.0, m))
    y = max(0.0, min(1.0, y))
    k = max(0.0, min(1.0, k))
    return ((1.0 - c) * (1.0 - k), (1.0 - m) * (1.0 - k), (1.0 - y) * (1.0 - k))


def _lab_to_srgb(L_star: float, a_star: float, b_star: float, wp: Tuple[float, float, float]) -> RGB:
    """Convert CIE L*a*b* with arbitrary WhitePoint to D65 sRGB using Bradford adaptation."""
    L_c = max(0.0, min(100.0, float(L_star)))
    fy = (L_c + 16.0) / 116.0
    fx = fy + float(a_star) / 500.0
    fz = fy - float(b_star) / 200.0
    d = 6.0 / 29.0
    d2_3 = 3.0 * d * d
    fx3 = fx * fx * fx if fx > d else d2_3 * (fx - 4.0 / 29.0)
    fy3 = fy * fy * fy if fy > d else d2_3 * (fy - 4.0 / 29.0)
    fz3 = fz * fz * fz if fz > d else d2_3 * (fz - 4.0 / 29.0)
    Xn, Yn, Zn = wp
    X, Y, Z = Xn * fx3, max(0.0, Yn * fy3), Zn * fz3

    if abs(Xn - 0.95047) > 1e-3 or abs(Yn - 1.0) > 1e-3 or abs(Zn - 1.08883) > 1e-3:
        rho = 0.8951 * X + 0.2664 * Y - 0.1614 * Z
        gam = -0.7502 * X + 1.7135 * Y + 0.0367 * Z
        bet = 0.0389 * X - 0.0685 * Y + 1.0296 * Z
        rw = 0.8951 * Xn + 0.2664 * Yn - 0.1614 * Zn
        gw = -0.7502 * Xn + 1.7135 * Yn + 0.0367 * Zn
        bw = 0.0389 * Xn - 0.0685 * Yn + 1.0296 * Zn
        # D65 cone response for (0.95047, 1.0, 1.08883)
        rho *= 0.941306 / max(abs(rw), 1e-6)
        gam *= 1.040417 / max(abs(gw), 1e-6)
        bet *= 1.089533 / max(abs(bw), 1e-6)
        X = 0.9869929 * rho - 0.1470543 * gam + 0.1599627 * bet
        Y = 0.4323053 * rho + 0.5183603 * gam + 0.0492912 * bet
        Z = -0.0085287 * rho + 0.0400428 * gam + 0.9684867 * bet

    rl = 3.2404542 * X - 1.5371385 * Y - 0.4985314 * Z
    gl = -0.9692660 * X + 1.8760108 * Y + 0.0415560 * Z
    bl = 0.0556434 * X - 0.2040259 * Y + 1.0572252 * Z
    return (_linear_to_srgb_scalar(rl), _linear_to_srgb_scalar(gl), _linear_to_srgb_scalar(bl))


def _tokenize_ps_calc(raw: str) -> List[Any]:
    """Parse PostScript FunctionType 4 body into flat tokens & nested list procedures."""
    tokens: List[Any] = []
    i, n = 0, len(raw)
    while i < n:
        ch = raw[i]
        if ch.isspace():
            i += 1
        elif ch == "%":
            while i < n and raw[i] not in "\r\n":
                i += 1
        elif ch in "{}":
            tokens.append(ch)
            i += 1
        else:
            j = i
            while j < n and (not raw[j].isspace()) and raw[j] not in "{}%":
                j += 1
            tokens.append(raw[i:j])
            i = j

    def parse_seq(idx: int) -> Tuple[List[Any], int]:
        seq: List[Any] = []
        while idx < len(tokens):
            tok = tokens[idx]
            if tok == "}":
                return seq, idx + 1
            if tok == "{":
                sub, idx = parse_seq(idx + 1)
                seq.append(sub)
            else:
                seq.append(tok)
                idx += 1
        return seq, idx

    top, _ = parse_seq(0)
    if len(top) == 1 and isinstance(top[0], list):
        return top[0]
    return top


def _eval_ps_calc(fn_stream: pikepdf.Stream, inputs: List[float], range_arr: List[float]) -> Optional[List[float]]:
    """Evaluate bounded RPN stack ops for ISO 32000 PDF FunctionType 4."""
    try:
        raw = bytes(fn_stream.read_bytes()).decode("latin1", errors="ignore")
        ops = _tokenize_ps_calc(raw)
    except Exception:
        return None
    stk: List[Any] = list(inputs)
    steps = [0]

    def run_seq(seq: List[Any]) -> None:
        for tok in seq:
            steps[0] += 1
            if steps[0] > 20000:
                raise RuntimeError("ps step limit")
            if isinstance(tok, list):
                stk.append(tok)
                continue
            if tok == "true":
                stk.append(True)
                continue
            if tok == "false":
                stk.append(False)
                continue
            try:
                stk.append(int(tok) if ("." not in tok and "e" not in tok and "E" not in tok) else float(tok))
                continue
            except ValueError:
                pass
            if tok == "dup":
                stk.append(stk[-1])
            elif tok == "exch":
                b, a = stk.pop(), stk.pop()
                stk.extend([b, a])
            elif tok == "pop":
                stk.pop()
            elif tok == "copy":
                k = int(stk.pop())
                if k > 0:
                    stk.extend(stk[-k:])
            elif tok == "index":
                k = int(stk.pop())
                stk.append(stk[-(k + 1)])
            elif tok == "roll":
                j = int(stk.pop())
                n_r = int(stk.pop())
                if n_r > 0:
                    slice_ = stk[-n_r:]
                    j_mod = j % n_r
                    stk[-n_r:] = slice_[-j_mod:] + slice_[:-j_mod] if j_mod else slice_
            elif tok == "add":
                b, a = stk.pop(), stk.pop()
                stk.append(a + b)
            elif tok == "sub":
                b, a = stk.pop(), stk.pop()
                stk.append(a - b)
            elif tok == "mul":
                b, a = stk.pop(), stk.pop()
                stk.append(a * b)
            elif tok == "div":
                b, a = float(stk.pop()), float(stk.pop())
                stk.append(a / b if abs(b) > 1e-12 else 0.0)
            elif tok == "idiv":
                b, a = int(stk.pop()), int(stk.pop())
                stk.append(int(a / b) if b != 0 else 0)
            elif tok == "mod":
                b, a = int(stk.pop()), int(stk.pop())
                stk.append(a % b if b != 0 else 0)
            elif tok == "neg":
                stk.append(-stk.pop())
            elif tok == "abs":
                stk.append(abs(stk.pop()))
            elif tok == "ceiling":
                stk.append(float(math.ceil(float(stk.pop()))))
            elif tok == "floor":
                stk.append(float(math.floor(float(stk.pop()))))
            elif tok == "round":
                stk.append(float(math.floor(float(stk.pop()) + 0.5)))
            elif tok == "truncate":
                stk.append(float(math.trunc(float(stk.pop()))))
            elif tok == "sqrt":
                stk.append(math.sqrt(max(0.0, float(stk.pop()))))
            elif tok == "exp":
                b, a = float(stk.pop()), float(stk.pop())
                stk.append(math.pow(max(0.0, a), b) if a < 0 and b % 1 != 0 else math.pow(a, b))
            elif tok == "ln":
                stk.append(math.log(max(1e-12, float(stk.pop()))))
            elif tok == "log":
                stk.append(math.log10(max(1e-12, float(stk.pop()))))
            elif tok == "sin":
                stk.append(math.sin(math.radians(float(stk.pop()))))
            elif tok == "cos":
                stk.append(math.cos(math.radians(float(stk.pop()))))
            elif tok == "atan":
                den, num = float(stk.pop()), float(stk.pop())
                stk.append(math.degrees(math.atan2(num, den)) % 360.0)
            elif tok == "min":
                b, a = stk.pop(), stk.pop()
                stk.append(min(a, b))
            elif tok == "max":
                b, a = stk.pop(), stk.pop()
                stk.append(max(a, b))
            elif tok == "cvi":
                stk.append(int(float(stk.pop())))
            elif tok == "cvr":
                stk.append(float(stk.pop()))
            elif tok == "and":
                b, a = stk.pop(), stk.pop()
                stk.append((a and b) if isinstance(a, bool) else (int(a) & int(b)))
            elif tok == "or":
                b, a = stk.pop(), stk.pop()
                stk.append((a or b) if isinstance(a, bool) else (int(a) | int(b)))
            elif tok == "xor":
                b, a = stk.pop(), stk.pop()
                stk.append((bool(a) ^ bool(b)) if isinstance(a, bool) else (int(a) ^ int(b)))
            elif tok == "not":
                a = stk.pop()
                stk.append((not a) if isinstance(a, bool) else (~int(a)))
            elif tok == "eq":
                b, a = stk.pop(), stk.pop()
                stk.append(a == b)
            elif tok == "ne":
                b, a = stk.pop(), stk.pop()
                stk.append(a != b)
            elif tok == "gt":
                b, a = stk.pop(), stk.pop()
                stk.append(a > b)
            elif tok == "ge":
                b, a = stk.pop(), stk.pop()
                stk.append(a >= b)
            elif tok == "lt":
                b, a = stk.pop(), stk.pop()
                stk.append(a < b)
            elif tok == "le":
                b, a = stk.pop(), stk.pop()
                stk.append(a <= b)
            elif tok == "if":
                proc, cond = stk.pop(), stk.pop()
                if cond and isinstance(proc, list):
                    run_seq(proc)
            elif tok == "ifelse":
                proc_f, proc_t, cond = stk.pop(), stk.pop(), stk.pop()
                chosen = proc_t if cond else proc_f
                if isinstance(chosen, list):
                    run_seq(chosen)
            else:
                raise ValueError(f"Unsupported PS op {tok}")

    try:
        run_seq(ops)
        n_out = len(range_arr) // 2 if len(range_arr) >= 2 else len(stk)
        if len(stk) < n_out or n_out == 0:
            return None
        res = [float(x) for x in stk[-n_out:]]
        if len(range_arr) >= 2 * n_out:
            res = [max(range_arr[2 * i], min(range_arr[2 * i + 1], res[i])) for i in range(n_out)]
        return res
    except Exception:
        return None


def _eval_pdf_function(fn_obj: Any, raw_inputs: Sequence[float], depth: int = 0) -> Optional[List[float]]:
    """Evaluate PDF FunctionTypes 0 (sampled), 2 (exponential), 3 (stitching), and 4 (PS calculator)."""
    if depth > 8 or not isinstance(fn_obj, (pikepdf.Dictionary, pikepdf.Stream)):
        return None
    ftype = int(fn_obj.get("/FunctionType", -1))
    domain = [float(x) for x in fn_obj.get("/Domain", [0.0, 1.0])]
    m_in = max(1, len(domain) // 2)
    inputs: List[float] = []
    for i in range(m_in):
        v = float(raw_inputs[i]) if i < len(raw_inputs) else 0.0
        d0, d1 = domain[2 * i], domain[2 * i + 1]
        if d0 > d1:
            d0, d1 = d1, d0
        inputs.append(max(d0, min(d1, v)))
    range_arr = [float(x) for x in fn_obj.get("/Range", [])]

    if ftype == 2:
        c0 = [float(x) for x in fn_obj.get("/C0", [0.0])]
        c1 = [float(x) for x in fn_obj.get("/C1", [1.0])]
        n_exp = float(fn_obj.get("/N", 1.0))
        x = inputs[0]
        xp = 0.0 if (x == 0.0 and n_exp > 0.0) else math.pow(max(0.0, x), n_exp)
        n_out = max(len(c0), len(c1))
        out = [(c0[i] if i < len(c0) else 0.0) + xp * ((c1[i] if i < len(c1) else 1.0) - (c0[i] if i < len(c0) else 0.0)) for i in range(n_out)]
        if len(range_arr) >= 2 * len(out):
            out = [max(range_arr[2 * i], min(range_arr[2 * i + 1], out[i])) for i in range(len(out))]
        return out

    if ftype == 3:
        fns = fn_obj.get("/Functions")
        bounds = [float(x) for x in fn_obj.get("/Bounds", [])]
        encode = [float(x) for x in fn_obj.get("/Encode", [])]
        if not isinstance(fns, pikepdf.Array) or len(fns) == 0:
            return None
        d0, d1 = domain[0], domain[1]
        x = inputs[0]
        k = len(fns) - 1
        for i, b in enumerate(bounds):
            if x < b:
                k = i
                break
        seg_lo = d0 if k == 0 else bounds[k - 1]
        seg_hi = d1 if k >= len(bounds) else bounds[k]
        enc_lo = encode[2 * k] if 2 * k + 1 < len(encode) else 0.0
        enc_hi = encode[2 * k + 1] if 2 * k + 1 < len(encode) else 1.0
        span = seg_hi - seg_lo
        sub_x = enc_lo + ((x - seg_lo) / span) * (enc_hi - enc_lo) if abs(span) > 1e-12 else enc_lo
        out = _eval_pdf_function(fns[k], [sub_x], depth + 1)
        if out is not None and len(range_arr) >= 2 * len(out):
            out = [max(range_arr[2 * i], min(range_arr[2 * i + 1], out[i])) for i in range(len(out))]
        return out

    if ftype == 0 and isinstance(fn_obj, pikepdf.Stream):
        sizes = [max(1, int(s)) for s in fn_obj.get("/Size", [])]
        bps = int(fn_obj.get("/BitsPerSample", 8))
        if not sizes or bps not in (1, 2, 4, 8, 12, 16, 24, 32):
            return None
        n_out = len(range_arr) // 2
        if n_out <= 0:
            return None
        total_grid = 1
        for s in sizes:
            total_grid *= s
        if total_grid * n_out > 2_000_000:
            return None
        encode = [float(x) for x in fn_obj.get("/Encode", [])]
        decode = [float(x) for x in fn_obj.get("/Decode", range_arr)]
        try:
            raw_bytes = bytes(fn_obj.read_bytes())
        except Exception:
            return None

        coords: List[float] = []
        for i in range(min(m_in, len(sizes))):
            d0, d1 = domain[2 * i], domain[2 * i + 1]
            e0 = encode[2 * i] if 2 * i + 1 < len(encode) else 0.0
            e1 = encode[2 * i + 1] if 2 * i + 1 < len(encode) else float(sizes[i] - 1)
            span = d1 - d0
            pos = e0 + ((inputs[i] - d0) / span) * (e1 - e0) if abs(span) > 1e-12 else e0
            coords.append(max(0.0, min(float(sizes[i] - 1), pos)))

        max_sample = float((1 << bps) - 1)

        def read_sample(sample_idx: int) -> float:
            bit_off = sample_idx * bps
            byte_off = bit_off >> 3
            shift = bit_off & 7
            needed = (shift + bps + 7) >> 3
            if byte_off + needed > len(raw_bytes):
                return 0.0
            acc = 0
            for b_i in range(needed):
                acc = (acc << 8) | raw_bytes[byte_off + b_i]
            drop_low = (needed << 3) - shift - bps
            return float((acc >> drop_low) & ((1 << bps) - 1)) / max_sample

        def read_vec(idxs: Sequence[int]) -> List[float]:
            flat = 0
            stride = 1
            for dim_i, sz in enumerate(sizes):
                flat += idxs[dim_i] * stride
                stride *= sz
            base_s = flat * n_out
            return [read_sample(base_s + j) for j in range(n_out)]

        dims = len(coords)
        if dims <= 4:
            lo_idx = [min(sizes[i] - 1, max(0, int(math.floor(coords[i])))) for i in range(dims)]
            hi_idx = [min(sizes[i] - 1, lo_idx[i] + 1) for i in range(dims)]
            frac = [coords[i] - lo_idx[i] for i in range(dims)]
            accum = [0.0] * n_out
            for corner in range(1 << dims):
                w = 1.0
                c_idx = []
                for d_i in range(dims):
                    use_hi = bool((corner >> d_i) & 1)
                    w *= frac[d_i] if use_hi else (1.0 - frac[d_i])
                    c_idx.append(hi_idx[d_i] if use_hi else lo_idx[d_i])
                if w == 0.0:
                    continue
                v = read_vec(c_idx)
                for j in range(n_out):
                    accum[j] += w * v[j]
        else:
            nearest = [min(sizes[i] - 1, max(0, int(round(coords[i])))) for i in range(dims)]
            accum = read_vec(nearest)

        out = []
        for j in range(n_out):
            dec0 = decode[2 * j] if 2 * j + 1 < len(decode) else 0.0
            dec1 = decode[2 * j + 1] if 2 * j + 1 < len(decode) else 1.0
            val = dec0 + accum[j] * (dec1 - dec0)
            if 2 * j + 1 < len(range_arr):
                val = max(range_arr[2 * j], min(range_arr[2 * j + 1], val))
            out.append(val)
        return out

    if ftype == 4 and isinstance(fn_obj, pikepdf.Stream):
        return _eval_ps_calc(fn_obj, inputs, range_arr)

    return None


def _resolve_colorspace(cs_obj: Any, resources: Optional[pikepdf.Dictionary]) -> ColorSpec:
    """Resolve a PDF ColorSpace name or array into a simplified ColorSpec."""
    if isinstance(cs_obj, pikepdf.Name):
        s = str(cs_obj)
        if s in ("/DeviceGray", "/G"):
            return ColorSpec("DeviceGray", 1)
        if s in ("/DeviceRGB", "/RGB"):
            return ColorSpec("DeviceRGB", 3)
        if s in ("/DeviceCMYK", "/CMYK"):
            return ColorSpec("DeviceCMYK", 4)
        if s == "/Pattern":
            return ColorSpec("Pattern", 0)
        if resources and "/ColorSpace" in resources and cs_obj in resources["/ColorSpace"]:
            return _resolve_colorspace(resources["/ColorSpace"][cs_obj], resources)
        return ColorSpec("DeviceRGB", 3)

    if isinstance(cs_obj, pikepdf.Array) and len(cs_obj) >= 1:
        family = str(cs_obj[0])
        if family in ("/DeviceGray", "/CalGray"):
            gamma = 1.0
            if family == "/CalGray" and len(cs_obj) > 1 and isinstance(cs_obj[1], pikepdf.Dictionary):
                gamma = float(cs_obj[1].get("/Gamma", 1.0))
            return ColorSpec("CalGray", 1, gamma)
        if family in ("/DeviceRGB", "/CalRGB"):
            return ColorSpec("DeviceRGB", 3)
        if family == "/DeviceCMYK":
            return ColorSpec("DeviceCMYK", 4)
        if family == "/ICCBased" and len(cs_obj) > 1:
            icc_stream = cs_obj[1]
            n = int(icc_stream.get("/N", 3))
            if n == 1:
                return ColorSpec("DeviceGray", 1)
            if n == 4:
                return ColorSpec("DeviceCMYK", 4)
            return ColorSpec("DeviceRGB", 3)
        if family == "/Indexed" and len(cs_obj) >= 4:
            base = _resolve_colorspace(cs_obj[1], resources)
            hival = int(cs_obj[2])
            raw_lut = cs_obj[3]
            lut_bytes = bytes(raw_lut.read_bytes()) if isinstance(raw_lut, pikepdf.Stream) else bytes(raw_lut)
            return ColorSpec("Indexed", 1, (base, hival, lut_bytes))
        if family == "/Separation" and len(cs_obj) >= 4:
            colorant = str(cs_obj[1])
            if colorant == "/None":
                return ColorSpec("None", 1)
            if colorant == "/All":
                return ColorSpec("SeparationAll", 1)
            alt = _resolve_colorspace(cs_obj[2], resources)
            return ColorSpec("Separation", 1, (alt, cs_obj[3]))
        if family == "/DeviceN" and len(cs_obj) >= 4:
            names = [str(n) for n in cs_obj[1]] if isinstance(cs_obj[1], pikepdf.Array) else []
            n_comp = max(1, len(names))
            if names and all(n == "/None" for n in names):
                return ColorSpec("None", n_comp)
            alt = _resolve_colorspace(cs_obj[2], resources)
            return ColorSpec("DeviceN", n_comp, (alt, cs_obj[3]))
        if family == "/Pattern":
            return ColorSpec("Pattern", 0)
        if family == "/Lab":
            wp = (0.95047, 1.0, 1.08883)
            rng = (-100.0, 100.0, -100.0, 100.0)
            if len(cs_obj) > 1 and isinstance(cs_obj[1], pikepdf.Dictionary):
                d = cs_obj[1]
                if "/WhitePoint" in d and len(d["/WhitePoint"]) >= 3:
                    wp_v = [float(x) for x in d["/WhitePoint"][:3]]
                    wp = (wp_v[0], wp_v[1], wp_v[2])
                if "/Range" in d and len(d["/Range"]) >= 4:
                    r_v = [float(x) for x in d["/Range"][:4]]
                    rng = (r_v[0], r_v[1], r_v[2], r_v[3])
            return ColorSpec("Lab", 3, (wp, rng))

    return ColorSpec("DeviceRGB", 3)


def _eval_color_operands(cs: ColorSpec, operands: Sequence[Any]) -> Optional[RGB]:
    """Evaluate PDF color component operands under ColorSpec to normalized sRGB [0, 1]."""
    nums = [float(x) for x in operands if isinstance(x, (int, float, Decimal))]
    if cs.kind in ("None", "Pattern"):
        return None
    if cs.kind == "DeviceGray":
        g = max(0.0, min(1.0, nums[-1])) if nums else 0.0
        return (g, g, g)
    if cs.kind == "CalGray":
        g = max(0.0, min(1.0, nums[-1])) if nums else 0.0
        g_lin = math.pow(g, float(cs.extra or 1.0))
        return (g_lin, g_lin, g_lin)
    if cs.kind == "DeviceRGB":
        if len(nums) >= 3:
            return tuple(max(0.0, min(1.0, c)) for c in nums[-3:])  # type: ignore
        return (0.0, 0.0, 0.0)
    if cs.kind == "DeviceCMYK":
        if len(nums) >= 4:
            return _cmyk_to_rgb(nums[-4], nums[-3], nums[-2], nums[-1])
        return (0.0, 0.0, 0.0)
    if cs.kind == "SeparationAll":
        t = max(0.0, min(1.0, nums[-1])) if nums else 1.0
        v = 1.0 - t
        return (v, v, v)
    if cs.kind == "Separation":
        alt, tint_fn = cs.extra
        t = max(0.0, min(1.0, nums[-1])) if nums else 1.0
        vals = _eval_pdf_function(tint_fn, [t])
        if vals is not None:
            return _eval_color_operands(alt, vals)
        if alt.kind == "DeviceCMYK":
            return _cmyk_to_rgb(0.0, 0.0, 0.0, t)
        v = 1.0 - t
        return (v, v, v)
    if cs.kind == "DeviceN":
        alt, tint_fn = cs.extra
        n_c = max(1, cs.n_comp)
        comp = nums[-n_c:] if len(nums) >= n_c else [0.0] * (n_c - len(nums)) + nums
        vals = _eval_pdf_function(tint_fn, comp)
        if vals is not None:
            return _eval_color_operands(alt, vals)
        # Fallback average ink density if tint function unparseable
        mean_t = sum(max(0.0, min(1.0, c)) for c in comp) / float(max(1, len(comp)))
        v = 1.0 - mean_t
        return (v, v, v)
    if cs.kind == "Indexed":
        base, hival, lut_bytes = cs.extra
        idx = max(0, min(hival, int(round(nums[-1])) if nums else 0))
        stride = max(1, base.n_comp)
        start = idx * stride
        if start + stride <= len(lut_bytes):
            if base.kind == "Lab" and stride >= 3 and base.extra is not None:
                _, rng = base.extra
                L_s = (lut_bytes[start] / 255.0) * 100.0
                a_s = rng[0] + (lut_bytes[start + 1] / 255.0) * (rng[1] - rng[0])
                b_s = rng[2] + (lut_bytes[start + 2] / 255.0) * (rng[3] - rng[2])
                return _eval_color_operands(base, [L_s, a_s, b_s])
            comp = [lut_bytes[start + i] / 255.0 for i in range(stride)]
            return _eval_color_operands(base, comp)
        return (0.0, 0.0, 0.0)
    if cs.kind == "Lab" and len(nums) >= 3:
        wp = cs.extra[0] if cs.extra is not None else (0.95047, 1.0, 1.08883)
        return _lab_to_srgb(nums[-3], nums[-2], nums[-1], wp)
    return (0.0, 0.0, 0.0)


@dataclass
class PageAnalysis:
    is_already_dark: bool
    has_unsupported_complex: bool
    visible_text_ops: int
    total_path_ops: int
    max_single_img_coverage: float
    crop: BBox = (0.0, 0.0, 612.0, 792.0)
    rotate: int = 0
    has_styled_card_surface: bool = False
    existing_rule_bboxes: List[BBox] = field(default_factory=list)
    existing_obstacle_bboxes: List[BBox] = field(default_factory=list)
    existing_link_rects: List[BBox] = field(default_factory=list)
    dark_fg_bbox_keys: set = field(default_factory=set)
    photo_placements: List[Tuple[pikepdf.Stream, Optional[pikepdf.Dictionary], BBox, bool, bool, bool]] = field(default_factory=list)


@dataclass
class _WmBdcSpan:
    container_key: Any
    start_idx: int
    end_idx: int
    min_q_depth: int
    entry_q_depth: int
    exit_q_depth: int
    clip_leaked: bool
    ocg_objgens: set = field(default_factory=set)

    @property
    def balanced(self) -> bool:
        return (self.min_q_depth >= self.entry_q_depth) and (self.exit_q_depth == self.entry_q_depth) and (not self.clip_leaked)


@dataclass
class _WmImagePlacement:
    container_key: Any
    inst_idx: int
    og: Any
    page_idx: int
    vbbox: BBox
    cov: float
    in_center: bool
    eff_ca: float
    eff_bm: Optional[str]
    is_mask: bool
    mask_fill_rgb: Optional[RGB]
    surf_orig_y: float
    in_layer1: bool
    elem_id: int
    res_name: Any


@dataclass
class _WmFormPlacement:
    container_key: Any
    inst_idx: int
    og: Any
    child_ck: Any
    page_idx: int
    xobj: pikepdf.Stream
    painted_vbbox: BBox
    area: float
    in_center: bool
    eff_ca: float
    eff_CA: float
    has_opaque_fills: bool
    has_strokes: bool
    min_orig_y: float
    has_diagonal_text: bool
    all_images_wm: bool
    inner_eff_ca_max: float
    in_layer1: bool
    elem_id: int
    inner_content_ids: set = field(default_factory=set)
    res_name: Any = None


@dataclass
class _WmTextCluster:
    container_key: Any
    inst_indices: List[int]
    adv_1000_list: List[float]
    page_idx: int
    vbbox: BBox
    eff_fs: float
    cos_t: float
    sin_t: float
    is_diagonal: bool
    eff_ca: float
    orig_rgb: RGB
    orig_y: float
    surf_orig_y: float
    surf_mapped_rgb: RGB
    payload_key: str
    char_count: int
    tr: int
    in_layer1: bool
    elem_id: int


@dataclass
class _WmPathItem:
    container_key: Any
    start_idx: int
    end_idx: int
    page_idx: int
    vbbox: BBox
    area: float
    explicit_ca: float
    explicit_CA: float
    bm_name: Optional[str]
    fill_rgb: RGB
    orig_y: float
    surf_orig_y: float
    surf_mapped_rgb: RGB
    curve_count: int
    line_count: int
    subpath_count: int
    is_stroke_only: bool
    is_rotated_thin_rect: bool
    subpath_records: Tuple[Tuple[float, float, int, int], ...]
    elem_id: int
    has_stroke: bool = False


_PATH_OPS_AND_PAINT = frozenset({
    "m", "l", "c", "v", "y", "re", "h",
    "f", "F", "f*", "B", "B*", "b", "b*", "S", "s",
})


def _pca_line_metrics(points: Sequence[Tuple[float, float]]) -> Tuple[float, float, float]:
    """Return (explained_ratio, folded_angle_deg_0_90, ortho_rms_norm) via 2D PCA."""
    n = len(points)
    if n < 3:
        return (0.0, 0.0, 1.0)
    mx = sum(p[0] for p in points) / n
    my = sum(p[1] for p in points) / n
    sxx = 0.0
    syy = 0.0
    sxy = 0.0
    for px, py in points:
        dx = px - mx
        dy = py - my
        sxx += dx * dx
        syy += dy * dy
        sxy += dx * dy
    sxx /= n
    syy /= n
    sxy /= n
    trace = sxx + syy
    if trace <= 1e-9:
        return (0.0, 0.0, 1.0)
    disc = math.sqrt(max(0.0, (sxx - syy) ** 2 + 4.0 * sxy * sxy))
    l1 = 0.5 * (trace + disc)
    l2 = max(0.0, 0.5 * (trace - disc))
    explained = l1 / trace
    ortho_norm = math.sqrt(l2) / max(math.sqrt(l1), 1e-6)
    ang_rad = 0.5 * math.atan2(2.0 * sxy, sxx - syy)
    ang_deg = abs(math.degrees(ang_rad))
    if ang_deg > 90.0:
        ang_deg = 180.0 - ang_deg
    return (explained, ang_deg, ortho_norm)


@dataclass
class _WmPlan:
    do_strip_keys: set = field(default_factory=set)
    text_strip_keys: set = field(default_factory=set)
    text_adv_map: Dict[Tuple[Any, int], float] = field(default_factory=dict)
    text_cluster_count_by_container: Dict[Any, int] = field(default_factory=dict)
    path_strip_spans_by_container: Dict[Any, List[Tuple[int, int]]] = field(default_factory=dict)
    path_cluster_count_by_container: Dict[Any, int] = field(default_factory=dict)
    bdc_spans_by_container: Dict[Any, List[_WmBdcSpan]] = field(default_factory=dict)
    kept_form_calls: Dict[Tuple[Any, int], Tuple[pikepdf.Stream, Any, Any]] = field(default_factory=dict)
    annot_remove_by_page: Dict[int, set] = field(default_factory=dict)
    annot_count_by_page: Dict[int, int] = field(default_factory=dict)
    removed_ocg_objgens: set = field(default_factory=set)
    total_targets: int = 0


_WM_OC_NAME_RE = re.compile(r"\bwatermarks?\b", re.IGNORECASE)
_WM_STAMP_RE = re.compile(
    r"\b(draft|confidential|watermark|do[\s_-]?not[\s_-]?copy|sample|experimental|void|expired|top[\s_-]?secret|copy)\b",
    re.IGNORECASE,
)


class DarkModeConverter:
    """Converts PDF pages to eye-friendly dark mode using pikepdf + pypdfium2."""

    def __init__(
        self,
        theme_name: str = "warm-charcoal",
        mode: str = "auto",
        watermarks: str = "dim",
        raster_dpi: int = 220,
        enhance: str = "auto",
    ) -> None:
        if mode not in ("auto", "vector", "raster"):
            raise ValueError(f"Unknown conversion mode '{mode}'. Choose from: auto, vector, raster")
        if watermarks not in ("dim", "keep-original", "remove"):
            raise ValueError(f"Unknown watermarks mode '{watermarks}'. Choose from: dim, keep-original, remove")
        if enhance not in ("auto", "always", "off"):
            raise ValueError(f"Unknown enhance mode '{enhance}'. Choose from: auto, always, off")
        self.theme: Theme = get_theme(theme_name)
        self.mode = mode
        self.watermarks = watermarks
        self.raster_dpi = raster_dpi
        self.enhance = enhance
        self._watermark_objgens: set = set()
        self._ocg_info: Tuple[str, set, set] = ("/ON", set(), set())
        self._image_cache = _LRUCache(maxsize=32)
        self._form_cache = _LRUCache(maxsize=32)
        self._gs_cache: Dict[Any, pikepdf.Dictionary] = {}
        self._shading_cache: Dict[Any, Tuple[pikepdf.Dictionary, RGB, float]] = {}
        self._pattern_cache: Dict[Any, Tuple[pikepdf.Dictionary, RGB, float]] = {}
        self._wm_img_metrics_cache: Dict[Any, Tuple[float, float, float, float, float]] = {}
        self._wm_smask_alpha_cache: Dict[Any, float] = {}
        self._wm_font_meta_cache: Dict[Any, Tuple[bool, Optional[Dict[int, float]], float, Dict[int, str]]] = {}
        self._inline_counter = 0

    def _reset_caches(self) -> None:
        self._watermark_objgens.clear()
        self._ocg_info = ("/ON", set(), set())
        self._image_cache.clear()
        self._form_cache.clear()
        self._gs_cache.clear()
        self._shading_cache.clear()
        self._pattern_cache.clear()
        self._wm_img_metrics_cache.clear()
        self._wm_smask_alpha_cache.clear()
        self._wm_font_meta_cache.clear()
        self._inline_counter = 0

    @staticmethod
    def _build_ocg_context(pdf: pikepdf.Pdf) -> Tuple[str, set, set]:
        """Parse /OCProperties /D (/BaseState, /ON, /OFF) from catalog."""
        try:
            ocp = pdf.Root.get("/OCProperties")
            if not isinstance(ocp, pikepdf.Dictionary):
                return ("/ON", set(), set())
            d_dict = ocp.get("/D")
            if not isinstance(d_dict, pikepdf.Dictionary):
                return ("/ON", set(), set())
            base_state = str(d_dict.get("/BaseState", "/ON"))
            on_ogs = {obj.objgen for obj in d_dict.get("/ON", []) if isinstance(obj, pikepdf.Object)}
            off_ogs = {obj.objgen for obj in d_dict.get("/OFF", []) if isinstance(obj, pikepdf.Object)}
            return (base_state, on_ogs, off_ogs)
        except Exception:
            return ("/ON", set(), set())

    def _is_oc_hidden(self, oc_obj: Any) -> bool:
        """Return True iff an /OCG or /OCMD dictionary evaluates to hidden in default view state."""
        if not isinstance(oc_obj, pikepdf.Dictionary):
            return False
        base_state, on_ogs, off_ogs = self._ocg_info

        def ocg_on(g: Any) -> bool:
            if not isinstance(g, pikepdf.Object):
                return True
            og = g.objgen
            if og in off_ogs:
                return False
            if og in on_ogs:
                return True
            return base_state != "/OFF"

        if oc_obj.get("/Type") == Name.OCMD:
            ocgs_raw = oc_obj.get("/OCGs")
            if isinstance(ocgs_raw, pikepdf.Dictionary):
                ocgs = [ocgs_raw]
            elif isinstance(ocgs_raw, pikepdf.Array):
                ocgs = [g for g in ocgs_raw if isinstance(g, pikepdf.Dictionary)]
            else:
                return False
            if not ocgs:
                return False
            policy = str(oc_obj.get("/P", "/AnyOn"))
            states = [ocg_on(g) for g in ocgs]
            if policy == "/AllOn":
                return not all(states)
            if policy == "/AnyOff":
                return not any(not s for s in states)
            if policy == "/AllOff":
                return not all(not s for s in states)
            return not any(states)  # /AnyOn default

        return not ocg_on(oc_obj)

    @staticmethod
    def _normalize_image_filters(xobj: pikepdf.Stream) -> List[Tuple[str, Optional[pikepdf.Dictionary]]]:
        """Return [(filter_name, decode_parms_or_None), ...] normalizing scalar and array /Filter + /DecodeParms."""
        flt = xobj.get("/Filter")
        parms = xobj.get("/DecodeParms")
        if flt is None:
            return []
        if isinstance(flt, pikepdf.Name):
            p0 = parms if isinstance(parms, pikepdf.Dictionary) else (
                parms[0] if isinstance(parms, pikepdf.Array) and len(parms) > 0 and isinstance(parms[0], pikepdf.Dictionary) else None
            )
            return [(str(flt), p0)]
        if isinstance(flt, pikepdf.Array):
            out: List[Tuple[str, Optional[pikepdf.Dictionary]]] = []
            for idx, f in enumerate(flt):
                p_i: Optional[pikepdf.Dictionary] = None
                if isinstance(parms, pikepdf.Array) and idx < len(parms) and isinstance(parms[idx], pikepdf.Dictionary):
                    p_i = parms[idx]
                elif isinstance(parms, pikepdf.Dictionary) and idx == 0:
                    p_i = parms
                out.append((str(f), p_i))
            return out
        return []

    @classmethod
    def _needs_pdfium_decode(cls, xobj: pikepdf.Stream) -> bool:
        """Return True for compression filters/flags where PdfImage misses codecs or alpha (JBIG2, CCITT Group 3 / EOB=false, JPX SMaskInData)."""
        for fname, dparms in cls._normalize_image_filters(xobj):
            if fname == "/JBIG2Decode":
                return True
            if fname == "/CCITTFaxDecode":
                if dparms is None:
                    return True
                try:
                    k_val = int(dparms.get("/K", 0))
                except Exception:
                    k_val = 0
                if k_val >= 0 or dparms.get("/EndOfBlock") is False:
                    return True
            if fname == "/JPXDecode" and int(xobj.get("/SMaskInData", 0)) > 0:
                return True
        return False

    @staticmethod
    def _decode_xobject_via_pdfium(
        xobj: pikepdf.Stream,
        owner_resources: Optional[pikepdf.Dictionary] = None,
        max_dim: Optional[int] = None,
    ) -> Optional[Image.Image]:
        """Render a single Image XObject in isolation via pypdfium2 (bypassing pikepdf unsupported filters)."""
        try:
            w = max(1, int(xobj.get("/Width", 1)))
            h = max(1, int(xobj.get("/Height", 1)))
            with pikepdf.Pdf.new() as tmp:
                tp = tmp.add_blank_page(page_size=(w, h))
                xclone = tmp.copy_foreign(xobj)
                # Strip separate /SMask so base layer decodes cleanly without alpha premultiplication loss;
                # _decode_image_xobject_pil decodes and attaches separate /SMask afterwards.
                if "/SMask" in xclone:
                    del xclone["/SMask"]
                res_dict = pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im=tmp.make_indirect(xclone)))
                if isinstance(owner_resources, pikepdf.Dictionary) and isinstance(
                    owner_resources.get("/ColorSpace"), pikepdf.Dictionary
                ):
                    cs_sub = pikepdf.Dictionary()
                    for k, v in owner_resources["/ColorSpace"].items():
                        try:
                            cs_sub[k] = tmp.copy_foreign(v) if isinstance(v, pikepdf.Object) and v.is_indirect else v
                        except Exception:
                            pass
                    if len(cs_sub) > 0:
                        res_dict[Name.ColorSpace] = cs_sub
                tp[Name.Resources] = res_dict
                tp[Name.Contents] = tmp.make_stream(f"q {w} 0 0 {h} 0 0 cm /Im Do Q".encode("ascii"))
                buf = io.BytesIO()
                tmp.save(buf)

            doc = pdfium.PdfDocument(buf.getvalue())
            try:
                limit_dim = float(max_dim) if max_dim is not None else 6000.0
                scale = min(1.0, limit_dim / float(max(w, h)))
                bm = doc[0].render(scale=scale, fill_color=(0, 0, 0, 0))
                ren = bm.to_pil()
                bm.close()
            finally:
                doc.close()

            if ren.mode != "RGBA":
                ren = ren.convert("RGBA")
            a_min, a_max = ren.getchannel("A").getextrema()
            if a_max == 0:
                return None

            has_embedded_alpha = (
                int(xobj.get("/SMaskInData", 0)) > 0
                or ("/Mask" in xobj)
                or bool(xobj.get("/ImageMask", False))
            )
            if has_embedded_alpha and a_min <= 253:
                return ren

            rgb_out = ren.convert("RGB")
            bpc = int(xobj.get("/BitsPerComponent", 8))
            cs_obj = xobj.get("/ColorSpace")
            is_gray_cs = cs_obj == Name.DeviceGray or (
                isinstance(cs_obj, pikepdf.Array) and len(cs_obj) >= 2 and cs_obj[1] == Name.DeviceGray
            )
            if bpc == 1 and (is_gray_cs or cs_obj is None):
                return rgb_out.convert("L").point(lambda p: 255 if p >= 128 else 0, mode="1")
            return rgb_out
        except Exception:
            return None

    def _decode_image_xobject_pil(
        self,
        xobj: pikepdf.Stream,
        owner_resources: Optional[pikepdf.Dictionary] = None,
        _depth: int = 0,
        max_dim: Optional[int] = None,
    ) -> Optional[Image.Image]:
        """Decode Image XObject to PIL.Image safely, routing JBIG2/CCITT EOB=false/JPX SMaskInData & decode errors to PDFium."""
        if _depth > 2 or not isinstance(xobj, pikepdf.Stream):
            return None

        use_pdfium = self._needs_pdfium_decode(xobj)
        smask_obj = xobj.get("/SMask")
        if not use_pdfium and isinstance(smask_obj, pikepdf.Stream) and self._needs_pdfium_decode(smask_obj):
            use_pdfium = True

        if not use_pdfium:
            try:
                return PdfImage(xobj).as_pil_image()
            except Exception:
                pass

        base_pil = self._decode_xobject_via_pdfium(xobj, owner_resources, max_dim=max_dim)
        if base_pil is None:
            return None

        if isinstance(smask_obj, pikepdf.Stream):
            sm_pil = self._decode_image_xobject_pil(smask_obj, owner_resources, _depth=_depth + 1, max_dim=max_dim)
            if sm_pil is not None:
                sm_l = sm_pil.convert("L")
                if sm_l.size != base_pil.size:
                    sm_l = sm_l.resize(base_pil.size, Image.Resampling.BILINEAR)
                rgba = base_pil.convert("RGBA")
                rgba.putalpha(sm_l)
                return rgba
        return base_pil

    def convert(
        self,
        input_path: Path,
        output_path: Path,
        password: Optional[str] = None,
        progress_callback: Optional[Callable[[ProgressUpdate], None]] = None,
    ) -> Dict[str, Any]:
        """Convert input_path PDF and write atomically to output_path."""
        self._reset_caches()
        tmp_path = output_path.with_suffix(".tmp.pdf")
        wm_tmp_path: Optional[Path] = None
        stats: Dict[str, Any] = {
            "pages": 0,
            "vector_pages": 0,
            "raster_pages": 0,
            "skipped_dark": 0,
            "watermarks_dimmed": 0,
            "watermarks_removed": 0,
            "pages_enhanced": 0,
            "outlines_added": 0,
            "links_added": 0,
            "stripped_encryption": False,
        }
        pdfium_doc: Optional[pdfium.PdfDocument] = None

        try:
            open_kwargs: Dict[str, Any] = {}
            if password is not None:
                open_kwargs["password"] = password

            with pikepdf.open(input_path, **open_kwargs) as pdf:
                total_pages = len(pdf.pages)
                if total_pages == 0:
                    raise ValueError("Input PDF contains 0 pages.")
                stats["pages"] = total_pages
                stats["stripped_encryption"] = bool(pdf.is_encrypted)
                self._ocg_info = self._build_ocg_context(pdf)

                if self.watermarks == "dim" and self.mode != "raster":
                    if progress_callback is not None:
                        progress_callback(ProgressUpdate("Scanning watermarks", 0, None))
                    self._prescan_watermarks(pdf)
                    stats["watermarks_dimmed"] = len(self._watermark_objgens)
                elif self.watermarks == "remove":
                    if progress_callback is not None:
                        progress_callback(ProgressUpdate("Scanning watermarks", 0, None))
                    wm_plan = self._prescan_watermarks_remove(pdf, progress_callback=progress_callback)
                    if wm_plan.total_targets > 0:
                        removed_count = self._strip_pdf_watermarks(pdf, wm_plan, progress_callback=progress_callback)
                        stats["watermarks_removed"] = removed_count
                        if removed_count > 0:
                            try:
                                pdf.remove_unreferenced_resources()
                            except Exception:
                                pass

                analyses = [self._analyze_page(page, idx) for idx, page in enumerate(pdf.pages)]
                all_dark = all(a.is_already_dark for a in analyses)
                need_pdfium = (not all_dark) and (
                    self.enhance != "off"
                    or self.mode == "raster"
                    or (self.mode == "auto" and any(a.has_unsupported_complex and not a.is_already_dark for a in analyses))
                )

                pdfium_src_path = str(input_path)
                pdfium_pw = password
                if need_pdfium and stats["watermarks_removed"] > 0:
                    wm_tmp_path = output_path.with_suffix(".wmstrip.tmp.pdf")
                    pdf.save(wm_tmp_path, compress_streams=True, object_stream_mode=pikepdf.ObjectStreamMode.preserve)
                    pdfium_src_path = str(wm_tmp_path)
                    pdfium_pw = None

                enhance_plan = DocumentEnhancePlan(False, False, False, "disabled")
                if self.enhance != "off" and not all_dark:
                    try:
                        pdfium_doc = pdfium.PdfDocument(pdfium_src_path, password=pdfium_pw)
                    except Exception:
                        pdfium_doc = None
                    if pdfium_doc is not None:
                        metas = [
                            PageGeometryMeta(
                                page_idx=idx,
                                is_already_dark=a.is_already_dark,
                                crop=a.crop,
                                rotate=a.rotate,
                                max_single_img_coverage=a.max_single_img_coverage,
                                has_styled_card_surface=a.has_styled_card_surface,
                                existing_rule_bboxes=a.existing_rule_bboxes,
                                existing_obstacle_bboxes=a.existing_obstacle_bboxes,
                                existing_link_rects=a.existing_link_rects,
                            )
                            for idx, a in enumerate(analyses)
                        ]
                        enhance_plan = analyze_document_enhancement(
                            pdf=pdf,
                            pdfium_doc=pdfium_doc,
                            metas=metas,
                            enhance_mode=self.enhance,
                            progress_callback=progress_callback,
                        )

                if progress_callback is not None:
                    progress_callback(ProgressUpdate("Converting", 0, total_pages))

                for page_idx, page in enumerate(pdf.pages):
                    analysis = analyses[page_idx]
                    page_plan = enhance_plan.pages.get(page_idx)
                    if self.mode == "raster":
                        if analysis.is_already_dark:
                            stats["skipped_dark"] += 1
                        else:
                            if pdfium_doc is None:
                                pdfium_doc = pdfium.PdfDocument(pdfium_src_path, password=pdfium_pw)
                            self._convert_page_via_raster(pdf, page, pdfium_doc, page_idx, analysis)
                            stats["raster_pages"] += 1
                            if page_plan and page_plan.links:
                                r_links = (
                                    [
                                        replace(
                                            lt,
                                            rect=_to_visual_bbox(lt.rect, analysis.crop, analysis.rotate),
                                            dest_top=None if lt.dest_page_idx == page_idx else lt.dest_top,
                                            dest_fit=True if lt.dest_page_idx == page_idx else lt.dest_fit,
                                        )
                                        for lt in page_plan.links
                                    ]
                                    if analysis.rotate != 0
                                    else page_plan.links
                                )
                                stats["links_added"] += inject_page_links(
                                    pdf, page, r_links, is_raster_rotated=False
                                )
                    else:
                        if analysis.is_already_dark:
                            stats["skipped_dark"] += 1
                        elif self.mode == "auto" and analysis.has_unsupported_complex:
                            if pdfium_doc is None:
                                pdfium_doc = pdfium.PdfDocument(pdfium_src_path, password=pdfium_pw)
                            self._convert_page_via_raster(pdf, page, pdfium_doc, page_idx, analysis)
                            stats["raster_pages"] += 1
                            if page_plan and page_plan.links:
                                r_links = (
                                    [
                                        replace(
                                            lt,
                                            rect=_to_visual_bbox(lt.rect, analysis.crop, analysis.rotate),
                                            dest_top=None if lt.dest_page_idx == page_idx else lt.dest_top,
                                            dest_fit=True if lt.dest_page_idx == page_idx else lt.dest_fit,
                                        )
                                        for lt in page_plan.links
                                    ]
                                    if analysis.rotate != 0
                                    else page_plan.links
                                )
                                stats["links_added"] += inject_page_links(
                                    pdf, page, r_links, is_raster_rotated=False
                                )
                        else:
                            self._convert_vector_page(
                                pdf,
                                page,
                                page_idx,
                                page_plan,
                                dark_fg_bbox_keys=analysis.dark_fg_bbox_keys,
                            )
                            stats["vector_pages"] += 1
                            if page_plan:
                                if page_plan.apply_visual and (
                                    page_plan.headings or any(l.draw_underline or l.tint_run for l in page_plan.links)
                                ):
                                    stats["pages_enhanced"] += 1
                                if page_plan.links:
                                    stats["links_added"] += inject_page_links(
                                        pdf, page, page_plan.links, is_raster_rotated=False
                                    )

                    if progress_callback is not None:
                        progress_callback(ProgressUpdate("Converting", page_idx + 1, total_pages))

                acro = pdf.Root.get("/AcroForm")
                if isinstance(acro, pikepdf.Dictionary) and "/DA" in acro:
                    try:
                        new_acro_da = self._adapt_da_bytes(
                            pdf, bytes(acro["/DA"]), self.theme.bg, 1.0
                        )
                        if new_acro_da is not None:
                            acro[Name.DA] = pikepdf.String(new_acro_da)
                    except Exception:
                        pass

                if enhance_plan.apply_outlines and enhance_plan.outline_items:
                    stats["outlines_added"] = apply_outlines_to_pdf(pdf, enhance_plan.outline_items)

                if self.watermarks == "remove" and stats["watermarks_removed"] > 0:
                    try:
                        pdf.remove_unreferenced_resources()
                    except Exception:
                        pass

                if progress_callback is not None:
                    progress_callback(ProgressUpdate("Saving PDF", 0, None))
                pdf.save(tmp_path, compress_streams=True, object_stream_mode=pikepdf.ObjectStreamMode.generate)

            tmp_path.replace(output_path)
            return stats
        finally:
            if pdfium_doc is not None:
                pdfium_doc.close()
            for p_tmp in (wm_tmp_path, tmp_path):
                if p_tmp is not None and p_tmp.exists():
                    try:
                        p_tmp.unlink()
                    except OSError:
                        pass
            self._reset_caches()

    def _prescan_watermarks(self, pdf: pikepdf.Pdf) -> None:
        """Identify watermark Image XObjects across pages & Form XObjects without false-positive logos."""
        num_pages = len(pdf.pages)
        img_pages: Dict[Any, set] = {}
        low_alpha_objs: set = set()
        central_large_objs: set = set()

        def scan_stream(insts: List[Any], res: Optional[pikepdf.Dictionary], p_idx: int, crop: BBox, crop_area: float, visited: set) -> None:
            xobjs = res.get("/XObject") if res else None
            extgs = res.get("/ExtGState") if res else None
            if not xobjs:
                return
            ctm_stack: List[Matrix] = []
            ca_stack: List[float] = []
            ctm = IDENTITY
            cur_ca = 1.0

            for inst in insts:
                if isinstance(inst, ContentStreamInlineImage):
                    continue
                op = str(inst.operator)
                args = inst.operands
                if op == "q":
                    ctm_stack.append(ctm)
                    ca_stack.append(cur_ca)
                elif op == "Q" and ctm_stack:
                    ctm = ctm_stack.pop()
                    cur_ca = ca_stack.pop()
                elif op == "cm" and len(args) == 6:
                    ctm = _mat_mul(tuple(float(v) for v in args), ctm)  # type: ignore
                elif op == "gs" and args and extgs and args[0] in extgs:
                    gs_dict = extgs[args[0]]
                    if "/ca" in gs_dict:
                        cur_ca = float(gs_dict["/ca"])
                elif op == "Do" and args and args[0] in xobjs:
                    xobj = xobjs[args[0]]
                    sub = xobj.get("/Subtype")
                    if sub == Name.Image:
                        og = xobj.objgen
                        img_pages.setdefault(og, set()).add(p_idx)
                        if cur_ca <= 0.25:
                            low_alpha_objs.add(og)
                        bbox = _xf_bbox([(0, 0), (1, 0), (0, 1), (1, 1)], ctm)
                        frac = _bbox_area(_intersect_bbox(bbox, crop)) / crop_area
                        cy = 0.5 * (bbox[1] + bbox[3])
                        in_center = (crop[1] + 0.14 * (crop[3] - crop[1])) <= cy <= (crop[3] - 0.14 * (crop[3] - crop[1]))
                        if frac >= 0.15 and in_center:
                            central_large_objs.add(og)
                        if "/SMask" in xobj and og not in low_alpha_objs:
                            try:
                                sm_raw = self._decode_image_xobject_pil(xobj["/SMask"], res)
                                if sm_raw is not None:
                                    sm_pil = sm_raw.convert("L")
                                    arr = np.asarray(sm_pil, dtype=np.float32) / 255.0
                                    nz = arr[arr > 0.02]
                                    if nz.size > 0 and float(np.mean(nz)) <= 0.35:
                                        low_alpha_objs.add(og)
                            except Exception:
                                pass
                    elif sub == Name.Form and xobj.objgen not in visited:
                        visited.add(xobj.objgen)
                        try:
                            f_res = xobj.get("/Resources") or res
                            f_insts = pikepdf.parse_content_stream(xobj)
                            scan_stream(f_insts, f_res, p_idx, crop, crop_area, visited)
                        except Exception:
                            pass
                        visited.discard(xobj.objgen)

        for p_idx, page in enumerate(pdf.pages):
            crop, _ = _get_page_boxes(page)
            crop_area = max(1.0, _bbox_area(crop))
            try:
                insts = pikepdf.parse_content_stream(page)
            except Exception:
                continue
            scan_stream(insts, _effective_resources(page), p_idx, crop, crop_area, set())

        for og in low_alpha_objs:
            self._watermark_objgens.add(og)
        if num_pages >= 3:
            for og, pages_set in img_pages.items():
                if len(pages_set) >= max(3, int(math.ceil(0.5 * num_pages))) and og in central_large_objs:
                    self._watermark_objgens.add(og)

    @staticmethod
    def _in_center_visual(vbbox: BBox, vis_w: float, vis_h: float) -> bool:
        if vis_w <= 0.0 or vis_h <= 0.0:
            return False
        cx = 0.5 * (vbbox[0] + vbbox[2])
        cy = 0.5 * (vbbox[1] + vbbox[3])
        return (0.15 * vis_w <= cx <= 0.85 * vis_w) and (0.14 * vis_h <= cy <= 0.86 * vis_h)

    def _is_ap_stream_pale_or_translucent(
        self, ap_stream: pikepdf.Stream, fallback_resources: Optional[pikepdf.Dictionary], _depth: int = 0
    ) -> bool:
        """Inspect a /Stamp /AP /N stream to check if its painted appearance is pale (Y>=0.40) or translucent (ca<=0.45)."""
        if _depth > 3:
            return False
        try:
            insts = pikepdf.parse_content_stream(ap_stream)
        except Exception:
            return False
        ap_res = ap_stream.get("/Resources") or fallback_resources
        extgs = ap_res.get("/ExtGState") if ap_res else None
        xobjs = ap_res.get("/XObject") if ap_res else None
        state = GState(ctm=IDENTITY, clip_bbox=(-1e6, -1e6, 1e6, 1e6))
        stack: List[GState] = []
        fmeta = [(False, None, 0.52, {})]
        fkey = [""]
        saw_pale_or_translucent = False
        saw_opaque_dark = False
        for inst in insts:
            if isinstance(inst, ContentStreamInlineImage):
                continue
            op = str(inst.operator)
            args = inst.operands
            if self._apply_nonpaint_state_op(op, args, state, stack, ap_res, fallback_resources, extgs, fmeta, fkey):
                continue
            if op in ("f", "F", "f*", "S", "s", "B", "B*", "b", "b*", "Tj", "TJ", "'", '"'):
                col = state.raw_stroke if op in ("S", "s") else state.raw_fill
                ca_v = min(state.CA if op in ("S", "s") else state.ca, state.bm_alpha_cap)
                oy = wcag_luminance(col) if col is not None else 0.0
                if ca_v <= 0.45 or oy >= 0.40:
                    saw_pale_or_translucent = True
                else:
                    saw_opaque_dark = True
            elif op == "Do" and args and xobjs and args[0] in xobjs:
                xo = xobjs[args[0]]
                if isinstance(xo, pikepdf.Stream) and xo.get("/Subtype") == Name.Image:
                    ca_v = min(state.ca, state.bm_alpha_cap)
                    sm_a = self._get_smask_alpha_mean(xo, ap_res)
                    p02_l, _, _, _, img_a = self._get_wm_image_metrics(xo, ap_res)
                    if ca_v <= 0.45 or min(sm_a, img_a) <= 0.45 or p02_l >= 0.40:
                        saw_pale_or_translucent = True
                    else:
                        saw_opaque_dark = True
                elif isinstance(xo, pikepdf.Stream) and xo.get("/Subtype") == Name.Form:
                    if self._is_ap_stream_pale_or_translucent(xo, ap_res, _depth=_depth + 1):
                        saw_pale_or_translucent = True
                    else:
                        saw_opaque_dark = True
        return saw_pale_or_translucent and not saw_opaque_dark

    @classmethod
    def _is_ocg_watermark(cls, oc_obj: Any, visited: Optional[set] = None) -> bool:
        """Return True iff an /OCG or /OCMD explicitly identifies a watermark layer."""
        if not isinstance(oc_obj, pikepdf.Dictionary):
            return False
        if visited is None:
            visited = set()
        og = oc_obj.objgen
        if og != (0, 0):
            if og in visited:
                return False
            visited.add(og)

        if oc_obj.get("/Type") == Name.OCMD:
            policy = str(oc_obj.get("/P", "/AnyOn"))
            if policy in ("/AllOff", "/AnyOff"):
                return False
            ve = oc_obj.get("/VE")
            if isinstance(ve, pikepdf.Array) and len(ve) >= 1:
                if str(ve[0]) == "/Not":
                    return False
                sub_ocgs = [item for item in ve[1:] if isinstance(item, pikepdf.Dictionary)]
                return bool(sub_ocgs) and all(cls._is_ocg_watermark(g, visited) for g in sub_ocgs)
            ocgs_raw = oc_obj.get("/OCGs")
            if isinstance(ocgs_raw, pikepdf.Dictionary):
                ocgs = [ocgs_raw]
            elif isinstance(ocgs_raw, pikepdf.Array):
                ocgs = [g for g in ocgs_raw if isinstance(g, pikepdf.Dictionary)]
            else:
                return False
            return bool(ocgs) and all(cls._is_ocg_watermark(g, visited) for g in ocgs)

        oc_name = str(oc_obj.get("/Name", ""))
        if oc_name and _WM_OC_NAME_RE.search(oc_name):
            return True
        usage = oc_obj.get("/Usage")
        if isinstance(usage, pikepdf.Dictionary):
            for key in ("/CreatorInfo", "/PageElement"):
                sub = usage.get(key)
                if isinstance(sub, pikepdf.Dictionary) and sub.get("/Subtype") == Name("/Watermark"):
                    return True
        return False

    @classmethod
    def _collect_ocg_objgens(cls, oc_obj: Any, out: set) -> None:
        if not isinstance(oc_obj, pikepdf.Dictionary):
            return
        if oc_obj.get("/Type") == Name.OCMD:
            ocgs_raw = oc_obj.get("/OCGs")
            if isinstance(ocgs_raw, pikepdf.Dictionary) and ocgs_raw.objgen != (0, 0):
                out.add(ocgs_raw.objgen)
            elif isinstance(ocgs_raw, pikepdf.Array):
                for g in ocgs_raw:
                    if isinstance(g, pikepdf.Dictionary) and g.objgen != (0, 0):
                        out.add(g.objgen)
        elif oc_obj.objgen != (0, 0):
            out.add(oc_obj.objgen)

    @classmethod
    def _is_xobj_explicit_watermark(cls, xobj: pikepdf.Stream) -> bool:
        if xobj.get("/Subtype2") == Name("/Watermark"):
            return True
        pi = xobj.get("/PieceInfo")
        if isinstance(pi, pikepdf.Dictionary):
            adbe = pi.get("/ADBE_CompoundType")
            if isinstance(adbe, pikepdf.Dictionary) and adbe.get("/Private") == Name("/Watermark"):
                return True
        oc = xobj.get("/OC")
        if oc is not None and cls._is_ocg_watermark(oc):
            return True
        return False

    @classmethod
    def _is_bdc_explicit_watermark(
        cls, op: str, args: Sequence[Any], props_map: Optional[pikepdf.Dictionary]
    ) -> Tuple[bool, set]:
        ocgs: set = set()
        if not args:
            return False, ocgs
        tag = args[0]
        if tag == Name("/Watermark"):
            return True, ocgs
        if op == "BMC" or len(args) < 2:
            return False, ocgs
        prop_raw = args[1]
        prop_dict = (
            prop_raw
            if isinstance(prop_raw, pikepdf.Dictionary)
            else (props_map.get(prop_raw) if props_map and isinstance(prop_raw, pikepdf.Name) else None)
        )
        if not isinstance(prop_dict, pikepdf.Dictionary):
            return False, ocgs
        if tag == Name("/Artifact") and prop_dict.get("/Subtype") == Name("/Watermark"):
            return True, ocgs
        if tag == Name("/OC") and cls._is_ocg_watermark(prop_dict):
            cls._collect_ocg_objgens(prop_dict, ocgs)
            return True, ocgs
        return False, ocgs

    @staticmethod
    def _parse_tounicode_cmap(font_obj: pikepdf.Dictionary) -> Dict[int, str]:
        tu = font_obj.get("/ToUnicode")
        if not isinstance(tu, pikepdf.Stream):
            return {}
        try:
            raw_bytes = bytes(tu.read_bytes())
        except Exception:
            return {}
        if len(raw_bytes) > 262_144:
            return {}
        text = raw_bytes.decode("latin1", errors="ignore")
        cmap: Dict[int, str] = {}

        def _hex_to_str(hx: str) -> str:
            if len(hx) % 2 != 0:
                hx = "0" + hx
            try:
                b = bytes.fromhex(hx)
                if len(b) >= 2 and len(b) % 2 == 0:
                    return b.decode("utf-16-be", errors="ignore")
                return b.decode("latin1", errors="ignore")
            except Exception:
                return ""

        for blk in re.findall(r"beginbfchar\s*(.*?)\s*endbfchar", text, flags=re.S):
            for src_h, dst_h in re.findall(r"<([0-9a-fA-F]+)>\s*<([0-9a-fA-F]+)>", blk):
                if len(cmap) >= 4096:
                    break
                try:
                    cmap[int(src_h, 16)] = _hex_to_str(dst_h)
                except ValueError:
                    pass

        for blk in re.findall(r"beginbfrange\s*(.*?)\s*endbfrange", text, flags=re.S):
            for s_h, e_h, d_h in re.findall(r"<([0-9a-fA-F]+)>\s*<([0-9a-fA-F]+)>\s*<([0-9a-fA-F]+)>", blk):
                try:
                    s_i = int(s_h, 16)
                    e_i = int(e_h, 16)
                    d_i = int(d_h, 16)
                    for off in range(min(256, max(0, e_i - s_i + 1))):
                        if len(cmap) >= 4096:
                            break
                        cmap[s_i + off] = chr(d_i + off)
                except Exception:
                    pass
        return cmap

    def _get_font_wm_meta(
        self, fname: Any, resources: Optional[pikepdf.Dictionary], parent_resources: Optional[pikepdf.Dictionary]
    ) -> Tuple[bool, Optional[Dict[int, float]], float, Dict[int, str]]:
        fobj: Optional[pikepdf.Dictionary] = None
        for src in (resources, parent_resources):
            if src and "/Font" in src and isinstance(src["/Font"], pikepdf.Dictionary) and fname in src["/Font"]:
                cand = src["/Font"][fname]
                if isinstance(cand, pikepdf.Dictionary):
                    fobj = cand
                    break
        if fobj is None:
            return (False, None, 0.52, {})

        og = fobj.objgen
        if og != (0, 0) and og in self._wm_font_meta_cache:
            return self._wm_font_meta_cache[og]

        enc = str(fobj.get("/Encoding", ""))
        is_2byte = (fobj.get("/Subtype") == Name.Type0) or (enc in ("/Identity-H", "/Identity-V"))
        def_w = float(fobj.get("/DW", 600.0 if is_2byte else 520.0)) / 1000.0
        widths: Optional[Dict[int, float]] = None
        if "/Widths" in fobj and "/FirstChar" in fobj:
            try:
                fc = int(fobj["/FirstChar"])
                w_arr = fobj["/Widths"]
                if isinstance(w_arr, pikepdf.Array):
                    widths = {fc + idx: float(val) / 1000.0 for idx, val in enumerate(w_arr)}
            except Exception:
                widths = None
        cmap = self._parse_tounicode_cmap(fobj)
        meta = (is_2byte, widths, max(0.20, min(1.2, def_w)), cmap)
        if og != (0, 0):
            self._wm_font_meta_cache[og] = meta
        return meta

    @staticmethod
    def _decode_text_op_wm(
        op: str,
        args: Sequence[Any],
        font_meta: Tuple[bool, Optional[Dict[int, float]], float, Dict[int, str]],
        font_size: float,
        tz: float,
        font_key: str,
    ) -> Tuple[float, float, int, str]:
        is_2byte, widths, def_w, cmap = font_meta
        raw_chunks: List[bytes] = []
        tj_adjust_1000 = 0.0

        if op in ("Tj", "'") and args and isinstance(args[0], pikepdf.String):
            raw_chunks.append(bytes(args[0]))
        elif op == '"' and len(args) >= 3 and isinstance(args[2], pikepdf.String):
            raw_chunks.append(bytes(args[2]))
        elif op == "TJ" and args and isinstance(args[0], pikepdf.Array):
            for el in args[0]:
                if isinstance(el, pikepdf.String):
                    raw_chunks.append(bytes(el))
                elif isinstance(el, (int, float, Decimal)):
                    tj_adjust_1000 += float(el)

        adv_1000 = -tj_adjust_1000
        decoded_parts: List[str] = []
        n_glyphs = 0
        raw_all = b"".join(raw_chunks)

        for chunk in raw_chunks:
            if is_2byte and len(chunk) >= 2:
                step = 2
                for i in range(0, len(chunk) - 1, step):
                    code = (chunk[i] << 8) | chunk[i + 1]
                    n_glyphs += 1
                    adv_1000 += (widths.get(code, def_w) if widths else def_w) * 1000.0
                    if code in cmap:
                        decoded_parts.append(cmap[code])
                    elif 32 <= code <= 126:
                        decoded_parts.append(chr(code))
            else:
                for b in chunk:
                    n_glyphs += 1
                    adv_1000 += (widths.get(b, def_w) if widths else def_w) * 1000.0
                    if b in cmap:
                        decoded_parts.append(cmap[b])
                    elif 32 <= b <= 126 or b in (9, 10, 13):
                        decoded_parts.append(chr(b))

        decoded = "".join(decoded_parts)
        norm = re.sub(r"\s+", " ", decoded).strip()
        non_ws_chars = len(re.sub(r"\s+", "", decoded))
        char_count = non_ws_chars if non_ws_chars > 0 else n_glyphs
        payload_key = norm if norm else f"cid:{font_key}:{raw_all.hex()}"
        adv_user = max(0.0, adv_1000) * 0.001 * abs(font_size) * (tz / 100.0)
        return adv_user, adv_1000, char_count, payload_key

    def _get_wm_image_metrics(
        self, xobj: pikepdf.Stream, owner_resources: Optional[pikepdf.Dictionary]
    ) -> Tuple[float, float, float, float, float]:
        og = xobj.objgen
        if og != (0, 0) and og in self._wm_img_metrics_cache:
            return self._wm_img_metrics_cache[og]
        pil_img = self._decode_image_xobject_pil(xobj, owner_resources, max_dim=256)
        if pil_img is None:
            res = (0.0, 0.0, 0.0, 0.0, 1.0)
        else:
            res = analyze_watermark_image_metrics(pil_img)
        if og != (0, 0):
            self._wm_img_metrics_cache[og] = res
        return res

    def _get_smask_alpha_mean(
        self, xobj: pikepdf.Stream, owner_resources: Optional[pikepdf.Dictionary]
    ) -> float:
        if "/SMask" not in xobj:
            return 1.0
        sm_obj = xobj.get("/SMask")
        if not isinstance(sm_obj, pikepdf.Stream):
            return 1.0
        og = sm_obj.objgen
        if og != (0, 0) and og in self._wm_smask_alpha_cache:
            return self._wm_smask_alpha_cache[og]
        mean_a = 1.0
        try:
            sm_pil = self._decode_image_xobject_pil(sm_obj, owner_resources, max_dim=256)
            if sm_pil is not None:
                mean_a = estimate_smask_nonzero_alpha(sm_pil)
        except Exception:
            mean_a = 1.0
        if og != (0, 0):
            self._wm_smask_alpha_cache[og] = mean_a
        return mean_a

    def _apply_nonpaint_state_op(
        self,
        op: str,
        args: Sequence[Any],
        state: GState,
        stack: List[GState],
        resources: Optional[pikepdf.Dictionary],
        parent_resources: Optional[pikepdf.Dictionary],
        extgs_map: Optional[pikepdf.Dictionary],
        font_meta_ref: List[Any],
        font_key_ref: List[str],
    ) -> bool:
        """Apply shared PDF non-painting graphics/text state operators; returns True if handled."""
        if op == "q":
            stack.append(state.clone())
            return True
        if op == "Q":
            if stack:
                prev = stack.pop()
                # Preserve mutable fields on caller's GState reference
                state.__dict__.update(prev.__dict__)
            return True
        if op == "cm" and len(args) == 6:
            m = tuple(float(v) for v in args)
            state.ctm = _mat_mul(m, state.ctm)  # type: ignore
            return True
        if op == "w" and args:
            state.line_width = float(args[0])
            return True
        if op == "gs" and args:
            gname = args[0]
            if extgs_map and gname in extgs_map:
                gs_obj = extgs_map[gname]
                if "/ca" in gs_obj:
                    state.ca = float(gs_obj["/ca"])
                if "/CA" in gs_obj:
                    state.CA = float(gs_obj["/CA"])
                raw_bm = gs_obj.get("/BM")
                bm_name: Optional[str] = None
                if isinstance(raw_bm, pikepdf.Name):
                    bm_name = str(raw_bm)
                elif isinstance(raw_bm, pikepdf.Array):
                    for bitem in raw_bm:
                        if isinstance(bitem, pikepdf.Name):
                            bm_name = str(bitem)
                            break
                if bm_name is not None:
                    state.bm_name = bm_name
                    state.bm_alpha_cap = 0.35 if bm_name in ("/Multiply", "/Darken", "/Screen") else 1.0
            return True
        if op == "cs" and args:
            state.fill_cs = _resolve_colorspace(args[0], resources or parent_resources)
            return True
        if op == "CS" and args:
            state.stroke_cs = _resolve_colorspace(args[0], resources or parent_resources)
            return True
        if op == "g" and args:
            state.fill_cs = ColorSpec("DeviceGray", 1)
            state.raw_fill = _eval_color_operands(state.fill_cs, args)
            return True
        if op == "G" and args:
            state.stroke_cs = ColorSpec("DeviceGray", 1)
            state.raw_stroke = _eval_color_operands(state.stroke_cs, args)
            return True
        if op == "rg" and len(args) >= 3:
            state.fill_cs = ColorSpec("DeviceRGB", 3)
            state.raw_fill = _eval_color_operands(state.fill_cs, args)
            return True
        if op == "RG" and len(args) >= 3:
            state.stroke_cs = ColorSpec("DeviceRGB", 3)
            state.raw_stroke = _eval_color_operands(state.stroke_cs, args)
            return True
        if op == "k" and len(args) >= 4:
            state.fill_cs = ColorSpec("DeviceCMYK", 4)
            state.raw_fill = _eval_color_operands(state.fill_cs, args)
            return True
        if op == "K" and len(args) >= 4:
            state.stroke_cs = ColorSpec("DeviceCMYK", 4)
            state.raw_stroke = _eval_color_operands(state.stroke_cs, args)
            return True
        if op in ("sc", "scn"):
            state.raw_fill = None if state.fill_cs.kind == "Pattern" else _eval_color_operands(state.fill_cs, args)
            return True
        if op in ("SC", "SCN"):
            state.raw_stroke = None if state.stroke_cs.kind == "Pattern" else _eval_color_operands(state.stroke_cs, args)
            return True
        if op == "BT":
            state.tm = IDENTITY
            state.tlm = IDENTITY
            return True
        if op == "Tf" and len(args) >= 2:
            state.font_size = float(args[1])
            fname = args[0]
            font_meta_ref[0] = self._get_font_wm_meta(fname, resources, parent_resources)
            font_key_ref[0] = str(fname)
            return True
        if op == "Tz" and args:
            state.tz = float(args[0])
            return True
        if op == "Tr" and args:
            state.tr = int(args[0])
            return True
        if op == "TL" and args:
            state.tl = float(args[0])
            return True
        if op == "Tm" and len(args) == 6:
            m = tuple(float(v) for v in args)
            state.tm = m  # type: ignore
            state.tlm = m  # type: ignore
            return True
        if op in ("Td", "TD") and len(args) >= 2:
            tx, ty = float(args[0]), float(args[1])
            if op == "TD":
                state.tl = -ty
            state.tlm = _mat_mul((1.0, 0.0, 0.0, 1.0, tx, ty), state.tlm)
            state.tm = state.tlm
            return True
        if op == "T*":
            state.tlm = _mat_mul((1.0, 0.0, 0.0, 1.0, 0.0, -state.tl), state.tlm)
            state.tm = state.tlm
            return True
        return False

    def _prescan_watermarks_remove(
        self,
        pdf: pikepdf.Pdf,
        progress_callback: Optional[Callable[[ProgressUpdate], None]] = None,
    ) -> _WmPlan:
        """Two-stage prescan identifying Layer 1-5 PDF watermarks without false positives."""
        num_pages = len(pdf.pages)
        plan = _WmPlan()

        img_placements: List[_WmImagePlacement] = []
        form_placements: List[_WmFormPlacement] = []
        text_clusters: List[_WmTextCluster] = []
        path_items: List[_WmPathItem] = []
        bdc_spans: List[_WmBdcSpan] = []

        page_bbox_indices: List[_BBoxIndex] = [_BBoxIndex(cell_size=24.0, tol=1.0) for _ in range(num_pages)]
        obvious_wm_ids_by_page: List[set[int]] = [set() for _ in range(num_pages)]
        path_ids_by_page: List[set[int]] = [set() for _ in range(num_pages)]
        form_call_links: Dict[Any, List[Tuple[Any, int, pikepdf.Stream]]] = {}

        next_elem_id = 0
        next_form_call_seq = 0

        def alloc_id() -> int:
            nonlocal next_elem_id
            next_elem_id += 1
            return next_elem_id

        def res_sub(res: Optional[pikepdf.Dictionary], parent_res: Optional[pikepdf.Dictionary], key: str) -> Optional[pikepdf.Dictionary]:
            if res and key in res and isinstance(res[key], pikepdf.Dictionary):
                return res[key]
            if parent_res and key in parent_res and isinstance(parent_res[key], pikepdf.Dictionary):
                return parent_res[key]
            return None

        def scan_container(
            insts: List[Any],
            container_key: Any,
            resources: Optional[pikepdf.Dictionary],
            parent_resources: Optional[pikepdf.Dictionary],
            init_state: GState,
            p_idx: int,
            crop: BBox,
            crop_area: float,
            page_rot: int,
            vis_w: float,
            vis_h: float,
            surface_stack: _SurfaceIndex,
            visited_forms: set,
            parent_in_layer1: bool,
        ) -> Tuple[Optional[BBox], bool, bool, float, bool, bool, float, set[int]]:
            xobjs = res_sub(resources, parent_resources, "/XObject")
            extgs = res_sub(resources, parent_resources, "/ExtGState")
            props_map = res_sub(resources, parent_resources, "/Properties")
            shading_map = res_sub(resources, parent_resources, "/Shading")

            state = init_state.clone()
            stack: List[GState] = []
            mc_stack: List[Tuple[bool, Optional[Dict[str, Any]]]] = []
            font_meta_ref: List[Any] = [(False, None, 0.52, {})]
            font_key_ref: List[str] = [""]

            pts: List[Tuple[float, float]] = []
            subpath_count = 0
            nondeg_subpath_count = 0
            has_curves = False
            has_rect_op = False
            last_re_dims: Optional[Tuple[float, float]] = None
            curve_count = 0
            line_count = 0
            path_start_idx: Optional[int] = None
            cur_subpath_pts: List[Tuple[float, float]] = []
            cur_subpath_c = 0
            cur_subpath_l = 0
            cur_subpath_has_geom = False
            subpath_records: List[Tuple[float, float, int, int]] = []
            pending_clip = False
            cur_pt = (0.0, 0.0)
            subpath_start = (0.0, 0.0)

            painted_vbbox: Optional[BBox] = None
            has_opaque_fills = False
            has_strokes = False
            min_orig_y = 1.0
            has_diagonal_text = False
            saw_any_image = False
            all_images_wm = True
            inner_eff_ca_max = 0.0
            inner_content_ids: set[int] = set()

            cur_cluster: Optional[_WmTextCluster] = None

            def flush_cluster() -> None:
                nonlocal cur_cluster
                if cur_cluster is not None:
                    text_clusters.append(cur_cluster)
                    if cur_cluster.in_layer1 or cur_cluster.eff_ca <= 0.35:
                        obvious_wm_ids_by_page[p_idx].add(cur_cluster.elem_id)
                    if not cur_cluster.in_layer1:
                        page_bbox_indices[p_idx].add(cur_cluster.elem_id, cur_cluster.vbbox)
                    cur_cluster = None

            def record_painted(vb: BBox) -> None:
                nonlocal painted_vbbox
                if vb[2] <= vb[0] or vb[3] <= vb[1]:
                    return
                painted_vbbox = vb if painted_vbbox is None else _union_bbox(painted_vbbox, vb)

            def flush_subpath() -> None:
                nonlocal nondeg_subpath_count, cur_subpath_pts, cur_subpath_c, cur_subpath_l, cur_subpath_has_geom
                if cur_subpath_has_geom and cur_subpath_pts:
                    nondeg_subpath_count += 1
                    sb = _intersect_bbox(_xf_bbox(cur_subpath_pts, state.ctm), state.clip_bbox)
                    svb = _to_visual_bbox(_intersect_bbox(sb, crop), crop, page_rot)
                    subpath_records.append((0.5 * (svb[0] + svb[2]), 0.5 * (svb[1] + svb[3]), cur_subpath_c, cur_subpath_l))
                cur_subpath_pts = []
                cur_subpath_c = 0
                cur_subpath_l = 0
                cur_subpath_has_geom = False

            def reset_path() -> None:
                nonlocal pts, subpath_count, nondeg_subpath_count, has_curves, has_rect_op, last_re_dims
                nonlocal curve_count, line_count, path_start_idx
                nonlocal cur_subpath_pts, cur_subpath_c, cur_subpath_l, cur_subpath_has_geom
                nonlocal subpath_records, pending_clip
                pts = []
                subpath_count = 0
                nondeg_subpath_count = 0
                has_curves = False
                has_rect_op = False
                last_re_dims = None
                curve_count = 0
                line_count = 0
                path_start_idx = None
                cur_subpath_pts = []
                cur_subpath_c = 0
                cur_subpath_l = 0
                cur_subpath_has_geom = False
                subpath_records = []
                pending_clip = False

            for inst_idx, inst in enumerate(insts):
                in_wm_bdc = any(flag for flag, _ in mc_stack)
                cur_layer1 = parent_in_layer1 or in_wm_bdc

                if isinstance(inst, ContentStreamInlineImage):
                    flush_cluster()
                    im = inst.iimage
                    raw_ib = _xf_bbox([(0, 0), (1, 0), (0, 1), (1, 1)], state.ctm)
                    bbox = _intersect_bbox(raw_ib, state.clip_bbox)
                    vb = _to_visual_bbox(bbox, crop, page_rot)
                    record_painted(vb)
                    eid = alloc_id()
                    inner_content_ids.add(eid)
                    if not cur_layer1:
                        page_bbox_indices[p_idx].add(eid, vb)
                        try:
                            pil_in = im.as_pil_image()
                            _, mean_l, _, _, _ = analyze_watermark_image_metrics(pil_in)
                            surface_stack.append(PaintedSurface(bbox=bbox, mapped_rgb=self.theme.bg, orig_Y=mean_l))
                        except Exception:
                            pass
                    continue

                op = str(inst.operator)
                args = inst.operands

                if op == "BMC":
                    flush_cluster()
                    is_wm_tag, ocgs = self._is_bdc_explicit_watermark(op, args, props_map)
                    if is_wm_tag and not in_wm_bdc and not parent_in_layer1:
                        mc_stack.append((
                            True,
                            {
                                "start_idx": inst_idx,
                                "entry_q": len(stack),
                                "min_q": len(stack),
                                "clip_leaked": False,
                                "ocgs": ocgs,
                            },
                        ))
                    else:
                        mc_stack.append((False, None))
                    continue

                if op == "BDC":
                    flush_cluster()
                    is_wm_tag, ocgs = self._is_bdc_explicit_watermark(op, args, props_map)
                    if is_wm_tag and not in_wm_bdc and not parent_in_layer1:
                        mc_stack.append((
                            True,
                            {
                                "start_idx": inst_idx,
                                "entry_q": len(stack),
                                "min_q": len(stack),
                                "clip_leaked": False,
                                "ocgs": ocgs,
                            },
                        ))
                    else:
                        mc_stack.append((False, None))
                    continue

                if op == "EMC":
                    flush_cluster()
                    if path_start_idx is not None:
                        reset_path()
                    if mc_stack:
                        is_wm_tag, span_meta = mc_stack.pop()
                        if is_wm_tag and span_meta is not None:
                            bdc_spans.append(
                                _WmBdcSpan(
                                    container_key=container_key,
                                    start_idx=span_meta["start_idx"],
                                    end_idx=inst_idx,
                                    min_q_depth=span_meta["min_q"],
                                    entry_q_depth=span_meta["entry_q"],
                                    exit_q_depth=len(stack),
                                    clip_leaked=span_meta["clip_leaked"],
                                    ocg_objgens=span_meta["ocgs"],
                                )
                            )
                    continue

                if op == "ET":
                    flush_cluster()

                if self._apply_nonpaint_state_op(op, args, state, stack, resources, parent_resources, extgs, font_meta_ref, font_key_ref):
                    if op == "Q":
                        if path_start_idx is not None:
                            reset_path()
                        for flag, meta in mc_stack:
                            if flag and meta is not None:
                                meta["min_q"] = min(meta["min_q"], len(stack))
                    continue

                if op == "m" and len(args) >= 2:
                    if path_start_idx is None:
                        path_start_idx = inst_idx
                    flush_subpath()
                    cur_pt = (float(args[0]), float(args[1]))
                    subpath_start = cur_pt
                    subpath_count += 1
                    pts.append(cur_pt)
                    cur_subpath_pts.append(cur_pt)
                elif op == "l" and len(args) >= 2:
                    if path_start_idx is None:
                        path_start_idx = inst_idx
                    cur_pt = (float(args[0]), float(args[1]))
                    pts.append(cur_pt)
                    cur_subpath_pts.append(cur_pt)
                    line_count += 1
                    cur_subpath_l += 1
                    cur_subpath_has_geom = True
                elif op == "c" and len(args) >= 6:
                    if path_start_idx is None:
                        path_start_idx = inst_idx
                    has_curves = True
                    p1, p2, p3 = (float(args[0]), float(args[1])), (float(args[2]), float(args[3])), (float(args[4]), float(args[5]))
                    pts.extend([p1, p2, p3])
                    cur_subpath_pts.extend([p1, p2, p3])
                    curve_count += 1
                    cur_subpath_c += 1
                    cur_subpath_has_geom = True
                    cur_pt = p3
                elif op == "v" and len(args) >= 4:
                    if path_start_idx is None:
                        path_start_idx = inst_idx
                    has_curves = True
                    p2, p3 = (float(args[0]), float(args[1])), (float(args[2]), float(args[3]))
                    pts.extend([cur_pt, p2, p3])
                    cur_subpath_pts.extend([cur_pt, p2, p3])
                    curve_count += 1
                    cur_subpath_c += 1
                    cur_subpath_has_geom = True
                    cur_pt = p3
                elif op == "y" and len(args) >= 4:
                    if path_start_idx is None:
                        path_start_idx = inst_idx
                    has_curves = True
                    p1, p3 = (float(args[0]), float(args[1])), (float(args[2]), float(args[3]))
                    pts.extend([p1, p3])
                    cur_subpath_pts.extend([p1, p3])
                    curve_count += 1
                    cur_subpath_c += 1
                    cur_subpath_has_geom = True
                    cur_pt = p3
                elif op == "re" and len(args) >= 4:
                    if path_start_idx is None:
                        path_start_idx = inst_idx
                    flush_subpath()
                    has_rect_op = True
                    x, y, w, h = float(args[0]), float(args[1]), float(args[2]), float(args[3])
                    last_re_dims = (
                        abs(w) * math.hypot(state.ctm[0], state.ctm[1]),
                        abs(h) * math.hypot(state.ctm[2], state.ctm[3]),
                    )
                    subpath_count += 1
                    rpts = [(x, y), (x + w, y), (x + w, y + h), (x, y + h)]
                    pts.extend(rpts)
                    if abs(w) > 1e-4 and abs(h) > 1e-4:
                        cur_subpath_pts.extend(rpts)
                        cur_subpath_l += 4
                        cur_subpath_has_geom = True
                        flush_subpath()
                    cur_pt = (x, y)
                    subpath_start = cur_pt
                elif op == "h":
                    cur_pt = subpath_start
                elif op in ("W", "W*"):
                    pending_clip = True
                elif op == "n":
                    if pending_clip and pts:
                        state.clip_bbox = _intersect_bbox(state.clip_bbox, _xf_bbox(pts, state.ctm))
                        for flag, meta in mc_stack:
                            if flag and meta is not None and len(stack) <= meta["entry_q"]:
                                meta["clip_leaked"] = True
                    reset_path()
                elif op in ("f", "F", "f*", "S", "s", "B", "B*", "b", "b*"):
                    if pending_clip and pts:
                        state.clip_bbox = _intersect_bbox(state.clip_bbox, _xf_bbox(pts, state.ctm))
                        for flag, meta in mc_stack:
                            if flag and meta is not None and len(stack) <= meta["entry_q"]:
                                meta["clip_leaked"] = True
                    if pts:
                        flush_subpath()
                        raw_bbox = _xf_bbox(pts, state.ctm)
                        bbox = _intersect_bbox(raw_bbox, state.clip_bbox)
                        clamped_bbox = _intersect_bbox(bbox, crop)
                        pw, ph = bbox[2] - bbox[0], bbox[3] - bbox[1]
                        area = pw * ph
                        vb = _to_visual_bbox(clamped_bbox, crop, page_rot)
                        record_painted(vb)
                        does_fill = op in ("f", "F", "f*", "B", "B*", "b", "b*")
                        does_stroke = op in ("S", "s", "B", "B*", "b", "b*")
                        explicit_fill_ca = state.ca * state.group_alpha_mult
                        explicit_str_ca = state.CA * state.group_CA_mult
                        eff_fill_ca = min(state.ca, state.bm_alpha_cap) * state.group_alpha_mult
                        eff_str_ca = min(state.CA, state.bm_alpha_cap) * state.group_CA_mult
                        path_eid: Optional[int] = None

                        cx_s = 0.5 * (bbox[0] + bbox[2])
                        cy_s = 0.5 * (bbox[1] + bbox[3])
                        under_surf = surface_stack.lookup(cx_s, cy_s)

                        if does_fill and state.raw_fill is not None:
                            oy = wcag_luminance(state.raw_fill)
                            min_orig_y = min(min_orig_y, oy)
                            inner_eff_ca_max = max(inner_eff_ca_max, eff_fill_ca)
                            if eff_fill_ca > 0.55 and oy < 0.85:
                                has_opaque_fills = True
                            if not cur_layer1:
                                is_thin_ortho = (not has_curves) and subpath_count <= 2 and len(pts) <= 10 and min(pw, ph) <= 2.5 and max(pw, ph) >= 12.0 and area < 400.0
                                is_wm_like_surf = (
                                    (not has_rect_op)
                                    and (explicit_fill_ca <= 0.65 or (has_curves and oy >= 0.45))
                                )
                                is_surface = (
                                    (not is_thin_ortho)
                                    and (not is_wm_like_surf)
                                    and ((area >= 400.0) or ((not has_curves) and min(pw, ph) >= 6.0 and area >= 120.0))
                                )
                                if area >= 0.65 * crop_area and oy > 0.80 and explicit_fill_ca > 0.65:
                                    surface_stack.append(PaintedSurface(bbox=bbox, mapped_rgb=self.theme.bg, orig_Y=1.0))
                                elif is_surface:
                                    mapped_f = map_color(state.raw_fill, "surface", self.theme, under_surf.mapped_rgb, under_surf.orig_Y)
                                    surface_stack.append(PaintedSurface(bbox=bbox, mapped_rgb=mapped_f, orig_Y=oy))
                                if area < 0.02 * crop_area or does_stroke or is_thin_ortho:
                                    path_eid = alloc_id()
                                    inner_content_ids.add(path_eid)
                                    page_bbox_indices[p_idx].add(path_eid, vb)
                        if does_stroke and state.raw_stroke is not None:
                            has_strokes = True
                            oys = wcag_luminance(state.raw_stroke)
                            min_orig_y = min(min_orig_y, oys)
                            inner_eff_ca_max = max(inner_eff_ca_max, eff_str_ca)
                            if not cur_layer1 and path_eid is None:
                                path_eid = alloc_id()
                                inner_content_ids.add(path_eid)
                                page_bbox_indices[p_idx].add(path_eid, vb)

                        # Layer 5 candidate capture (flattened outlined-glyph / translucent vector-path watermarks)
                        if (not cur_layer1) and (not pending_clip) and path_start_idx is not None and 4.0 <= area:
                            max_area_frac = 0.85 if (has_curves and nondeg_subpath_count >= 4) else 0.70
                            vb_w = vb[2] - vb[0]
                            vb_h = vb[3] - vb[1]
                            is_rot_thin_re = (
                                has_rect_op
                                and does_fill
                                and state.raw_fill is not None
                                and abs(state.ctm[1]) > 0.05
                                and last_re_dims is not None
                                and min(last_re_dims[0], last_re_dims[1]) < 0.04 * min(vis_w, vis_h)
                                and vb_w > 0.0
                                and vb_h > 0.0
                                and area < 0.15 * crop_area
                            )
                            if area < max_area_frac * crop_area and vb_w > 0.0 and vb_h > 0.0:
                                cand_rgb: Optional[RGB] = None
                                is_stroke_only = False
                                ok_cand = False
                                if does_fill and state.raw_fill is not None:
                                    oy_c = wcag_luminance(state.raw_fill)
                                    if is_rot_thin_re:
                                        if explicit_fill_ca <= 0.65 or oy_c >= 0.30:
                                            cand_rgb = state.raw_fill
                                            ok_cand = True
                                    elif not has_rect_op:
                                        is_b_ok = True
                                        if does_stroke and state.raw_stroke is not None:
                                            oy_s = wcag_luminance(state.raw_stroke)
                                            is_b_ok = (
                                                explicit_fill_ca <= 0.55
                                                or explicit_str_ca <= 0.65
                                                or state.line_width <= 0.01
                                                or abs(oy_s - oy_c) <= 0.25
                                            )
                                        if is_b_ok and (
                                            (0.0 < explicit_fill_ca <= 0.65)
                                            or (explicit_fill_ca > 0.65 and has_curves and oy_c >= 0.30)
                                        ):
                                            cand_rgb = state.raw_fill
                                            ok_cand = True
                                elif (not does_fill) and does_stroke and (not has_rect_op) and has_curves and state.raw_stroke is not None:
                                    if 0.0 < explicit_str_ca <= 0.55:
                                        cand_rgb = state.raw_stroke
                                        is_stroke_only = True
                                        ok_cand = True

                                if ok_cand and cand_rgb is not None:
                                    if path_eid is None:
                                        path_eid = alloc_id()
                                        inner_content_ids.add(path_eid)
                                    if (not is_rot_thin_re) and (
                                        (not is_stroke_only and explicit_fill_ca <= 0.35)
                                        or (is_stroke_only and explicit_str_ca <= 0.35)
                                    ):
                                        obvious_wm_ids_by_page[p_idx].add(path_eid)
                                    path_ids_by_page[p_idx].add(path_eid)
                                    path_items.append(
                                        _WmPathItem(
                                            container_key=container_key,
                                            start_idx=path_start_idx,
                                            end_idx=inst_idx,
                                            page_idx=p_idx,
                                            vbbox=vb,
                                            area=area,
                                            explicit_ca=explicit_fill_ca if not is_stroke_only else explicit_str_ca,
                                            explicit_CA=explicit_str_ca,
                                            bm_name=state.bm_name,
                                            fill_rgb=cand_rgb,
                                            orig_y=wcag_luminance(cand_rgb),
                                            surf_orig_y=under_surf.orig_Y,
                                            surf_mapped_rgb=under_surf.mapped_rgb,
                                            curve_count=curve_count,
                                            line_count=line_count,
                                            subpath_count=nondeg_subpath_count,
                                            is_stroke_only=is_stroke_only,
                                            is_rotated_thin_rect=is_rot_thin_re,
                                            subpath_records=tuple(subpath_records),
                                            elem_id=path_eid,
                                            has_stroke=does_stroke,
                                        )
                                    )
                    reset_path()

                elif op == "sh" and args and shading_map and args[0] in shading_map:
                    flush_cluster()
                    vb = _to_visual_bbox(state.clip_bbox, crop, page_rot)
                    record_painted(vb)

                elif op in ("Tj", "TJ", "'", '"'):
                    if op in ("'", '"'):
                        if op == '"' and len(args) >= 2:
                            # Standard PDF '"' updates Tw and Tc too (ignored for advance approximation)
                            pass
                        state.tlm = _mat_mul((1.0, 0.0, 0.0, 1.0, 0.0, -state.tl), state.tlm)
                        state.tm = state.tlm

                    adv_user, adv_1000, char_count, payload_key = self._decode_text_op_wm(
                        op, args, font_meta_ref[0], state.font_size, state.tz, font_key_ref[0]
                    )
                    text_ctm = _mat_mul(state.tm, state.ctm)
                    eff_fs = max(1.0, abs(state.font_size) * 0.5 * (math.hypot(text_ctm[0], text_ctm[1]) + math.hypot(text_ctm[2], text_ctm[3])))
                    ux = math.hypot(text_ctm[0], text_ctm[1])
                    cos_t = text_ctm[0] / ux if ux > 1e-6 else 1.0
                    sin_t = text_ctm[1] / ux if ux > 1e-6 else 0.0
                    is_diag = (abs(sin_t) > 0.15) and (abs(cos_t) > 0.15)

                    p0 = _xf_pt(0.0, -0.25 * abs(state.font_size), text_ctm)
                    p1 = _xf_pt(max(adv_user, 0.4 * abs(state.font_size)), -0.25 * abs(state.font_size), text_ctm)
                    p2 = _xf_pt(max(adv_user, 0.4 * abs(state.font_size)), 0.85 * abs(state.font_size), text_ctm)
                    p3 = _xf_pt(0.0, 0.85 * abs(state.font_size), text_ctm)
                    tb_raw = (min(p0[0], p1[0], p2[0], p3[0]), min(p0[1], p1[1], p2[1], p3[1]), max(p0[0], p1[0], p2[0], p3[0]), max(p0[1], p1[1], p2[1], p3[1]))
                    tb_clipped = _intersect_bbox(tb_raw, state.clip_bbox)
                    vb = _to_visual_bbox(tb_clipped, crop, page_rot)
                    record_painted(vb)

                    # Advance text matrix for subsequent Tj calls inside BT..ET
                    state.tm = _mat_mul((1.0, 0.0, 0.0, 1.0, adv_user, 0.0), state.tm)

                    if state.tr in (3, 7) or cur_layer1:
                        continue

                    if state.tr in (1, 5):
                        orig_rgb = state.raw_stroke or (0.0, 0.0, 0.0)
                        eff_ca = min(state.CA, state.bm_alpha_cap) * state.group_CA_mult
                    elif state.tr in (2, 6):
                        orig_rgb = state.raw_fill or (0.0, 0.0, 0.0)
                        ca_f = min(state.ca, state.bm_alpha_cap) * state.group_alpha_mult
                        ca_s = min(state.CA, state.bm_alpha_cap) * state.group_CA_mult
                        eff_ca = max(ca_f, ca_s)
                    else:
                        orig_rgb = state.raw_fill or (0.0, 0.0, 0.0)
                        eff_ca = min(state.ca, state.bm_alpha_cap) * state.group_alpha_mult

                    oy = wcag_luminance(orig_rgb)
                    min_orig_y = min(min_orig_y, oy)
                    inner_eff_ca_max = max(inner_eff_ca_max, eff_ca)
                    if eff_ca > 0.55 and oy < 0.85:
                        has_opaque_fills = True
                    if is_diag:
                        has_diagonal_text = True

                    ax_mid = 0.5 * (tb_clipped[0] + tb_clipped[2])
                    ay_mid = 0.5 * (tb_clipped[1] + tb_clipped[3])
                    surf = surface_stack.lookup(ax_mid, ay_mid)

                    if cur_cluster is not None:
                        gap = max(
                            0.0,
                            max(vb[0] - cur_cluster.vbbox[2], cur_cluster.vbbox[0] - vb[2]),
                            max(vb[1] - cur_cluster.vbbox[3], cur_cluster.vbbox[1] - vb[3]),
                        )
                        can_merge = (
                            cur_cluster.tr == state.tr
                            and cur_cluster.in_layer1 == cur_layer1
                            and abs(eff_fs - cur_cluster.eff_fs) <= max(1.0, 0.15 * cur_cluster.eff_fs)
                            and abs(cos_t - cur_cluster.cos_t) <= 0.05
                            and abs(sin_t - cur_cluster.sin_t) <= 0.05
                            and abs(eff_ca - cur_cluster.eff_ca) <= 0.05
                            and abs(oy - cur_cluster.orig_y) <= 0.06
                            and gap <= 2.5 * max(eff_fs, 8.0)
                        )
                        if can_merge:
                            cur_cluster.inst_indices.append(inst_idx)
                            cur_cluster.adv_1000_list.append(adv_1000)
                            cur_cluster.vbbox = _union_bbox(cur_cluster.vbbox, vb)
                            cur_cluster.char_count += char_count
                            if payload_key and not cur_cluster.payload_key.startswith("cid:"):
                                cur_cluster.payload_key = f"{cur_cluster.payload_key} {payload_key}".strip()
                            continue

                    flush_cluster()
                    eid = alloc_id()
                    inner_content_ids.add(eid)
                    cur_cluster = _WmTextCluster(
                        container_key=container_key,
                        inst_indices=[inst_idx],
                        adv_1000_list=[adv_1000],
                        page_idx=p_idx,
                        vbbox=vb,
                        eff_fs=eff_fs,
                        cos_t=cos_t,
                        sin_t=sin_t,
                        is_diagonal=is_diag,
                        eff_ca=eff_ca,
                        orig_rgb=orig_rgb,
                        orig_y=oy,
                        surf_orig_y=surf.orig_Y,
                        surf_mapped_rgb=surf.mapped_rgb,
                        payload_key=payload_key,
                        char_count=char_count,
                        tr=state.tr,
                        in_layer1=cur_layer1,
                        elem_id=eid,
                    )

                elif op == "Do" and args and xobjs and args[0] in xobjs:
                    flush_cluster()
                    xname = args[0]
                    xobj = xobjs[xname]
                    sub = xobj.get("/Subtype")
                    xobj_layer1 = cur_layer1 or self._is_xobj_explicit_watermark(xobj)

                    if sub == Name.Image:
                        if cur_layer1:
                            continue
                        saw_any_image = True
                        raw_ib = _xf_bbox([(0, 0), (1, 0), (0, 1), (1, 1)], state.ctm)
                        bbox = _intersect_bbox(raw_ib, state.clip_bbox)
                        vb = _to_visual_bbox(bbox, crop, page_rot)
                        record_painted(vb)
                        cov = _bbox_area(bbox) / crop_area
                        eff_ca = min(state.ca, state.bm_alpha_cap) * state.group_alpha_mult
                        is_mask = bool(xobj.get("/ImageMask", False))
                        eid = alloc_id()
                        inner_content_ids.add(eid)
                        icx = 0.5 * (bbox[0] + bbox[2])
                        icy = 0.5 * (bbox[1] + bbox[3])
                        surf = surface_stack.lookup(icx, icy)

                        imp = _WmImagePlacement(
                            container_key=container_key,
                            inst_idx=inst_idx,
                            og=xobj.objgen,
                            page_idx=p_idx,
                            vbbox=vb,
                            cov=cov,
                            in_center=self._in_center_visual(vb, vis_w, vis_h),
                            eff_ca=eff_ca,
                            eff_bm=state.bm_name,
                            is_mask=is_mask,
                            mask_fill_rgb=state.raw_fill,
                            surf_orig_y=surf.orig_Y,
                            in_layer1=xobj_layer1,
                            elem_id=eid,
                            res_name=xname,
                        )
                        img_placements.append(imp)
                        if xobj_layer1 or eff_ca <= 0.35:
                            obvious_wm_ids_by_page[p_idx].add(eid)
                        if not xobj_layer1:
                            all_images_wm = False  # Updated in Stage 2 if needed
                            page_bbox_indices[p_idx].add(eid, vb)
                            if not is_mask:
                                _, mean_l, _, _, _ = self._get_wm_image_metrics(xobj, resources or parent_resources)
                                surface_stack.append(PaintedSurface(bbox=bbox, mapped_rgb=self.theme.bg, orig_Y=mean_l))
                        inner_eff_ca_max = max(inner_eff_ca_max, eff_ca)
                        if eff_ca > 0.55 and not xobj_layer1:
                            has_opaque_fills = True

                    elif sub == Name.Form and xobj.objgen not in visited_forms:
                        if cur_layer1:
                            continue
                        nonlocal next_form_call_seq
                        next_form_call_seq += 1
                        child_ck = ("form_call", xobj.objgen, next_form_call_seq)
                        visited_forms.add(xobj.objgen)
                        eid = alloc_id()

                        form_matrix = tuple(float(v) for v in xobj.get("/Matrix", IDENTITY))
                        eff_ctm = _mat_mul(form_matrix, state.ctm)  # type: ignore
                        fb = [float(v) for v in xobj.get("/BBox", [0, 0, 612, 792])]
                        f_pts = [(fb[0], fb[1]), (fb[2], fb[1]), (fb[2], fb[3]), (fb[0], fb[3])]
                        form_clip = _intersect_bbox(_xf_bbox(f_pts, eff_ctm), state.clip_bbox)

                        child_state = state.clone()
                        child_state.ctm = eff_ctm
                        child_state.clip_bbox = form_clip
                        grp = xobj.get("/Group")
                        if isinstance(grp, pikepdf.Dictionary) and grp.get("/S") == Name("/Transparency"):
                            child_state.group_alpha_mult *= min(state.ca, state.bm_alpha_cap)
                            child_state.group_CA_mult *= min(state.CA, state.bm_alpha_cap)
                            child_state.ca = 1.0
                            child_state.CA = 1.0
                            child_state.bm_alpha_cap = 1.0

                        eff_form_ca = min(state.ca, state.bm_alpha_cap) * state.group_alpha_mult
                        eff_form_CA = min(state.CA, state.bm_alpha_cap) * state.group_CA_mult
                        f_res = xobj.get("/Resources")
                        try:
                            f_insts = pikepdf.parse_content_stream(xobj)
                        except Exception:
                            f_insts = []

                        (
                            c_pvbox,
                            c_opaque,
                            c_strokes,
                            c_min_y,
                            c_diag,
                            c_all_img_wm,
                            c_in_ca,
                            c_ids,
                        ) = scan_container(
                            insts=f_insts,
                            container_key=child_ck,
                            resources=f_res,
                            parent_resources=resources or parent_resources,
                            init_state=child_state,
                            p_idx=p_idx,
                            crop=crop,
                            crop_area=crop_area,
                            page_rot=page_rot,
                            vis_w=vis_w,
                            vis_h=vis_h,
                            surface_stack=surface_stack,
                            visited_forms=visited_forms,
                            parent_in_layer1=xobj_layer1,
                        )
                        visited_forms.discard(xobj.objgen)

                        pv = c_pvbox if c_pvbox is not None else _to_visual_bbox(form_clip, crop, page_rot)
                        record_painted(pv)
                        inner_content_ids.update(c_ids)
                        has_opaque_fills = has_opaque_fills or c_opaque
                        has_strokes = has_strokes or c_strokes
                        min_orig_y = min(min_orig_y, c_min_y)
                        has_diagonal_text = has_diagonal_text or c_diag
                        inner_eff_ca_max = max(inner_eff_ca_max, c_in_ca)

                        fp = _WmFormPlacement(
                            container_key=container_key,
                            inst_idx=inst_idx,
                            og=xobj.objgen,
                            child_ck=child_ck,
                            page_idx=p_idx,
                            xobj=xobj,
                            painted_vbbox=pv,
                            area=_bbox_area(pv),
                            in_center=self._in_center_visual(pv, vis_w, vis_h),
                            eff_ca=eff_form_ca,
                            eff_CA=eff_form_CA,
                            has_opaque_fills=c_opaque,
                            has_strokes=c_strokes,
                            min_orig_y=c_min_y,
                            has_diagonal_text=c_diag,
                            all_images_wm=c_all_img_wm,
                            inner_eff_ca_max=c_in_ca,
                            in_layer1=xobj_layer1,
                            elem_id=eid,
                            inner_content_ids=c_ids,
                            res_name=xname,
                        )
                        form_placements.append(fp)
                        form_call_links.setdefault(container_key, []).append((child_ck, inst_idx, xobj))
                        if xobj_layer1 or eff_form_ca <= 0.35:
                            obvious_wm_ids_by_page[p_idx].update(c_ids)
                            obvious_wm_ids_by_page[p_idx].add(eid)

            flush_cluster()
            if not saw_any_image:
                all_images_wm = False
            return (
                painted_vbbox,
                has_opaque_fills,
                has_strokes,
                min_orig_y,
                has_diagonal_text,
                all_images_wm,
                inner_eff_ca_max,
                inner_content_ids,
            )

        # Stage 1: Collect placements & content indices across all pages
        for p_idx, page in enumerate(pdf.pages):
            if progress_callback is not None and (p_idx == 0 or (p_idx + 1) % 10 == 0 or p_idx + 1 == num_pages):
                progress_callback(ProgressUpdate("Scanning watermarks", p_idx + 1, num_pages))
            crop, union_box = _get_page_boxes(page)
            crop_area = max(1.0, _bbox_area(crop))
            page_rot = int(page.get("/Rotate", 0)) % 360
            vis_w, vis_h = _visual_dims(crop, page_rot)
            page_res = _effective_resources(page)
            surf_idx = _SurfaceIndex(PaintedSurface(bbox=union_box, mapped_rgb=self.theme.bg, orig_Y=1.0))

            try:
                insts = pikepdf.parse_content_stream(page)
            except Exception:
                insts = []
            scan_container(
                insts=insts,
                container_key=("page", p_idx),
                resources=page_res,
                parent_resources=page_res,
                init_state=GState(ctm=IDENTITY, clip_bbox=union_box),
                p_idx=p_idx,
                crop=crop,
                crop_area=crop_area,
                page_rot=page_rot,
                vis_w=vis_w,
                vis_h=vis_h,
                surface_stack=surf_idx,
                visited_forms=set(),
                parent_in_layer1=False,
            )

            # Layer 1 Annotations (/Watermark and watermark-like /Stamp + linked /Popup)
            annots = page.get("/Annots")
            if isinstance(annots, pikepdf.Array):
                rm_ann_indices: set[int] = set()
                rm_ann_objgens: set = set()
                rm_count_p = 0
                for a_idx, annot in enumerate(annots):
                    if not isinstance(annot, pikepdf.Dictionary):
                        continue
                    sub = str(annot.get("/Subtype", ""))
                    is_wm_ann = False
                    if sub == "/Watermark":
                        is_wm_ann = True
                    elif sub == "/Stamp":
                        aname = str(annot.get("/Name", "")).lstrip("/")
                        asubj = str(annot.get("/Subj", ""))
                        acont = str(annot.get("/Contents", ""))
                        ca_val = float(annot.get("/CA", 1.0))
                        if (
                            _WM_STAMP_RE.search(aname)
                            or _WM_STAMP_RE.search(asubj)
                            or _WM_STAMP_RE.search(acont)
                            or ca_val <= 0.45
                        ):
                            is_wm_ann = True
                        elif "/Rect" in annot and len(annot["/Rect"]) >= 4:
                            ar = _intersect_bbox(_norm_box(annot["/Rect"]), crop)
                            va = _to_visual_bbox(ar, crop, page_rot)
                            if self._in_center_visual(va, vis_w, vis_h) and _bbox_area(ar) >= 0.12 * crop_area:
                                ap_n = annot.get("/AP", {}).get("/N") if isinstance(annot.get("/AP"), pikepdf.Dictionary) else None
                                if isinstance(ap_n, pikepdf.Stream) and self._is_ap_stream_pale_or_translucent(
                                    ap_n, _effective_resources(page)
                                ):
                                    is_wm_ann = True
                    if is_wm_ann:
                        rm_ann_indices.add(a_idx)
                        rm_count_p += 1
                        if annot.objgen != (0, 0):
                            rm_ann_objgens.add(annot.objgen)
                        pop = annot.get("/Popup")
                        if isinstance(pop, pikepdf.Dictionary) and pop.objgen != (0, 0):
                            rm_ann_objgens.add(pop.objgen)
                if rm_ann_indices:
                    for a_idx, annot in enumerate(annots):
                        if not isinstance(annot, pikepdf.Dictionary) or a_idx in rm_ann_indices:
                            continue
                        if annot.get("/Subtype") == Name.Popup:
                            par = annot.get("/Parent")
                            if isinstance(par, pikepdf.Dictionary) and par.objgen in rm_ann_objgens:
                                rm_ann_indices.add(a_idx)
                        if annot.objgen != (0, 0) and annot.objgen in rm_ann_objgens:
                            rm_ann_indices.add(a_idx)
                    plan.annot_remove_by_page[p_idx] = rm_ann_indices
                    plan.annot_count_by_page[p_idx] = rm_count_p

        # Stage 2: Resolve candidates with cross-page repetition & content-overlap checks
        rep_thresh = max(2, int(math.ceil(0.5 * num_pages))) if num_pages >= 2 else 999999

        img_pages_map: Dict[Any, set[int]] = {}
        img_by_container: Dict[Any, List[_WmImagePlacement]] = {}
        for ip in img_placements:
            img_pages_map.setdefault(ip.og, set()).add(ip.page_idx)
            img_by_container.setdefault(ip.container_key, []).append(ip)

        form_pages_map: Dict[Any, set[int]] = {}
        for fp in form_placements:
            form_pages_map.setdefault(fp.og, set()).add(fp.page_idx)

        def _text_sig(tc: _WmTextCluster) -> Tuple[Any, ...]:
            vcx = round(0.5 * (tc.vbbox[0] + tc.vbbox[2]), 0)
            vcy = round(0.5 * (tc.vbbox[1] + tc.vbbox[3]), 0)
            ang = round(math.degrees(math.atan2(tc.sin_t, tc.cos_t)), 0)
            return (tc.payload_key, vcx, vcy, round(tc.eff_fs, 0), ang)

        text_sig_pages: Dict[Tuple[Any, ...], set[int]] = {}
        for tc in text_clusters:
            text_sig_pages.setdefault(_text_sig(tc), set()).add(tc.page_idx)

        # Build quick og -> (xobj, owner_res) lookup recursively across pages & nested Forms
        xobj_lookup: Dict[Any, Tuple[pikepdf.Stream, Optional[pikepdf.Dictionary]]] = {}
        x_visited: set = set()

        def _collect_xobjs(res_d: Optional[pikepdf.Dictionary], fallback_res: Optional[pikepdf.Dictionary]) -> None:
            if not res_d or "/XObject" not in res_d or not isinstance(res_d["/XObject"], pikepdf.Dictionary):
                return
            for xv in res_d["/XObject"].values():
                if not isinstance(xv, pikepdf.Stream):
                    continue
                xobj_lookup.setdefault(xv.objgen, (xv, res_d or fallback_res))
                if xv.get("/Subtype") == Name.Form and xv.objgen not in x_visited:
                    x_visited.add(xv.objgen)
                    _collect_xobjs(xv.get("/Resources"), res_d or fallback_res)

        for page in pdf.pages:
            p_res = _effective_resources(page)
            _collect_xobjs(p_res, p_res)

        wm_img_keys: set[Tuple[Any, int]] = set()
        for ip in img_placements:
            if ip.in_layer1:
                wm_img_keys.add((ip.container_key, ip.inst_idx))
                continue

            if ip.is_mask:
                p02_l = wcag_luminance(ip.mask_fill_rgb) if ip.mask_fill_rgb is not None else 0.0
                white_fr = 1.0
                sm_alpha = 1.0
            else:
                xo_pair = xobj_lookup.get(ip.og)
                if xo_pair is not None:
                    xobj_s, o_res = xo_pair
                    sm_alpha = self._get_smask_alpha_mean(xobj_s, o_res)
                    need_px = (
                        sm_alpha <= 0.55
                        or len(img_pages_map.get(ip.og, ())) >= rep_thresh
                        or (ip.eff_bm in ("/Multiply", "/Darken") and ip.in_center and ip.cov >= 0.10)
                    )
                    if need_px:
                        p02_l, _, _, white_fr, img_nz_a = self._get_wm_image_metrics(xobj_s, o_res)
                        sm_alpha = min(sm_alpha, img_nz_a)
                    else:
                        p02_l, white_fr = 0.0, 0.0
                else:
                    p02_l, white_fr, sm_alpha = 0.0, 0.0, 1.0

            excl = obvious_wm_ids_by_page[ip.page_idx] | {ip.elem_id}
            overlaps_body = page_bbox_indices[ip.page_idx].overlaps(ip.vbbox, excl)
            rep_img = num_pages >= 2 and len(img_pages_map.get(ip.og, ())) >= rep_thresh

            is_wm = False
            if ip.eff_ca <= 0.30 and ip.cov >= 0.03 and (ip.in_center or ip.cov >= 0.15):
                is_wm = True
            elif sm_alpha <= 0.35 and ip.cov >= 0.08 and ip.in_center and (
                p02_l >= 0.25 or (rep_img and overlaps_body and sm_alpha <= 0.22)
            ):
                is_wm = True
            elif sm_alpha <= 0.55 and ip.cov >= 0.10 and ip.in_center and (
                rep_img or p02_l >= 0.45 or (overlaps_body and p02_l >= 0.25)
            ):
                is_wm = True
            elif rep_img and ip.cov >= 0.15 and ip.in_center and (
                sm_alpha <= 0.55
                or ip.eff_ca <= 0.55
                or (p02_l >= 0.55 and white_fr >= 0.40 and (overlaps_body or ip.eff_bm in ("/Multiply", "/Darken")))
            ):
                is_wm = True
            elif (
                ip.cov >= 0.10
                and ip.cov < 0.85
                and ip.in_center
                and overlaps_body
                and ip.eff_bm in ("/Multiply", "/Darken")
                and p02_l >= 0.50
                and white_fr >= 0.40
            ):
                is_wm = True

            if is_wm:
                wm_img_keys.add((ip.container_key, ip.inst_idx))

        # Update all_images_wm on Form placements
        form_all_imgs_wm: Dict[Any, bool] = {}
        for ck, imps in img_by_container.items():
            form_all_imgs_wm[ck] = bool(imps) and all((imp.container_key, imp.inst_idx) in wm_img_keys for imp in imps)

        # Evaluate Form placements (Layers 1 & 3)
        removed_form_cks: set[Any] = set()
        for fp in form_placements:
            crop_p, _ = _get_page_boxes(pdf.pages[fp.page_idx])
            crop_area_p = max(1.0, _bbox_area(crop_p))
            excl = obvious_wm_ids_by_page[fp.page_idx] | fp.inner_content_ids | {fp.elem_id}
            overlaps_body = page_bbox_indices[fp.page_idx].overlaps(fp.painted_vbbox, excl)
            rep_form = num_pages >= 2 and len(form_pages_map.get(fp.og, ())) >= rep_thresh
            all_imgs_wm_here = form_all_imgs_wm.get(fp.child_ck, fp.all_images_wm)

            is_wm = False
            if fp.in_layer1:
                is_wm = True
            elif fp.eff_ca <= 0.30 and fp.in_center and fp.area >= 0.05 * crop_area_p and (
                rep_form or fp.has_diagonal_text or all_imgs_wm_here or fp.has_opaque_fills or not fp.has_strokes
            ):
                is_wm = True
            elif (
                fp.eff_CA <= 0.30
                and fp.has_strokes
                and not fp.has_opaque_fills
                and fp.in_center
                and fp.area >= 0.08 * crop_area_p
                and (rep_form or fp.has_diagonal_text)
            ):
                is_wm = True
            elif (
                0.30 < fp.eff_ca <= 0.55
                and fp.in_center
                and fp.area >= 0.08 * crop_area_p
                and (rep_form or overlaps_body or (fp.has_diagonal_text and fp.min_orig_y >= 0.40))
            ):
                is_wm = True
            elif (
                rep_form
                and (0.06 * crop_area_p <= fp.area < 0.85 * crop_area_p)
                and fp.in_center
                and (
                    fp.inner_eff_ca_max <= 0.55
                    or fp.min_orig_y >= 0.35
                    or fp.has_diagonal_text
                    or (all_imgs_wm_here and not fp.has_opaque_fills and not fp.has_strokes)
                )
            ):
                is_wm = True

            if is_wm:
                plan.do_strip_keys.add((fp.container_key, fp.inst_idx))
                removed_form_cks.add(fp.child_ck)

        # Evaluate TextClusters (Layers 1 & 4)
        for tc in text_clusters:
            if tc.in_layer1:
                for idx in tc.inst_indices:
                    plan.text_strip_keys.add((tc.container_key, idx))
                plan.text_cluster_count_by_container[tc.container_key] = plan.text_cluster_count_by_container.get(tc.container_key, 0) + 1
                continue

            crop_p, _ = _get_page_boxes(pdf.pages[tc.page_idx])
            vis_w_p, vis_h_p = _visual_dims(crop_p, int(pdf.pages[tc.page_idx].get("/Rotate", 0)) % 360)
            in_ctr = self._in_center_visual(tc.vbbox, vis_w_p, vis_h_p)
            excl = obvious_wm_ids_by_page[tc.page_idx] | {tc.elem_id}
            overlaps_body = page_bbox_indices[tc.page_idx].overlaps(tc.vbbox, excl)
            rep_txt = num_pages >= 2 and len(text_sig_pages.get(_text_sig(tc), ())) >= rep_thresh

            is_wm = False
            if tc.surf_orig_y >= 0.45:
                if tc.eff_ca <= 0.35 and (
                    tc.is_diagonal or tc.eff_fs >= 22.0 or (in_ctr and overlaps_body) or rep_txt
                ):
                    is_wm = True
                elif tc.is_diagonal and (tc.eff_fs >= 20.0 or rep_txt) and (tc.orig_y >= 0.30 or tc.eff_ca <= 0.55):
                    is_wm = True
                elif (
                    tc.eff_fs >= 24.0
                    and in_ctr
                    and tc.char_count >= 4
                    and (tc.orig_y >= 0.42 or tc.eff_ca <= 0.45)
                    and (overlaps_body or rep_txt)
                ):
                    is_wm = True
                elif (
                    rep_txt
                    and in_ctr
                    and (tc.orig_y >= 0.42 or tc.eff_ca <= 0.45)
                    and (tc.eff_fs >= 14.0 or overlaps_body)
                ):
                    is_wm = True
            else:
                # Already-dark surface guard: preserve bright banner ink, remove low-contrast / low-alpha watermarks
                if tc.eff_ca <= 0.35:
                    is_wm = True
                else:
                    cr = wcag_contrast(tc.orig_rgb, tc.surf_mapped_rgb)
                    if cr < 5.0 and ((tc.is_diagonal and tc.eff_fs >= 20.0) or (rep_txt and in_ctr and overlaps_body)):
                        is_wm = True

            if is_wm:
                for idx, adv in zip(tc.inst_indices, tc.adv_1000_list):
                    plan.text_strip_keys.add((tc.container_key, idx))
                    plan.text_adv_map[(tc.container_key, idx)] = adv
                plan.text_cluster_count_by_container[tc.container_key] = plan.text_cluster_count_by_container.get(tc.container_key, 0) + 1

        # Evaluate Layer 5: Flattened outlined-glyph / translucent vector-path watermarks
        if path_items:
            page_vis_dims: Dict[int, Tuple[float, float]] = {}
            for p_i in {pi.page_idx for pi in path_items}:
                cp, _ = _get_page_boxes(pdf.pages[p_i])
                page_vis_dims[p_i] = _visual_dims(cp, int(pdf.pages[p_i].get("/Rotate", 0)) % 360)

            # O(N) prototype bucketing for cross-page repetition (Path A)
            # proto tuple: [cx, cy, w, h, ca, rgb, c_cnt, l_cnt, s_cnt, set_of_pages]
            proto_buckets: Dict[Tuple[bool, bool, int], List[List[Any]]] = {}
            item_proto_id: Dict[int, Tuple[Tuple[bool, bool, int], int]] = {}
            non_re_paths = [pi for pi in path_items if not pi.is_rotated_thin_rect]
            rot_re_paths_by_ck: Dict[Any, List[_WmPathItem]] = {}
            for pi in path_items:
                if pi.is_rotated_thin_rect:
                    rot_re_paths_by_ck.setdefault(pi.container_key, []).append(pi)

            if num_pages >= 2:
                for pi in non_re_paths:
                    vw, vh = page_vis_dims[pi.page_idx]
                    vw = max(1.0, vw)
                    vh = max(1.0, vh)
                    cx = (0.5 * (pi.vbbox[0] + pi.vbbox[2])) / vw
                    cy = (0.5 * (pi.vbbox[1] + pi.vbbox[3])) / vh
                    pw_n = (pi.vbbox[2] - pi.vbbox[0]) / vw
                    ph_n = (pi.vbbox[3] - pi.vbbox[1]) / vh
                    bx = int(cx / 0.04)
                    is_curved = pi.curve_count > 0
                    matched_key: Optional[Tuple[Tuple[bool, bool, int], int]] = None
                    for nb in (bx - 1, bx, bx + 1):
                        bk = (pi.is_stroke_only, is_curved, nb)
                        plist = proto_buckets.get(bk)
                        if not plist:
                            continue
                        for pidx, pr in enumerate(plist):
                            if (
                                abs(cx - pr[0]) <= 0.02
                                and abs(cy - pr[1]) <= 0.02
                                and abs(pw_n - pr[2]) <= 0.02
                                and abs(ph_n - pr[3]) <= 0.02
                                and abs(pi.explicit_ca - pr[4]) <= 0.025
                                and max(
                                    abs(pi.fill_rgb[0] - pr[5][0]),
                                    abs(pi.fill_rgb[1] - pr[5][1]),
                                    abs(pi.fill_rgb[2] - pr[5][2]),
                                ) <= 0.04
                                and abs(pi.curve_count - pr[6]) <= max(1.0, 0.15 * max(pi.curve_count, pr[6]))
                                and abs(pi.line_count - pr[7]) <= max(1.0, 0.15 * max(pi.line_count, pr[7]))
                                and abs(pi.subpath_count - pr[8]) <= max(1, int(0.15 * max(pi.subpath_count, pr[8])))
                            ):
                                pr[9].add(pi.page_idx)
                                matched_key = (bk, pidx)
                                break
                        if matched_key is not None:
                            break
                    if matched_key is None:
                        bk = (pi.is_stroke_only, is_curved, bx)
                        plist = proto_buckets.setdefault(bk, [])
                        plist.append([cx, cy, pw_n, ph_n, pi.explicit_ca, pi.fill_rgb, pi.curve_count, pi.line_count, pi.subpath_count, {pi.page_idx}])
                        matched_key = (bk, len(plist) - 1)
                    item_proto_id[id(pi)] = matched_key

            # Group non-re items per container by tolerance style matching
            paths_by_ck: Dict[Any, List[_WmPathItem]] = {}
            for pi in non_re_paths:
                paths_by_ck.setdefault(pi.container_key, []).append(pi)

            def _in_center_l5(vb: BBox, vw: float, vh: float) -> bool:
                margin = 0.16 if vw > vh else 0.12
                return (
                    vb[2] > margin * vw
                    and vb[0] < (1.0 - margin) * vw
                    and vb[3] > margin * vh
                    and vb[1] < (1.0 - margin) * vh
                )

            def _rgb_sat(rgb: RGB) -> float:
                mx = max(rgb)
                return (mx - min(rgb)) / mx if mx > 1e-6 else 0.0

            def _group_union_bbox(grp: Sequence[_WmPathItem]) -> BBox:
                return (
                    min(p.vbbox[0] for p in grp),
                    min(p.vbbox[1] for p in grp),
                    max(p.vbbox[2] for p in grp),
                    max(p.vbbox[3] for p in grp),
                )

            def _is_group_collinear(grp: Sequence[_WmPathItem]) -> Tuple[bool, bool]:
                """Return (is_collinear, is_diagonal_collinear)."""
                if len(grp) == 1:
                    recs = grp[0].subpath_records
                    pts_c = [(r[0], r[1]) for r in recs]
                else:
                    pts_c = [(0.5 * (p.vbbox[0] + p.vbbox[2]), 0.5 * (p.vbbox[1] + p.vbbox[3])) for p in grp]
                if len(pts_c) < 3:
                    return (False, False)
                expl, ang, ortho = _pca_line_metrics(pts_c)
                is_col = (expl >= 0.94) and (ortho <= 0.25)
                is_diag = is_col and (12.0 <= ang <= 78.0)
                return (is_col, is_diag)

            def _shape_variety_ok(grp: Sequence[_WmPathItem], min_req_4: int = 2) -> bool:
                if len(grp) == 1:
                    recs = grp[0].subpath_records
                    if len(recs) < 4:
                        return False
                    uniq = {(r[2], r[3]) for r in recs}
                    return len(uniq) >= (min_req_4 if len(recs) == 4 else 3)
                uniq_g = {(p.curve_count, p.line_count, p.subpath_count) for p in grp}
                if len(grp) == 4:
                    return len(uniq_g) >= min_req_4
                if len(grp) >= 5:
                    return len(uniq_g) >= 3
                return True

            for ck, c_items in paths_by_ck.items():
                # Tolerance clustering by (is_stroke_only, explicit_ca, fill_rgb)
                style_groups: List[List[_WmPathItem]] = []
                for pi in c_items:
                    placed = False
                    for sg in style_groups:
                        ref = sg[0]
                        if (
                            pi.is_stroke_only == ref.is_stroke_only
                            and abs(pi.explicit_ca - ref.explicit_ca) <= 0.02
                            and max(
                                abs(pi.fill_rgb[0] - ref.fill_rgb[0]),
                                abs(pi.fill_rgb[1] - ref.fill_rgb[1]),
                                abs(pi.fill_rgb[2] - ref.fill_rgb[2]),
                            ) <= 0.03
                        ):
                            sg.append(pi)
                            placed = True
                            break
                    if not placed:
                        style_groups.append([pi])

                for sg in style_groups:
                    p_i = sg[0].page_idx
                    vw, vh = page_vis_dims[p_i]
                    vw = max(1.0, vw)
                    vh = max(1.0, vh)
                    excl_ids = obvious_wm_ids_by_page[p_i] | path_ids_by_page[p_i]

                    # Separate repeated subset (Path A)
                    rep_grp: List[_WmPathItem] = []
                    if num_pages >= 2:
                        for pi in sg:
                            pk = item_proto_id.get(id(pi))
                            if pk is not None:
                                pr = proto_buckets[pk[0]][pk[1]]
                                if len(pr[9]) >= rep_thresh:
                                    rep_grp.append(pi)

                    def _check_cluster_remove(grp: Sequence[_WmPathItem], is_repeated: bool) -> bool:
                        if not grp:
                            return False
                        ub = _group_union_bbox(grp)
                        if not _in_center_l5(ub, vw, vh):
                            return False
                        ub_w = ub[2] - ub[0]
                        ub_h = ub[3] - ub[1]
                        span_frac = max(ub_w / vw, ub_h / vh)
                        total_c = sum(p.curve_count for p in grp)
                        total_sp = sum(p.subpath_count for p in grp)
                        med_ca = sorted(p.explicit_ca for p in grp)[len(grp) // 2]
                        med_surf_y = sorted(p.surf_orig_y for p in grp)[len(grp) // 2]
                        med_y = sorted(p.orig_y for p in grp)[len(grp) // 2]
                        rep_item = grp[len(grp) // 2]
                        overlaps = page_bbox_indices[p_i].overlaps(ub, excl_ids)
                        is_col, is_diag = _is_group_collinear(grp)

                        # Dark-surface guard (mirroring Layer 4)
                        if med_surf_y < 0.35:
                            if med_ca > 0.65:
                                return False
                            if med_ca > 0.35 and wcag_contrast(rep_item.fill_rgb, rep_item.surf_mapped_rgb) >= 5.0:
                                return False

                        if is_repeated:
                            # Path A: cross-page repeated flattened paths
                            has_word_shape = (len(grp) >= 3 and total_c >= 4) or (
                                any(p.curve_count >= 12 for p in grp) and max(ub_w, ub_h) >= 0.25 * min(vw, vh)
                            )
                            if not has_word_shape:
                                return False
                            if len(grp) >= 4 and not is_diag:
                                uniq_r = {(p.curve_count, p.line_count, p.subpath_count) for p in grp}
                                if len(uniq_r) == 1 and med_ca > 0.35:
                                    return False
                            if med_ca > 0.65:
                                # Opaque repeated paths: require pastel/light luminance AND body overlap or large diagonal word
                                if not (med_y >= 0.45 or (med_y >= 0.30 and _rgb_sat(rep_item.fill_rgb) <= 0.60)):
                                    return False
                                return overlaps or (is_diag and span_frac >= 0.30)
                            if med_ca <= 0.35:
                                return overlaps or is_diag or span_frac >= 0.35
                            return overlaps or is_diag

                        # Path B: single-page / non-repeating fallback
                        if med_ca > 0.58:
                            return False
                        if span_frac < 0.30 or total_c < 16:
                            return False
                        if len(grp) == 1:
                            if total_sp < 4 or total_c < 20:
                                return False
                            avg_c = total_c / max(1, total_sp)
                        elif len(grp) >= 4:
                            avg_c = total_c / len(grp)
                        else:
                            return False
                        if not _shape_variety_ok(grp, min_req_4=2):
                            return False
                        if not is_col:
                            return False
                        return is_diag or (overlaps and avg_c >= 6.0)

                    chosen_groups: List[List[_WmPathItem]] = []
                    if rep_grp and _check_cluster_remove(rep_grp, is_repeated=True):
                        chosen_groups.append(rep_grp)
                    elif _check_cluster_remove(sg, is_repeated=False):
                        chosen_groups.append(sg)
                    elif len(sg) > 1:
                        # Isolate compound word paths and contiguous runs so distinct same-color watermarks
                        # (or a watermark sharing color/alpha with a chart) are evaluated independently.
                        sg_sorted = sorted(sg, key=lambda item: item.start_idx)
                        sub_runs: List[List[_WmPathItem]] = []
                        for item in sg_sorted:
                            is_comp = item.subpath_count >= 4 and item.curve_count >= 20
                            if is_comp:
                                sub_runs.append([item])
                            elif sub_runs and not (sub_runs[-1][0].subpath_count >= 4 and sub_runs[-1][0].curve_count >= 20):
                                prev = sub_runs[-1][-1]
                                pcx = 0.5 * (prev.vbbox[0] + prev.vbbox[2])
                                pcy = 0.5 * (prev.vbbox[1] + prev.vbbox[3])
                                icx = 0.5 * (item.vbbox[0] + item.vbbox[2])
                                icy = 0.5 * (item.vbbox[1] + item.vbbox[3])
                                if (
                                    item.has_stroke == prev.has_stroke
                                    and (item.start_idx - prev.end_idx) <= 40
                                    and math.hypot(icx - pcx, icy - pcy) <= 0.28 * min(vw, vh)
                                ):
                                    sub_runs[-1].append(item)
                                else:
                                    sub_runs.append([item])
                            else:
                                sub_runs.append([item])
                        if len(sub_runs) > 1:
                            for sr in sub_runs:
                                if _check_cluster_remove(sr, is_repeated=False):
                                    chosen_groups.append(sr)

                    if chosen_groups:
                        spans_out = plan.path_strip_spans_by_container.setdefault(ck, [])
                        spans_seen = set(spans_out)
                        for chosen_grp in chosen_groups:
                            ub_sel = _group_union_bbox(chosen_grp)
                            for pi in chosen_grp:
                                sp_t = (pi.start_idx, pi.end_idx)
                                if sp_t not in spans_seen:
                                    spans_out.append(sp_t)
                                    spans_seen.add(sp_t)
                            # Attach matching rotated thin `re` glyph stems (e.g., I/H/L/T/-) inside triggered cluster bbox
                            ref0 = chosen_grp[0]
                            for rpi in rot_re_paths_by_ck.get(ck, ()):
                                sp_r = (rpi.start_idx, rpi.end_idx)
                                if (
                                    sp_r not in spans_seen
                                    and abs(rpi.explicit_ca - ref0.explicit_ca) <= 0.03
                                    and max(
                                        abs(rpi.fill_rgb[0] - ref0.fill_rgb[0]),
                                        abs(rpi.fill_rgb[1] - ref0.fill_rgb[1]),
                                        abs(rpi.fill_rgb[2] - ref0.fill_rgb[2]),
                                    ) <= 0.04
                                    and (
                                        rpi.vbbox[2] + 4.0 >= ub_sel[0]
                                        and rpi.vbbox[0] - 4.0 <= ub_sel[2]
                                        and rpi.vbbox[3] + 4.0 >= ub_sel[1]
                                        and rpi.vbbox[1] - 4.0 <= ub_sel[3]
                                    )
                                ):
                                    spans_out.append(sp_r)
                                    spans_seen.add(sp_r)
                            plan.path_cluster_count_by_container[ck] = plan.path_cluster_count_by_container.get(ck, 0) + 1

        # Add non-Form-removed Image Do keys & BDC spans into plan
        for ck, idx in wm_img_keys:
            plan.do_strip_keys.add((ck, idx))
        for sp in bdc_spans:
            plan.bdc_spans_by_container.setdefault(sp.container_key, []).append(sp)
            plan.removed_ocg_objgens.update(sp.ocg_objgens)

        # Compute recursive stripped signatures for kept Forms
        sig_memo: Dict[Any, Any] = {}

        def compute_ck_sig(ck: Any) -> Any:
            if ck in sig_memo:
                return sig_memo[ck]
            if ck in removed_form_cks:
                sig_memo[ck] = None
                return None
            do_i = tuple(sorted(idx for c, idx in plan.do_strip_keys if c == ck))
            tx_i = tuple(sorted(idx for c, idx in plan.text_strip_keys if c == ck))
            pa_i = tuple(sorted(plan.path_strip_spans_by_container.get(ck, ())))
            bd_i = tuple(sorted((s.start_idx, s.end_idx, s.balanced) for s in plan.bdc_spans_by_container.get(ck, ())))
            child_sigs: List[Tuple[int, Any]] = []
            for child_ck, do_idx, child_xobj in form_call_links.get(ck, ()):
                if (ck, do_idx) in plan.do_strip_keys:
                    continue
                csig = compute_ck_sig(child_ck)
                if csig is not None:
                    plan.kept_form_calls[(ck, do_idx)] = (child_xobj, child_ck, csig)
                    child_sigs.append((do_idx, csig))
            if not do_i and not tx_i and not pa_i and not bd_i and not child_sigs:
                sig_memo[ck] = None
                return None
            sig = (do_i, tx_i, pa_i, bd_i, tuple(sorted(child_sigs)))
            sig_memo[ck] = sig
            return sig

        for p_idx in range(num_pages):
            compute_ck_sig(("page", p_idx))

        plan.total_targets = (
            len(plan.do_strip_keys)
            + len(plan.text_strip_keys)
            + sum(len(v) for v in plan.path_strip_spans_by_container.values())
            + sum(len(v) for v in plan.bdc_spans_by_container.values())
            + len(plan.kept_form_calls)
            + sum(plan.annot_count_by_page.values())
        )
        return plan

    def _strip_stream_watermarks(
        self,
        pdf: pikepdf.Pdf,
        insts: List[Any],
        container_key: Any,
        resources: Optional[pikepdf.Dictionary],
        parent_resources: Optional[pikepdf.Dictionary],
        plan: _WmPlan,
        form_clone_cache: Dict[Any, Tuple[pikepdf.Stream, int]],
        visited_forms: set,
    ) -> Tuple[List[Any], int, bool]:
        """Strip targeted watermarks from an instruction sequence safely; returns (new_insts, removed_count, modified)."""
        spans = sorted(plan.bdc_spans_by_container.get(container_key, ()), key=lambda s: s.start_idx)
        span_by_start = {s.start_idx: s for s in spans}
        path_spans = plan.path_strip_spans_by_container.get(container_key, ())
        has_do = any(c == container_key for c, _ in plan.do_strip_keys)
        has_tx = any(c == container_key for c, _ in plan.text_strip_keys)
        has_pa = bool(path_spans)
        has_kf = any(c == container_key for c, _ in plan.kept_form_calls)
        if not spans and not has_do and not has_tx and not has_pa and not has_kf:
            return insts, 0, False

        path_strip_indices: set[int] = set()
        for ps_i, pe_i in path_spans:
            path_strip_indices.update(range(ps_i, pe_i + 1))

        _PERSISTENT_STATE_OPS = frozenset({
            "rg", "RG", "g", "G", "k", "K", "cs", "CS", "sc", "scn", "SC", "SCN",
            "gs", "w", "Tr", "Tf", "TL", "Tc", "Tw", "Tz", "Ts", "i", "j", "J", "M", "d", "ri",
        })
        _TEXT_SHOW_OPS = frozenset({"Tj", "TJ", "'", '"'})
        _TEXT_POS_BREAK_OPS = frozenset({"Td", "TD", "Tm", "T*", "ET"})

        out: List[Any] = []
        removed_count = 0
        modified = False
        removed_xobj_names: set = set()
        removed_prop_names: set = set()
        kept_xobj_names: set = set()
        kept_prop_names: set = set()

        idx = 0
        n_inst = len(insts)
        in_unbal_span_end: Optional[int] = None
        unbal_path_buf: List[Any] = []
        unbal_pending_clip = False

        # BT..ET lookahead helper
        while idx < n_inst:
            inst = insts[idx]

            # 1) Balanced BDC/BMC..EMC removal
            if idx in span_by_start and in_unbal_span_end is None:
                sp = span_by_start[idx]
                if len(inst.operands) >= 2 and inst.operands[0] == Name.OC and isinstance(inst.operands[1], pikepdf.Name):
                    removed_prop_names.add(inst.operands[1])
                if sp.balanced:
                    # Collect any Do names inside removed span for pruning check
                    for k_i in range(sp.start_idx, sp.end_idx + 1):
                        ki = insts[k_i]
                        if not isinstance(ki, ContentStreamInlineImage) and str(ki.operator) == "Do" and ki.operands:
                            removed_xobj_names.add(ki.operands[0])
                    idx = sp.end_idx + 1
                    removed_count += 1
                    modified = True
                    continue
                else:
                    in_unbal_span_end = sp.end_idx
                    removed_count += 1
                    modified = True
                    idx += 1
                    continue

            if in_unbal_span_end is not None:
                if idx == in_unbal_span_end:
                    in_unbal_span_end = None
                    unbal_path_buf = []
                    unbal_pending_clip = False
                    idx += 1
                    continue
                if isinstance(inst, ContentStreamInlineImage):
                    idx += 1
                    continue
                uop = str(inst.operator)
                if uop in ("m", "l", "c", "v", "y", "re", "h"):
                    unbal_path_buf.append(inst)
                    idx += 1
                    continue
                if uop in ("W", "W*"):
                    unbal_pending_clip = True
                    unbal_path_buf.append(inst)
                    idx += 1
                    continue
                if uop == "n":
                    if unbal_pending_clip:
                        out.extend(unbal_path_buf)
                        out.append(inst)
                    unbal_path_buf = []
                    unbal_pending_clip = False
                    idx += 1
                    continue
                if uop in ("f", "F", "f*", "S", "s", "B", "B*", "b", "b*"):
                    if unbal_pending_clip:
                        out.extend(unbal_path_buf)
                        out.append(ContentStreamInstruction([], Operator("n")))
                    unbal_path_buf = []
                    unbal_pending_clip = False
                    idx += 1
                    continue
                if uop in _TEXT_SHOW_OPS or uop in ("Do", "sh"):
                    if uop == "Do" and inst.operands:
                        removed_xobj_names.add(inst.operands[0])
                    idx += 1
                    continue
                out.append(inst)
                idx += 1
                continue

            if isinstance(inst, ContentStreamInlineImage):
                out.append(inst)
                idx += 1
                continue

            op = str(inst.operator)
            args = inst.operands

            # 2) Track kept /Properties for safe pruning
            if op == "BDC" and len(args) >= 2 and isinstance(args[1], pikepdf.Name):
                kept_prop_names.add(args[1])

            # 2.5) Layer 5 flattened outlined-glyph / translucent vector-path removal
            if idx in path_strip_indices and op in _PATH_OPS_AND_PAINT:
                modified = True
                idx += 1
                continue

            # 3) Do (Image or Form)
            if op == "Do" and args:
                xname = args[0]
                if (container_key, idx) in plan.do_strip_keys:
                    removed_xobj_names.add(xname)
                    removed_count += 1
                    modified = True
                    idx += 1
                    continue
                if (container_key, idx) in plan.kept_form_calls:
                    orig_xobj, child_ck, csig = plan.kept_form_calls[(container_key, idx)]
                    cache_k = (orig_xobj.objgen, csig)
                    f_rm_cached = 0
                    if cache_k in form_clone_cache:
                        cloned_form, f_rm_cached = form_clone_cache[cache_k]
                    elif orig_xobj.objgen not in visited_forms:
                        visited_forms.add(orig_xobj.objgen)
                        form_copy = pdf.make_indirect(copy.copy(orig_xobj))
                        orig_f_res = orig_xobj.get("/Resources")
                        cloned_f_res = _clone_resource_dict(orig_f_res) if orig_f_res is not None else None
                        try:
                            f_insts = pikepdf.parse_content_stream(orig_xobj)
                        except Exception:
                            f_insts = []
                        new_f_insts, f_rm, f_mod = self._strip_stream_watermarks(
                            pdf=pdf,
                            insts=f_insts,
                            container_key=child_ck,
                            resources=cloned_f_res,
                            parent_resources=resources or parent_resources,
                            plan=plan,
                            form_clone_cache=form_clone_cache,
                            visited_forms=visited_forms,
                        )
                        visited_forms.discard(orig_xobj.objgen)
                        if f_mod:
                            form_copy.write(pikepdf.unparse_content_stream(new_f_insts))
                            if cloned_f_res is not None:
                                form_copy[Name.Resources] = cloned_f_res
                            f_rm_cached = f_rm
                        cloned_form = form_copy
                        form_clone_cache[cache_k] = (cloned_form, f_rm_cached)
                    else:
                        cloned_form = orig_xobj

                    # Bind unique non-colliding XObject key if resources exist
                    if resources is not None:
                        if "/XObject" not in resources:
                            resources[Name.XObject] = pikepdf.Dictionary()
                        xmap = resources["/XObject"]
                        new_xname = Name(f"{xname}_wmc{idx}")
                        while new_xname in xmap:
                            new_xname = Name(f"{new_xname}_1")
                        xmap[new_xname] = cloned_form
                        kept_xobj_names.add(new_xname)
                        removed_xobj_names.add(xname)
                        out.append(ContentStreamInstruction([new_xname], Operator("Do")))
                        removed_count += f_rm_cached
                        modified = True
                    else:
                        kept_xobj_names.add(xname)
                        out.append(inst)
                    idx += 1
                    continue

                kept_xobj_names.add(xname)
                out.append(inst)
                idx += 1
                continue

            # 4) BT .. ET block handling for Layer 4 text removal
            if op == "BT":
                bt_end = idx + 1
                while bt_end < n_inst:
                    b_inst = insts[bt_end]
                    if not isinstance(b_inst, ContentStreamInlineImage) and str(b_inst.operator) == "ET":
                        break
                    bt_end += 1
                if bt_end >= n_inst:
                    out.append(inst)
                    idx += 1
                    continue

                has_removed_in_bt = any(
                    (container_key, k_i) in plan.text_strip_keys for k_i in range(idx + 1, bt_end)
                )
                if not has_removed_in_bt:
                    out.extend(insts[idx : bt_end + 1])
                    idx = bt_end + 1
                    continue

                modified = True
                # Check surviving text-show ops & persistent state ops inside BT..ET
                surviving_shows: set[int] = set()
                has_persistent_state = False
                for k_i in range(idx + 1, bt_end):
                    bi = insts[k_i]
                    if isinstance(bi, ContentStreamInlineImage):
                        continue
                    bop = str(bi.operator)
                    if bop in _TEXT_SHOW_OPS and (container_key, k_i) not in plan.text_strip_keys:
                        surviving_shows.add(k_i)
                    elif bop in _PERSISTENT_STATE_OPS:
                        has_persistent_state = True

                if not surviving_shows and not has_persistent_state:
                    idx = bt_end + 1
                    continue

                out.append(inst)  # BT
                for k_i in range(idx + 1, bt_end):
                    bi = insts[k_i]
                    if isinstance(bi, ContentStreamInlineImage):
                        out.append(bi)
                        continue
                    bop = str(bi.operator)
                    bargs = bi.operands
                    if bop in _TEXT_SHOW_OPS and (container_key, k_i) in plan.text_strip_keys:
                        has_later_surviving = any(s_i > k_i for s_i in surviving_shows)
                        if bop == '"':
                            if len(bargs) >= 2:
                                out.append(ContentStreamInstruction([bargs[0]], Operator("Tw")))
                                out.append(ContentStreamInstruction([bargs[1]], Operator("Tc")))
                            if has_later_surviving:
                                out.append(ContentStreamInstruction([], Operator("T*")))
                        elif bop == "'":
                            if has_later_surviving:
                                out.append(ContentStreamInstruction([], Operator("T*")))
                        else:
                            # If directly followed by another surviving Tj/TJ before Td/TD/Tm/T*/ET, preserve horizontal advance
                            next_is_immediate_show = False
                            for m_i in range(k_i + 1, bt_end):
                                mi = insts[m_i]
                                if isinstance(mi, ContentStreamInlineImage):
                                    continue
                                mop = str(mi.operator)
                                if mop in _TEXT_POS_BREAK_OPS:
                                    break
                                if mop in _TEXT_SHOW_OPS:
                                    if m_i in surviving_shows:
                                        next_is_immediate_show = True
                                    break
                            if next_is_immediate_show:
                                adv1000 = plan.text_adv_map.get((container_key, k_i), 0.0)
                                if adv1000 > 0.01:
                                    out.append(
                                        ContentStreamInstruction(
                                            [pikepdf.Array([_fmt(-adv1000)])],
                                            Operator("TJ"),
                                        )
                                    )
                    elif not surviving_shows:
                        # Only emit persistent state ops if no text-show ops survive at all
                        if bop in _PERSISTENT_STATE_OPS:
                            out.append(bi)
                    else:
                        out.append(bi)

                out.append(insts[bt_end])  # ET
                idx = bt_end + 1
                continue

            out.append(inst)
            idx += 1

        if modified:
            removed_count += plan.text_cluster_count_by_container.get(container_key, 0)
            removed_count += plan.path_cluster_count_by_container.get(container_key, 0)

        # Prune unreferenced /XObject and /Properties keys directly from cloned resources
        if modified and resources is not None:
            if "/XObject" in resources and isinstance(resources["/XObject"], pikepdf.Dictionary):
                for rn in removed_xobj_names:
                    if rn not in kept_xobj_names and rn in resources["/XObject"]:
                        del resources["/XObject"][rn]
            if "/Properties" in resources and isinstance(resources["/Properties"], pikepdf.Dictionary):
                for pn in removed_prop_names:
                    if pn not in kept_prop_names and pn in resources["/Properties"]:
                        del resources["/Properties"][pn]

        return out, removed_count, modified

    @staticmethod
    def _prune_watermark_ocgs(pdf: pikepdf.Pdf, candidate_ogs: set) -> None:
        if not candidate_ogs:
            return
        ocp = pdf.Root.get("/OCProperties")
        if not isinstance(ocp, pikepdf.Dictionary):
            return

        # Confirm candidate OCGs are no longer referenced in surviving page/Form /Properties or /XObject /OC
        still_used: set = set()
        for page in pdf.pages:
            res = _effective_resources(page)
            if not res:
                continue
            for sub_key in ("/Properties", "/XObject"):
                sub = res.get(sub_key)
                if not isinstance(sub, pikepdf.Dictionary):
                    continue
                for val in sub.values():
                    if isinstance(val, pikepdf.Dictionary) and val.objgen in candidate_ogs:
                        still_used.add(val.objgen)
                    elif isinstance(val, pikepdf.Stream) and "/OC" in val:
                        DarkModeConverter._collect_ocg_objgens(val["/OC"], still_used)

        dead_ogs = candidate_ogs - still_used
        if not dead_ogs:
            return

        def _filter_ocg_array(arr: Any) -> None:
            if not isinstance(arr, pikepdf.Array):
                return
            keep = []
            for item in arr:
                if isinstance(item, pikepdf.Array):
                    _filter_ocg_array(item)
                    if len(item) > 0:
                        keep.append(item)
                elif isinstance(item, pikepdf.Object) and item.objgen in dead_ogs:
                    continue
                else:
                    keep.append(item)
            if len(keep) != len(arr):
                arr.clear()
                arr.extend(keep)

        _filter_ocg_array(ocp.get("/OCGs"))
        d_dict = ocp.get("/D")
        if isinstance(d_dict, pikepdf.Dictionary):
            for k in ("/ON", "/OFF", "/Order"):
                _filter_ocg_array(d_dict.get(k))

    def _strip_pdf_watermarks(
        self,
        pdf: pikepdf.Pdf,
        plan: _WmPlan,
        progress_callback: Optional[Callable[[ProgressUpdate], None]] = None,
    ) -> int:
        """Apply watermark strip plan across pages, kept Forms, /Annots, and /OCProperties."""
        total_pages = len(pdf.pages)
        if progress_callback is not None:
            progress_callback(ProgressUpdate("Removing watermarks", 0, total_pages))

        total_removed = 0
        form_clone_cache: Dict[Any, Tuple[pikepdf.Stream, int]] = {}

        for p_idx, page in enumerate(pdf.pages):
            ck = ("page", p_idx)
            has_stream_targets = (
                any(c == ck for c, _ in plan.do_strip_keys)
                or any(c == ck for c, _ in plan.text_strip_keys)
                or bool(plan.path_strip_spans_by_container.get(ck))
                or bool(plan.bdc_spans_by_container.get(ck))
                or any(c == ck for c, _ in plan.kept_form_calls)
            )
            if has_stream_targets:
                res = _clone_resource_dict(_effective_resources(page))
                page[Name.Resources] = res
                try:
                    insts = pikepdf.parse_content_stream(page)
                except Exception:
                    insts = []
                new_insts, p_rm, p_mod = self._strip_stream_watermarks(
                    pdf=pdf,
                    insts=insts,
                    container_key=ck,
                    resources=res,
                    parent_resources=res,
                    plan=plan,
                    form_clone_cache=form_clone_cache,
                    visited_forms=set(),
                )
                if p_mod:
                    page[Name.Contents] = pdf.make_stream(pikepdf.unparse_content_stream(new_insts))
                    total_removed += p_rm

            rm_ann_indices = plan.annot_remove_by_page.get(p_idx)
            if rm_ann_indices:
                annots = page.get("/Annots")
                if isinstance(annots, pikepdf.Array):
                    kept = [a for i, a in enumerate(annots) if i not in rm_ann_indices]
                    if kept:
                        page[Name.Annots] = pikepdf.Array(kept)
                    else:
                        del page["/Annots"]
                    total_removed += plan.annot_count_by_page.get(p_idx, 0)

            if progress_callback is not None:
                progress_callback(ProgressUpdate("Removing watermarks", p_idx + 1, total_pages))

        self._prune_watermark_ocgs(pdf, plan.removed_ocg_objgens)
        return total_removed

    @staticmethod
    def _eval_shading_at_t(fn_obj: Any, t: float, cs: ColorSpec) -> Optional[RGB]:
        """Evaluate a ShadingType 2/3 /Function (scalar, Type 0/2/3/4, or Array) at parameter t."""
        if isinstance(fn_obj, pikepdf.Array):
            comps: List[float] = []
            for f in fn_obj:
                res = _eval_pdf_function(f, [t])
                if not res:
                    return None
                comps.append(res[0])
            return _eval_color_operands(cs, comps)
        vals = _eval_pdf_function(fn_obj, [t])
        if vals is None:
            return None
        return _eval_color_operands(cs, vals)

    def _is_simple_2stop_shading(self, sh_obj: Any, resources: Optional[pikepdf.Dictionary]) -> bool:
        """Return True iff sh_obj is a ShadingType 2/3 gradient in a supported colorspace & evaluable function."""
        if not isinstance(sh_obj, pikepdf.Dictionary):
            return False
        stype = int(sh_obj.get("/ShadingType", 0))
        if stype not in (2, 3):
            return False
        cs = _resolve_colorspace(sh_obj.get("/ColorSpace", Name.DeviceRGB), resources)
        if cs.kind not in ("DeviceRGB", "DeviceGray", "DeviceCMYK", "CalGray", "Lab", "Separation", "DeviceN"):
            return False
        fn = sh_obj.get("/Function")
        if fn is None:
            return False
        dom = [float(x) for x in sh_obj.get("/Domain", [0.0, 1.0])]
        d0 = dom[0] if len(dom) >= 2 else 0.0
        d1 = dom[1] if len(dom) >= 2 else 1.0
        return (
            self._eval_shading_at_t(fn, d0, cs) is not None
            and self._eval_shading_at_t(fn, d1, cs) is not None
        )

    def _adapt_simple_shading(
        self, pdf: pikepdf.Pdf, sh_obj: pikepdf.Dictionary, resources: Optional[pikepdf.Dictionary]
    ) -> Tuple[pikepdf.Dictionary, RGB, float]:
        """Clone a ShadingType 2/3 dictionary, map stops into theme dark surfaces, and convert to DeviceRGB."""
        og = sh_obj.objgen
        if og != (0, 0) and og in self._shading_cache:
            return self._shading_cache[og]

        cs = _resolve_colorspace(sh_obj.get("/ColorSpace", Name.DeviceRGB), resources)
        fn = sh_obj["/Function"]
        sh_dom = [float(x) for x in sh_obj.get("/Domain", [0.0, 1.0])]
        sd0 = sh_dom[0] if len(sh_dom) >= 2 else 0.0
        sd1 = sh_dom[1] if len(sh_dom) >= 2 else 1.0

        is_exact_2stop = (
            isinstance(fn, pikepdf.Dictionary)
            and int(fn.get("/FunctionType", 0)) == 2
            and float(fn.get("/N", 1.0)) == 1.0
            and [float(x) for x in fn.get("/Domain", [0.0, 1.0])][:2] == [0.0, 1.0]
            and sd0 == 0.0
            and sd1 == 1.0
        )

        # Preserve exact hard stops on FunctionType 3 stitching functions built from linear FunctionType 2 ramps
        # (e.g., Chromium/Skia table border + cell padding gradients with duplicate /Bounds entries).
        is_exact_stitched_linear = False
        st_subs: List[pikepdf.Dictionary] = []
        st_bounds: List[float] = []
        if (
            not is_exact_2stop
            and isinstance(fn, pikepdf.Dictionary)
            and int(fn.get("/FunctionType", 0)) == 3
            and [float(x) for x in fn.get("/Domain", [0.0, 1.0])][:2] == [0.0, 1.0]
            and sd0 == 0.0
            and sd1 == 1.0
        ):
            raw_subs = fn.get("/Functions")
            raw_bounds = fn.get("/Bounds")
            if (
                isinstance(raw_subs, pikepdf.Array)
                and isinstance(raw_bounds, pikepdf.Array)
                and 1 <= len(raw_subs) <= 64
                and len(raw_bounds) == len(raw_subs) - 1
            ):
                all_lin = True
                cand_subs: List[pikepdf.Dictionary] = []
                for sf in raw_subs:
                    if not (
                        isinstance(sf, pikepdf.Dictionary)
                        and int(sf.get("/FunctionType", 0)) == 2
                        and float(sf.get("/N", 1.0)) == 1.0
                    ):
                        all_lin = False
                        break
                    cand_subs.append(sf)
                if all_lin:
                    is_exact_stitched_linear = True
                    st_subs = cand_subs
                    st_bounds = [float(b) for b in raw_bounds]

        if is_exact_2stop:
            c0_raw = [float(x) for x in fn.get("/C0", [0.0] * cs.n_comp)]
            c1_raw = [float(x) for x in fn.get("/C1", [1.0] * cs.n_comp)]
            rgb0 = _eval_color_operands(cs, c0_raw) or (0.0, 0.0, 0.0)
            rgb1 = _eval_color_operands(cs, c1_raw) or (1.0, 1.0, 1.0)
            m0 = map_color(rgb0, "surface", self.theme)
            m1 = map_color(rgb1, "surface", self.theme)
            fn_copy = copy.copy(fn)
            fn_copy[Name.C0] = pikepdf.Array([_fmt(m0[0]), _fmt(m0[1]), _fmt(m0[2])])
            fn_copy[Name.C1] = pikepdf.Array([_fmt(m1[0]), _fmt(m1[1]), _fmt(m1[2])])
            if "/Range" in fn_copy:
                fn_copy[Name.Range] = pikepdf.Array([0, 1, 0, 1, 0, 1])
            avg_mapped = (0.5 * (m0[0] + m1[0]), 0.5 * (m0[1] + m1[1]), 0.5 * (m0[2] + m1[2]))
            avg_orig_Y = 0.5 * (wcag_luminance(rgb0) + wcag_luminance(rgb1))
            new_fn_obj = fn_copy
        elif is_exact_stitched_linear:
            edges = [0.0, *st_bounds, 1.0]
            new_subs: List[pikepdf.Object] = []
            w_sum = 0.0
            m_acc = [0.0, 0.0, 0.0]
            y_acc = 0.0
            for idx_s, sf in enumerate(st_subs):
                c0_raw = [float(x) for x in sf.get("/C0", [0.0] * cs.n_comp)]
                c1_raw = [float(x) for x in sf.get("/C1", [1.0] * cs.n_comp)]
                rgb0 = _eval_color_operands(cs, c0_raw) or (0.0, 0.0, 0.0)
                rgb1 = _eval_color_operands(cs, c1_raw) or (1.0, 1.0, 1.0)
                m0 = map_color(rgb0, "surface", self.theme)
                m1 = map_color(rgb1, "surface", self.theme)
                sf_copy = copy.copy(sf)
                sf_copy[Name.C0] = pikepdf.Array([_fmt(m0[0]), _fmt(m0[1]), _fmt(m0[2])])
                sf_copy[Name.C1] = pikepdf.Array([_fmt(m1[0]), _fmt(m1[1]), _fmt(m1[2])])
                if "/Range" in sf_copy:
                    sf_copy[Name.Range] = pikepdf.Array([0, 1, 0, 1, 0, 1])
                new_subs.append(pdf.make_indirect(sf_copy))
                span_w = max(0.0, edges[idx_s + 1] - edges[idx_s])
                if span_w > 0.0:
                    w_sum += span_w
                    m_acc[0] += span_w * 0.5 * (m0[0] + m1[0])
                    m_acc[1] += span_w * 0.5 * (m0[1] + m1[1])
                    m_acc[2] += span_w * 0.5 * (m0[2] + m1[2])
                    y_acc += span_w * 0.5 * (wcag_luminance(rgb0) + wcag_luminance(rgb1))
            fn_copy = copy.copy(fn)
            fn_copy[Name.Functions] = pikepdf.Array(new_subs)
            if "/Range" in fn_copy:
                fn_copy[Name.Range] = pikepdf.Array([0, 1, 0, 1, 0, 1])
            if w_sum > 0.0:
                avg_mapped = (m_acc[0] / w_sum, m_acc[1] / w_sum, m_acc[2] / w_sum)
                avg_orig_Y = y_acc / w_sum
            else:
                avg_mapped = self.theme.bg
                avg_orig_Y = 1.0
            new_fn_obj = fn_copy
        else:
            n_seg = 16
            orig_samples: List[RGB] = []
            mapped_samples: List[RGB] = []
            ts: List[float] = []
            for k in range(n_seg + 1):
                tk = sd0 + (sd1 - sd0) * (float(k) / float(n_seg))
                ts.append(tk)
                rgb_k = self._eval_shading_at_t(fn, tk, cs) or (1.0, 1.0, 1.0)
                orig_samples.append(rgb_k)
                mapped_samples.append(map_color(rgb_k, "surface", self.theme))

            sub_fns: List[pikepdf.Object] = []
            encode_vals: List[float] = []
            for k in range(n_seg):
                mk0, mk1 = mapped_samples[k], mapped_samples[k + 1]
                sub_fns.append(
                    pdf.make_indirect(
                        pikepdf.Dictionary(
                            FunctionType=2,
                            Domain=pikepdf.Array([0, 1]),
                            C0=pikepdf.Array([_fmt(mk0[0]), _fmt(mk0[1]), _fmt(mk0[2])]),
                            C1=pikepdf.Array([_fmt(mk1[0]), _fmt(mk1[1]), _fmt(mk1[2])]),
                            N=1.0,
                        )
                    )
                )
                encode_vals.extend([0.0, 1.0])

            new_fn_obj = pikepdf.Dictionary(
                FunctionType=3,
                Domain=pikepdf.Array([_fmt(sd0), _fmt(sd1)]),
                Functions=pikepdf.Array(sub_fns),
                Bounds=pikepdf.Array([_fmt(t_b) for t_b in ts[1:-1]]),
                Encode=pikepdf.Array(encode_vals),
            )
            avg_mapped = tuple(sum(m[c] for m in mapped_samples) / float(len(mapped_samples)) for c in range(3))  # type: ignore
            avg_orig_Y = sum(wcag_luminance(o) for o in orig_samples) / float(len(orig_samples))

        sh_copy = copy.copy(sh_obj)
        sh_copy[Name.ColorSpace] = Name.DeviceRGB
        sh_copy[Name.Function] = pdf.make_indirect(new_fn_obj)

        if "/Background" in sh_copy:
            bg_raw = [float(x) for x in sh_copy["/Background"]]
            bg_rgb = _eval_color_operands(cs, bg_raw) or (1.0, 1.0, 1.0)
            m_bg = map_color(bg_rgb, "surface", self.theme)
            sh_copy[Name.Background] = pikepdf.Array([_fmt(m_bg[0]), _fmt(m_bg[1]), _fmt(m_bg[2])])

        sh_ind = pdf.make_indirect(sh_copy)
        if og != (0, 0):
            self._shading_cache[og] = (sh_ind, avg_mapped, avg_orig_Y)
        return sh_ind, avg_mapped, avg_orig_Y

    def _is_simple_pattern2(self, pat_obj: Any, resources: Optional[pikepdf.Dictionary]) -> bool:
        """Return True iff pat_obj is a PatternType 2 shading wrapper over a simple 2-stop shading."""
        if not isinstance(pat_obj, pikepdf.Dictionary) or int(pat_obj.get("/PatternType", 0)) != 2:
            return False
        sh_obj = pat_obj.get("/Shading")
        return self._is_simple_2stop_shading(sh_obj, resources)

    def _adapt_simple_pattern2(
        self, pdf: pikepdf.Pdf, pat_obj: pikepdf.Dictionary, resources: Optional[pikepdf.Dictionary]
    ) -> Tuple[pikepdf.Dictionary, RGB, float]:
        """Clone a PatternType 2 shading pattern with dark-mode adapted /Shading."""
        og = pat_obj.objgen
        if og != (0, 0) and og in self._pattern_cache:
            return self._pattern_cache[og]
        sh_ind, avg_mapped, avg_orig_Y = self._adapt_simple_shading(pdf, pat_obj["/Shading"], resources)
        pat_copy = copy.copy(pat_obj)
        pat_copy[Name.Shading] = sh_ind
        pat_ind = pdf.make_indirect(pat_copy)
        if og != (0, 0):
            self._pattern_cache[og] = (pat_ind, avg_mapped, avg_orig_Y)
        return pat_ind, avg_mapped, avg_orig_Y

    def _is_page_already_dark(self, page: pikepdf.Page) -> bool:
        return self._analyze_page(page).is_already_dark

    def _analyze_page(self, page: pikepdf.Page, page_idx: int = 0) -> PageAnalysis:
        """Inspect page and nested Form XObjects for already-dark guards, complex ops, & rules."""
        crop, _ = _get_page_boxes(page)
        crop_area = max(1.0, _bbox_area(crop))
        page_res = _effective_resources(page)
        page_rot = int(page.get("/Rotate", 0)) % 360

        visible_text_ops = 0
        total_path_ops = 0
        has_complex = False
        last_fullpage_fill_dark = False
        fullpage_fills_seen = 0
        max_img_cov = 0.0
        large_img_dark = False
        has_styled_card_surface = False
        existing_rule_bboxes: List[BBox] = []
        existing_obstacle_bboxes: List[BBox] = []
        existing_link_rects: List[BBox] = []

        annots = page.get("/Annots")
        if isinstance(annots, pikepdf.Array):
            for annot in annots:
                if isinstance(annot, pikepdf.Dictionary) and str(annot.get("/Subtype", "")) == "/Link":
                    rect = annot.get("/Rect")
                    if rect and len(rect) >= 4:
                        existing_link_rects.append(_norm_box(rect))

        # Check Type 3 fonts: uncolored d1 is safe; d0 or inline images route to raster fallback.
        checked_font_dicts: set = set()

        def check_type3_in_res(res_d: Optional[pikepdf.Dictionary]) -> None:
            nonlocal has_complex
            if has_complex or not isinstance(res_d, pikepdf.Dictionary):
                return
            fonts_d = res_d.get("/Font")
            if not isinstance(fonts_d, pikepdf.Dictionary):
                return
            for fobj in fonts_d.values():
                if not isinstance(fobj, pikepdf.Dictionary):
                    continue
                if fobj.is_indirect:
                    if fobj.objgen in checked_font_dicts:
                        continue
                    checked_font_dicts.add(fobj.objgen)
                if fobj.get("/Subtype") == Name.Type3:
                    charprocs = fobj.get("/CharProcs")
                    if isinstance(charprocs, pikepdf.Dictionary):
                        for cp in charprocs.values():
                            if isinstance(cp, pikepdf.Stream):
                                try:
                                    for cinst in pikepdf.parse_content_stream(cp):
                                        if isinstance(cinst, ContentStreamInlineImage) or str(cinst.operator) == "d0":
                                            has_complex = True
                                            return
                                except Exception:
                                    pass

        check_type3_in_res(page_res)

        fg_candidates: List[Tuple[int, BBox]] = []
        interior_events: List[Tuple[int, BBox]] = []
        photo_records: List[List[Any]] = []  # [xobj, owner_res, bbox, is_aligned, has_mask, occluded]
        seq_id = 0

        def _record_draw_overlap(d_bbox: BBox) -> None:
            for rec in photo_records:
                if not rec[5]:
                    pb = rec[2]
                    if not (d_bbox[2] <= pb[0] or pb[2] <= d_bbox[0] or d_bbox[3] <= pb[1] or pb[3] <= d_bbox[1]):
                        rec[5] = True

        def walk(
            insts: List[Any],
            res: Optional[pikepdf.Dictionary],
            parent_res: Optional[pikepdf.Dictionary],
            init_ctm: Matrix,
            init_clip: BBox,
            visited: set,
            init_oc_off: bool = False,
        ) -> None:
            nonlocal visible_text_ops, total_path_ops, has_complex
            nonlocal last_fullpage_fill_dark, fullpage_fills_seen, max_img_cov, large_img_dark
            nonlocal has_styled_card_surface, seq_id

            xobjs = (res.get("/XObject") if res else None) or (parent_res.get("/XObject") if parent_res else None)
            sh_map = (res.get("/Shading") if res else None) or (parent_res.get("/Shading") if parent_res else None)
            pat_map = (res.get("/Pattern") if res else None) or (parent_res.get("/Pattern") if parent_res else None)
            props_map = (res.get("/Properties") if res else None) or (parent_res.get("/Properties") if parent_res else None)

            ctm_stack: List[Matrix] = []
            clip_stack: List[BBox] = []
            fill_stack: List[Optional[RGB]] = []
            stroke_stack: List[Optional[RGB]] = []
            cs_stack: List[ColorSpec] = []
            scs_stack: List[ColorSpec] = []
            lw_stack: List[float] = []
            tr_stack: List[int] = []
            tl_stack: List[float] = []
            mc_stack: List[bool] = []

            ctm = init_ctm
            clip_bbox = init_clip
            fill_cs = ColorSpec("DeviceGray", 1)
            stroke_cs = ColorSpec("DeviceGray", 1)
            raw_fill: Optional[RGB] = (0.0, 0.0, 0.0)
            raw_stroke: Optional[RGB] = (0.0, 0.0, 0.0)
            line_width = 1.0
            tr = 0
            tl = 0.0
            tm: Matrix = IDENTITY
            tlm: Matrix = IDENTITY
            in_text = False
            pts: List[Tuple[float, float]] = []
            segs: List[Segment] = []
            cur_pt: Tuple[float, float] = (0.0, 0.0)
            subpath_start: Tuple[float, float] = (0.0, 0.0)
            subpath_count = 0
            has_curves = False
            pending_clip = False

            def reset_path() -> None:
                nonlocal pts, segs, subpath_count, has_curves, pending_clip
                pts = []
                segs = []
                subpath_count = 0
                has_curves = False
                pending_clip = False

            for inst in insts:
                if isinstance(inst, ContentStreamInlineImage):
                    continue
                op = str(inst.operator)
                args = inst.operands
                cur_oc_off = mc_stack[-1] if mc_stack else init_oc_off

                if op == "BMC":
                    mc_stack.append(cur_oc_off)
                elif op == "BDC":
                    hidden_oc = False
                    if len(args) >= 2 and args[0] == Name.OC:
                        oc_dict = args[1] if isinstance(args[1], pikepdf.Dictionary) else (
                            props_map.get(args[1]) if props_map and isinstance(args[1], pikepdf.Name) else None
                        )
                        if oc_dict is not None:
                            hidden_oc = self._is_oc_hidden(oc_dict)
                    mc_stack.append(cur_oc_off or hidden_oc)
                elif op == "EMC":
                    if mc_stack:
                        mc_stack.pop()
                elif op == "q":
                    ctm_stack.append(ctm)
                    clip_stack.append(clip_bbox)
                    fill_stack.append(raw_fill)
                    stroke_stack.append(raw_stroke)
                    cs_stack.append(fill_cs)
                    scs_stack.append(stroke_cs)
                    lw_stack.append(line_width)
                    tr_stack.append(tr)
                    tl_stack.append(tl)
                elif op == "Q" and ctm_stack:
                    ctm = ctm_stack.pop()
                    clip_bbox = clip_stack.pop()
                    raw_fill = fill_stack.pop()
                    raw_stroke = stroke_stack.pop()
                    fill_cs = cs_stack.pop()
                    stroke_cs = scs_stack.pop()
                    line_width = lw_stack.pop()
                    tr = tr_stack.pop()
                    tl = tl_stack.pop()
                elif op == "cm" and len(args) == 6:
                    ctm = _mat_mul(tuple(float(v) for v in args), ctm)  # type: ignore
                elif op == "w" and args:
                    line_width = float(args[0])
                elif op == "cs" and args:
                    fill_cs = _resolve_colorspace(args[0], res or parent_res)
                elif op == "CS" and args:
                    stroke_cs = _resolve_colorspace(args[0], res or parent_res)
                elif op == "g" and args:
                    fill_cs = ColorSpec("DeviceGray", 1)
                    raw_fill = _eval_color_operands(fill_cs, args)
                elif op == "G" and args:
                    stroke_cs = ColorSpec("DeviceGray", 1)
                    raw_stroke = _eval_color_operands(stroke_cs, args)
                elif op == "rg" and len(args) >= 3:
                    fill_cs = ColorSpec("DeviceRGB", 3)
                    raw_fill = _eval_color_operands(fill_cs, args)
                elif op == "RG" and len(args) >= 3:
                    stroke_cs = ColorSpec("DeviceRGB", 3)
                    raw_stroke = _eval_color_operands(stroke_cs, args)
                elif op == "k" and len(args) >= 4:
                    fill_cs = ColorSpec("DeviceCMYK", 4)
                    raw_fill = _eval_color_operands(fill_cs, args)
                elif op == "K" and len(args) >= 4:
                    stroke_cs = ColorSpec("DeviceCMYK", 4)
                    raw_stroke = _eval_color_operands(stroke_cs, args)
                elif op in ("sc", "scn"):
                    if fill_cs.kind == "Pattern":
                        raw_fill = None
                        if not cur_oc_off and not (
                            args
                            and isinstance(args[-1], pikepdf.Name)
                            and pat_map
                            and args[-1] in pat_map
                            and self._is_simple_pattern2(pat_map[args[-1]], res or parent_res)
                        ):
                            has_complex = True
                    else:
                        raw_fill = _eval_color_operands(fill_cs, args)
                elif op in ("SC", "SCN"):
                    if stroke_cs.kind == "Pattern":
                        raw_stroke = None
                        if not cur_oc_off and not (
                            args
                            and isinstance(args[-1], pikepdf.Name)
                            and pat_map
                            and args[-1] in pat_map
                            and self._is_simple_pattern2(pat_map[args[-1]], res or parent_res)
                        ):
                            has_complex = True
                    else:
                        raw_stroke = _eval_color_operands(stroke_cs, args)
                elif op == "sh":
                    if not cur_oc_off and not (args and sh_map and args[0] in sh_map and self._is_simple_2stop_shading(sh_map[args[0]], res or parent_res)):
                        has_complex = True
                elif op == "BT":
                    in_text = True
                    tm = IDENTITY
                    tlm = IDENTITY
                elif op == "ET":
                    in_text = False
                elif op == "Tr" and args:
                    tr = int(args[0])
                elif op == "TL" and args:
                    tl = float(args[0])
                elif op == "Tm" and len(args) == 6:
                    m = tuple(float(v) for v in args)
                    tm = m  # type: ignore
                    tlm = m  # type: ignore
                elif op in ("Td", "TD") and len(args) >= 2:
                    tx, ty = float(args[0]), float(args[1])
                    if op == "TD":
                        tl = -ty
                    tlm = _mat_mul((1.0, 0.0, 0.0, 1.0, tx, ty), tlm)
                    tm = tlm
                elif op == "T*":
                    tlm = _mat_mul((1.0, 0.0, 0.0, 1.0, 0.0, -tl), tlm)
                    tm = tlm
                elif op in ("Tj", "TJ", "'", '"'):
                    if op in ("'", '"'):
                        tlm = _mat_mul((1.0, 0.0, 0.0, 1.0, 0.0, -tl), tlm)
                        tm = tlm
                    if not cur_oc_off and tr != 3:
                        visible_text_ops += 1
                        seq_id += 1
                        t_ctm = _mat_mul(tm, ctm)
                        ax, ay = _xf_pt(0.0, 0.0, t_ctm)
                        fs = max(4.0, 0.5 * (math.hypot(t_ctm[0], t_ctm[1]) + math.hypot(t_ctm[2], t_ctm[3])))
                        n_chars = 1
                        if args:
                            if op == "TJ" and isinstance(args[0], pikepdf.Array):
                                n_chars = max(1, sum(len(bytes(el)) for el in args[0] if isinstance(el, pikepdf.String)))
                            elif isinstance(args[-1], pikepdf.String):
                                n_chars = max(1, len(bytes(args[-1])))
                        ux = math.hypot(t_ctm[0], t_ctm[1])
                        dx = (t_ctm[0] / ux if ux > 1e-6 else 1.0) * max(fs * 0.6, n_chars * 0.65 * fs)
                        dy = (t_ctm[1] / ux if ux > 1e-6 else 0.0) * max(fs * 0.6, n_chars * 0.65 * fs)
                        tb = (
                            min(ax, ax + dx) - 2.0,
                            min(ay, ay + dy) - 0.35 * fs,
                            max(ax, ax + dx) + 2.0,
                            max(ay, ay + dy) + fs,
                        )
                        interior_events.append((seq_id, tb))
                        _record_draw_overlap(tb)
                elif op == "m" and len(args) >= 2:
                    cur_pt = (float(args[0]), float(args[1]))
                    subpath_start = cur_pt
                    subpath_count += 1
                    pts.append(cur_pt)
                elif op == "l" and len(args) >= 2:
                    nxt = (float(args[0]), float(args[1]))
                    segs.append((cur_pt, nxt))
                    cur_pt = nxt
                    pts.append(cur_pt)
                elif op == "c" and len(args) >= 6:
                    has_curves = True
                    p1, p2, p3 = (float(args[0]), float(args[1])), (float(args[2]), float(args[3])), (float(args[4]), float(args[5]))
                    pts.extend([p1, p2, p3])
                    cur_pt = p3
                elif op == "v" and len(args) >= 4:
                    has_curves = True
                    p2, p3 = (float(args[0]), float(args[1])), (float(args[2]), float(args[3]))
                    pts.extend([cur_pt, p2, p3])
                    cur_pt = p3
                elif op == "y" and len(args) >= 4:
                    has_curves = True
                    p1, p3 = (float(args[0]), float(args[1])), (float(args[2]), float(args[3]))
                    pts.extend([p1, p3])
                    cur_pt = p3
                elif op == "re" and len(args) >= 4:
                    x, y, w, h = float(args[0]), float(args[1]), float(args[2]), float(args[3])
                    subpath_count += 1
                    p00, p10, p11, p01 = (x, y), (x + w, y), (x + w, y + h), (x, y + h)
                    segs.extend([(p00, p10), (p10, p11), (p11, p01), (p01, p00)])
                    pts.extend([p00, p10, p11, p01])
                    cur_pt = p00
                    subpath_start = p00
                elif op == "h":
                    if cur_pt != subpath_start:
                        segs.append((cur_pt, subpath_start))
                    cur_pt = subpath_start
                elif op in ("W", "W*"):
                    pending_clip = True
                elif op == "n":
                    if pending_clip and pts:
                        clip_bbox = _intersect_bbox(clip_bbox, _xf_bbox(pts, ctm))
                    reset_path()
                elif op in ("f", "F", "f*", "S", "s", "B", "B*", "b", "b*"):
                    if cur_oc_off:
                        if pending_clip and pts:
                            clip_bbox = _intersect_bbox(clip_bbox, _xf_bbox(pts, ctm))
                        reset_path()
                        continue
                    total_path_ops += 1
                    if op in ("s", "b", "b*") and cur_pt != subpath_start:
                        segs.append((cur_pt, subpath_start))
                    if pending_clip and pts:
                        clip_bbox = _intersect_bbox(clip_bbox, _xf_bbox(pts, ctm))
                    if pts:
                        seq_id += 1
                        raw_bbox = _xf_bbox(pts, ctm)
                        bbox = _intersect_bbox(raw_bbox, clip_bbox)
                        pw = bbox[2] - bbox[0]
                        ph = bbox[3] - bbox[1]
                        area = pw * ph
                        does_fill = op in ("f", "F", "f*", "B", "B*", "b", "b*")
                        does_stroke = op in ("S", "s", "B", "B*", "b", "b*")

                        if fullpage_fills_seen < 15 and does_fill and area >= 0.70 * crop_area and raw_fill is not None:
                            fullpage_fills_seen += 1
                            last_fullpage_fill_dark = wcag_luminance(raw_fill) < 0.08

                        if does_fill and raw_fill is not None:
                            orig_y_f = wcag_luminance(raw_fill)
                            if not (area >= 0.65 * crop_area and orig_y_f > 0.80):
                                _record_draw_overlap(bbox)
                            if orig_y_f >= 0.45:
                                interior_events.append((seq_id, bbox))
                            elif (
                                orig_y_f < 0.12
                                and area < 0.05 * crop_area
                                and ((area >= 400.0) or ((not has_curves) and min(pw, ph) >= 6.0 and area >= 120.0) or (has_curves and area >= 120.0))
                            ):
                                fg_candidates.append((seq_id, bbox))

                        if self.enhance != "off":
                            is_thin_ortho = (
                                (not has_curves)
                                and subpath_count <= 2
                                and len(pts) <= 10
                                and min(pw, ph) <= 2.5
                                and max(pw, ph) >= 12.0
                                and area < 400.0
                            )
                            is_vector_glyph_run = (subpath_count > 4) or (area < 400.0 and has_curves and len(pts) > 24)
                            is_surface = (not is_vector_glyph_run) and (
                                (area >= 400.0) or ((not has_curves) and min(pw, ph) >= 6.0 and area >= 120.0)
                            )
                            if does_fill and raw_fill is not None:
                                orig_y = wcag_luminance(raw_fill)
                                if not (area >= 0.65 * crop_area and orig_y > 0.80):
                                    if is_thin_ortho and orig_y < 0.92:
                                        existing_rule_bboxes.append(
                                            (bbox[0] - 0.5, bbox[1] - 0.5, bbox[2] + 0.5, bbox[3] + 0.5)
                                        )
                                    elif is_surface and orig_y < 0.92:
                                        existing_obstacle_bboxes.append(bbox)
                                        if 0.02 * crop_area <= area < 0.65 * crop_area:
                                            if orig_y < 0.72:
                                                has_styled_card_surface = True
                                            else:
                                                _, c_in, _ = rgb_to_oklch_scalar(raw_fill)
                                                if c_in >= 0.018:
                                                    has_styled_card_surface = True
                                    elif (not is_thin_ortho) and (not is_vector_glyph_run) and area >= 4.0:
                                        existing_obstacle_bboxes.append(bbox)

                        if does_stroke:
                            ctm_scale = 0.5 * (math.hypot(ctm[0], ctm[1]) + math.hypot(ctm[2], ctm[3]))
                            page_lw = line_width * ctm_scale
                            pad_lw = max(0.5, 0.5 * page_lw)
                            stroke_box = _intersect_bbox(
                                (raw_bbox[0] - pad_lw, raw_bbox[1] - pad_lw, raw_bbox[2] + pad_lw, raw_bbox[3] + pad_lw),
                                clip_bbox,
                            )
                            _record_draw_overlap(stroke_box)
                            if raw_stroke is not None and wcag_luminance(raw_stroke) >= 0.45:
                                interior_events.append((seq_id, stroke_box))
                            if self.enhance != "off":
                                s_pw = stroke_box[2] - stroke_box[0]
                                s_ph = stroke_box[3] - stroke_box[1]
                                all_hv = bool(segs) and all(
                                    (abs(x1 - x0) <= 0.6 or abs(y1 - y0) <= 0.6)
                                    for (x0, y0), (x1, y1) in ((_xf_pt(p0[0], p0[1], ctm), _xf_pt(p1[0], p1[1], ctm)) for p0, p1 in segs)
                                )
                                if (not in_text) and (not has_curves) and all_hv and page_lw <= 3.0 and max(s_pw, s_ph) >= 12.0:
                                    for p0, p1 in segs:
                                        sp0 = _xf_pt(p0[0], p0[1], ctm)
                                        sp1 = _xf_pt(p1[0], p1[1], ctm)
                                        seg_raw = (
                                            min(sp0[0], sp1[0]) - pad_lw,
                                            min(sp0[1], sp1[1]) - pad_lw,
                                            max(sp0[0], sp1[0]) + pad_lw,
                                            max(sp0[1], sp1[1]) + pad_lw,
                                        )
                                        seg_box = _intersect_bbox(seg_raw, clip_bbox)
                                        if _bbox_area(seg_box) > 0.0:
                                            existing_rule_bboxes.append(seg_box)
                                else:
                                    if _bbox_area(stroke_box) >= 4.0:
                                        existing_obstacle_bboxes.append(stroke_box)
                    reset_path()
                elif op == "Do" and args and xobjs and args[0] in xobjs:
                    xobj = xobjs[args[0]]
                    sub = xobj.get("/Subtype")
                    obj_oc_hidden = cur_oc_off or ("/OC" in xobj and self._is_oc_hidden(xobj["/OC"]))
                    if obj_oc_hidden:
                        continue
                    if sub == Name.Image:
                        raw_ibbox = _xf_bbox([(0, 0), (1, 0), (0, 1), (1, 1)], ctm)
                        bbox = _intersect_bbox(raw_ibbox, clip_bbox)
                        seq_id += 1
                        interior_events.append((seq_id, bbox))
                        _record_draw_overlap(bbox)
                        cov = _bbox_area(bbox) / crop_area
                        max_img_cov = max(max_img_cov, cov)
                        is_aligned = (
                            (abs(ctm[1]) <= 1e-3 and abs(ctm[2]) <= 1e-3)
                            or (abs(ctm[0]) <= 1e-3 and abs(ctm[3]) <= 1e-3)
                        )
                        is_clipped = (
                            raw_ibbox[0] < clip_bbox[0] - 1.0
                            or raw_ibbox[1] < clip_bbox[1] - 1.0
                            or raw_ibbox[2] > clip_bbox[2] + 1.0
                            or raw_ibbox[3] > clip_bbox[3] + 1.0
                        )
                        has_mask = (
                            "/SMask" in xobj
                            or "/Mask" in xobj
                            or bool(xobj.get("/ImageMask", False))
                            or int(xobj.get("/SMaskInData", 0)) > 0
                            or is_clipped
                        )
                        if xobj.objgen not in self._watermark_objgens and cov < 0.70 and _bbox_area(bbox) > 4.0:
                            photo_records.append([xobj, res or parent_res, bbox, is_aligned, has_mask, False])
                        if xobj.objgen not in self._watermark_objgens:
                            if self.enhance != "off" and cov < 0.70 and _bbox_area(bbox) > 4.0:
                                existing_obstacle_bboxes.append(bbox)
                            if cov >= 0.70:
                                pil_chk = self._decode_image_xobject_pil(xobj, res or parent_res)
                                if pil_chk is not None:
                                    try:
                                        kind, _ = classify_pil_image(pil_chk)
                                        if kind == "already_dark":
                                            large_img_dark = True
                                    except Exception:
                                        pass
                    elif sub == Name.Form and xobj.objgen not in visited:
                        visited.add(xobj.objgen)
                        try:
                            fm = tuple(float(v) for v in xobj.get("/Matrix", IDENTITY))
                            eff_ctm = _mat_mul(fm, ctm)  # type: ignore
                            fb = [float(v) for v in xobj.get("/BBox", [0, 0, 612, 792])]
                            f_pts = [(fb[0], fb[1]), (fb[2], fb[1]), (fb[2], fb[3]), (fb[0], fb[3])]
                            form_clip = _intersect_bbox(_xf_bbox(f_pts, eff_ctm), clip_bbox)
                            f_res = xobj.get("/Resources") or res
                            check_type3_in_res(f_res)
                            walk(
                                pikepdf.parse_content_stream(xobj),
                                f_res,
                                res or parent_res,
                                eff_ctm,
                                form_clip,
                                visited,
                                init_oc_off=obj_oc_hidden,
                            )
                        except Exception:
                            pass
                        visited.discard(xobj.objgen)

        try:
            top_insts = pikepdf.parse_content_stream(page)
            walk(top_insts, page_res, page_res, IDENTITY, crop, set(), init_oc_off=False)
        except Exception:
            return PageAnalysis(False, True, 0, 0, 0.0, crop=crop, rotate=page_rot)

        dark_fg_keys: set = set()
        for c_seq, c_box in fg_candidates:
            has_interior = False
            for e_seq, e_box in interior_events:
                if e_seq > c_seq and not (
                    e_box[2] <= c_box[0] or c_box[2] <= e_box[0] or e_box[3] <= c_box[1] or c_box[3] <= e_box[1]
                ):
                    has_interior = True
                    break
            if not has_interior:
                dark_fg_keys.add((round(c_box[0], 1), round(c_box[1], 1), round(c_box[2], 1), round(c_box[3], 1)))

        is_dark = last_fullpage_fill_dark or (large_img_dark and visible_text_ops == 0)
        return PageAnalysis(
            is_already_dark=is_dark,
            has_unsupported_complex=has_complex,
            visible_text_ops=visible_text_ops,
            total_path_ops=total_path_ops,
            max_single_img_coverage=max_img_cov,
            crop=crop,
            rotate=page_rot,
            has_styled_card_surface=has_styled_card_surface,
            existing_rule_bboxes=existing_rule_bboxes,
            existing_obstacle_bboxes=existing_obstacle_bboxes,
            existing_link_rects=existing_link_rects,
            dark_fg_bbox_keys=dark_fg_keys,
            photo_placements=[tuple(rec) for rec in photo_records],  # type: ignore
        )

    def _convert_page_via_raster(
        self,
        pdf: pikepdf.Pdf,
        page: pikepdf.Page,
        pdfium_doc: pdfium.PdfDocument,
        page_idx: int,
        analysis: Optional[PageAnalysis] = None,
    ) -> None:
        """Render a complex/raster-mode page in-process via pypdfium2 and embed cleanly in pikepdf."""
        crop, union_box = _get_page_boxes(page)
        page_rot = int(page.get("/Rotate", 0)) % 360
        vis_w, vis_h = _visual_dims(crop, page_rot)

        f_page = pdfium_doc[page_idx]
        bitmap = f_page.render(scale=self.raster_dpi / 72.0)
        pil_in = bitmap.to_pil()
        bitmap.close()
        f_page.close()
        is_true_scan = (
            self.enhance != "off"
            and analysis is not None
            and analysis.visible_text_ops == 0
            and analysis.total_path_ops <= 20
        )
        pil_out = adapt_scan_or_diagram_pil(pil_in, self.theme, is_scan_like=True, enhance_scan=is_true_scan)
        if pil_out.mode != "RGB":
            pil_out = pil_out.convert("RGB")

        if analysis is not None and analysis.photo_placements:
            H, W = pil_out.height, pil_out.width
            in_rgb = pil_in.convert("RGB") if pil_in.mode != "RGB" else pil_in
            for xobj, owner_res, raw_bbox, is_aligned, has_mask, occluded in analysis.photo_placements:
                if (not is_aligned) or has_mask or occluded or (xobj.objgen in self._watermark_objgens):
                    continue
                vbbox = _to_visual_bbox(raw_bbox, crop, page_rot)
                px0 = max(0, int(round(vbbox[0] * W / vis_w)))
                px1 = min(W, int(round(vbbox[2] * W / vis_w)))
                py0 = max(0, int(round((vis_h - vbbox[3]) * H / vis_h)))
                py1 = min(H, int(round((vis_h - vbbox[1]) * H / vis_h)))
                if px1 - px0 < 16 or py1 - py0 < 16:
                    continue
                x_pil = self._decode_image_xobject_pil(xobj, owner_res)
                if x_pil is not None:
                    try:
                        if classify_pil_image(x_pil)[0] == "photo":
                            crop_photo = adapt_photo_pil(in_rgb.crop((px0, py0, px1, py1)), max_luma=0.90).convert("RGB")
                            pil_out.paste(crop_photo, (px0, py0))
                    except Exception:
                        pass

        img_xobj = make_pdf_image_xobject(pdf, pil_out, prefer_jpeg=True, jpeg_quality=90)
        res = _clone_resource_dict(_effective_resources(page))
        if "/XObject" not in res:
            res[Name.XObject] = pikepdf.Dictionary()
        res["/XObject"][Name("/DarkPageImg")] = pdf.make_indirect(img_xobj)
        page[Name.Resources] = res

        # pypdfium2 already applies page /Rotate & /CropBox. When page_rot != 0, normalize boxes to visual dims
        # and transform existing /Annots so portrait/landscape aspect ratios & link coordinates match.
        bg = self.theme.bg
        if page_rot != 0:
            annots = page.get("/Annots")
            if isinstance(annots, pikepdf.Array):
                for annot in annots:
                    if not isinstance(annot, pikepdf.Dictionary):
                        continue
                    if "/Rect" in annot and len(annot["/Rect"]) >= 4:
                        vr = _to_visual_bbox(_norm_box(annot["/Rect"]), crop, page_rot)
                        annot[Name.Rect] = pikepdf.Array([_fmt(vr[0]), _fmt(vr[1]), _fmt(vr[2]), _fmt(vr[3])])
                    if "/QuadPoints" in annot and isinstance(annot["/QuadPoints"], pikepdf.Array):
                        qp = [float(v) for v in annot["/QuadPoints"]]
                        new_qp: List[float] = []
                        for qi in range(0, len(qp) - 1, 2):
                            vx, vy = _to_visual_pt(qp[qi], qp[qi + 1], crop, page_rot)
                            new_qp.extend([_fmt(vx), _fmt(vy)])
                        annot[Name.QuadPoints] = pikepdf.Array(new_qp)
                    if "/InkList" in annot and isinstance(annot["/InkList"], pikepdf.Array):
                        new_il = pikepdf.Array()
                        for stroke_arr in annot["/InkList"]:
                            pts_raw = [float(v) for v in stroke_arr]
                            new_s: List[float] = []
                            for qi in range(0, len(pts_raw) - 1, 2):
                                vx, vy = _to_visual_pt(pts_raw[qi], pts_raw[qi + 1], crop, page_rot)
                                new_s.extend([_fmt(vx), _fmt(vy)])
                            new_il.append(pikepdf.Array(new_s))
                        annot[Name.InkList] = new_il
                    if "/Vertices" in annot and isinstance(annot["/Vertices"], pikepdf.Array):
                        vrts = [float(v) for v in annot["/Vertices"]]
                        new_vs: List[float] = []
                        for qi in range(0, len(vrts) - 1, 2):
                            vx, vy = _to_visual_pt(vrts[qi], vrts[qi + 1], crop, page_rot)
                            new_vs.extend([_fmt(vx), _fmt(vy)])
                        annot[Name.Vertices] = pikepdf.Array(new_vs)
                    if page_rot in (90, 270) and "/AP" in annot:
                        del annot["/AP"]

            vis_arr = pikepdf.Array([0, 0, _fmt(vis_w), _fmt(vis_h)])
            page[Name.MediaBox] = vis_arr
            page[Name.CropBox] = copy.copy(vis_arr)
            for box_name in ("/TrimBox", "/BleedBox", "/ArtBox"):
                if box_name in page:
                    del page[box_name]
            page[Name.Rotate] = 0
            stream_bytes = (
                f"q {_fmt(bg[0])} {_fmt(bg[1])} {_fmt(bg[2])} rg 0 0 {_fmt(vis_w)} {_fmt(vis_h)} re f Q\n"
                f"q {_fmt(vis_w)} 0 0 {_fmt(vis_h)} 0 0 cm /DarkPageImg Do Q\n"
            ).encode("ascii")
        else:
            page[Name.Rotate] = 0
            uw = union_box[2] - union_box[0]
            uh = union_box[3] - union_box[1]
            stream_bytes = (
                f"q {_fmt(bg[0])} {_fmt(bg[1])} {_fmt(bg[2])} rg "
                f"{_fmt(union_box[0])} {_fmt(union_box[1])} {_fmt(uw)} {_fmt(uh)} re f Q\n"
                f"q {_fmt(vis_w)} 0 0 {_fmt(vis_h)} {_fmt(crop[0])} {_fmt(crop[1])} cm /DarkPageImg Do Q\n"
            ).encode("ascii")
        page[Name.Contents] = pdf.make_stream(stream_bytes)

    def _convert_vector_page(
        self,
        pdf: pikepdf.Pdf,
        page: pikepdf.Page,
        page_idx: int = 0,
        page_plan: Optional[PageEnhancePlan] = None,
        dark_fg_bbox_keys: Optional[set] = None,
    ) -> None:
        """Rewrite a PDF page content stream using deferred paint-time OKLab color mapping."""
        crop, union_box = _get_page_boxes(page)
        resources = _clone_resource_dict(_effective_resources(page))
        page[Name.Resources] = resources

        insts = pikepdf.parse_content_stream(page)
        surface_stack = _SurfaceIndex(
            PaintedSurface(bbox=union_box, mapped_rgb=self.theme.bg, orig_Y=1.0)
        )

        out_insts: List[Any] = []
        bg = self.theme.bg
        out_insts.extend([
            ContentStreamInstruction([], Operator("q")),
            ContentStreamInstruction([_fmt(bg[0]), _fmt(bg[1]), _fmt(bg[2])], Operator("rg")),
            ContentStreamInstruction(
                [
                    _fmt(union_box[0]),
                    _fmt(union_box[1]),
                    _fmt(union_box[2] - union_box[0]),
                    _fmt(union_box[3] - union_box[1]),
                ],
                Operator("re"),
            ),
            ContentStreamInstruction([], Operator("f")),
            ContentStreamInstruction([], Operator("Q")),
        ])

        processed, extra_q = self._rewrite_instructions(
            pdf=pdf,
            insts=insts,
            resources=resources,
            parent_resources=resources,
            init_ctm=IDENTITY,
            init_clip=union_box,
            crop_area=max(1.0, _bbox_area(crop)),
            surface_stack=surface_stack,
            page_idx=page_idx,
            page_plan=page_plan,
            dark_fg_bbox_keys=dark_fg_bbox_keys,
        )
        # Isolate original stream transforms/clips inside outer q..Q so post-rules execute in identity space
        out_insts.append(ContentStreamInstruction([], Operator("q")))
        out_insts.extend(processed)
        for _ in range(extra_q):
            out_insts.append(ContentStreamInstruction([], Operator("Q")))
        out_insts.append(ContentStreamInstruction([], Operator("Q")))

        if page_plan is not None and page_plan.apply_visual:
            rule_insts: List[Any] = []
            ar = self.theme.accent_rule
            for hi in page_plan.headings:
                if hi.draw_rule is not None and hi.rule_bbox is not None:
                    rx0, ry0, rx1, ry1 = hi.rule_bbox
                    rw = max(0.5, rx1 - rx0)
                    rh = max(0.5, ry1 - ry0)
                    rule_insts.extend([
                        ContentStreamInstruction([_fmt(ar[0]), _fmt(ar[1]), _fmt(ar[2])], Operator("rg")),
                        ContentStreamInstruction([_fmt(rx0), _fmt(ry0), _fmt(rw), _fmt(rh)], Operator("re")),
                        ContentStreamInstruction([], Operator("f")),
                    ])
            lk = self.theme.link_ink
            for lt in page_plan.links:
                if lt.draw_underline and lt.underline_bbox is not None:
                    ux0, uy0, ux1, uy1 = lt.underline_bbox
                    uw = max(0.5, ux1 - ux0)
                    uh = max(0.5, uy1 - uy0)
                    rule_insts.extend([
                        ContentStreamInstruction([_fmt(lk[0]), _fmt(lk[1]), _fmt(lk[2])], Operator("rg")),
                        ContentStreamInstruction([_fmt(ux0), _fmt(uy0), _fmt(uw), _fmt(uh)], Operator("re")),
                        ContentStreamInstruction([], Operator("f")),
                    ])
            if rule_insts:
                out_insts.append(ContentStreamInstruction([], Operator("q")))
                out_insts.extend(rule_insts)
                out_insts.append(ContentStreamInstruction([], Operator("Q")))

        page[Name.Contents] = pdf.make_stream(pikepdf.unparse_content_stream(out_insts))
        self._adapt_annotations(pdf, page, resources, surface_stack)

    @staticmethod
    def _eval_color_array(arr: pikepdf.Array) -> Optional[RGB]:
        vals = [float(x) for x in arr]
        if len(vals) == 1:
            return (vals[0], vals[0], vals[0])
        if len(vals) == 3:
            return (vals[0], vals[1], vals[2])
        if len(vals) == 4:
            return _cmyk_to_rgb(*vals)
        return None

    def _adapt_da_bytes(
        self, pdf: pikepdf.Pdf, da_bytes: bytes, surf_mapped: RGB, surf_orig_Y: float
    ) -> Optional[bytes]:
        """Rewrite PDF Default Appearance (/DA) color operators cleanly, injecting bright ink if absent."""
        if not da_bytes:
            return None
        try:
            insts = pikepdf.parse_content_stream(pdf.make_stream(da_bytes))
        except Exception:
            return None
        new_insts: List[Any] = []
        saw_color = False
        for inst in insts:
            if isinstance(inst, ContentStreamInlineImage):
                new_insts.append(inst)
                continue
            op = str(inst.operator)
            args = inst.operands
            if op in ("g", "G") and args:
                saw_color = True
                g = max(0.0, min(1.0, float(args[-1])))
                m = map_color((g, g, g), "text", self.theme, surf_mapped, surf_orig_Y)
                new_insts.append(ContentStreamInstruction([_fmt(m[0]), _fmt(m[1]), _fmt(m[2])], Operator("rg" if op == "g" else "RG")))
            elif op in ("rg", "RG") and len(args) >= 3:
                saw_color = True
                rgb = (max(0.0, min(1.0, float(args[-3]))), max(0.0, min(1.0, float(args[-2]))), max(0.0, min(1.0, float(args[-1]))))
                m = map_color(rgb, "text", self.theme, surf_mapped, surf_orig_Y)
                new_insts.append(ContentStreamInstruction([_fmt(m[0]), _fmt(m[1]), _fmt(m[2])], Operator(op)))
            elif op in ("k", "K") and len(args) >= 4:
                saw_color = True
                rgb = _cmyk_to_rgb(float(args[-4]), float(args[-3]), float(args[-2]), float(args[-1]))
                m = map_color(rgb, "text", self.theme, surf_mapped, surf_orig_Y)
                new_insts.append(ContentStreamInstruction([_fmt(m[0]), _fmt(m[1]), _fmt(m[2])], Operator("rg" if op == "k" else "RG")))
            else:
                new_insts.append(inst)
        if not saw_color:
            m = map_color((0.0, 0.0, 0.0), "text", self.theme, surf_mapped, surf_orig_Y)
            new_insts.insert(0, ContentStreamInstruction([_fmt(m[0]), _fmt(m[1]), _fmt(m[2])], Operator("rg")))
        try:
            return bytes(pikepdf.unparse_content_stream(new_insts)).strip()
        except Exception:
            return None

    def _adapt_annotations(
        self,
        pdf: pikepdf.Pdf,
        page: pikepdf.Page,
        page_resources: pikepdf.Dictionary,
        surface_stack: Any,
    ) -> None:
        """Adapt annotation colors (/Highlight, /Ink, /FreeText, /Widget /DA+/MK) and /AP /N streams."""
        annots = page.get("/Annots")
        if not isinstance(annots, pikepdf.Array):
            return

        acro_da: Any = None
        acro = pdf.Root.get("/AcroForm")
        if isinstance(acro, pikepdf.Dictionary):
            acro_da = acro.get("/DA")

        for i, annot in enumerate(annots):
            if not isinstance(annot, pikepdf.Dictionary):
                continue
            subtype = str(annot.get("/Subtype", ""))
            if subtype == "/Link":
                continue

            rect = annot.get("/Rect")
            if rect and len(rect) >= 4:
                ap_bbox = _norm_box(rect)
                cx = 0.5 * (ap_bbox[0] + ap_bbox[2])
                cy = 0.5 * (ap_bbox[1] + ap_bbox[3])
                bg_surf = self._lookup_surface(cx, cy, surface_stack)
            else:
                ap_bbox = (0.0, 0.0, 100.0, 100.0)
                bg_surf = surface_stack[0]

            if "/C" in annot and isinstance(annot["/C"], pikepdf.Array):
                rgb_in = self._eval_color_array(annot["/C"])
                if rgb_in is not None:
                    role = "surface" if subtype in ("/Highlight", "/Underline", "/StrikeOut", "/Squiggly") else "text"
                    mapped = map_color(rgb_in, role, self.theme, bg_surf.mapped_rgb, bg_surf.orig_Y)
                    annot[Name.C] = pikepdf.Array([_fmt(mapped[0]), _fmt(mapped[1]), _fmt(mapped[2])])

            if subtype in ("/Highlight", "/Underline", "/StrikeOut", "/Squiggly"):
                cur_ca = float(annot.get("/CA", 1.0))
                if cur_ca > 0.38:
                    annot[Name.CA] = 0.38

            field_bg_mapped, field_bg_orig_y = bg_surf.mapped_rgb, bg_surf.orig_Y
            if subtype == "/Widget":
                mk = annot.get("/MK")
                if isinstance(mk, pikepdf.Dictionary):
                    if "/BG" in mk and isinstance(mk["/BG"], pikepdf.Array):
                        bg_rgb = self._eval_color_array(mk["/BG"])
                        if bg_rgb is not None:
                            field_bg_orig_y = wcag_luminance(bg_rgb)
                            field_bg_mapped = map_color(
                                bg_rgb, "surface", self.theme, bg_surf.mapped_rgb, bg_surf.orig_Y
                            )
                            mk[Name.BG] = pikepdf.Array(
                                [_fmt(field_bg_mapped[0]), _fmt(field_bg_mapped[1]), _fmt(field_bg_mapped[2])]
                            )
                    if "/BC" in mk and isinstance(mk["/BC"], pikepdf.Array):
                        bc_rgb = self._eval_color_array(mk["/BC"])
                        if bc_rgb is not None:
                            bc_mapped = map_color(bc_rgb, "border", self.theme, field_bg_mapped, field_bg_orig_y)
                            mk[Name.BC] = pikepdf.Array([_fmt(bc_mapped[0]), _fmt(bc_mapped[1]), _fmt(bc_mapped[2])])
                da_val = annot.get("/DA")
                if da_val is None and isinstance(annot.get("/Parent"), pikepdf.Dictionary):
                    da_val = annot["/Parent"].get("/DA")
                if da_val is None:
                    da_val = acro_da
                if da_val is not None:
                    try:
                        new_da = self._adapt_da_bytes(pdf, bytes(da_val), field_bg_mapped, field_bg_orig_y)
                        if new_da is not None:
                            annot[Name.DA] = pikepdf.String(new_da)
                    except Exception:
                        pass
            elif "/DA" in annot:
                try:
                    new_da = self._adapt_da_bytes(pdf, bytes(annot["/DA"]), field_bg_mapped, field_bg_orig_y)
                    if new_da is not None:
                        annot[Name.DA] = pikepdf.String(new_da)
                except Exception:
                    pass

            ap = annot.get("/AP")
            if isinstance(ap, pikepdf.Dictionary) and "/N" in ap:
                n_ap = ap["/N"]
                if isinstance(n_ap, pikepdf.Stream):
                    ap[Name.N] = self._rewrite_ap_stream(pdf, n_ap, page_resources, ap_bbox, bg_surf)
                elif isinstance(n_ap, pikepdf.Dictionary):
                    n_copy = copy.copy(n_ap)
                    for k, v in list(n_copy.items()):
                        if isinstance(v, pikepdf.Stream):
                            n_copy[k] = self._rewrite_ap_stream(pdf, v, page_resources, ap_bbox, bg_surf)
                    ap[Name.N] = n_copy

    def _rewrite_ap_stream(
        self,
        pdf: pikepdf.Pdf,
        ap_stream: pikepdf.Stream,
        page_resources: pikepdf.Dictionary,
        ap_bbox: BBox,
        bg_surf: PaintedSurface,
    ) -> pikepdf.Stream:
        """Clone and rewrite an annotation /AP /N Form stream seeded with local page background."""
        ap_copy = pdf.make_indirect(copy.copy(ap_stream))
        ap_res = _clone_resource_dict(ap_copy.get("/Resources"))
        ap_copy[Name.Resources] = ap_res
        try:
            ap_insts = pikepdf.parse_content_stream(ap_copy)
            fb = [float(v) for v in ap_copy.get("/BBox", [0, 0, 100, 100])]
            local_box = _norm_box(fb)
            local_surf = _SurfaceIndex(
                PaintedSurface(bbox=local_box, mapped_rgb=bg_surf.mapped_rgb, orig_Y=bg_surf.orig_Y)
            )
            rewritten, extra_q = self._rewrite_instructions(
                pdf=pdf,
                insts=ap_insts,
                resources=ap_res,
                parent_resources=page_resources,
                init_ctm=IDENTITY,
                init_clip=local_box,
                crop_area=max(1.0, _bbox_area(ap_bbox)),
                surface_stack=local_surf,
            )
            for _ in range(extra_q):
                rewritten.append(ContentStreamInstruction([], Operator("Q")))
            ap_copy.write(pikepdf.unparse_content_stream(rewritten))
        except Exception:
            pass
        return ap_copy

    def _lookup_surface(self, px: float, py: float, surface_stack: Any) -> PaintedSurface:
        """Find topmost painted surface covering (px, py) in reverse draw order."""
        if isinstance(surface_stack, _SurfaceIndex):
            return surface_stack.lookup(px, py)
        for surf in reversed(surface_stack):
            if _point_in_bbox(px, py, surf.bbox):
                return surf
        return surface_stack[0]

    def _get_or_adapt_image(
        self,
        pdf: pikepdf.Pdf,
        xobj: pikepdf.Stream,
        is_wm: bool,
        container_orig_y: float = 1.0,
        enhance_scan: bool = False,
        owner_resources: Optional[pikepdf.Dictionary] = None,
    ) -> Tuple[pikepdf.Stream, str, float, float]:
        """Adapt and cache Image XObject by (objgen, role, dark_container); returns (stream, kind, orig_Y, mean_ink)."""
        if is_wm:
            role_key = "wm"
        elif container_orig_y < 0.35:
            role_key = "dark"
        elif enhance_scan:
            role_key = "scan_enh"
        else:
            role_key = "normal"
        key = (xobj.objgen, role_key)
        if xobj.objgen != (0, 0):
            cached = self._image_cache.get_item(key)
            if cached is not None:
                return cached

        # Fast-path for solid-ink swatch images masked by a higher-resolution /SMask text stencil
        # (e.g., PowerPoint exports black text as a 2x2 black /Indexed image with a 1-bit text /SMask).
        sm_obj = xobj.get("/SMask")
        if (not is_wm) and isinstance(sm_obj, pikepdf.Stream):
            bw = int(xobj.get("/Width", 0))
            bh = int(xobj.get("/Height", 0))
            sm_w = int(sm_obj.get("/Width", 0))
            sm_h = int(sm_obj.get("/Height", 0))
            if 1 <= bw <= 4 and 1 <= bh <= 4 and (sm_w >= 8 or sm_h >= 8):
                try:
                    raw_base = pikepdf.PdfImage(xobj).as_pil_image()
                except Exception:
                    raw_base = None
                if raw_base is not None:
                    base_rgba = raw_base.convert("RGBA")
                    rgba_arr = np.asarray(base_rgba)
                    vis_mask = rgba_arr[..., 3] > 8
                    if bool(np.any(vis_mask)):
                        vis_rgb = rgba_arr[vis_mask, :3]
                        lo_rgb = vis_rgb.min(axis=0)
                        hi_rgb = vis_rgb.max(axis=0)
                        if bool(np.all(hi_rgb - lo_rgb <= 2)):
                            orig_rgb = (float(lo_rgb[0]) / 255.0, float(lo_rgb[1]) / 255.0, float(lo_rgb[2]) / 255.0)
                            surf_rgb = self.theme.bg if container_orig_y >= 0.35 else (0.10, 0.12, 0.16)
                            mapped_rgb = map_color(orig_rgb, "text", self.theme, surf_rgb, container_orig_y)
                            m_u8 = tuple(int(round(max(0.0, min(1.0, c)) * 255.0)) for c in mapped_rgb)
                            sw_im = Image.new("RGB", (bw, bh), m_u8)
                            sw_obj = make_pdf_image_xobject(pdf, sw_im, prefer_jpeg=False)
                            sw_obj[Name.SMask] = sm_obj
                            new_sw = pdf.make_indirect(sw_obj)
                            val_sw = (new_sw, "stencil_text", wcag_luminance(orig_rgb), 1.0)
                            if xobj.objgen != (0, 0):
                                self._image_cache.put_item(key, val_sw)
                            return val_sw

        pil_img = self._decode_image_xobject_pil(xobj, owner_resources)
        if pil_img is None:
            val_skip = (xobj, "already_dark", 1.0, 1.0)
            if xobj.objgen != (0, 0):
                self._image_cache.put_item(key, val_skip)
            return val_skip

        src_filters = {f for f, _ in self._normalize_image_filters(xobj)}
        src_was_jpeg = bool(src_filters & {"/DCTDecode", "/JPXDecode"})
        kind, orig_y = classify_pil_image(pil_img, is_watermark_hint=is_wm, container_orig_Y=container_orig_y)

        if kind == "watermark":
            pil_out = adapt_watermark_pil(pil_img, self.theme)
            alpha_arr = np.asarray(pil_out.getchannel("A"), dtype=np.float32) / 255.0
            nz = alpha_arr[alpha_arr > 0.02]
            mean_ink = float(np.mean(nz)) if nz.size > 0 else 1.0
            new_obj = pdf.make_indirect(make_pdf_image_xobject(pdf, pil_out, prefer_jpeg=False))
        elif kind == "scan_or_diagram":
            is_scan = min(pil_img.width, pil_img.height) >= 900
            pil_out = adapt_scan_or_diagram_pil(
                pil_img, self.theme, is_scan_like=is_scan, enhance_scan=(enhance_scan and is_scan)
            )
            prefer_jpg = (src_was_jpeg or is_scan) and pil_out.mode == "RGB" and (
                pil_out.width * pil_out.height >= (400_000 if src_was_jpeg else 1_200_000)
            )
            compact_pal = (not prefer_jpg) and (pil_img.mode in ("1", "L", "P") or is_scan)
            new_obj = pdf.make_indirect(
                make_pdf_image_xobject(pdf, pil_out, prefer_jpeg=prefer_jpg, compact_palette=compact_pal)
            )
            mean_ink = 1.0
        elif kind == "already_dark":
            new_obj = xobj
            mean_ink = 1.0
        else:
            # Avoid unnecessary re-encoding of dark/midtone JPEGs whose pixels all lie below knee=0.80
            is_untouched_photo = False
            if pil_img.mode in ("RGB", "L"):
                extrema = pil_img.getextrema()
                max_ch = extrema[1] if pil_img.mode == "L" else max(hi for _, hi in extrema)
                if max_ch <= 204 and src_was_jpeg:
                    is_untouched_photo = True
            if is_untouched_photo:
                new_obj = xobj
            else:
                pil_out = adapt_photo_pil(pil_img, max_luma=0.90)
                prefer_jpg = pil_out.mode == "RGB" and (src_was_jpeg or (pil_out.width * pil_out.height >= 400_000))
                new_obj = pdf.make_indirect(make_pdf_image_xobject(pdf, pil_out, prefer_jpeg=prefer_jpg))
            mean_ink = 1.0

        val = (new_obj, kind, orig_y, mean_ink)
        if xobj.objgen != (0, 0):
            self._image_cache.put_item(key, val)
        return val

    def _get_dimmed_gs(self, pdf: pikepdf.Pdf, gs_dict: pikepdf.Dictionary, mean_ink: float) -> pikepdf.Dictionary:
        """Clone an ExtGState with watermark-safe low alpha without mutating shared objects."""
        orig_ca = float(gs_dict.get("/ca", 1.0))
        if orig_ca <= 0.25:
            target_ca = min(orig_ca, 0.08)
        else:
            target_ca = min(orig_ca, 0.08 / max(mean_ink, 0.12))
        target_ca = max(0.03, min(0.18, round(target_ca, 4)))

        gs_og = gs_dict.objgen
        cache_key = (gs_og, target_ca)
        if gs_og != (0, 0) and cache_key in self._gs_cache:
            return self._gs_cache[cache_key]

        cloned = copy.copy(gs_dict)
        cloned[Name.ca] = target_ca
        cloned[Name.CA] = target_ca
        ind = pdf.make_indirect(cloned)
        if gs_og != (0, 0):
            self._gs_cache[cache_key] = ind
        return ind

    def _rewrite_instructions(
        self,
        pdf: pikepdf.Pdf,
        insts: List[Any],
        resources: pikepdf.Dictionary,
        parent_resources: pikepdf.Dictionary,
        init_ctm: Matrix,
        init_clip: BBox,
        crop_area: float,
        surface_stack: Any,
        visited_forms: Optional[set] = None,
        page_idx: int = 0,
        page_plan: Optional[PageEnhancePlan] = None,
        dark_fg_bbox_keys: Optional[set] = None,
        init_oc_off: bool = False,
    ) -> Tuple[List[Any], int]:
        if visited_forms is None:
            visited_forms = set()

        def get_res_dict(subkey: str) -> Optional[pikepdf.Dictionary]:
            if resources and subkey in resources:
                return resources[subkey]
            if parent_resources and subkey in parent_resources:
                return parent_resources[subkey]
            return None

        state = GState(ctm=init_ctm, clip_bbox=init_clip)
        stack: List[GState] = []
        out: List[Any] = []
        mc_stack: List[bool] = []

        path_insts: List[Any] = []
        path_pts: List[Tuple[float, float]] = []
        path_segs: List[Segment] = []
        cur_pt: Tuple[float, float] = (0.0, 0.0)
        subpath_start: Tuple[float, float] = (0.0, 0.0)
        subpath_count = 0
        has_curves = False
        pending_clip = False
        in_text = False

        def push_surface(bbox: BBox, mapped: RGB, orig_y: float) -> None:
            if mc_stack and mc_stack[-1]:
                return
            if (not mc_stack) and init_oc_off:
                return
            eff_ca = max(0.0, min(1.0, min(state.ca, state.bm_alpha_cap)))
            if eff_ca < 0.98:
                cx_s = 0.5 * (bbox[0] + bbox[2])
                cy_s = 0.5 * (bbox[1] + bbox[3])
                under = self._lookup_surface(cx_s, cy_s, surface_stack)
                eff_y = eff_ca * orig_y + (1.0 - eff_ca) * under.orig_Y
                eff_rgb: RGB = (
                    eff_ca * mapped[0] + (1.0 - eff_ca) * under.mapped_rgb[0],
                    eff_ca * mapped[1] + (1.0 - eff_ca) * under.mapped_rgb[1],
                    eff_ca * mapped[2] + (1.0 - eff_ca) * under.mapped_rgb[2],
                )
                surface_stack.append(PaintedSurface(bbox=bbox, mapped_rgb=eff_rgb, orig_Y=eff_y))
            else:
                surface_stack.append(PaintedSurface(bbox=bbox, mapped_rgb=mapped, orig_Y=orig_y))

        def emit_rg_if_needed(rgb: Optional[RGB]) -> None:
            if rgb is None:
                return
            r, g, b = (_fmt(rgb[0]), _fmt(rgb[1]), _fmt(rgb[2]))
            if state.emitted_rg is None or any(abs(a - b_) > 1e-4 for a, b_ in zip((r, g, b), state.emitted_rg)):
                out.append(ContentStreamInstruction([r, g, b], Operator("rg")))
                state.emitted_rg = (r, g, b)

        def emit_RG_if_needed(rgb: Optional[RGB]) -> None:
            if rgb is None:
                return
            r, g, b = (_fmt(rgb[0]), _fmt(rgb[1]), _fmt(rgb[2]))
            if state.emitted_RG is None or any(abs(a - b_) > 1e-4 for a, b_ in zip((r, g, b), state.emitted_RG)):
                out.append(ContentStreamInstruction([r, g, b], Operator("RG")))
                state.emitted_RG = (r, g, b)

        def flush_path_reset() -> None:
            nonlocal path_insts, path_pts, path_segs, subpath_count, has_curves, pending_clip
            path_insts = []
            path_pts = []
            path_segs = []
            subpath_count = 0
            has_curves = False
            pending_clip = False

        active_gs_name: Optional[pikepdf.Name] = None
        active_gs_dict: Optional[pikepdf.Dictionary] = None
        gs_dict_stack: List[Tuple[Optional[pikepdf.Name], Optional[pikepdf.Dictionary]]] = []

        xobjs_map = get_res_dict("/XObject")
        extgs_map = get_res_dict("/ExtGState")
        shading_map = get_res_dict("/Shading")
        pattern_map = get_res_dict("/Pattern")
        props_map = get_res_dict("/Properties")
        active_fill_pat: Optional[Tuple[pikepdf.Name, RGB, float]] = None
        active_stroke_pat: Optional[pikepdf.Name] = None
        pat_stack: List[Tuple[Optional[Tuple[pikepdf.Name, RGB, float]], Optional[pikepdf.Name]]] = []

        for inst in insts:
            cur_oc_off = mc_stack[-1] if mc_stack else init_oc_off
            if isinstance(inst, ContentStreamInlineImage):
                im = inst.iimage
                try:
                    if bool(im.image_mask):
                        if state.raw_fill is not None:
                            surf = self._lookup_surface(*_xf_pt(0.5, 0.5, state.ctm), surface_stack)
                            mapped = map_color(state.raw_fill, "text", self.theme, surf.mapped_rgb, surf.orig_Y)
                            emit_rg_if_needed(mapped)
                        out.append(inst)
                        continue

                    if max(im.width, im.height) >= 8 and (im.width * im.height) >= 16:
                        pil_in = im.as_pil_image()
                        img_bbox = _intersect_bbox(_xf_bbox([(0, 0), (1, 0), (0, 1), (1, 1)], state.ctm), state.clip_bbox)
                        isurf = self._lookup_surface(0.5 * (img_bbox[0] + img_bbox[2]), 0.5 * (img_bbox[1] + img_bbox[3]), surface_stack)
                        kind, orig_y = classify_pil_image(pil_in, container_orig_Y=isurf.orig_Y)
                        if kind == "scan_or_diagram" or (kind == "photo" and has_bright_glare(pil_in)):
                            if kind == "scan_or_diagram":
                                pil_out = adapt_scan_or_diagram_pil(pil_in, self.theme, is_scan_like=min(im.width, im.height) >= 900)
                                mapped_img_bg = self.theme.bg
                            else:
                                pil_out = adapt_photo_pil(pil_in, max_luma=0.90)
                                mapped_img_bg = (orig_y, orig_y, orig_y)
                            self._inline_counter += 1
                            inl_name = Name(f"/Im_inl_{self._inline_counter}")
                            new_xobj = pdf.make_indirect(
                                make_pdf_image_xobject(
                                    pdf, pil_out, prefer_jpeg=False, compact_palette=(pil_out.mode in ("P", "L", "1"))
                                )
                            )
                            if "/XObject" not in resources:
                                resources[Name.XObject] = pikepdf.Dictionary()
                            resources["/XObject"][inl_name] = new_xobj
                            xobjs_map = resources["/XObject"]
                            if kind != "already_dark":
                                push_surface(img_bbox, mapped_img_bg, orig_y)
                            out.append(ContentStreamInstruction([inl_name], Operator("Do")))
                            continue
                except Exception:
                    pass
                out.append(inst)
                continue

            op = str(inst.operator)
            args = inst.operands

            if op == "BMC":
                mc_stack.append(cur_oc_off)
                out.append(inst)
            elif op == "BDC":
                hidden_oc = False
                if len(args) >= 2 and args[0] == Name.OC:
                    oc_dict = args[1] if isinstance(args[1], pikepdf.Dictionary) else (
                        props_map.get(args[1]) if props_map and isinstance(args[1], pikepdf.Name) else None
                    )
                    if oc_dict is not None:
                        hidden_oc = self._is_oc_hidden(oc_dict)
                mc_stack.append(cur_oc_off or hidden_oc)
                out.append(inst)
            elif op == "EMC":
                if mc_stack:
                    mc_stack.pop()
                out.append(inst)
            elif op == "q":
                stack.append(state.clone())
                gs_dict_stack.append((active_gs_name, active_gs_dict))
                pat_stack.append((active_fill_pat, active_stroke_pat))
                out.append(inst)
            elif op == "Q":
                if stack:
                    state = stack.pop()
                    active_gs_name, active_gs_dict = gs_dict_stack.pop()
                    active_fill_pat, active_stroke_pat = pat_stack.pop()
                    out.append(inst)
            elif op == "cm" and len(args) == 6:
                m = tuple(float(v) for v in args)
                state.ctm = _mat_mul(m, state.ctm)  # type: ignore
                out.append(inst)
            elif op == "w" and args:
                state.line_width = float(args[0])
                out.append(inst)
            elif op == "gs" and args:
                gname = args[0]
                active_gs_name = gname
                active_gs_dict = None
                if extgs_map and gname in extgs_map:
                    gs_obj = extgs_map[gname]
                    active_gs_dict = gs_obj
                    if "/ca" in gs_obj:
                        state.ca = float(gs_obj["/ca"])
                    if "/CA" in gs_obj:
                        state.CA = float(gs_obj["/CA"])
                    raw_bm = gs_obj.get("/BM")
                    bm_name: Optional[str] = None
                    if isinstance(raw_bm, pikepdf.Name):
                        bm_name = str(raw_bm)
                    elif isinstance(raw_bm, pikepdf.Array):
                        for bitem in raw_bm:
                            if isinstance(bitem, pikepdf.Name):
                                bm_name = str(bitem)
                                break
                    if bm_name is not None:
                        state.bm_name = bm_name
                        if bm_name in ("/Multiply", "/Darken", "/Screen"):
                            state.bm_alpha_cap = 0.35
                        else:
                            state.bm_alpha_cap = 1.0
                    force_bm_normal = bm_name in ("/Multiply", "/Darken", "/Screen")
                    orig_gs_ca = float(gs_obj.get("/ca", 1.0))
                    orig_gs_CA = float(gs_obj.get("/CA", 1.0))
                    need_clone = force_bm_normal or (
                        state.bm_alpha_cap < 1.0
                        and (orig_gs_ca > state.bm_alpha_cap or orig_gs_CA > state.bm_alpha_cap or "/ca" not in gs_obj)
                    )
                    if need_clone:
                        cap = state.bm_alpha_cap
                        cache_k = ("bm", gs_obj.objgen, cap, force_bm_normal)
                        if cache_k in self._gs_cache:
                            cloned_ind = self._gs_cache[cache_k]
                        else:
                            cloned_bm = copy.copy(gs_obj)
                            if force_bm_normal:
                                cloned_bm[Name.BM] = Name.Normal
                            cloned_bm[Name.ca] = min(orig_gs_ca, cap)
                            cloned_bm[Name.CA] = min(orig_gs_CA, cap)
                            cloned_ind = pdf.make_indirect(cloned_bm)
                            self._gs_cache[cache_k] = cloned_ind
                        new_name = Name(f"{gname}_dm_{int(round(cap * 100))}")
                        if "/ExtGState" not in resources:
                            resources[Name.ExtGState] = pikepdf.Dictionary()
                        resources["/ExtGState"][new_name] = cloned_ind
                        extgs_map = resources["/ExtGState"]
                        out.append(ContentStreamInstruction([new_name], Operator("gs")))
                        continue
                out.append(inst)

            elif op == "cs" and args:
                state.fill_cs = _resolve_colorspace(args[0], resources or parent_resources)
                if state.fill_cs.kind != "Pattern":
                    active_fill_pat = None
            elif op == "CS" and args:
                state.stroke_cs = _resolve_colorspace(args[0], resources or parent_resources)
                if state.stroke_cs.kind != "Pattern":
                    active_stroke_pat = None
            elif op == "g" and args:
                active_fill_pat = None
                state.fill_cs = ColorSpec("DeviceGray", 1)
                state.raw_fill = _eval_color_operands(state.fill_cs, args)
            elif op == "G" and args:
                active_stroke_pat = None
                state.stroke_cs = ColorSpec("DeviceGray", 1)
                state.raw_stroke = _eval_color_operands(state.stroke_cs, args)
            elif op == "rg" and len(args) >= 3:
                active_fill_pat = None
                state.fill_cs = ColorSpec("DeviceRGB", 3)
                state.raw_fill = _eval_color_operands(state.fill_cs, args)
            elif op == "RG" and len(args) >= 3:
                active_stroke_pat = None
                state.stroke_cs = ColorSpec("DeviceRGB", 3)
                state.raw_stroke = _eval_color_operands(state.stroke_cs, args)
            elif op == "k" and len(args) >= 4:
                active_fill_pat = None
                state.fill_cs = ColorSpec("DeviceCMYK", 4)
                state.raw_fill = _eval_color_operands(state.fill_cs, args)
            elif op == "K" and len(args) >= 4:
                active_stroke_pat = None
                state.stroke_cs = ColorSpec("DeviceCMYK", 4)
                state.raw_stroke = _eval_color_operands(state.stroke_cs, args)
            elif op in ("sc", "scn"):
                if state.fill_cs.kind == "Pattern":
                    state.raw_fill = None
                    if args and isinstance(args[-1], pikepdf.Name) and pattern_map and args[-1] in pattern_map:
                        pname = args[-1]
                        pobj = pattern_map[pname]
                        if self._is_simple_pattern2(pobj, resources or parent_resources):
                            new_pat, avg_mapped, avg_orig_y = self._adapt_simple_pattern2(
                                pdf, pobj, resources or parent_resources
                            )
                            new_pname = Name(f"{pname}_dm")
                            if "/Pattern" not in resources:
                                resources[Name.Pattern] = pikepdf.Dictionary()
                            resources["/Pattern"][new_pname] = new_pat
                            pattern_map = resources["/Pattern"]
                            active_fill_pat = (new_pname, avg_mapped, avg_orig_y)
                        else:
                            active_fill_pat = None
                            out.append(ContentStreamInstruction([Name.Pattern], Operator("cs")))
                            out.append(inst)
                            state.emitted_rg = None
                    else:
                        active_fill_pat = None
                else:
                    active_fill_pat = None
                    state.raw_fill = _eval_color_operands(state.fill_cs, args)
            elif op in ("SC", "SCN"):
                if state.stroke_cs.kind == "Pattern":
                    state.raw_stroke = None
                    if args and isinstance(args[-1], pikepdf.Name) and pattern_map and args[-1] in pattern_map:
                        pname = args[-1]
                        pobj = pattern_map[pname]
                        if self._is_simple_pattern2(pobj, resources or parent_resources):
                            new_pat, _, _ = self._adapt_simple_pattern2(
                                pdf, pobj, resources or parent_resources
                            )
                            new_pname = Name(f"{pname}_dm")
                            if "/Pattern" not in resources:
                                resources[Name.Pattern] = pikepdf.Dictionary()
                            resources["/Pattern"][new_pname] = new_pat
                            pattern_map = resources["/Pattern"]
                            active_stroke_pat = new_pname
                        else:
                            active_stroke_pat = None
                            out.append(ContentStreamInstruction([Name.Pattern], Operator("CS")))
                            out.append(inst)
                            state.emitted_RG = None
                    else:
                        active_stroke_pat = None
                else:
                    active_stroke_pat = None
                    state.raw_stroke = _eval_color_operands(state.stroke_cs, args)

            elif op == "sh" and args and shading_map and args[0] in shading_map:
                sh_name = args[0]
                sh_obj = shading_map[sh_name]
                if self._is_simple_2stop_shading(sh_obj, resources or parent_resources):
                    new_sh, avg_mapped, avg_orig_y = self._adapt_simple_shading(pdf, sh_obj, resources or parent_resources)
                    new_sh_name = Name(f"{sh_name}_dm")
                    if "/Shading" not in resources:
                        resources[Name.Shading] = pikepdf.Dictionary()
                    resources["/Shading"][new_sh_name] = new_sh
                    shading_map = resources["/Shading"]
                    push_surface(state.clip_bbox, avg_mapped, avg_orig_y)
                    out.append(ContentStreamInstruction([new_sh_name], Operator("sh")))
                else:
                    out.append(inst)

            elif op == "BT":
                in_text = True
                state.tm = IDENTITY
                state.tlm = IDENTITY
                out.append(inst)
            elif op == "ET":
                in_text = False
                out.append(inst)
            elif op == "Tf" and args:
                fname = args[0]
                if len(args) >= 2:
                    state.font_size = float(args[1])
                is_t3 = False
                for fdict_src in (resources, parent_resources):
                    if fdict_src and "/Font" in fdict_src and isinstance(fdict_src["/Font"], pikepdf.Dictionary):
                        if fname in fdict_src["/Font"]:
                            fobj = fdict_src["/Font"][fname]
                            is_t3 = isinstance(fobj, pikepdf.Dictionary) and fobj.get("/Subtype") == Name.Type3
                            break
                state.font_is_type3 = is_t3
                out.append(inst)
            elif op == "Tz" and args:
                state.tz = float(args[0])
                out.append(inst)
            elif op == "Tr" and args:
                state.tr = int(args[0])
                out.append(inst)
            elif op == "TL" and args:
                state.tl = float(args[0])
                out.append(inst)
            elif op == "Tm" and len(args) == 6:
                m = tuple(float(v) for v in args)
                state.tm = m  # type: ignore
                state.tlm = m  # type: ignore
                out.append(inst)
            elif op in ("Td", "TD") and len(args) >= 2:
                tx, ty = float(args[0]), float(args[1])
                if op == "TD":
                    state.tl = -ty
                state.tlm = _mat_mul((1.0, 0.0, 0.0, 1.0, tx, ty), state.tlm)
                state.tm = state.tlm
                out.append(inst)
            elif op == "T*":
                state.tlm = _mat_mul((1.0, 0.0, 0.0, 1.0, 0.0, -state.tl), state.tlm)
                state.tm = state.tlm
                out.append(inst)
            elif op in ("Tj", "TJ", "'", '"'):
                if op in ("'", '"'):
                    state.tlm = _mat_mul((1.0, 0.0, 0.0, 1.0, 0.0, -state.tl), state.tlm)
                    state.tm = state.tlm
                do_faux_bold = False
                faux_heading_fs = 12.0
                if state.tr != 3 and state.raw_fill is not None:
                    text_ctm = _mat_mul(state.tm, state.ctm)
                    ax, ay = _xf_pt(0.0, 0.0, text_ctm)
                    surf = self._lookup_surface(ax, ay, surface_stack)
                    mapped = map_color(state.raw_fill, "text", self.theme, surf.mapped_rgb, surf.orig_Y)

                    if page_plan is not None and page_plan.apply_visual and surf.orig_Y >= 0.35:
                        orig_L, orig_C, _ = rgb_to_oklch_scalar(state.raw_fill)
                        if orig_C < 0.032 and orig_L <= 0.68:
                            matched_h = None
                            for hi in page_plan.headings:
                                if (hi.bbox[0] - 6.0 <= ax <= hi.bbox[2] + 6.0) and (
                                    hi.bbox[1] - 3.0 <= ay <= hi.bbox[3] + 3.0
                                ):
                                    matched_h = hi
                                    break
                            if matched_h is not None:
                                if matched_h.tier <= 1:
                                    accent = self.theme.heading_h1
                                elif matched_h.tier == 2:
                                    accent = self.theme.heading_h2
                                else:
                                    accent = self.theme.heading_h3
                                mapped = ensure_contrast(accent, surf.mapped_rgb, 5.5, self.theme.primary_ink, max_L=0.85)
                                if (
                                    matched_h.needs_faux_bold
                                    and state.tr == 0
                                    and active_stroke_pat is None
                                    and not state.font_is_type3
                                ):
                                    do_faux_bold = True
                                    faux_heading_fs = matched_h.font_size
                            else:
                                for lt in page_plan.links:
                                    if lt.tint_run and (lt.rect[0] - 4.0 <= ax <= lt.rect[2] + 4.0) and (
                                        lt.rect[1] - 3.0 <= ay <= lt.rect[3] + 3.0
                                    ):
                                        mapped = ensure_contrast(
                                            self.theme.link_ink, surf.mapped_rgb, 5.5, self.theme.primary_ink, max_L=0.85
                                        )
                                        break

                    emit_rg_if_needed(mapped)
                    if do_faux_bold:
                        tm_ctm_scale = 0.5 * (math.hypot(text_ctm[0], text_ctm[1]) + math.hypot(text_ctm[2], text_ctm[3]))
                        target_lw = max(0.18, min(0.38, 0.018 * faux_heading_fs))
                        eff_lw = _fmt(target_lw / max(tm_ctm_scale, 1e-4))
                        out.append(ContentStreamInstruction([eff_lw], Operator("w")))
                        emit_RG_if_needed(mapped)
                        out.append(ContentStreamInstruction([2], Operator("Tr")))
                    elif state.tr in (1, 2, 5, 6):
                        emit_RG_if_needed(mapped)
                out.append(inst)
                if do_faux_bold:
                    out.append(ContentStreamInstruction([state.tr], Operator("Tr")))
                    out.append(ContentStreamInstruction([_fmt(state.line_width)], Operator("w")))

            elif op == "m" and len(args) >= 2:
                cur_pt = (float(args[0]), float(args[1]))
                subpath_start = cur_pt
                subpath_count += 1
                path_pts.append(cur_pt)
                path_insts.append(inst)
            elif op == "l" and len(args) >= 2:
                nxt = (float(args[0]), float(args[1]))
                path_segs.append((cur_pt, nxt))
                cur_pt = nxt
                path_pts.append(cur_pt)
                path_insts.append(inst)
            elif op == "c" and len(args) >= 6:
                has_curves = True
                p1 = (float(args[0]), float(args[1]))
                p2 = (float(args[2]), float(args[3]))
                p3 = (float(args[4]), float(args[5]))
                path_pts.extend([p1, p2, p3])
                cur_pt = p3
                path_insts.append(inst)
            elif op == "v" and len(args) >= 4:
                has_curves = True
                p2 = (float(args[0]), float(args[1]))
                p3 = (float(args[2]), float(args[3]))
                path_pts.extend([cur_pt, p2, p3])
                cur_pt = p3
                path_insts.append(inst)
            elif op == "y" and len(args) >= 4:
                has_curves = True
                p1 = (float(args[0]), float(args[1]))
                p3 = (float(args[2]), float(args[3]))
                path_pts.extend([p1, p3])
                cur_pt = p3
                path_insts.append(inst)
            elif op == "re" and len(args) >= 4:
                x, y, w, h = float(args[0]), float(args[1]), float(args[2]), float(args[3])
                subpath_count += 1
                p00, p10, p11, p01 = (x, y), (x + w, y), (x + w, y + h), (x, y + h)
                path_segs.extend([(p00, p10), (p10, p11), (p11, p01), (p01, p00)])
                path_pts.extend([p00, p10, p11, p01])
                cur_pt = p00
                subpath_start = p00
                path_insts.append(inst)
            elif op == "h":
                if cur_pt != subpath_start:
                    path_segs.append((cur_pt, subpath_start))
                cur_pt = subpath_start
                path_insts.append(inst)
            elif op in ("W", "W*"):
                pending_clip = True
                path_insts.append(inst)
            elif op == "n":
                if pending_clip and path_pts:
                    clip_cand = _xf_bbox(path_pts, state.ctm)
                    state.clip_bbox = _intersect_bbox(state.clip_bbox, clip_cand)
                out.extend(path_insts)
                out.append(inst)
                flush_path_reset()

            elif op in ("f", "F", "f*", "S", "s", "B", "B*", "b", "b*"):
                if op in ("s", "b", "b*") and cur_pt != subpath_start:
                    path_segs.append((cur_pt, subpath_start))

                if pending_clip and path_pts:
                    state.clip_bbox = _intersect_bbox(state.clip_bbox, _xf_bbox(path_pts, state.ctm))

                raw_bbox = _xf_bbox(path_pts, state.ctm)
                bbox = _intersect_bbox(raw_bbox, state.clip_bbox)
                pw = bbox[2] - bbox[0]
                ph = bbox[3] - bbox[1]
                area = pw * ph
                cx = 0.5 * (bbox[0] + bbox[2])
                cy = 0.5 * (bbox[1] + bbox[3])

                # Check orthogonal H/V geometry in page coordinates
                all_hv = bool(path_segs) and all(
                    (abs(x1 - x0) <= 0.6 or abs(y1 - y0) <= 0.6)
                    for (x0, y0), (x1, y1) in ((_xf_pt(p0[0], p0[1], state.ctm), _xf_pt(p1[0], p1[1], state.ctm)) for p0, p1 in path_segs)
                )
                ctm_scale = 0.5 * (math.hypot(state.ctm[0], state.ctm[1]) + math.hypot(state.ctm[2], state.ctm[3]))
                page_lw = state.line_width * ctm_scale

                does_fill = op in ("f", "F", "f*", "B", "B*", "b", "b*")
                does_stroke = op in ("S", "s", "B", "B*", "b", "b*")

                drop_fill = False
                if does_fill and active_fill_pat is not None:
                    pname_dm, pat_mapped, pat_orig_y = active_fill_pat
                    out.append(ContentStreamInstruction([Name.Pattern], Operator("cs")))
                    out.append(ContentStreamInstruction([pname_dm], Operator("scn")))
                    state.emitted_rg = None
                    push_surface(bbox, pat_mapped, pat_orig_y)
                elif does_fill and state.raw_fill is not None:
                    orig_y_fill = wcag_luminance(state.raw_fill)
                    surf = self._lookup_surface(cx, cy, surface_stack)
                    if area >= 0.65 * crop_area and orig_y_fill > 0.80:
                        drop_fill = True
                        push_surface(bbox, self.theme.bg, 1.0)
                    else:
                        bbox_key = (round(bbox[0], 1), round(bbox[1], 1), round(bbox[2], 1), round(bbox[3], 1))
                        is_curved_glyph = has_curves and (len(path_pts) > 24 or subpath_count >= 2) and area < 0.04 * crop_area
                        is_dark_fg = (orig_y_fill < 0.12) and (
                            (dark_fg_bbox_keys is not None and bbox_key in dark_fg_bbox_keys)
                            or is_curved_glyph
                        )
                        is_short_border_joint = (
                            (not has_curves)
                            and (not is_dark_fg)
                            and all_hv
                            and subpath_count <= 2
                            and len(path_pts) <= 10
                            and min(pw, ph) <= 1.8
                            and max(pw, ph) >= 1.5
                            and max(pw, ph) >= 2.0 * max(min(pw, ph), 1e-4)
                            and area < 400.0
                        )
                        is_thin_ortho = is_short_border_joint or (
                            (not has_curves)
                            and subpath_count <= 2
                            and len(path_pts) <= 10
                            and min(pw, ph) <= 2.5
                            and max(pw, ph) >= 12.0
                            and max(pw, ph) >= 6.0 * max(min(pw, ph), 1e-4)
                        )
                        is_white_icon_on_dark = (
                            surf.orig_Y < 0.35
                            and orig_y_fill >= 0.90
                            and (has_curves or area < 2500.0)
                        )
                        is_vector_glyph_run = (subpath_count > 4) or (area < 400.0 and has_curves and len(path_pts) > 24) or is_dark_fg
                        is_surface = (not is_vector_glyph_run) and (not is_white_icon_on_dark) and (
                            (area >= 400.0)
                            or ((not has_curves) and min(pw, ph) >= 6.0 and area >= 120.0)
                        )
                        if is_thin_ortho:
                            if orig_y_fill >= 0.92:
                                drop_fill = True
                            else:
                                mapped_fill = map_color(state.raw_fill, "border", self.theme, surf.mapped_rgb, surf.orig_Y)
                                emit_rg_if_needed(mapped_fill)
                        elif is_surface:
                            mapped_fill = map_color(state.raw_fill, "surface", self.theme, surf.mapped_rgb, surf.orig_Y)
                            emit_rg_if_needed(mapped_fill)
                            push_surface(bbox, mapped_fill, orig_y_fill)
                        else:
                            mapped_fill = map_color(state.raw_fill, "text", self.theme, surf.mapped_rgb, surf.orig_Y)
                            emit_rg_if_needed(mapped_fill)

                if does_stroke and active_stroke_pat is not None:
                    out.append(ContentStreamInstruction([Name.Pattern], Operator("CS")))
                    out.append(ContentStreamInstruction([active_stroke_pat], Operator("SCN")))
                    state.emitted_RG = None
                elif does_stroke and state.raw_stroke is not None:
                    is_border_stroke = (
                        (not in_text)
                        and (not has_curves)
                        and all_hv
                        and page_lw <= 3.0
                        and max(pw, ph) >= 12.0
                    )
                    surf = self._lookup_surface(cx, cy, surface_stack)
                    stroke_role = "border" if is_border_stroke else "text"
                    mapped_stroke = map_color(
                        state.raw_stroke, stroke_role, self.theme, surf.mapped_rgb, surf.orig_Y
                    )
                    emit_RG_if_needed(mapped_stroke)

                if drop_fill and not does_stroke:
                    flush_path_reset()
                    continue

                if drop_fill and does_stroke:
                    op_out = "S" if op in ("B", "B*") else "s"
                    out.extend(path_insts)
                    out.append(ContentStreamInstruction([], Operator(op_out)))
                else:
                    out.extend(path_insts)
                    out.append(inst)
                flush_path_reset()

            elif op == "Do" and args and xobjs_map and args[0] in xobjs_map:
                xname = args[0]
                xobj = xobjs_map[xname]
                subtype = xobj.get("/Subtype")
                obj_oc_hidden = cur_oc_off or ("/OC" in xobj and self._is_oc_hidden(xobj["/OC"]))

                if subtype == Name.Image:
                    img_bbox = _intersect_bbox(_xf_bbox([(0, 0), (1, 0), (0, 1), (1, 1)], state.ctm), state.clip_bbox)
                    icx = 0.5 * (img_bbox[0] + img_bbox[2])
                    icy = 0.5 * (img_bbox[1] + img_bbox[3])
                    img_bg_surf = self._lookup_surface(icx, icy, surface_stack)
                    is_mask = bool(xobj.get("/ImageMask", False))
                    if is_mask and state.raw_fill is not None:
                        mapped = map_color(state.raw_fill, "text", self.theme, img_bg_surf.mapped_rgb, img_bg_surf.orig_Y)
                        emit_rg_if_needed(mapped)
                        out.append(inst)
                        continue

                    is_wm = (self.watermarks == "dim") and (xobj.objgen in self._watermark_objgens)
                    if self.watermarks == "keep-original" and xobj.objgen in self._watermark_objgens:
                        out.append(inst)
                        continue

                    img_cov = _bbox_area(img_bbox) / crop_area
                    new_img, kind, orig_y, mean_ink = self._get_or_adapt_image(
                        pdf,
                        xobj,
                        is_wm=is_wm,
                        container_orig_y=img_bg_surf.orig_Y,
                        enhance_scan=(self.enhance != "off" and img_cov >= 0.50),
                        owner_resources=resources or parent_resources,
                    )
                    new_name = Name(f"{xname}_{'wm' if is_wm else 'dm'}")
                    if "/XObject" not in resources:
                        resources[Name.XObject] = pikepdf.Dictionary()
                    resources["/XObject"][new_name] = new_img
                    xobjs_map = resources["/XObject"]

                    if kind == "watermark":
                        if active_gs_dict is not None and active_gs_name is not None:
                            dimmed_gs = self._get_dimmed_gs(pdf, active_gs_dict, mean_ink)
                            gs_new_name = Name(f"{active_gs_name}_wm")
                            if "/ExtGState" not in resources:
                                resources[Name.ExtGState] = pikepdf.Dictionary()
                            resources["/ExtGState"][gs_new_name] = dimmed_gs
                            extgs_map = resources["/ExtGState"]
                            out.append(ContentStreamInstruction([gs_new_name], Operator("gs")))
                        else:
                            dimmed_gs = self._get_dimmed_gs(pdf, pikepdf.Dictionary(ca=1.0, CA=1.0), mean_ink)
                            gs_new_name = Name("/GS_wm_auto")
                            if "/ExtGState" not in resources:
                                resources[Name.ExtGState] = pikepdf.Dictionary()
                            resources["/ExtGState"][gs_new_name] = dimmed_gs
                            extgs_map = resources["/ExtGState"]
                            out.append(ContentStreamInstruction([], Operator("q")))
                            out.append(ContentStreamInstruction([gs_new_name], Operator("gs")))
                            out.append(ContentStreamInstruction([new_name], Operator("Do")))
                            out.append(ContentStreamInstruction([], Operator("Q")))
                            continue
                    elif not obj_oc_hidden:
                        mapped_img_bg = self.theme.bg if kind == "scan_or_diagram" else (orig_y, orig_y, orig_y)
                        push_surface(img_bbox, mapped_img_bg, orig_y)

                    out.append(ContentStreamInstruction([new_name], Operator("Do")))

                elif subtype == Name.Form:
                    og = xobj.objgen
                    if og in visited_forms:
                        out.append(inst)
                        continue
                    visited_forms.add(og)

                    form_matrix = tuple(float(v) for v in xobj.get("/Matrix", IDENTITY))
                    eff_ctm = _mat_mul(form_matrix, state.ctm)  # type: ignore
                    fb = [float(v) for v in xobj.get("/BBox", [0, 0, 612, 792])]
                    form_pts = [(fb[0], fb[1]), (fb[2], fb[1]), (fb[2], fb[3]), (fb[0], fb[3])]
                    form_bbox = _intersect_bbox(_xf_bbox(form_pts, eff_ctm), state.clip_bbox)
                    fcx = 0.5 * (form_bbox[0] + form_bbox[2])
                    fcy = 0.5 * (form_bbox[1] + form_bbox[3])
                    bg_surf = self._lookup_surface(fcx, fcy, surface_stack)

                    has_enhance_overlap = False
                    if page_plan is not None and page_plan.apply_visual:
                        fb_pad = (form_bbox[0] - 6.0, form_bbox[1] - 6.0, form_bbox[2] + 6.0, form_bbox[3] + 6.0)
                        for hi in page_plan.headings:
                            if not (hi.bbox[2] < fb_pad[0] or fb_pad[2] < hi.bbox[0] or hi.bbox[3] < fb_pad[1] or fb_pad[3] < hi.bbox[1]):
                                has_enhance_overlap = True
                                break
                        if not has_enhance_overlap:
                            for lt in page_plan.links:
                                if lt.tint_run and not (
                                    lt.rect[2] < fb_pad[0] or fb_pad[2] < lt.rect[0] or lt.rect[3] < fb_pad[1] or fb_pad[3] < lt.rect[1]
                                ):
                                    has_enhance_overlap = True
                                    break

                    has_fg_overlap = False
                    if dark_fg_bbox_keys:
                        fb_pad = (form_bbox[0] - 1.0, form_bbox[1] - 1.0, form_bbox[2] + 1.0, form_bbox[3] + 1.0)
                        for fk in dark_fg_bbox_keys:
                            if not (fk[2] < fb_pad[0] or fb_pad[2] < fk[0] or fk[3] < fb_pad[1] or fb_pad[3] < fk[1]):
                                has_fg_overlap = True
                                break

                    needs_pos_key = has_enhance_overlap or has_fg_overlap
                    ctx_suffix = (
                        f"_p{page_idx}_{round(eff_ctm[4], 1)}_{round(eff_ctm[5], 1)}"
                        if needs_pos_key
                        else ""
                    )
                    ctx_key = (
                        og,
                        f"{round(eff_ctm[0], 3)}_{round(eff_ctm[1], 3)}_{round(eff_ctm[2], 3)}_{round(eff_ctm[3], 3)}_{round(bg_surf.orig_Y, 1)}_{rgb_to_hex(bg_surf.mapped_rgb)}{ctx_suffix}",
                    )
                    cached_entry = self._form_cache.get_item(ctx_key)
                    if cached_entry is None:
                        form_copy = pdf.make_indirect(copy.copy(xobj))
                        form_res = _clone_resource_dict(form_copy.get("/Resources"))
                        form_copy[Name.Resources] = form_res

                        start_surf_idx = len(surface_stack)
                        form_insts = pikepdf.parse_content_stream(form_copy)
                        rewritten_form, f_extra_q = self._rewrite_instructions(
                            pdf=pdf,
                            insts=form_insts,
                            resources=form_res,
                            parent_resources=resources or parent_resources,
                            init_ctm=eff_ctm,
                            init_clip=form_bbox,
                            crop_area=crop_area,
                            surface_stack=surface_stack,
                            visited_forms=visited_forms,
                            page_idx=page_idx,
                            page_plan=page_plan if has_enhance_overlap else None,
                            dark_fg_bbox_keys=dark_fg_bbox_keys,
                            init_oc_off=obj_oc_hidden,
                        )
                        for _ in range(f_extra_q):
                            rewritten_form.append(ContentStreamInstruction([], Operator("Q")))
                        form_copy.write(pikepdf.unparse_content_stream(rewritten_form))
                        deltas = list(surface_stack[start_surf_idx:])
                        self._form_cache.put_item(ctx_key, (form_copy, eff_ctm[4], eff_ctm[5], deltas))
                        cached_form = form_copy
                    else:
                        cached_form, c_tx, c_ty, deltas = cached_entry
                        if not obj_oc_hidden:
                            dx = eff_ctm[4] - c_tx
                            dy = eff_ctm[5] - c_ty
                            for ds in deltas:
                                shifted = _intersect_bbox(
                                    (ds.bbox[0] + dx, ds.bbox[1] + dy, ds.bbox[2] + dx, ds.bbox[3] + dy),
                                    form_bbox,
                                )
                                if _bbox_area(shifted) > 0.0:
                                    surface_stack.append(
                                        PaintedSurface(bbox=shifted, mapped_rgb=ds.mapped_rgb, orig_Y=ds.orig_Y)
                                    )

                    visited_forms.remove(og)
                    new_fname = Name(f"{xname}_dm")
                    if "/XObject" not in resources:
                        resources[Name.XObject] = pikepdf.Dictionary()
                    resources["/XObject"][new_fname] = cached_form
                    xobjs_map = resources["/XObject"]
                    out.append(ContentStreamInstruction([new_fname], Operator("Do")))
                else:
                    out.append(inst)
            else:
                out.append(inst)

        return out, len(stack)
