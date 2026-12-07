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


def adapt_scan_or_diagram_pil(pil_img: Image.Image, theme: Theme, is_scan_like: bool = False) -> Image.Image:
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
    if is_scan_like or (min(w, h) >= 700 and w * h <= 16_000_000):
        rgb_pil = _normalize_scan_paper_rgb(rgb_pil)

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
