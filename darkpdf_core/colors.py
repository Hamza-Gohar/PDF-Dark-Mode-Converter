"""Perceptual OKLab color science, WCAG contrast enforcement, and dark-mode themes."""

from __future__ import annotations

import math
from dataclasses import dataclass
from functools import lru_cache
from typing import Dict, Literal, Optional, Tuple

import numpy as np

RGB = Tuple[float, float, float]
ColorRole = Literal["text", "surface", "border"]


def hex_to_rgb(hex_str: str) -> RGB:
    """Convert '#RRGGBB' to normalized (r, g, b) in [0, 1]."""
    s = hex_str.strip().lstrip("#")
    return (int(s[0:2], 16) / 255.0, int(s[2:4], 16) / 255.0, int(s[4:6], 16) / 255.0)


def rgb_to_hex(rgb: RGB) -> str:
    """Convert normalized (r, g, b) to '#RRGGBB'."""
    r = max(0, min(255, int(round(rgb[0] * 255))))
    g = max(0, min(255, int(round(rgb[1] * 255))))
    b = max(0, min(255, int(round(rgb[2] * 255))))
    return f"#{r:02X}{g:02X}{b:02X}"


@dataclass(frozen=True)
class Theme:
    """Curated dark-mode palette engineered for low eye strain and Nastaliq clarity."""

    name: str
    description: str
    bg: RGB
    primary_ink: RGB
    secondary_ink: RGB
    muted_ink: RGB
    surface_card: RGB
    surface_tinted_L: float
    border: RGB
    watermark_tint: RGB
    chroma_cap: float = 0.105
    heading_h1: RGB = (0.886, 0.745, 0.455)
    heading_h2: RGB = (0.490, 0.722, 0.910)
    heading_h3: RGB = (0.580, 0.796, 0.659)
    link_ink: RGB = (0.447, 0.722, 0.918)
    accent_rule: RGB = (0.482, 0.420, 0.290)


THEMES: Dict[str, Theme] = {
    "warm-charcoal": Theme(
        name="warm-charcoal",
        description="Warm slate-charcoal + parchment ivory (default, minimal glare & halation)",
        bg=hex_to_rgb("#16181D"),
        primary_ink=hex_to_rgb("#E6E0D4"),
        secondary_ink=hex_to_rgb("#C8C2B6"),
        muted_ink=hex_to_rgb("#9CA3B0"),
        surface_card=hex_to_rgb("#22262E"),
        surface_tinted_L=0.300,
        border=hex_to_rgb("#3F4654"),
        watermark_tint=hex_to_rgb("#6E7787"),
        heading_h1=hex_to_rgb("#E2BE74"),
        heading_h2=hex_to_rgb("#7DB8E8"),
        heading_h3=hex_to_rgb("#94CBA8"),
        link_ink=hex_to_rgb("#72B8EA"),
        accent_rule=hex_to_rgb("#7B6B4A"),
    ),
    "sepia-night": Theme(
        name="sepia-night",
        description="Warm espresso + soft cream (lowest blue light for late-night reading)",
        bg=hex_to_rgb("#1A1714"),
        primary_ink=hex_to_rgb("#E7DEC8"),
        secondary_ink=hex_to_rgb("#C9BEA6"),
        muted_ink=hex_to_rgb("#A49985"),
        surface_card=hex_to_rgb("#26221D"),
        surface_tinted_L=0.300,
        border=hex_to_rgb("#453E36"),
        watermark_tint=hex_to_rgb("#7A7063"),
        heading_h1=hex_to_rgb("#E4BD6C"),
        heading_h2=hex_to_rgb("#D89C74"),
        heading_h3=hex_to_rgb("#A7BF82"),
        link_ink=hex_to_rgb("#8BB8A2"),
        accent_rule=hex_to_rgb("#7E6A47"),
    ),
    "midnight-slate": Theme(
        name="midnight-slate",
        description="Deep cool midnight navy + soft mist white",
        bg=hex_to_rgb("#12161F"),
        primary_ink=hex_to_rgb("#E2E7F0"),
        secondary_ink=hex_to_rgb("#C0C8D6"),
        muted_ink=hex_to_rgb("#949EB0"),
        surface_card=hex_to_rgb("#1C2230"),
        surface_tinted_L=0.290,
        border=hex_to_rgb("#384256"),
        watermark_tint=hex_to_rgb("#65728A"),
        heading_h1=hex_to_rgb("#DFC07C"),
        heading_h2=hex_to_rgb("#7FC1EA"),
        heading_h3=hex_to_rgb("#96CBB8"),
        link_ink=hex_to_rgb("#74C2F0"),
        accent_rule=hex_to_rgb("#6F6854"),
    ),
    "oled-soft": Theme(
        name="oled-soft",
        description="Near-black AMOLED background + gentle ivory (zero smear, muted contrast)",
        bg=hex_to_rgb("#0B0C0E"),
        primary_ink=hex_to_rgb("#DFD9CE"),
        secondary_ink=hex_to_rgb("#BDB7AC"),
        muted_ink=hex_to_rgb("#918D86"),
        surface_card=hex_to_rgb("#16181D"),
        surface_tinted_L=0.255,
        border=hex_to_rgb("#333842"),
        watermark_tint=hex_to_rgb("#5B616E"),
        heading_h1=hex_to_rgb("#DBB870"),
        heading_h2=hex_to_rgb("#7AB3E0"),
        heading_h3=hex_to_rgb("#8EC2A0"),
        link_ink=hex_to_rgb("#6EB0DE"),
        accent_rule=hex_to_rgb("#6E5F42"),
    ),
}


def get_theme(name: str) -> Theme:
    """Lookup theme by name, raising a clear ValueError if unknown."""
    key = name.strip().lower()
    if key not in THEMES:
        raise ValueError(f"Unknown theme '{name}'. Choose from: {', '.join(THEMES)}")
    return THEMES[key]


# ---------------------------------------------------------------------------
# Vectorized sRGB <-> Linear sRGB <-> OKLab / OKLCH (Bjorn Ottosson D65)
# ---------------------------------------------------------------------------

def srgb_to_linear(arr: np.ndarray) -> np.ndarray:
    """Convert gamma-encoded sRGB [0, 1] array to linear sRGB."""
    a = np.asarray(arr, dtype=np.float32)
    return np.where(a <= 0.04045, a / 12.92, np.power(np.maximum(a + 0.055, 0.0) / 1.055, 2.4))


def linear_to_srgb(arr: np.ndarray) -> np.ndarray:
    """Convert linear sRGB array to gamma-encoded sRGB clipped to [0, 1]."""
    a = np.clip(np.asarray(arr, dtype=np.float32), 0.0, 1.0)
    return np.where(a <= 0.0031308, a * 12.92, 1.055 * np.power(a, 1.0 / 2.4) - 0.055)


def linear_rgb_to_oklab(lin: np.ndarray) -> np.ndarray:
    """Convert (..., 3) linear sRGB to (..., 3) OKLab."""
    r, g, b = lin[..., 0], lin[..., 1], lin[..., 2]
    l = 0.4122214708 * r + 0.5363325363 * g + 0.0514459929 * b
    m = 0.2119034982 * r + 0.6806995451 * g + 0.1073969566 * b
    s = 0.0883024619 * r + 0.2817188376 * g + 0.6299787005 * b

    l_ = np.cbrt(np.maximum(l, 0.0))
    m_ = np.cbrt(np.maximum(m, 0.0))
    s_ = np.cbrt(np.maximum(s, 0.0))

    L = 0.2104542553 * l_ + 0.7936177850 * m_ - 0.0040720468 * s_
    a = 1.9779984951 * l_ - 2.4285922050 * m_ + 0.4505937099 * s_
    b_ = 0.0259040371 * l_ + 0.7827717662 * m_ - 0.8086757660 * s_
    return np.stack([L, a, b_], axis=-1)


def oklab_to_linear_rgb(lab: np.ndarray) -> np.ndarray:
    """Convert (..., 3) OKLab to (..., 3) linear sRGB (may lie outside [0, 1])."""
    L, a, b = lab[..., 0], lab[..., 1], lab[..., 2]
    l_ = L + 0.3963377774 * a + 0.2158037573 * b
    m_ = L - 0.1055613458 * a - 0.0638541728 * b
    s_ = L - 0.0894841775 * a - 1.2914855480 * b

    l = l_ * l_ * l_
    m = m_ * m_ * m_
    s = s_ * s_ * s_

    r = +4.0767416621 * l - 3.3077115913 * m + 0.2309699292 * s
    g = -1.2684380046 * l + 2.6097574011 * m - 0.3413193965 * s
    b_ = -0.0041960863 * l - 0.7034186147 * m + 1.7076147010 * s
    return np.stack([r, g, b_], axis=-1)


def srgb_to_oklab(arr: np.ndarray) -> np.ndarray:
    """Convert (..., 3) sRGB [0, 1] to (..., 3) OKLab."""
    return linear_rgb_to_oklab(srgb_to_linear(arr))


def oklab_to_srgb_gamut(lab: np.ndarray, iters: int = 14) -> np.ndarray:
    """Convert (..., 3) OKLab to valid sRGB [0, 1] via binary-search chroma reduction at fixed (L, h)."""
    lab_arr = np.asarray(lab, dtype=np.float32)
    L = np.clip(lab_arr[..., 0], 0.0, 1.0)
    a = lab_arr[..., 1]
    b = lab_arr[..., 2]

    lin = oklab_to_linear_rgb(np.stack([L, a, b], axis=-1))
    in_gamut = np.all((lin >= -1e-5) & (lin <= 1.0 + 1e-5), axis=-1)
    if np.all(in_gamut):
        return linear_to_srgb(lin)

    lo = np.zeros_like(L)
    hi = np.ones_like(L)
    # Keep scaling factor 1.0 for already in-gamut pixels
    lo = np.where(in_gamut, 1.0, 0.0)
    for _ in range(iters):
        mid = 0.5 * (lo + hi)
        test_lab = np.stack([L, a * mid, b * mid], axis=-1)
        test_lin = oklab_to_linear_rgb(test_lab)
        ok = np.all((test_lin >= 0.0) & (test_lin <= 1.0), axis=-1)
        lo = np.where(ok, mid, lo)
        hi = np.where(ok, hi, mid)

    final_lab = np.stack([L, a * lo, b * lo], axis=-1)
    return linear_to_srgb(oklab_to_linear_rgb(final_lab))


def _srgb_to_linear_scalar(v: float) -> float:
    return v / 12.92 if v <= 0.04045 else math.pow(max(v + 0.055, 0.0) / 1.055, 2.4)


def _linear_to_srgb_scalar(v: float) -> float:
    a = 0.0 if v <= 0.0 else (1.0 if v >= 1.0 else v)
    return a * 12.92 if a <= 0.0031308 else 1.055 * math.pow(a, 1.0 / 2.4) - 0.055


def _cbrt_nonneg(v: float) -> float:
    return math.pow(v, 1.0 / 3.0) if v > 0.0 else 0.0


def _srgb_to_oklab_scalar(r: float, g: float, b: float) -> Tuple[float, float, float]:
    rl = _srgb_to_linear_scalar(r)
    gl = _srgb_to_linear_scalar(g)
    bl = _srgb_to_linear_scalar(b)
    l_ = _cbrt_nonneg(0.4122214708 * rl + 0.5363325363 * gl + 0.0514459929 * bl)
    m_ = _cbrt_nonneg(0.2119034982 * rl + 0.6806995451 * gl + 0.1073969566 * bl)
    s_ = _cbrt_nonneg(0.0883024619 * rl + 0.2817188376 * gl + 0.6299787005 * bl)
    return (
        0.2104542553 * l_ + 0.7936177850 * m_ - 0.0040720468 * s_,
        1.9779984951 * l_ - 2.4285922050 * m_ + 0.4505937099 * s_,
        0.0259040371 * l_ + 0.7827717662 * m_ - 0.8086757660 * s_,
    )


def _oklab_to_linear_rgb_scalar(L: float, a: float, b: float) -> Tuple[float, float, float]:
    l_ = L + 0.3963377774 * a + 0.2158037573 * b
    m_ = L - 0.1055613458 * a - 0.0638541728 * b
    s_ = L - 0.0894841775 * a - 1.2914855480 * b
    l = l_ * l_ * l_
    m = m_ * m_ * m_
    s = s_ * s_ * s_
    return (
        +4.0767416621 * l - 3.3077115913 * m + 0.2309699292 * s,
        -1.2684380046 * l + 2.6097574011 * m - 0.3413193965 * s,
        -0.0041960863 * l - 0.7034186147 * m + 1.7076147010 * s,
    )


def _oklab_to_srgb_gamut_scalar(L: float, a: float, b: float, iters: int = 14) -> RGB:
    Lc = 0.0 if L <= 0.0 else (1.0 if L >= 1.0 else L)
    rl, gl, bl = _oklab_to_linear_rgb_scalar(Lc, a, b)
    if (-1e-5 <= rl <= 1.0 + 1e-5) and (-1e-5 <= gl <= 1.0 + 1e-5) and (-1e-5 <= bl <= 1.0 + 1e-5):
        return (_linear_to_srgb_scalar(rl), _linear_to_srgb_scalar(gl), _linear_to_srgb_scalar(bl))

    lo = 0.0
    hi = 1.0
    for _ in range(iters):
        mid = 0.5 * (lo + hi)
        tr, tg, tb = _oklab_to_linear_rgb_scalar(Lc, a * mid, b * mid)
        if (0.0 <= tr <= 1.0) and (0.0 <= tg <= 1.0) and (0.0 <= tb <= 1.0):
            lo = mid
        else:
            hi = mid

    fr, fg, fb = _oklab_to_linear_rgb_scalar(Lc, a * lo, b * lo)
    return (_linear_to_srgb_scalar(fr), _linear_to_srgb_scalar(fg), _linear_to_srgb_scalar(fb))


def wcag_luminance(rgb: RGB) -> float:
    """WCAG 2.x linear relative luminance Y_wcag in [0, 1]."""
    rl = _srgb_to_linear_scalar(float(rgb[0]))
    gl = _srgb_to_linear_scalar(float(rgb[1]))
    bl = _srgb_to_linear_scalar(float(rgb[2]))
    return 0.2126 * rl + 0.7152 * gl + 0.0722 * bl


def wcag_contrast(rgb1: RGB, rgb2: RGB) -> float:
    """WCAG 2.x contrast ratio in [1.0, 21.0]."""
    y1 = wcag_luminance(rgb1)
    y2 = wcag_luminance(rgb2)
    hi, lo = (y1, y2) if y1 >= y2 else (y2, y1)
    return (hi + 0.05) / (lo + 0.05)


def rgb_to_oklch_scalar(rgb: RGB) -> Tuple[float, float, float]:
    """Convert one RGB triplet to (L_ok, C_ok, h_ok_rad)."""
    L, a, b = _srgb_to_oklab_scalar(float(rgb[0]), float(rgb[1]), float(rgb[2]))
    return L, math.hypot(a, b), math.atan2(b, a)


def oklch_to_rgb_scalar(L: float, C: float, h: float) -> RGB:
    """Convert one (L_ok, C_ok, h_ok_rad) to gamut-mapped RGB triplet."""
    return _oklab_to_srgb_gamut_scalar(L, C * math.cos(h), C * math.sin(h))


def lerp_oklab(rgb1: RGB, rgb2: RGB, t: float) -> RGB:
    """Perceptual linear interpolation in OKLab between two sRGB colors."""
    t_c = max(0.0, min(1.0, float(t)))
    L1, a1, b1 = _srgb_to_oklab_scalar(float(rgb1[0]), float(rgb1[1]), float(rgb1[2]))
    L2, a2, b2 = _srgb_to_oklab_scalar(float(rgb2[0]), float(rgb2[1]), float(rgb2[2]))
    inv = 1.0 - t_c
    return _oklab_to_srgb_gamut_scalar(L1 * inv + L2 * t_c, a1 * inv + a2 * t_c, b1 * inv + b2 * t_c)


def ensure_contrast(fg: RGB, surf_bg: RGB, min_cr: float, fallback_ink: RGB, max_L: float = 0.94) -> RGB:
    """Lift foreground lightness at fixed hue until wcag_contrast(fg, surf_bg) >= min_cr."""
    if wcag_contrast(fg, surf_bg) >= min_cr:
        return fg
    L, C, h = rgb_to_oklch_scalar(fg)
    bg_L, _, _ = rgb_to_oklch_scalar(surf_bg)
    # If underlying surface is unusually bright, darken instead; for dark surfaces lift toward max_L.
    if bg_L < 0.55:
        hi = max(L, max_L)
        lo = L
        best = oklch_to_rgb_scalar(hi, C, h)
        if wcag_contrast(best, surf_bg) >= min_cr:
            for _ in range(14):
                mid = 0.5 * (lo + hi)
                cand = oklch_to_rgb_scalar(mid, C, h)
                if wcag_contrast(cand, surf_bg) >= min_cr:
                    best = cand
                    hi = mid
                else:
                    lo = mid
            return best
        # Blend toward fallback ink if hue cannot reach target contrast on its own
        for step in range(1, 13):
            cand = lerp_oklab(best, fallback_ink, step / 12.0)
            if wcag_contrast(cand, surf_bg) >= min_cr:
                return cand
        return fallback_ink
    else:
        lo, hi = 0.08, L
        best = oklch_to_rgb_scalar(lo, C, h)
        for _ in range(14):
            mid = 0.5 * (lo + hi)
            cand = oklch_to_rgb_scalar(mid, C, h)
            if wcag_contrast(cand, surf_bg) >= min_cr:
                best = cand
                lo = mid
            else:
                hi = mid
        return best


# ---------------------------------------------------------------------------
# Unified Dark-Mode Color Role Remapper
# ---------------------------------------------------------------------------

@lru_cache(maxsize=8192)
def _map_color_cached(
    r: float,
    g: float,
    b: float,
    role: ColorRole,
    theme: Theme,
    target_surf: RGB,
    on_dark_orig_surface: bool,
) -> RGB:
    Y_in = wcag_luminance((r, g, b))
    L_in, C_in, h_in = rgb_to_oklch_scalar((r, g, b))
    is_neutral = C_in < 0.032

    if role == "border":
        if is_neutral:
            if Y_in < 0.35:
                return theme.border
            # Light divider lines on white -> subtle muted border slightly darker/lighter
            return lerp_oklab(theme.bg, theme.border, 0.75)
        # Chromatic rules (gold, blue, green dividers): keep hue, comfortable muted lightness.
        # Keep dark chromatic borders/bars (e.g., #1F2A5A navy) calm rather than boosting to glowing pastel.
        if L_in < 0.45:
            L_out = max(0.42, min(0.56, L_in + 0.16))
        else:
            L_out = max(0.64, min(0.75, 0.70 + 0.10 * (0.55 - L_in)))
        C_out = min(C_in, 0.10)
        return oklch_to_rgb_scalar(L_out, C_out, h_in)

    if role == "surface":
        is_neutral_surface = C_in < (0.018 if Y_in >= 0.85 else 0.012)
        # Dark container (e.g. #1B2A4A banner) stays dark in theme harmony
        if Y_in < 0.10:
            if is_neutral_surface:
                return lerp_oklab(theme.bg, theme.surface_card, 0.55)
            L_out = max(0.22, min(0.30, L_in))
            C_out = min(C_in, 0.09)
            return oklch_to_rgb_scalar(L_out, C_out, h_in)

        # Light pastel or white-ish card/zebra surface (Y_in >= 0.55)
        if Y_in >= 0.55:
            if is_neutral_surface:
                # Continuous monotonic ramp from theme.bg (pure white L_in=1.0)
                # up to elevated surface (L_in <= 0.88), preserving zebra rows & card tiers
                t = max(0.0, min(1.0, (1.0 - L_in) / 0.12)) ** 0.75
                max_elev = lerp_oklab(theme.surface_card, theme.border, 0.30)
                return lerp_oklab(theme.bg, max_elev, t)
            # Tinted pastel surfaces (preserve hue and subtle lightness difference across two-tone rows)
            tint_shift = 0.04 * max(0.0, min(1.0, (L_in - 0.88) / 0.10))
            L_tinted = theme.surface_tinted_L - tint_shift
            return oklch_to_rgb_scalar(L_tinted, min(max(C_in * 1.4, C_in), 0.045), h_in)

        # Mid-tone colored box fill (0.10 <= Y < 0.55)
        if is_neutral_surface:
            return lerp_oklab(theme.surface_card, theme.border, 0.4)
        L_out = max(0.24, min(0.36, 0.30 + 0.12 * (L_in - 0.5)))
        return oklch_to_rgb_scalar(L_out, min(C_in, 0.085), h_in)

    # role == "text" (BT...ET, outlined vector glyphs, small shapes)
    if is_neutral:
        if L_in <= 0.32:
            # Dark body text (#000000 .. #333333) -> warm ivory .. secondary ink
            t = L_in / 0.32
            mapped = lerp_oklab(theme.primary_ink, theme.secondary_ink, t)
            return ensure_contrast(mapped, target_surf, 7.0, theme.primary_ink)
        if L_in <= 0.68:
            # Muted gray text (#444444 .. #999999)
            t = (L_in - 0.32) / 0.36
            mapped = lerp_oklab(theme.secondary_ink, theme.muted_ink, t)
            return ensure_contrast(mapped, target_surf, 5.5, theme.primary_ink)
        # Light/white neutral text (L_in > 0.68)
        if on_dark_orig_surface:
            # White text inside a dark banner or over a dark photo -> soft ivory
            return ensure_contrast(theme.primary_ink, target_surf, 7.0, theme.primary_ink)
        # White text on an originally white surface (hidden spacer / anti-copy text): keep hidden
        return target_surf

    # Chromatic text / glyph / accent
    if on_dark_orig_surface and L_in >= 0.72:
        # Already light colored text on dark banner (e.g. #FFFF00 yellow subtitle)
        L_out = max(0.76, min(0.87, L_in * 0.90))
        C_out = min(C_in, 0.125)
        cand = oklch_to_rgb_scalar(L_out, C_out, h_in)
        return ensure_contrast(cand, target_surf, 6.0, theme.primary_ink)

    # Colored text originally on light background (red, navy, olive, purple, blue)
    L_out = max(0.71, min(0.77, 0.73 + 0.06 * (0.55 - L_in)))
    C_out = min(C_in, theme.chroma_cap)
    cand = oklch_to_rgb_scalar(L_out, C_out, h_in)
    return ensure_contrast(cand, target_surf, 6.0, theme.primary_ink)


def map_color(
    rgb: RGB,
    role: ColorRole,
    theme: Theme,
    surf_mapped: Optional[RGB] = None,
    surf_orig_Y: float = 1.0,
) -> RGB:
    """Map an original sRGB color into the eye-comfort dark theme by semantic role."""
    r = max(0.0, min(1.0, float(rgb[0])))
    g = max(0.0, min(1.0, float(rgb[1])))
    b = max(0.0, min(1.0, float(rgb[2])))
    if role == "text":
        ts = surf_mapped if surf_mapped is not None else theme.bg
        target_surf: RGB = (float(ts[0]), float(ts[1]), float(ts[2]))
        on_dark = surf_orig_Y < 0.35
    else:
        target_surf = theme.bg
        on_dark = False
    return _map_color_cached(r, g, b, role, theme, target_surf, on_dark)


# ---------------------------------------------------------------------------
# Precomputed Vectorized 3D LUT for Raster Scans / Light-Bg Diagrams
# ---------------------------------------------------------------------------

@lru_cache(maxsize=8)
def build_raster_lut(theme_name: str, size: int = 33) -> np.ndarray:
    """Build a (size, size, size, 3) float32 sRGB LUT mapping paper/scans into dark mode."""
    theme = get_theme(theme_name)
    grid = np.linspace(0.0, 1.0, size, dtype=np.float32)
    rr, gg, bb = np.meshgrid(grid, grid, grid, indexing="ij")
    srgb = np.stack([rr, gg, bb], axis=-1).reshape(-1, 3)

    lab_in = srgb_to_oklab(srgb)
    L_in = lab_in[:, 0]
    a_in = lab_in[:, 1]
    b_in = lab_in[:, 2]
    C_in = np.hypot(a_in, b_in)
    h_in = np.arctan2(b_in, a_in)

    bg_lab = srgb_to_oklab(np.array(theme.bg, dtype=np.float32))
    ink_lab = srgb_to_oklab(np.array(theme.primary_ink, dtype=np.float32))

    # Smooth monotonic lightness curve:
    # - Near-white paper (L_in >= 0.90) settles softly to bg_lab[0]
    # - Deep ink (L_in <= 0.16) rises cleanly to ink_lab[0] (zero halation)
    t_paper = np.clip((L_in - 0.16) / (0.92 - 0.16), 0.0, 1.0)
    # Mild S-curve so antialiased Nastaliq edges stay sharp and paper stays dark
    t_smooth = t_paper * t_paper * (3.0 - 2.0 * t_paper)
    L_out = ink_lab[0] * (1.0 - t_smooth) + bg_lab[0] * t_smooth

    # Smoothly pull neutral & mildly yellowed paper pixels toward theme's neutral tint
    neutral_weight = np.clip(1.0 - (C_in - 0.025) / 0.030, 0.0, 1.0)
    paper_cast_weight = np.clip((L_in - 0.78) / 0.14, 0.0, 1.0) * (1.0 - np.clip((C_in - 0.05) / 0.08, 0.0, 1.0))
    chroma_suppress = np.maximum(neutral_weight, paper_cast_weight)
    C_clamped = np.minimum(C_in, theme.chroma_cap) * (1.0 - chroma_suppress)

    # Chromatic pixels keep their hue, boosted softly out of muddy darkness unless near-white pastel bg
    L_chrom = np.clip(0.75 + 0.15 * (0.55 - L_in), 0.68, 0.82)
    pastel_bg_fade = np.clip((L_in - 0.84) / 0.12, 0.0, 1.0)
    chrom_weight = np.clip((C_in - 0.035) / 0.045, 0.0, 1.0) * (1.0 - pastel_bg_fade) * (1.0 - chroma_suppress)
    L_final = L_out * (1.0 - chrom_weight) + L_chrom * chrom_weight

    # Blend neutral theme tint with suppressed-chroma tint
    neutral_a = ink_lab[1] * (1.0 - t_smooth) + bg_lab[1] * t_smooth
    neutral_b = ink_lab[2] * (1.0 - t_smooth) + bg_lab[2] * t_smooth

    a_out = neutral_a * chroma_suppress + C_clamped * np.cos(h_in) * (1.0 - chroma_suppress)
    b_out = neutral_b * chroma_suppress + C_clamped * np.sin(h_in) * (1.0 - chroma_suppress)

    lab_out = np.stack([L_final, a_out, b_out], axis=-1)
    srgb_out = oklab_to_srgb_gamut(lab_out, iters=12).astype(np.float32)
    return srgb_out.reshape(size, size, size, 3)


def _apply_lut_chunk(rgb_chunk: np.ndarray, lut: np.ndarray) -> np.ndarray:
    S = lut.shape[0]
    img = np.clip(rgb_chunk, 0.0, 1.0) * (S - 1)
    i0 = np.clip(np.floor(img).astype(np.int32), 0, S - 2)
    f = img - i0
    i1 = i0 + 1

    r0, g0, b0 = i0[..., 0], i0[..., 1], i0[..., 2]
    r1, g1, b1 = i1[..., 0], i1[..., 1], i1[..., 2]
    fr, fg, fb = f[..., 0:1], f[..., 1:2], f[..., 2:3]

    c000 = lut[r0, g0, b0]
    c001 = lut[r0, g0, b1]
    c010 = lut[r0, g1, b0]
    c011 = lut[r0, g1, b1]
    c100 = lut[r1, g0, b0]
    c101 = lut[r1, g0, b1]
    c110 = lut[r1, g1, b0]
    c111 = lut[r1, g1, b1]

    c00 = c000 * (1.0 - fb) + c001 * fb
    c01 = c010 * (1.0 - fb) + c011 * fb
    c10 = c100 * (1.0 - fb) + c101 * fb
    c11 = c110 * (1.0 - fb) + c111 * fb

    c0 = c00 * (1.0 - fg) + c01 * fg
    c1 = c10 * (1.0 - fg) + c11 * fg
    return np.clip(c0 * (1.0 - fr) + c1 * fr, 0.0, 1.0)


def apply_lut(rgb_img: np.ndarray, lut: np.ndarray, strip_rows: int = 128) -> np.ndarray:
    """Apply a (S, S, S, 3) float32 3D LUT in bounded memory row strips to an (H, W, 3) image."""
    h = rgb_img.shape[0]
    if h <= strip_rows:
        return _apply_lut_chunk(rgb_img, lut)
    out = np.empty_like(rgb_img, dtype=np.float32)
    for y0 in range(0, h, strip_rows):
        y1 = min(h, y0 + strip_rows)
        out[y0:y1] = _apply_lut_chunk(rgb_img[y0:y1], lut)
    return out
