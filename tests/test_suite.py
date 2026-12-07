"""Comprehensive pytest suite covering PDF layouts, multilingual scripts, edge cases, encryption, and CLI."""

from __future__ import annotations

import shutil
import subprocess
import sys
import tracemalloc
from pathlib import Path

import numpy as np
import pikepdf
import pypdfium2 as pdfium
import pytest
from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from darkpdf_core.cli import EXIT_ERROR, EXIT_OK, EXIT_PASSWORD, EXIT_USAGE, main as cli_main
from darkpdf_core.colors import (
    THEMES,
    apply_lut,
    build_raster_lut,
    get_theme,
    hex_to_rgb,
    map_color,
    oklab_to_srgb_gamut,
    rgb_to_oklch_scalar,
    srgb_to_oklab,
    wcag_contrast,
)
from darkpdf_core.converter import DarkModeConverter
from darkpdf_core.images import adapt_scan_or_diagram_pil, classify_pil_image, make_pdf_image_xobject
from tests.verify_pdf import audit_pdf_pixels


def _make_font(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
    return pikepdf.Dictionary(Type=pikepdf.Name.Font, Subtype=pikepdf.Name.Type1, BaseFont=pikepdf.Name.Helvetica)


def test_themes_contrast_and_zebra_surfaces() -> None:
    for tname, theme in THEMES.items():
        for hx in ("#000000", "#222222", "#555555", "#FF0000", "#002060", "#4F6228", "#7030A0", "#0000FF"):
            out = map_color(hex_to_rgb(hx), "text", theme, surf_mapped=theme.bg, surf_orig_Y=1.0)
            cr = wcag_contrast(out, theme.bg)
            min_req = 7.0 if hx in ("#000000", "#222222") else 5.5
            assert cr >= min_req - 0.05, f"{tname} {hx} CR={cr:.2f}"

        # Red chromostereopsis safety
        red_out = map_color((1.0, 0.0, 0.0), "text", theme, surf_mapped=theme.bg, surf_orig_Y=1.0)
        _, c_red, _ = rgb_to_oklch_scalar(red_out)
        assert c_red <= 0.12

        # Zebra surface progression: #FFFFFF -> bg, #F2F2F2 -> subtle dark, #E0E0E0 -> elevated card
        w_out = map_color(hex_to_rgb("#FFFFFF"), "surface", theme)
        g1_out = map_color(hex_to_rgb("#F2F2F2"), "surface", theme)
        g2_out = map_color(hex_to_rgb("#DCDCDC"), "surface", theme)
        assert w_out == pytest.approx(theme.bg, abs=1e-3)
        assert sum(g1_out) > sum(w_out) + 0.02
        assert sum(g2_out) > sum(g1_out) + 0.02

        # Two-tone tinted header/zebra distinction (#EAF2F8 vs #D4E6F1)
        t1 = map_color(hex_to_rgb("#EAF2F8"), "surface", theme)
        t2 = map_color(hex_to_rgb("#D4E6F1"), "surface", theme)
        assert t1 != pytest.approx(t2, abs=1e-3)

    lab = srgb_to_oklab(np.array([0.85, 0.25, 0.35], dtype=np.float32))
    rt = oklab_to_srgb_gamut(lab)
    assert np.all((rt >= 0.0) & (rt <= 1.0))


def test_chunked_lut_low_memory() -> None:
    lut = build_raster_lut("warm-charcoal")
    big = np.full((2400, 1800, 3), 0.92, dtype=np.float32)
    tracemalloc.start()
    out = apply_lut(big, lut, strip_rows=128)
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    assert out.shape == big.shape
    # Chunked output peak overhead well below 150 MB (including 50 MB output buffer)
    assert peak < 150 * 1024 * 1024


def test_tables_scaled_borders_diagrams_and_white_icons(tmp_path: Path) -> None:
    inp = tmp_path / "tables_diagrams.pdf"
    out = tmp_path / "tables_diagrams_dark.pdf"
    with pikepdf.Pdf.new() as pdf:
        font = _make_font(pdf)
        res = pikepdf.Dictionary(Font=pikepdf.Dictionary(F1=font))
        stream = (
            # Zebra rows (#FFFFFF and #F2F2F2) + tinted header (#D9E2F3)
            b"q 0.85 0.89 0.95 rg 40 700 500 24 re f Q\n"
            b"q 1 1 1 rg 40 676 500 24 re f Q\n"
            b"q 0.95 0.95 0.95 rg 40 652 500 24 re f Q\n"
            # White hairline spacer rect (should NOT become gray line)
            b"q 1 1 1 rg 40 648 500 1.0 re f Q\n"
            # Scaled CTM thin stroked table grid (0.1 scale * 5 w = 0.5pt page space)
            b"q 0.1 0 0 0.1 0 0 cm 0 0 0 RG 5 w 400 6520 5000 720 re S Q\n"
            # Curved flowchart diagram stroke (Bezier circle-ish -> should stay bright ink, NOT dimmed border)
            b"q 0 0 0 RG 1.5 w 200 500 m 200 560 280 560 280 500 c 280 440 200 440 200 500 c S Q\n"
            # Dark UI banner + small white curved logo icon inside banner
            b"q 0.10 0.16 0.29 rg 40 350 400 70 re f Q\n"
            b"q 1 1 1 rg 60 370 m 60 395 85 395 85 370 c 85 345 60 345 60 370 c f Q\n"
            b"1 1 1 rg BT /F1 14 Tf 110 380 Td (Dark Banner UI) Tj ET\n"
        )
        pdf.pages.append(
            pikepdf.Page(
                pikepdf.Dictionary(
                    Type=pikepdf.Name.Page,
                    MediaBox=[0, 0, 612, 792],
                    Resources=res,
                    Contents=pdf.make_stream(stream),
                )
            )
        )
        pdf.save(inp)

    stats = DarkModeConverter("warm-charcoal").convert(inp, out)
    assert stats["vector_pages"] == 1
    audit = audit_pdf_pixels(out, "warm-charcoal", dpi=100)
    assert not audit["failures"], audit["failures"]

    # Render and verify visually via pixels: curved diagram stroke & white icon inside banner are bright!
    doc = pdfium.PdfDocument(str(out))
    arr = np.asarray(doc[0].render(scale=1.0).to_pil().convert("RGB"))
    doc.close()
    # Curved diagram stroke around x=200..280, y=792-545..792-455 -> bright pixels (>140)
    diag_crop = arr[240:340, 190:290]
    assert np.max(diag_crop) > 160, "Curved diagram stroke was wrongly dimmed!"
    # White curved icon inside dark banner around x=60..85, y=792-395..792-360
    icon_crop = arr[395:435, 55:90]
    assert np.max(icon_crop) > 190, "White icon inside dark banner vanished!"

    # Transparent-margin diagram with discrete colored boxes + black labels over light paper -> scan_or_diagram
    diag = Image.new("RGBA", (240, 140), (0, 0, 0, 0))
    d_draw = ImageDraw.Draw(diag)
    d_draw.rectangle([30, 20, 210, 95], fill=(245, 195, 110, 255), outline=(25, 25, 25, 255), width=2)
    d_draw.rectangle([45, 35, 195, 80], fill=(255, 255, 255, 255))
    d_draw.rectangle([40, 105, 200, 122], fill=(20, 20, 20, 255))  # black caption label over transparent margin
    kind_tr, _ = classify_pil_image(diag, container_orig_Y=1.0)
    assert kind_tr == "scan_or_diagram"
    adapted_tr = adapt_scan_or_diagram_pil(diag, get_theme("warm-charcoal"))
    tr_arr = np.asarray(adapted_tr.convert("RGBA"))
    assert float(tr_arr[110, 100, :3].mean()) > 160, "Black caption label on transparent diagram stayed dark!"


def test_inherited_boxes_rotate_shading_pattern_type3_inline_annots(tmp_path: Path) -> None:
    # 1. Simple 2-stop ShadingType 2 (vector) + Type 3 d1 font + Inline Image + /Annots + inherited MediaBox + /Rotate 90
    inp = tmp_path / "complex_vec.pdf"
    out = tmp_path / "complex_vec_dark.pdf"
    with pikepdf.Pdf.new() as pdf:
        font = _make_font(pdf)
        # Type 3 uncolored d1 font
        t3_proc = pdf.make_stream(b"500 0 0 0 500 700 d1 50 50 400 600 re f")
        t3_font = pikepdf.Dictionary(
            Type=pikepdf.Name.Font,
            Subtype=pikepdf.Name.Type3,
            FontBBox=[0, 0, 500, 700],
            FontMatrix=[0.001, 0, 0, 0.001, 0, 0],
            CharProcs=pikepdf.Dictionary(A=pdf.make_indirect(t3_proc)),
            Encoding=pikepdf.Dictionary(Type=pikepdf.Name.Encoding, Differences=[65, pikepdf.Name.A]),
            FirstChar=65,
            LastChar=65,
            Widths=[500],
        )
        # Simple 2-stop linear shading (#FFFFFF -> #DCE6F2)
        fn2 = pdf.make_indirect(
            pikepdf.Dictionary(FunctionType=2, Domain=[0, 1], C0=[1.0, 1.0, 1.0], C1=[0.86, 0.90, 0.95], N=1)
        )
        sh2 = pdf.make_indirect(
            pikepdf.Dictionary(
                ShadingType=2,
                ColorSpace=pikepdf.Name.DeviceRGB,
                Coords=[40, 600, 40, 700],
                Function=fn2,
                Extend=[True, True],
            )
        )
        res = pikepdf.Dictionary(
            Font=pikepdf.Dictionary(F1=font, T3=pdf.make_indirect(t3_font)),
            Shading=pikepdf.Dictionary(Sh0=sh2),
        )
        # Inline 40x40 white-bg diagram image
        inl_bytes = (b"\xff\xff\xff" * 40 * 18) + (b"\x00\x00\x00" * 40 * 4) + (b"\xff\xff\xff" * 40 * 18)
        stream = (
            b"q 40 600 400 100 re W n /Sh0 sh Q\n"
            b"0 0 0 rg BT /F1 14 Tf 60 650 Td (Over Gradient) Tj /T3 20 Tf 0 -40 Td (A) Tj ET\n"
            b"q 80 0 0 80 60 450 cm BI /W 40 /H 40 /CS /RGB /BPC 8 ID " + inl_bytes + b" EI Q\n"
        )
        hl_annot = pdf.make_indirect(
            pikepdf.Dictionary(
                Type=pikepdf.Name.Annot,
                Subtype=pikepdf.Name.Highlight,
                Rect=[55, 645, 180, 668],
                C=[1.0, 1.0, 0.0],
                CA=1.0,
            )
        )
        link_annot = pdf.make_indirect(
            pikepdf.Dictionary(Type=pikepdf.Name.Annot, Subtype=pikepdf.Name.Link, Rect=[55, 620, 180, 640])
        )
        page = pikepdf.Dictionary(
            Type=pikepdf.Name.Page,
            CropBox=[20, 20, 592, 772],
            Rotate=90,
            Resources=res,
            Contents=pdf.make_stream(stream),
            Annots=pikepdf.Array([hl_annot, link_annot]),
        )
        pdf.pages.append(pikepdf.Page(page))
        # Set inherited MediaBox on root /Pages
        pdf.Root.Pages.MediaBox = pikepdf.Array([0, 0, 612, 792])
        pdf.save(inp)

    stats = DarkModeConverter("warm-charcoal", mode="auto").convert(inp, out)
    assert stats["vector_pages"] == 1
    audit = audit_pdf_pixels(out, "warm-charcoal", dpi=100)
    assert not audit["failures"], audit["failures"]

    # 2. Unsupported PatternType 1 -> auto triggers portable pypdfium2 raster fallback cleanly
    pat_in = tmp_path / "pattern.pdf"
    pat_out = tmp_path / "pattern_dark.pdf"
    with pikepdf.Pdf.new() as pdf:
        pat_stream = pdf.make_stream(b"0.95 0.95 0.95 rg 0 0 10 10 re f 0 0 0 RG 0 0 m 10 10 l S")
        pat_stream[pikepdf.Name.Type] = pikepdf.Name.Pattern
        pat_stream[pikepdf.Name.PatternType] = 1
        pat_stream[pikepdf.Name.PaintType] = 1
        pat_stream[pikepdf.Name.TilingType] = 1
        pat_stream[pikepdf.Name.BBox] = [0, 0, 10, 10]
        pat_stream[pikepdf.Name.XStep] = 10
        pat_stream[pikepdf.Name.YStep] = 10
        res = pikepdf.Dictionary(Pattern=pikepdf.Dictionary(P1=pdf.make_indirect(pat_stream)), Font=pikepdf.Dictionary(F1=_make_font(pdf)))
        p = pikepdf.Dictionary(
            Type=pikepdf.Name.Page,
            MediaBox=[0, 0, 400, 400],
            CropBox=[20, 20, 380, 380],
            Rotate=270,
            Resources=res,
            Contents=pdf.make_stream(b"/Pattern cs /P1 scn 30 30 300 300 re f 0 0 0 rg BT /F1 14 Tf 60 200 Td (Pattern Page) Tj ET"),
        )
        pdf.pages.append(pikepdf.Page(p))
        pdf.save(pat_in)

    pstats = DarkModeConverter("warm-charcoal", mode="auto").convert(pat_in, pat_out)
    assert pstats["raster_pages"] == 1
    paudit = audit_pdf_pixels(pat_out, "warm-charcoal", dpi=100)
    assert not paudit["failures"], paudit["failures"]


def test_encrypted_pdf_0page_error_and_ocr_preservation(tmp_path: Path) -> None:
    # Encrypted PDF + 3 Tr OCR layer over scanned page
    raw_pdf = tmp_path / "raw_ocr.pdf"
    enc_pdf = tmp_path / "enc_ocr.pdf"
    out_pdf = tmp_path / "enc_ocr_dark.pdf"

    scan = Image.new("RGB", (600, 800), (242, 234, 210))
    draw = ImageDraw.Draw(scan)
    draw.rectangle([80, 120, 520, 130], fill=(20, 20, 20))

    with pikepdf.Pdf.new() as pdf:
        xobj = make_pdf_image_xobject(pdf, scan, prefer_jpeg=True)
        font = _make_font(pdf)
        res = pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im0=pdf.make_indirect(xobj)), Font=pikepdf.Dictionary(F1=font))
        stream = b"q 612 0 0 792 0 0 cm /Im0 Do Q\n0 0 0 rg BT 3 Tr /F1 14 Tf 80 680 Td (SearchableOCRToken) Tj 0 Tr ET\n"
        pdf.pages.append(
            pikepdf.Page(pikepdf.Dictionary(Type=pikepdf.Name.Page, MediaBox=[0, 0, 612, 792], Resources=res, Contents=pdf.make_stream(stream)))
        )
        pdf.save(raw_pdf)
        pdf.save(enc_pdf, encryption=pikepdf.Encryption(user="secret123", owner="owner456"))

    # Missing password returns EXIT_PASSWORD (3) and leaves no tmp file
    rc_fail = cli_main([str(enc_pdf), "--out", str(out_pdf)])
    assert rc_fail == EXIT_PASSWORD
    assert not out_pdf.exists()
    assert not out_pdf.with_suffix(".tmp.pdf").exists()

    # Valid password succeeds
    rc_ok = cli_main([str(enc_pdf), "--password", "secret123", "--out", str(out_pdf), "--quiet"])
    assert rc_ok == EXIT_OK
    audit = audit_pdf_pixels(out_pdf, "warm-charcoal", dpi=100)
    assert not audit["failures"], audit["failures"]

    # Verify invisible 3 Tr OCR text survived inside converted PDF
    with pikepdf.open(out_pdf) as check_pdf:
        raw_stream = check_pdf.pages[0].Contents.read_bytes()
        assert b"SearchableOCRToken" in raw_stream

    # Verify --mode raster also works on encrypted PDF
    out_raster = tmp_path / "enc_raster_dark.pdf"
    rc_rast = cli_main([str(enc_pdf), "--password", "secret123", "--mode", "raster", "--dpi", "120", "--out", str(out_raster), "--quiet"])
    assert rc_rast == EXIT_OK
    assert not audit_pdf_pixels(out_raster, "warm-charcoal", dpi=100)["failures"]


def test_batch_cli_errors_and_100page_scale(tmp_path: Path) -> None:
    batch_dir = tmp_path / "batch"
    out_dir = tmp_path / "out"
    batch_dir.mkdir()

    # 100-page PDF
    big_pdf = batch_dir / "hundred.pdf"
    with pikepdf.Pdf.new() as pdf:
        font = _make_font(pdf)
        res = pikepdf.Dictionary(Font=pikepdf.Dictionary(F1=font))
        for i in range(100):
            s = f"0 0 0 rg BT /F1 12 Tf 72 720 Td (Page {i+1}) Tj ET\n".encode("ascii")
            pdf.pages.append(
                pikepdf.Page(pikepdf.Dictionary(Type=pikepdf.Name.Page, MediaBox=[0, 0, 612, 792], Resources=res, Contents=pdf.make_stream(s)))
            )
        pdf.save(big_pdf)

    tracemalloc.start()
    rc = cli_main([str(batch_dir), "--out-dir", str(out_dir), "--theme", "sepia-night", "--quiet"])
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    assert rc == EXIT_OK
    converted = out_dir / "hundred (Dark Mode).pdf"
    assert converted.exists()
    assert peak < 200 * 1024 * 1024
    with pikepdf.open(converted) as chk:
        assert len(chk.pages) == 100

    # Corrupt PDF -> EXIT_ERROR, no leftover tmp
    bad_pdf = tmp_path / "corrupt.pdf"
    bad_pdf.write_bytes(b"not a pdf")
    bad_out = tmp_path / "corrupt_dark.pdf"
    assert cli_main([str(bad_pdf), "--out", str(bad_out)]) == EXIT_ERROR
    assert not bad_out.with_suffix(".tmp.pdf").exists()

    # Invalid usage (--out with 2 files) -> EXIT_USAGE
    assert cli_main([str(big_pdf), str(converted), "--out", str(tmp_path / "x.pdf"), "--force"]) == EXIT_USAGE


def test_multilingual_chromium_pdf_if_available(tmp_path: Path) -> None:
    chrome = shutil.which("google-chrome") or shutil.which("chromium")
    if not chrome:
        pytest.skip("No Chrome/Chromium binary installed")

    html_path = tmp_path / "showcase.html"
    pdf_path = tmp_path / "showcase.pdf"
    dark_path = tmp_path / "showcase_dark.pdf"

    html_path.write_text(
        """<!doctype html>
<html lang="en">
<head><meta charset="utf-8"><style>
body { font-family: 'Noto Naskh Arabic', 'Noto Sans CJK SC', 'DejaVu Sans', sans-serif; margin: 28px; color: #111; }
.banner { background: #1B2A4A; color: #FFFFFF; padding: 16px 20px; border-radius: 6px; margin-bottom: 18px; }
.banner span { color: #FFD700; font-size: 13px; }
.rtl { direction: rtl; font-family: 'Noto Naskh Arabic', serif; font-size: 16px; line-height: 1.8; }
table { width: 100%; border-collapse: collapse; margin: 14px 0; font-size: 13px; }
th { background: #D9E2F3; color: #111; padding: 8px; border: 1px solid #333; }
td { padding: 7px; border: 1px solid #444; }
tr:nth-child(even) td { background: #F2F4F7; }
.grad { background: linear-gradient(90deg, #E8EEF7, #F9FAFC); padding: 10px 14px; border-left: 4px solid #C9A34E; }
.red { color: #D80000; font-weight: bold; }
</style></head>
<body>
<div class="banner"><h2 style="margin:0">Multilingual Dark Mode Benchmark</h2><span>RTL Urdu / Arabic • CJK • Devanagari • Tables • Vector Charts</span></div>
<p class="rtl"><strong>اُردو اور عربی متن:</strong> اَلْحَمْدُ لِلّٰهِ رَبِّ الْعَالَمِیْنَ — یہ نظام آنکھوں کے آرام اور واضح پڑھائی کے لیے ڈیزائن کیا گیا ہے۔</p>
<p><strong>CJK & Devanagari & Math:</strong> 夜间阅读模式保护眼睛 • आँखों के अनुकूल डार्क मोड • ∑<sub>i=1</sub><sup>n</sup> x<sub>i</sub><sup>2</sup> ≥ 0</p>
<p class="grad">Callout box with subtle gradient and <span class="red">softened red highlight</span>.</p>
<table>
  <tr><th>Script</th><th>Sample</th><th>Status</th></tr>
  <tr><td>Urdu / Arabic</td><td class="rtl">قرآنِ مجید و اُردو حروفِ تہجی</td><td>Crisp vector</td></tr>
  <tr><td>Chinese / Japanese</td><td>暗黑模式 / ダークモード</td><td>Preserved</td></tr>
</table>
<svg width="240" height="60" viewBox="0 0 240 60">
  <path d="M10 45 C 60 5, 140 5, 220 40" stroke="#003366" stroke-width="2.5" fill="none"/>
  <circle cx="120" cy="24" r="8" fill="#C9A34E"/>
</svg>
</body></html>""",
        encoding="utf-8",
    )

    subprocess.run(
        [chrome, "--headless=new", "--disable-gpu", "--no-sandbox", "--no-pdf-header-footer", f"--print-to-pdf={pdf_path}", html_path.as_uri()],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    stats = DarkModeConverter("warm-charcoal", mode="auto").convert(pdf_path, dark_path)
    assert stats["pages"] >= 1
    audit = audit_pdf_pixels(dark_path, "warm-charcoal", dpi=110)
    assert not audit["failures"], audit["failures"]
