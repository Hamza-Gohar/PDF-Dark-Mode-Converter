"""Unified pikepdf vector + pypdfium2 raster PDF dark-mode converter."""

from __future__ import annotations

import copy
import math
from collections import OrderedDict
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

import numpy as np
import pikepdf
import pypdfium2 as pdfium
from PIL import Image
from pikepdf import ContentStreamInlineImage, ContentStreamInstruction, Name, Operator, PdfImage

from .colors import RGB, Theme, ensure_contrast, get_theme, map_color, rgb_to_hex, rgb_to_oklch_scalar, wcag_luminance
from .enhancer import (
    DocumentEnhancePlan,
    PageEnhancePlan,
    PageGeometryMeta,
    analyze_document_enhancement,
    apply_outlines_to_pdf,
    inject_page_links,
)
from .images import (
    adapt_photo_pil,
    adapt_scan_or_diagram_pil,
    adapt_watermark_pil,
    classify_pil_image,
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
    for sub in ("/XObject", "/ExtGState", "/Shading", "/ColorSpace", "/Pattern", "/Font"):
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
    tr: int = 0
    line_width: float = 1.0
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
            tr=self.tr,
            line_width=self.line_width,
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
        if family == "/Pattern":
            return ColorSpec("Pattern", 0)
        if family == "/Lab":
            return ColorSpec("Lab", 3)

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
        if isinstance(tint_fn, pikepdf.Dictionary) and int(tint_fn.get("/FunctionType", 0)) == 2:
            c0 = [float(x) for x in tint_fn.get("/C0", [0.0] * alt.n_comp)]
            c1 = [float(x) for x in tint_fn.get("/C1", [1.0] * alt.n_comp)]
            n_exp = float(tint_fn.get("/N", 1.0))
            t_p = math.pow(t, n_exp)
            vals = [c0[i] + t_p * (c1[i] - c0[i]) for i in range(min(len(c0), len(c1)))]
            return _eval_color_operands(alt, vals)
        if alt.kind == "DeviceCMYK":
            return _cmyk_to_rgb(0.0, 0.0, 0.0, t)
        v = 1.0 - t
        return (v, v, v)
    if cs.kind == "Indexed":
        base, hival, lut_bytes = cs.extra
        idx = max(0, min(hival, int(round(nums[-1])) if nums else 0))
        stride = max(1, base.n_comp)
        start = idx * stride
        if start + stride <= len(lut_bytes):
            comp = [lut_bytes[start + i] / 255.0 for i in range(stride)]
            return _eval_color_operands(base, comp)
        return (0.0, 0.0, 0.0)
    if cs.kind == "Lab" and len(nums) >= 3:
        L_star = max(0.0, min(100.0, nums[-3])) / 100.0
        return (L_star, L_star, L_star)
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
        if enhance not in ("auto", "always", "off"):
            raise ValueError(f"Unknown enhance mode '{enhance}'. Choose from: auto, always, off")
        self.theme: Theme = get_theme(theme_name)
        self.mode = mode
        self.watermarks = watermarks
        self.raster_dpi = raster_dpi
        self.enhance = enhance
        self._watermark_objgens: set = set()
        self._image_cache = _LRUCache(maxsize=32)
        self._form_cache = _LRUCache(maxsize=32)
        self._gs_cache: Dict[Tuple[Any, float], pikepdf.Dictionary] = {}
        self._shading_cache: Dict[Any, Tuple[pikepdf.Dictionary, RGB, float]] = {}
        self._pattern_cache: Dict[Any, Tuple[pikepdf.Dictionary, RGB, float]] = {}
        self._inline_counter = 0

    def _reset_caches(self) -> None:
        self._watermark_objgens.clear()
        self._image_cache.clear()
        self._form_cache.clear()
        self._gs_cache.clear()
        self._shading_cache.clear()
        self._pattern_cache.clear()
        self._inline_counter = 0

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
        stats: Dict[str, Any] = {
            "pages": 0,
            "vector_pages": 0,
            "raster_pages": 0,
            "skipped_dark": 0,
            "watermarks_dimmed": 0,
            "pages_enhanced": 0,
            "outlines_added": 0,
            "links_added": 0,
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

                if self.watermarks == "dim" and self.mode != "raster":
                    if progress_callback is not None:
                        progress_callback(ProgressUpdate("Scanning watermarks", 0, None))
                    self._prescan_watermarks(pdf)
                    stats["watermarks_dimmed"] = len(self._watermark_objgens)

                analyses = [self._analyze_page(page, idx) for idx, page in enumerate(pdf.pages)]

                enhance_plan = DocumentEnhancePlan(False, False, False, "disabled")
                if self.enhance != "off" and not all(a.is_already_dark for a in analyses):
                    try:
                        pdfium_doc = pdfium.PdfDocument(str(input_path), password=password)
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
                                pdfium_doc = pdfium.PdfDocument(str(input_path), password=password)
                            self._convert_page_via_raster(pdf, page, pdfium_doc, page_idx, analysis)
                            stats["raster_pages"] += 1
                            if page_plan and page_plan.links:
                                stats["links_added"] += inject_page_links(
                                    pdf, page, page_plan.links, is_raster_rotated=(analysis.rotate != 0)
                                )
                    else:
                        if analysis.is_already_dark:
                            stats["skipped_dark"] += 1
                        elif self.mode == "auto" and analysis.has_unsupported_complex:
                            if pdfium_doc is None:
                                pdfium_doc = pdfium.PdfDocument(str(input_path), password=password)
                            self._convert_page_via_raster(pdf, page, pdfium_doc, page_idx, analysis)
                            stats["raster_pages"] += 1
                            if page_plan and page_plan.links:
                                stats["links_added"] += inject_page_links(
                                    pdf, page, page_plan.links, is_raster_rotated=(analysis.rotate != 0)
                                )
                        else:
                            self._convert_vector_page(pdf, page, page_idx, page_plan)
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

                if enhance_plan.apply_outlines and enhance_plan.outline_items:
                    stats["outlines_added"] = apply_outlines_to_pdf(pdf, enhance_plan.outline_items)

                if progress_callback is not None:
                    progress_callback(ProgressUpdate("Saving PDF", 0, None))
                pdf.save(tmp_path, compress_streams=True, object_stream_mode=pikepdf.ObjectStreamMode.generate)

            tmp_path.replace(output_path)
            return stats
        finally:
            if pdfium_doc is not None:
                pdfium_doc.close()
            if tmp_path.exists():
                try:
                    tmp_path.unlink()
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
                                sm_pil = PdfImage(xobj["/SMask"]).as_pil_image().convert("L")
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

    def _is_simple_2stop_shading(self, sh_obj: Any, resources: Optional[pikepdf.Dictionary]) -> bool:
        """Return True iff sh_obj is a simple ShadingType 2/3 with a single FunctionType 2 in supported CS."""
        if not isinstance(sh_obj, pikepdf.Dictionary):
            return False
        stype = int(sh_obj.get("/ShadingType", 0))
        if stype not in (2, 3):
            return False
        cs = _resolve_colorspace(sh_obj.get("/ColorSpace", Name.DeviceRGB), resources)
        if cs.kind not in ("DeviceRGB", "DeviceGray", "DeviceCMYK"):
            return False
        fn = sh_obj.get("/Function")
        if not isinstance(fn, pikepdf.Dictionary) or int(fn.get("/FunctionType", 0)) != 2:
            return False
        if float(fn.get("/N", 1.0)) != 1.0:
            return False
        dom = [float(x) for x in fn.get("/Domain", [0.0, 1.0])]
        return len(dom) >= 2 and dom[0] == 0.0 and dom[1] == 1.0

    def _adapt_simple_shading(
        self, pdf: pikepdf.Pdf, sh_obj: pikepdf.Dictionary, resources: Optional[pikepdf.Dictionary]
    ) -> Tuple[pikepdf.Dictionary, RGB, float]:
        """Clone a 2-stop Shading dictionary, map stops into theme dark surfaces, and convert to DeviceRGB."""
        og = sh_obj.objgen
        if og in self._shading_cache:
            return self._shading_cache[og]

        cs = _resolve_colorspace(sh_obj.get("/ColorSpace", Name.DeviceRGB), resources)
        fn = sh_obj["/Function"]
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

        sh_copy = copy.copy(sh_obj)
        sh_copy[Name.ColorSpace] = Name.DeviceRGB
        sh_copy[Name.Function] = pdf.make_indirect(fn_copy)

        if "/Background" in sh_copy:
            bg_raw = [float(x) for x in sh_copy["/Background"]]
            bg_rgb = _eval_color_operands(cs, bg_raw) or (1.0, 1.0, 1.0)
            m_bg = map_color(bg_rgb, "surface", self.theme)
            sh_copy[Name.Background] = pikepdf.Array([_fmt(m_bg[0]), _fmt(m_bg[1]), _fmt(m_bg[2])])

        sh_ind = pdf.make_indirect(sh_copy)
        avg_mapped = (0.5 * (m0[0] + m1[0]), 0.5 * (m0[1] + m1[1]), 0.5 * (m0[2] + m1[2]))
        avg_orig_Y = 0.5 * (wcag_luminance(rgb0) + wcag_luminance(rgb1))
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
        if og in self._pattern_cache:
            return self._pattern_cache[og]
        sh_ind, avg_mapped, avg_orig_Y = self._adapt_simple_shading(pdf, pat_obj["/Shading"], resources)
        pat_copy = copy.copy(pat_obj)
        pat_copy[Name.Shading] = sh_ind
        pat_ind = pdf.make_indirect(pat_copy)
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

        # Check Type 3 fonts: uncolored d1 is safe; d0 with internal colors routes to raster fallback
        fonts = page_res.get("/Font") if page_res else None
        if isinstance(fonts, pikepdf.Dictionary):
            for fobj in fonts.values():
                if isinstance(fobj, pikepdf.Dictionary) and fobj.get("/Subtype") == Name.Type3:
                    charprocs = fobj.get("/CharProcs")
                    if isinstance(charprocs, pikepdf.Dictionary):
                        for cp in charprocs.values():
                            if isinstance(cp, pikepdf.Stream):
                                try:
                                    for cinst in pikepdf.parse_content_stream(cp):
                                        if isinstance(cinst, ContentStreamInlineImage):
                                            has_complex = True
                                            break
                                        if str(cinst.operator) == "d0":
                                            has_complex = True
                                            break
                                except Exception:
                                    pass

        def walk(
            insts: List[Any],
            res: Optional[pikepdf.Dictionary],
            parent_res: Optional[pikepdf.Dictionary],
            init_ctm: Matrix,
            init_clip: BBox,
            visited: set,
        ) -> None:
            nonlocal visible_text_ops, total_path_ops, has_complex
            nonlocal last_fullpage_fill_dark, fullpage_fills_seen, max_img_cov, large_img_dark
            nonlocal has_styled_card_surface

            xobjs = (res.get("/XObject") if res else None) or (parent_res.get("/XObject") if parent_res else None)
            sh_map = (res.get("/Shading") if res else None) or (parent_res.get("/Shading") if parent_res else None)
            pat_map = (res.get("/Pattern") if res else None) or (parent_res.get("/Pattern") if parent_res else None)
            ctm_stack: List[Matrix] = []
            clip_stack: List[BBox] = []
            fill_stack: List[Optional[RGB]] = []
            cs_stack: List[ColorSpec] = []
            lw_stack: List[float] = []
            ctm = init_ctm
            clip_bbox = init_clip
            fill_cs = ColorSpec("DeviceGray", 1)
            raw_fill: Optional[RGB] = (0.0, 0.0, 0.0)
            line_width = 1.0
            tr = 0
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

                if op == "q":
                    ctm_stack.append(ctm)
                    clip_stack.append(clip_bbox)
                    fill_stack.append(raw_fill)
                    cs_stack.append(fill_cs)
                    lw_stack.append(line_width)
                elif op == "Q" and ctm_stack:
                    ctm = ctm_stack.pop()
                    clip_bbox = clip_stack.pop()
                    raw_fill = fill_stack.pop()
                    fill_cs = cs_stack.pop()
                    line_width = lw_stack.pop()
                elif op == "cm" and len(args) == 6:
                    ctm = _mat_mul(tuple(float(v) for v in args), ctm)  # type: ignore
                elif op == "w" and args:
                    line_width = float(args[0])
                elif op == "cs" and args:
                    fill_cs = _resolve_colorspace(args[0], res)
                elif op == "g" and args:
                    fill_cs = ColorSpec("DeviceGray", 1)
                    raw_fill = _eval_color_operands(fill_cs, args)
                elif op == "rg" and len(args) >= 3:
                    fill_cs = ColorSpec("DeviceRGB", 3)
                    raw_fill = _eval_color_operands(fill_cs, args)
                elif op == "k" and len(args) >= 4:
                    fill_cs = ColorSpec("DeviceCMYK", 4)
                    raw_fill = _eval_color_operands(fill_cs, args)
                elif op in ("sc", "scn"):
                    if fill_cs.kind == "Pattern":
                        if not (
                            args
                            and isinstance(args[-1], pikepdf.Name)
                            and pat_map
                            and args[-1] in pat_map
                            and self._is_simple_pattern2(pat_map[args[-1]], res or parent_res)
                        ):
                            has_complex = True
                    else:
                        raw_fill = _eval_color_operands(fill_cs, args)
                elif op == "sh":
                    if not (args and sh_map and args[0] in sh_map and self._is_simple_2stop_shading(sh_map[args[0]], res)):
                        has_complex = True
                elif op == "BT":
                    in_text = True
                elif op == "ET":
                    in_text = False
                elif op == "Tr" and args:
                    tr = int(args[0])
                elif op in ("Tj", "TJ", "'", '"'):
                    if tr != 3:
                        visible_text_ops += 1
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
                    total_path_ops += 1
                    if op in ("s", "b", "b*") and cur_pt != subpath_start:
                        segs.append((cur_pt, subpath_start))
                    if pending_clip and pts:
                        clip_bbox = _intersect_bbox(clip_bbox, _xf_bbox(pts, ctm))
                    if pts:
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
                    if sub == Name.Image:
                        bbox = _intersect_bbox(_xf_bbox([(0, 0), (1, 0), (0, 1), (1, 1)], ctm), clip_bbox)
                        cov = _bbox_area(bbox) / crop_area
                        max_img_cov = max(max_img_cov, cov)
                        if xobj.objgen not in self._watermark_objgens:
                            if self.enhance != "off" and cov < 0.70 and _bbox_area(bbox) > 4.0:
                                existing_obstacle_bboxes.append(bbox)
                            if cov >= 0.70:
                                try:
                                    kind, _ = classify_pil_image(PdfImage(xobj).as_pil_image())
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
                            walk(pikepdf.parse_content_stream(xobj), f_res, res or parent_res, eff_ctm, form_clip, visited)
                        except Exception:
                            pass
                        visited.discard(xobj.objgen)

        try:
            top_insts = pikepdf.parse_content_stream(page)
            walk(top_insts, page_res, page_res, IDENTITY, crop, set())
        except Exception:
            return PageAnalysis(False, True, 0, 0, 0.0, crop=crop, rotate=page_rot)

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
        w_pt = max(1.0, crop[2] - crop[0])
        h_pt = max(1.0, crop[3] - crop[1])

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

        img_xobj = make_pdf_image_xobject(pdf, pil_out, prefer_jpeg=True, jpeg_quality=90)
        res = _clone_resource_dict(_effective_resources(page))
        if "/XObject" not in res:
            res[Name.XObject] = pikepdf.Dictionary()
        res["/XObject"][Name("/DarkPageImg")] = pdf.make_indirect(img_xobj)
        page[Name.Resources] = res

        # pypdfium2 already applies page /Rotate & /CropBox; reset /Rotate and paint bg over union_box
        page[Name.Rotate] = 0
        bg = self.theme.bg
        uw = union_box[2] - union_box[0]
        uh = union_box[3] - union_box[1]
        stream_bytes = (
            f"q {_fmt(bg[0])} {_fmt(bg[1])} {_fmt(bg[2])} rg "
            f"{_fmt(union_box[0])} {_fmt(union_box[1])} {_fmt(uw)} {_fmt(uh)} re f Q\n"
            f"q {_fmt(w_pt)} 0 0 {_fmt(h_pt)} {_fmt(crop[0])} {_fmt(crop[1])} cm /DarkPageImg Do Q\n"
        ).encode("ascii")
        page[Name.Contents] = pdf.make_stream(stream_bytes)

    def _convert_vector_page(
        self,
        pdf: pikepdf.Pdf,
        page: pikepdf.Page,
        page_idx: int = 0,
        page_plan: Optional[PageEnhancePlan] = None,
    ) -> None:
        """Rewrite a PDF page content stream using deferred paint-time OKLab color mapping."""
        crop, union_box = _get_page_boxes(page)
        resources = _clone_resource_dict(_effective_resources(page))
        page[Name.Resources] = resources

        insts = pikepdf.parse_content_stream(page)
        surface_stack: List[PaintedSurface] = [
            PaintedSurface(bbox=union_box, mapped_rgb=self.theme.bg, orig_Y=1.0)
        ]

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

    def _adapt_annotations(
        self,
        pdf: pikepdf.Pdf,
        page: pikepdf.Page,
        page_resources: pikepdf.Dictionary,
        surface_stack: List[PaintedSurface],
    ) -> None:
        """Adapt annotation colors (/Highlight, /Ink, /FreeText) and /AP /N streams while keeping links intact."""
        annots = page.get("/Annots")
        if not isinstance(annots, pikepdf.Array):
            return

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
                c_vals = [float(x) for x in annot["/C"]]
                rgb_in: Optional[RGB] = None
                if len(c_vals) == 1:
                    rgb_in = (c_vals[0], c_vals[0], c_vals[0])
                elif len(c_vals) == 3:
                    rgb_in = (c_vals[0], c_vals[1], c_vals[2])
                elif len(c_vals) == 4:
                    rgb_in = _cmyk_to_rgb(*c_vals)
                if rgb_in is not None:
                    role = "surface" if subtype in ("/Highlight", "/Underline", "/StrikeOut", "/Squiggly") else "text"
                    mapped = map_color(rgb_in, role, self.theme, bg_surf.mapped_rgb, bg_surf.orig_Y)
                    annot[Name.C] = pikepdf.Array([_fmt(mapped[0]), _fmt(mapped[1]), _fmt(mapped[2])])

            if subtype in ("/Highlight", "/Underline", "/StrikeOut", "/Squiggly"):
                cur_ca = float(annot.get("/CA", 1.0))
                if cur_ca > 0.38:
                    annot[Name.CA] = 0.38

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
            local_surf = [PaintedSurface(bbox=local_box, mapped_rgb=bg_surf.mapped_rgb, orig_Y=bg_surf.orig_Y)]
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

    def _lookup_surface(self, px: float, py: float, surface_stack: List[PaintedSurface]) -> PaintedSurface:
        """Find topmost painted surface covering (px, py) in reverse draw order."""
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
        cached = self._image_cache.get_item(key)
        if cached is not None:
            return cached

        pil_img = PdfImage(xobj).as_pil_image()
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
            prefer_jpg = is_scan and pil_out.mode == "RGB" and (pil_out.width * pil_out.height >= 1_200_000)
            new_obj = pdf.make_indirect(make_pdf_image_xobject(pdf, pil_out, prefer_jpeg=prefer_jpg))
            mean_ink = 1.0
        elif kind == "already_dark":
            new_obj = xobj
            mean_ink = 1.0
        else:
            pil_out = adapt_photo_pil(pil_img, max_luma=0.90)
            prefer_jpg = pil_out.mode == "RGB" and (pil_out.width * pil_out.height >= 400_000)
            new_obj = pdf.make_indirect(make_pdf_image_xobject(pdf, pil_out, prefer_jpeg=prefer_jpg))
            mean_ink = 1.0

        val = (new_obj, kind, orig_y, mean_ink)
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

        cache_key = (gs_dict.objgen, target_ca)
        if cache_key in self._gs_cache:
            return self._gs_cache[cache_key]

        cloned = copy.copy(gs_dict)
        cloned[Name.ca] = target_ca
        cloned[Name.CA] = target_ca
        ind = pdf.make_indirect(cloned)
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
        surface_stack: List[PaintedSurface],
        visited_forms: Optional[set] = None,
        page_idx: int = 0,
        page_plan: Optional[PageEnhancePlan] = None,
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

        path_insts: List[Any] = []
        path_pts: List[Tuple[float, float]] = []
        path_segs: List[Segment] = []
        cur_pt: Tuple[float, float] = (0.0, 0.0)
        subpath_start: Tuple[float, float] = (0.0, 0.0)
        subpath_count = 0
        has_curves = False
        pending_clip = False
        in_text = False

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
        active_fill_pat: Optional[Tuple[pikepdf.Name, RGB, float]] = None
        active_stroke_pat: Optional[pikepdf.Name] = None
        pat_stack: List[Tuple[Optional[Tuple[pikepdf.Name, RGB, float]], Optional[pikepdf.Name]]] = []

        for inst in insts:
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

                    if min(im.width, im.height) >= 32:
                        pil_in = im.as_pil_image()
                        kind, orig_y = classify_pil_image(pil_in)
                        if kind == "scan_or_diagram" or (kind == "photo" and has_bright_glare(pil_in)):
                            if kind == "scan_or_diagram":
                                pil_out = adapt_scan_or_diagram_pil(pil_in, self.theme, is_scan_like=min(im.width, im.height) >= 900)
                                mapped_img_bg = self.theme.bg
                            else:
                                pil_out = adapt_photo_pil(pil_in, max_luma=0.90)
                                mapped_img_bg = (orig_y, orig_y, orig_y)
                            self._inline_counter += 1
                            inl_name = Name(f"/Im_inl_{self._inline_counter}")
                            new_xobj = pdf.make_indirect(make_pdf_image_xobject(pdf, pil_out, prefer_jpeg=False))
                            if "/XObject" not in resources:
                                resources[Name.XObject] = pikepdf.Dictionary()
                            resources["/XObject"][inl_name] = new_xobj
                            xobjs_map = resources["/XObject"]
                            img_bbox = _intersect_bbox(_xf_bbox([(0, 0), (1, 0), (0, 1), (1, 1)], state.ctm), state.clip_bbox)
                            surface_stack.append(PaintedSurface(bbox=img_bbox, mapped_rgb=mapped_img_bg, orig_Y=orig_y))
                            out.append(ContentStreamInstruction([inl_name], Operator("Do")))
                            continue
                except Exception:
                    pass
                out.append(inst)
                continue

            op = str(inst.operator)
            args = inst.operands

            if op == "q":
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
                    bm = str(gs_obj.get("/BM", "/Normal"))
                    if bm in ("/Multiply", "/Darken"):
                        cloned_bm = copy.copy(gs_obj)
                        cloned_bm[Name.BM] = Name.Normal
                        if "/ca" not in cloned_bm:
                            cloned_bm[Name.ca] = 0.35
                        new_name = Name(f"{gname}_dm")
                        if "/ExtGState" not in resources:
                            resources[Name.ExtGState] = pikepdf.Dictionary()
                        resources["/ExtGState"][new_name] = pdf.make_indirect(cloned_bm)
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
                            state.raw_fill = None
                        else:
                            active_fill_pat = None
                            out.append(ContentStreamInstruction([Name.Pattern], Operator("cs")))
                            out.append(inst)
                            state.emitted_rg = None
                else:
                    active_fill_pat = None
                    state.raw_fill = _eval_color_operands(state.fill_cs, args)
            elif op in ("SC", "SCN"):
                if state.stroke_cs.kind == "Pattern":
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
                            state.raw_stroke = None
                        else:
                            active_stroke_pat = None
                            out.append(ContentStreamInstruction([Name.Pattern], Operator("CS")))
                            out.append(inst)
                            state.emitted_RG = None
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
                    surface_stack.append(PaintedSurface(bbox=state.clip_bbox, mapped_rgb=avg_mapped, orig_Y=avg_orig_y))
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
                is_t3 = False
                for fdict_src in (resources, parent_resources):
                    if fdict_src and "/Font" in fdict_src and isinstance(fdict_src["/Font"], pikepdf.Dictionary):
                        if fname in fdict_src["/Font"]:
                            fobj = fdict_src["/Font"][fname]
                            is_t3 = isinstance(fobj, pikepdf.Dictionary) and fobj.get("/Subtype") == Name.Type3
                            break
                state.font_is_type3 = is_t3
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
                    surface_stack.append(PaintedSurface(bbox=bbox, mapped_rgb=pat_mapped, orig_Y=pat_orig_y))
                elif does_fill and state.raw_fill is not None:
                    orig_y_fill = wcag_luminance(state.raw_fill)
                    surf = self._lookup_surface(cx, cy, surface_stack)
                    if area >= 0.65 * crop_area and orig_y_fill > 0.80:
                        drop_fill = True
                        surface_stack.append(PaintedSurface(bbox=bbox, mapped_rgb=self.theme.bg, orig_Y=1.0))
                    else:
                        is_thin_ortho = (
                            (not has_curves)
                            and subpath_count <= 2
                            and len(path_pts) <= 10
                            and min(pw, ph) <= 2.5
                            and max(pw, ph) >= 12.0
                            and area < 400.0
                        )
                        is_white_icon_on_dark = (
                            surf.orig_Y < 0.35
                            and orig_y_fill >= 0.90
                            and (has_curves or area < 2500.0)
                        )
                        is_vector_glyph_run = (subpath_count > 4) or (area < 400.0 and has_curves and len(path_pts) > 24)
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
                            surface_stack.append(
                                PaintedSurface(bbox=bbox, mapped_rgb=mapped_fill, orig_Y=orig_y_fill)
                            )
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
                    else:
                        mapped_img_bg = self.theme.bg if kind == "scan_or_diagram" else (orig_y, orig_y, orig_y)
                        surface_stack.append(
                            PaintedSurface(bbox=img_bbox, mapped_rgb=mapped_img_bg, orig_Y=orig_y)
                        )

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

                    ctx_suffix = (
                        f"_p{page_idx}_{round(eff_ctm[4], 1)}_{round(eff_ctm[5], 1)}"
                        if has_enhance_overlap
                        else ""
                    )
                    ctx_key = (
                        og,
                        f"{round(eff_ctm[0], 3)}_{round(eff_ctm[3], 3)}_{round(bg_surf.orig_Y, 1)}_{rgb_to_hex(bg_surf.mapped_rgb)}{ctx_suffix}",
                    )
                    cached_form = self._form_cache.get_item(ctx_key)
                    if cached_form is None:
                        form_copy = pdf.make_indirect(copy.copy(xobj))
                        form_res = _clone_resource_dict(form_copy.get("/Resources"))
                        form_copy[Name.Resources] = form_res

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
                        )
                        for _ in range(f_extra_q):
                            rewritten_form.append(ContentStreamInstruction([], Operator("Q")))
                        form_copy.write(pikepdf.unparse_content_stream(rewritten_form))
                        self._form_cache.put_item(ctx_key, form_copy)
                        cached_form = form_copy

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
