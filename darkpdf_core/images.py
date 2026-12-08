"""Image XObject & scanned-page classification and dark-mode adaptation."""

from __future__ import annotations

import io
import zlib
from functools import lru_cache
from typing import Literal, Optional, Tuple

import numpy as np
import pikepdf
from PIL import Image, ImageFilter

from .colors import Theme, build_raster_lut, srgb_to_linear

ImageKind = Literal["watermark", "scan_or_diagram", "already_dark", "photo"]


def _luma_709(rgb: np.ndarray) -> np.ndarray:
    """Compute Rec.709 gamma luma for (..., 3) float32 array in [0, 1]."""
    return 0.2126 * rgb[..., 0] + 0.7152 * rgb[..., 1] + 0.0722 * rgb[..., 2]


def _wcag_y_array(rgb: np.ndarray) -> np.ndarray:
    """Compute WCAG linear relative luminance Y_wcag for (..., 3) sRGB array in [0, 1]."""
    lin = srgb_to_linear(rgb)
    return 0.2126 * lin[..., 0] + 0.7152 * lin[..., 1] + 0.0722 * lin[..., 2]


def _resized_rgba_sample(pil_img: Image.Image, max_dim: int = 256) -> np.ndarray:
    """Downsample PIL image before converting to float32 RGBA to avoid multi-hundred-MB spikes."""
    w, h = pil_img.size
    if w <= 0 or h <= 0:
        return np.zeros((1, 1, 4), dtype=np.float32)
    step = max(1, max(w, h) // max_dim)
    if step > 1:
        nw = max(1, w // step)
        nh = max(1, h // step)
        small_pil = pil_img.resize((nw, nh), Image.Resampling.NEAREST)
    else:
        small_pil = pil_img
    return np.asarray(small_pil.convert("RGBA"), dtype=np.float32) / 255.0


@lru_cache(maxsize=8)
def _build_pil_lut(theme_name: str) -> ImageFilter.Color3DLUT:
    """Build C-accelerated Pillow 3D LUT matching build_raster_lut(theme_name)."""
    lut = build_raster_lut(theme_name)
    # PIL Color3DLUT traverses R outer, G middle, B inner -> transpose (2, 1, 0, 3) matches apply_lut
    table = np.transpose(lut, (2, 1, 0, 3)).reshape(-1).tolist()
    return ImageFilter.Color3DLUT(lut.shape[0], table)


def estimate_mean_luminance(pil_img: Image.Image) -> float:
    """Estimate mean perceptual sRGB luma [0, 1] of visible pixels (composited on white)."""
    small = _resized_rgba_sample(pil_img, 128)
    alpha = small[..., 3:4]
    comp = small[..., :3] * alpha + (1.0 - alpha)
    return float(np.mean(_luma_709(comp)))


def classify_pil_image(
    pil_img: Image.Image,
    is_watermark_hint: bool = False,
    container_orig_Y: float = 1.0,
) -> Tuple[ImageKind, float]:
    """Classify an image as watermark, scan_or_diagram, already_dark, or photo; returns (kind, mean_Y_wcag)."""
    small = _resized_rgba_sample(pil_img, 256)
    rgb = small[..., :3]
    alpha = small[..., 3]
    vis_mask = alpha > 0.08
    trans_frac = float(np.mean(~vis_mask))

    if not np.any(vis_mask):
        return ("photo", 1.0)

    vis_rgb = rgb[vis_mask]
    luma_vis = _luma_709(vis_rgb)
    mean_luma = float(np.mean(luma_vis))
    mean_y_wcag = float(np.mean(_wcag_y_array(vis_rgb)))

    if is_watermark_hint:
        return ("watermark", mean_y_wcag)

    # Transparency-aware handling for equations, signatures, and icons
    if trans_frac >= 0.15:
        if container_orig_Y < 0.35 and mean_luma >= 0.65:
            # White/light logo or icon placed over a dark container: keep light
            return ("photo", mean_y_wcag)
        if container_orig_Y >= 0.35 and mean_luma <= 0.45:
            # Dark-ink transparent diagram / signature / MathType equation on light page
            return ("scan_or_diagram", mean_y_wcag)

    # Border sampling (outer 8% frame)
    sh, sw = small.shape[:2]
    bh = max(1, sh // 12)
    bw = max(1, sw // 12)
    border_mask = np.zeros((sh, sw), dtype=bool)
    border_mask[:bh, :] = True
    border_mask[-bh:, :] = True
    border_mask[:, :bw] = True
    border_mask[:, -bw:] = True
    border_vis = border_mask & vis_mask
    border_luma = float(np.median(_luma_709(rgb[border_vis]))) if np.any(border_vis) else mean_luma

    # Scanner-lid dark margin framing white paper interior -> still a light-paper scan
    if trans_frac < 0.15 and border_luma < 0.25 and sh >= 16 and sw >= 16:
        ibh = max(1, sh // 8)
        ibw = max(1, sw // 8)
        int_vis = vis_mask[ibh:-ibh, ibw:-ibw]
        if np.any(int_vis):
            int_rgb = rgb[ibh:-ibh, ibw:-ibw][int_vis]
            int_luma = _luma_709(int_rgb)
            int_sat = np.max(int_rgb, axis=-1) - np.min(int_rgb, axis=-1)
            int_white = float(np.mean((int_luma > 0.80) & (int_sat < 0.15)))
            int_q = np.clip((int_rgb * 15.0).round(), 0, 15).astype(np.uint8)
            int_packed = (int_q[:, 0].astype(np.int32) << 8) | (int_q[:, 1].astype(np.int32) << 4) | int_q[:, 2].astype(np.int32)
            if int_white >= 0.50 and int(np.unique(int_packed).size) <= 180:
                return ("scan_or_diagram", mean_y_wcag)

    # Guard already-dark opaque graphics or dark-mode scans (only when mostly opaque)
    if trans_frac < 0.15 and border_luma < 0.22 and mean_luma < 0.30:
        return ("already_dark", mean_y_wcag)

    sat_vis = np.max(vis_rgb, axis=-1) - np.min(vis_rgb, axis=-1)
    white_frac = float(np.mean((luma_vis > 0.82) & (sat_vis < 0.14)))
    paper_frac = float(np.mean((luma_vis > 0.66) & (sat_vis < 0.18)))
    dark_ink_frac = float(np.mean((luma_vis < 0.38) & (sat_vis < 0.22)))

    # Quantized unique color count (16 levels per channel)
    quant = np.clip((vis_rgb * 15.0).round(), 0, 15).astype(np.uint8)
    packed = (quant[:, 0].astype(np.int32) << 8) | (quant[:, 1].astype(np.int32) << 4) | quant[:, 2].astype(np.int32)
    unique_q = int(np.unique(packed).size)

    effective_light_frac = trans_frac + (1.0 - trans_frac) * white_frac
    if (
        (white_frac >= 0.55 and unique_q <= 180)
        or (white_frac >= 0.45 and border_luma >= 0.78 and (white_frac + dark_ink_frac) >= 0.72)
        or (paper_frac >= 0.65 and border_luma >= 0.72 and unique_q <= 80 and (paper_frac + dark_ink_frac) >= 0.78)
        or (
            container_orig_Y >= 0.35
            and trans_frac >= 0.10
            and effective_light_frac >= 0.48
            and unique_q <= 180
            and dark_ink_frac >= 0.015
        )
    ):
        return ("scan_or_diagram", mean_y_wcag)

    return ("photo", mean_y_wcag)


def adapt_watermark_pil(pil_img: Image.Image, theme: Theme, alpha_scale: float = 1.0) -> Image.Image:
    """Convert watermark image to a halo-free low-contrast alpha mask in theme.watermark_tint."""
    rgba = np.asarray(pil_img.convert("RGBA"), dtype=np.float32) / 255.0
    rgb = rgba[..., :3]
    alpha = rgba[..., 3]
    luma = _luma_709(rgb)

    vis = alpha > 0.04
    if np.any(vis):
        white_interior_frac = float(np.mean(luma[vis] > 0.85))
    else:
        white_interior_frac = 0.0

    if white_interior_frac >= 0.25:
        # White-backed stamp ring: derive ink strength from darkness so white becomes transparent
        ink = np.clip((1.0 - luma) * 1.15, 0.0, 1.0) * alpha
    else:
        # Transparent-background light/monochrome watermark
        ink = alpha

    ink = np.clip(ink * alpha_scale, 0.0, 1.0)

    h, w = alpha.shape
    out = np.empty((h, w, 4), dtype=np.uint8)
    out[..., 0] = int(round(theme.watermark_tint[0] * 255))
    out[..., 1] = int(round(theme.watermark_tint[1] * 255))
    out[..., 2] = int(round(theme.watermark_tint[2] * 255))
    out[..., 3] = np.clip(np.round(ink * 255.0), 0, 255).astype(np.uint8)
    return Image.fromarray(out, mode="RGBA")


def _normalize_scan_paper_rgb(pil_rgb: Image.Image) -> Image.Image:
    """Gently flatten uneven paper illumination on camera/scanner pages in bounded memory."""
    w, h = pil_rgb.size
    sample_rgb = _resized_rgba_sample(pil_rgb, 320)[..., :3]
    sample_luma = _luma_709(sample_rgb)
    bright = sample_luma[sample_luma > 0.65]
    if bright.size < 64 or float(np.std(bright)) <= 0.045:
        return pil_rgb

    scale = max(1, min(h, w) // 320)
    small_pil = pil_rgb.resize((max(8, w // scale), max(8, h // scale)), Image.Resampling.BILINEAR)
    paper_est = small_pil.filter(ImageFilter.MaxFilter(size=9)).filter(ImageFilter.GaussianBlur(radius=6))
    paper_full_pil = paper_est.resize((w, h), Image.Resampling.BILINEAR)

    rgb_arr = np.asarray(pil_rgb, dtype=np.uint8)
    paper_arr = np.asarray(paper_full_pil, dtype=np.uint8)
    out = np.empty((h, w, 3), dtype=np.uint8)
    strip_rows = 256
    for y0 in range(0, h, strip_rows):
        y1 = min(h, y0 + strip_rows)
        chunk = rgb_arr[y0:y1].astype(np.float32) / 255.0
        p_chunk = np.maximum(paper_arr[y0:y1].astype(np.float32) / 255.0, 0.48)
        luma = _luma_709(chunk)
        weight = np.clip((luma - 0.45) / 0.35, 0.0, 1.0)[..., None]
        gain = np.clip(0.95 / p_chunk, 0.72, 1.28)
        corrected = np.clip(chunk * (1.0 - weight + weight * gain), 0.0, 1.0)
        out[y0:y1] = np.clip(np.round(corrected * 255.0), 0, 255).astype(np.uint8)
    return Image.fromarray(out, mode="RGB")


def _clean_scan_dark_margins(pil_rgb: Image.Image) -> Image.Image:
    """Clean black scanner-lid fringes in outer <= 3.5% margins when interior is bright paper."""
    w, h = pil_rgb.size
    if min(w, h) < 200:
        return pil_rgb
    sample = _resized_rgba_sample(pil_rgb, 320)[..., :3]
    sh, sw = sample.shape[:2]
    if min(sh, sw) < 32:
        return pil_rgb

    s_luma = _luma_709(sample)
    s_sat = np.max(sample, axis=-1) - np.min(sample, axis=-1)

    def check_edge(out_slice: tuple, in_slice: tuple) -> Optional[np.ndarray]:
        ol = s_luma[out_slice]
        il = s_luma[in_slice]
        isat = s_sat[in_slice]
        if ol.size == 0 or il.size == 0:
            return None
        if float(np.median(ol)) < 0.28 and float(np.median(il)) > 0.72 and float(np.median(isat)) < 0.14:
            p_rgb = np.median(sample[in_slice], axis=(0, 1))
            return np.clip(np.round(p_rgb * 255.0), 0, 255).astype(np.float32)
        return None

    dy_out = max(2, int(round(0.035 * sh)))
    dy_in0 = max(dy_out + 1, int(round(0.045 * sh)))
    dy_in1 = max(dy_in0 + 2, int(round(0.11 * sh)))
    dx_out = max(2, int(round(0.035 * sw)))
    dx_in0 = max(dx_out + 1, int(round(0.045 * sw)))
    dx_in1 = max(dx_in0 + 2, int(round(0.11 * sw)))

    top_fill = check_edge((slice(0, dy_out), slice(None)), (slice(dy_in0, dy_in1), slice(dx_in0, -dx_in0 or None)))
    bot_fill = check_edge((slice(sh - dy_out, sh), slice(None)), (slice(sh - dy_in1, sh - dy_in0), slice(dx_in0, -dx_in0 or None)))
    left_fill = check_edge((slice(None), slice(0, dx_out)), (slice(dy_in0, -dy_in0 or None), slice(dx_in0, dx_in1)))
    right_fill = check_edge((slice(None), slice(sw - dx_out, sw)), (slice(dy_in0, -dy_in0 or None), slice(sw - dx_in1, sw - dx_in0)))

    if top_fill is None and bot_fill is None and left_fill is None and right_fill is None:
        return pil_rgb

    src = np.asarray(pil_rgb, dtype=np.uint8)
    out = src.copy()
    strip_rows = 256
    my = max(2, int(round(0.035 * h)))
    mx = max(2, int(round(0.035 * w)))
    fy = max(1, int(round(0.006 * h)))
    fx = max(1, int(round(0.006 * w)))

    def clean_strip(y0: int, y1: int) -> None:
        chunk = out[y0:y1].astype(np.float32)
        cluma = (0.2126 * chunk[..., 0] + 0.7152 * chunk[..., 1] + 0.0722 * chunk[..., 2]) / 255.0
        dark = cluma < 0.35

        if top_fill is not None and y0 < my:
            ey = min(y1, my) - y0
            ys = np.arange(y0, y0 + ey, dtype=np.float32)[:, None]
            alpha = np.where(ys < (my - fy), 1.0, np.clip((my - ys) / max(1.0, float(fy)), 0.0, 1.0))[..., None]
            m = dark[:ey, :, None]
            chunk[:ey] = np.where(m, chunk[:ey] * (1.0 - alpha) + top_fill * alpha, chunk[:ey])
        if bot_fill is not None and y1 > (h - my):
            sy = max(0, (h - my) - y0)
            ys = np.arange(y0 + sy, y1, dtype=np.float32)[:, None]
            alpha = np.where(ys >= (h - my + fy), 1.0, np.clip((ys - (h - my)) / max(1.0, float(fy)), 0.0, 1.0))[..., None]
            m = dark[sy:, :, None]
            chunk[sy:] = np.where(m, chunk[sy:] * (1.0 - alpha) + bot_fill * alpha, chunk[sy:])
        if left_fill is not None:
            xs = np.arange(0, mx, dtype=np.float32)[None, :]
            alpha = np.where(xs < (mx - fx), 1.0, np.clip((mx - xs) / max(1.0, float(fx)), 0.0, 1.0))[..., None]
            m = dark[:, :mx, None]
            chunk[:, :mx] = np.where(m, chunk[:, :mx] * (1.0 - alpha) + left_fill * alpha, chunk[:, :mx])
        if right_fill is not None:
            xs = np.arange(w - mx, w, dtype=np.float32)[None, :]
            alpha = np.where(xs >= (w - mx + fx), 1.0, np.clip((xs - (w - mx)) / max(1.0, float(fx)), 0.0, 1.0))[..., None]
            m = dark[:, w - mx:, None]
            chunk[:, w - mx:] = np.where(m, chunk[:, w - mx:] * (1.0 - alpha) + right_fill * alpha, chunk[:, w - mx:])

        out[y0:y1] = np.clip(np.round(chunk), 0, 255).astype(np.uint8)

    for y0 in range(0, h, strip_rows):
        y1 = min(h, y0 + strip_rows)
        if (left_fill is not None) or (right_fill is not None) or (top_fill is not None and y0 < my) or (bot_fill is not None and y1 > (h - my)):
            clean_strip(y0, y1)
    return Image.fromarray(out, mode="RGB")


def _boost_faded_scan_contrast(pil_rgb: Image.Image) -> Image.Image:
    """Gently lift washed-out monochrome scan ink via a C-speed 256-entry point LUT."""
    sample = _resized_rgba_sample(pil_rgb, 320)[..., :3]
    sh, sw = sample.shape[:2]
    if min(sh, sw) < 32:
        return pil_rgb
    my = max(1, int(round(0.04 * sh)))
    mx = max(1, int(round(0.04 * sw)))
    interior = sample[my:-my, mx:-mx]
    if interior.size == 0:
        return pil_rgb

    luma = _luma_709(interior)
    sat = np.max(interior, axis=-1) - np.min(interior, axis=-1)
    paper_p85 = float(np.percentile(luma, 85))
    sat_p92 = float(np.percentile(sat, 92))
    dark_frac = float(np.mean(luma < 0.50))
    ink_p02 = float(np.percentile(luma, 2))

    if not (paper_p85 >= 0.72 and sat_p92 < 0.14 and dark_frac >= 0.015 and 0.18 <= ink_p02 <= 0.42):
        return pil_rgb

    gain = min(1.60, (0.95 - 0.04) / max(0.25, paper_p85 - ink_p02 + 0.03))
    if gain <= 1.05:
        return pil_rgb

    x = np.arange(256, dtype=np.float32) / 255.0
    y = np.clip(0.95 - gain * (paper_p85 - x), 0.0, 1.0)
    lut_1d = np.clip(np.round(y * 255.0), 0, 255).astype(np.uint8).tolist()
    return pil_rgb.point(lut_1d * 3)


def adapt_scan_or_diagram_pil(
    pil_img: Image.Image,
    theme: Theme,
    is_scan_like: bool = False,
    enhance_scan: bool = False,
) -> Image.Image:
    """Map light-background scan or diagram into dark theme via C 3D LUT while keeping alpha."""
    has_alpha = pil_img.mode in ("RGBA", "LA") or ("transparency" in pil_img.info)
    alpha_band: Optional[Image.Image] = None
    if has_alpha:
        rgba_pil = pil_img if pil_img.mode == "RGBA" else pil_img.convert("RGBA")
        cand_alpha = rgba_pil.getchannel("A")
        if cand_alpha.getextrema()[0] <= 253:
            alpha_band = cand_alpha
        rgb_pil = rgba_pil.convert("RGB")
    else:
        rgb_pil = pil_img if pil_img.mode == "RGB" else pil_img.convert("RGB")

    w, h = rgb_pil.size
    if enhance_scan and is_scan_like and w * h <= 24_000_000:
        rgb_pil = _clean_scan_dark_margins(rgb_pil)
    if is_scan_like or (min(w, h) >= 700 and w * h <= 16_000_000):
        rgb_pil = _normalize_scan_paper_rgb(rgb_pil)
    if enhance_scan and is_scan_like and w * h <= 24_000_000:
        rgb_pil = _boost_faded_scan_contrast(rgb_pil)

    out_rgb = rgb_pil.filter(_build_pil_lut(theme.name))

    if alpha_band is not None:
        out_rgba = out_rgb.convert("RGBA")
        out_rgba.putalpha(alpha_band)
        return out_rgba

    if min(w, h) >= 900 and w * h <= 12_000_000:
        # Subtle edge clarity for thin scanned Nastaliq dots/harakaat without bright edge overshoot
        mapped = np.asarray(out_rgb, dtype=np.float32) / 255.0
        sharpened = out_rgb.filter(ImageFilter.UnsharpMask(radius=0.7, percent=25, threshold=4))
        sh_arr = np.asarray(sharpened, dtype=np.float32) / 255.0
        max_allowed = np.maximum(mapped, np.array(theme.primary_ink, dtype=np.float32))
        sh_arr = np.minimum(sh_arr, max_allowed)
        out_rgb = Image.fromarray(np.clip(np.round(sh_arr * 255.0), 0, 255).astype(np.uint8), mode="RGB")
    return out_rgb


def adapt_photo_pil(pil_img: Image.Image, max_luma: float = 0.90) -> Image.Image:
    """Preserve natural photo/logo hues while gently compressing blinding white highlights."""
    has_alpha = pil_img.mode in ("RGBA", "LA") or ("transparency" in pil_img.info)
    alpha_band: Optional[Image.Image] = None
    if has_alpha:
        rgba_pil = pil_img if pil_img.mode == "RGBA" else pil_img.convert("RGBA")
        cand_alpha = rgba_pil.getchannel("A")
        if cand_alpha.getextrema()[0] <= 253:
            alpha_band = cand_alpha
        rgb_pil = rgba_pil.convert("RGB")
    else:
        rgb_pil = pil_img if pil_img.mode == "RGB" else pil_img.convert("RGB")

    src = np.asarray(rgb_pil, dtype=np.uint8)
    h, w = src.shape[:2]
    out = np.empty((h, w, 3), dtype=np.uint8)
    knee = 0.80
    strip_rows = 512
    for y0 in range(0, h, strip_rows):
        y1 = min(h, y0 + strip_rows)
        chunk = src[y0:y1].astype(np.float32) / 255.0
        luma = _luma_709(chunk)
        over = luma > knee
        if np.any(over):
            t = (luma[over] - knee) / (1.0 - knee)
            target_l = knee + (max_luma - knee) * (1.0 - np.power(1.0 - np.clip(t, 0.0, 1.0), 1.6))
            scale = target_l / np.maximum(luma[over], 1e-5)
            chunk[over] = np.clip(chunk[over] * scale[:, None], 0.0, 1.0)
            out[y0:y1] = np.clip(np.round(chunk * 255.0), 0, 255).astype(np.uint8)
        else:
            out[y0:y1] = src[y0:y1]

    out_rgb = Image.fromarray(out, mode="RGB")
    if alpha_band is not None:
        out_rgba = out_rgb.convert("RGBA")
        out_rgba.putalpha(alpha_band)
        return out_rgba
    return out_rgb


def has_bright_glare(pil_img: Image.Image) -> bool:
    """Return True if a photo/diagram contains bright highlights likely to glare on dark pages."""
    small = _resized_rgba_sample(pil_img, 128)
    vis = small[..., 3] > 0.08
    if not np.any(vis):
        return False
    luma = _luma_709(small[..., :3][vis])
    return bool(float(np.mean(luma > 0.90)) >= 0.15 or float(np.max(luma)) > 0.94)


def make_pdf_image_xobject(
    pdf: pikepdf.Pdf,
    pil_img: Image.Image,
    prefer_jpeg: bool = False,
    jpeg_quality: int = 90,
) -> pikepdf.Stream:
    """Encode a PIL RGB or RGBA image as a PDF Image XObject (with /SMask when alpha present)."""
    has_alpha = pil_img.mode == "RGBA"
    if has_alpha:
        rgb_pil = pil_img.convert("RGB")
        alpha_pil = pil_img.getchannel("A")
        alpha_bytes = zlib.compress(alpha_pil.tobytes(), level=6)
        smask = pdf.make_stream(alpha_bytes)
        smask[pikepdf.Name.Type] = pikepdf.Name.XObject
        smask[pikepdf.Name.Subtype] = pikepdf.Name.Image
        smask[pikepdf.Name.Width] = pil_img.width
        smask[pikepdf.Name.Height] = pil_img.height
        smask[pikepdf.Name.ColorSpace] = pikepdf.Name.DeviceGray
        smask[pikepdf.Name.BitsPerComponent] = 8
        smask[pikepdf.Name.Filter] = pikepdf.Name.FlateDecode
    else:
        rgb_pil = pil_img.convert("RGB")
        smask = None

    if prefer_jpeg and not has_alpha:
        buf = io.BytesIO()
        rgb_pil.save(buf, format="JPEG", quality=jpeg_quality, subsampling=0, optimize=True)
        img_stream = pdf.make_stream(buf.getvalue())
        img_stream[pikepdf.Name.Filter] = pikepdf.Name.DCTDecode
    else:
        raw_bytes = zlib.compress(rgb_pil.tobytes(), level=6)
        img_stream = pdf.make_stream(raw_bytes)
        img_stream[pikepdf.Name.Filter] = pikepdf.Name.FlateDecode

    img_stream[pikepdf.Name.Type] = pikepdf.Name.XObject
    img_stream[pikepdf.Name.Subtype] = pikepdf.Name.Image
    img_stream[pikepdf.Name.Width] = pil_img.width
    img_stream[pikepdf.Name.Height] = pil_img.height
    img_stream[pikepdf.Name.ColorSpace] = pikepdf.Name.DeviceRGB
    img_stream[pikepdf.Name.BitsPerComponent] = 8
    if smask is not None:
        img_stream[pikepdf.Name.SMask] = pdf.make_indirect(smask)
    return img_stream
