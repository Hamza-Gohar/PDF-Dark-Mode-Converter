"""Comprehensive tests for adaptive PDF visual enhancement, outlines, links, and scan polish."""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import numpy as np
import pikepdf
import pypdfium2 as pdfium
import pytest
from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from darkpdf_core.cli import EXIT_OK, main as cli_main
from darkpdf_core.colors import get_theme
from darkpdf_core.converter import DarkModeConverter
from darkpdf_core.images import classify_pil_image, make_pdf_image_xobject
from tests.verify_pdf import audit_pdf_pixels


def _make_font(pdf: pikepdf.Pdf, base_name: str = "Helvetica") -> pikepdf.Dictionary:
    return pikepdf.Dictionary(
        Type=pikepdf.Name.Font,
        Subtype=pikepdf.Name.Type1,
        BaseFont=pikepdf.Name(f"/{base_name}"),
    )


def test_flat_monochrome_pdf_gets_hierarchy_faux_bold_rules_links_and_idempotency(tmp_path: Path) -> None:
    inp = tmp_path / "flat_report.pdf"
    out_charcoal = tmp_path / "flat_report_dark.pdf"
    out_sepia = tmp_path / "flat_report_sepia.pdf"

    with pikepdf.Pdf.new() as pdf:
        f_reg = _make_font(pdf, "Helvetica")
        f_bold = _make_font(pdf, "Helvetica-Bold")
        res = pikepdf.Dictionary(Font=pikepdf.Dictionary(F1=f_reg, F2=f_bold))

        # Page 0: Cover with Title + TOC with front-matter offset (+2 PDF pages)
        p0_stream = (
            b"0 0 0 rg\n"
            b"BT /F1 24 Tf 72 720 Td (Annual Research Report) Tj ET\n"
            b"BT /F1 16 Tf 72 660 Td (Table of Contents) Tj ET\n"
            b"BT /F1 11 Tf 72 620 Td (1. Overview) Tj 360 0 Td (1) Tj ET\n"
            b"BT /F1 11 Tf 72 595 Td (2. Details ...................... 2) Tj ET\n"
            b"BT /F1 11 Tf 72 540 Td (https://example.org/standalone) Tj ET\n"
            b"BT /F1 11 Tf 72 510 Td (See https://example.org/inline for documentation.) Tj ET\n"
            b"BT /F1 10 Tf 72 30 Td (Confidential Report - Page 1) Tj ET\n"
        )
        # Page 1: Preface (creates offset +1 between printed TOC page 1 -> PDF page index 2)
        p1_stream = (
            b"0 0 0 rg\n"
            b"BT /F1 11 Tf 72 700 Td (Preface paragraph introducing the overall structure of this study.) Tj ET\n"
            b"BT /F1 11 Tf 72 680 Td (More introductory narrative explaining why this text is plain.) Tj ET\n"
            b"BT /F1 11 Tf 72 660 Td (Third normal line ensuring body font size median is eleven points.) Tj ET\n"
            b"BT /F1 10 Tf 72 30 Td (Confidential Report - Page 2) Tj ET\n"
        )
        # Page 2 (Printed Page 1): Overview + Subsection + Cross-ref to Section 2.1
        p2_stream = (
            b"0 0 0 rg\n"
            b"BT /F1 16 Tf 72 720 Td (1. Overview) Tj ET\n"
            b"BT /F1 11 Tf 72 690 Td (This plain body text has sufficient characters to show normal paragraphs.) Tj ET\n"
            b"BT /F1 11 Tf 72 674 Td (Please inspect Section 2.1 for complete numerical breakdown results.) Tj ET\n"
            b"BT /F1 13 Tf 72 630 Td (1.1 Methodology) Tj ET\n"
            b"BT /F1 11 Tf 72 605 Td (Additional body prose explaining methodology details cleanly.) Tj ET\n"
            b"BT /F1 10 Tf 72 30 Td (Confidential Report - Page 3) Tj ET\n"
        )
        # Page 3 (Printed Page 2): Details + 2.1 Breakdown + H3 + colliding rule guard
        p3_stream = (
            b"0 0 0 rg\n"
            b"BT /F1 16 Tf 72 720 Td (2. Details) Tj ET\n"
            b"BT /F1 13 Tf 72 675 Td (2.1 Breakdown) Tj ET\n"
            b"BT /F1 11 Tf 72 650 Td (Body explanation under breakdown section.) Tj ET\n"
            b"BT /F1 11 Tf 72 610 Td (2.1.1 Deep Dive) Tj ET\n"
            b"BT /F1 11 Tf 72 585 Td (Body prose under third level subsection.) Tj ET\n"
            # Heading with an existing line just 2pt left of it (tests collision guard on left_bar)
            b"0 0 0 RG 1 w 66 500 m 66 530 l S\n"
            b"BT /F1 16 Tf 72 510 Td (3. Guarded Heading) Tj ET\n"
            b"BT /F1 10 Tf 72 30 Td (Confidential Report - Page 4) Tj ET\n"
        )

        for st in (p0_stream, p1_stream, p2_stream, p3_stream):
            pdf.pages.append(
                pikepdf.Page(
                    pikepdf.Dictionary(
                        Type=pikepdf.Name.Page,
                        MediaBox=[0, 0, 612, 792],
                        Resources=res,
                        Contents=pdf.make_stream(st),
                    )
                )
            )
        pdf.save(inp)

    stats = DarkModeConverter("warm-charcoal", enhance="auto").convert(inp, out_charcoal)
    assert stats["vector_pages"] == 4
    assert stats["pages_enhanced"] >= 3
    assert stats["outlines_added"] >= 5
    assert stats["links_added"] >= 5  # 2 web URLs + 2 TOC links + 1 cross-ref link

    audit = audit_pdf_pixels(out_charcoal, "warm-charcoal", dpi=100)
    assert not audit["failures"], audit["failures"]

    # Check bookmarks hierarchy and link annotations in output PDF
    doc = pdfium.PdfDocument(str(out_charcoal))
    toc = list(doc.get_toc())
    titles = [item.get_title() for item in toc]
    assert "Annual Research Report" in titles
    assert "1. Overview" in titles
    assert "1.1 Methodology" in titles
    assert "2.1.1 Deep Dive" in titles
    # Running footer must NOT become a bookmark
    assert not any("Confidential Report" in t for t in titles)
    # 1. Overview must remain at root level (level == 0), NOT collapsed under Title
    ov_item = next(item for item in toc if item.get_title() == "1. Overview")
    sub_item = next(item for item in toc if item.get_title() == "1.1 Methodology")
    assert ov_item.level == 0
    assert sub_item.level >= 1

    # Verify visual pixel color accents for H1 and H2 on Page 2 (at 2x scale for crisp stroke centers)
    img_p2 = np.asarray(doc[2].render(scale=2.0).to_pil().convert("RGB"))
    doc.close()
    theme = get_theme("warm-charcoal")
    exp_h1 = np.array([int(round(c * 255)) for c in theme.heading_h1], dtype=np.int32)
    exp_h2 = np.array([int(round(c * 255)) for c in theme.heading_h2], dtype=np.int32)
    # H1 "1. Overview" sits near top (y_pdf=720 -> img_y ~ 104..170 at 2x)
    h1_crop = img_p2[104:170, 120:380].astype(np.int32)
    assert np.min(np.max(np.abs(h1_crop - exp_h1), axis=-1)) < 12, "H1 accent color not rendered!"
    # H2 "1.1 Methodology" sits near y_pdf=630 -> img_y ~ 284..350 at 2x
    h2_crop = img_p2[284:350, 130:420].astype(np.int32)
    assert np.min(np.max(np.abs(h2_crop - exp_h2), axis=-1)) < 12, "H2 accent color not rendered!"

    # Verify 2 Tr faux-bold was injected for non-bold headings and restored to 0 Tr
    with pikepdf.open(out_charcoal) as chk:
        p2_raw = chk.pages[2].Contents.read_bytes()
        assert b"2 Tr" in p2_raw
        assert b"0 Tr" in p2_raw
        # Check TOC links point to PDF page 2 and page 3 (calibrated offset +1)
        p0_links = [a for a in chk.pages[0].Annots if a.get("/Subtype") == pikepdf.Name.Link]
        assert len(p0_links) >= 4
        uris = [str(a["/A"]["/URI"]) for a in p0_links if "/A" in a and "/URI" in a["/A"]]
        assert "https://example.org/standalone" in uris
        assert "https://example.org/inline" in uris
        gotos = [a["/Dest"][0].objgen for a in p0_links if "/Dest" in a]
        assert chk.pages[2].obj.objgen in gotos
        assert chk.pages[3].obj.objgen in gotos
        # Check cross-ref on page 2 links to page 3
        p2_links = [a for a in chk.pages[2].Annots if a.get("/Subtype") == pikepdf.Name.Link]
        assert any(a["/Dest"][0].objgen == chk.pages[3].obj.objgen for a in p2_links if "/Dest" in a)

    # Verify sepia-night theme keeps warm low-blue-light colors & passes pixel audit
    stats_sep = DarkModeConverter("sepia-night", enhance="auto").convert(inp, out_sepia)
    assert stats_sep["pages_enhanced"] >= 3
    assert not audit_pdf_pixels(out_sepia, "sepia-night", dpi=100)["failures"]

    # Idempotency: converting the already-enhanced dark PDF skips every page cleanly
    out_idem = tmp_path / "flat_report_dark2.pdf"
    stats_idem = DarkModeConverter("warm-charcoal", enhance="auto").convert(out_charcoal, out_idem)
    assert stats_idem["skipped_dark"] == 4
    assert stats_idem["pages_enhanced"] == 0
    assert stats_idem["outlines_added"] == 0
    assert stats_idem["links_added"] == 0


def test_already_styled_pdf_existing_outlines_links_and_hidden_white_never_overwritten(tmp_path: Path) -> None:
    inp = tmp_path / "styled.pdf"
    out = tmp_path / "styled_dark.pdf"

    with pikepdf.Pdf.new() as pdf:
        f_reg = _make_font(pdf, "Helvetica")
        f_bold = _make_font(pdf, "Helvetica-Bold")
        res = pikepdf.Dictionary(Font=pikepdf.Dictionary(F1=f_reg, F2=f_bold))
        existing_link = pdf.make_indirect(
            pikepdf.Dictionary(
                Type=pikepdf.Name.Annot,
                Subtype=pikepdf.Name.Link,
                Rect=[70, 595, 230, 615],
                A=pikepdf.Dictionary(
                    Type=pikepdf.Name.Action,
                    S=pikepdf.Name.URI,
                    URI=pikepdf.String("https://custom-preserved.example.com"),
                ),
            )
        )
        # Chromatic styled headings (#003366 and #C00000) + styled banner + existing Link
        s = (
            b"q 0.1 0.16 0.29 rg 40 700 400 50 re f Q\n"
            b"1 1 1 rg BT /F2 18 Tf 60 720 Td (Styled Header Banner) Tj ET\n"
            b"0 0.2 0.4 rg BT /F2 16 Tf 72 655 Td (Colored Heading One) Tj ET\n"
            b"0.75 0 0 rg BT /F1 11 Tf 72 630 Td (Crimson Callout Text With Sufficient Words Here) Tj ET\n"
            b"0 0 0 rg BT /F1 11 Tf 72 600 Td (https://example.org/already-linked) Tj ET\n"
        )
        pdf.pages.append(
            pikepdf.Page(
                pikepdf.Dictionary(
                    Type=pikepdf.Name.Page,
                    MediaBox=[0, 0, 612, 792],
                    Resources=res,
                    Contents=pdf.make_stream(s),
                    Annots=pikepdf.Array([existing_link]),
                )
            )
        )
        with pdf.open_outline() as outline:
            outline.root.append(pikepdf.OutlineItem("Custom User Bookmark", 0))
        pdf.save(inp)

    stats = DarkModeConverter("warm-charcoal", enhance="auto").convert(inp, out)
    assert stats["pages_enhanced"] == 0
    assert stats["outlines_added"] == 0
    assert stats["links_added"] == 0

    with pikepdf.open(out) as chk:
        links = [a for a in chk.pages[0].Annots if a.get("/Subtype") == pikepdf.Name.Link]
        assert len(links) == 1
        assert str(links[0]["/A"]["/URI"]) == "https://custom-preserved.example.com"

    doc = pdfium.PdfDocument(str(out))
    titles = [it.get_title() for it in doc.get_toc()]
    doc.close()
    assert titles == ["Custom User Bookmark"]

    # Hidden white-on-white spacer text inside a heading region must stay invisible when enhance='always'
    white_in = tmp_path / "white_spacer.pdf"
    white_out = tmp_path / "white_spacer_dark.pdf"
    with pikepdf.Pdf.new() as pdf:
        f_reg = _make_font(pdf, "Helvetica")
        res = pikepdf.Dictionary(Font=pikepdf.Dictionary(F1=f_reg))
        s = (
            b"0 0 0 rg BT /F1 18 Tf 72 700 Td (Visible Title) Tj ET\n"
            b"1 1 1 rg BT /F1 18 Tf 72 700 Td (HiddenSpacer) Tj ET\n"
            b"0 0 0 rg BT /F1 11 Tf 72 660 Td (Body sentence one two three four five six seven eight nine ten.) Tj ET\n"
        )
        pdf.pages.append(
            pikepdf.Page(pikepdf.Dictionary(Type=pikepdf.Name.Page, MediaBox=[0, 0, 612, 792], Resources=res, Contents=pdf.make_stream(s)))
        )
        pdf.save(white_in)

    DarkModeConverter("warm-charcoal", enhance="always").convert(white_in, white_out)
    with pikepdf.open(white_out) as chk:
        raw_out = chk.pages[0].Contents.read_bytes().decode("latin1")
        # HiddenSpacer is drawn in bg rgb ~ 0.08627 0.09412 0.11373, never heading gold
        assert "0.08627 0.09412 0.11373 rg" in raw_out


def test_multicolumn_tables_rotate90_form_xobject_and_tounicode_guard(tmp_path: Path) -> None:
    # 1) Two-column layout + 3-column table + Form XObject reuse + broken ToUnicode CMap heading
    inp = tmp_path / "multi_col_form.pdf"
    out = tmp_path / "multi_col_form_dark.pdf"

    with pikepdf.Pdf.new() as pdf:
        f_reg = _make_font(pdf, "Helvetica")
        # Font with corrupted ToUnicode mapping 'A'->U+E123 (PUA) to simulate broken CID ToUnicode
        cmap_stream = pdf.make_stream(
            b"/CIDInit /ProcSet findresource begin 12 dict begin begincmap\n"
            b"/CMapName /BrokenTest def /CMapType 2 def\n"
            b"1 begincodespacerange <00> <FF> endcodespacerange\n"
            b"1 beginbfchar <41> <E123> endbfchar\n"
            b"endcmap CMapName currentdict /CMap defineresource pop end end\n"
        )
        f_broken = pikepdf.Dictionary(
            Type=pikepdf.Name.Font,
            Subtype=pikepdf.Name.Type1,
            BaseFont=pikepdf.Name.Helvetica,
            FirstChar=65,
            LastChar=90,
            Widths=[600] * 26,
            ToUnicode=pdf.make_indirect(cmap_stream),
        )
        form_stream = pdf.make_stream(b"0 0 0 rg BT /F1 10 Tf 0 2 Td (SharedLabel) Tj ET\n")
        form_stream[pikepdf.Name.Type] = pikepdf.Name.XObject
        form_stream[pikepdf.Name.Subtype] = pikepdf.Name.Form
        form_stream[pikepdf.Name.BBox] = [0, 0, 120, 20]
        form_stream[pikepdf.Name.Resources] = pikepdf.Dictionary(Font=pikepdf.Dictionary(F1=f_reg))
        fm_ind = pdf.make_indirect(form_stream)

        res = pikepdf.Dictionary(
            Font=pikepdf.Dictionary(F1=f_reg, FB=pdf.make_indirect(f_broken)),
            XObject=pikepdf.Dictionary(Fm1=fm_ind),
        )

        # Page 0: Two-column headings + 3-col table + Form XObject inside heading spot
        p0_s = (
            b"0 0 0 rg\n"
            # Left column
            b"BT /F1 16 Tf 40 720 Td (Left Column Heading) Tj ET\n"
            b"BT /F1 10 Tf 40 695 Td (Left column body text explaining sample concepts.) Tj ET\n"
            b"BT /F1 10 Tf 40 680 Td (More left column prose continuing down the page.) Tj ET\n"
            # Right column
            b"BT /F1 16 Tf 320 720 Td (Right Column Heading) Tj ET\n"
            b"BT /F1 10 Tf 320 695 Td (Right column body text discussing separate points.) Tj ET\n"
            b"BT /F1 10 Tf 320 680 Td (More right column prose inside second column.) Tj ET\n"
            # 3-column table row (must NOT become headings)
            b"BT /F1 13 Tf 40 620 Td (ColA) Tj 150 0 Td (ColB) Tj 150 0 Td (ColC) Tj ET\n"
            # Broken-ToUnicode heading (18pt): should be styled visually but omitted from bookmarks
            b"BT /FB 18 Tf 40 550 Td (AAAA) Tj ET\n"
            # Form XObject placed as a 16pt-ish standalone heading on page 0? No, 12pt body on page 0
            b"q 1 0 0 1 40 480 cm /Fm1 Do Q\n"
        )
        # Page 1: Same Form XObject scaled 1.8x at y=720 -> 18pt heading on Page 1 only!
        p1_s = (
            b"0 0 0 rg\n"
            b"q 1.8 0 0 1.8 40 720 cm /Fm1 Do Q\n"
            b"BT /F1 10 Tf 40 680 Td (Page two body paragraph with normal typography here.) Tj ET\n"
        )
        for st in (p0_s, p1_s):
            pdf.pages.append(
                pikepdf.Page(pikepdf.Dictionary(Type=pikepdf.Name.Page, MediaBox=[0, 0, 612, 792], Resources=res, Contents=pdf.make_stream(st)))
            )
        pdf.save(inp)

    stats = DarkModeConverter("warm-charcoal", enhance="auto").convert(inp, out)
    assert stats["pages_enhanced"] >= 2
    assert not audit_pdf_pixels(out, "warm-charcoal", dpi=100)["failures"]

    doc = pdfium.PdfDocument(str(out))
    titles = [it.get_title() for it in doc.get_toc()]
    assert "Left Column Heading" in titles
    assert "Right Column Heading" in titles
    assert "SharedLabel" in titles
    # Table cells & broken ToUnicode heading must NOT appear in bookmarks
    assert "ColA" not in titles
    assert not any("\ue123" in t for t in titles)

    # Form XObject on page 0 (40, 480, 10pt) stays body ink, while on page 1 (40, 720, 15pt) gets heading gold!
    p0_img = np.asarray(doc[0].render(scale=2.0).to_pil().convert("RGB"))
    p1_img = np.asarray(doc[1].render(scale=2.0).to_pil().convert("RGB"))
    doc.close()
    theme = get_theme("warm-charcoal")
    exp_body = np.array([int(round(c * 255)) for c in theme.primary_ink], dtype=np.int32)
    exp_h1 = np.array([int(round(c * 255)) for c in theme.heading_h1], dtype=np.int32)
    # Page 0 SharedLabel around y_pdf=482 -> img_y ~ 580..640 at 2x
    p0_crop = p0_img[580:640, 70:240].astype(np.int32)
    assert np.min(np.max(np.abs(p0_crop - exp_body), axis=-1)) < 16, "Form cache leaked heading style onto Page 0!"
    # Page 1 SharedLabel around y_pdf=723 -> img_y ~ 100..164 at 2x
    p1_crop = p1_img[100:164, 70:320].astype(np.int32)
    assert np.min(np.max(np.abs(p1_crop - exp_h1), axis=-1)) < 16, "Form XObject on Page 1 missed heading style!"

    # 2) /Rotate 90 with non-zero CropBox
    rot_in = tmp_path / "rot90.pdf"
    rot_out = tmp_path / "rot90_dark.pdf"
    with pikepdf.Pdf.new() as pdf:
        f_reg = _make_font(pdf, "Helvetica")
        res = pikepdf.Dictionary(Font=pikepdf.Dictionary(F1=f_reg))
        # Rotate=90 rotates CW: visual top-to-bottom runs along increasing X (x=80 is visual top, x=150 is below)
        # Visual left-to-right runs along increasing Y (y=80 is visual left)
        s = (
            b"0 0 0 rg\n"
            b"BT /F1 18 Tf 0 1 -1 0 100 80 Tm (Rotated Heading) Tj ET\n"
            b"BT /F1 11 Tf 0 1 -1 0 140 80 Tm (Body prose line one two three four five six seven eight nine ten.) Tj ET\n"
            b"BT /F1 11 Tf 0 1 -1 0 160 80 Tm (Second body line one two three four five six seven eight nine ten.) Tj ET\n"
        )
        pdf.pages.append(
            pikepdf.Page(
                pikepdf.Dictionary(
                    Type=pikepdf.Name.Page,
                    MediaBox=[0, 0, 650, 850],
                    CropBox=[20, 30, 632, 822],
                    Rotate=90,
                    Resources=res,
                    Contents=pdf.make_stream(s),
                )
            )
        )
        pdf.save(rot_in)

    rstats = DarkModeConverter("warm-charcoal", enhance="auto").convert(rot_in, rot_out)
    assert rstats["pages_enhanced"] == 1
    assert not audit_pdf_pixels(rot_out, "warm-charcoal", dpi=100)["failures"]


def test_ocr_scan_dark_margins_and_faded_ink_polish(tmp_path: Path) -> None:
    inp = tmp_path / "faded_scan_ocr.pdf"
    out = tmp_path / "faded_scan_ocr_dark.pdf"

    # High-res 1000x1200 faded-ink scan with dark 2.5% black scanner-lid borders
    scan = Image.new("RGB", (1000, 1200), (236, 230, 216))
    draw = ImageDraw.Draw(scan)
    # Black scanner borders along outer 2.2%
    draw.rectangle([0, 0, 999, 22], fill=(14, 14, 14))
    draw.rectangle([0, 1178, 999, 1199], fill=(14, 14, 14))
    draw.rectangle([0, 0, 20, 1199], fill=(14, 14, 14))
    draw.rectangle([980, 0, 999, 1199], fill=(14, 14, 14))
    # Faded gray ink strokes inside page (luma ~ 0.28)
    for y in range(150, 1000, 80):
        draw.rectangle([120, y, 820, y + 10], fill=(72, 72, 72))

    kind, _ = classify_pil_image(scan)
    assert kind == "scan_or_diagram", f"Black scanner border broke scan classification: {kind}"

    with pikepdf.Pdf.new() as pdf:
        xobj = make_pdf_image_xobject(pdf, scan, prefer_jpeg=True)
        font = _make_font(pdf, "Helvetica")
        res = pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im0=pdf.make_indirect(xobj)), Font=pikepdf.Dictionary(F1=font))
        s1 = (
            b"q 612 0 0 792 0 0 cm /Im0 Do Q\n"
            b"0 0 0 rg BT 3 Tr /F1 18 Tf 72 700 Td (Chapter 1 Scanned) Tj 0 Tr ET\n"
            b"0 0 0 rg BT 3 Tr /F1 11 Tf 72 660 Td (Visit https://example.org/scan for details.) Tj 0 Tr ET\n"
        )
        s2 = (
            b"q 612 0 0 792 0 0 cm /Im0 Do Q\n"
            b"0 0 0 rg BT 3 Tr /F1 18 Tf 72 700 Td (Chapter 2 Scanned) Tj 0 Tr ET\n"
        )
        for st in (s1, s2):
            pdf.pages.append(
                pikepdf.Page(pikepdf.Dictionary(Type=pikepdf.Name.Page, MediaBox=[0, 0, 612, 792], Resources=res, Contents=pdf.make_stream(st)))
            )
        pdf.save(inp)

    stats = DarkModeConverter("warm-charcoal", enhance="auto").convert(inp, out)
    assert stats["outlines_added"] == 2
    assert stats["links_added"] == 1
    # OCR-only scan must NOT paint vector rules or faux-bold over scan
    assert stats["pages_enhanced"] == 0

    audit = audit_pdf_pixels(out, "warm-charcoal", dpi=100)
    assert not audit["failures"], audit["failures"]
    assert audit["min_est_cr"] >= 7.0, f"Faded ink was not lifted to crisp contrast: {audit}"

    doc = pdfium.PdfDocument(str(out))
    scan_titles = [it.get_title() for it in doc.get_toc()]
    doc.close()
    assert scan_titles == ["Chapter 1 Scanned", "Chapter 2 Scanned"]


def test_cli_enhance_flag_and_chromium_plain_multilingual(tmp_path: Path) -> None:
    # CLI --enhance off check
    inp = tmp_path / "cli_flat.pdf"
    out_off = tmp_path / "cli_flat_off.pdf"
    with pikepdf.Pdf.new() as pdf:
        res = pikepdf.Dictionary(Font=pikepdf.Dictionary(F1=_make_font(pdf)))
        s = (
            b"0 0 0 rg\n"
            b"BT /F1 18 Tf 72 720 Td (1. Plain Heading) Tj ET\n"
            b"BT /F1 11 Tf 72 680 Td (Plain body text one two three four five six seven eight nine ten eleven twelve.) Tj ET\n"
            b"BT /F1 18 Tf 72 620 Td (2. Second Heading) Tj ET\n"
            b"BT /F1 11 Tf 72 580 Td (More plain body text one two three four five six seven eight nine ten eleven twelve.) Tj ET\n"
        )
        pdf.pages.append(pikepdf.Page(pikepdf.Dictionary(Type=pikepdf.Name.Page, MediaBox=[0, 0, 612, 792], Resources=res, Contents=pdf.make_stream(s))))
        pdf.save(inp)

    rc = cli_main([str(inp), "--enhance", "off", "--out", str(out_off), "--quiet"])
    assert rc == EXIT_OK
    doc = pdfium.PdfDocument(str(out_off))
    assert list(doc.get_toc()) == []
    doc.close()

    chrome = shutil.which("google-chrome") or shutil.which("chromium")
    if not chrome:
        return

    html_path = tmp_path / "plain_multi.html"
    pdf_path = tmp_path / "plain_multi.pdf"
    dark_path = tmp_path / "plain_multi_dark.pdf"
    html_path.write_text(
        """<!doctype html>
<html><head><meta charset="utf-8"><style>
body { font-family: 'Noto Naskh Arabic', 'DejaVu Sans', sans-serif; color: #000; margin: 40px; font-size: 11pt; }
h1, h2 { font-weight: normal; color: #000; }
h1 { font-size: 18pt; }
h2 { font-size: 14pt; }
.rtl { direction: rtl; font-family: 'Noto Naskh Arabic', serif; }
</style></head>
<body>
<h1>1. Plain Monochrome Introduction</h1>
<p>This straightforward document uses only plain black text without custom heading colors or boldness. See https://example.org/plain for more details.</p>
<h2>1.1 Subtopic Overview</h2>
<p>Additional body paragraph text to ensure reliable body font-size estimation across the whole page.</p>
<h1 class="rtl">باب اول: تعارف</h1>
<p class="rtl">یہ ایک سادہ اور سیدھا دستاویز ہے جس میں صرف کالا متن استعمال کیا گیا ہے۔</p>
</body></html>""",
        encoding="utf-8",
    )
    subprocess.run(
        [chrome, "--headless=new", "--disable-gpu", "--no-sandbox", "--no-pdf-header-footer", f"--print-to-pdf={pdf_path}", html_path.as_uri()],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    estats = DarkModeConverter("warm-charcoal", enhance="auto").convert(pdf_path, dark_path)
    assert estats["pages_enhanced"] >= 1
    assert estats["outlines_added"] >= 3
    assert estats["links_added"] == 1
    assert not audit_pdf_pixels(dark_path, "warm-charcoal", dpi=110)["failures"]

    d_chr = pdfium.PdfDocument(str(dark_path))
    chr_titles = [it.get_title() for it in d_chr.get_toc()]
    d_chr.close()
    assert "1. Plain Monochrome Introduction" in chr_titles
    assert "1.1 Subtopic Overview" in chr_titles
    assert any("باب اول" in t for t in chr_titles)


def test_real_world_table_rules_leaders_and_ocr_heading_guards(tmp_path: Path) -> None:
    inp_vec = tmp_path / "real_world_traps.pdf"
    out_vec = tmp_path / "real_world_traps_dark.pdf"

    with pikepdf.Pdf.new() as pdf:
        res = pikepdf.Dictionary(Font=pikepdf.Dictionary(F1=_make_font(pdf)))
        # Page 0: dense flat doc with vertical-rule tight table, horizontal bordered rows,
        # leader dots, metadata KV lines, and numbered prose sentences ending in ; or interior .
        p0 = (
            b"0 0 0 rg 0 0 0 RG 1 w\n"
            b"BT /F1 16 Tf 72 740 Td (1. Introduction) Tj ET\n"
            b"BT /F1 11 Tf 72 718 Td (Standard monochrome paragraph providing baseline body font size across this page.) Tj ET\n"
            b"BT /F1 13 Tf 72 684 Td (1.1 Scope) Tj ET\n"
            # Tight 2-column cell split only ~16pt apart by a vertical rule at x=200 (must NOT merge)
            b"200 610 m 200 660 l S\n"
            b"BT /F1 13 Tf 115 632 Td (1.2 Split Cell) Tj ET\n"
            b"BT /F1 11 Tf 210 632 Td (Adjacent cell prose must not concatenate onto heading.) Tj ET\n"
            # Bordered table with 4 full-width horizontal rules framing rows <= 18pt tall
            b"60 580 m 540 580 l S 60 562 m 540 562 l S 60 544 m 540 544 l S 60 526 m 540 526 l S\n"
            b"BT /F1 13 Tf 72 567 Td (2. Bordered Row Header) Tj ET\n"
            b"BT /F1 13 Tf 72 549 Td (3. Second Row Label) Tj ET\n"
            # Metadata KV lines, TOC dot leaders, and numbered prose list items at body size
            b"BT /F1 12 Tf 72 495 Td (Document ID: FIPS-TEST-197) Tj ET\n"
            b"BT /F1 12 Tf 72 470 Td (4.5 Leader Entry .................... 12) Tj ET\n"
            b"BT /F1 11 Tf 72 440 Td (2. Definitions of terms, acronyms, and algorithm parameters, symbols, and functions;) Tj ET\n"
            b"BT /F1 11 Tf 72 410 Td (3. Overview summary line here. Second sentence continues inside the same row.) Tj ET\n"
            b"BT /F1 11 Tf 72 380 Td (Additional body prose one two three four five six seven eight nine ten eleven.) Tj ET\n"
            b"BT /F1 11 Tf 72 364 Td (More regular body prose one two three four five six seven eight nine ten twelve.) Tj ET\n"
        )
        p1 = (
            b"0 0 0 rg\n"
            b"BT /F1 16 Tf 72 740 Td (2. Real Next Section) Tj ET\n"
            b"BT /F1 11 Tf 72 715 Td (Plain closing body prose across multiple lines so body font statistics are exact.) Tj ET\n"
            b"BT /F1 11 Tf 72 699 Td (Second plain body paragraph line confirming normal leading and font size.) Tj ET\n"
        )
        # Page 2: 2-column page divided by a vertical rule at x=296 (~20pt gutter < 2.2 * 13pt)
        p2 = (
            b"0 0 0 rg 0 0 0 RG 1 w\n"
            b"296 520 m 296 750 l S\n"
            b"BT /F1 13 Tf 210 720 Td (1.2 Left Col) Tj ET\n"
            b"BT /F1 13 Tf 305 720 Td (1.3 Right Col) Tj ET\n"
            b"BT /F1 11 Tf 60 695 Td (Left column body text first line wide.) Tj ET\n"
            b"BT /F1 11 Tf 60 679 Td (Left column body text second line wide.) Tj ET\n"
            b"BT /F1 11 Tf 60 663 Td (Left column body text third line wide.) Tj ET\n"
            b"BT /F1 11 Tf 305 695 Td (Right column body text first line.) Tj ET\n"
            b"BT /F1 11 Tf 305 679 Td (Right column body text second line.) Tj ET\n"
            b"BT /F1 11 Tf 305 663 Td (Right column body text third line.) Tj ET\n"
        )
        for st in (p0, p1, p2):
            pdf.pages.append(
                pikepdf.Page(pikepdf.Dictionary(Type=pikepdf.Name.Page, MediaBox=[0, 0, 612, 792], Resources=res, Contents=pdf.make_stream(st)))
            )
        pdf.save(inp_vec)

    stats_vec = DarkModeConverter("warm-charcoal", enhance="auto").convert(inp_vec, out_vec)
    assert stats_vec["pages_enhanced"] >= 1
    doc_v = pdfium.PdfDocument(str(out_vec))
    vec_titles = [it.get_title() for it in doc_v.get_toc()]
    doc_v.close()
    assert "1. Introduction" in vec_titles
    assert "1.1 Scope" in vec_titles
    assert "2. Real Next Section" in vec_titles
    assert "1.2 Left Col" in vec_titles, vec_titles
    assert "1.3 Right Col" in vec_titles, vec_titles
    assert not any("Adjacent cell" in t for t in vec_titles), vec_titles
    assert not any("Split Cell Adjacent" in t for t in vec_titles), vec_titles
    assert not any("Bordered Row" in t or "Second Row Label" in t for t in vec_titles), vec_titles
    assert not any("Document ID" in t or "Leader Entry" in t for t in vec_titles), vec_titles
    assert not any("Definitions of terms" in t or "Second sentence continues" in t for t in vec_titles), vec_titles

    # OCR 3 Tr stricter heading filtering check
    inp_ocr = tmp_path / "ocr_strict.pdf"
    out_ocr = tmp_path / "ocr_strict_dark.pdf"
    img = Image.new("RGB", (612, 792), (242, 238, 228))
    draw = ImageDraw.Draw(img)
    draw.rectangle([72, 80, 300, 100], fill=(70, 70, 70))
    with pikepdf.Pdf.new() as pdf:
        xobj = make_pdf_image_xobject(pdf, img)
        res = pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im0=pdf.make_indirect(xobj)), Font=pikepdf.Dictionary(F1=_make_font(pdf)))
        st_ocr = (
            b"q 612 0 0 792 0 0 cm /Im0 Do Q\n"
            b"0 0 0 rg BT 3 Tr /F1 18 Tf 72 700 Td (Chapter 1 Overview) Tj 0 Tr ET\n"
            b"0 0 0 rg BT 3 Tr /F1 11 Tf 72 650 Td (iii) Tj 0 Tr ET\n"
            b"0 0 0 rg BT 3 Tr /F1 11 Tf 72 610 Td (by Jane Doe and Coauthors) Tj 0 Tr ET\n"
            b"0 0 0 rg BT 3 Tr /F1 12 Tf 72 560 Td (METHODS AND MATERIALS) Tj 0 Tr ET\n"
            b"0 0 0 rg BT 3 Tr /F1 11 Tf 72 520 Td (Regular OCR prose paragraph line explaining the experiment cleanly.) Tj 0 Tr ET\n"
            b"0 0 0 rg BT 3 Tr /F1 11 Tf 72 504 Td (Second regular OCR prose line ensuring median body font size stays 11pt.) Tj 0 Tr ET\n"
        )
        pdf.pages.append(pikepdf.Page(pikepdf.Dictionary(Type=pikepdf.Name.Page, MediaBox=[0, 0, 612, 792], Resources=res, Contents=pdf.make_stream(st_ocr))))
        pdf.save(inp_ocr)

    DarkModeConverter("warm-charcoal", enhance="auto").convert(inp_ocr, out_ocr)
    doc_o = pdfium.PdfDocument(str(out_ocr))
    ocr_titles = [it.get_title() for it in doc_o.get_toc()]
    doc_o.close()
    assert ocr_titles == ["Chapter 1 Overview", "METHODS AND MATERIALS"], ocr_titles


def _encode_unicode_mapped_font(
    pdf: pikepdf.Pdf, strings: list[str]
) -> tuple[pikepdf.Dictionary, dict[str, bytes]]:
    """Build a non-builtin Type1 font with 1-to-1 ToUnicode char mapping and encoded byte strings."""
    char_to_code: dict[str, int] = {}
    code = 33
    bf_lines: list[str] = []
    encoded: dict[str, bytes] = {}
    for s in strings:
        buf = bytearray()
        for ch in s:
            if ch not in char_to_code:
                while code in (ord("("), ord(")"), ord("\\")):
                    code += 1
                char_to_code[ch] = code
                bf_lines.append(f"<{code:02X}> <{ord(ch):04X}>")
                code += 1
            buf.append(char_to_code[ch])
        encoded[s] = bytes(buf)
    cmap = (
        "/CIDInit /ProcSet findresource begin 12 dict begin begincmap\n"
        "/CIDSystemInfo << /Registry (Test) /Ordering (UCS) /Supplement 0 >> def\n"
        "/CMapName /TestUCS def /CMapType 2 def\n"
        "1 begincodespacerange <00> <FF> endcodespacerange\n"
        f"{len(bf_lines)} beginbfchar\n"
        + "\n".join(bf_lines)
        + "\nendbfchar\nendcmap CMapName currentdict /CMap defineresource pop end end\n"
    ).encode("ascii")
    font = pikepdf.Dictionary(
        Type=pikepdf.Name.Font,
        Subtype=pikepdf.Name.Type1,
        BaseFont=pikepdf.Name.TestMappedFont,
        FirstChar=32,
        LastChar=126,
        Widths=[600] * 95,
        ToUnicode=pdf.make_indirect(pdf.make_stream(cmap)),
    )
    return font, encoded


def test_p2_multicol_reading_order_span_merge_rules_specimens_and_ocr_noise(tmp_path: Path) -> None:
    """Verify band-aware 2-col ordering, centered+left span merges, rule prose/specimen guards, and OCR noise filtering."""
    inp = tmp_path / "p2_multicol.pdf"
    out = tmp_path / "p2_multicol_dark.pdf"

    s_b = "باب اول تعارف"
    s_c = "فصل دوم مباحث"
    s_p = "یہ ایک عام سادہ اردو پیراگراف کی سطر ہے جس میں مکمل جملے موجود ہیں"
    s_j = "جناب مثال متن اردو"
    # Visual LTR streams matching RTL BiDi extraction back to noisy Arabic/Urdu strings
    v_b = s_b[::-1]
    v_c = s_c[::-1]
    v_p = s_p[::-1]
    v_j = s_j[::-1]
    v_g = "ںاد یت"[::-1] + "2237777"
    v_h = "0كج -- رس 5ات"
    v_i = "70 ں ا جج ج 00 کر ت"
    v_k = "یسید ھت"[::-1]

    with pikepdf.Pdf.new() as pdf:
        f_reg = _make_font(pdf, "Helvetica")
        f_bold = _make_font(pdf, "Helvetica-Bold")
        f_urdu, uenc = _encode_unicode_mapped_font(pdf, [v_b, v_c, v_p, v_j, v_g, v_h, v_i, v_k])
        res = pikepdf.Dictionary(Font=pikepdf.Dictionary(F1=f_reg, F2=f_bold, FU=pdf.make_indirect(f_urdu)))

        # Page 0: centered spanning 2-line title + left-aligned 2-line span title + column headings above/below mid-page span banner
        p0_lines = [
            b"0 0 0 rg\n",
            b"BT /F2 20 Tf 60 740 Td (Wide Centered Spanning Title Across The Page Header) Tj ET\n",
            b"BT /F2 20 Tf 236 716 Td (Subline Center) Tj ET\n",
            b"BT /F2 16 Tf 72 670 Td (Very Wide Left Aligned Spanning Section Heading Extending Over Both) Tj ET\n",
            b"BT /F2 16 Tf 72 650 Td (Columns cleanly) Tj ET\n",
            # Upper band two-column prose + headings above mid-page span
            b"BT /F2 13 Tf 54 600 Td (1.1 Upper Left Heading) Tj ET\n",
            b"BT /F1 10 Tf 54 582 Td (Upper left body prose filling col zero width cleanly.) Tj ET\n",
            b"BT /F1 10 Tf 54 568 Td (Upper left body line two filling column zero cleanly.) Tj ET\n",
            b"BT /F1 10 Tf 54 554 Td (Upper left body line three filling column zero cleanly.) Tj ET\n",
            b"BT /F2 13 Tf 330 600 Td (1.2 Upper Right Heading) Tj ET\n",
            b"BT /F1 10 Tf 330 582 Td (Upper right body line one filling column one width.) Tj ET\n",
            b"BT /F1 10 Tf 330 568 Td (Upper right body line two filling column one width.) Tj ET\n",
            b"BT /F1 10 Tf 330 554 Td (Upper right body line three filling column one width.) Tj ET\n",
            # Mid-page wide spanning heading separating upper & lower 2-column bands
            b"BT /F2 15 Tf 72 480 Td (2. Full Width Mid Page Section Spanning Across Both Columns) Tj ET\n",
            b"BT /F2 13 Tf 54 430 Td (2.1 Lower Left Heading) Tj ET\n",
            b"BT /F1 10 Tf 54 412 Td (Lower left body prose line one filling col zero width.) Tj ET\n",
            b"BT /F1 10 Tf 54 398 Td (Lower left body prose line two filling col zero width.) Tj ET\n",
            b"BT /F2 13 Tf 330 430 Td (2.2 Lower Right Heading) Tj ET\n",
            b"BT /F1 10 Tf 330 412 Td (Lower right body prose line one filling col one width.) Tj ET\n",
            b"BT /F1 10 Tf 330 398 Td (Lower right body prose line two filling col one width.) Tj ET\n",
        ]

        # Page 1: PDF stream writes right column BEFORE left column + adds wrapped rule & foreign specimen
        p1_lines = [
            b"0 0 0 rg\n",
            # Column 1 emitted FIRST in stream
            b"BT /F2 15 Tf 330 720 Td (6. Implementation) Tj ET\n",
            b"BT /F2 13 Tf 330 680 Td (6.1 Runtime Detail) Tj ET\n",
            b"BT /F1 10 Tf 330 660 Td (Right column body prose line one here now.) Tj ET\n",
            b"BT /F1 10 Tf 330 645 Td (Right column body prose line two here now.) Tj ET\n",
            b"BT /F1 10 Tf 330 630 Td (Right column body prose line three here now.) Tj ET\n",
            # Column 0 emitted SECOND in stream
            b"BT /F2 15 Tf 54 720 Td (5. Analysis) Tj ET\n",
            b"BT /F2 13 Tf 54 680 Td (5.1 Sub Analysis) Tj ET\n",
            b"BT /F1 10 Tf 54 660 Td (Left column body prose line one here now.) Tj ET\n",
            b"BT /F1 10 Tf 54 645 Td (Left column body prose line two here now.) Tj ET\n",
            # Wrapped body-sized single-number rule prose (must NOT become a heading)
            b"BT /F1 10 Tf 54 580 Td (14. Numbered rule ending with) Tj ET\n",
            b"BT /F1 10 Tf 70 564 Td (hanging continuation prose line.) Tj ET\n",
            # Unbolded 12pt Arabic specimen inside predominantly 10pt Latin doc (must NOT become a heading)
            b"BT /FU 12 Tf 70 520 Td (" + uenc[v_j] + b") Tj ET\n",
        ]

        for st in (b"".join(p0_lines), b"".join(p1_lines)):
            pdf.pages.append(
                pikepdf.Page(pikepdf.Dictionary(Type=pikepdf.Name.Page, MediaBox=[0, 0, 612, 792], Resources=res, Contents=pdf.make_stream(st)))
            )
        pdf.save(inp)

    DarkModeConverter("warm-charcoal", enhance="auto").convert(inp, out)
    doc = pdfium.PdfDocument(str(out))
    titles = [it.get_title() for it in doc.get_toc()]
    doc.close()

    assert "Wide Centered Spanning Title Across The Page Header Subline Center" in titles, titles
    assert "Subline Center" not in titles, titles
    assert "Very Wide Left Aligned Spanning Section Heading Extending Over Both Columns cleanly" in titles, titles
    assert "Columns cleanly" not in titles, titles
    # Mid-page band order and page-1 column reading order
    assert titles.index("1.1 Upper Left Heading") < titles.index("1.2 Upper Right Heading")
    assert titles.index("1.2 Upper Right Heading") < titles.index("2. Full Width Mid Page Section Spanning Across Both Columns")
    assert titles.index("2. Full Width Mid Page Section Spanning Across Both Columns") < titles.index("2.1 Lower Left Heading")
    assert titles.index("5. Analysis") < titles.index("5.1 Sub Analysis") < titles.index("6. Implementation") < titles.index("6.1 Runtime Detail"), titles
    assert not any("14. Numbered rule" in t for t in titles), titles
    assert not any("جناب مثال" in t for t in titles), titles

    # Complex-script 3 Tr OCR noise filter check
    ocr_in = tmp_path / "p2_urdu_ocr.pdf"
    ocr_out = tmp_path / "p2_urdu_ocr_dark.pdf"
    scan = Image.new("RGB", (612, 792), (242, 238, 226))
    ImageDraw.Draw(scan).rectangle([80, 120, 500, 130], fill=(40, 40, 40))
    with pikepdf.Pdf.new() as pdf:
        xobj = make_pdf_image_xobject(pdf, scan)
        f_urdu, uenc = _encode_unicode_mapped_font(pdf, [v_b, v_c, v_p, v_j, v_g, v_h, v_i, v_k])
        res = pikepdf.Dictionary(
            XObject=pikepdf.Dictionary(Im0=pdf.make_indirect(xobj)),
            Font=pikepdf.Dictionary(FU=pdf.make_indirect(f_urdu)),
        )
        s0 = (
            b"q 612 0 0 792 0 0 cm /Im0 Do Q\n"
            + b"0 0 0 rg BT 3 Tr /FU 18 Tf 72 720 Td (" + uenc[v_b] + b") Tj 0 Tr ET\n"
            + b"0 0 0 rg BT 3 Tr /FU 24 Tf 72 650 Td (" + uenc[v_g] + b") Tj 0 Tr ET\n"
            + b"0 0 0 rg BT 3 Tr /FU 24 Tf 72 590 Td (" + uenc[v_h] + b") Tj 0 Tr ET\n"
            + b"0 0 0 rg BT 3 Tr /FU 24 Tf 72 530 Td (" + uenc[v_i] + b") Tj 0 Tr ET\n"
            + b"0 0 0 rg BT 3 Tr /FU 24 Tf 72 470 Td (" + uenc[v_k] + b") Tj 0 Tr ET\n"
            + b"0 0 0 rg BT 3 Tr /FU 12 Tf 72 410 Td (" + uenc[v_p] + b") Tj 0 Tr ET\n"
            + b"0 0 0 rg BT 3 Tr /FU 12 Tf 72 385 Td (" + uenc[v_p] + b") Tj 0 Tr ET\n"
        )
        s1 = (
            b"q 612 0 0 792 0 0 cm /Im0 Do Q\n"
            + b"0 0 0 rg BT 3 Tr /FU 18 Tf 72 720 Td (" + uenc[v_c] + b") Tj 0 Tr ET\n"
            + b"0 0 0 rg BT 3 Tr /FU 12 Tf 72 670 Td (" + uenc[v_p] + b") Tj 0 Tr ET\n"
            + b"0 0 0 rg BT 3 Tr /FU 12 Tf 72 645 Td (" + uenc[v_p] + b") Tj 0 Tr ET\n"
        )
        for st in (s0, s1):
            pdf.pages.append(
                pikepdf.Page(pikepdf.Dictionary(Type=pikepdf.Name.Page, MediaBox=[0, 0, 612, 792], Resources=res, Contents=pdf.make_stream(st)))
            )
        pdf.save(ocr_in)

    DarkModeConverter("warm-charcoal", enhance="auto").convert(ocr_in, ocr_out)
    doc_o = pdfium.PdfDocument(str(ocr_out))
    ocr_titles = [it.get_title() for it in doc_o.get_toc()]
    doc_o.close()
    assert ocr_titles == ["باب اول تعارف", "فصل دوم مباحث"], ocr_titles

