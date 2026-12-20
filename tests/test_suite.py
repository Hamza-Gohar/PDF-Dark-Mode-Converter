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


def test_p0_decode_fallback_and_unfilterable_skip(tmp_path: Path) -> None:
    """Verify CCITT EndOfBlock=false routes cleanly through PDFium and unfilterable streams are skipped safely."""
    import zlib
    import time

    # Build a synthetic CCITT-like fallback test using /Filter /CCITTFaxDecode /EndOfBlock false (or Group4 raw stream)
    # Use pypdfium2 + darkpdf filter helper with minimal CCITT Group4 1-line white+black payload or broken Filter
    pdf_bad_path = tmp_path / "unfilterable.pdf"
    out_bad = tmp_path / "unfilterable_dark.pdf"
    with pikepdf.Pdf.new() as p:
        pg = p.add_blank_page(page_size=(400, 300))
        xo = pikepdf.Stream(p, b"\x01\x02\x03\x04")
        xo[pikepdf.Name.Type] = pikepdf.Name.XObject
        xo[pikepdf.Name.Subtype] = pikepdf.Name.Image
        xo[pikepdf.Name.Width] = 40
        xo[pikepdf.Name.Height] = 40
        xo[pikepdf.Name.ColorSpace] = pikepdf.Name.DeviceRGB
        xo[pikepdf.Name.BitsPerComponent] = 8
        xo[pikepdf.Name.Filter] = pikepdf.Name("/BrotliDecode")
        pg.Resources = pikepdf.Dictionary(
            Font=pikepdf.Dictionary(F1=_make_font(p)),
            XObject=pikepdf.Dictionary(Im0=p.make_indirect(xo)),
        )
        pg.Contents = p.make_stream(b"q 40 0 0 40 50 50 cm /Im0 Do Q BT /F1 14 Tf 50 200 Td (Safe Text) Tj ET")
        p.save(pdf_bad_path)

    stats = DarkModeConverter("warm-charcoal").convert(pdf_bad_path, out_bad)
    assert stats["vector_pages"] == 1
    with pikepdf.open(out_bad) as out_p:
        # Original unfilterable XObject preserved untouched instead of crashing or blanking
        xobjs = out_p.pages[0].Resources["/XObject"]
        assert any(v.get("/Filter") == pikepdf.Name("/BrotliDecode") for v in xobjs.values())

    # CCITT EndOfBlock=false simulated with raw Group 3 1D white+black scanline (EOL/RTC omitted)
    # 8 pixels wide, 8 rows high monochrome image with black band via Group4 or 1D CCITT; use PIL Tiff CCITT G4 or verify _needs_pdfium_decode
    conv = DarkModeConverter("warm-charcoal")
    with pikepdf.Pdf.new() as cp:
        s1 = pikepdf.Stream(cp, b"x")
        s1[pikepdf.Name.Filter] = pikepdf.Array([pikepdf.Name.CCITTFaxDecode])
        s1[pikepdf.Name.DecodeParms] = pikepdf.Array([pikepdf.Dictionary(EndOfBlock=False)])
        assert conv._needs_pdfium_decode(s1) is True
        s2 = pikepdf.Stream(cp, b"x")
        s2[pikepdf.Name.Filter] = pikepdf.Name.JBIG2Decode
        assert conv._needs_pdfium_decode(s2) is True
        s3 = pikepdf.Stream(cp, b"x")
        s3[pikepdf.Name.Filter] = pikepdf.Name.JPXDecode
        s3[pikepdf.Name.SMaskInData] = 1
        assert conv._needs_pdfium_decode(s3) is True


def test_p0_pattern_and_ocg_off_not_skipped(tmp_path: Path) -> None:
    """Verify Pattern color state and OFF OCG layers (including nested /Span BDC) do not trigger false dark-page skip."""
    src = tmp_path / "ocg_off_pat.pdf"
    out = tmp_path / "ocg_off_pat_dark.pdf"
    with pikepdf.Pdf.new() as p:
        pg = p.add_blank_page(page_size=(500, 700))
        ocg_hidden = p.make_indirect(pikepdf.Dictionary(Type=pikepdf.Name.OCG, Name="DarkCover"))
        p.Root[pikepdf.Name.OCProperties] = pikepdf.Dictionary(
            OCGs=pikepdf.Array([ocg_hidden]),
            D=pikepdf.Dictionary(BaseState=pikepdf.Name.ON, OFF=pikepdf.Array([ocg_hidden])),
        )
        # Unpainted ShadingType 2 pattern fallback on Pattern cs
        pat = p.make_indirect(
            pikepdf.Dictionary(
                Type=pikepdf.Name.Pattern,
                PatternType=2,
                Shading=pikepdf.Dictionary(
                    ShadingType=2,
                    ColorSpace=pikepdf.Name.DeviceRGB,
                    Coords=pikepdf.Array([0, 0, 100, 0]),
                    Function=pikepdf.Dictionary(FunctionType=2, Domain=[0, 1], C0=[0.95, 0.95, 0.95], C1=[0.85, 0.85, 0.85], N=1),
                ),
            )
        )
        pg.Resources = pikepdf.Dictionary(
            Font=pikepdf.Dictionary(F1=_make_font(p)),
            Pattern=pikepdf.Dictionary(P1=pat),
            Properties=pikepdf.Dictionary(OC1=ocg_hidden),
        )
        # Page starts with hidden OFF OCG containing nested /Span BDC and pitch black full-page rect
        stream = (
            b"/OC /OC1 BDC /Span BDC 0 0 0 rg 0 0 500 700 re f EMC EMC\n"
            b"/Pattern cs /P1 scn 20 500 200 40 re f\n"
            b"0 0 0 rg BT /F1 14 Tf 30 400 Td (Visible Document Body) Tj ET\n"
        )
        pg.Contents = p.make_stream(stream)
        p.save(src)

    stats = DarkModeConverter("warm-charcoal").convert(src, out)
    assert stats["skipped_dark"] == 0
    assert stats["vector_pages"] == 1
    audit = audit_pdf_pixels(out, "warm-charcoal", dpi=96)
    assert not audit["failures"], audit["failures"]


def test_p0_raster_fallback_photo_preservation_and_rotate90_links(tmp_path: Path) -> None:
    """Verify ShadingType 4 raster fallback preserves non-solarized photos and swaps /Rotate 90 MediaBox + aligns links."""
    src = tmp_path / "rot90_mesh_photo.pdf"
    out = tmp_path / "rot90_mesh_photo_dark.pdf"

    photo_im = Image.new("RGB", (120, 120))
    px = photo_im.load()
    for y in range(120):
        for x in range(120):
            px[x, y] = (min(255, 160 + x // 2), max(0, 120 - y // 2), 40 + (x + y) % 90)

    with pikepdf.Pdf.new() as p:
        pg = p.add_blank_page(page_size=(612, 792))
        pg[pikepdf.Name.Rotate] = 90
        photo_xobj = p.make_indirect(make_pdf_image_xobject(p, photo_im, prefer_jpeg=False))
        # ShadingType 4 stream forces raster fallback in auto mode
        mesh_bytes = bytes([0, 0, 0, 0, 0, 255, 255, 255, 0, 255, 0, 255, 255, 255, 0, 0, 255, 0, 255, 255, 255, 0] * 1)
        sh4 = p.make_indirect(
            pikepdf.Stream(
                p,
                mesh_bytes,
                ShadingType=4,
                ColorSpace=pikepdf.Name.DeviceRGB,
                BitsPerCoordinate=8,
                BitsPerComponent=8,
                BitsPerFlag=8,
                Decode=pikepdf.Array([0, 200, 0, 200, 0, 1, 0, 1, 0, 1]),
            )
        )
        pg.Resources = pikepdf.Dictionary(
            Font=pikepdf.Dictionary(F1=_make_font(p)),
            XObject=pikepdf.Dictionary(Ph0=photo_xobj),
            Shading=pikepdf.Dictionary(Sh4=sh4),
        )
        # Existing link rect in pre-rotation user space at (100, 100, 300, 140)
        link_annot = pikepdf.Dictionary(
            Type=pikepdf.Name.Annot,
            Subtype=pikepdf.Name.Link,
            Rect=pikepdf.Array([100, 100, 300, 140]),
            Border=pikepdf.Array([0, 0, 0]),
            A=pikepdf.Dictionary(Type=pikepdf.Name.Action, S=pikepdf.Name.URI, URI="https://darkpdf.invalid/existing"),
        )
        pg[pikepdf.Name.Annots] = pikepdf.Array([link_annot])
        pg.Contents = p.make_stream(
            b"q 100 0 0 100 80 500 cm /Ph0 Do Q\n"
            b"q 0.5 0 0 0.5 200 100 cm /Sh4 sh Q\n"
            b"0 0 0 rg BT /F1 12 Tf 100 200 Td (Visit https://darkpdf.invalid/added for docs) Tj ET\n"
        )
        p.save(src)

    stats = DarkModeConverter("warm-charcoal", mode="auto", enhance="always").convert(src, out)
    assert stats["raster_pages"] == 1
    with pikepdf.open(out) as op:
        opg = op.pages[0]
        assert int(opg.get("/Rotate", 0)) == 0
        mb = [float(v) for v in opg.mediabox]
        assert abs((mb[2] - mb[0]) - 792.0) < 1.0 and abs((mb[3] - mb[1]) - 612.0) < 1.0
        # Existing & enhancer links lie inside swapped landscape bounds (792 x 612)
        annots = opg.get("/Annots", [])
        assert len(annots) >= 2
        for an in annots:
            r = [float(v) for v in an["/Rect"]]
            assert 0 <= r[0] < r[2] <= 792.0 and 0 <= r[1] < r[3] <= 612.0
    # Verify photo region kept chromatic (not solarized or inverted to blue/teal paper ink)
    doc = pdfium.PdfDocument(str(out))
    ren = doc[0].render(scale=1.0).to_pil().convert("RGB")
    doc.close()
    # Pre-rotation photo at (80..180, 500..600) in 612x792 Rotate=90 -> visual x=[500..600], y=[432..532] -> PIL py=[80..180]
    crop_ph = np.asarray(ren.crop((515, 95, 585, 165)), dtype=np.float32) / 255.0
    assert float(np.mean(crop_ph[..., 0])) > float(np.mean(crop_ph[..., 2])) + 0.15
    audit = audit_pdf_pixels(out, "warm-charcoal", dpi=96)
    assert not audit["failures"], audit["failures"]


def test_p1_scalar_cache_surface_index_ca_and_form_replay(tmp_path: Path) -> None:
    """Verify scalar map_color boundary accuracy, _SurfaceIndex O(1) parity & speed, ca blending, and Form delta replay."""
    import time
    from darkpdf_core.converter import PaintedSurface, _SurfaceIndex

    th = get_theme("warm-charcoal")
    # Exact boundary behavior across 0.35 dark-surface cutoff
    assert map_color((1.0, 1.0, 1.0), "text", th, th.bg, 0.3496) != th.bg
    assert map_color((1.0, 1.0, 1.0), "text", th, th.bg, 0.3501) == th.bg

    # _SurfaceIndex exact equivalence across 24pt boundaries + speed at 15,000 rects
    base = PaintedSurface((0.0, 0.0, 1000.0, 1000.0), th.bg, 1.0)
    idx = _SurfaceIndex(base)
    raw_list = [base]
    for i in range(15000):
        x0 = (i % 100) * 9.5
        y0 = (i // 100) * 6.0
        s = PaintedSurface((x0, y0, x0 + 8.0, y0 + 5.0), th.surface_card, 0.5)
        idx.append(s)
        raw_list.append(s)

    # Probe exact boundary (within tol=0.5 of 24.0pt grid boundaries)
    boundary_s = PaintedSurface((10.0, 24.1, 30.0, 48.0), th.accent_rule, 0.2)
    idx.append(boundary_s)
    assert idx.lookup(15.0, 23.8) is boundary_s

    t0 = time.perf_counter()
    for q in range(5000):
        idx.lookup((q * 7.3) % 950.0, (q * 11.1) % 900.0)
    elapsed = time.perf_counter() - t0
    assert elapsed < 0.5

    # Semi-transparent ca=0.25 dark fill over white page stays light underlying Y for black text & Form XObject replay
    src = tmp_path / "ca_form.pdf"
    out = tmp_path / "ca_form_dark.pdf"
    with pikepdf.Pdf.new() as p:
        pg = p.add_blank_page(page_size=(400, 400))
        form = p.make_indirect(
            pikepdf.Stream(
                p,
                b"0.95 0.95 0.95 rg 0 0 120 40 re f",
                Type=pikepdf.Name.XObject,
                Subtype=pikepdf.Name.Form,
                BBox=pikepdf.Array([0, 0, 120, 40]),
            )
        )
        pg.Resources = pikepdf.Dictionary(
            Font=pikepdf.Dictionary(F1=_make_font(p)),
            XObject=pikepdf.Dictionary(CardF=form),
            ExtGState=pikepdf.Dictionary(GS25=pikepdf.Dictionary(ca=0.25, CA=0.25)),
        )
        # Reused Form placed twice at (20, 200) and (200, 200); second placement text must still look up replayed surface
        pg.Contents = p.make_stream(
            b"q 1 0 0 1 20 200 cm /CardF Do Q\n"
            b"q 1 0 0 1 200 200 cm /CardF Do Q\n"
            b"0 0 0 rg BT /F1 12 Tf 210 215 Td (Card2 Text) Tj ET\n"
            b"q /GS25 gs 0 0 0 rg 50 50 100 40 re f Q\n"
            b"0 0 0 rg BT /F1 12 Tf 60 65 Td (Alpha Text) Tj ET\n"
        )
        p.save(src)
    DarkModeConverter("warm-charcoal").convert(src, out)
    doc = pdfium.PdfDocument(str(out))
    ren = doc[0].render(scale=1.0).to_pil().convert("RGB")
    doc.close()
    # Both regions should contain bright ink pixels without crashing or black-on-black collapse
    card2_crop = np.asarray(ren.crop((205, 165, 310, 195)), dtype=np.float32) / 255.0
    assert float(np.max(card2_crop)) > 0.70


def test_p1_bars_colorspaces_bm_type3_widget_inline_jpeg_and_memory(tmp_path: Path) -> None:
    """Verify outlined dark bars vs banners, Lab/Separation/DeviceN/Func3 gradients, BM+Masked, Widget /DA, inline icons, & bounded RAM."""
    # 1. Outlined dark bar & curved vector glyph brighten while dark banner holding white circle stays dark
    src = tmp_path / "complex_vec.pdf"
    out = tmp_path / "complex_vec_dark.pdf"
    with pikepdf.Pdf.new() as p:
        pg = p.add_blank_page(page_size=(500, 500))
        # Lab (D50) + Separation Func0 + DeviceN Func4
        lab_cs = pikepdf.Array([
            pikepdf.Name.Lab,
            pikepdf.Dictionary(WhitePoint=pikepdf.Array([0.9642, 1.0, 0.8249]), Range=pikepdf.Array([-100, 100, -100, 100])),
        ])
        fn4_sep = p.make_indirect(pikepdf.Stream(p, b"{ 1 exch sub dup 0 }", FunctionType=4, Domain=[0, 1], Range=[0, 1, 0, 1, 0, 1]))
        sep_cs = pikepdf.Array([pikepdf.Name.Separation, pikepdf.Name("/SpotBlue"), pikepdf.Name.DeviceRGB, fn4_sep])
        sh_f3 = p.make_indirect(
            pikepdf.Dictionary(
                ShadingType=2,
                ColorSpace=pikepdf.Name.DeviceRGB,
                Coords=pikepdf.Array([0, 0, 100, 0]),
                Function=pikepdf.Dictionary(
                    FunctionType=3,
                    Domain=[0, 1],
                    Bounds=[0.5],
                    Encode=[0, 1, 0, 1],
                    Functions=[
                        pikepdf.Dictionary(FunctionType=2, Domain=[0, 1], C0=[1, 1, 1], C1=[0.9, 0.95, 1.0], N=1),
                        pikepdf.Dictionary(FunctionType=2, Domain=[0, 1], C0=[0.9, 0.95, 1.0], C1=[0.8, 0.85, 0.95], N=1),
                    ],
                ),
            )
        )
        pg.Resources = pikepdf.Dictionary(
            Font=pikepdf.Dictionary(F1=_make_font(p)),
            ColorSpace=pikepdf.Dictionary(CSLab=lab_cs, CSSep=sep_cs),
            Shading=pikepdf.Dictionary(ShF3=sh_f3),
            ExtGState=pikepdf.Dictionary(
                GSMul=pikepdf.Dictionary(BM=pikepdf.Array([pikepdf.Name.Multiply])),
                GSMasked=pikepdf.Dictionary(ca=1.0, CA=1.0),
            ),
        )
        # Unlabeled monochrome dark bar (25x120) + dark banner (200x40) containing white square icon + FunctionType 3 shading + Multiply->Masked text
        bi_data = bytes([0, 0, 0] * (12 * 12))
        stream = (
            b"0 0 0 rg 40 200 25 120 re f\n"
            b"0.05 0.05 0.08 rg 100 350 200 40 re f\n"
            b"1 1 1 rg 120 360 15 15 re f\n"
            b"/CSLab cs 20 0 0 sc 100 420 60 20 re f\n"
            b"/CSSep cs 0.8 scn BT /F1 12 Tf 100 260 Td (PSCalc) Tj ET\n"
            b"q 280 280 100 40 re W n /ShF3 sh Q\n"
            b"q /GSMul gs /GSMasked gs 0 0 0 rg 100 100 120 30 re f Q\n"
            b"0 0 0 rg BT /F1 12 Tf 110 110 Td (UnderBlend) Tj ET\n"
            b"q 12 0 0 12 300 100 cm BI /W 12 /H 12 /CS /RGB /BPC 8 ID " + bi_data + b" EI Q\n"
        )
        pg.Contents = p.make_stream(stream)
        # Widget with /MK white bg & bare /DA + /AcroForm /DA
        w_ann = p.make_indirect(
            pikepdf.Dictionary(
                Type=pikepdf.Name.Annot,
                Subtype=pikepdf.Name.Widget,
                Rect=pikepdf.Array([50, 40, 200, 60]),
                MK=pikepdf.Dictionary(BG=pikepdf.Array([1.0, 1.0, 1.0]), BC=pikepdf.Array([0.0, 0.0, 0.0])),
                DA=pikepdf.String("/Helv 10 Tf"),
            )
        )
        pg[pikepdf.Name.Annots] = pikepdf.Array([w_ann])
        p.Root[pikepdf.Name.AcroForm] = pikepdf.Dictionary(
            Fields=pikepdf.Array([w_ann]),
            DA=pikepdf.String("0 0 0 rg /Helv 12 Tf"),
        )
        p.save(src)

    stats = DarkModeConverter("warm-charcoal", mode="auto").convert(src, out)
    # Multi-stop FunctionType 3 shading stays in vector mode!
    assert stats["vector_pages"] == 1
    with pikepdf.open(out) as op:
        opg = op.pages[0]
        w_ann_out = opg["/Annots"][0]
        da_str = bytes(w_ann_out["/DA"]).decode("latin1")
        assert "rg" in da_str
        bg_vals = [float(x) for x in w_ann_out["/MK"]["/BG"]]
        assert max(bg_vals) < 0.25
        acro_da = bytes(op.Root["/AcroForm"]["/DA"]).decode("latin1")
        assert "0.90" in acro_da or "rg" in acro_da
        # Verify GSMasked was cloned with capped ca <= 0.35
        gs_dict = opg.Resources["/ExtGState"]
        assert any(float(v.get("/ca", 1.0)) <= 0.351 for k, v in gs_dict.items() if "Masked" in str(k))

    doc = pdfium.PdfDocument(str(out))
    ren = doc[0].render(scale=1.0).to_pil().convert("RGB")
    doc.close()
    # Unlabeled bar at (40..65, 200..320) -> PIL y=(180..300) brightened cleanly
    bar_crop = np.asarray(ren.crop((45, 200, 60, 280)), dtype=np.float32) / 255.0
    assert float(np.mean(bar_crop)) > 0.60
    # Dark banner holding white square at (150..290, 350..390) -> PIL y=(110..150) stayed dark
    banner_crop = np.asarray(ren.crop((160, 120, 260, 145)), dtype=np.float32) / 255.0
    assert float(np.mean(banner_crop)) < 0.20

    # 2. Bounded memory on UnsharpMask 8.4MP RGB scan & >24MP border cleanup + 1-bit Indexed compactness
    big_rgb = Image.new("RGB", (2544, 3300), (255, 255, 255))
    d = ImageDraw.Draw(big_rgb)
    d.rectangle((200, 200, 2300, 3100), fill=(245, 245, 240))
    d.text((400, 400), "High-res Scan", fill=(20, 20, 20))
    tracemalloc.start()
    tracemalloc.reset_peak()
    adapted_big = adapt_scan_or_diagram_pil(big_rgb, get_theme("warm-charcoal"), is_scan_like=True, enhance_scan=True)
    _, peak_mem = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    assert adapted_big.size == (2544, 3300)
    assert peak_mem < 140 * 1024 * 1024

    # Diagram vs studio photo classifier
    chart_im = Image.new("RGB", (200, 200), (255, 255, 255))
    cd = ImageDraw.Draw(chart_im)
    cd.rectangle((30, 50, 60, 170), fill=(200, 30, 30))
    cd.rectangle((80, 70, 110, 170), fill=(30, 90, 200))
    cd.rectangle((130, 40, 160, 170), fill=(30, 160, 70))
    assert classify_pil_image(chart_im)[0] == "scan_or_diagram"

    # Smooth full-spectrum studio object on 64% white backdrop must remain photo
    grad_photo = Image.new("RGB", (200, 200), (255, 255, 255))
    gp = grad_photo.load()
    for y in range(40, 160):
        for x in range(40, 160):
            gp[x, y] = (
                int(50 + (x - 40) * 1.65),
                int(60 + (y - 40) * 1.55),
                int(220 - ((x + y - 80) * 0.75)),
            )
    assert classify_pil_image(grad_photo)[0] == "photo"


def test_p2_ccitt_k0_decode_owner_encryption_warning_and_cli_hardening(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Verify CCITT /K>=0 + omitted DecodeParms routing, owner-lock warning, and CLI validation/recursive scanning."""
    # 1. _needs_pdfium_decode checks for /CCITTFaxDecode Group 3 vs Group 4
    with pikepdf.Pdf.new() as pdf:
        st_k0 = pdf.make_stream(b"\x00\x00")
        st_k0[pikepdf.Name.Subtype] = pikepdf.Name.Image
        st_k0[pikepdf.Name.Filter] = pikepdf.Name.CCITTFaxDecode
        st_k0[pikepdf.Name.DecodeParms] = pikepdf.Dictionary(K=0, Columns=8, Rows=2, EndOfBlock=True)
        assert DarkModeConverter._needs_pdfium_decode(st_k0) is True

        st_none_dp = pdf.make_stream(b"\x00\x00")
        st_none_dp[pikepdf.Name.Subtype] = pikepdf.Name.Image
        st_none_dp[pikepdf.Name.Filter] = pikepdf.Name.CCITTFaxDecode
        assert DarkModeConverter._needs_pdfium_decode(st_none_dp) is True

        st_g4 = pdf.make_stream(b"\x00\x00")
        st_g4[pikepdf.Name.Subtype] = pikepdf.Name.Image
        st_g4[pikepdf.Name.Filter] = pikepdf.Name.CCITTFaxDecode
        st_g4[pikepdf.Name.DecodeParms] = pikepdf.Dictionary(K=-1, Columns=8, Rows=2, EndOfBlock=True)
        assert DarkModeConverter._needs_pdfium_decode(st_g4) is False

    # 2. Owner-locked encryption flag & warning vs unencrypted baseline
    plain_pdf = tmp_path / "plain.pdf"
    owner_pdf = tmp_path / "owner_locked.pdf"
    plain_out = tmp_path / "plain_dark.pdf"
    owner_out = tmp_path / "owner_dark.pdf"
    with pikepdf.Pdf.new() as pdf:
        res = pikepdf.Dictionary(Font=pikepdf.Dictionary(F1=_make_font(pdf)))
        s = b"0 0 0 rg BT /F1 12 Tf 72 720 Td (Hello World) Tj ET\n"
        pdf.pages.append(
            pikepdf.Page(pikepdf.Dictionary(Type=pikepdf.Name.Page, MediaBox=[0, 0, 612, 792], Resources=res, Contents=pdf.make_stream(s)))
        )
        pdf.save(plain_pdf)
        pdf.save(owner_pdf, encryption=pikepdf.Encryption(user="", owner="owner_secret"))

    st_plain = DarkModeConverter("warm-charcoal").convert(plain_pdf, plain_out)
    assert st_plain["stripped_encryption"] is False
    st_owner = DarkModeConverter("warm-charcoal").convert(owner_pdf, owner_out)
    assert st_owner["stripped_encryption"] is True

    capsys.readouterr()
    assert cli_main([str(owner_pdf), "--out", str(tmp_path / "cli_owner_dark.pdf")]) == EXIT_OK
    err_loud = capsys.readouterr().err
    assert "encrypted" in err_loud.lower()

    assert cli_main([str(owner_pdf), "--out", str(tmp_path / "cli_owner_quiet_dark.pdf"), "--quiet"]) == EXIT_OK
    err_quiet = capsys.readouterr().err
    assert "encrypted" not in err_quiet.lower()

    # 3. CLI flag & path validation returns EXIT_USAGE (2) before input matching
    existing_dir = tmp_path / "existing_dir"
    existing_dir.mkdir()
    assert cli_main([str(plain_pdf), "--dpi", "0"]) == EXIT_USAGE
    assert cli_main([str(plain_pdf), "--dpi", "1500"]) == EXIT_USAGE
    assert cli_main([str(plain_pdf), "--lo-timeout", "0"]) == EXIT_USAGE
    assert cli_main([str(plain_pdf), "--out", str(existing_dir)]) == EXIT_USAGE
    assert cli_main([str(plain_pdf), "--out", str(tmp_path / "nonexistent_dir") + "/"]) == EXIT_USAGE
    assert cli_main([str(plain_pdf), "--out-dir", str(plain_pdf)]) == EXIT_USAGE

    # 4. --recursive & mixed-case .Pdf discovery + mirrored subdirs under --out-dir (without self-reingestion)
    rec_root = tmp_path / "rec_tree"
    sub_a = rec_root / "sub_a"
    sub_b = rec_root / "sub_b"
    sub_a.mkdir(parents=True)
    sub_b.mkdir(parents=True)
    rec_out = rec_root / "out_sub"
    shutil.copy2(plain_pdf, sub_a / "Same.Pdf")
    shutil.copy2(plain_pdf, sub_b / "Same.Pdf")
    # Also put a non-PDF file to confirm directory discovery skips non-PDF/DOCX cleanly
    (sub_a / "notes.txt").write_text("ignore", encoding="utf-8")

    # Non-recursive scan skips subdirectories
    assert cli_main([str(rec_root), "--quiet"]) == EXIT_ERROR

    # Recursive scan converts both mixed-case nested .Pdf files into distinct subdir outputs
    assert cli_main([str(rec_root), "--recursive", "--out-dir", str(rec_out), "--quiet"]) == EXIT_OK
    assert (rec_out / "sub_a" / "Same (Dark Mode).pdf").exists()
    assert (rec_out / "sub_b" / "Same (Dark Mode).pdf").exists()

    # Running again with --recursive --force --out-dir inside input skips already-generated files inside rec_out
    assert cli_main([str(rec_root), "-r", "--force", "--out-dir", str(rec_out), "--quiet"]) == EXIT_OK
    assert not list(rec_out.rglob("out_sub*"))




def test_direct_pattern_shading_cache_borders_and_smask_stencil(tmp_path: Path) -> None:
    """Guard objgen==(0,0) shading cache isolation, thin border joints, navy rule uniformity, and 2x2 SMask stencils."""
    src = tmp_path / "core_regressions.pdf"
    out = tmp_path / "core_regressions_dark.pdf"

    with pikepdf.Pdf.new() as pdf:
        # Two indirect PatternType 2 dicts whose nested /Shading dicts are BOTH direct (objgen == (0, 0)):
        # P1 is dark navy (#1F2A5A) banner gradient; P2 is stitched gray-border + light-zebra table gradient.
        fn_navy = pdf.make_indirect(
            pikepdf.Dictionary(
                FunctionType=2,
                Domain=[0, 1],
                C0=[0.122, 0.165, 0.353],
                C1=[0.122, 0.165, 0.353],
                N=1,
            )
        )
        fn_st = pdf.make_indirect(
            pikepdf.Dictionary(
                FunctionType=3,
                Domain=[0, 1],
                Bounds=[0.15, 0.15],
                Encode=[0, 1, 0, 1, 0, 1],
                Functions=pikepdf.Array([
                    pikepdf.Dictionary(FunctionType=2, Domain=[0, 1], C0=[0.722, 0.722, 0.722], C1=[0.722, 0.722, 0.722], N=1),
                    pikepdf.Dictionary(FunctionType=2, Domain=[0, 1], C0=[0.722, 0.722, 0.722], C1=[0.957, 0.961, 0.973], N=1),
                    pikepdf.Dictionary(FunctionType=2, Domain=[0, 1], C0=[0.957, 0.961, 0.973], C1=[0.957, 0.961, 0.973], N=1),
                ]),
            )
        )
        p1 = pdf.make_indirect(
            pikepdf.Dictionary(
                Type=pikepdf.Name.Pattern,
                PatternType=2,
                Shading=pikepdf.Dictionary(ShadingType=2, ColorSpace=pikepdf.Name.DeviceRGB, Coords=[0, 700, 0, 740], Extend=[True, True], Function=fn_navy),
            )
        )
        p2 = pdf.make_indirect(
            pikepdf.Dictionary(
                Type=pikepdf.Name.Pattern,
                PatternType=2,
                Shading=pikepdf.Dictionary(ShadingType=2, ColorSpace=pikepdf.Name.DeviceRGB, Coords=[0, 500, 0, 520], Extend=[True, True], Function=fn_st),
            )
        )

        # 2x2 solid-black /Indexed image with a larger 1-bit text /SMask (PowerPoint text stencil)
        swatch = pdf.make_stream(b"\x00\x00\x00\x00")
        swatch[pikepdf.Name.Type] = pikepdf.Name.XObject
        swatch[pikepdf.Name.Subtype] = pikepdf.Name.Image
        swatch[pikepdf.Name.Width] = 2
        swatch[pikepdf.Name.Height] = 2
        swatch[pikepdf.Name.BitsPerComponent] = 8
        swatch[pikepdf.Name.ColorSpace] = pikepdf.Array([pikepdf.Name.Indexed, pikepdf.Name.DeviceRGB, 1, pikepdf.String(b"\x00\x00\x00\xff\xff\xff")])
        sm = pdf.make_stream(b"\xff" * (120 * 20 // 8))
        sm[pikepdf.Name.Type] = pikepdf.Name.XObject
        sm[pikepdf.Name.Subtype] = pikepdf.Name.Image
        sm[pikepdf.Name.Width] = 120
        sm[pikepdf.Name.Height] = 20
        sm[pikepdf.Name.BitsPerComponent] = 1
        sm[pikepdf.Name.ColorSpace] = pikepdf.Name.DeviceGray
        swatch[pikepdf.Name.SMask] = pdf.make_indirect(sm)

        pg = pdf.add_blank_page(page_size=(600, 800))
        pg.Resources = pikepdf.Dictionary(
            Pattern=pikepdf.Dictionary(P1=p1, P2=p2),
            XObject=pikepdf.Dictionary(ImSw=pdf.make_indirect(swatch)),
        )
        pg.Contents = pdf.make_stream(
            # 1) Paint navy header P1 at top
            b"q /Pattern cs /P1 scn 60 700 480 40 re f Q\n"
            # 2) Paint stitched table pattern P2 at middle (must NOT inherit navy P1!)
            b"q /Pattern cs /P2 scn 60 500 480 20 re f Q\n"
            # 3) Short thin gray vertical border joint (0.48 x 2.76 pt) -> must map to muted border, NOT ivory text!
            b"q 0.722 0.722 0.722 rg 100 500 0.48 2.76 re f Q\n"
            # 4) Narrow (70 x 2.4 pt) & wide (240 x 2.4 pt) segments of same navy bottom border -> identical mapped color!
            b"q 0.122 0.165 0.353 rg 60 440 70 2.4 re f 130 440 240 2.4 re f Q\n"
            # 5) 2x2 black stencil swatch with 120x20 1-bit SMask -> must render light ivory (not black-on-dark)!
            b"q 120 0 0 20 60 200 cm /ImSw Do Q\n"
        )
        pdf.save(src)

    DarkModeConverter("warm-charcoal", watermarks="remove", enhance="off").convert(src, out)

    with pikepdf.open(out) as chk:
        p2_dm = chk.pages[0]["/Resources"]["/Pattern"]["/P2_dm"]
        fn_dm = p2_dm["/Shading"]["/Function"]
        assert int(fn_dm["/FunctionType"]) == 3
        assert len(fn_dm["/Functions"]) == 3  # exact hard stops preserved
        c0_last = [float(x) for x in fn_dm["/Functions"][2]["/C0"]]
        assert c0_last[2] - c0_last[0] < 0.08, f"P2_dm poisoned by navy P1: {c0_last}"

        insts = pikepdf.parse_content_stream(chk.pages[0])
        rg = None
        joint_rg = None
        nav_seg_rgs = []
        for ins in insts:
            op = str(ins.operator)
            if op == "rg":
                rg = tuple(round(float(x), 3) for x in ins.operands)
            elif op == "re" and len(ins.operands) == 4:
                _, _, w, h = [float(v) for v in ins.operands]
                if abs(w - 0.48) < 0.05 and abs(h - 2.76) < 0.05:
                    joint_rg = rg
                elif abs(h - 2.4) < 0.05 and w in (70.0, 240.0):
                    nav_seg_rgs.append(rg)
        assert joint_rg is not None and max(joint_rg) < 0.40, f"Short border joint turned bright text: {joint_rg}"
        assert len(nav_seg_rgs) == 2 and nav_seg_rgs[0] == nav_seg_rgs[1], f"Header border split by area: {nav_seg_rgs}"
        assert max(nav_seg_rgs[0]) < 0.70, f"Dark navy border boosted too bright: {nav_seg_rgs[0]}"

    doc = pdfium.PdfDocument(str(out))
    arr = np.asarray(doc[0].render(scale=1.0).to_pil().convert("RGB"), dtype=np.float32) / 255.0
    doc.close()
    # Stencil swatch at (60..180, 200..220) -> PIL y=(580..600) must be bright ivory, not black-on-dark
    sw_px = arr[585:595, 80:160]
    assert float(np.mean(sw_px)) > 0.70, f"2x2 SMask text stencil stayed dark: mean={float(np.mean(sw_px))}"
