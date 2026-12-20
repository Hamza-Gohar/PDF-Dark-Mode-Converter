"""Comprehensive test suite for opt-in PDF and DOCX complete watermark removal."""

from __future__ import annotations

import io
import shutil
import sys
import tracemalloc
import zipfile
from pathlib import Path
from typing import Dict, List

import numpy as np
import pikepdf
import pypdfium2 as pdfium
import pytest
from lxml import etree
from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from darkpdf_core.cli import EXIT_OK, EXIT_USAGE, build_parser, main as cli_main
from darkpdf_core.colors import hex_to_rgb, wcag_contrast, wcag_luminance
from darkpdf_core.converter import DarkModeConverter
from darkpdf_core.docx_converter import DocxDarkModeConverter, R_STRICT, R_TRANS, W_STRICT, W_TRANS
from darkpdf_core.images import make_pdf_image_xobject
from darkpdf_core.progress import ProgressUpdate
from tests.verify_pdf import audit_pdf_pixels

REL_PKG = "http://schemas.openxmlformats.org/package/2006/relationships"
REL_OFFICE = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
CT_PKG = "http://schemas.openxmlformats.org/package/2006/content-types"


def _make_font(pdf: pikepdf.Pdf, name: str = "Helvetica") -> pikepdf.Dictionary:
    return pikepdf.Dictionary(
        Type=pikepdf.Name.Font,
        Subtype=pikepdf.Name.Type1,
        BaseFont=pikepdf.Name(f"/{name}"),
    )


def _extract_pdf_text(pdf_path: Path, page_idx: int = 0) -> str:
    doc = pdfium.PdfDocument(str(pdf_path))
    try:
        tp = doc[page_idx].get_textpage()
        try:
            return tp.get_text_range()
        finally:
            tp.close()
    finally:
        doc.close()


def _render_rgb01(pdf_path: Path, page_idx: int = 0, scale: float = 1.0) -> np.ndarray:
    doc = pdfium.PdfDocument(str(pdf_path))
    try:
        bm = doc[page_idx].render(scale=scale)
        try:
            return np.asarray(bm.to_pil().convert("RGB"), dtype=np.float32) / 255.0
        finally:
            bm.close()
    finally:
        doc.close()


def _build_docx(out_path: Path, extra_parts: Dict[str, bytes]) -> Path:
    W = W_TRANS
    R = R_TRANS
    if any(b"purl.oclc.org/ooxml/wordprocessingml/main" in v for v in extra_parts.values()):
        W = W_STRICT
        R = R_STRICT
    rels_office = (
        "http://purl.oclc.org/ooxml/officeDocument/relationships"
        if W == W_STRICT
        else "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    )
    parts = dict(extra_parts)
    if "[Content_Types].xml" not in parts:
        overrides = []
        for p in parts:
            if p == "word/document.xml":
                overrides.append(
                    f'<Override PartName="/{p}" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
                )
            elif p.startswith("word/header") and p.endswith(".xml"):
                overrides.append(
                    f'<Override PartName="/{p}" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.header+xml"/>'
                )
            elif p.startswith("word/footer") and p.endswith(".xml"):
                overrides.append(
                    f'<Override PartName="/{p}" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.footer+xml"/>'
                )
            elif p == "word/styles.xml":
                overrides.append(
                    f'<Override PartName="/{p}" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.styles+xml"/>'
                )
        parts["[Content_Types].xml"] = (
            f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            f'<Types xmlns="{CT_PKG}">'
            f'<Default Extension="rels" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.relationships+xml"/>'
            f'<Default Extension="xml" ContentType="application/xml"/>'
            f'<Default Extension="png" ContentType="image/png"/>'
            f'<Default Extension="jpg" ContentType="image/jpeg"/>'
            f'<Default Extension="svg" ContentType="image/svg+xml"/>'
            f'{"".join(overrides)}'
            f"</Types>"
        ).encode("utf-8")
    if "_rels/.rels" not in parts:
        parts["_rels/.rels"] = (
            f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            f'<Relationships xmlns="{REL_PKG}">'
            f'<Relationship Id="rId1" Type="{rels_office}/officeDocument" Target="word/document.xml"/>'
            f"</Relationships>"
        ).encode("utf-8")
    with zipfile.ZipFile(out_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in parts.items():
            zf.writestr(name, data)
    return out_path


def _make_rels_xml(items: list[tuple[str, str, str]]) -> bytes:
    rows = "".join(f'<Relationship Id="{rid}" Type="{rtype}" Target="{tgt}"/>' for rid, rtype, tgt in items)
    return f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?><Relationships xmlns="{REL_PKG}">{rows}</Relationships>'.encode("utf-8")


# ---------------------------------------------------------------------------
# 1. Default-off contract, CLI flags, conflicts, & constructor validation
# ---------------------------------------------------------------------------


def test_watermark_removal_default_off_cli_and_validation(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert build_parser().parse_args([]).watermarks == "dim"
    assert build_parser().parse_args(["doc.pdf"]).remove_watermarks is False

    with pytest.raises(ValueError):
        DarkModeConverter(watermarks="invalid-mode")
    with pytest.raises(ValueError):
        DarkModeConverter(mode="invalid-engine")
    with pytest.raises(ValueError):
        DocxDarkModeConverter(watermarks="invalid-mode")

    # Build simple PDF with an explicit /Artifact /Watermark
    pdf_in = tmp_path / "sample.pdf"
    with pikepdf.Pdf.new() as pdf:
        pg = pdf.add_blank_page(page_size=(400, 400))
        pg.Resources = pikepdf.Dictionary(Font=pikepdf.Dictionary(F1=_make_font(pdf)))
        pg.Contents = pdf.make_stream(
            b"/Artifact << /Type /Pagination /Subtype /Watermark >> BDC 0.8 0.8 0.8 rg BT /F1 28 Tf 80 180 Td (CONFIDENTIAL) Tj ET EMC\n"
            b"0 0 0 rg BT /F1 12 Tf 40 320 Td (Body Line) Tj ET\n"
        )
        pdf.save(pdf_in)

    # Default CLI leaves watermark intact (remover OFF by default)
    default_out = tmp_path / "sample_default.pdf"
    assert cli_main([str(pdf_in), "--out", str(default_out)]) == EXIT_OK
    out_txt = capsys.readouterr().out
    assert "watermarks_dimmed=" in out_txt
    assert "watermarks_removed=" not in out_txt
    assert "CONFIDENTIAL" in _extract_pdf_text(default_out)

    # Conflicting flags -> EXIT_USAGE (2)
    assert cli_main([str(pdf_in), "--remove-watermarks", "--watermarks", "dim"]) == EXIT_USAGE
    assert cli_main([str(pdf_in), "--remove-watermarks", "--watermarks", "keep-original"]) == EXIT_USAGE

    # Consistent flags (--remove-watermarks + --watermarks remove) -> EXIT_OK and removed
    rm_out = tmp_path / "sample_removed.pdf"
    assert cli_main([str(pdf_in), "--remove-watermarks", "--watermarks", "remove", "--out", str(rm_out)]) == EXIT_OK
    rm_stdout = capsys.readouterr().out
    assert "watermarks_removed=1" in rm_stdout
    txt = _extract_pdf_text(rm_out)
    assert "CONFIDENTIAL" not in txt
    assert "Body Line" in txt


# ---------------------------------------------------------------------------
# 2. PDF Layer 1: BDC/BMC, OCG/OCMD (including hidden), PieceInfo, Annots
# ---------------------------------------------------------------------------


def test_pdf_layer1_metadata_ocg_bdc_and_annotations_removal(tmp_path: Path) -> None:
    inp = tmp_path / "layer1.pdf"
    out = tmp_path / "layer1_clean.pdf"

    with pikepdf.Pdf.new() as pdf:
        pg = pdf.add_blank_page(page_size=(600, 800))
        font = _make_font(pdf)

        ocg_wm = pdf.make_indirect(
            pikepdf.Dictionary(
                Type=pikepdf.Name.OCG,
                Name="Draft Watermark",
                Usage=pikepdf.Dictionary(PageElement=pikepdf.Dictionary(Subtype=pikepdf.Name("/Watermark"))),
            )
        )
        ocg_hidden_print_wm = pdf.make_indirect(
            pikepdf.Dictionary(
                Type=pikepdf.Name.OCG,
                Name="Watermark Layer",
                Usage=pikepdf.Dictionary(CreatorInfo=pikepdf.Dictionary(Subtype=pikepdf.Name("/Watermark"))),
            )
        )
        ocg_keep = pdf.make_indirect(pikepdf.Dictionary(Type=pikepdf.Name.OCG, Name="Background"))
        ocmd_alloff = pdf.make_indirect(
            pikepdf.Dictionary(Type=pikepdf.Name.OCMD, P=pikepdf.Name.AllOff, OCGs=pikepdf.Array([ocg_wm]))
        )
        pdf.Root[pikepdf.Name.OCProperties] = pikepdf.Dictionary(
            OCGs=pikepdf.Array([ocg_wm, ocg_hidden_print_wm, ocg_keep]),
            D=pikepdf.Dictionary(
                BaseState=pikepdf.Name.ON,
                ON=pikepdf.Array([ocg_wm, ocg_keep]),
                OFF=pikepdf.Array([ocg_hidden_print_wm]),
                Order=pikepdf.Array([ocg_wm, ocg_hidden_print_wm, ocg_keep]),
            ),
        )

        # Form with Adobe /PieceInfo Watermark
        fm_pi = pdf.make_stream(b"0.7 0.7 0.7 rg BT /F1 36 Tf 100 400 Td (PIECEINFO_WM) Tj ET")
        fm_pi[pikepdf.Name.Type] = pikepdf.Name.XObject
        fm_pi[pikepdf.Name.Subtype] = pikepdf.Name.Form
        fm_pi[pikepdf.Name.BBox] = [0, 0, 600, 800]
        fm_pi[pikepdf.Name.Resources] = pikepdf.Dictionary(Font=pikepdf.Dictionary(F1=font))
        fm_pi[pikepdf.Name.PieceInfo] = pikepdf.Dictionary(
            ADBE_CompoundType=pikepdf.Dictionary(Private=pikepdf.Name("/Watermark"))
        )

        # /Watermark annotation + keyword /Stamp with /Popup + benign corner "Approved" /Stamp + /Link
        wm_annot = pdf.make_indirect(
            pikepdf.Dictionary(
                Type=pikepdf.Name.Annot,
                Subtype=pikepdf.Name("/Watermark"),
                Rect=[100, 350, 500, 450],
                Contents="WATERMARK_ANNOT",
            )
        )
        popup_annot = pdf.make_indirect(
            pikepdf.Dictionary(Type=pikepdf.Name.Annot, Subtype=pikepdf.Name.Popup, Rect=[50, 50, 150, 100])
        )
        stamp_wm = pdf.make_indirect(
            pikepdf.Dictionary(
                Type=pikepdf.Name.Annot,
                Subtype=pikepdf.Name.Stamp,
                Name=pikepdf.Name.Draft,
                Rect=[100, 200, 400, 300],
                Popup=popup_annot,
            )
        )
        popup_annot[pikepdf.Name.Parent] = stamp_wm

        stamp_keep = pdf.make_indirect(
            pikepdf.Dictionary(
                Type=pikepdf.Name.Annot,
                Subtype=pikepdf.Name.Stamp,
                Name=pikepdf.Name.Approved,
                Rect=[460, 720, 570, 770],
                CA=1.0,
            )
        )
        link_keep = pdf.make_indirect(
            pikepdf.Dictionary(Type=pikepdf.Name.Annot, Subtype=pikepdf.Name.Link, Rect=[50, 700, 200, 720])
        )

        pg[pikepdf.Name.Annots] = pikepdf.Array([wm_annot, stamp_wm, popup_annot, stamp_keep, link_keep])
        pg.Resources = pikepdf.Dictionary(
            Font=pikepdf.Dictionary(F1=font),
            XObject=pikepdf.Dictionary(FmPI=pdf.make_indirect(fm_pi)),
            Properties=pikepdf.Dictionary(OCWm=ocg_wm, OCHid=ocg_hidden_print_wm, OCKeep=ocg_keep, OCmdOff=ocmd_alloff),
        )
        stream = (
            b"/Watermark BMC 0.8 0.8 0.8 rg BT /F1 30 Tf 100 500 Td (BMC_WM) Tj ET EMC\n"
            b"/OC /OCWm BDC /Span BDC 0.8 0.8 0.8 rg BT /F1 30 Tf 100 450 Td (OCG_WM) Tj ET EMC EMC\n"
            b"/OC /OCHid BDC 0.8 0.8 0.8 rg BT /F1 30 Tf 100 400 Td (HIDDEN_OCG_WM) Tj ET EMC\n"
            b"/OC /OCKeep BDC 0 0 0 rg BT /F1 14 Tf 60 720 Td (KEPT_BACKGROUND_TEXT) Tj ET EMC\n"
            b"/OC /OCmdOff BDC 0 0 0 rg BT /F1 14 Tf 60 690 Td (KEPT_ALLOFF_TEXT) Tj ET EMC\n"
            b"/FmPI Do\n"
            # Unbalanced clip inside BDC followed by body text inside clip
            b"/Artifact << /Subtype /Watermark >> BDC 0 0 600 800 re W n 0.7 0.7 0.7 rg BT /F1 24 Tf 100 300 Td (CLIP_BDC_WM) Tj ET EMC\n"
            b"0 0 0 rg BT /F1 14 Tf 60 650 Td (BODY_SURVIVES) Tj ET\n"
        )
        pg.Contents = pdf.make_stream(stream)
        pdf.save(inp)

    stats = DarkModeConverter("warm-charcoal", watermarks="remove", enhance="off").convert(inp, out)
    assert stats["watermarks_dimmed"] == 0
    assert stats["watermarks_removed"] >= 7

    txt = _extract_pdf_text(out)
    for gone in ("BMC_WM", "OCG_WM", "OCG_WM", "PIECEINFO_WM", "CLIP_BDC_WM"):
        assert gone not in txt
    assert "KEPT_BACKGROUND_TEXT" in txt
    assert "KEPT_ALLOFF_TEXT" in txt
    assert "BODY_SURVIVES" in txt

    raw_bytes = out.read_bytes()
    assert b"HIDDEN_OCG_WM" not in raw_bytes

    with pikepdf.open(out) as chk:
        annots = chk.pages[0]["/Annots"]
        subtypes = [str(a.get("/Subtype")) for a in annots]
        assert "/Watermark" not in subtypes
        assert "/Popup" not in subtypes
        assert len(annots) == 2  # stamp_keep + link_keep
        assert any(str(a.get("/Name")) == "/Approved" for a in annots)
        ocgs = chk.Root["/OCProperties"]["/OCGs"]
        ocg_names = [str(g.get("/Name")) for g in ocgs]
        assert "Background" in ocg_names
        assert "Draft Watermark" not in ocg_names
        assert "Watermark Layer" not in ocg_names

    assert not audit_pdf_pixels(out, "warm-charcoal", dpi=100)["failures"]


# ---------------------------------------------------------------------------
# 3. PDF Layer 2: Images, /SMask /Decode [1 0], shared logo split, Multiply
# ---------------------------------------------------------------------------


def test_pdf_layer2_image_smask_decode_shared_logo_and_purge(tmp_path: Path) -> None:
    inp = tmp_path / "img_wm.pdf"
    out = tmp_path / "img_wm_clean.pdf"

    # Shared red/white logo used as BOTH opaque corner logo (ca=1.0) and translucent center watermark (ca=0.1)
    logo = Image.new("RGB", (100, 100), (255, 255, 255))
    ld = ImageDraw.Draw(logo)
    ld.rectangle([15, 15, 85, 85], fill=(200, 30, 30))

    # Separate /SMask with /Decode [1, 0] (0xd0 -> inverted 47/255 = 0.184 alpha!)
    smask_im = Image.new("RGB", (120, 120), (140, 140, 140))

    # Multiply pale stamp image
    mult_im = Image.new("RGB", (160, 120), (255, 255, 255))
    md = ImageDraw.Draw(mult_im)
    md.rectangle([20, 30, 140, 90], fill=(210, 210, 210))

    with pikepdf.Pdf.new() as pdf:
        pg = pdf.add_blank_page(page_size=(600, 800))
        logo_xo = pdf.make_indirect(make_pdf_image_xobject(pdf, logo, prefer_jpeg=False))

        sm_base = make_pdf_image_xobject(pdf, smask_im, prefer_jpeg=False)
        sm = pdf.make_stream(b"\xd0" * (120 * 120))
        sm[pikepdf.Name.Type] = pikepdf.Name.XObject
        sm[pikepdf.Name.Subtype] = pikepdf.Name.Image
        sm[pikepdf.Name.Width] = 120
        sm[pikepdf.Name.Height] = 120
        sm[pikepdf.Name.ColorSpace] = pikepdf.Name.DeviceGray
        sm[pikepdf.Name.BitsPerComponent] = 8
        sm[pikepdf.Name.Decode] = pikepdf.Array([1, 0])
        sm_base[pikepdf.Name.SMask] = pdf.make_indirect(sm)
        sm_xo = pdf.make_indirect(sm_base)

        mult_xo = pdf.make_indirect(make_pdf_image_xobject(pdf, mult_im, prefer_jpeg=False))

        # 1-bit /ImageMask watermark
        imask = pdf.make_stream(b"\xff" * 8)
        imask[pikepdf.Name.Type] = pikepdf.Name.XObject
        imask[pikepdf.Name.Subtype] = pikepdf.Name.Image
        imask[pikepdf.Name.ImageMask] = True
        imask[pikepdf.Name.Width] = 8
        imask[pikepdf.Name.Height] = 8
        imask[pikepdf.Name.BitsPerComponent] = 1
        imask_xo = pdf.make_indirect(imask)

        pg.Resources = pikepdf.Dictionary(
            Font=pikepdf.Dictionary(F1=_make_font(pdf)),
            XObject=pikepdf.Dictionary(ImLogo=logo_xo, ImSm=sm_xo, ImMul=mult_xo, ImMask=imask_xo),
            ExtGState=pikepdf.Dictionary(
                GS10=pikepdf.Dictionary(ca=0.10, CA=0.10),
                GSFull=pikepdf.Dictionary(ca=1.0, CA=1.0),
                GSMul=pikepdf.Dictionary(BM=pikepdf.Name.Multiply),
            ),
        )
        stream = (
            b"q /GSFull gs 60 0 0 60 510 720 cm /ImLogo Do Q\n"  # Corner opaque logo -> KEEP
            b"q /GS10 gs 240 0 0 240 180 280 cm /ImLogo Do Q\n"  # Center low-alpha watermark -> REMOVE
            b"q /GSFull gs 220 0 0 220 190 290 cm /ImSm Do Q\n"  # /SMask Decode [1,0] -> REMOVE
            b"0 0 0 rg BT /F1 14 Tf 180 400 Td (Body text under multiply stamp) Tj ET\n"
            b"q /GSMul gs 260 0 0 200 170 310 cm /ImMul Do Q\n"  # Multiply stamp over text -> REMOVE
            b"q /GS10 gs 0.8 0.8 0.8 rg 120 0 0 120 240 340 cm /ImMask Do Q\n"  # ImageMask watermark -> REMOVE
        )
        pg.Contents = pdf.make_stream(stream)
        pdf.save(inp)

    stats = DarkModeConverter("warm-charcoal", watermarks="remove", enhance="off").convert(inp, out)
    assert stats["watermarks_removed"] == 4

    with pikepdf.open(out) as chk:
        xobjs = chk.pages[0].Resources.get("/XObject", {})
        # Only the kept corner logo (adapted as ImLogo_dm) remains in XObject resources!
        assert len(xobjs) == 1
        assert any("ImLogo" in str(k) for k in xobjs.keys())

    # Corner logo at (510..570, 720..780) -> PIL y=(20..80) still has red pixels; center watermark area is clean theme bg
    ren = _render_rgb01(out, 0, scale=1.0)
    corner_crop = ren[30:70, 520:560]
    assert float(np.max(corner_crop[..., 0] - corner_crop[..., 2])) > 0.15, "Opaque corner logo was falsely removed!"
    # Below body text at (220..360, 320..370) -> PIL y=(430..480) has zero watermark pixels (pure #16181D bg)
    clean_center = ren[430:480, 220:360]
    bg_rgb = np.array([22.0 / 255.0, 24.0 / 255.0, 29.0 / 255.0], dtype=np.float32)
    assert float(np.max(np.std(clean_center, axis=(0, 1)))) < 0.005, "Watermark pixel residue remained in page center!"
    assert float(np.max(np.abs(clean_center - bg_rgb))) < 0.015, "Page center did not match clean theme background!"


# ---------------------------------------------------------------------------
# 4. PDF Layer 3 & 4: LibreOffice Transparency Forms, BBox guard, Per-Glyph & Mixed BT..ET
# ---------------------------------------------------------------------------


def test_pdf_layer3_forms_bbox_guard_and_layer4_text_variants(tmp_path: Path) -> None:
    inp = tmp_path / "forms_text.pdf"
    out = tmp_path / "forms_text_clean.pdf"

    with pikepdf.Pdf.new() as pdf:
        font = _make_font(pdf)

        # 1) LibreOffice-style Transparency Group Form (ca=0.5, inherited #C0C0C0 fill, outlined paths)
        fm_lo = pdf.make_stream(b"150 300 m 450 300 l 450 480 l 150 480 l h f*")
        fm_lo[pikepdf.Name.Type] = pikepdf.Name.XObject
        fm_lo[pikepdf.Name.Subtype] = pikepdf.Name.Form
        fm_lo[pikepdf.Name.BBox] = [120, 250, 480, 520]
        fm_lo[pikepdf.Name.Group] = pikepdf.Dictionary(S=pikepdf.Name("/Transparency"), CS=pikepdf.Name.DeviceRGB, K=True)

        # 2) Corner logo inside a FULL-PAGE BBox [0 0 600 800] Form -> painted_vbbox is corner -> MUST SURVIVE!
        fm_corner = pdf.make_stream(b"0.1 0.3 0.7 rg 20 740 40 40 re f")
        fm_corner[pikepdf.Name.Type] = pikepdf.Name.XObject
        fm_corner[pikepdf.Name.Subtype] = pikepdf.Name.Form
        fm_corner[pikepdf.Name.BBox] = [0, 0, 600, 800]

        # 3) Wrapper Form (with omitted /Resources, inheriting /F1!) containing body text + inner watermark image
        wm_inner_img = make_pdf_image_xobject(pdf, Image.new("RGB", (40, 40), (200, 200, 200)), prefer_jpeg=False)
        fm_wrap = pdf.make_stream(
            b"0 0 0 rg BT /F1 12 Tf 60 660 Td (WrapperBodyText) Tj ET\n"
            b"q /GS15 gs 200 0 0 200 200 300 cm /ImIn Do Q\n"
        )
        fm_wrap[pikepdf.Name.Type] = pikepdf.Name.XObject
        fm_wrap[pikepdf.Name.Subtype] = pikepdf.Name.Form
        fm_wrap[pikepdf.Name.BBox] = [0, 0, 600, 800]

        pg = pdf.add_blank_page(page_size=(600, 800))
        pg.Resources = pikepdf.Dictionary(
            Font=pikepdf.Dictionary(F1=font),
            XObject=pikepdf.Dictionary(
                FmLO=pdf.make_indirect(fm_lo),
                FmCorner=pdf.make_indirect(fm_corner),
                FmWrap=pdf.make_indirect(fm_wrap),
                ImIn=pdf.make_indirect(wm_inner_img),
            ),
            ExtGState=pikepdf.Dictionary(
                GS50=pikepdf.Dictionary(ca=0.5, CA=0.5),
                GS15=pikepdf.Dictionary(ca=0.15, CA=0.15),
                GS20=pikepdf.Dictionary(ca=0.20, CA=0.20),
            ),
        )
        stream = (
            b"0.753 0.753 0.753 rg q /GS50 gs /FmLO Do Q\n"
            b"q /GS50 gs /FmCorner Do Q\n"
            b"/FmWrap Do\n"
            # Diagonal 45-degree opaque silver vector text watermark
            b"0.75 0.75 0.75 rg BT /F1 36 Tf 0.707 0.707 -0.707 0.707 180 260 Tm (DIAGONAL_WM) Tj ET\n"
            # Per-glyph split "DRAFT" watermark at ca=0.20 -> cluster must remove ALL 5 glyphs!
            b"q /GS20 gs 0 0 0 rg BT /F1 30 Tf 200 500 Td (D) Tj 24 0 Td (R) Tj 24 0 Td (A) Tj 24 0 Td (F) Tj 24 0 Td (T) Tj ET Q\n"
            # Mixed BT..ET with kept title, removed pale watermark overlapping body text, and kept body text!
            b"0 0 0 rg BT /F1 12 Tf 1 0 0 1 150 400 Tm (UnderneathMixedBody) Tj ET\n"
            b"0 0 0 rg BT /F1 12 Tf 14 TL 60 620 Td (MixedTitle) Tj "
            b"0.82 0.82 0.82 rg /F1 28 Tf 1 0 0 1 150 400 Tm (MIXED_BIG_WM) Tj "
            b"0 0 0 rg /F1 12 Tf 1 0 0 1 60 600 Tm (MixedBodyAfter) Tj ET\n"
            # Invisible 3 Tr OCR text -> MUST SURVIVE!
            b"0 0 0 rg BT 3 Tr /F1 12 Tf 60 560 Td (SearchableOCRToken) Tj 0 Tr ET\n"
        )
        pg.Contents = pdf.make_stream(stream)
        pdf.save(inp)

    stats = DarkModeConverter("warm-charcoal", watermarks="remove", enhance="off").convert(inp, out)
    assert stats["watermarks_removed"] >= 5

    txt = _extract_pdf_text(out)
    assert "WrapperBodyText" in txt
    assert "MixedTitle" in txt
    assert "MixedBodyAfter" in txt
    assert "SearchableOCRToken" in txt
    assert "DIAGONAL_WM" not in txt
    assert "MIXED_BIG_WM" not in txt
    for ch in ("D", "R", "A", "F", "T"):
        assert f"\n{ch}\n" not in txt and "DRAFT" not in txt

    ren = _render_rgb01(out, 0, scale=1.0)
    # Corner Form blue badge at (20..60, 740..780) -> PIL y=(20..60) survived!
    corner_px = ren[30:50, 30:50]
    assert float(np.mean(corner_px[..., 2] - corner_px[..., 0])) > 0.15, "Full-page BBox corner Form was falsely removed!"
    # Central FmLO area (260..340, 320..380) -> PIL y=(420..480) is clean bg
    mid_px = ren[420:480, 260:340]
    bg_rgb = np.array([22.0 / 255.0, 24.0 / 255.0, 29.0 / 255.0], dtype=np.float32)
    assert float(np.max(np.std(mid_px, axis=(0, 1)))) < 0.005
    assert float(np.max(np.abs(mid_px - bg_rgb))) < 0.015

    assert not audit_pdf_pixels(out, "warm-charcoal", dpi=100)["failures"]


# ---------------------------------------------------------------------------
# 5. PDF Raster Mode, Auto Fallback, /Rotate 90, Enhancer, Encryption, Already-Dark, Scale, False-Positive Guards
# ---------------------------------------------------------------------------


def test_pdf_raster_fallback_rotate_enhancer_encrypted_dark_and_guards(tmp_path: Path) -> None:
    # A) Flat PDF with huge diagonal watermark + ShadingType 4 fallback + /Rotate 90 + Encryption + False-positive guards
    raw_pdf = tmp_path / "complex_wm.pdf"
    enc_pdf = tmp_path / "complex_wm_enc.pdf"

    with pikepdf.Pdf.new() as pdf:
        font = _make_font(pdf)
        mesh_bytes = bytes([0, 0, 0, 0, 0, 255, 255, 255, 0, 255, 0, 255, 255, 255, 0, 0, 255, 0, 255, 255, 255, 0])
        sh4 = pdf.make_indirect(
            pikepdf.Stream(
                pdf,
                mesh_bytes,
                ShadingType=4,
                ColorSpace=pikepdf.Name.DeviceRGB,
                BitsPerCoordinate=8,
                BitsPerComponent=8,
                BitsPerFlag=8,
                Decode=pikepdf.Array([0, 100, 0, 100, 0, 1, 0, 1, 0, 1]),
            )
        )
        res = pikepdf.Dictionary(
            Font=pikepdf.Dictionary(F1=font),
            Shading=pikepdf.Dictionary(Sh4=sh4),
            ExtGState=pikepdf.Dictionary(GS20=pikepdf.Dictionary(ca=0.20, CA=0.20)),
        )
        for pno in range(2):
            pg = pdf.add_blank_page(page_size=(600, 800))
            if pno == 0:
                pg[pikepdf.Name.Rotate] = 90
            sh_cmd = b"q 40 40 80 80 re W n /Sh4 sh Q\n" if pno == 1 else b""
            s = (
                # Giant watermark -> must NOT become H1/bookmark AND must vanish in both vector and raster!
                b"0.78 0.78 0.78 rg BT /F1 48 Tf 0.707 0.707 -0.707 0.707 150 240 Tm (SECRET_WM) Tj ET\n"
                # Dark banner holding bright white text -> MUST SURVIVE!
                b"q 0.1 0.16 0.29 rg 40 680 300 60 re f Q\n"
                b"1 1 1 rg BT /F1 18 Tf 60 700 Td (1. Real Heading Banner) Tj ET\n"
                # 90-degree vertical Y-axis label + 10pt 45-degree black tick label -> MUST SURVIVE!
                b"0 0 0 rg BT /F1 11 Tf 0 1 -1 0 30 350 Tm (YAxisTitle90) Tj ET\n"
                b"0 0 0 rg BT /F1 9 Tf 0.707 0.707 -0.707 0.707 90 120 Tm (Jan24) Tj ET\n"
                # Translucent scientific confidence band polygon (ca=0.20) -> MUST SURVIVE!
                b"q /GS20 gs 0.2 0.4 0.8 rg 100 180 m 220 210 l 220 190 l 100 160 l h f Q\n"
                # Repeating header/footer -> MUST SURVIVE!
                b"0 0 0 rg BT /F1 10 Tf 60 760 Td (Journal Header) Tj ET\n"
                b"0 0 0 rg BT /F1 10 Tf 60 30 Td (Page Footer) Tj ET\n"
                # Body prose -> MUST SURVIVE!
                b"0 0 0 rg BT /F1 11 Tf 60 600 Td (Real body paragraph text here.) Tj ET\n"
                + sh_cmd
            )
            pg.Resources = res
            pg.Contents = pdf.make_stream(s)
        pdf.save(raw_pdf)
        pdf.save(enc_pdf, encryption=pikepdf.Encryption(user="pw123", owner="own456"))

    # Auto mode (page 0 vector Rotate=90, page 1 raster fallback) + enhance="auto" + password
    out_auto = tmp_path / "complex_wm_auto.pdf"
    st_auto = DarkModeConverter("warm-charcoal", mode="auto", watermarks="remove", enhance="auto", raster_dpi=120).convert(
        enc_pdf, out_auto, password="pw123"
    )
    assert st_auto["vector_pages"] == 1
    assert st_auto["raster_pages"] == 1
    assert st_auto["watermarks_removed"] >= 2
    assert st_auto["stripped_encryption"] is True

    assert "SECRET_WM" not in _extract_pdf_text(out_auto, 0)
    assert "Real Heading Banner" in _extract_pdf_text(out_auto, 0)
    assert "YAxisTitle90" in _extract_pdf_text(out_auto, 0)
    assert "Jan24" in _extract_pdf_text(out_auto, 0)
    assert "Journal Header" in _extract_pdf_text(out_auto, 0)
    assert "Page Footer" in _extract_pdf_text(out_auto, 0)
    assert b"SECRET_WM" not in out_auto.read_bytes()

    # Check page 1 (raster fallback) has no bright watermark pixels in center
    p1_ren = _render_rgb01(out_auto, 1, scale=1.0)
    p1_center = p1_ren[350:480, 260:400]
    assert float(np.max(np.std(p1_center, axis=(0, 1)))) < 0.01
    assert float(np.mean(np.abs(p1_center - np.array([22.0 / 255.0, 24.0 / 255.0, 29.0 / 255.0])))) < 0.02

    # Enhancer bookmarks must NOT include SECRET_WM
    doc = pdfium.PdfDocument(str(out_auto))
    toc_titles = [t.get_title() for t in doc.get_toc()]
    doc.close()
    assert not any("SECRET_WM" in t for t in toc_titles)

    # Full raster mode (--mode raster --remove-watermarks)
    out_rast = tmp_path / "complex_wm_rast.pdf"
    st_rast = DarkModeConverter("warm-charcoal", mode="raster", watermarks="remove", raster_dpi=100).convert(
        raw_pdf, out_rast
    )
    assert st_rast["raster_pages"] == 2
    assert st_rast["watermarks_removed"] >= 2
    assert not audit_pdf_pixels(out_rast, "warm-charcoal", dpi=100)["failures"]

    # Already-dark PDF (converted first with dim) re-run with watermarks="remove"
    out_dim = tmp_path / "complex_dim.pdf"
    DarkModeConverter("warm-charcoal", mode="vector", watermarks="dim", enhance="off").convert(raw_pdf, out_dim)
    assert "SECRET_WM" in _extract_pdf_text(out_dim, 0)
    out_dark_clean = tmp_path / "complex_dark_clean.pdf"
    st_dark = DarkModeConverter("warm-charcoal", mode="vector", watermarks="remove", enhance="off").convert(
        out_dim, out_dark_clean
    )
    assert st_dark["skipped_dark"] == 2
    assert st_dark["watermarks_removed"] >= 2
    assert "SECRET_WM" not in _extract_pdf_text(out_dark_clean, 0)
    assert "Real Heading Banner" in _extract_pdf_text(out_dark_clean, 0)


def test_pdf_60page_scale_memory_and_progress(tmp_path: Path) -> None:
    src = tmp_path / "big_wm.pdf"
    out = tmp_path / "big_wm_clean.pdf"
    wm_im = Image.new("RGBA", (150, 150), (150, 150, 150, 40))

    with pikepdf.Pdf.new() as pdf:
        font = _make_font(pdf)
        xo = pdf.make_indirect(make_pdf_image_xobject(pdf, wm_im, prefer_jpeg=False))
        res = pikepdf.Dictionary(Font=pikepdf.Dictionary(F1=font), XObject=pikepdf.Dictionary(ImW=xo))
        for i in range(60):
            pg = pdf.add_blank_page(page_size=(600, 800))
            pg.Resources = res
            pg.Contents = pdf.make_stream(
                f"q 240 0 0 240 180 280 cm /ImW Do Q\n0 0 0 rg BT /F1 12 Tf 72 720 Td (Page {i + 1}) Tj ET\n".encode("ascii")
            )
        pdf.save(src)

    events: List[ProgressUpdate] = []
    tracemalloc.start()
    stats = DarkModeConverter("warm-charcoal", watermarks="remove", enhance="off").convert(
        src, out, progress_callback=events.append
    )
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()

    assert stats["pages"] == 60
    assert stats["watermarks_removed"] == 60
    assert peak < 200 * 1024 * 1024
    stages = [e.stage for e in events]
    assert "Scanning watermarks" in stages
    assert "Removing watermarks" in stages
    assert "Converting" in stages
    assert stages[-1] == "Saving PDF"


# ---------------------------------------------------------------------------
# 6. DOCX Watermark Removal: VML, SDT, AlternateContent, DrawingML, SVG, Background, Strict, Shared Media, LibreOffice
# ---------------------------------------------------------------------------


def test_docx_complete_watermark_removal_and_false_positive_guards(tmp_path: Path) -> None:
    A_NS = "http://schemas.openxmlformats.org/drawingml/2006/main"
    MC_NS = "http://schemas.openxmlformats.org/markup-compatibility/2006"
    WPS_NS = "http://schemas.microsoft.com/office/word/2010/wordprocessingShape"
    WP_NS = "http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing"
    PIC_NS = "http://schemas.openxmlformats.org/drawingml/2006/picture"
    V_NS = "urn:schemas-microsoft-com:vml"
    O_NS = "urn:schemas-microsoft-com:office:office"
    ASVG_NS = "http://schemas.microsoft.com/office/drawing/2016/SVG/main"

    # Media files:
    # 1) wm_only.png -> used ONLY in watermark -> must be DELETED from zip
    # 2) wm_svg.svg -> used ONLY in SVG watermark -> must be DELETED from zip
    # 3) shared.jpg -> used in header watermark AND body diagram -> deleted from header rels, KEPT in body
    # 4) banner.png -> header top edge banner (behindDoc=1, small height) -> MUST BE KEPT
    # 5) corner.png -> header top-right corner logo (behindDoc=1) -> MUST BE KEPT
    def _png_bytes(color) -> bytes:
        b = io.BytesIO()
        Image.new("RGBA", (120, 60), color).save(b, format="PNG")
        return b.getvalue()

    def _jpg_bytes(color) -> bytes:
        b = io.BytesIO()
        Image.new("RGB", (180, 100), color).save(b, format="JPEG", quality=90)
        return b.getvalue()

    svg_wm_bytes = b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 100"><rect width="100" height="100" fill="#DDD"/></svg>'

    doc_xml = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<w:document xmlns:w="{W_TRANS}" xmlns:v="{V_NS}" xmlns:o="{O_NS}" xmlns:r="{R_TRANS}" xmlns:wp="{WP_NS}" xmlns:a="{A_NS}" xmlns:pic="{PIC_NS}">
  <w:background w:color="FFFFFF"><v:background><v:fill r:id="rIdBgWm" type="frame"/></v:background></w:background>
  <w:body>
    <w:p><w:r><w:t>Body text must remain readable.</w:t></w:r></w:p>
    <w:p><w:r><w:drawing><wp:inline><a:graphic><a:graphicData>
      <pic:pic><pic:nvPicPr><pic:cNvPr id="1" name="BodyFigure"/></pic:nvPicPr><pic:blipFill><a:blip r:embed="rIdShared"/></pic:blipFill></pic:pic>
    </a:graphicData></a:graphic></wp:inline></w:drawing></w:r></w:p>
    <w:p><w:r><w:drawing><wp:anchor behindDoc="1"><wp:docPr id="2" name="BodyBehindPhoto"/><a:graphic><a:graphicData>
      <pic:pic><pic:nvPicPr><pic:cNvPr id="2" name="BodyBehindPhoto"/></pic:nvPicPr><pic:blipFill><a:blip r:embed="rIdShared"/></pic:blipFill></pic:pic>
    </a:graphicData></a:graphic></wp:anchor></w:drawing></w:r></w:p>
    <w:sectPr><w:headerReference w:type="default" r:id="rIdH1"/><w:headerReference w:type="first" r:id="rIdH2"/></w:sectPr>
  </w:body>
</w:document>""".encode("utf-8")

    # Header 1: contains ONLY watermarks (<w:sdt> Watermarks gallery, <mc:AlternateContent>, VML PictureWatermark, SVG behindDoc=1, DrawingML behindDoc=0 rotated)
    hdr1_xml = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<w:hdr xmlns:w="{W_TRANS}" xmlns:v="{V_NS}" xmlns:o="{O_NS}" xmlns:r="{R_TRANS}" xmlns:mc="{MC_NS}" xmlns:wp="{WP_NS}" xmlns:a="{A_NS}" xmlns:pic="{PIC_NS}" xmlns:wps="{WPS_NS}" xmlns:asvg="{ASVG_NS}">
  <w:sdt>
    <w:sdtPr><w:docPartObj><w:docPartGallery w:val="Watermarks"/></w:docPartObj></w:sdtPr>
    <w:sdtContent><w:p><w:r><w:pict>
      <v:shapetype id="_x0000_t136"/><v:shape id="PowerPlusWaterMarkObject1" type="#_x0000_t136"><v:textpath string="CONFIDENTIAL"/></v:shape>
    </w:pict></w:r></w:p></w:sdtContent>
  </w:sdt>
  <w:p><w:r>
    <mc:AlternateContent>
      <mc:Choice Requires="wps"><w:drawing><wp:anchor behindDoc="1"><wp:docPr id="10" name="WatermarkBox"/><a:graphic><a:graphicData>
        <wps:wsp><wps:spPr><a:xfrm rot="18900000"/></wps:spPr><wps:txbx><w:txbxContent><w:p><w:r><w:t>ALT_WM</w:t></w:r></w:p></w:txbxContent></wps:txbx></wps:wsp>
      </a:graphicData></a:graphic></wp:anchor></w:drawing></mc:Choice>
      <mc:Fallback><w:pict><v:shape id="PowerPlusWaterMarkObject2"><v:textpath string="ALT_WM"/></v:shape></w:pict></mc:Fallback>
    </mc:AlternateContent>
  </w:r></w:p>
  <w:p><w:r><w:pict><v:shape id="WordPictureWatermark1"><v:imagedata r:id="rIdWmOnly"/></v:shape></w:pict></w:r></w:p>
  <w:p><w:r><w:drawing><wp:anchor behindDoc="1"><a:graphic><a:graphicData>
    <pic:pic><pic:blipFill><a:blip r:embed="rIdShared"><a:extLst><a:ext uri="{{1}}"><asvg:svgBlip r:embed="rIdSvgWm"/></a:ext></a:extLst></a:blip></pic:blipFill></pic:pic>
  </a:graphicData></a:graphic></wp:anchor></w:drawing></w:r></w:p>
  <w:p><w:r><w:drawing><wp:anchor behindDoc="0">
    <wp:positionH relativeFrom="page"><wp:align>center</wp:align></wp:positionH>
    <wp:positionV relativeFrom="page"><wp:align>center</wp:align></wp:positionV>
    <wp:extent cx="3600000" cy="1800000"/>
    <wp:docPr id="11" name="CenterRotated"/>
    <a:graphic><a:graphicData><wps:wsp><wps:spPr><a:xfrm rot="18900000"/></wps:spPr><wps:txbx><w:txbxContent><w:p><w:r><w:t>GDocsWM</w:t></w:r></w:p></w:txbxContent></wps:txbx></wps:wsp></a:graphicData></a:graphic>
  </wp:anchor></w:drawing></w:r></w:p>
</w:hdr>""".encode("utf-8")

    # Header 2: protected elements -> top banner (behindDoc=1), corner logo (behindDoc=1), empty border frame, normal header text
    hdr2_xml = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<w:hdr xmlns:w="{W_TRANS}" xmlns:r="{R_TRANS}" xmlns:wp="{WP_NS}" xmlns:a="{A_NS}" xmlns:pic="{PIC_NS}" xmlns:wps="{WPS_NS}">
  <w:p>
    <w:r><w:t>Keep Header Title</w:t></w:r>
    <w:r><w:drawing><wp:anchor behindDoc="1">
      <wp:positionH relativeFrom="page"><wp:align>center</wp:align></wp:positionH>
      <wp:positionV relativeFrom="page"><wp:align>top</wp:align></wp:positionV>
      <wp:extent cx="5400000" cy="600000"/>
      <wp:docPr id="20" name="TopBanner"/>
      <a:graphic><a:graphicData><pic:pic><pic:blipFill><a:blip r:embed="rIdBanner"/></pic:blipFill></pic:pic></a:graphicData></a:graphic>
    </wp:anchor></w:drawing></w:r>
    <w:r><w:drawing><wp:anchor behindDoc="1">
      <wp:positionH relativeFrom="page"><wp:align>right</wp:align></wp:positionH>
      <wp:positionV relativeFrom="page"><wp:align>top</wp:align></wp:positionV>
      <wp:extent cx="900000" cy="900000"/>
      <wp:docPr id="21" name="CornerLogo"/>
      <a:graphic><a:graphicData><pic:pic><pic:blipFill><a:blip r:embed="rIdCorner"/></pic:blipFill></pic:pic></a:graphicData></a:graphic>
    </wp:anchor></w:drawing></w:r>
    <w:r><w:drawing><wp:anchor behindDoc="1">
      <wp:extent cx="6000000" cy="8000000"/>
      <wp:docPr id="22" name="PageBorderFrame"/>
      <a:graphic><a:graphicData><wps:wsp><wps:spPr><a:noFill/><a:ln w="12700"><a:solidFill><a:srgbClr val="000000"/></a:solidFill></a:ln></wps:spPr></wps:wsp></a:graphicData></a:graphic>
    </wp:anchor></w:drawing></w:r>
  </w:p>
</w:hdr>""".encode("utf-8")

    src = _build_docx(
        tmp_path / "full_wm.docx",
        {
            "word/document.xml": doc_xml,
            "word/header1.xml": hdr1_xml,
            "word/header2.xml": hdr2_xml,
            "word/media/wm_only.png": _png_bytes((200, 200, 200, 128)),
            "word/media/bg_only.png": _png_bytes((230, 230, 230, 255)),
            "word/media/wm_svg.svg": svg_wm_bytes,
            "word/media/shared.jpg": _jpg_bytes((240, 240, 240)),
            "word/media/banner.png": _png_bytes((30, 60, 120, 255)),
            "word/media/corner.png": _png_bytes((180, 40, 40, 255)),
            "word/_rels/document.xml.rels": _make_rels_xml([
                ("rIdH1", f"{REL_OFFICE}/header", "header1.xml"),
                ("rIdH2", f"{REL_OFFICE}/header", "header2.xml"),
                ("rIdShared", f"{REL_OFFICE}/image", "media/shared.jpg"),
                ("rIdBgWm", f"{REL_OFFICE}/image", "media/bg_only.png"),
            ]),
            "word/_rels/header1.xml.rels": _make_rels_xml([
                ("rIdWmOnly", f"{REL_OFFICE}/image", "media/wm_only.png"),
                ("rIdShared", f"{REL_OFFICE}/image", "media/shared.jpg"),
                ("rIdSvgWm", f"{REL_OFFICE}/image", "media/wm_svg.svg"),
            ]),
            "word/_rels/header2.xml.rels": _make_rels_xml([
                ("rIdBanner", f"{REL_OFFICE}/image", "media/banner.png"),
                ("rIdCorner", f"{REL_OFFICE}/image", "media/corner.png"),
            ]),
        },
    )

    out = tmp_path / "full_wm_clean.docx"
    stats = DocxDarkModeConverter("warm-charcoal", watermarks="remove").convert(src, out)
    assert stats["watermarks_dimmed"] == 0
    assert stats["watermarks_removed"] == 6  # bg_wm + sdt + mc:Alt + vml_pic + svg_anchor + center_rot

    with zipfile.ZipFile(out, "r") as zf:
        names = set(zf.namelist())
        # Watermark-only media completely deleted from zip
        assert "word/media/wm_only.png" not in names
        assert "word/media/bg_only.png" not in names
        assert "word/media/wm_svg.svg" not in names
        # Shared & protected media preserved
        assert "word/media/shared.jpg" in names
        assert "word/media/banner.png" in names
        assert "word/media/corner.png" in names

        # Header 1 remains schema-valid with at least one <w:p/> and zero watermarks
        h1 = etree.fromstring(zf.read("word/header1.xml"))
        assert len(h1.findall(f"{{{W_TRANS}}}p")) >= 1
        assert not h1.findall(f".//{{{V_NS}}}shape")
        assert not h1.findall(f".//{{{W_TRANS}}}drawing")
        assert not h1.findall(f".//{{{W_TRANS}}}sdt")
        assert b"CONFIDENTIAL" not in zf.read("word/header1.xml")
        assert b"ALT_WM" not in zf.read("word/header1.xml")
        assert b"GDocsWM" not in zf.read("word/header1.xml")

        # Header 1 rels cleaned
        h1_rels = etree.fromstring(zf.read("word/_rels/header1.xml.rels"))
        assert len(list(h1_rels)) == 0

        # Header 2 kept all protected elements
        h2 = etree.fromstring(zf.read("word/header2.xml"))
        assert len(h2.findall(f".//{{{W_TRANS}}}drawing")) == 3
        assert b"Keep Header Title" in zf.read("word/header2.xml")


def test_docx_strict_already_dark_force_and_libreoffice_pdf_audit(tmp_path: Path) -> None:
    V_NS = "urn:schemas-microsoft-com:vml"
    # 1) Strict OOXML watermark removal
    strict_doc = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<w:document xmlns:w="{W_STRICT}" xmlns:r="{R_STRICT}">
  <w:body>
    <w:p><w:r><w:rPr><w:color w:val="000000"/></w:rPr><w:t>Strict Body</w:t></w:r></w:p>
    <w:sectPr><w:headerReference w:type="default" r:id="rIdH"/></w:sectPr>
  </w:body>
</w:document>""".encode("utf-8")
    strict_hdr = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<w:hdr xmlns:w="{W_STRICT}" xmlns:v="{V_NS}">
  <w:p><w:r><w:pict><v:shape id="PowerPlusWaterMarkObject9"><v:textpath string="STRICT_WM"/></v:shape></w:pict></w:r></w:p>
</w:hdr>""".encode("utf-8")
    rel_strict_office = "http://purl.oclc.org/ooxml/officeDocument/relationships"
    strict_src = _build_docx(
        tmp_path / "strict_wm.docx",
        {
            "word/document.xml": strict_doc,
            "word/header1.xml": strict_hdr,
            "word/_rels/document.xml.rels": _make_rels_xml([("rIdH", f"{rel_strict_office}/header", "header1.xml")]),
        },
    )
    strict_out = tmp_path / "strict_wm_clean.docx"
    s_st = DocxDarkModeConverter("midnight-slate", watermarks="remove").convert(strict_src, strict_out)
    assert s_st["watermarks_removed"] == 1
    with zipfile.ZipFile(strict_out) as zf:
        assert b"STRICT_WM" not in zf.read("word/header1.xml")
        assert etree.fromstring(zf.read("word/header1.xml")).find(f"{{{W_STRICT}}}p") is not None

    # 2) Already-dark DOCX re-run with CLI --force --remove-watermarks must strip watermark WITHOUT darkening ivory ink
    trans_doc = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<w:document xmlns:w="{W_TRANS}" xmlns:r="{R_TRANS}">
  <w:body>
    <w:p><w:r><w:rPr><w:color w:val="000000"/></w:rPr><w:t>Readable Dark Mode Paragraph</w:t></w:r></w:p>
    <w:sectPr><w:headerReference w:type="default" r:id="rIdH"/></w:sectPr>
  </w:body>
</w:document>""".encode("utf-8")
    WP_NS = "http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing"
    A_NS = "http://schemas.openxmlformats.org/drawingml/2006/main"
    WPS_NS = "http://schemas.microsoft.com/office/word/2010/wordprocessingShape"
    trans_hdr = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<w:hdr xmlns:w="{W_TRANS}" xmlns:wp="{WP_NS}" xmlns:a="{A_NS}" xmlns:wps="{WPS_NS}">
  <w:p><w:r><w:drawing><wp:anchor behindDoc="1">
    <wp:positionH relativeFrom="page"><wp:align>center</wp:align></wp:positionH>
    <wp:positionV relativeFrom="page"><wp:align>center</wp:align></wp:positionV>
    <wp:extent cx="3657600" cy="1828800"/>
    <wp:docPr id="1" name="WatermarkText"/>
    <a:graphic><a:graphicData uri="http://schemas.microsoft.com/office/word/2010/wordprocessingShape">
      <wps:wsp>
        <wps:spPr><a:xfrm rot="18900000"><a:off x="0" y="0"/><a:ext cx="3657600" cy="1828800"/></a:xfrm><a:prstGeom prst="rect"><a:avLst/></a:prstGeom><a:noFill/></wps:spPr>
        <wps:txbx><w:txbxContent><w:p><w:r><w:rPr><w:color w:val="CCCCCC"/></w:rPr><w:t>CONFIDENTIAL_LO</w:t></w:r></w:p></w:txbxContent></wps:txbx>
        <wps:bodyPr/>
      </wps:wsp>
    </a:graphicData></a:graphic>
  </wp:anchor></w:drawing></w:r></w:p>
</w:hdr>""".encode("utf-8")
    trans_src = _build_docx(
        tmp_path / "lo_wm.docx",
        {
            "word/document.xml": trans_doc,
            "word/header1.xml": trans_hdr,
            "word/_rels/document.xml.rels": _make_rels_xml([("rIdH", f"{REL_OFFICE}/header", "header1.xml")]),
        },
    )

    dark_dim = tmp_path / "lo_wm (Dark Mode).docx"
    assert cli_main([str(trans_src), "--out", str(dark_dim), "--quiet"]) == EXIT_OK
    with zipfile.ZipFile(dark_dim) as zf:
        assert b"CONFIDENTIAL_LO" in zf.read("word/header1.xml")

    dark_clean = tmp_path / "lo_wm_clean.docx"
    assert cli_main([str(dark_dim), "--force", "--remove-watermarks", "--out", str(dark_clean), "--quiet"]) == EXIT_OK
    with zipfile.ZipFile(dark_clean) as zf:
        assert b"CONFIDENTIAL_LO" not in zf.read("word/header1.xml")
        doc_el = etree.fromstring(zf.read("word/document.xml"))
        clr_val = doc_el.find(f".//{{{W_TRANS}}}r/{{{W_TRANS}}}rPr/{{{W_TRANS}}}color").get(f"{{{W_TRANS}}}val")
        assert wcag_contrast(hex_to_rgb(clr_val), hex_to_rgb("16181D")) >= 7.0

    # 3) End-to-end LibreOffice --to pdf export with --remove-watermarks
    if shutil.which("libreoffice") or shutil.which("soffice"):
        pdf_out = tmp_path / "lo_wm_clean.pdf"
        assert cli_main([str(trans_src), "--to", "pdf", "--remove-watermarks", "--out", str(pdf_out), "--quiet"]) == EXIT_OK
        assert not audit_pdf_pixels(pdf_out, "warm-charcoal", dpi=100)["failures"]
        pdf_txt = _extract_pdf_text(pdf_out, 0)
        assert "CONFIDENTIAL_LO" not in pdf_txt
        assert "Readable Dark Mode Paragraph" in pdf_txt


def test_pdf_mixed_bt_coordinate_preservation_unbalanced_q_and_multipage_rep(tmp_path: Path) -> None:
    """Verify TJ/quote positioning, unbalanced q/cm in BMC, and cross-page Form/Text repetition."""
    inp = tmp_path / "edge_bt_rep.pdf"
    out = tmp_path / "edge_bt_rep_clean.pdf"

    with pikepdf.Pdf.new() as pdf:
        font = _make_font(pdf)
        font_w = pikepdf.Dictionary(
            Type=pikepdf.Name.Font,
            Subtype=pikepdf.Name.Type1,
            BaseFont=pikepdf.Name("/Courier"),
            FirstChar=32,
            LastChar=126,
            Widths=pikepdf.Array([600] * 95),
        )
        # Opaque light-gray centered Form repeated across 2 pages -> Layer 3 cross-page removal
        fm_rep = pdf.make_stream(b"0.78 0.78 0.78 rg 180 240 240 160 re f")
        fm_rep[pikepdf.Name.Type] = pikepdf.Name.XObject
        fm_rep[pikepdf.Name.Subtype] = pikepdf.Name.Form
        fm_rep[pikepdf.Name.BBox] = [160, 220, 440, 420]
        res = pikepdf.Dictionary(
            Font=pikepdf.Dictionary(F1=font, F2=font_w),
            XObject=pikepdf.Dictionary(FmRep=pdf.make_indirect(fm_rep)),
        )
        for pno in range(2):
            pg = pdf.add_blank_page(page_size=(600, 800))
            pg.Resources = res
            unbal = (
                b"/Watermark BMC q 0.8 0.8 0.8 rg 1 0 0 1 100 0 cm BT /F1 26 Tf 80 420 Td (UNBAL_WM) Tj ET EMC\n"
                b"Q\n"
                b"0 0 0 rg BT /F1 12 Tf 60 700 Td (BodyAfterUnbal) Tj ET\n"
                if pno == 0
                else b""
            )
            s = (
                b"/FmRep Do\n"
                + unbal
                # Mixed BT..ET #1: immediate-following Tj after removed TJ watermark -> X position preserved!
                + b"0 0 0 rg BT /F2 12 Tf 60 400 Td (LeftKeep) Tj "
                + b"0.85 0.85 0.85 rg /F2 24 Tf [(REPHORIZ)] TJ "
                + b"0 0 0 rg /F2 12 Tf (RightKeep) Tj ET\n"
                # Mixed BT..ET #2: removed '"' watermark before surviving "'" line -> Y leading & Tw/Tc preserved!
                + b"0 0 0 rg BT /F1 12 Tf 18 TL 60 520 Td (Line1Keep) Tj "
                + b'0.85 0.85 0.85 rg /F1 24 Tf 1.5 0.4 (REPLINE_Q) " '
                + b"0 0 0 rg /F1 12 Tf (Line3AfterQuote) ' ET\n"
                # Repeated dark header/footer -> MUST SURVIVE!
                + b"0 0 0 rg BT /F1 10 Tf 60 760 Td (HeaderSame) Tj 0 -730 Td (FooterSame) Tj ET\n"
            )
            pg.Contents = pdf.make_stream(s)
        pdf.save(inp)

    def _find_substr_box(pdf_path: Path, substr: str) -> tuple[float, float, float, float]:
        doc = pdfium.PdfDocument(str(pdf_path))
        try:
            tp = doc[0].get_textpage()
            try:
                full = tp.get_text_range()
                pos = full.index(substr)
                return tp.get_charbox(pos)
            finally:
                tp.close()
        finally:
            doc.close()

    orig_right = _find_substr_box(inp, "RightKeep")
    orig_line3 = _find_substr_box(inp, "Line3AfterQuote")
    orig_unbal = _find_substr_box(inp, "BodyAfterUnbal")

    stats = DarkModeConverter("warm-charcoal", watermarks="remove", enhance="off").convert(inp, out)
    # Per page: FmRep + REPHORIZ + REPLINE_Q (=3*2=6) + UNBAL_WM (p0=1) -> >= 7
    assert stats["watermarks_removed"] >= 7

    txt0 = _extract_pdf_text(out, 0)
    txt1 = _extract_pdf_text(out, 1)
    for gone in ("UNBAL_WM", "REPHORIZ", "REPLINE_Q"):
        assert gone not in txt0
        assert gone not in txt1
    for kept in ("LeftKeep", "RightKeep", "Line1Keep", "Line3AfterQuote", "BodyAfterUnbal", "HeaderSame", "FooterSame"):
        assert kept in txt0

    new_right = _find_substr_box(out, "RightKeep")
    new_line3 = _find_substr_box(out, "Line3AfterQuote")
    new_unbal = _find_substr_box(out, "BodyAfterUnbal")

    assert abs(new_right[0] - orig_right[0]) < 1.0, f"RightKeep X shifted: {orig_right} -> {new_right}"
    assert abs(new_line3[1] - orig_line3[1]) < 1.0, f"Line3 Y leading shifted: {orig_line3} -> {new_line3}"
    assert abs(new_unbal[0] - orig_unbal[0]) < 1.0, f"Unbalanced q/cm leaked into BodyAfterUnbal: {orig_unbal} -> {new_unbal}"

    ren = _render_rgb01(out, 0, scale=1.0)
    rep_crop = ren[460:540, 240:360]  # inside FmRep (180..420, 240..400 -> PIL y=400..560)
    bg_rgb = np.array([22.0 / 255.0, 24.0 / 255.0, 29.0 / 255.0], dtype=np.float32)
    assert float(np.max(np.std(rep_crop, axis=(0, 1)))) < 0.005
    assert float(np.max(np.abs(rep_crop - bg_rgb))) < 0.015


def test_cli_recursive_batch_pdf_docx_and_docx_body_sdt_edge_cases(tmp_path: Path) -> None:
    """Verify -r batch PDF+DOCX removal, zero leftover temp files, and empty <w:body> SDT recovery."""
    in_root = tmp_path / "batch_in"
    sub = in_root / "sub"
    sub.mkdir(parents=True)
    out_root = tmp_path / "batch_out"

    # 1) Nested PDF with /Artifact /Watermark
    pdf_src = sub / "nested_a.pdf"
    with pikepdf.Pdf.new() as pdf:
        pg = pdf.add_blank_page(page_size=(400, 400))
        pg.Resources = pikepdf.Dictionary(Font=pikepdf.Dictionary(F1=_make_font(pdf)))
        pg.Contents = pdf.make_stream(
            b"/Artifact << /Subtype /Watermark >> BDC 0.8 0.8 0.8 rg BT /F1 24 Tf 80 180 Td (BATCH_PDF_WM) Tj ET EMC\n"
            b"0 0 0 rg BT /F1 12 Tf 40 320 Td (Batch PDF Body) Tj ET\n"
        )
        pdf.save(pdf_src)

    # 2) DOCX whose <w:body> ONLY contains Watermark <w:sdt> + <w:sectPr>, plus a protected Cover Pages <w:sdt> in header
    V_NS = "urn:schemas-microsoft-com:vml"
    body_sdt_doc = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<w:document xmlns:w="{W_TRANS}" xmlns:v="{V_NS}" xmlns:r="{R_TRANS}">
  <w:body>
    <w:sdt>
      <w:sdtPr><w:docPartObj><w:docPartGallery w:val="Watermarks"/></w:docPartObj></w:sdtPr>
      <w:sdtContent><w:p><w:r><w:pict><v:shape id="PowerPlusWaterMarkObject1"><v:textpath string="BODY_ONLY_WM"/></v:shape></w:pict></w:r></w:p></w:sdtContent>
    </w:sdt>
    <w:sectPr><w:headerReference w:type="default" r:id="rIdH"/></w:sectPr>
  </w:body>
</w:document>""".encode("utf-8")
    cover_sdt_hdr = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<w:hdr xmlns:w="{W_TRANS}">
  <w:sdt>
    <w:sdtPr><w:docPartObj><w:docPartGallery w:val="Cover Pages"/></w:docPartObj></w:sdtPr>
    <w:sdtContent><w:p><w:r><w:t>Protected Cover Block</w:t></w:r></w:p></w:sdtContent>
  </w:sdt>
</w:hdr>""".encode("utf-8")
    docx_src = _build_docx(
        in_root / "nested_b.docx",
        {
            "word/document.xml": body_sdt_doc,
            "word/header1.xml": cover_sdt_hdr,
            "word/_rels/document.xml.rels": _make_rels_xml([("rIdH", f"{REL_OFFICE}/header", "header1.xml")]),
        },
    )
    assert docx_src.exists()

    rc = cli_main([str(in_root), "-r", "--remove-watermarks", "--out-dir", str(out_root), "--quiet"])
    assert rc == EXIT_OK

    pdf_out = out_root / "sub" / "nested_a (Dark Mode).pdf"
    docx_out = out_root / "nested_b (Dark Mode).docx"
    assert pdf_out.exists()
    assert docx_out.exists()

    assert "BATCH_PDF_WM" not in _extract_pdf_text(pdf_out, 0)
    assert "Batch PDF Body" in _extract_pdf_text(pdf_out, 0)

    with zipfile.ZipFile(docx_out, "r") as zf:
        doc_bytes = zf.read("word/document.xml")
        assert b"BODY_ONLY_WM" not in doc_bytes
        doc_el = etree.fromstring(doc_bytes)
        body_el = doc_el.find(f"{{{W_TRANS}}}body")
        assert body_el is not None
        tags = [etree.QName(c).localname for c in body_el]
        assert "p" in tags and tags[-1] == "sectPr"
        assert "sdt" not in tags
        assert b"Protected Cover Block" in zf.read("word/header1.xml")

    # Zero leftover temp files anywhere in workspace/tmp tree
    assert not list(tmp_path.rglob("*.wmstrip.tmp.pdf"))
    assert not list(tmp_path.rglob("*.tmp"))


def _synthetic_curved_glyph(cx: float, cy: float, r: float, n_curves: int, paint_op: bytes = b"f*") -> bytes:
    """Build a closed curved PDF path with exactly n_curves cubic segments centered at (cx, cy)."""
    import math as _m

    parts = [f"{cx + r:.2f} {cy:.2f} m".encode("ascii")]
    step = (2.0 * _m.pi) / max(3, n_curves)
    for k in range(max(3, n_curves)):
        a0 = k * step
        a1 = (k + 1) * step
        am1 = a0 + step * 0.33
        am2 = a0 + step * 0.67
        rr = r * (1.0 + 0.15 * ((k % 2) * 2 - 1))
        parts.append(
            (
                f"{cx + rr * _m.cos(am1):.2f} {cy + rr * _m.sin(am1):.2f} "
                f"{cx + rr * _m.cos(am2):.2f} {cy + rr * _m.sin(am2):.2f} "
                f"{cx + r * _m.cos(a1):.2f} {cy + r * _m.sin(a1):.2f} c"
            ).encode("ascii")
        )
    parts.append(b"h")
    parts.append(paint_op)
    return b" ".join(parts) + b"\n"


def test_pdf_layer5_flattened_print_driver_paths_and_forms(tmp_path: Path) -> None:
    """Verify Layer 5 removes Foxit/MS-Print flattened glyphs, compound words, 90deg, B*, Form paths, and already-dark reruns."""
    # A) Foxit-style /Artifact /Footer BDC wrapper + real footer + body text + already-dark rerun
    foxit_in = tmp_path / "foxit_l5.pdf"
    foxit_out = tmp_path / "foxit_l5_clean.pdf"
    foxit_dim = tmp_path / "foxit_l5_dim.pdf"
    foxit_dark_clean = tmp_path / "foxit_l5_dark_clean.pdf"
    glyph_counts = [8, 12, 6, 15, 9, 11]
    foxit_wm_ops = b"".join(
        _synthetic_curved_glyph(120 + i * 62, 240 + i * 62, 22, nc) for i, nc in enumerate(glyph_counts)
    )
    with pikepdf.Pdf.new() as pdf:
        pg = pdf.add_blank_page(page_size=(600, 800))
        pg.Resources = pikepdf.Dictionary(
            Font=pikepdf.Dictionary(F1=_make_font(pdf)),
            ExtGState=pikepdf.Dictionary(
                GS50=pikepdf.Dictionary(ca=0.50196, CA=1.0),
                GS100=pikepdf.Dictionary(ca=1.0, CA=1.0),
            ),
        )
        pg.Contents = pdf.make_stream(
            b"/Artifact << /Type /Pagination /Subtype /Footer >> BDC /GS50 gs 0.278 0.831 0.349 rg\n"
            + foxit_wm_ops
            + b"EMC\n"
            + b"/Artifact << /Type /Pagination /Subtype /Footer >> BDC /GS100 gs 0 0 0 rg BT /F1 11 Tf 60 30 Td (Keep Real Footer) Tj ET EMC\n"
            + b"/GS100 gs 0 0 0 rg BT /F1 14 Tf 140 400 Td (Body Over Path) Tj ET\n"
        )
        pdf.save(foxit_in)

    st_f = DarkModeConverter("warm-charcoal", watermarks="remove", enhance="off").convert(foxit_in, foxit_out)
    assert st_f["watermarks_removed"] == 1
    assert "Keep Real Footer" in _extract_pdf_text(foxit_out, 0)
    assert "Body Over Path" in _extract_pdf_text(foxit_out, 0)
    ren_f = _render_rgb01(foxit_out, 0, scale=1.0)
    assert int(np.sum((ren_f[..., 1] - np.maximum(ren_f[..., 0], ren_f[..., 2])) > 0.03)) == 0

    # Already-dark rerun on Foxit PDF
    DarkModeConverter("warm-charcoal", watermarks="dim", enhance="off").convert(foxit_in, foxit_dim)
    st_fd = DarkModeConverter("warm-charcoal", watermarks="remove", enhance="off").convert(foxit_dim, foxit_dark_clean)
    assert st_fd["skipped_dark"] == 1
    assert st_fd["watermarks_removed"] == 1
    ren_fd = _render_rgb01(foxit_dark_clean, 0, scale=1.0)
    assert int(np.sum((ren_fd[..., 1] - np.maximum(ren_fd[..., 0], ren_fd[..., 2])) > 0.03)) == 0

    # B) Microsoft-Print-to-PDF style (2 pages, separate q cm gs rg ... f* Q blocks + rotated thin re stem)
    ms_in = tmp_path / "msprint_l5.pdf"
    ms_out = tmp_path / "msprint_l5_clean.pdf"
    with pikepdf.Pdf.new() as pdf:
        res = pikepdf.Dictionary(
            Font=pikepdf.Dictionary(F1=_make_font(pdf)),
            ExtGState=pikepdf.Dictionary(GS50=pikepdf.Dictionary(ca=0.5)),
        )
        blocks = [
            f"q 1 0 0 1 {120 + i * 62} {230 + i * 62} cm /GS50 gs 0.278 0.831 0.349 rg ".encode("ascii")
            + _synthetic_curved_glyph(0, 0, 22, nc).strip()
            + b" Q\n"
            for i, nc in enumerate(glyph_counts)
        ]
        rot_re_stem = b"q 0.707 0.707 -0.707 0.707 240 350 cm /GS50 gs 0.278 0.831 0.349 rg 0 0 5 42 re f* Q\n"
        for pno in range(2):
            pg = pdf.add_blank_page(page_size=(600, 800))
            pg.Resources = res
            pg.Contents = pdf.make_stream(
                b"".join(blocks)
                + rot_re_stem
                + f"0 0 0 rg BT /F1 12 Tf 100 400 Td (MS Print Page {pno + 1}) Tj ET\n".encode("ascii")
            )
        pdf.save(ms_in)

    st_ms = DarkModeConverter("warm-charcoal", watermarks="remove", enhance="off").convert(ms_in, ms_out)
    assert st_ms["watermarks_removed"] == 2
    ren_ms = _render_rgb01(ms_out, 0, scale=1.0)
    assert int(np.sum((ren_ms[..., 1] - np.maximum(ren_ms[..., 0], ren_ms[..., 2])) > 0.03)) == 0
    assert "MS Print Page 1" in _extract_pdf_text(ms_out, 0)

    # C) Single-page compound word (one f*), vertical 90deg word, B* word, and wrapper Form invoked twice
    var_in = tmp_path / "variants_l5.pdf"
    var_out = tmp_path / "variants_l5_clean.pdf"
    compound_subpaths = b" ".join(
        _synthetic_curved_glyph(140 + i * 60, 200 + i * 60, 20, nc, paint_op=b"").strip()
        for i, nc in enumerate([6, 9, 12, 7, 10])
    ) + b" f*\n"
    vert_ops = b"".join(
        _synthetic_curved_glyph(300, 220 + i * 68, 18, nc) for i, nc in enumerate([7, 11, 8, 14, 9])
    )
    bstar_ops = b"".join(
        _synthetic_curved_glyph(150 + i * 60, 620 - i * 55, 18, nc, paint_op=b"B*") for i, nc in enumerate([6, 10, 8, 13, 9])
    )
    with pikepdf.Pdf.new() as pdf:
        font = _make_font(pdf)
        fm_mixed = pdf.make_stream(
            b"0 0 0 rg BT /F1 12 Tf 60 720 Td (FormKeepBody) Tj ET\n"
            + b"/GS45 gs 0.25 0.78 0.35 rg\n"
            + b"".join(_synthetic_curved_glyph(140 + i * 58, 280 + i * 58, 18, nc) for i, nc in enumerate([7, 10, 13, 8, 11]))
        )
        fm_mixed[pikepdf.Name.Type] = pikepdf.Name.XObject
        fm_mixed[pikepdf.Name.Subtype] = pikepdf.Name.Form
        fm_mixed[pikepdf.Name.BBox] = [0, 0, 600, 800]
        fm_mixed[pikepdf.Name.Resources] = pikepdf.Dictionary(
            Font=pikepdf.Dictionary(F1=font),
            ExtGState=pikepdf.Dictionary(GS45=pikepdf.Dictionary(ca=0.45, CA=1.0)),
        )
        pg = pdf.add_blank_page(page_size=(600, 800))
        pg.Resources = pikepdf.Dictionary(
            Font=pikepdf.Dictionary(F1=font),
            XObject=pikepdf.Dictionary(FmMix=pdf.make_indirect(fm_mixed)),
            ExtGState=pikepdf.Dictionary(GS45=pikepdf.Dictionary(ca=0.45, CA=1.0)),
        )
        pg.Contents = pdf.make_stream(
            b"q /GS45 gs 0.28 0.83 0.35 rg " + compound_subpaths + b"Q\n"
            b"q /GS45 gs 0.28 0.83 0.35 rg " + vert_ops + b"Q\n"
            b"q /GS45 gs 0.28 0.83 0.35 rg 0.28 0.83 0.35 RG " + bstar_ops + b"Q\n"
            b"/FmMix Do\n/FmMix Do\n"
            b"0 0 0 rg BT /F1 12 Tf 285 380 Td (OverlapBodyLine) Tj ET\n"
        )
        pdf.save(var_in)

    st_v = DarkModeConverter("warm-charcoal", watermarks="remove", enhance="off").convert(var_in, var_out)
    # 3 page-level clusters (compound + vertical + B*) + 2 kept-Form calls hitting form_clone_cache = 5
    assert st_v["watermarks_removed"] == 5
    txt_v = _extract_pdf_text(var_out, 0)
    assert "FormKeepBody" in txt_v
    assert "OverlapBodyLine" in txt_v
    ren_v = _render_rgb01(var_out, 0, scale=1.0)
    assert int(np.sum((ren_v[..., 1] - np.maximum(ren_v[..., 0], ren_v[..., 2])) > 0.03)) == 0


def test_pdf_layer5_false_positive_guards(tmp_path: Path) -> None:
    """Verify Layer 5 preserves scatter plots, Venn/Multiply, flowcharts, pie charts, margin logos, and dark-bg logos."""
    # A) Light-page vector charts/diagrams that must survive completely
    inp = tmp_path / "l5_guards.pdf"
    out = tmp_path / "l5_guards_clean.pdf"

    # Uniform scatter (8 identical 4-curve translucent circles)
    uniform_scatter = b"".join(
        _synthetic_curved_glyph(120 + (i % 4) * 50, 560 + (i // 4) * 45, 10, 4) for i in range(8)
    )
    # Mixed-marker scatter (random non-collinear positions, varied curve counts)
    pts_mix = [(140, 220, 4), (210, 390, 6), (270, 250, 8), (340, 410, 5), (390, 210, 7), (450, 360, 9), (190, 320, 10)]
    mixed_scatter = b"".join(_synthetic_curved_glyph(x, y, 12, nc) for x, y, nc in pts_mix)
    # 4-circle compound Venn diagram rendered with BM /Multiply at ca=1.0
    venn_comp = b" ".join(
        _synthetic_curved_glyph(cx, cy, 45, 4, paint_op=b"").strip()
        for cx, cy in [(260, 500), (310, 500), (260, 460), (310, 460)]
    ) + b" f*\n"
    # Horizontal 4-node rounded-rect flowchart (4 curves per node overlapping label text)
    flow_ops = b"".join(_synthetic_curved_glyph(110 + i * 120, 150, 32, 4) for i in range(4))
    # Monochrome pie wedges sharing center (450, 600)
    pie_ops = b"".join(
        _synthetic_curved_glyph(450 + dx, 600 + dy, 25, nc)
        for dx, dy, nc in [(0, 10, 5), (10, 0, 7), (0, -10, 9), (-10, 0, 11), (5, 5, 6)]
    )
    # Repeated header curved logo in top margin (y=755)
    hdr_logo = b"".join(_synthetic_curved_glyph(250 + i * 28, 755, 8, nc) for i, nc in enumerate([6, 8, 10, 12]))

    with pikepdf.Pdf.new() as pdf:
        res = pikepdf.Dictionary(
            Font=pikepdf.Dictionary(F1=_make_font(pdf)),
            ExtGState=pikepdf.Dictionary(
                GS45=pikepdf.Dictionary(ca=0.45),
                GSMul=pikepdf.Dictionary(ca=1.0, BM=pikepdf.Name.Multiply),
            ),
        )
        for _ in range(2):
            pg = pdf.add_blank_page(page_size=(600, 800))
            pg.Resources = res
            pg.Contents = pdf.make_stream(
                b"q /GS45 gs 0.2 0.4 0.8 rg " + uniform_scatter + b"Q\n"
                b"q /GS45 gs 0.8 0.3 0.2 rg " + mixed_scatter + b"Q\n"
                b"q /GSMul gs 0.3 0.5 0.9 rg " + venn_comp + b"Q\n"
                b"q /GS45 gs 0.3 0.6 0.8 rg " + flow_ops + b"Q\n"
                b"q /GS45 gs 0.5 0.5 0.5 rg " + pie_ops + b"Q\n"
                b"q /GS45 gs 0.2 0.6 0.3 rg " + hdr_logo + b"Q\n"
                b"0 0 0 rg BT /F1 10 Tf 100 150 Td (NodeA) Tj 120 0 Td (NodeB) Tj 120 0 Td (NodeC) Tj 120 0 Td (NodeD) Tj ET\n"
            )
        pdf.save(inp)

    st = DarkModeConverter("warm-charcoal", watermarks="remove", enhance="off").convert(inp, out)
    assert st["watermarks_removed"] == 0, f"False positive Layer 5 removal occurred: {st}"

    # B) Already-dark PDF with opaque pale diagonal curved logo -> dark-surface guard must preserve it
    dark_in = tmp_path / "l5_dark_logo.pdf"
    dark_out = tmp_path / "l5_dark_logo_out.pdf"
    with pikepdf.Pdf.new() as pdf:
        res = pikepdf.Dictionary(Font=pikepdf.Dictionary(F1=_make_font(pdf)))
        pale_diag = b"".join(
            _synthetic_curved_glyph(140 + i * 58, 260 + i * 58, 20, nc) for i, nc in enumerate([7, 11, 8, 13, 9])
        )
        for _ in range(2):
            pg = pdf.add_blank_page(page_size=(600, 800))
            pg.Resources = res
            pg.Contents = pdf.make_stream(
                b"q 0.086 0.094 0.114 rg 0 0 600 800 re f Q\n"
                b"q 0.85 0.85 0.85 rg " + pale_diag + b"Q\n"
                b"0.9 0.9 0.9 rg BT /F1 14 Tf 180 400 Td (Dark Slide Body) Tj ET\n"
            )
        pdf.save(dark_in)

    st_d = DarkModeConverter("warm-charcoal", watermarks="remove", enhance="off").convert(dark_in, dark_out)
    assert st_d["skipped_dark"] == 2
    assert st_d["watermarks_removed"] == 0, f"Opaque pale curved logo on dark page was falsely removed: {st_d}"


def test_pdf_layer2_layer3_and_enhancer_realworld_false_positive_guards(tmp_path: Path) -> None:
    """Guard tiny figure overlays, dark corner badges, soft black drop shadows, stroke-only Forms, and clipped headings."""
    src = tmp_path / "rw_guards.pdf"
    out = tmp_path / "rw_guards_clean.pdf"

    # Dark corner badge (p02_l ~ 0.01, sm_alpha ~ 0.32)
    badge = Image.new("RGBA", (60, 60), (5, 10, 20, 82))
    # Soft black drop-shadow (p02_l ~ 0.09, sm_alpha ~ 0.32, white border around shadow)
    shadow = Image.new("RGBA", (180, 140), (255, 255, 255, 0))
    sd = ImageDraw.Draw(shadow)
    sd.rectangle([10, 10, 170, 130], fill=(20, 20, 20, 82))
    # Tiny translucent attention-weight highlight bar (cov < 0.03)
    tiny_bar = Image.new("RGBA", (16, 40), (140, 90, 180, 255))

    with pikepdf.Pdf.new() as pdf:
        font = _make_font(pdf)
        im_badge = pdf.make_indirect(make_pdf_image_xobject(pdf, badge, prefer_jpeg=False))
        im_shadow = pdf.make_indirect(make_pdf_image_xobject(pdf, shadow, prefer_jpeg=False))
        im_bar = pdf.make_indirect(make_pdf_image_xobject(pdf, tiny_bar, prefer_jpeg=False))

        # Stroke-only diagonal transparency-group Form (like attention-head connector line)
        fm_line = pdf.make_stream(b"0.58 0.404 0.741 RG 1.5 w 0 0 m 225 -180 l S")
        fm_line[pikepdf.Name.Type] = pikepdf.Name.XObject
        fm_line[pikepdf.Name.Subtype] = pikepdf.Name.Form
        fm_line[pikepdf.Name.BBox] = [-5, -185, 230, 5]
        fm_line[pikepdf.Name.Group] = pikepdf.Dictionary(S=pikepdf.Name("/Transparency"))

        pg = pdf.add_blank_page(page_size=(600, 800))
        pg.Resources = pikepdf.Dictionary(
            Font=pikepdf.Dictionary(F1=font),
            XObject=pikepdf.Dictionary(ImBadge=im_badge, ImShadow=im_shadow, ImBar=im_bar, FmLine=pdf.make_indirect(fm_line)),
            ExtGState=pikepdf.Dictionary(GS15=pikepdf.Dictionary(ca=0.15, CA=0.15)),
        )
        pg.Contents = pdf.make_stream(
            # Dark corner badge in bottom-right
            b"q 50 0 0 50 530 20 cm /ImBadge Do Q\n"
            # Soft drop shadow in center behind illustration
            b"q 240 0 0 210 180 280 cm /ImShadow Do Q\n"
            # Tiny translucent bar (cov < 0.03)
            b"q /GS15 gs 20 0 0 60 280 400 cm /ImBar Do Q\n"
            # Stroke-only translucent diagonal connector Form
            b"q /GS15 gs 1 0 0 1 180 560 cm /FmLine Do Q\n"
            # Clipped-out invisible dark heading text (must NOT receive floating enhancer rule!)
            b"q 0 0 1 1 re W n 0 0 0 rg BT /F1 22 Tf 80 680 Td (ClippedInvisibleTitle) Tj ET Q\n"
            # Visible body text
            b"0 0 0 rg BT /F1 11 Tf 60 620 Td (Normal visible paragraph body text for enhancement gate check.) Tj ET\n"
        )
        pdf.save(src)

    st = DarkModeConverter("warm-charcoal", watermarks="remove", enhance="always").convert(src, out)
    assert st["watermarks_removed"] == 0, f"False positive removal occurred: {st}"

    # Verify clipped invisible heading did NOT get promoted to outlines or get a stray gold left_bar
    doc = pdfium.PdfDocument(str(out))
    toc = [t.get_title() for t in doc.get_toc()]
    doc.close()
    assert not any("ClippedInvisibleTitle" in t for t in toc)
    with pikepdf.open(out) as chk:
        insts = pikepdf.parse_content_stream(chk.pages[0])
        for ins in insts:
            if str(ins.operator) == "re" and len(ins.operands) == 4:
                x, y, w, h = [float(v) for v in ins.operands]
                assert not (65 < x < 90 and 660 < y < 710 and 1.0 < w < 4.0 and h > 10.0), "Stray rule drawn for clipped heading!"
