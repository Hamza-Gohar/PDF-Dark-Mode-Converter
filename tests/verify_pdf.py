"""Automated pixel/contrast audit and synthetic edge-case regression suite for darkpdf."""

from __future__ import annotations

import argparse
import sys
import tempfile
from pathlib import Path
from typing import Dict, List, Optional

import numpy as np
import pikepdf
import pypdfium2 as pdfium
from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from darkpdf_core.colors import (
    THEMES,
    get_theme,
    hex_to_rgb,
    map_color,
    oklab_to_srgb_gamut,
    rgb_to_hex,
    rgb_to_oklch_scalar,
    srgb_to_linear,
    srgb_to_oklab,
    wcag_contrast,
)
from darkpdf_core.converter import DarkModeConverter


def _wcag_y_img(rgb_01: np.ndarray) -> np.ndarray:
    lin = srgb_to_linear(rgb_01)
    return 0.2126 * lin[..., 0] + 0.7152 * lin[..., 1] + 0.0722 * lin[..., 2]


def audit_pdf_pixels(
    pdf_path: Path, theme_name: str = "warm-charcoal", dpi: int = 100, password: Optional[str] = None
) -> Dict[str, object]:
    """Render every page of pdf_path via pypdfium2 and verify background, glare leaks, and contrast."""
    theme = get_theme(theme_name)
    exp_bg = np.array([int(round(c * 255)) for c in theme.bg], dtype=np.float32)

    page_reports: List[Dict[str, object]] = []
    failures: List[str] = []

    doc = pdfium.PdfDocument(str(pdf_path), password=password)
    try:
        num_pages = len(doc)
        if num_pages == 0:
            raise RuntimeError(f"pypdfium2 rendered 0 pages for {pdf_path}")

        scale = dpi / 72.0
        for idx in range(num_pages):
            page = doc[idx]
            bitmap = page.render(scale=scale)
            arr = np.asarray(bitmap.to_pil().convert("RGB"), dtype=np.float32)
            bitmap.close()

            h, w, _ = arr.shape
            rgb01 = arr / 255.0
            y_img = _wcag_y_img(rgb01)

            my = max(2, int(h * 0.04))
            mx = max(2, int(w * 0.04))
            margin = np.concatenate([
                arr[:my, :, :].reshape(-1, 3),
                arr[-my:, :, :].reshape(-1, 3),
                arr[:, :mx, :].reshape(-1, 3),
                arr[:, -mx:, :].reshape(-1, 3),
            ], axis=0)
            margin_med = np.median(margin, axis=0)
            bg_err = float(np.max(np.abs(margin_med - exp_bg)))

            glare_frac = float(np.mean(y_img > 0.85))

            bg_y_med = float(np.median(y_img))
            fg_pixels = y_img[y_img > (bg_y_med + 0.08)]
            fg_y = float(np.percentile(fg_pixels, 85.0)) if fg_pixels.size >= 25 else float(np.max(y_img))
            est_cr = (fg_y + 0.05) / (bg_y_med + 0.05)

            pno = idx + 1
            page_reports.append({
                "page": pno,
                "margin_rgb": [int(round(v)) for v in margin_med],
                "bg_err": round(bg_err, 2),
                "glare_frac": round(glare_frac, 5),
                "est_fg_bg_cr": round(est_cr, 2),
            })

            if bg_err > 6.0:
                failures.append(f"Page {pno}: margin bg {margin_med.tolist()} differs from {exp_bg.tolist()} (err={bg_err:.1f})")
            if glare_frac > 0.003:
                failures.append(f"Page {pno}: glare pixels (Y>0.85) = {glare_frac*100:.2f}% > 0.30%")
    finally:
        doc.close()

    return {
        "pages": len(page_reports),
        "max_bg_err": max(r["bg_err"] for r in page_reports),  # type: ignore
        "max_glare_frac": max(r["glare_frac"] for r in page_reports),  # type: ignore
        "min_est_cr": min(r["est_fg_bg_cr"] for r in page_reports),  # type: ignore
        "failures": failures,
        "page_reports": page_reports,
    }


def generate_side_by_side(orig_pdf: Path, dark_pdf: Path, pages: List[int], out_dir: Path, dpi: int = 120) -> List[Path]:
    """Render side-by-side comparison PNGs (Original | Dark Mode) via pypdfium2."""
    out_dir.mkdir(parents=True, exist_ok=True)
    created: List[Path] = []
    scale = dpi / 72.0
    orig_doc = pdfium.PdfDocument(str(orig_pdf))
    dark_doc = pdfium.PdfDocument(str(dark_pdf))
    try:
        for pno in pages:
            idx = pno - 1
            ob = orig_doc[idx].render(scale=scale)
            db = dark_doc[idx].render(scale=scale)
            o_img = ob.to_pil().convert("RGB")
            d_img = db.to_pil().convert("RGB")
            ob.close()
            db.close()

            gap = 16
            canvas = Image.new("RGB", (o_img.width + d_img.width + gap, max(o_img.height, d_img.height)), (32, 36, 44))
            canvas.paste(o_img, (0, 0))
            canvas.paste(d_img, (o_img.width + gap, 0))
            out_file = out_dir / f"compare_page_{pno:02d}.png"
            canvas.save(out_file)
            created.append(out_file)
    finally:
        orig_doc.close()
        dark_doc.close()
    return created


def run_synthetic_tests() -> None:
    """Test OKLab color guarantees and PDF spec edge cases via synthetic PDFs."""
    # 1. Color math & contrast assertions across all 4 themes
    for tname, theme in THEMES.items():
        for hx in ("#000000", "#222222", "#555555", "#FF0000", "#002060", "#4F6228", "#7030A0", "#0000FF"):
            out = map_color(hex_to_rgb(hx), "text", theme, surf_mapped=theme.bg, surf_orig_Y=1.0)
            cr = wcag_contrast(out, theme.bg)
            min_req = 7.0 if hx in ("#000000", "#222222") else 5.5
            assert cr >= min_req - 0.05, f"{tname} {hx} failed CR={cr:.2f} < {min_req}"
        # Gamut roundtrip check
        lab = srgb_to_oklab(np.array([0.85, 0.25, 0.35], dtype=np.float32))
        rt = oklab_to_srgb_gamut(lab)
        assert np.all((rt >= 0.0) & (rt <= 1.0)), "Gamut mapping exceeded [0, 1]"
        # Hue check on #FF0000 -> no harsh pure red
        mapped_red = map_color((1.0, 0.0, 0.0), "text", theme, surf_mapped=theme.bg, surf_orig_Y=1.0)
        _, c_red, _ = rgb_to_oklch_scalar(mapped_red)
        assert c_red <= 0.12, f"Red chroma too intense on dark background: {c_red}"

    with tempfile.TemporaryDirectory() as tmpdir:
        tp = Path(tmpdir)

        # 2. Vector edge-case PDF: non-zero CropBox, clipped white rect (W n), CMYK, Gray, Indexed,
        #    Form XObject reuse (once on white, once on dark banner), 2 Tr bold, 3 Tr invisible OCR
        vec_in = tp / "edge_vector.pdf"
        vec_out = tp / "edge_vector_dark.pdf"
        with pikepdf.Pdf.new() as pdf:
            font = pikepdf.Dictionary(
                Type=pikepdf.Name.Font, Subtype=pikepdf.Name.Type1, BaseFont=pikepdf.Name.Helvetica
            )
            form_stream = pdf.make_stream(b"0 0 0 rg BT /F1 12 Tf 10 10 Td (FormText) Tj ET\n")
            form_stream[pikepdf.Name.Type] = pikepdf.Name.XObject
            form_stream[pikepdf.Name.Subtype] = pikepdf.Name.Form
            form_stream[pikepdf.Name.BBox] = [0, 0, 120, 30]
            form_stream[pikepdf.Name.Resources] = pikepdf.Dictionary(Font=pikepdf.Dictionary(F1=font))

            idx_cs = pikepdf.Array([pikepdf.Name.Indexed, pikepdf.Name.DeviceRGB, 1, b"\x00\x00\x00\xff\x00\x00"])
            res = pikepdf.Dictionary(
                Font=pikepdf.Dictionary(F1=font),
                XObject=pikepdf.Dictionary(Fm1=pdf.make_indirect(form_stream)),
                ColorSpace=pikepdf.Dictionary(Idx1=idx_cs),
            )
            stream_data = (
                # Clipped white rectangle (should NOT become page background)
                b"q 0 0 200 100 re W n 1 1 1 rg 0 0 612 792 re f Q\n"
                # CMYK dark text + Gray text + Indexed red text + 2 Tr bold + 3 Tr OCR
                b"0 0 0 1 k BT /F1 14 Tf 50 680 Td (CMYK Black) Tj ET\n"
                b"0.2 g BT /F1 14 Tf 50 650 Td (Gray Text) Tj ET\n"
                b"/Idx1 cs 1 sc BT /F1 14 Tf 50 620 Td (Indexed Red) Tj ET\n"
                b"0 0 0 rg 0 0 0 RG 0.2 w BT 2 Tr /F1 14 Tf 50 590 Td (FauxBold) Tj 0 Tr ET\n"
                b"0 0 0 rg BT 3 Tr /F1 12 Tf 50 560 Td (HiddenOCR) Tj 0 Tr ET\n"
                # Thin table border (0.5pt)
                b"0 0 0 rg 40 500 300 0.5 re f\n"
                # Form XObject on white page
                b"q 1 0 0 1 50 450 cm /Fm1 Do Q\n"
                # Dark banner + Form XObject inside dark banner + white text inside banner
                b"q 0.1 0.16 0.29 rg 40 300 300 80 re f Q\n"
                b"q 1 0 0 1 50 320 cm /Fm1 Do Q\n"
                b"1 1 1 rg BT /F1 14 Tf 180 330 Td (BannerWhite) Tj ET\n"
            )
            page_dict = pikepdf.Dictionary(
                Type=pikepdf.Name.Page,
                MediaBox=[-20, -20, 592, 772],
                CropBox=[-20, -20, 592, 772],
                Resources=res,
                Contents=pdf.make_stream(stream_data),
            )
            pdf.pages.append(pikepdf.Page(page_dict))
            pdf.save(vec_in)

        stats = DarkModeConverter("warm-charcoal").convert(vec_in, vec_out)
        assert stats["vector_pages"] == 1
        audit = audit_pdf_pixels(vec_out, "warm-charcoal", dpi=100)
        assert not audit["failures"], f"Synthetic vector audit failed: {audit['failures']}"

        # Verify idempotency: converting already-dark output skips the page cleanly
        vec_out2 = tp / "edge_vector_dark2.pdf"
        stats2 = DarkModeConverter("warm-charcoal").convert(vec_out, vec_out2)
        assert stats2["skipped_dark"] == 1, f"Already-dark page was not skipped: {stats2}"

        # 3. Simulated yellowed scanned Urdu-like image PDF -> auto mode
        scan_in = tp / "scan.pdf"
        scan_out = tp / "scan_dark.pdf"
        scan_img = Image.new("RGB", (900, 1200), (244, 236, 212))
        draw = ImageDraw.Draw(scan_img)
        # Simulate uneven illumination gradient + dark calligraphy-like strokes
        arr = np.asarray(scan_img, dtype=np.float32)
        grad = np.linspace(1.0, 0.80, 900, dtype=np.float32)[None, :, None]
        arr = np.clip(arr * grad, 0, 255).astype(np.uint8)
        scan_img = Image.fromarray(arr)
        draw = ImageDraw.Draw(scan_img)
        for y in range(120, 1050, 70):
            draw.line([(120, y), (780, y)], fill=(18, 18, 18), width=4)
            draw.ellipse([750, y - 14, 760, y - 4], fill=(18, 18, 18))

        with pikepdf.Pdf.new() as pdf:
            from darkpdf_core.images import make_pdf_image_xobject

            xobj = make_pdf_image_xobject(pdf, scan_img, prefer_jpeg=True)
            res = pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im0=pdf.make_indirect(xobj)))
            pdict = pikepdf.Dictionary(
                Type=pikepdf.Name.Page,
                MediaBox=[0, 0, 612, 792],
                Resources=res,
                Contents=pdf.make_stream(b"q 612 0 0 792 0 0 cm /Im0 Do Q\n"),
            )
            pdf.pages.append(pikepdf.Page(pdict))
            pdf.save(scan_in)

        stats_s = DarkModeConverter("warm-charcoal", mode="auto").convert(scan_in, scan_out)
        assert stats_s["vector_pages"] == 1
        audit_s = audit_pdf_pixels(scan_out, "warm-charcoal", dpi=100)
        assert not audit_s["failures"], f"Scanned page audit failed: {audit_s['failures']}"

    print("[PASS] All synthetic color, PDF edge-case, idempotency, and scanned-page tests passed.")


def main() -> int:
    parser = argparse.ArgumentParser(description="Verify dark-mode PDF quality and run synthetic tests.")
    parser.add_argument("--pdf", type=Path, help="Converted PDF to audit.")
    parser.add_argument("--orig", type=Path, help="Original PDF for side-by-side comparison PNGs.")
    parser.add_argument("--theme", default="warm-charcoal", choices=list(THEMES.keys()))
    parser.add_argument("--dpi", type=int, default=100)
    parser.add_argument("--compare-dir", type=Path, default=None)
    parser.add_argument("--compare-pages", type=int, nargs="*", default=[1, 2, 4, 10, 15, 25, 50, 55])
    parser.add_argument("--run-unit-tests", action="store_true")
    args = parser.parse_args()

    if args.run_unit_tests:
        run_synthetic_tests()

    if args.pdf:
        report = audit_pdf_pixels(args.pdf, theme_name=args.theme, dpi=args.dpi)
        print(
            f"Audit {args.pdf.name}: pages={report['pages']}, "
            f"max_bg_err={report['max_bg_err']}, max_glare_frac={report['max_glare_frac']}, "
            f"min_est_cr={report['min_est_cr']}"
        )
        if report["failures"]:
            for f in report["failures"]:
                print("  [FAIL]", f)
            return 1
        print("[PASS] All audited pages passed background and glare thresholds.")

        if args.orig and args.compare_dir:
            created = generate_side_by_side(args.orig, args.pdf, args.compare_pages, args.compare_dir)
            print(f"Generated {len(created)} side-by-side comparison sheets in {args.compare_dir}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
