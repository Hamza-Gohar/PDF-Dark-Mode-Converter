"""Adaptive typography enhancement, outline bookmarks, and link extraction for flat PDFs."""

from __future__ import annotations

import ctypes
import math
import re
import unicodedata
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Literal, Optional, Sequence, Tuple
from urllib.parse import quote, urlsplit, urlunsplit

import pikepdf
import pypdfium2 as pdfium
import pypdfium2.raw as pdfium_c
from pikepdf import Name

from .colors import rgb_to_oklch_scalar
from .progress import ProgressUpdate

BBox = Tuple[float, float, float, float]

_RE_DIGITS = re.compile(r"\d+")
_RE_SPACE = re.compile(r"\s+")
_RE_LEADER = re.compile(r"\.{4,}|_{4,}|-{4,}")
_RE_METADATA_KV = re.compile(r"^(?:by|date(?:\s+updated)?|earlier\s+versions|version|copyright|author\(?s\)?|series/number)\b[\s:]", re.IGNORECASE)
_RE_TOC_LINE = re.compile(r"^(?P<title>.+?)\s*(?:\.{2,}|_{2,}|-{2,}|\s{3,})\s*(?P<pno>\d{1,4})\s*$")
_RE_TOC_TRAILING_NUM = re.compile(r"^(?P<pno>\d{1,4})$")
_RE_CAP_WORDS = re.compile(r"[A-Za-z0-9\u0600-\u06FF\u0900-\u0D7F\u4E00-\u9FFF]{3,}")
_RE_CAPTION = re.compile(r"^(?:Figure|Fig\.|Table|Chart|Diagram|Source|Note)\s*(?:\d+[:.\-\s]|[:.\-])", re.IGNORECASE)
_RE_NUM_MULTI = re.compile(r"^(\d+(?:\.\d+){1,3})\.?\s+([A-Za-z\u0600-\u06FF\u0900-\u0D7F\u4E00-\u9FFF].*)")
_RE_NUM_SINGLE = re.compile(r"^(\d+)\.\s+([A-Z\u0600-\u06FF\u0900-\u0D7F\u4E00-\u9FFF].*)")
_RE_NAMED_HEADING = re.compile(
    r"^(Chapter|Section|Part|Appendix|Unit|Lesson|Module|Abstract|Introduction|Conclusion|"
    r"References|Bibliography|Table of Contents|Contents)\b(?:\s+([A-Z0-9]+(?:\.[0-9]+)*))?",
    re.IGNORECASE,
)
_RE_ROMAN = re.compile(r"^([IVXLC]+)\.\s+\S")
_RE_ARABIC_HEADING = re.compile(r"^(?:باب|فصل|سبق|حصہ|موضوع|عنوان|فہرست)\b")
_RE_XREF = re.compile(r"\b(Section|Sec\.|Chapter|Ch\.|Appendix|Part)\s+([A-Z0-9]+(?:\.[0-9]+)*)\b")

_STOPWORDS = frozenset({
    "the", "and", "for", "with", "from", "that", "this", "into", "over", "under",
    "about", "part", "page", "section", "chapter", "table", "contents",
})
_TRAILING_CONT_WORDS = frozenset({
    "the", "a", "an", "of", "to", "in", "on", "at", "by", "for",
    "with", "from", "is", "are", "was", "were", "or", "and", "that", "which", "it", "when",
})
_BOLD_FONT_TOKENS = ("bold", "semibold", "demibold", "demi", "heavy", "black", "extrabold", "ultrabold")


@dataclass
class PageGeometryMeta:
    """Lightweight Pass-1 page geometry and style summary consumed by enhancer."""

    page_idx: int
    is_already_dark: bool
    crop: BBox
    rotate: int
    max_single_img_coverage: float
    has_styled_card_surface: bool
    existing_rule_bboxes: List[BBox]
    existing_obstacle_bboxes: List[BBox]
    existing_link_rects: List[BBox]


@dataclass
class TextLine:
    """Visual text line extracted in bounded memory via PDFium."""

    page_idx: int
    text: str
    raw_char_indices: Tuple[int, ...]
    bbox: BBox
    v_bbox: BBox
    v_baseline_y: float
    font_size: float
    is_bold: bool
    is_ocr: bool
    is_neutral: bool
    unicode_ok: bool
    is_rtl: bool
    is_complex_script: bool
    is_double_strike: bool = False
    is_running_hf: bool = False
    in_table_row: bool = False
    col_id: str = "0"
    col_width: float = 0.0
    xref_char_vboxes: Optional[Dict[int, BBox]] = None


@dataclass(frozen=True)
class HeadingInfo:
    """Classified heading target for visual hierarchy and/or bookmarks."""

    page_idx: int
    tier: int
    text: str
    unicode_ok: bool
    bbox: BBox
    v_bbox: BBox
    v_baseline_y: float
    font_size: float
    is_bold: bool
    needs_faux_bold: bool
    is_rtl: bool
    is_complex_script: bool
    is_ocr: bool
    draw_rule: Optional[Literal["underline", "left_bar", "right_bar"]] = None
    rule_bbox: Optional[BBox] = None


@dataclass(frozen=True)
class LinkTarget:
    """Candidate URI or GoTo link annotation plus optional subtle visual cue."""

    page_idx: int
    rect: BBox
    kind: Literal["uri", "goto"]
    uri: Optional[str] = None
    dest_page_idx: Optional[int] = None
    dest_top: Optional[float] = None
    dest_fit: bool = False
    tint_run: bool = False
    draw_underline: bool = False
    underline_bbox: Optional[BBox] = None


@dataclass
class PageEnhancePlan:
    """Per-page enhancement directives resolved before Pass-2 rewriting."""

    apply_visual: bool
    headings: List[HeadingInfo] = field(default_factory=list)
    links: List[LinkTarget] = field(default_factory=list)


@dataclass
class DocumentEnhancePlan:
    """Document-level enhancement plan with non-overwrite gates."""

    apply_visual_polish: bool
    apply_outlines: bool
    apply_links: bool
    flatness_reason: str
    pages: Dict[int, PageEnhancePlan] = field(default_factory=dict)
    outline_items: List[Tuple[int, int, str, Optional[float], bool]] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Visual Coordinate Rotation Helpers (/Rotate 0, 90, 180, 270 + CropBox)
# ---------------------------------------------------------------------------

def _visual_dims(crop: BBox, rot: int) -> Tuple[float, float]:
    w = max(1.0, crop[2] - crop[0])
    h = max(1.0, crop[3] - crop[1])
    return (h, w) if rot in (90, 270) else (w, h)


def _to_visual_pt(x: float, y: float, crop: BBox, rot: int) -> Tuple[float, float]:
    cx0, cy0, cx1, cy1 = crop
    if rot == 90:
        return (y - cy0, cx1 - x)
    if rot == 180:
        return (cx1 - x, cy1 - y)
    if rot == 270:
        return (cy1 - y, x - cx0)
    return (x - cx0, y - cy0)


def _to_visual_bbox(b: BBox, crop: BBox, rot: int) -> BBox:
    p0 = _to_visual_pt(b[0], b[1], crop, rot)
    p1 = _to_visual_pt(b[2], b[3], crop, rot)
    return (min(p0[0], p1[0]), min(p0[1], p1[1]), max(p0[0], p1[0]), max(p0[1], p1[1]))


def _from_visual_pt(vx: float, vy: float, crop: BBox, rot: int) -> Tuple[float, float]:
    cx0, cy0, cx1, cy1 = crop
    if rot == 90:
        return (cx1 - vy, cy0 + vx)
    if rot == 180:
        return (cx1 - vx, cy1 - vy)
    if rot == 270:
        return (cx0 + vy, cy1 - vx)
    return (cx0 + vx, cy0 + vy)


def _from_visual_bbox(vb: BBox, crop: BBox, rot: int) -> BBox:
    p0 = _from_visual_pt(vb[0], vb[1], crop, rot)
    p1 = _from_visual_pt(vb[2], vb[3], crop, rot)
    return (min(p0[0], p1[0]), min(p0[1], p1[1]), max(p0[0], p1[0]), max(p0[1], p1[1]))


def _rects_overlap(a: BBox, b: BBox, pad: float = 0.0) -> bool:
    return not (
        a[2] + pad <= b[0]
        or b[2] + pad <= a[0]
        or a[3] + pad <= b[1]
        or b[3] + pad <= a[1]
    )


def _overlap_area(a: BBox, b: BBox) -> float:
    x0 = max(a[0], b[0])
    y0 = max(a[1], b[1])
    x1 = min(a[2], b[2])
    y1 = min(a[3], b[3])
    if x1 <= x0 or y1 <= y0:
        return 0.0
    return (x1 - x0) * (y1 - y0)


def _bbox_iou(a: BBox, b: BBox) -> float:
    inter = _overlap_area(a, b)
    if inter <= 0.0:
        return 0.0
    aa = max(0.0, (a[2] - a[0]) * (a[3] - a[1]))
    ab = max(0.0, (b[2] - b[0]) * (b[3] - b[1]))
    denom = aa + ab - inter
    return inter / denom if denom > 1e-6 else 0.0


# ---------------------------------------------------------------------------
# Unicode, Script, Color, & Font Helpers
# ---------------------------------------------------------------------------

def _is_rtl_char(ch: str) -> bool:
    cp = ord(ch)
    return (
        (0x0590 <= cp <= 0x06FF)
        or (0x0750 <= cp <= 0x077F)
        or (0x08A0 <= cp <= 0x08FF)
        or (0xFB50 <= cp <= 0xFDFF)
        or (0xFE70 <= cp <= 0xFEFF)
    )


def _is_complex_script_char(ch: str) -> bool:
    cp = ord(ch)
    return (
        _is_rtl_char(ch)
        or (0x0700 <= cp <= 0x074F)
        or (0x0780 <= cp <= 0x07BF)
        or (0x0900 <= cp <= 0x0DFF)
        or (0x4E00 <= cp <= 0x9FFF)
        or (0x3400 <= cp <= 0x4DBF)
        or (0xAC00 <= cp <= 0xD7AF)
    )


def _script_family(ch: str) -> str:
    cp = ord(ch)
    if (0x0041 <= cp <= 0x024F) or (0x1E00 <= cp <= 0x1EFF):
        return "Latin"
    if (0x0600 <= cp <= 0x06FF) or (0x0750 <= cp <= 0x077F) or (0x08A0 <= cp <= 0x08FF) or (0xFB50 <= cp <= 0xFEFF):
        return "Arabic"
    if 0x0900 <= cp <= 0x0D7F:
        return "Indic"
    if (0x4E00 <= cp <= 0x9FFF) or (0x3400 <= cp <= 0x4DBF) or (0x3040 <= cp <= 0x30FF) or (0xAC00 <= cp <= 0xD7AF):
        return "CJK"
    if 0x0400 <= cp <= 0x04FF:
        return "Cyrillic"
    if 0x0370 <= cp <= 0x03FF:
        return "Greek"
    if 0x0590 <= cp <= 0x05FF:
        return "Hebrew"
    if (0x1400 <= cp <= 0x18AF) or (0x1680 <= cp <= 0x173F):
        return "Obscure"
    return "Other"


def _evaluate_unicode_ok(chars: Sequence[str], uerrs: Sequence[bool]) -> Tuple[str, bool]:
    """Build clean text (stripping leading bullet PUA) and detect corrupted ToUnicode text."""
    raw = "".join(chars)
    stripped = raw.strip()
    if not stripped:
        return "", False

    # Strip one isolated leading PUA bullet / symbol glyph + space
    start_trim = 0
    while start_trim < len(raw) and raw[start_trim].isspace():
        start_trim += 1
    if start_trim < len(raw) and 0xE000 <= ord(raw[start_trim]) <= 0xF8FF:
        start_trim += 1
        while start_trim < len(raw) and raw[start_trim].isspace():
            start_trim += 1

    clean_chars = chars[start_trim:]
    clean_uerrs = uerrs[start_trim:]
    clean_text = "".join(clean_chars).strip()
    if not clean_text:
        return "", False

    non_ws = [(c, err) for c, err in zip(clean_chars, clean_uerrs) if not c.isspace()]
    if not non_ws:
        return "", False

    bad_uerr = sum(1 for _, err in non_ws if err)
    if bad_uerr > 0:
        return clean_text, False

    for c, _ in non_ws:
        cp = ord(c)
        if c == "\ufffd":
            return clean_text, False
        if cp < 0x20 or (0x7F <= cp <= 0x9F):
            return clean_text, False
        if 0xE000 <= cp <= 0xF8FF:
            return clean_text, False

    # Reject mixed coherent/obscure scripts inside the same whitespace token (corrupted CID ToUnicode)
    for token in clean_text.split():
        fams = set()
        for ch in token:
            if ch.isalpha():
                fam = _script_family(ch)
                if fam in ("Arabic", "Indic", "CJK", "Cyrillic", "Greek", "Hebrew", "Obscure"):
                    fams.add(fam)
        if "Obscure" in fams and len(fams) > 1:
            return clean_text, False

    return clean_text, True


def _is_bold_font(font_name: str, font_flags: int, font_weight: int, rm: int) -> bool:
    if rm in (1, 2):
        return True
    if font_weight >= 600:
        return True
    if font_flags & (1 << 18):  # ForceBold PDF font flag
        return True
    low = font_name.lower()
    if any(tok in low for tok in _BOLD_FONT_TOKENS):
        return True
    # Common LaTeX / embedded short suffixes (e.g. CMBX12, CMMIB10, NimbusSanL-Bold)
    return bool(re.search(r"(?:^|[+\-_])(?:cm)?bx\d*$", low))


def _encode_safe_uri(raw_url: str) -> Optional[str]:
    u = raw_url.strip()
    if not u:
        return None
    if u.lower().startswith("www."):
        u = "https://" + u
    low = u.lower()
    if not (low.startswith("http://") or low.startswith("https://") or low.startswith("mailto:")):
        return None
    try:
        parts = urlsplit(u)
        path = quote(parts.path, safe="/:@!$&'()*+,;=-._~%")
        query = quote(parts.query, safe="=&/:?@!$'()*+,;-._~%")
        frag = quote(parts.fragment, safe="/:@!$&'()*+,;=-._~?")
        return urlunsplit((parts.scheme, parts.netloc, path, query, frag))
    except Exception:
        return None


def _normalize_for_match(s: str) -> str:
    nfkc = unicodedata.normalize("NFKC", s)
    return _RE_SPACE.sub(" ", nfkc).strip()


# ---------------------------------------------------------------------------
# PDFium Per-Page Line & Web-Link Extractor (Bounded Memory)
# ---------------------------------------------------------------------------

def _extract_page_data(
    f_page: Any,
    page_idx: int,
    meta: PageGeometryMeta,
    color_cache: Dict[Tuple[int, int, int], Tuple[bool, Optional[int]]],
    font_buf: Any,
) -> Tuple[List[TextLine], List[Tuple[str, BBox, bool]], int, int, int, List[int]]:
    """Extract visual lines, web links, and char color stats from one PDFium page."""
    lines: List[TextLine] = []
    web_links: List[Tuple[str, BBox, bool]] = []
    vis_chars = 0
    ocr_chars = 0
    neutral_vis_chars = 0
    hue_counts = [0] * 12

    tp = f_page.get_textpage()
    try:
        n_chars = tp.count_chars()
        if n_chars <= 0:
            return lines, web_links, 0, 0, 0, hue_counts

        l_d = ctypes.c_double()
        r_d = ctypes.c_double()
        b_d = ctypes.c_double()
        t_d = ctypes.c_double()
        ox_d = ctypes.c_double()
        oy_d = ctypes.c_double()
        rc = ctypes.c_uint()
        gc = ctypes.c_uint()
        bc = ctypes.c_uint()
        ac = ctypes.c_uint()
        flags_c = ctypes.c_int()
        bl = ctypes.c_float()
        bb = ctypes.c_float()
        br = ctypes.c_float()
        bt = ctypes.c_float()
        b_l_d, b_r_d, b_b_d, b_t_d = ctypes.byref(l_d), ctypes.byref(r_d), ctypes.byref(b_d), ctypes.byref(t_d)
        b_ox_d, b_oy_d = ctypes.byref(ox_d), ctypes.byref(oy_d)
        b_rc, b_gc, b_bc, b_ac = ctypes.byref(rc), ctypes.byref(gc), ctypes.byref(bc), ctypes.byref(ac)
        b_flags = ctypes.byref(flags_c)
        b_bl, b_bb, b_br, b_bt = ctypes.byref(bl), ctypes.byref(bb), ctypes.byref(br), ctypes.byref(bt)

        last_tobj_addr: Optional[int] = None
        cur_bold = False
        cur_rm = 0
        cur_obj_bounds: Optional[BBox] = None
        cur_mat_scale = 1.0
        cur_is_neutral_c = True
        cur_h_bin: Optional[int] = None
        cur_alpha_v = 255
        fmat = pdfium_c.FS_MATRIX()
        b_fmat = ctypes.byref(fmat)

        # Per-char compact tuples: (ci, ch, bbox, v_bbox, v_ox, v_oy, fs, rm, is_bold, is_neutral, uerr)
        samples: List[Tuple[int, str, BBox, BBox, float, float, float, int, bool, bool, bool]] = []
        char_obj_bounds: Dict[int, BBox] = {}

        for ci in range(n_chars):
            if pdfium_c.FPDFText_IsGenerated(tp, ci):
                uc = pdfium_c.FPDFText_GetUnicode(tp, ci)
                if uc in (10, 13):
                    continue
            uc = pdfium_c.FPDFText_GetUnicode(tp, ci)
            if uc == 0:
                continue
            ch = chr(uc)

            tobj = pdfium_c.FPDFText_GetTextObject(tp, ci)
            tobj_addr = ctypes.cast(tobj, ctypes.c_void_p).value if tobj else None
            if tobj_addr != last_tobj_addr:
                last_tobj_addr = tobj_addr
                if tobj:
                    cur_rm = int(pdfium_c.FPDFTextObj_GetTextRenderMode(tobj))
                    ln_f = pdfium_c.FPDFText_GetFontInfo(tp, ci, font_buf, 128, b_flags)
                    fname = font_buf.value.decode("utf-8", errors="ignore") if ln_f > 0 else ""
                    fw = int(pdfium_c.FPDFText_GetFontWeight(tp, ci))
                    cur_bold = _is_bold_font(fname, flags_c.value, fw, cur_rm)
                    if pdfium_c.FPDFText_GetMatrix(tp, ci, b_fmat):
                        sc = 0.5 * (math.hypot(fmat.a, fmat.b) + math.hypot(fmat.c, fmat.d))
                        cur_mat_scale = sc if sc > 1e-4 else 1.0
                    else:
                        cur_mat_scale = 1.0
                    if pdfium_c.FPDFPageObj_GetBounds(tobj, b_bl, b_bb, b_br, b_bt):
                        cur_obj_bounds = (float(bl.value), float(bb.value), float(br.value), float(bt.value))
                    else:
                        cur_obj_bounds = None
                    ok_col = pdfium_c.FPDFText_GetFillColor(tp, ci, b_rc, b_gc, b_bc, b_ac)
                    cur_alpha_v = int(ac.value) if ok_col else 255
                    rgb8 = (int(rc.value), int(gc.value), int(bc.value)) if ok_col else (0, 0, 0)
                    cached = color_cache.get(rgb8)
                    if cached is None:
                        if max(rgb8) - min(rgb8) <= 8:
                            cached = (True, None)
                        else:
                            _, c_ok, h_ok = rgb_to_oklch_scalar((rgb8[0] / 255.0, rgb8[1] / 255.0, rgb8[2] / 255.0))
                            if c_ok < 0.032:
                                cached = (True, None)
                            else:
                                h_bin = int(((h_ok + math.pi) / (2.0 * math.pi)) * 12.0) % 12
                                cached = (False, h_bin)
                        color_cache[rgb8] = cached
                    cur_is_neutral_c, cur_h_bin = cached
                else:
                    cur_rm = 0
                    cur_bold = False
                    cur_mat_scale = 1.0
                    cur_obj_bounds = None
                    cur_alpha_v = 255
                    cur_is_neutral_c, cur_h_bin = True, None

            fs = float(pdfium_c.FPDFText_GetFontSize(tp, ci)) * cur_mat_scale
            # Verified PDFium C order: FPDFText_GetCharBox(tp, ci, &left, &right, &bottom, &top)
            pdfium_c.FPDFText_GetCharBox(tp, ci, b_l_d, b_r_d, b_b_d, b_t_d)
            raw_box = (float(l_d.value), float(b_d.value), float(r_d.value), float(t_d.value))
            pdfium_c.FPDFText_GetCharOrigin(tp, ci, b_ox_d, b_oy_d)
            vox, voy = _to_visual_pt(float(ox_d.value), float(oy_d.value), meta.crop, meta.rotate)
            v_box = _to_visual_bbox(raw_box, meta.crop, meta.rotate)

            is_ocr_char = cur_rm == 3
            is_neutral_c = cur_is_neutral_c
            uerr = False

            if not ch.isspace():
                uerr = bool(pdfium_c.FPDFText_HasUnicodeMapError(tp, ci))
                if fs >= 5.0 and cur_alpha_v > 5:
                    if is_ocr_char:
                        ocr_chars += 1
                    else:
                        vis_chars += 1
                        if is_neutral_c:
                            neutral_vis_chars += 1
                        elif cur_h_bin is not None:
                            hue_counts[cur_h_bin] += 1

            if cur_obj_bounds is not None:
                char_obj_bounds[ci] = cur_obj_bounds

            samples.append((ci, ch, raw_box, v_box, vox, voy, fs, cur_rm, cur_bold, is_neutral_c, uerr))

        # Cluster chars into visual baseline bands (ignoring Mn/Me marks for baseline drift)
        bands: List[Dict[str, Any]] = []
        for samp in samples:
            ci, ch, raw_box, v_box, vox, voy, fs, rm, bold, neut, uerr = samp
            cat = unicodedata.category(ch)
            is_mark = cat in ("Mn", "Me")
            tol = (0.65 if _is_rtl_char(ch) else 0.48) * max(fs, 6.0)
            placed = False
            for band in reversed(bands[-12:]):
                b_y = band["y"]
                b_y0, b_y1 = band["vy0"], band["vy1"]
                ov_y = min(b_y1, v_box[3]) - max(b_y0, v_box[1])
                min_h = max(1.0, min(b_y1 - b_y0, v_box[3] - v_box[1]))
                if abs(voy - b_y) <= tol or (ov_y >= 0.28 * min_h):
                    band["items"].append(samp)
                    if not is_mark and fs >= 4.0:
                        cnt = band["n_base"]
                        band["y"] = (band["y"] * cnt + voy) / (cnt + 1)
                        band["n_base"] = cnt + 1
                        band["vy0"] = min(band["vy0"], v_box[1])
                        band["vy1"] = max(band["vy1"], v_box[3])
                    band["max_fs"] = max(band["max_fs"], fs)
                    placed = True
                    break
            if not placed:
                bands.append({
                    "y": voy,
                    "n_base": 1,
                    "vy0": v_box[1],
                    "vy1": v_box[3],
                    "max_fs": max(fs, 5.0),
                    "items": [samp],
                })

        # Split each baseline band horizontally on large column/cell gaps (> 2.2 * max_fs) or vertical table rules
        vert_rules = []
        for rb in meta.existing_rule_bboxes:
            vrb = _to_visual_bbox(rb, meta.crop, meta.rotate)
            if (vrb[2] - vrb[0]) <= 5.0 and (vrb[3] - vrb[1]) >= 10.0:
                vert_rules.append(vrb)

        raw_lines: List[TextLine] = []
        for band in bands:
            items = sorted(band["items"], key=lambda s: s[3][0])
            gap_thr = 2.2 * band["max_fs"]
            chunks: List[List[Any]] = []
            cur_chunk: List[Any] = []
            cur_vx1 = -1e9
            cur_vy0 = 1e9
            cur_vy1 = -1e9
            for samp in items:
                vx0, vy0, vx1, vy1 = samp[3]
                crossed_vrule = False
                if cur_chunk and vert_rules and (vx0 - cur_vx1) > 1.5:
                    y_lo = min(cur_vy0, vy0)
                    y_hi = max(cur_vy1, vy1)
                    for vrb in vert_rules:
                        vcx = 0.5 * (vrb[0] + vrb[2])
                        if (cur_vx1 - 1.0) <= vcx <= (vx0 + 1.0) and vrb[3] >= y_lo and vrb[1] <= y_hi:
                            crossed_vrule = True
                            break
                if cur_chunk and ((vx0 - cur_vx1) > gap_thr or crossed_vrule):
                    chunks.append(cur_chunk)
                    cur_chunk = [samp]
                    cur_vx1 = vx1
                    cur_vy0, cur_vy1 = vy0, vy1
                else:
                    cur_chunk.append(samp)
                    cur_vx1 = max(cur_vx1, vx1)
                    cur_vy0 = min(cur_vy0, vy0)
                    cur_vy1 = max(cur_vy1, vy1)
            if cur_chunk:
                chunks.append(cur_chunk)

            for chunk in chunks:
                # Reconstruct text in PDFium reading order within each horizontally-isolated chunk
                non_ws = [s for s in chunk if not s[1].isspace()]
                if not non_ws:
                    continue
                rtl_cnt = sum(1 for s in non_ws if _is_rtl_char(s[1]))
                is_rtl_line = rtl_cnt > 0.4 * len(non_ws)
                ordered = sorted(chunk, key=lambda s: s[0])

                txt_chars: List[str] = []
                txt_indices: List[int] = []
                txt_uerrs: List[bool] = []
                prev_vbox: Optional[BBox] = None
                for s in ordered:
                    ci, ch, _, v_box, _, _, fs, _, _, _, uerr = s
                    if prev_vbox is not None and not ch.isspace() and txt_chars and not txt_chars[-1].isspace():
                        h_gap = max(0.0, v_box[0] - prev_vbox[2], prev_vbox[0] - v_box[2])
                        if h_gap > 0.40 * max(fs, 5.0):
                            txt_chars.append(" ")
                            txt_indices.append(-1)
                            txt_uerrs.append(False)
                    txt_chars.append(ch)
                    txt_indices.append(ci)
                    txt_uerrs.append(uerr)
                    if not ch.isspace():
                        prev_vbox = v_box

                clean_text, unicode_ok = _evaluate_unicode_ok(txt_chars, txt_uerrs)
                if not clean_text:
                    continue

                # Align raw_char_indices with clean_text start/end strip
                joined = "".join(txt_chars)
                lstrip_n = len(joined) - len(joined.lstrip())
                start_trim = lstrip_n
                if start_trim < len(txt_chars) and 0xE000 <= ord(txt_chars[start_trim]) <= 0xF8FF:
                    start_trim += 1
                    while start_trim < len(txt_chars) and txt_chars[start_trim].isspace():
                        start_trim += 1
                end_trim = len(joined.rstrip())
                aligned_indices = tuple(txt_indices[start_trim:end_trim])

                fs_vals = sorted(s[6] for s in non_ws if s[6] >= 4.0)
                line_fs = fs_vals[len(fs_vals) // 2] if fs_vals else max(s[6] for s in non_ws)
                bold_cnt = sum(1 for s in non_ws if s[8])
                ocr_cnt = sum(1 for s in non_ws if s[7] == 3)
                neut_cnt = sum(1 for s in non_ws if s[9])
                complex_cnt = sum(1 for s in non_ws if _is_complex_script_char(s[1]))

                ux0 = min(s[2][0] for s in non_ws)
                uy0 = min(s[2][1] for s in non_ws)
                ux1 = max(s[2][2] for s in non_ws)
                uy1 = max(s[2][3] for s in non_ws)
                vx0 = min(s[3][0] for s in non_ws)
                vy0 = min(s[3][1] for s in non_ws)
                vx1 = max(s[3][2] for s in non_ws)
                vy1 = max(s[3][3] for s in non_ws)

                xref_boxes: Optional[Dict[int, BBox]] = (
                    {s[0]: s[2] for s in chunk if s[0] >= 0} if _RE_XREF.search(clean_text) else None
                )

                raw_lines.append(
                    TextLine(
                        page_idx=page_idx,
                        text=clean_text,
                        raw_char_indices=aligned_indices,
                        bbox=(ux0, uy0, ux1, uy1),
                        v_bbox=(vx0, vy0, vx1, vy1),
                        v_baseline_y=float(band["y"]),
                        font_size=float(line_fs),
                        is_bold=(bold_cnt >= 0.55 * len(non_ws)),
                        is_ocr=(ocr_cnt > 0.5 * len(non_ws)),
                        is_neutral=(neut_cnt >= 0.70 * len(non_ws)),
                        unicode_ok=unicode_ok,
                        is_rtl=is_rtl_line,
                        is_complex_script=(complex_cnt > 0),
                        xref_char_vboxes=xref_boxes,
                    )
                )

        # Deduplicate double-strike pseudo-bold lines
        raw_lines.sort(key=lambda ln: (-ln.v_baseline_y, ln.v_bbox[0]))
        kept = [True] * len(raw_lines)
        for i in range(len(raw_lines)):
            if not kept[i]:
                continue
            a = raw_lines[i]
            na = _normalize_for_match(a.text)
            acx = 0.5 * (a.v_bbox[0] + a.v_bbox[2])
            acy = 0.5 * (a.v_bbox[1] + a.v_bbox[3])
            for j in range(i + 1, len(raw_lines)):
                if not kept[j]:
                    continue
                b = raw_lines[j]
                if abs(a.v_baseline_y - b.v_baseline_y) > 3.5:
                    break
                bcx = 0.5 * (b.v_bbox[0] + b.v_bbox[2])
                bcy = 0.5 * (b.v_bbox[1] + b.v_bbox[3])
                if abs(acx - bcx) <= 2.5 and abs(acy - bcy) <= 2.5 and _bbox_iou(a.v_bbox, b.v_bbox) >= 0.60:
                    if na == _normalize_for_match(b.text):
                        a.is_bold = True
                        a.is_double_strike = True
                        kept[j] = False
        lines = [ln for idx, ln in enumerate(raw_lines) if kept[idx]]

        # Extract candidate web links via PDFium
        wl = pdfium_c.FPDFLink_LoadWebLinks(tp)
        if wl:
            try:
                cnt = int(pdfium_c.FPDFLink_CountWebLinks(wl))
                url_buf = (ctypes.c_ushort * 2048)()
                ll, lt, lr, lb = ctypes.c_double(), ctypes.c_double(), ctypes.c_double(), ctypes.c_double()
                cs_i, cc_i = ctypes.c_int(), ctypes.c_int()
                for li in range(cnt):
                    ulen = int(pdfium_c.FPDFLink_GetURL(wl, li, url_buf, 2048))
                    if ulen <= 1:
                        continue
                    raw_u = bytes(url_buf)[: ulen * 2].decode("utf-16-le", errors="ignore").rstrip("\x00")
                    safe_u = _encode_safe_uri(raw_u)
                    if not safe_u:
                        continue
                    rcnt = int(pdfium_c.FPDFLink_CountRects(wl, li))
                    raw_rects: List[BBox] = []
                    for ri in range(rcnt):
                        # Verified PDFium C order: FPDFLink_GetRect(wl, li, ri, &left, &top, &right, &bottom)
                        if pdfium_c.FPDFLink_GetRect(wl, li, ri, ctypes.byref(ll), ctypes.byref(lt), ctypes.byref(lr), ctypes.byref(lb)):
                            rect = (float(ll.value), float(lb.value), float(lr.value), float(lt.value))
                            if (rect[2] - rect[0]) > 0.5 and (rect[3] - rect[1]) > 0.5:
                                raw_rects.append(rect)
                    if not raw_rects:
                        continue

                    # Merge per-character rects on the same visual line by vertical overlap / baseline proximity
                    vis_rects = [(r, _to_visual_bbox(r, meta.crop, meta.rotate)) for r in raw_rects]
                    line_clusters: List[List[BBox]] = []
                    for _, vr in vis_rects:
                        vcy = 0.5 * (vr[1] + vr[3])
                        vh = max(2.0, vr[3] - vr[1])
                        placed = False
                        for cl in line_clusters:
                            c_y0 = min(b[1] for b in cl)
                            c_y1 = max(b[3] for b in cl)
                            c_cy = 0.5 * (c_y0 + c_y1)
                            c_h = max(2.0, c_y1 - c_y0)
                            ov = min(c_y1, vr[3]) - max(c_y0, vr[1])
                            if ov >= -1.0 or abs(vcy - c_cy) <= max(6.0, 0.7 * max(vh, c_h)):
                                cl.append(vr)
                                placed = True
                                break
                        if not placed:
                            line_clusters.append([vr])

                    merged_vis: List[BBox] = []
                    for cl in line_clusters:
                        cl.sort(key=lambda b: b[0])
                        cur_b = cl[0]
                        for vr in cl[1:]:
                            vh = max(2.0, cur_b[3] - cur_b[1], vr[3] - vr[1])
                            if (vr[0] - cur_b[2]) <= max(10.0, 0.9 * vh):
                                cur_b = (min(cur_b[0], vr[0]), min(cur_b[1], vr[1]), max(cur_b[2], vr[2]), max(cur_b[3], vr[3]))
                            else:
                                merged_vis.append(cur_b)
                                cur_b = vr
                        merged_vis.append(cur_b)
                    merged_rects = [_from_visual_bbox(vr, meta.crop, meta.rotate) for vr in merged_vis]

                    is_standalone = False
                    if len(merged_rects) == 1 and pdfium_c.FPDFLink_GetTextRange(wl, li, ctypes.byref(cs_i), ctypes.byref(cc_i)):
                        c_start = int(cs_i.value)
                        c_end = c_start + int(cc_i.value) - 1
                        b0 = char_obj_bounds.get(c_start)
                        b1 = char_obj_bounds.get(c_end)
                        if b0 is not None and b1 is not None and b0 == b1:
                            vb_obj = _to_visual_bbox(b0, meta.crop, meta.rotate)
                            obj_w = vb_obj[2] - vb_obj[0]
                            rect_w = merged_vis[0][2] - merged_vis[0][0]
                            if abs(obj_w - rect_w) <= 8.0:
                                is_standalone = True

                    for mrect in merged_rects:
                        web_links.append((safe_u, mrect, is_standalone))
            finally:
                pdfium_c.FPDFLink_CloseWebLinks(wl)
    finally:
        tp.close()

    return lines, web_links, vis_chars, ocr_chars, neutral_vis_chars, hue_counts


# ---------------------------------------------------------------------------
# Running Header/Footer, Column Layout, Table Guard, & Heading Classification
# ---------------------------------------------------------------------------

def _mark_running_headers_footers(
    pages_lines: Dict[int, List[TextLine]], metas: Sequence[PageGeometryMeta]
) -> None:
    non_dark_count = sum(1 for m in metas if not m.is_already_dark)
    if non_dark_count < 3:
        return

    buckets: Dict[Tuple[str, int], List[Tuple[int, TextLine]]] = {}
    for p_idx, lines in pages_lines.items():
        meta = metas[p_idx]
        _, vis_h = _visual_dims(meta.crop, meta.rotate)
        top_thr = 0.89 * vis_h
        bot_thr = 0.11 * vis_h
        for ln in lines:
            if ln.v_baseline_y >= top_thr or ln.v_bbox[1] <= bot_thr:
                norm = _RE_DIGITS.sub("#", _normalize_for_match(ln.text)).lower()
                if not norm:
                    continue
                y_bin = int(round(ln.v_baseline_y / 12.0))
                buckets.setdefault((norm, y_bin), []).append((p_idx, ln))

    min_any = max(3, int(math.ceil(0.35 * non_dark_count)))
    min_parity = max(3, int(math.ceil(0.25 * non_dark_count)))
    for (_, _), entries in buckets.items():
        distinct_pages = {p for p, _ in entries}
        n_pages = len(distinct_pages)
        even_pages = sum(1 for p in distinct_pages if p % 2 == 0)
        odd_pages = n_pages - even_pages
        is_parity_hf = (n_pages >= min_parity) and (even_pages == n_pages or odd_pages == n_pages)
        if n_pages >= min_any or is_parity_hf:
            for _, ln in entries:
                ln.is_running_hf = True


def _detect_columns_and_tables(
    lines: List[TextLine], meta: PageGeometryMeta
) -> Tuple[List[Tuple[float, float]], float]:
    """Detect X columns via interior gutter projection and tag multi-cell table rows."""
    vis_w, _ = _visual_dims(meta.crop, meta.rotate)
    body_cands = [ln for ln in lines if not ln.is_running_hf and ln.font_size >= 5.0]
    if len(body_cands) < 4:
        for ln in lines:
            ln.col_id = "0"
            ln.col_width = vis_w
        return [(0.0, vis_w)], vis_w

    w_bins = max(10, int(math.ceil(vis_w)))
    cov = [0] * w_bins
    for ln in body_cands:
        if (ln.v_bbox[2] - ln.v_bbox[0]) > 0.65 * vis_w:
            continue
        x0 = max(0, int(math.floor(ln.v_bbox[0])))
        x1 = min(w_bins, int(math.ceil(ln.v_bbox[2])))
        for x in range(x0, x1):
            cov[x] += 1

    # Detect interior gutter spanning >= 14pt inside central 20%..80% of page width
    cols: List[Tuple[float, float]] = [(0.0, vis_w)]
    body_count = sum(1 for ln in body_cands if (ln.v_bbox[2] - ln.v_bbox[0]) <= 0.65 * vis_w)
    if body_count >= 6:
        gx0 = int(0.20 * w_bins)
        gx1 = int(0.80 * w_bins)
        max_gutter_occ = max(1, int(0.15 * body_count))
        best_run: Optional[Tuple[int, int]] = None
        run_start: Optional[int] = None
        for x in range(gx0, gx1):
            if cov[x] <= max_gutter_occ:
                if run_start is None:
                    run_start = x
            else:
                if run_start is not None and (x - run_start) >= 14:
                    if best_run is None or (x - run_start) > (best_run[1] - best_run[0]):
                        best_run = (run_start, x)
                run_start = None
        if run_start is not None and (gx1 - run_start) >= 14:
            if best_run is None or (gx1 - run_start) > (best_run[1] - best_run[0]):
                best_run = (run_start, gx1)
        if best_run is not None:
            mid = 0.5 * (best_run[0] + best_run[1])
            left_multi = sum(
                1 for ln in body_cands
                if (ln.v_bbox[2] - ln.v_bbox[0]) <= 0.65 * vis_w
                and 0.5 * (ln.v_bbox[0] + ln.v_bbox[2]) <= mid
                and len(ln.text.strip()) >= 12
            )
            right_multi = sum(
                1 for ln in body_cands
                if (ln.v_bbox[2] - ln.v_bbox[0]) <= 0.65 * vis_w
                and 0.5 * (ln.v_bbox[0] + ln.v_bbox[2]) > mid
                and len(ln.text.strip()) >= 12
            )
            if left_multi >= 3 and right_multi >= 3:
                cols = [(0.0, mid), (mid, vis_w)]

    is_multi_col = len(cols) > 1
    mid_x = cols[0][1] if is_multi_col else 0.5 * vis_w
    for ln in lines:
        lw = ln.v_bbox[2] - ln.v_bbox[0]
        if is_multi_col and (lw >= 0.65 * vis_w or (ln.v_bbox[0] < mid_x - 6.0 and ln.v_bbox[2] > mid_x + 6.0)):
            ln.col_id = "span"
            ln.col_width = vis_w
        elif is_multi_col:
            cx = 0.5 * (ln.v_bbox[0] + ln.v_bbox[2])
            c_idx = 0 if cx <= cols[0][1] else 1
            ln.col_id = str(c_idx)
            ln.col_width = cols[c_idx][1] - cols[c_idx][0]
        else:
            ln.col_id = "0"
            ln.col_width = vis_w

    # Tag table rows by baseline clustering (excluding running H/F)
    vis_rules = [_to_visual_bbox(rb, meta.crop, meta.rotate) for rb in meta.existing_rule_bboxes]
    horiz_rules = [rb for rb in vis_rules if (rb[2] - rb[0]) >= 40.0 and (rb[3] - rb[1]) <= 6.0]
    non_hf = sorted([ln for ln in lines if not ln.is_running_hf], key=lambda l: -l.v_baseline_y)
    row_groups: List[List[TextLine]] = []
    for ln in non_hf:
        if row_groups and abs(ln.v_baseline_y - row_groups[-1][0].v_baseline_y) <= 4.0:
            row_groups[-1].append(ln)
        else:
            row_groups.append([ln])

    for grp in row_groups:
        if len(grp) >= 3:
            for ln in grp:
                ln.in_table_row = True
        elif len(grp) == 2 and not is_multi_col:
            a, b = grp
            short_or_num = any(
                ((x.v_bbox[2] - x.v_bbox[0]) < 0.25 * vis_w and (not any(c.isalpha() for c in x.text) or len(x.text) <= 24))
                for x in grp
            )
            near_rule = any(
                _rects_overlap((min(a.v_bbox[0], b.v_bbox[0]), min(a.v_bbox[1], b.v_bbox[1]) - 6, max(a.v_bbox[2], b.v_bbox[2]), max(a.v_bbox[3], b.v_bbox[3]) + 6), rb)
                for rb in vis_rules
            )
            if short_or_num or near_rule:
                a.in_table_row = True
                b.in_table_row = True

    # Also tag lines tightly enclosed between horizontal table borders on grid-heavy pages
    if len(horiz_rules) >= 4:
        for ln in non_hf:
            if ln.in_table_row:
                continue
            lx0, ly0, lx1, ly1 = ln.v_bbox
            lcx = 0.5 * (lx0 + lx1)
            lby = ln.v_baseline_y
            has_top = any(
                rb[0] <= lcx <= rb[2] and rb[1] > lby and -4.0 <= (rb[1] - ly1) <= 18.0
                for rb in horiz_rules
            )
            has_bot = any(
                rb[0] <= lcx <= rb[2] and rb[3] < lby and -4.0 <= (ly0 - rb[3]) <= 18.0
                for rb in horiz_rules
            )
            if has_top and has_bot:
                ln.in_table_row = True

    return cols, vis_w


def _can_merge_line(
    cur: TextLine,
    nxt: TextLine,
    horiz_rules: Sequence[BBox],
    max_len: int = 160,
    allow_right_align: bool = True,
) -> bool:
    if nxt.is_running_hf or nxt.in_table_row or nxt.is_ocr != cur.is_ocr:
        return False
    if abs(round(cur.font_size, 1) - round(nxt.font_size, 1)) > 0.35 or cur.is_bold != nxt.is_bold:
        return False
    edge_gap = cur.v_bbox[1] - nxt.v_bbox[3]
    if edge_gap < -4.0 or edge_gap > 0.65 * cur.font_size:
        return False
    acx = 0.5 * (cur.v_bbox[0] + cur.v_bbox[2])
    bcx = 0.5 * (nxt.v_bbox[0] + nxt.v_bbox[2])
    x_aligned = (
        abs(cur.v_bbox[0] - nxt.v_bbox[0]) <= 14.0
        or abs(acx - bcx) <= 16.0
        or (allow_right_align and abs(cur.v_bbox[2] - nxt.v_bbox[2]) <= 14.0)
    )
    if not x_aligned or (len(cur.text) + 1 + len(nxt.text)) > max_len:
        return False
    if horiz_rules:
        ux0 = min(cur.v_bbox[0], nxt.v_bbox[0])
        ux1 = max(cur.v_bbox[2], nxt.v_bbox[2])
        if any(
            min(ux1, rb[2]) - max(ux0, rb[0]) >= 4.0
            and nxt.v_baseline_y <= 0.5 * (rb[1] + rb[3]) <= cur.v_baseline_y
            for rb in horiz_rules
        ):
            return False
    if cur.text.rstrip().endswith((".", ",", ";", "۔", "。", "!", "?")):
        return False
    return True


def _join_wrapped_lines(cur: TextLine, nxt: TextLine) -> TextLine:
    return TextLine(
        page_idx=cur.page_idx,
        text=f"{cur.text} {nxt.text}",
        raw_char_indices=cur.raw_char_indices + (-1,) + nxt.raw_char_indices,
        bbox=(
            min(cur.bbox[0], nxt.bbox[0]),
            min(cur.bbox[1], nxt.bbox[1]),
            max(cur.bbox[2], nxt.bbox[2]),
            max(cur.bbox[3], nxt.bbox[3]),
        ),
        v_bbox=(
            min(cur.v_bbox[0], nxt.v_bbox[0]),
            min(cur.v_bbox[1], nxt.v_bbox[1]),
            max(cur.v_bbox[2], nxt.v_bbox[2]),
            max(cur.v_bbox[3], nxt.v_bbox[3]),
        ),
        v_baseline_y=cur.v_baseline_y,
        font_size=cur.font_size,
        is_bold=cur.is_bold,
        is_ocr=cur.is_ocr,
        is_neutral=cur.is_neutral and nxt.is_neutral,
        unicode_ok=cur.unicode_ok and nxt.unicode_ok,
        is_rtl=cur.is_rtl or nxt.is_rtl,
        is_complex_script=cur.is_complex_script or nxt.is_complex_script,
        is_double_strike=cur.is_double_strike or nxt.is_double_strike,
        col_id=cur.col_id,
        col_width=cur.col_width,
    )


def _merge_wrapped_headings(lines: List[TextLine], horiz_rules: Sequence[BBox] = ()) -> List[TextLine]:
    """Merge multi-line wrapped heading/title blocks prior to candidate filtering."""
    by_col: Dict[str, List[TextLine]] = {}
    for ln in lines:
        by_col.setdefault(ln.col_id, []).append(ln)

    col_keys = sorted(by_col.keys(), key=lambda k: (0 if k == "span" else 1, int(k) if k.isdigit() else 99))
    consumed: set[int] = set()
    non_hf_all = [ln for ln in lines if not ln.is_running_hf]
    merged_all: List[TextLine] = []

    for col_key in col_keys:
        col_lines = sorted((ln for ln in by_col[col_key] if id(ln) not in consumed), key=lambda l: (-l.v_baseline_y, l.v_bbox[0]))
        i = 0
        while i < len(col_lines):
            cur = col_lines[i]
            if id(cur) in consumed:
                i += 1
                continue
            if cur.is_running_hf or cur.in_table_row or (not cur.unicode_ok and len(cur.text) < 2):
                merged_all.append(cur)
                i += 1
                continue
            j = i + 1
            while j < len(col_lines):
                nxt = col_lines[j]
                if id(nxt) in consumed or not _can_merge_line(cur, nxt, horiz_rules, max_len=160, allow_right_align=True):
                    break
                consumed.add(id(nxt))
                cur = _join_wrapped_lines(cur, nxt)
                j += 1

            # For spanning titles whose trailing short line landed in col 0/1 (left- or center-aligned, isolated vertically)
            if col_key == "span":
                while True:
                    cand_match: Optional[TextLine] = None
                    cands_below = sorted(
                        (
                            c for k2, lns2 in by_col.items() if k2 != "span"
                            for c in lns2 if id(c) not in consumed and not c.is_running_hf and not c.in_table_row
                        ),
                        key=lambda l: (-l.v_baseline_y, l.v_bbox[0]),
                    )
                    for cand in cands_below:
                        if cand.v_baseline_y > cur.v_baseline_y:
                            continue
                        gap = cur.v_bbox[1] - cand.v_bbox[3]
                        if gap > 0.65 * cur.font_size:
                            break
                        if _can_merge_line(cur, cand, horiz_rules, max_len=160, allow_right_align=False):
                            if not _match_heading_prefix(_normalize_for_match(cand.text))[0]:
                                overlaps_other = any(
                                    other is not cur and other is not cand and id(other) not in consumed
                                    and min(cand.v_bbox[3], other.v_bbox[3]) > max(cand.v_bbox[1], other.v_bbox[1]) + 1.0
                                    for other in non_hf_all
                                )
                                if not overlaps_other:
                                    cand_match = cand
                                    break
                    if cand_match is None:
                        break
                    consumed.add(id(cand_match))
                    cur = _join_wrapped_lines(cur, cand_match)

            merged_all.append(cur)
            i = j
    return merged_all


def _classify_heading_prefix(norm_text: str) -> Tuple[bool, bool, Optional[int], Optional[Tuple[str, str]]]:
    """Return (has_prefix, is_single_num, min_tier, optional_unique_xref_key)."""
    m_multi = _RE_NUM_MULTI.match(norm_text)
    if m_multi:
        num = m_multi.group(1)
        depth = num.count(".") + 1
        return True, False, min(3, depth), ("numbered", num)

    m_single = _RE_NUM_SINGLE.match(norm_text)
    if m_single:
        return True, True, 1, None

    m_named = _RE_NAMED_HEADING.match(norm_text)
    if m_named:
        kw = m_named.group(1).lower()
        ident = m_named.group(2)
        if ident:
            fam = "section" if kw.startswith("sec") else kw
            return True, False, 1 if fam in ("chapter", "part", "appendix") else 2, (fam, ident.upper())
        return True, False, 1, None

    if _RE_ROMAN.match(norm_text) or _RE_ARABIC_HEADING.match(norm_text):
        return True, False, 1, None

    return False, False, None, None


def _match_heading_prefix(norm_text: str) -> Tuple[bool, Optional[int], Optional[Tuple[str, str]]]:
    """Return (has_prefix, min_tier, optional_unique_xref_key)."""
    hp, _, mt, xk = _classify_heading_prefix(norm_text)
    return hp, mt, xk


def _is_plausible_ocr_heading(norm: str, has_prefix: bool) -> bool:
    """Reject noisy OCR digit/punctuation/fragment artifacts from bookmarks & headings."""
    non_ws = [c for c in norm if not c.isspace()]
    if not non_ws:
        return False
    digits = sum(1 for c in non_ws if c.isdigit())
    puncts = sum(1 for c in non_ws if unicodedata.category(c).startswith("P"))
    if (not has_prefix) and (digits / len(non_ws)) > 0.20:
        return False
    if (not has_prefix) and (puncts / len(non_ws)) > 0.30:
        return False
    if any(ch in ("_", "<", ">", '"') for ch in non_ws):
        return False
    for ca, cb in zip(norm, norm[1:]):
        if ca.isdigit() and cb.isalpha() and _script_family(cb) in ("Arabic", "Indic"):
            return False
        if cb.isdigit() and ca.isalpha() and _script_family(ca) in ("Arabic", "Indic"):
            return False

    word_tokens: List[int] = []
    for raw_tok in norm.split():
        cleaned = raw_tok.strip(".,:;!?()[]{}\"'`-_/\\|<>،۔؛«»")
        if not cleaned or not any(c.isalnum() for c in cleaned):
            continue
        letter_len = sum(1 for c in cleaned if c.isalpha() or unicodedata.category(c) in ("Mn", "Mc"))
        word_tokens.append(letter_len)
    if len(word_tokens) >= 3:
        single_letter = sum(1 for wl in word_tokens if wl <= 1)
        if (single_letter / len(word_tokens)) > 0.45:
            return False
    return True


def _compute_doc_script_profile(pages_lines: Dict[int, List[TextLine]]) -> Tuple[str, float, bool]:
    """Compute (dominant_alpha_script, latin_share, doc_is_rtl) across body/page lines."""
    fam_counts: Dict[str, int] = {}
    rtl_cnt = 0
    total_alpha = 0

    def _accumulate(use_ocr: bool) -> None:
        nonlocal rtl_cnt, total_alpha
        for lns in pages_lines.values():
            for ln in lns:
                if ln.is_running_hf or (not use_ocr and ln.is_ocr):
                    continue
                for ch in ln.text:
                    if not ch.isalpha():
                        continue
                    fam = _script_family(ch)
                    fam_counts[fam] = fam_counts.get(fam, 0) + 1
                    total_alpha += 1
                    if _is_rtl_char(ch):
                        rtl_cnt += 1

    _accumulate(use_ocr=False)
    if total_alpha < 40:
        fam_counts.clear()
        rtl_cnt = 0
        total_alpha = 0
        _accumulate(use_ocr=True)

    if total_alpha == 0:
        return "Latin", 1.0, False
    major = max(fam_counts.items(), key=lambda kv: kv[1])[0]
    latin_share = fam_counts.get("Latin", 0) / total_alpha
    doc_is_rtl = (rtl_cnt / total_alpha) > 0.40
    return major, latin_share, doc_is_rtl


def _compute_doc_metrics(
    pages_lines: Dict[int, List[TextLine]], total_vis_chars: int
) -> Tuple[float, float]:
    """Compute character-weighted body font size and median leading."""
    use_ocr = total_vis_chars == 0
    weighted: List[Tuple[float, int]] = []
    leadings: List[float] = []

    for lines in pages_lines.values():
        by_col: Dict[str, List[TextLine]] = {}
        for ln in lines:
            if ln.is_running_hf or ln.in_table_row or ln.font_size < 5.0:
                continue
            if (not use_ocr) and ln.is_ocr:
                continue
            weighted.append((ln.font_size, max(1, len(ln.text))))
            by_col.setdefault(ln.col_id, []).append(ln)
        for col_lines in by_col.values():
            col_lines.sort(key=lambda l: -l.v_baseline_y)
            for idx in range(1, len(col_lines)):
                prev = col_lines[idx - 1]
                cur = col_lines[idx]
                dy = prev.v_baseline_y - cur.v_baseline_y
                if prev.font_size > 0:
                    ratio = dy / prev.font_size
                    if 0.90 <= ratio <= 2.00:
                        leadings.append(ratio)

    body_fs = 11.0
    if weighted:
        weighted.sort(key=lambda x: x[0])
        total_w = sum(w for _, w in weighted)
        acc = 0
        for fs, w in weighted:
            acc += w
            if acc >= 0.5 * total_w:
                body_fs = fs
                break

    median_leading = 1.20
    if leadings:
        leadings.sort()
        median_leading = leadings[len(leadings) // 2]

    return body_fs, median_leading


# ---------------------------------------------------------------------------
# Public Enhancement Analyzer, Link Injector, & Outline Writer
# ---------------------------------------------------------------------------

def analyze_document_enhancement(
    pdf: pikepdf.Pdf,
    pdfium_doc: Optional[pdfium.PdfDocument],
    metas: Sequence[PageGeometryMeta],
    enhance_mode: str = "auto",
    progress_callback: Optional[Callable[[ProgressUpdate], None]] = None,
) -> DocumentEnhancePlan:
    """Analyze document structure via PDFium and compute non-overwriting enhancement plan."""
    if enhance_mode == "off" or pdfium_doc is None:
        return DocumentEnhancePlan(False, False, False, "disabled")

    total_pages = len(metas)
    if all(m.is_already_dark for m in metas):
        return DocumentEnhancePlan(False, False, False, "already_dark")

    outlines_obj = pdf.Root.get("/Outlines")
    has_existing_outlines = isinstance(outlines_obj, pikepdf.Dictionary) and ("/First" in outlines_obj)

    pages_lines: Dict[int, List[TextLine]] = {}
    pages_web_links: Dict[int, List[Tuple[str, BBox, bool]]] = {}
    color_cache: Dict[Tuple[int, int, int], Tuple[bool, Optional[int]]] = {}
    font_buf = ctypes.create_string_buffer(128)

    total_vis_chars = 0
    total_ocr_chars = 0
    total_neutral_vis = 0
    doc_hue_counts = [0] * 12
    page_char_stats: Dict[int, Tuple[int, int]] = {}

    for p_idx, meta in enumerate(metas):
        if not meta.is_already_dark:
            try:
                f_page = pdfium_doc[p_idx]
                try:
                    lines, wlinks, vc, oc, nvc, hbins = _extract_page_data(
                        f_page, p_idx, meta, color_cache, font_buf
                    )
                    pages_lines[p_idx] = lines
                    pages_web_links[p_idx] = wlinks
                    page_char_stats[p_idx] = (vc, oc)
                    total_vis_chars += vc
                    total_ocr_chars += oc
                    total_neutral_vis += nvc
                    for b_i in range(12):
                        doc_hue_counts[b_i] += hbins[b_i]
                finally:
                    f_page.close()
            except Exception:
                pages_lines[p_idx] = []
                pages_web_links[p_idx] = []
                page_char_stats[p_idx] = (0, 0)
        if progress_callback is not None:
            progress_callback(ProgressUpdate("Analyzing layout", p_idx + 1, total_pages))

    _mark_running_headers_footers(pages_lines, metas)
    for p_idx, lines in list(pages_lines.items()):
        _detect_columns_and_tables(lines, metas[p_idx])
        vis_rules = [_to_visual_bbox(rb, metas[p_idx].crop, metas[p_idx].rotate) for rb in metas[p_idx].existing_rule_bboxes]
        h_rules = [rb for rb in vis_rules if (rb[2] - rb[0]) >= 40.0 and (rb[3] - rb[1]) <= 6.0]
        pages_lines[p_idx] = _merge_wrapped_headings(lines, h_rules)

    # Identify TOC pages and TOC entry lines early so TOC entries never become headings or duplicate bookmarks
    toc_entry_line_ids: set[int] = set()
    toc_rows_all: List[Tuple[int, str, int, BBox]] = []
    for p_idx in range(min(15, total_pages)):
        if metas[p_idx].is_already_dark:
            continue
        lines = pages_lines.get(p_idx, [])
        has_toc_head = any(
            ln.unicode_ok
            and _normalize_for_match(ln.text).lower() in ("contents", "table of contents", "فہرست")
            for ln in lines
        )
        sorted_lns = sorted(
            [l for l in lines if not l.is_running_hf and l.unicode_ok],
            key=lambda l: (-l.v_baseline_y, l.v_bbox[0]),
        )
        row_bands: List[List[TextLine]] = []
        for ln in sorted_lns:
            if row_bands and abs(ln.v_baseline_y - row_bands[-1][0].v_baseline_y) <= 4.0:
                row_bands[-1].append(ln)
            else:
                row_bands.append([ln])

        page_toc_rows: List[Tuple[int, str, int, BBox, List[TextLine]]] = []
        for band in row_bands:
            band.sort(key=lambda l: l.v_bbox[0])
            if len(band) == 1:
                m = _RE_TOC_LINE.match(_normalize_for_match(band[0].text))
                if m:
                    pno = int(m.group("pno"))
                    title = m.group("title").strip(" ._-\t")
                    if 1 <= pno <= total_pages and len(title) >= 3:
                        page_toc_rows.append((p_idx, title, pno, band[0].bbox, band))
            elif len(band) >= 2 and _RE_TOC_TRAILING_NUM.match(band[-1].text.strip()):
                pno = int(band[-1].text.strip())
                title = " ".join(x.text for x in band[:-1]).strip(" ._-\t")
                if 1 <= pno <= total_pages and len(title) >= 3 and any(c.isalpha() for c in title):
                    ub = (
                        min(x.bbox[0] for x in band),
                        min(x.bbox[1] for x in band),
                        max(x.bbox[2] for x in band),
                        max(x.bbox[3] for x in band),
                    )
                    page_toc_rows.append((p_idx, title, pno, ub, band))

        if has_toc_head or len(page_toc_rows) >= 4:
            for tp_idx, title, pno, ub, band in page_toc_rows:
                toc_rows_all.append((tp_idx, title, pno, ub))
                for bln in band:
                    toc_entry_line_ids.add(id(bln))
            for ln in lines:
                if _RE_LEADER.search(ln.text):
                    toc_entry_line_ids.add(id(ln))

    body_fs, median_leading = _compute_doc_metrics(pages_lines, total_vis_chars)
    doc_major_script, latin_share, doc_is_rtl = _compute_doc_script_profile(pages_lines)

    # Identify heading candidates
    raw_cands: List[Tuple[TextLine, Optional[int], Optional[Tuple[str, str]]]] = []
    for p_idx in sorted(pages_lines.keys()):
        lines = pages_lines[p_idx]
        # Group by column in deterministic order for vertical gap checks
        by_col: Dict[str, List[TextLine]] = {}
        for ln in lines:
            if not ln.is_running_hf:
                by_col.setdefault(ln.col_id, []).append(ln)
        span_lines = sorted(by_col.get("span", []), key=lambda l: -l.v_baseline_y)

        for col_id in sorted(by_col.keys(), key=lambda k: (0 if k == "span" else 1, int(k) if k.isdigit() else 99)):
            col_lines = by_col[col_id]
            col_lines.sort(key=lambda l: -l.v_baseline_y)
            for idx, ln in enumerate(col_lines):
                if ln.in_table_row or id(ln) in toc_entry_line_ids:
                    continue
                vw = ln.v_bbox[2] - ln.v_bbox[0]
                vh = ln.v_bbox[3] - ln.v_bbox[1]
                if len(ln.text) >= 3 and vw < vh * 0.8:
                    continue
                if ln.unicode_ok:
                    if len(ln.text) < 3 or len(ln.text) > 160:
                        continue
                    if not any(ch.isalpha() for ch in ln.text):
                        continue
                    if len(ln.text.split()) > 16:
                        continue
                    if _RE_CAPTION.match(ln.text):
                        continue

                norm = _normalize_for_match(ln.text)
                if _RE_LEADER.search(norm):
                    continue
                has_prefix, is_single_num, min_tier, xref_key = _classify_heading_prefix(norm)
                r = ln.font_size / max(body_fs, 4.0)

                if ln.unicode_ok:
                    if norm.endswith((".", ",", ";", "۔", "。")) and r < 1.35 and not has_prefix:
                        continue
                    if r < 1.15 and norm.endswith((".", ",", ";", "۔", "。")) and len(norm.split()) >= 6:
                        continue
                    if r < 1.25 and _RE_METADATA_KV.match(norm):
                        continue
                    if r < 1.25 and norm.endswith(":") and len(norm.split()) > 3:
                        continue
                    if r < 1.25 and ":" in norm and not has_prefix and not norm.endswith(":"):
                        continue
                    if r < 1.15:
                        # Reject numbered list/rule sentences containing an interior sentence period
                        body_after_num = re.sub(r"^\d+(?:\.\d+){0,3}\.?\s+", "", norm)
                        if re.search(r"[A-Za-z\u0600-\u06FF\u0900-\u0D7F\u4E00-\u9FFF]\.\s+\S", body_after_num):
                            continue

                prev_ln = col_lines[idx - 1] if idx > 0 else None
                if prev_ln is None and col_id != "span" and span_lines:
                    above_spans = [sp for sp in span_lines if sp.v_baseline_y > ln.v_baseline_y]
                    if above_spans:
                        prev_ln = above_spans[-1]

                if prev_ln is None:
                    gap_above_ok = (r >= 1.12) or ln.is_bold or has_prefix
                else:
                    dy_base = prev_ln.v_baseline_y - ln.v_baseline_y
                    dy_edge = prev_ln.v_bbox[1] - ln.v_bbox[3]
                    gap_above_ok = (
                        dy_base >= max(1.38 * ln.font_size, (median_leading + 0.18) * ln.font_size)
                        or dy_edge >= 0.45 * ln.font_size
                    )

                next_ln = col_lines[idx + 1] if (idx + 1) < len(col_lines) else None
                followed_by_body = (
                    next_ln is None
                    or (
                        (not next_ln.is_bold)
                        and (not next_ln.in_table_row)
                        and (next_ln.font_size / max(body_fs, 4.0)) < 1.08
                    )
                )

                alpha_chars = [c for c in norm if c.isalpha()]
                is_all_caps = (len(alpha_chars) >= 4) and (norm.upper() == norm) and (norm.lower() != norm)
                is_predom_complex = (
                    (sum(1 for c in alpha_chars if _is_complex_script_char(c)) >= 0.50 * len(alpha_chars))
                    if alpha_chars
                    else False
                )
                short_stand = (ln.col_width <= 0.0 or vw <= 0.78 * ln.col_width or len(norm.split()) <= 9)

                # Reject unbolded body-sized single-number rule prose & embedded foreign-script specimens
                if ln.unicode_ok and (not ln.is_ocr) and is_single_num and r < 1.12 and (not ln.is_bold) and (not is_all_caps):
                    stripped_norm = norm.rstrip()
                    last_toks = stripped_norm.rstrip(".,;:-").split()
                    last_word = last_toks[-1].lower() if last_toks else ""
                    if stripped_norm.endswith((",", ";", "-", ":")) or last_word in _TRAILING_CONT_WORDS:
                        continue
                    if (
                        next_ln is not None
                        and (not next_ln.is_bold)
                        and abs(next_ln.font_size - ln.font_size) <= 0.5
                        and (ln.v_baseline_y - next_ln.v_baseline_y) <= 1.85 * ln.font_size
                        and (not _match_heading_prefix(_normalize_for_match(next_ln.text))[0])
                    ):
                        nxt_first = next_ln.text.lstrip()[:1]
                        hang_indent = (
                            (ln.v_bbox[2] - next_ln.v_bbox[2] >= 6.0)
                            if ln.is_rtl
                            else (next_ln.v_bbox[0] - ln.v_bbox[0] >= 6.0)
                        )
                        col_filled = (ln.col_width > 0.0 and vw >= 0.72 * ln.col_width)
                        if nxt_first.islower() or hang_indent or col_filled:
                            continue

                if (
                    doc_major_script == "Latin"
                    and latin_share >= 0.70
                    and is_predom_complex
                    and (not ln.is_bold)
                    and r < 1.35
                    and (not has_prefix)
                ):
                    continue

                qualifies = False
                if ln.is_ocr:
                    # OCR bounding boxes fluctuate in estimated font size; require plausible text & structural evidence
                    if ln.unicode_ok and len(alpha_chars) >= 4 and _is_plausible_ocr_heading(norm, has_prefix):
                        if is_predom_complex:
                            if has_prefix and (r >= (1.15 if is_single_num else 0.96)) and gap_above_ok and short_stand:
                                qualifies = True
                        elif (
                            r >= 1.45
                            or (is_all_caps and len(alpha_chars) >= 5 and len(norm.split()) <= 8 and gap_above_ok)
                            or (has_prefix and gap_above_ok and short_stand)
                        ):
                            qualifies = True
                elif r >= 1.25:
                    qualifies = True
                elif r >= 1.10 and gap_above_ok:
                    qualifies = True
                elif r >= 0.96 and gap_above_ok and short_stand:
                    if (ln.is_bold and followed_by_body) or is_all_caps or has_prefix:
                        qualifies = True

                if qualifies:
                    raw_cands.append((ln, min_tier, xref_key))

    # Enforce band-aware multi-column reading order (splitting bands strictly at spanning headings)
    span_ys_by_page: Dict[int, List[float]] = {}
    for ln, _, _ in raw_cands:
        if ln.col_id == "span":
            span_ys_by_page.setdefault(ln.page_idx, []).append(ln.v_baseline_y)

    page_primary_col: Dict[int, str] = {}
    for p_idx in pages_lines:
        p_lns = [x for x in pages_lines[p_idx] if not x.is_running_hf and not x.is_ocr]
        if not p_lns:
            p_lns = [x for x in pages_lines[p_idx] if not x.is_running_hf]
        p_alpha = [c for x in p_lns for c in x.text if c.isalpha()]
        if len(p_alpha) >= 12:
            p_rtl = sum(1 for c in p_alpha if _is_rtl_char(c)) > 0.40 * len(p_alpha)
        else:
            p_rtl = doc_is_rtl
        page_primary_col[p_idx] = "1" if p_rtl else "0"

    def _reading_order_key(item: Tuple[TextLine, Optional[int], Optional[Tuple[str, str]]]) -> Tuple[int, int, int, float, float]:
        ln = item[0]
        sys_list = span_ys_by_page.get(ln.page_idx, ())
        if ln.col_id == "span":
            band_idx = sum(1 for sy in sys_list if sy >= ln.v_baseline_y - 2.0)
            col_prio = 0
        else:
            band_idx = sum(1 for sy in sys_list if sy > ln.v_baseline_y + 2.0)
            col_prio = 1 if ln.col_id == page_primary_col.get(ln.page_idx, "0") else 2
        return (ln.page_idx, band_idx, col_prio, -ln.v_baseline_y, ln.v_bbox[0])

    raw_cands.sort(key=_reading_order_key)

    # Rank distinct size tiers (splitting by boldness only near body font size)
    def _style_key(ln: TextLine) -> Tuple[float, bool]:
        rfs = round(ln.font_size, 1)
        return (rfs, ln.is_bold if (rfs / max(body_fs, 4.0)) < 1.15 else True)

    styles = sorted({_style_key(ln) for ln, _, _ in raw_cands}, reverse=True)
    title_style: Optional[Tuple[float, bool]] = None
    if styles:
        top_st = styles[0]
        top_matches = [ln for ln, _, _ in raw_cands if _style_key(ln) == top_st]
        if (
            len(top_matches) == 1
            and top_matches[0].page_idx == 0
            and (top_st[0] / max(body_fs, 4.0)) >= 1.45
        ):
            title_style = top_st

    style_to_tier: Dict[Tuple[float, bool], int] = {}
    tier_cursor = 1
    for st in styles:
        if st == title_style:
            style_to_tier[st] = 0
        else:
            style_to_tier[st] = min(3, tier_cursor)
            tier_cursor += 1

    # Decide document visual polish gate
    non_dark_vec_pages = [
        m for m in metas
        if not m.is_already_dark and m.max_single_img_coverage < 0.70
        and page_char_stats.get(m.page_idx, (0, 0))[0] > page_char_stats.get(m.page_idx, (0, 0))[1]
    ]
    non_ocr_cands = [ln for ln, _, _ in raw_cands if not ln.is_ocr]

    if enhance_mode == "always":
        apply_visual = len(non_dark_vec_pages) > 0
        reason = "forced"
    else:
        neutral_frac = total_neutral_vis / max(1, total_vis_chars)
        active_hues = sum(1 for c in doc_hue_counts if total_vis_chars > 0 and (c / total_vis_chars) >= 0.005)
        styled_cards_frac = (
            sum(1 for m in non_dark_vec_pages if m.has_styled_card_surface)
            / max(1, len(non_dark_vec_pages))
        )
        chromatic_headings_frac = (
            sum(1 for ln in non_ocr_cands if not ln.is_neutral) / max(1, len(non_ocr_cands))
            if non_ocr_cands else 0.0
        )
        unbold_frac = (
            sum(1 for ln in non_ocr_cands if not ln.is_bold) / max(1, len(non_ocr_cands))
            if non_ocr_cands else 0.0
        )
        med_head_fs = (
            sorted(ln.font_size for ln in non_ocr_cands)[len(non_ocr_cands) // 2]
            if non_ocr_cands else body_fs
        )
        hierarchy_threat = bool(non_ocr_cands) and (
            unbold_frac >= 0.50
            or (med_head_fs / max(body_fs, 4.0)) < 1.35
            or neutral_frac >= 0.98
        )
        apply_visual = (
            len(non_dark_vec_pages) >= 1
            and total_vis_chars >= 120
            and total_vis_chars > total_ocr_chars
            and neutral_frac >= 0.975
            and active_hues <= 1
            and chromatic_headings_frac < 0.15
            and styled_cards_frac < 0.50
            and hierarchy_threat
        )
        reason = (
            f"flat_monochrome(neut={neutral_frac:.3f},hues={active_hues},chrom_h={chromatic_headings_frac:.2f},cards={styled_cards_frac:.2f})"
            if apply_visual
            else f"already_styled_or_scan(neut={neutral_frac:.3f},hues={active_hues},chrom_h={chromatic_headings_frac:.2f},cards={styled_cards_frac:.2f})"
        )

    # Build final HeadingInfo list with collision-checked accent rules
    headings_by_page: Dict[int, List[HeadingInfo]] = {}
    outline_items: List[Tuple[int, int, str, Optional[float], bool]] = []
    xref_registry: Dict[Tuple[str, str], List[Tuple[int, float, bool]]] = {}
    page_gray_cache: Dict[int, Tuple[Any, float, float]] = {}

    def _is_heading_region_visible(p_idx: int, v_bbox: BBox, vw: float, vh: float) -> bool:
        """Verify heading bbox has rendered ink pixels (filters clipped/hidden figure text)."""
        if p_idx not in page_gray_cache:
            try:
                fp = pdfium_doc[p_idx]
                try:
                    bm = fp.render(scale=1.0)
                    try:
                        arr = bm.to_pil().convert("L")
                        page_gray_cache[p_idx] = (arr, float(arr.width), float(arr.height))
                    finally:
                        bm.close()
                finally:
                    fp.close()
            except Exception:
                page_gray_cache[p_idx] = (None, vw, vh)
        img_l, iw, ih = page_gray_cache[p_idx]
        if img_l is None or vw <= 0.0 or vh <= 0.0:
            return True
        x0 = max(0, int(v_bbox[0] * iw / vw))
        x1 = min(int(iw), int(math.ceil(v_bbox[2] * iw / vw)) + 1)
        y0 = max(0, int((vh - v_bbox[3]) * ih / vh))
        y1 = min(int(ih), int(math.ceil((vh - v_bbox[1]) * ih / vh)) + 1)
        if x1 <= x0 or y1 <= y0:
            return False
        crop_l = img_l.crop((x0, y0, x1, y1))
        lo, hi = crop_l.getextrema()
        return (hi - lo) >= 24

    for ln, min_tier, xref_key in raw_cands:
        st = _style_key(ln)
        tier = style_to_tier.get(st, 2)
        if min_tier is not None and tier > 0:
            tier = max(tier, min_tier)

        meta = metas[ln.page_idx]
        vis_w, vis_h = _visual_dims(meta.crop, meta.rotate)
        is_vec_page = (
            not meta.is_already_dark
            and meta.max_single_img_coverage < 0.70
            and page_char_stats.get(ln.page_idx, (0, 0))[0] > page_char_stats.get(ln.page_idx, (0, 0))[1]
        )
        heading_visible = True
        if apply_visual and is_vec_page and (not ln.is_ocr) and tier in (0, 1):
            heading_visible = _is_heading_region_visible(ln.page_idx, ln.v_bbox, vis_w, vis_h)

        needs_faux = (
            apply_visual
            and is_vec_page
            and heading_visible
            and tier in (0, 1, 2)
            and (not ln.is_bold)
            and (not ln.is_double_strike)
            and (not ln.is_ocr)
            and ln.font_size >= 11.5
            and ln.unicode_ok
            and (not ln.is_complex_script)
        )

        draw_rule: Optional[Literal["underline", "left_bar", "right_bar"]] = None
        rule_bbox: Optional[BBox] = None
        if apply_visual and is_vec_page and heading_visible and (not ln.is_ocr) and tier in (0, 1):
            vx0, vy0, vx1, vy1 = ln.v_bbox
            cand_kind: Literal["underline", "left_bar", "right_bar"]
            if tier == 0:
                cand_kind = "underline"
                cand_vb = (vx0, vy0 - 3.5, min(vx1 + 10.0, vis_w - 8.0), vy0 - 2.3)
            elif ln.is_rtl:
                if vx1 + 8.0 <= vis_w:
                    cand_kind = "right_bar"
                    cand_vb = (vx1 + 4.5, vy0 - 1.0, vx1 + 6.9, vy1 + 1.0)
                else:
                    cand_kind = "underline"
                    cand_vb = (max(8.0, vx0 - 8.0), vy0 - 3.5, vx1, vy0 - 2.3)
            else:
                if vx0 >= 8.0:
                    cand_kind = "left_bar"
                    cand_vb = (vx0 - 6.9, vy0 - 1.0, vx0 - 4.5, vy1 + 1.0)
                else:
                    cand_kind = "underline"
                    cand_vb = (vx0, vy0 - 3.5, min(vx1 + 8.0, vis_w - 8.0), vy0 - 2.3)

            if cand_vb[0] >= 4.0 and cand_vb[1] >= 4.0 and cand_vb[2] <= vis_w - 4.0 and cand_vb[3] <= vis_h - 4.0:
                user_rb = _from_visual_bbox(cand_vb, meta.crop, meta.rotate)
                collides = (
                    any(_rects_overlap(cand_vb, other.v_bbox, pad=2.0) for other in pages_lines[ln.page_idx] if other is not ln)
                    or any(_rects_overlap(user_rb, rb, pad=2.0) for rb in meta.existing_rule_bboxes)
                    or any(_rects_overlap(user_rb, ob, pad=2.0) for ob in meta.existing_obstacle_bboxes)
                )
                if not collides:
                    draw_rule = cand_kind
                    rule_bbox = user_rb

        hi = HeadingInfo(
            page_idx=ln.page_idx,
            tier=tier,
            text=ln.text,
            unicode_ok=ln.unicode_ok,
            bbox=ln.bbox,
            v_bbox=ln.v_bbox,
            v_baseline_y=ln.v_baseline_y,
            font_size=ln.font_size,
            is_bold=ln.is_bold,
            needs_faux_bold=needs_faux,
            is_rtl=ln.is_rtl,
            is_complex_script=ln.is_complex_script,
            is_ocr=ln.is_ocr,
            draw_rule=draw_rule,
            rule_bbox=rule_bbox,
        )
        headings_by_page.setdefault(ln.page_idx, []).append(hi)

        if ln.unicode_ok and heading_visible:
            title_cand = ln.text[:120].strip()
            is_garbled_rtl = (
                ln.is_rtl
                and (not apply_visual)
                and bool(title_cand)
                and (
                    unicodedata.category(title_cand[0]) in ("Mn", "Me")
                    or title_cand[0] in ("\u0614", "(", ")", "—")
                    or title_cand.count("(") != title_cand.count(")")
                )
            )
            if not is_garbled_rtl and title_cand:
                use_fit = meta.rotate != 0
                top_y = None if use_fit else min(meta.crop[3], ln.bbox[3] + 6.0)
                outline_items.append((ln.page_idx, tier, title_cand, top_y, use_fit))
                if xref_key is not None:
                    xref_registry.setdefault(xref_key, []).append((ln.page_idx, top_y or meta.crop[3], use_fit))

    apply_outlines = (not has_existing_outlines) and (len(outline_items) >= 2)

    # Build Links (Web URLs, TOC GoTo, Unique Cross-References)
    links_by_page: Dict[int, List[LinkTarget]] = {}
    used_rects_by_page: Dict[int, List[BBox]] = {m.page_idx: list(m.existing_link_rects) for m in metas}

    def _can_place_link(p_idx: int, rect: BBox) -> bool:
        ra = (rect[2] - rect[0]) * (rect[3] - rect[1])
        if ra <= 1e-3:
            return False
        for ex in used_rects_by_page.get(p_idx, ()):
            if (_overlap_area(rect, ex) / ra) >= 0.15:
                return False
        return True

    # 1) Web URLs
    for p_idx, wlinks in pages_web_links.items():
        meta = metas[p_idx]
        is_vec_page = (
            apply_visual
            and (not meta.is_already_dark)
            and meta.max_single_img_coverage < 0.70
            and page_char_stats.get(p_idx, (0, 0))[0] > page_char_stats.get(p_idx, (0, 0))[1]
        )
        for uri, rect, is_standalone in wlinks:
            if not _can_place_link(p_idx, rect):
                continue
            ul_bbox: Optional[BBox] = None
            draw_ul = False
            if is_vec_page:
                v_rect = _to_visual_bbox(rect, meta.crop, meta.rotate)
                cand_vb = (v_rect[0], v_rect[1] - 1.6, v_rect[2], v_rect[1] - 1.0)
                user_ul = _from_visual_bbox(cand_vb, meta.crop, meta.rotate)
                collides = (
                    any(_rects_overlap(user_ul, rb, pad=1.0) for rb in meta.existing_rule_bboxes)
                    or any(_rects_overlap(user_ul, ob, pad=1.0) for ob in meta.existing_obstacle_bboxes)
                )
                if not collides:
                    draw_ul = True
                    ul_bbox = user_ul
            lt = LinkTarget(
                page_idx=p_idx,
                rect=rect,
                kind="uri",
                uri=uri,
                tint_run=bool(is_vec_page and is_standalone),
                draw_underline=draw_ul,
                underline_bbox=ul_bbox,
            )
            links_by_page.setdefault(p_idx, []).append(lt)
            used_rects_by_page[p_idx].append(rect)

    # 2) TOC Calibrated Offset Links (using pre-extracted toc_rows_all)
    headings_flat = [hi for hs in headings_by_page.values() for hi in hs if hi.unicode_ok]
    page_tokens: Dict[int, set[str]] = {}
    for p_idx, lines in pages_lines.items():
        toks: set[str] = set()
        for ln in lines:
            if ln.unicode_ok:
                for tok in _RE_CAP_WORDS.findall(_normalize_for_match(ln.text).lower()):
                    if tok not in _STOPWORDS and len(tok) >= 4:
                        toks.add(tok)
        page_tokens[p_idx] = toks

    if toc_rows_all:
        # Calibrate printed page offset against headings
        offset_votes: Dict[int, int] = {}
        for _, title, pno, _ in toc_rows_all:
            t_norm = _normalize_for_match(title).lower()
            t_words = {w for w in _RE_CAP_WORDS.findall(t_norm) if w not in _STOPWORDS}
            for hi in headings_flat:
                h_norm = _normalize_for_match(hi.text).lower()
                if len(t_norm) >= 6 and (t_norm in h_norm or h_norm in t_norm):
                    off = hi.page_idx - (pno - 1)
                    offset_votes[off] = offset_votes.get(off, 0) + 1
                elif len(t_words) >= 2:
                    h_words = {w for w in _RE_CAP_WORDS.findall(h_norm) if w not in _STOPWORDS}
                    if h_words and (len(t_words & h_words) / len(t_words | h_words)) >= 0.70:
                        off = hi.page_idx - (pno - 1)
                        offset_votes[off] = offset_votes.get(off, 0) + 1

        chosen_offset: Optional[int] = None
        if offset_votes:
            best_off, best_cnt = max(offset_votes.items(), key=lambda kv: kv[1])
            if best_cnt >= 2:
                chosen_offset = best_off

        for toc_p, title, pno, rect in toc_rows_all:
            if chosen_offset is not None:
                target_idx = (pno - 1) + chosen_offset
                verified = 0 <= target_idx < total_pages and target_idx != toc_p
            else:
                target_idx = pno - 1
                t_norm = _normalize_for_match(title).lower()
                t_words = {w for w in _RE_CAP_WORDS.findall(t_norm) if w not in _STOPWORDS and len(w) >= 4}
                verified = (
                    0 <= target_idx < total_pages
                    and target_idx != toc_p
                    and len(t_words) >= 2
                    and len(t_words & page_tokens.get(target_idx, set())) >= 2
                )
            if not verified or not _can_place_link(toc_p, rect):
                continue
            t_meta = metas[target_idx]
            use_fit = t_meta.rotate != 0
            links_by_page.setdefault(toc_p, []).append(
                LinkTarget(
                    page_idx=toc_p,
                    rect=rect,
                    kind="goto",
                    dest_page_idx=target_idx,
                    dest_top=None if use_fit else t_meta.crop[3],
                    dest_fit=use_fit,
                    tint_run=False,
                    draw_underline=False,
                )
            )
            used_rects_by_page[toc_p].append(rect)

    # 3) Unique Cross-Reference Links
    unique_xrefs = {k: vals[0] for k, vals in xref_registry.items() if len(vals) == 1}
    if unique_xrefs:
        for p_idx, lines in pages_lines.items():
            for ln in lines:
                if ln.xref_char_vboxes is None or ln.is_running_hf:
                    continue
                for m in _RE_XREF.finditer(ln.text):
                    kw = m.group(1).lower().rstrip(".")
                    fam = "section" if kw == "sec" else ("chapter" if kw == "ch" else kw)
                    ident = m.group(2).upper()
                    target = unique_xrefs.get((fam, ident))
                    if target is None and "." in ident:
                        target = unique_xrefs.get(("numbered", ident))
                    if target is None:
                        continue
                    dest_p, dest_top, use_fit = target
                    if dest_p == p_idx:
                        continue
                    # Map string slice [m.start():m.end()] to PDFium char boxes
                    if m.end() > len(ln.raw_char_indices):
                        continue
                    boxes = [
                        ln.xref_char_vboxes[ci]
                        for ci in ln.raw_char_indices[m.start():m.end()]
                        if ci >= 0 and ci in ln.xref_char_vboxes
                    ]
                    if not boxes:
                        continue
                    rect = (
                        min(b[0] for b in boxes),
                        min(b[1] for b in boxes),
                        max(b[2] for b in boxes),
                        max(b[3] for b in boxes),
                    )
                    if not _can_place_link(p_idx, rect):
                        continue
                    links_by_page.setdefault(p_idx, []).append(
                        LinkTarget(
                            page_idx=p_idx,
                            rect=rect,
                            kind="goto",
                            dest_page_idx=dest_p,
                            dest_top=None if use_fit else dest_top,
                            dest_fit=use_fit,
                            tint_run=False,
                            draw_underline=False,
                        )
                    )
                    used_rects_by_page[p_idx].append(rect)
                ln.xref_char_vboxes = None

    plan_pages: Dict[int, PageEnhancePlan] = {}
    for m in metas:
        p_idx = m.page_idx
        vc, oc = page_char_stats.get(p_idx, (0, 0))
        is_vec_page = apply_visual and (not m.is_already_dark) and m.max_single_img_coverage < 0.70 and vc > oc
        hs = headings_by_page.get(p_idx, []) if is_vec_page else []
        ls = links_by_page.get(p_idx, [])
        if hs or ls or is_vec_page:
            plan_pages[p_idx] = PageEnhancePlan(apply_visual=is_vec_page, headings=hs, links=ls)

    return DocumentEnhancePlan(
        apply_visual_polish=apply_visual,
        apply_outlines=apply_outlines,
        apply_links=True,
        flatness_reason=reason,
        pages=plan_pages,
        outline_items=outline_items if apply_outlines else [],
    )


def inject_page_links(
    pdf: pikepdf.Pdf,
    page: pikepdf.Page,
    links: Sequence[LinkTarget],
    is_raster_rotated: bool = False,
) -> int:
    """Append non-overlapping /Link annotations to page.Annots; returns count added."""
    if not links or is_raster_rotated:
        return 0
    annots = page.get("/Annots")
    if not isinstance(annots, pikepdf.Array):
        annots = pikepdf.Array()
        page[Name.Annots] = annots

    added = 0
    for lt in links:
        rect_arr = pikepdf.Array([round(lt.rect[0], 3), round(lt.rect[1], 3), round(lt.rect[2], 3), round(lt.rect[3], 3)])
        if lt.kind == "uri" and lt.uri:
            annot = pikepdf.Dictionary(
                Type=Name.Annot,
                Subtype=Name.Link,
                Rect=rect_arr,
                Border=pikepdf.Array([0, 0, 0]),
                A=pikepdf.Dictionary(Type=Name.Action, S=Name.URI, URI=pikepdf.String(lt.uri)),
            )
            annots.append(pdf.make_indirect(annot))
            added += 1
        elif lt.kind == "goto" and lt.dest_page_idx is not None and 0 <= lt.dest_page_idx < len(pdf.pages):
            target_obj = pdf.pages[lt.dest_page_idx].obj
            if lt.dest_fit or lt.dest_top is None:
                dest = pikepdf.Array([target_obj, Name.Fit])
            else:
                dest = pikepdf.Array([target_obj, Name.XYZ, None, round(lt.dest_top, 3), None])
            annot = pikepdf.Dictionary(
                Type=Name.Annot,
                Subtype=Name.Link,
                Rect=rect_arr,
                Border=pikepdf.Array([0, 0, 0]),
                Dest=dest,
            )
            annots.append(pdf.make_indirect(annot))
            added += 1
    return added


def apply_outlines_to_pdf(
    pdf: pikepdf.Pdf, outline_items: Sequence[Tuple[int, int, str, Optional[float], bool]]
) -> int:
    """Populate PDF /Outlines when absent or empty without overwriting existing bookmarks."""
    if len(outline_items) < 2:
        return 0
    existing = pdf.Root.get("/Outlines")
    if isinstance(existing, pikepdf.Dictionary) and ("/First" in existing):
        return 0
    if "/Outlines" in pdf.Root:
        del pdf.Root["/Outlines"]

    min_tier = min(t for _, t, _, _, _ in outline_items)
    added = 0
    with pdf.open_outline() as outline:
        stack: List[Tuple[int, pikepdf.OutlineItem]] = []
        for page_idx, tier, title, top_y, use_fit in outline_items:
            if not (0 <= page_idx < len(pdf.pages)):
                continue
            if use_fit or top_y is None:
                item = pikepdf.OutlineItem(title, destination=page_idx, page_location=pikepdf.PageLocation.Fit)
            else:
                item = pikepdf.OutlineItem(title, destination=page_idx, page_location=pikepdf.PageLocation.XYZ, top=top_y)
            if tier >= 2 and min_tier <= 1:
                item.is_closed = True

            # Keep tier 0 and tier 1 at root so a Title never collapses all chapters underneath it
            effective_level = 1 if tier <= 1 else tier
            while stack and stack[-1][0] >= effective_level:
                stack.pop()
            if stack:
                stack[-1][1].children.append(item)
            else:
                outline.root.append(item)
            stack.append((effective_level, item))
            added += 1
    return added
