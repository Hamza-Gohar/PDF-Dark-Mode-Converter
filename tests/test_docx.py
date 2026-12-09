"""Comprehensive pytest suite for OOXML (.docx) dark-mode conversion and CLI routing."""

from __future__ import annotations

import io
import shutil
import sys
import zipfile
from pathlib import Path
from typing import Dict, List

import numpy as np
import pytest
from lxml import etree
from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from darkpdf_core import (
    THEMES,
    DocxDarkModeConverter,
    EncryptedDocxError,
    get_theme,
)
from darkpdf_core.colors import hex_to_rgb, wcag_contrast, wcag_luminance
from darkpdf_core.cli import EXIT_ERROR, EXIT_OK, EXIT_PASSWORD, EXIT_USAGE, main as cli_main
from darkpdf_core.docx_converter import (
    OLE2_MAGIC,
    R_STRICT,
    R_TRANS,
    SEQ_DOCUMENT,
    SEQ_RPR,
    SEQ_SETTINGS,
    W_STRICT,
    W_TRANS,
    export_docx_to_pdf,
)
from tests.verify_pdf import audit_pdf_pixels

REL_PKG = "http://schemas.openxmlformats.org/package/2006/relationships"
REL_OFFICE = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
CT_PKG = "http://schemas.openxmlformats.org/package/2006/content-types"


def _make_rels_xml(entries: List[tuple[str, str, str]]) -> bytes:
    lines = [
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
        f'<Relationships xmlns="{REL_PKG}">',
    ]
    for rid, rtype, target in entries:
        lines.append(f'  <Relationship Id="{rid}" Type="{rtype}" Target="{target}"/>')
    lines.append("</Relationships>")
    return "\n".join(lines).encode("utf-8")


def _build_docx(out_path: Path, parts: Dict[str, bytes]) -> Path:
    defaults = [
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>',
        '<Default Extension="xml" ContentType="application/xml"/>',
    ]
    if any(k.lower().endswith(".png") for k in parts):
        defaults.append('<Default Extension="png" ContentType="image/png"/>')
    if any(k.lower().endswith((".jpg", ".jpeg")) for k in parts):
        defaults.append('<Default Extension="jpg" ContentType="image/jpeg"/>')

    overrides = []
    ct_map = {
        "word/document.xml": "application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml",
        "word/styles.xml": "application/vnd.openxmlformats-officedocument.wordprocessingml.styles+xml",
        "word/settings.xml": "application/vnd.openxmlformats-officedocument.wordprocessingml.settings+xml",
        "word/theme/theme1.xml": "application/vnd.openxmlformats-officedocument.theme+xml",
        "word/header1.xml": "application/vnd.openxmlformats-officedocument.wordprocessingml.header+xml",
        "word/footer1.xml": "application/vnd.openxmlformats-officedocument.wordprocessingml.footer+xml",
        "word/footnotes.xml": "application/vnd.openxmlformats-officedocument.wordprocessingml.footnotes+xml",
        "word/charts/chart1.xml": "application/vnd.openxmlformats-officedocument.drawingml.chart+xml",
    }
    for pname, ctype in ct_map.items():
        if pname in parts:
            overrides.append(f'<Override PartName="/{pname}" ContentType="{ctype}"/>')

    if "[Content_Types].xml" not in parts:
        ct_xml = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
            f'<Types xmlns="{CT_PKG}">'
            + "".join(defaults)
            + "".join(overrides)
            + "</Types>"
        ).encode("utf-8")
        parts["[Content_Types].xml"] = ct_xml

    if "_rels/.rels" not in parts:
        parts["_rels/.rels"] = _make_rels_xml(
            [("rId1", f"{REL_OFFICE}/officeDocument", "word/document.xml")]
        )

    if "word/_rels/document.xml.rels" not in parts:
        doc_rels: List[tuple[str, str, str]] = []
        idx = 1
        if "word/styles.xml" in parts:
            doc_rels.append((f"rId{idx}", f"{REL_OFFICE}/styles", "styles.xml"))
            idx += 1
        if "word/settings.xml" in parts:
            doc_rels.append((f"rId{idx}", f"{REL_OFFICE}/settings", "settings.xml"))
            idx += 1
        if "word/theme/theme1.xml" in parts:
            doc_rels.append((f"rId{idx}", f"{REL_OFFICE}/theme", "theme/theme1.xml"))
            idx += 1
        if "word/header1.xml" in parts:
            doc_rels.append((f"rId{idx}", f"{REL_OFFICE}/header", "header1.xml"))
            idx += 1
        if "word/footer1.xml" in parts:
            doc_rels.append((f"rId{idx}", f"{REL_OFFICE}/footer", "footer1.xml"))
            idx += 1
        if "word/charts/chart1.xml" in parts:
            doc_rels.append((f"rId{idx}", f"{REL_OFFICE}/chart", "charts/chart1.xml"))
            idx += 1
        parts["word/_rels/document.xml.rels"] = _make_rels_xml(doc_rels)

    with zipfile.ZipFile(out_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for k, v in parts.items():
            zf.writestr(k, v)
    return out_path


def _assert_schema_subsequence(elem: etree._Element, seq: tuple[str, ...]) -> None:
    positions = [seq.index(ch.tag.split("}")[-1]) for ch in elem if ch.tag.split("}")[-1] in seq]
    assert positions == sorted(positions), (
        f"Schema order violated inside <{elem.tag.split('}')[-1]}>: "
        f"{[c.tag.split('}')[-1] for c in elem]}"
    )


def _read_zip_xml(path: Path, part: str) -> etree._Element:
    with zipfile.ZipFile(path, "r") as zf:
        return etree.fromstring(zf.read(part))


def test_docx_schema_order_rtl_urdu_and_pgborders(tmp_path: Path) -> None:
    """Verify RTL Urdu/Nastaliq rPr schema ordering, pgBorders, table themeColor stripping, and synthetic settings."""
    doc_xml = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<w:document xmlns:w="{W_TRANS}" xmlns:r="{R_TRANS}">
  <w:body>
    <w:p>
      <w:pPr><w:bidi/></w:pPr>
      <w:r>
        <w:rPr>
          <w:rFonts w:ascii="Dubai" w:hAnsi="Dubai" w:cs="Jameel Noori Nastaleeq"/>
          <w:rtl/>
          <w:lang w:val="en-US" w:bidi="ur-PK"/>
        </w:rPr>
        <w:t>ترجمۃ القرآن المجید</w:t>
      </w:r>
      <w:r>
        <w:rPr>
          <w:color w:val="000000" w:themeColor="text1"/>
          <w:rtl/>
        </w:rPr>
        <w:t>آیت نمبر ۱</w:t>
      </w:r>
    </w:p>
    <w:tbl>
      <w:tblPr>
        <w:tblBorders>
          <w:top w:val="single" w:sz="4" w:color="000000" w:themeColor="text1"/>
          <w:insideH w:val="single" w:sz="4" w:color="auto"/>
        </w:tblBorders>
      </w:tblPr>
      <w:tr><w:tc><w:p><w:r><w:t>خانہ</w:t></w:r></w:p></w:tc></w:tr>
    </w:tbl>
    <w:sectPr>
      <w:pgBorders w:offsetFrom="page">
        <w:top w:val="triple" w:sz="6" w:color="auto"/>
        <w:bottom w:val="triple" w:sz="6" w:color="000000" w:themeColor="text1"/>
      </w:pgBorders>
    </w:sectPr>
  </w:body>
</w:document>""".encode("utf-8")

    styles_xml = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<w:styles xmlns:w="{W_TRANS}">
  <w:docDefaults>
    <w:rPrDefault>
      <w:rPr>
        <w:rFonts w:cs="Jameel Noori Nastaleeq"/>
        <w:lang w:val="en-US" w:bidi="ur-PK"/>
      </w:rPr>
    </w:rPrDefault>
  </w:docDefaults>
  <w:style w:type="paragraph" w:styleId="Heading3">
    <w:rPr>
      <w:color w:val="434343"/>
      <w:rtl/>
    </w:rPr>
  </w:style>
</w:styles>""".encode("utf-8")

    settings_xml = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<w:settings xmlns:w="{W_TRANS}">
  <w:zoom w:percent="100"/>
  <w:compat/>
</w:settings>""".encode("utf-8")

    src = _build_docx(
        tmp_path / "urdu_rtl.docx",
        {
            "word/document.xml": doc_xml,
            "word/styles.xml": styles_xml,
            "word/settings.xml": settings_xml,
        },
    )
    out = tmp_path / "urdu_rtl_dark.docx"
    stats = DocxDarkModeConverter("warm-charcoal").convert(src, out)
    assert stats["skipped_dark"] == 0
    assert stats["parts_updated"] >= 3

    out_doc = _read_zip_xml(out, "word/document.xml")
    _assert_schema_subsequence(out_doc, SEQ_DOCUMENT)
    bg = out_doc[0]
    assert bg.tag == f"{{{W_TRANS}}}background"
    assert bg.get(f"{{{W_TRANS}}}color") == "16181D"

    for rpr in out_doc.iter(f"{{{W_TRANS}}}rPr"):
        _assert_schema_subsequence(rpr, SEQ_RPR)

    # Confirm RTL and Arabic/Urdu strings are preserved verbatim
    assert any(t.text == "ترجمۃ القرآن المجید" for t in out_doc.iter(f"{{{W_TRANS}}}t"))
    assert len(list(out_doc.iter(f"{{{W_TRANS}}}rtl"))) == 2
    assert len(list(out_doc.iter(f"{{{W_TRANS}}}bidi"))) == 1

    # Borders must strip themeColor and use readable dark-mode border color
    for bdr in list(out_doc.iter(f"{{{W_TRANS}}}pgBorders")) + list(out_doc.iter(f"{{{W_TRANS}}}tblBorders")):
        for edge in bdr:
            assert edge.get(f"{{{W_TRANS}}}themeColor") is None
            val = edge.get(f"{{{W_TRANS}}}color")
            assert val not in (None, "auto", "000000")

    out_settings = _read_zip_xml(out, "word/settings.xml")
    _assert_schema_subsequence(out_settings, SEQ_SETTINGS)
    assert out_settings.find(f"{{{W_TRANS}}}displayBackgroundShape") is not None

    out_styles = _read_zip_xml(out, "word/styles.xml")
    dd_rpr = out_styles.find(f".//{{{W_TRANS}}}docDefaults/{{{W_TRANS}}}rPrDefault/{{{W_TRANS}}}rPr")
    assert dd_rpr is not None
    _assert_schema_subsequence(dd_rpr, SEQ_RPR)
    assert dd_rpr.find(f"{{{W_TRANS}}}color").get(f"{{{W_TRANS}}}val") == "E6E0D4"

    h3_clr = out_styles.find(f".//{{{W_TRANS}}}style[@{{{W_TRANS}}}styleId='Heading3']//{{{W_TRANS}}}color")
    assert h3_clr is not None
    assert wcag_contrast(hex_to_rgb(h3_clr.get(f"{{{W_TRANS}}}val")), hex_to_rgb("16181D")) >= 7.0

    # Minimal docx lacking settings.xml & styles.xml entirely: converter creates settings & updates Content_Types/rels
    bare = _build_docx(tmp_path / "bare.docx", {"word/document.xml": doc_xml})
    bare_out = tmp_path / "bare_dark.docx"
    DocxDarkModeConverter("midnight-slate").convert(bare, bare_out)
    with zipfile.ZipFile(bare_out, "r") as zf:
        names = set(zf.namelist())
        assert "word/settings.xml" in names
        ct = etree.fromstring(zf.read("[Content_Types].xml"))
        assert any(el.get("PartName") == "/word/settings.xml" for el in ct)
        rels = etree.fromstring(zf.read("word/_rels/document.xml.rels"))
        assert any(el.get("Target") == "settings.xml" for el in rels)


def test_docx_style_inheritance_tblstylepr_highlight_and_themes(tmp_path: Path) -> None:
    """Verify basedOn topological inheritance, tblStylePr banding/headers, highlights->shd, and fldSimple."""
    theme_xml = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<a:theme xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" name="Custom">
  <a:themeElements>
    <a:clrScheme name="Custom">
      <a:dk1><a:srgbClr val="000000"/></a:dk1>
      <a:lt1><a:srgbClr val="FFFFFF"/></a:lt1>
      <a:dk2><a:srgbClr val="1F497D"/></a:dk2>
      <a:lt2><a:srgbClr val="EEECE1"/></a:lt2>
      <a:accent1><a:srgbClr val="4472C4"/></a:accent1>
      <a:accent2><a:srgbClr val="ED7D31"/></a:accent2>
      <a:accent3><a:srgbClr val="A5A5A5"/></a:accent3>
      <a:accent4><a:srgbClr val="FFC000"/></a:accent4>
      <a:accent5><a:srgbClr val="5B9BD5"/></a:accent5>
      <a:accent6><a:srgbClr val="70AD47"/></a:accent6>
      <a:hlink><a:srgbClr val="0563C1"/></a:hlink>
      <a:folHlink><a:srgbClr val="954F72"/></a:folHlink>
    </a:clrScheme>
    <a:fillStyleLst>
      <a:solidFill><a:schemeClr val="phClr"/></a:solidFill>
      <a:solidFill><a:schemeClr val="accent1"/></a:solidFill>
    </a:fillStyleLst>
    <a:lnStyleLst>
      <a:ln w="9525"><a:solidFill><a:schemeClr val="accent1"/></a:solidFill></a:ln>
    </a:lnStyleLst>
  </a:themeElements>
</a:theme>""".encode("utf-8")

    # ChildCard appears BEFORE ParentCard intentionally to exercise topological resolution
    styles_xml = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<w:styles xmlns:w="{W_TRANS}">
  <w:style w:type="paragraph" w:styleId="ChildCard">
    <w:basedOn w:val="ParentCard"/>
    <w:rPr><w:color w:val="333333"/></w:rPr>
  </w:style>
  <w:style w:type="paragraph" w:styleId="ParentCard">
    <w:pPr><w:shd w:val="clear" w:fill="F2F2F2"/></w:pPr>
    <w:rPr><w:color w:val="222222"/></w:rPr>
  </w:style>
  <w:style w:type="table" w:styleId="CustomTable">
    <w:tblStylePr w:type="firstRow">
      <w:tcPr><w:shd w:val="clear" w:fill="1F4E79"/></w:tcPr>
      <w:rPr><w:color w:val="FFFFFF"/></w:rPr>
    </w:tblStylePr>
    <w:tblStylePr w:type="band1Horz">
      <w:tcPr><w:shd w:val="clear" w:fill="D9E1F2"/></w:tcPr>
    </w:tblStylePr>
  </w:style>
</w:styles>""".encode("utf-8")

    doc_xml = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<w:document xmlns:w="{W_TRANS}">
  <w:body>
    <w:p>
      <w:pPr><w:pStyle w:val="ChildCard"/></w:pPr>
      <w:r><w:t>Inherited card body</w:t></w:r>
      <w:fldSimple w:instr="PAGE"><w:r><w:rPr><w:color w:val="111111"/></w:rPr><w:t>1</w:t></w:r></w:fldSimple>
    </w:p>
    <w:tbl>
      <w:tblPr>
        <w:tblStyle w:val="CustomTable"/>
        <w:tblLook w:firstRow="1" w:noHBand="0"/>
      </w:tblPr>
      <w:tr>
        <w:tc><w:p><w:r><w:rPr><w:color w:val="FFFFFF"/></w:rPr><w:t>Header</w:t></w:r></w:p></w:tc>
      </w:tr>
      <w:tr>
        <w:tc><w:p><w:r><w:rPr><w:color w:val="000000" w:themeColor="text1" w:themeTint="80"/></w:rPr><w:t>Banded text</w:t></w:r></w:p></w:tc>
      </w:tr>
      <w:tr>
        <w:tc><w:p><w:r><w:rPr><w:color w:val="FF0000"/><w:highlight w:val="yellow"/></w:rPr><w:t>Highlighted note</w:t></w:r></w:p></w:tc>
      </w:tr>
      <w:tr>
        <w:tc>
          <w:tcPr><w:shd w:val="pct25" w:color="000000" w:fill="FFFFFF"/></w:tcPr>
          <w:p>
            <w:r><w:rPr><w:color w:val="101010"/><w:shd w:val="clear" w:fill="FFFFFF"/></w:rPr><w:t>Pct + copy paste</w:t></w:r>
          </w:p>
        </w:tc>
      </w:tr>
    </w:tbl>
  </w:body>
</w:document>""".encode("utf-8")

    src = _build_docx(
        tmp_path / "styles_tables.docx",
        {
            "word/document.xml": doc_xml,
            "word/styles.xml": styles_xml,
            "word/theme/theme1.xml": theme_xml,
        },
    )
    out = tmp_path / "styles_tables_dark.docx"
    DocxDarkModeConverter("warm-charcoal").convert(src, out)

    out_styles = _read_zip_xml(out, "word/styles.xml")
    parent_fill = out_styles.find(
        f".//{{{W_TRANS}}}style[@{{{W_TRANS}}}styleId='ParentCard']//{{{W_TRANS}}}shd"
    ).get(f"{{{W_TRANS}}}fill")
    child_ink = out_styles.find(
        f".//{{{W_TRANS}}}style[@{{{W_TRANS}}}styleId='ChildCard']//{{{W_TRANS}}}color"
    ).get(f"{{{W_TRANS}}}val")
    assert wcag_contrast(hex_to_rgb(child_ink), hex_to_rgb(parent_fill)) >= 7.0

    # Header row dark navy preserved and white ink stays readable
    header_fill = out_styles.find(
        f".//{{{W_TRANS}}}tblStylePr[@{{{W_TRANS}}}type='firstRow']//{{{W_TRANS}}}shd"
    ).get(f"{{{W_TRANS}}}fill")
    assert wcag_luminance(hex_to_rgb(header_fill)) < 0.20

    out_doc = _read_zip_xml(out, "word/document.xml")
    rows = out_doc.findall(f".//{{{W_TRANS}}}tr")

    # Header cell white text preserved readable against dark navy header
    hdr_clr = rows[0].find(f".//{{{W_TRANS}}}color").get(f"{{{W_TRANS}}}val")
    assert wcag_contrast(hex_to_rgb(hdr_clr), hex_to_rgb(header_fill)) >= 7.0

    # fldSimple inner run color updated from #111111
    fld_clr = out_doc.find(f".//{{{W_TRANS}}}fldSimple//{{{W_TRANS}}}color").get(f"{{{W_TRANS}}}val")
    assert wcag_contrast(hex_to_rgb(fld_clr), hex_to_rgb(parent_fill)) >= 7.0

    # Theme tint stripped and color mapped
    banded_clr_el = rows[1].find(f".//{{{W_TRANS}}}color")
    assert banded_clr_el.get(f"{{{W_TRANS}}}themeColor") is None
    assert banded_clr_el.get(f"{{{W_TRANS}}}themeTint") is None

    # Highlight yellow converted into dark <w:shd> with >= 7.0:1 text contrast
    hl_rpr = rows[2].find(f".//{{{W_TRANS}}}rPr")
    assert hl_rpr.find(f"{{{W_TRANS}}}highlight") is None
    hl_shd = hl_rpr.find(f"{{{W_TRANS}}}shd")
    hl_clr = hl_rpr.find(f"{{{W_TRANS}}}color")
    assert hl_shd is not None and hl_clr is not None
    assert wcag_luminance(hex_to_rgb(hl_shd.get(f"{{{W_TRANS}}}fill"))) < 0.25
    assert wcag_contrast(hex_to_rgb(hl_clr.get(f"{{{W_TRANS}}}val")), hex_to_rgb(hl_shd.get(f"{{{W_TRANS}}}fill"))) >= 7.0
    _assert_schema_subsequence(hl_rpr, SEQ_RPR)

    # Row 4: pct25 converted cleanly to clear shading on dark tone; copy-paste FFFFFF stripped to page bg
    pct_shd = rows[3].find(f".//{{{W_TRANS}}}tcPr/{{{W_TRANS}}}shd")
    assert pct_shd.get(f"{{{W_TRANS}}}val") == "clear"
    assert wcag_luminance(hex_to_rgb(pct_shd.get(f"{{{W_TRANS}}}fill"))) < 0.15
    run_shd = rows[3].find(f".//{{{W_TRANS}}}rPr/{{{W_TRANS}}}shd")
    assert run_shd.get(f"{{{W_TRANS}}}fill") == "16181D"


def test_docx_dml_shapes_vml_watermarks_charts_and_alternate_content(tmp_path: Path) -> None:
    """Verify DrawingML fillRef inheritance vs noFill, mc:AlternateContent, VML watermarks, and charts."""
    A_NS = "http://schemas.openxmlformats.org/drawingml/2006/main"
    C_NS = "http://schemas.openxmlformats.org/drawingml/2006/chart"
    MC_NS = "http://schemas.openxmlformats.org/markup-compatibility/2006"
    WPS_NS = "http://schemas.microsoft.com/office/word/2010/wordprocessingShape"
    WP_NS = "http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing"
    V_NS = "urn:schemas-microsoft-com:vml"

    doc_xml = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<w:document xmlns:w="{W_TRANS}" xmlns:wp="{WP_NS}" xmlns:a="{A_NS}" xmlns:mc="{MC_NS}" xmlns:wps="{WPS_NS}" xmlns:v="{V_NS}" xmlns:r="{R_TRANS}">
  <w:body>
    <w:p>
      <w:r>
        <mc:AlternateContent>
          <mc:Choice Requires="wps">
            <w:drawing>
              <wp:inline>
                <a:graphic><a:graphicData>
                  <wps:wsp>
                    <wps:spPr/>
                    <wps:style>
                      <a:lnRef idx="1"><a:schemeClr val="accent1"/></a:lnRef>
                      <a:fillRef idx="2"><a:schemeClr val="dk2"/></a:fillRef>
                      <a:fontRef idx="minor"><a:schemeClr val="lt1"/></a:fontRef>
                    </wps:style>
                    <wps:txbx>
                      <w:txbxContent><w:p><w:r><w:rPr><w:color w:val="FFFFFF"/></w:rPr><w:t>Accent Banner</w:t></w:r></w:p></w:txbxContent>
                    </wps:txbx>
                  </wps:wsp>
                </a:graphicData></a:graphic>
              </wp:inline>
            </w:drawing>
          </mc:Choice>
          <mc:Fallback>
            <w:pict>
              <v:rect fillcolor="#F5F5F5" strokecolor="#000000">
                <v:textbox><w:txbxContent><w:p><w:r><w:rPr><w:color w:val="000000"/></w:rPr><w:t>Fallback</w:t></w:r></w:p></w:txbxContent></v:textbox>
              </v:rect>
            </w:pict>
          </mc:Fallback>
        </mc:AlternateContent>
      </w:r>
    </w:p>
    <w:p>
      <w:r>
        <w:drawing><wp:inline><a:graphic><a:graphicData>
          <wps:wsp>
            <wps:spPr><a:noFill/></wps:spPr>
            <wps:style><a:fillRef idx="2"><a:schemeClr val="dk2"/></a:fillRef></wps:style>
            <wps:txbx>
              <w:txbxContent><w:p><w:r><w:rPr><w:color w:val="111111"/></w:rPr><w:t>Transparent box</w:t></w:r></w:p></w:txbxContent>
            </wps:txbx>
          </wps:wsp>
        </a:graphicData></a:graphic></wp:inline></w:drawing>
      </w:r>
    </w:p>
  </w:body>
</w:document>""".encode("utf-8")

    header_xml = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<w:hdr xmlns:w="{W_TRANS}" xmlns:v="{V_NS}" xmlns:o="urn:schemas-microsoft-com:office:office">
  <w:p><w:r><w:pict>
    <v:shape id="PowerPlusWaterMarkObject1" fillcolor="silver" stroked="f">
      <v:fill opacity=".5"/>
      <v:textpath string="CONFIDENTIAL"/>
    </v:shape>
  </w:pict></w:r></w:p>
</w:hdr>""".encode("utf-8")

    # Chart intentionally omits <c:spPr> on both <c:chartSpace> and <c:plotArea>
    chart_xml = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<c:chartSpace xmlns:c="{C_NS}" xmlns:a="{A_NS}">
  <c:chart>
    <c:plotArea>
      <c:barChart>
        <c:ser><c:spPr><a:solidFill><a:schemeClr val="accent1"/></a:solidFill></c:spPr></c:ser>
      </c:barChart>
    </c:plotArea>
  </c:chart>
  <c:txPr><a:bodyPr/><a:lstStyle/><a:p><a:pPr><a:defRPr><a:solidFill><a:srgbClr val="000000"/></a:solidFill></a:defRPr></a:pPr></a:p></c:txPr>
</c:chartSpace>""".encode("utf-8")

    src = _build_docx(
        tmp_path / "shapes_chart.docx",
        {
            "word/document.xml": doc_xml,
            "word/header1.xml": header_xml,
            "word/charts/chart1.xml": chart_xml,
        },
    )

    out_dim = tmp_path / "shapes_chart_dim.docx"
    DocxDarkModeConverter("warm-charcoal", watermarks="dim").convert(src, out_dim)

    out_doc = _read_zip_xml(out_dim, "word/document.xml")
    # Choice banner text stayed light over dark dk2 fillRef
    choice_txt_clr = out_doc.find(f".//{{{WPS_NS}}}txbx//{{{W_TRANS}}}color").get(f"{{{W_TRANS}}}val")
    assert wcag_luminance(hex_to_rgb(choice_txt_clr)) > 0.55

    # Fallback VML box darkened and its black text lightened
    vrect = out_doc.find(f".//{{{V_NS}}}rect")
    assert wcag_luminance(hex_to_rgb(vrect.get("fillcolor").lstrip("#"))) < 0.10
    fb_clr = vrect.find(f".//{{{W_TRANS}}}color").get(f"{{{W_TRANS}}}val")
    assert wcag_luminance(hex_to_rgb(fb_clr)) > 0.55

    # Transparent noFill box lightened #111111 against page bg
    wsps = out_doc.findall(f".//{{{WPS_NS}}}wsp")
    nofill_clr = wsps[1].find(f".//{{{W_TRANS}}}color").get(f"{{{W_TRANS}}}val")
    assert wcag_contrast(hex_to_rgb(nofill_clr), hex_to_rgb("16181D")) >= 7.0

    # VML watermark in header dimmed
    out_hdr_dim = _read_zip_xml(out_dim, "word/header1.xml")
    wm_shape = out_hdr_dim.find(f".//{{{V_NS}}}shape")
    wm_fill = wm_shape.find(f"{{{V_NS}}}fill")
    assert float(wm_fill.get("opacity").rstrip("f")) <= 0.16

    # keep-original leaves watermark opacity intact
    out_keep = tmp_path / "shapes_chart_keep.docx"
    DocxDarkModeConverter("warm-charcoal", watermarks="keep-original").convert(src, out_keep)
    out_hdr_keep = _read_zip_xml(out_keep, "word/header1.xml")
    assert out_hdr_keep.find(f".//{{{V_NS}}}fill").get("opacity") == ".5"

    # Chart spPr synthesized in schema order before txPr/printSettings; title text lightened
    out_chart = _read_zip_xml(out_dim, "word/charts/chart1.xml")
    assert out_chart.find(f"{{{C_NS}}}spPr") is not None
    assert list(out_chart).index(out_chart.find(f"{{{C_NS}}}spPr")) < list(out_chart).index(out_chart.find(f"{{{C_NS}}}txPr"))
    assert out_chart.find(f".//{{{C_NS}}}plotArea/{{{C_NS}}}spPr") is not None
    title_clr = out_chart.find(f".//{{{A_NS}}}defRPr//{{{A_NS}}}srgbClr").get("val")
    assert wcag_contrast(hex_to_rgb(title_clr), hex_to_rgb("16181D")) >= 7.0


def test_docx_shared_media_context_cloning_and_diagrams(tmp_path: Path) -> None:
    """Verify shared media cloning across watermark vs normal, black transparent equations, and white logos on dark cards."""
    WP_NS = "http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing"
    A_NS = "http://schemas.openxmlformats.org/drawingml/2006/main"
    PIC_NS = "http://schemas.openxmlformats.org/drawingml/2006/picture"
    WPS_NS = "http://schemas.microsoft.com/office/word/2010/wordprocessingShape"

    # 1) Shared bright JPEG (diagram/banner logo) used as BOTH header watermark and normal body graphic
    shared_img = Image.new("RGB", (240, 120), (255, 255, 255))
    draw = ImageDraw.Draw(shared_img)
    draw.rectangle([20, 20, 220, 100], outline=(10, 10, 10), width=4)
    buf_shared = io.BytesIO()
    shared_img.save(buf_shared, format="JPEG", quality=92)

    # 2) Black-on-transparent equation PNG
    eq_img = Image.new("RGBA", (200, 60), (0, 0, 0, 0))
    eq_draw = ImageDraw.Draw(eq_img)
    eq_draw.line([(20, 30), (180, 30)], fill=(0, 0, 0, 255), width=5)
    buf_eq = io.BytesIO()
    eq_img.save(buf_eq, format="PNG")

    # 3) White-on-transparent icon PNG placed inside dark #0F172A shape
    white_icon = Image.new("RGBA", (120, 120), (0, 0, 0, 0))
    wi_draw = ImageDraw.Draw(white_icon)
    wi_draw.ellipse([20, 20, 100, 100], fill=(255, 255, 255, 255))
    buf_white = io.BytesIO()
    white_icon.save(buf_white, format="PNG")

    def _pic_xml(rid: str) -> str:
        return f"""<w:drawing><wp:inline><a:graphic><a:graphicData>
  <pic:pic xmlns:pic="{PIC_NS}"><pic:blipFill><a:blip r:embed="{rid}"/></pic:blipFill></pic:pic>
</a:graphicData></a:graphic></wp:inline></w:drawing>"""

    doc_xml = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<w:document xmlns:w="{W_TRANS}" xmlns:wp="{WP_NS}" xmlns:a="{A_NS}" xmlns:wps="{WPS_NS}" xmlns:r="{R_TRANS}">
  <w:body>
    <w:p><w:r>{_pic_xml("rIdShared")}</w:r><w:r>{_pic_xml("rIdEq")}</w:r></w:p>
    <w:p><w:r><w:drawing><wp:inline><a:graphic><a:graphicData>
      <wps:wsp>
        <wps:spPr><a:solidFill><a:srgbClr val="0F172A"/></a:solidFill></wps:spPr>
        <wps:txbx><w:txbxContent><w:p><w:r>{_pic_xml("rIdWhite")}</w:r></w:p></w:txbxContent></wps:txbx>
      </wps:wsp>
    </a:graphicData></a:graphic></wp:inline></w:drawing></w:r></w:p>
  </w:body>
</w:document>""".encode("utf-8")

    header_xml = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<w:hdr xmlns:w="{W_TRANS}" xmlns:wp="{WP_NS}" xmlns:a="{A_NS}" xmlns:r="{R_TRANS}">
  <w:p><w:r><w:drawing><wp:anchor behindDoc="1"><a:graphic><a:graphicData>
    <pic:pic xmlns:pic="{PIC_NS}"><pic:blipFill><a:blip r:embed="rIdWm"/></pic:blipFill></pic:pic>
  </a:graphicData></a:graphic></wp:anchor></w:drawing></w:r></w:p>
</w:hdr>""".encode("utf-8")

    src = _build_docx(
        tmp_path / "media_contexts.docx",
        {
            "word/document.xml": doc_xml,
            "word/header1.xml": header_xml,
            "word/media/shared.jpg": buf_shared.getvalue(),
            "word/media/eq.png": buf_eq.getvalue(),
            "word/media/white_icon.png": buf_white.getvalue(),
            "word/_rels/document.xml.rels": _make_rels_xml(
                [
                    ("rIdH", f"{REL_OFFICE}/header", "header1.xml"),
                    ("rIdShared", f"{REL_OFFICE}/image", "media/shared.jpg"),
                    ("rIdEq", f"{REL_OFFICE}/image", "media/eq.png"),
                    ("rIdWhite", f"{REL_OFFICE}/image", "media/white_icon.png"),
                ]
            ),
            "word/_rels/header1.xml.rels": _make_rels_xml(
                [("rIdWm", f"{REL_OFFICE}/image", "media/shared.jpg")]
            ),
        },
    )

    out = tmp_path / "media_contexts_dark.docx"
    stats = DocxDarkModeConverter("warm-charcoal").convert(src, out)
    assert stats["watermarks_dimmed"] == 1
    assert stats["images_adapted"] >= 3

    with zipfile.ZipFile(out, "r") as zf:
        hdr_rels = etree.fromstring(zf.read("word/_rels/header1.xml.rels"))
        wm_target = hdr_rels.find(f"{{{REL_PKG}}}Relationship[@Id='rIdWm']").get("Target")
        assert wm_target.endswith("_wm.png")
        wm_img = Image.open(io.BytesIO(zf.read(f"word/{wm_target}"))).convert("RGBA")
        wm_alpha = np.asarray(wm_img, dtype=np.float32)[..., 3] / 255.0
        assert float(wm_alpha.mean()) < 0.25

        doc_rels = etree.fromstring(zf.read("word/_rels/document.xml.rels"))
        normal_target = doc_rels.find(f"{{{REL_PKG}}}Relationship[@Id='rIdShared']").get("Target")
        assert normal_target != wm_target
        normal_img = Image.open(io.BytesIO(zf.read(f"word/{normal_target}"))).convert("RGB")
        # Normal body diagram must NOT have become transparent or ultra-faint watermark
        assert np.asarray(normal_img).mean() > 25

        # Black-on-transparent equation became bright ink on transparent background
        eq_out = Image.open(io.BytesIO(zf.read("word/media/eq.png"))).convert("RGBA")
        eq_arr = np.asarray(eq_out, dtype=np.float32) / 255.0
        opaque = eq_arr[..., 3] > 0.5
        assert float(eq_arr[opaque, :3].mean()) > 0.55

        # White-on-transparent icon in dark banner stayed bright white!
        wi_out = Image.open(io.BytesIO(zf.read("word/media/white_icon.png"))).convert("RGBA")
        wi_arr = np.asarray(wi_out, dtype=np.float32) / 255.0
        wi_op = wi_arr[..., 3] > 0.5
        assert float(wi_arr[wi_op, :3].mean()) > 0.70

        ct = etree.fromstring(zf.read("[Content_Types].xml"))
        assert any((el.get("Extension") or "").lower() == "png" for el in ct)


def test_docx_strict_ooxml_encrypted_corrupt_and_idempotency(tmp_path: Path) -> None:
    """Verify Strict OOXML namespaces, OLE2 encryption error -> EXIT_PASSWORD, corrupt handling, and dark skip."""
    strict_doc = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<w:document xmlns:w="{W_STRICT}" xmlns:r="{R_STRICT}">
  <w:body>
    <w:p><w:r><w:rPr><w:color w:val="000000"/></w:rPr><w:t>Strict Word</w:t></w:r></w:p>
  </w:body>
</w:document>""".encode("utf-8")

    strict_src = _build_docx(tmp_path / "strict.docx", {"word/document.xml": strict_doc})
    strict_out = tmp_path / "strict_dark.docx"
    s1 = DocxDarkModeConverter("midnight-slate").convert(strict_src, strict_out)
    assert s1["skipped_dark"] == 0

    out_xml = _read_zip_xml(strict_out, "word/document.xml")
    bg = out_xml[0]
    assert bg.tag == f"{{{W_STRICT}}}background"
    assert bg.get(f"{{{W_STRICT}}}color") == "12161F"
    clr = out_xml.find(f".//{{{W_STRICT}}}color").get(f"{{{W_STRICT}}}val")
    assert wcag_contrast(hex_to_rgb(clr), hex_to_rgb("12161F")) >= 7.0

    # Running a second time skips already-dark .docx cleanly without double-conversion
    strict_reout = tmp_path / "strict_dark_2.docx"
    s2 = DocxDarkModeConverter("midnight-slate").convert(strict_out, strict_reout)
    assert s2["skipped_dark"] == 1

    # Encrypted OLE2 .docx (contains UTF-16LE EncryptedPackage directory entry)
    enc = tmp_path / "encrypted.docx"
    enc.write_bytes(OLE2_MAGIC + b"\x00" * 128 + "EncryptedPackage".encode("utf-16-le") + b"\x00" * 128)
    with pytest.raises(EncryptedDocxError):
        DocxDarkModeConverter("warm-charcoal").convert(enc, tmp_path / "enc_out.docx")
    assert cli_main([str(enc), "--out", str(tmp_path / "enc_cli.docx"), "--quiet"]) == EXIT_PASSWORD

    # Legacy binary .doc OLE2 renamed to .docx fails cleanly with EXIT_ERROR
    legacy_doc = tmp_path / "legacy_bin.docx"
    legacy_doc.write_bytes(OLE2_MAGIC + b"\x00" * 128 + "WordDocument".encode("utf-16-le") + b"\x00" * 128)
    with pytest.raises(ValueError, match="Legacy binary"):
        DocxDarkModeConverter("warm-charcoal").convert(legacy_doc, tmp_path / "legacy_out.docx")
    assert cli_main([str(legacy_doc), "--out", str(tmp_path / "legacy_cli.docx"), "--quiet"]) == EXIT_ERROR

    # Corrupt zip
    bad = tmp_path / "corrupt.docx"
    bad.write_bytes(b"not a zip at all")
    assert cli_main([str(bad), "--out", str(tmp_path / "bad_cli.docx"), "--quiet"]) == EXIT_ERROR


def test_docx_cli_routing_collisions_and_libreoffice_render(tmp_path: Path) -> None:
    """Verify CLI flag validation, ~$ lock skip, batch collision detection, and pixel-audited render across themes."""
    doc_xml = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<w:document xmlns:w="{W_TRANS}">
  <w:body>
    <w:p><w:r><w:rPr><w:color w:val="111111"/></w:rPr><w:t>Hello Dark DOCX</w:t></w:r></w:p>
    <w:tbl>
      <w:tblPr>
        <w:tblBorders>
          <w:top w:val="single" w:sz="4" w:color="000000"/>
          <w:bottom w:val="single" w:sz="4" w:color="000000"/>
        </w:tblBorders>
      </w:tblPr>
      <w:tr><w:tc><w:tcPr><w:shd w:val="clear" w:fill="EFEFEF"/></w:tcPr><w:p><w:r><w:t>Cell A</w:t></w:r></w:p></w:tc></w:tr>
    </w:tbl>
  </w:body>
</w:document>""".encode("utf-8")

    batch_dir = tmp_path / "batch"
    batch_dir.mkdir()
    d = _build_docx(batch_dir / "sample.docx", {"word/document.xml": doc_xml})
    # Office temporary lock file must be skipped quietly without error
    (batch_dir / "~$sample.docx").write_bytes(b"lockfile")

    # Default CLI creates 'sample (Dark Mode).docx'
    rc = cli_main([str(batch_dir), "--quiet"])
    assert rc == EXIT_OK
    dark_docx = batch_dir / "sample (Dark Mode).docx"
    assert dark_docx.exists()

    # Invalid flag combinations
    dummy_pdf = batch_dir / "sample.pdf"
    dummy_pdf.write_bytes(b"%PDF-1.4\n")
    assert cli_main([str(dummy_pdf), "--to", "docx", "--quiet"]) == EXIT_USAGE
    assert cli_main([str(d), "--to", "pdf", "--out", str(tmp_path / "wrong.docx"), "--quiet"]) == EXIT_USAGE

    # Collision check when both sample.pdf and sample.docx target 'sample (Dark Mode).pdf'
    rc_col = cli_main([str(batch_dir), "--to", "pdf", "--out-dir", str(tmp_path / "out_col"), "--force", "--quiet"])
    assert rc_col == EXIT_ERROR

    if not (shutil.which("libreoffice") or shutil.which("soffice")):
        return

    # Verify LibreOffice pixel rendering across all 4 themes!
    for tname in THEMES:
        dark_d = tmp_path / f"render_{tname}.docx"
        rendered_pdf = tmp_path / f"render_{tname}.pdf"
        DocxDarkModeConverter(tname).convert(d, dark_d)
        export_docx_to_pdf(dark_d, rendered_pdf)
        rep = audit_pdf_pixels(rendered_pdf, theme_name=tname, dpi=100)
        assert rep["failures"] == [], f"{tname}: {rep}"
        assert rep["max_bg_err"] <= 6.0
        assert rep["max_glare_frac"] <= 0.003

    # Verify CLI `--to pdf` works directly on `sample (Dark Mode).docx` without needing --force
    rc_pdf = cli_main([str(dark_docx), "--to", "pdf", "--quiet"])
    assert rc_pdf == EXIT_OK
    assert (batch_dir / "sample (Dark Mode).pdf").exists()


def test_docx_p0_missing_rels_synthesis_and_render(tmp_path: Path) -> None:
    """Minimal DOCX omitting word/_rels/document.xml.rels & settings.xml must synthesize rels so background renders dark."""
    doc_xml = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<w:document xmlns:w="{W_TRANS}">
  <w:body>
    <w:p><w:r><w:t>Minimal Bare Document</w:t></w:r></w:p>
  </w:body>
</w:document>""".encode("utf-8")
    ct_xml = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Types xmlns="{CT_PKG}">
  <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
  <Default Extension="xml" ContentType="application/xml"/>
  <Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>
</Types>""".encode("utf-8")
    top_rels = _make_rels_xml([("rId1", f"{REL_OFFICE}/officeDocument", "word/document.xml")])

    src = tmp_path / "minimal_bare.docx"
    out = tmp_path / "minimal_bare_dark.docx"
    with zipfile.ZipFile(src, "w") as zf:
        zf.writestr("[Content_Types].xml", ct_xml)
        zf.writestr("_rels/.rels", top_rels)
        zf.writestr("word/document.xml", doc_xml)

    DocxDarkModeConverter("warm-charcoal").convert(src, out)
    with zipfile.ZipFile(out, "r") as zf:
        names = set(zf.namelist())
        assert "word/settings.xml" in names
        assert "word/_rels/document.xml.rels" in names
        rels_el = etree.fromstring(zf.read("word/_rels/document.xml.rels"))
        assert any(r.get("Target") == "settings.xml" and r.get("Type", "").endswith("/settings") for r in rels_el)

    if shutil.which("libreoffice") or shutil.which("soffice"):
        pdf_out = tmp_path / "minimal_bare_dark.pdf"
        export_docx_to_pdf(out, pdf_out)
        rep = audit_pdf_pixels(pdf_out, theme_name="warm-charcoal", dpi=100)
        assert not rep["failures"], rep
        assert rep["max_bg_err"] <= 6.0


def test_docx_p1_numbering_omml_sdt_pattfill_chart_smartart_svg_pstyle(tmp_path: Path) -> None:
    """Verify numbering.xml <w:lvl><w:rPr>, OMML ctrlPr/<m:r>, SDT table rows, pattFill, chart ser/Ex, SmartArt, SVG, & dark-cell pStyle."""
    M_NS = "http://schemas.openxmlformats.org/officeDocument/2006/math"
    A_NS = "http://schemas.openxmlformats.org/drawingml/2006/main"
    C_NS = "http://schemas.openxmlformats.org/drawingml/2006/chart"
    WP_NS = "http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing"
    WPS_NS = "http://schemas.microsoft.com/office/word/2010/wordprocessingShape"
    DGM_NS = "http://schemas.openxmlformats.org/drawingml/2006/diagram"
    DSP_NS = "http://schemas.microsoft.com/office/drawing/2008/diagram"
    ASVG_NS = "http://schemas.microsoft.com/office/drawing/2016/SVG/main"

    styles_xml = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<w:styles xmlns:w="{W_TRANS}">
  <w:style w:type="paragraph" w:styleId="GoldHdr">
    <w:rPr><w:color w:val="C97A00"/></w:rPr>
  </w:style>
</w:styles>""".encode("utf-8")

    numbering_xml = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<w:numbering xmlns:w="{W_TRANS}">
  <w:abstractNum w:abstractNumId="1">
    <w:lvl w:ilvl="0">
      <w:rPr><w:color w:val="000000"/></w:rPr>
    </w:lvl>
  </w:abstractNum>
  <w:num w:numId="1"><w:abstractNumId w:val="1"/></w:num>
</w:numbering>""".encode("utf-8")

    doc_xml = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<w:document xmlns:w="{W_TRANS}" xmlns:r="{R_TRANS}" xmlns:m="{M_NS}" xmlns:wp="{WP_NS}" xmlns:a="{A_NS}" xmlns:wps="{WPS_NS}" xmlns:asvg="{ASVG_NS}">
  <w:body>
    <w:p>
      <w:pPr><w:shd w:val="clear" w:fill="102030"/></w:pPr>
      <m:oMath>
        <m:f>
          <m:fPr><m:ctrlPr><w:rPr><w:color w:val="000000"/></w:rPr></m:ctrlPr></m:fPr>
          <m:num><m:r><m:rPr><m:sty m:val="p"/></m:rPr><m:t>x</m:t></m:r></m:num>
          <m:den><m:r><m:rPr><m:sty m:val="p"/></m:rPr><m:t>y</m:t></m:r></m:den>
        </m:f>
      </m:oMath>
    </w:p>
    <w:tbl>
      <w:sdt><w:sdtContent>
        <w:tr><w:ins w:id="1">
          <w:tc>
            <w:tcPr><w:shd w:val="clear" w:fill="102030"/></w:tcPr>
            <w:p><w:pPr><w:pStyle w:val="GoldHdr"/></w:pPr><w:r><w:t>Gold Cell Header</w:t></w:r></w:p>
          </w:tc>
        </w:ins></w:tr>
      </w:sdtContent></w:sdt>
    </w:tbl>
    <w:p><w:r><w:drawing><wp:inline><a:graphic><a:graphicData>
      <wps:wsp>
        <wps:spPr>
          <a:prstGeom prst="rect"/>
          <a:pattFill prst="pct20">
            <a:fgClr><a:srgbClr val="000000"/></a:fgClr>
            <a:bgClr><a:srgbClr val="FFFFFF"/></a:bgClr>
          </a:pattFill>
        </wps:spPr>
      </wps:wsp>
    </a:graphicData></a:graphic></wp:inline></w:drawing></w:r></w:p>
    <w:p><w:r><w:drawing><wp:inline><a:graphic><a:graphicData>
      <pic:pic xmlns:pic="http://schemas.openxmlformats.org/drawingml/2006/picture">
        <pic:blipFill>
          <a:blip r:embed="rId2">
            <a:extLst><a:ext uri="{{96DAC541-7B7A-43D3-8B79-37D633B846F1}}"><asvg:svgBlip r:embed="rId9"/></a:ext></a:extLst>
          </a:blip>
        </pic:blipFill>
      </pic:pic>
    </a:graphicData></a:graphic></wp:inline></w:drawing></w:r></w:p>
  </w:body>
</w:document>""".encode("utf-8")

    chart_xml = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<c:chartSpace xmlns:c="{C_NS}" xmlns:a="{A_NS}">
  <c:spPr><a:ln w="12700"><a:solidFill><a:srgbClr val="000000"/></a:solidFill></a:ln></c:spPr>
  <c:chart>
    <c:plotArea>
      <c:barChart>
        <c:ser><c:spPr><a:solidFill><a:srgbClr val="000000"/></a:solidFill><a:ln><a:solidFill><a:srgbClr val="111111"/></a:solidFill></a:ln></c:spPr></c:ser>
        <c:ser><c:spPr><a:solidFill><a:srgbClr val="FFFFFF"/></a:solidFill></c:spPr></c:ser>
      </c:barChart>
    </c:plotArea>
  </c:chart>
</c:chartSpace>""".encode("utf-8")

    dgm_colors = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<dgm:colorsDef xmlns:dgm="{DGM_NS}" xmlns:a="{A_NS}">
  <dgm:styleLbl name="node0">
    <dgm:fillClrLst><a:srgbClr val="FFFFFF"/><a:srgbClr val="EFEFEF"/></dgm:fillClrLst>
    <dgm:txFillClrLst><a:srgbClr val="FFFFFF"/><a:srgbClr val="000000"/></dgm:txFillClrLst>
  </dgm:styleLbl>
</dgm:colorsDef>""".encode("utf-8")

    dgm_drawing = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<dsp:drawing xmlns:dsp="{DSP_NS}" xmlns:a="{A_NS}">
  <dsp:spTree>
    <dsp:sp>
      <dsp:spPr><a:solidFill><a:srgbClr val="FFFFFF"/></a:solidFill></dsp:spPr>
      <dsp:txBody><a:bodyPr/><a:lstStyle/><a:p><a:r><a:t>SmartNode</a:t></a:r></a:p></dsp:txBody>
    </dsp:sp>
  </dsp:spTree>
</dsp:drawing>""".encode("utf-8")

    svg_bytes = (
        b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 100">'
        b'<style>.cls{fill:#111111;stroke:#000000}</style>'
        b'<rect width="100%" height="100%" fill="#FFFFFF"/>'
        b'<path d="M10 10 L90 90"/>'
        b'<text class="cls" x="20" y="50">Hi</text>'
        b'</svg>'
    )
    png_buf = io.BytesIO()
    Image.new("RGB", (40, 40), (255, 255, 255)).save(png_buf, format="PNG")

    rels = _make_rels_xml([
        ("rId1", f"{REL_OFFICE}/styles", "styles.xml"),
        ("rId2", f"{REL_OFFICE}/image", "media/fallback.png"),
        ("rId3", f"{REL_OFFICE}/numbering", "numbering.xml"),
        ("rId4", f"{REL_OFFICE}/chart", "charts/chart1.xml"),
        ("rId9", f"{REL_OFFICE}/image", "media/icon.svg"),
    ])

    src = _build_docx(
        tmp_path / "p1_ooxml.docx",
        {
            "word/document.xml": doc_xml,
            "word/styles.xml": styles_xml,
            "word/numbering.xml": numbering_xml,
            "word/charts/chart1.xml": chart_xml,
            "word/diagrams/colors1.xml": dgm_colors,
            "word/diagrams/drawing1.xml": dgm_drawing,
            "word/media/fallback.png": png_buf.getvalue(),
            "word/media/icon.svg": svg_bytes,
            "word/_rels/document.xml.rels": rels,
        },
    )
    out = tmp_path / "p1_ooxml_dark.docx"
    DocxDarkModeConverter("warm-charcoal").convert(src, out)

    num_out = _read_zip_xml(out, "word/numbering.xml")
    lvl_clr = num_out.find(f".//{{{W_TRANS}}}lvl//{{{W_TRANS}}}color").get(f"{{{W_TRANS}}}val")
    assert wcag_luminance(hex_to_rgb(lvl_clr)) > 0.55

    doc_out = _read_zip_xml(out, "word/document.xml")
    ctrl_clr = doc_out.find(f".//{{{M_NS}}}ctrlPr//{{{W_TRANS}}}color").get(f"{{{W_TRANS}}}val")
    assert wcag_luminance(hex_to_rgb(ctrl_clr)) > 0.55

    # Ensure <m:r> places synthetic <w:rPr> strictly AFTER <m:rPr>
    mr = doc_out.find(f".//{{{M_NS}}}r")
    tags = [c.tag for c in mr]
    assert tags.index(f"{{{M_NS}}}rPr") < tags.index(f"{{{W_TRANS}}}rPr")

    # GoldHdr explicit pStyle inside dark cell retains chromatic hue (not crushed to monochrome gray/ivory)
    cell_run_clr = doc_out.find(f".//{{{W_TRANS}}}tc//{{{W_TRANS}}}rPr/{{{W_TRANS}}}color").get(f"{{{W_TRANS}}}val")
    c_rgb = hex_to_rgb(cell_run_clr)
    assert c_rgb[0] > c_rgb[2] + 0.08
    assert wcag_contrast(c_rgb, hex_to_rgb("16181D")) >= 5.5

    # pattFill background darkened and foreground border muted
    patt = doc_out.find(f".//{{{A_NS}}}pattFill")
    assert wcag_luminance(hex_to_rgb(patt.find(f"{{{A_NS}}}bgClr/{{{A_NS}}}srgbClr").get("val"))) < 0.05

    # Chart series black bar lifted >= 3.0 vs surface_card (#22262E) & white bar darkened
    chart_out = _read_zip_xml(out, "word/charts/chart1.xml")
    sers = chart_out.findall(f".//{{{C_NS}}}ser")
    bar0 = sers[0].find(f".//{{{A_NS}}}solidFill/{{{A_NS}}}srgbClr").get("val")
    bar1 = sers[1].find(f".//{{{A_NS}}}solidFill/{{{A_NS}}}srgbClr").get("val")
    assert wcag_contrast(hex_to_rgb(bar0), hex_to_rgb("22262E")) >= 3.0
    assert wcag_luminance(hex_to_rgb(bar1)) < 0.15

    # SmartArt colors & drawing shapes preserve <a:srgbClr>, adapt ALL children, & insert <a:solidFill>
    dgm_c_out = _read_zip_xml(out, "word/diagrams/colors1.xml")
    fills = [el.get("val") for el in dgm_c_out.findall(f".//{{{DGM_NS}}}fillClrLst/{{{A_NS}}}srgbClr")]
    txs = [el.get("val") for el in dgm_c_out.findall(f".//{{{DGM_NS}}}txFillClrLst/{{{A_NS}}}srgbClr")]
    assert len(fills) == 2 and all(wcag_luminance(hex_to_rgb(v)) < 0.12 for v in fills)
    assert len(txs) == 2 and all(wcag_luminance(hex_to_rgb(v)) > 0.55 for v in txs)
    dgm_d_out = _read_zip_xml(out, "word/diagrams/drawing1.xml")
    assert dgm_d_out.find(f".//{{{A_NS}}}rPr/{{{A_NS}}}solidFill/{{{A_NS}}}srgbClr") is not None

    # Embedded SVG via svgBlip rewritten inline including default-fill <path>, white canvas <rect>, and <style>
    svg_out = _read_zip_xml(out, "word/media/icon.svg")
    rect_fill = svg_out.find(".//{http://www.w3.org/2000/svg}rect").get("fill").lstrip("#")
    path_fill = svg_out.find(".//{http://www.w3.org/2000/svg}path").get("fill").lstrip("#")
    style_txt = svg_out.find(".//{http://www.w3.org/2000/svg}style").text
    assert wcag_luminance(hex_to_rgb(rect_fill)) < 0.05
    assert wcag_luminance(hex_to_rgb(path_fill)) > 0.55
    assert "#111111" not in style_txt and "#000000" not in style_txt


def test_docx_p1_chart_style_multihop_scheme_map(tmp_path: Path) -> None:
    """Verify style*.xml iterates across all nodes after mutation and resolves 2-hop clrSchemeMapping."""
    a_ns = "http://schemas.openxmlformats.org/drawingml/2006/main"
    doc_xml = f'<w:document xmlns:w="{W_TRANS}"><w:body><w:p><w:r><w:t>Chart style</w:t></w:r></w:p></w:body></w:document>'.encode("utf-8")
    settings_xml = (
        f'<w:settings xmlns:w="{W_TRANS}">'
        f'<w:clrSchemeMapping w:bg1="light1" w:tx1="dark1"/>'
        f'</w:settings>'
    ).encode("utf-8")
    theme_xml = (
        f'<a:theme xmlns:a="{a_ns}" name="T"><a:themeElements><a:clrScheme name="C">'
        f'<a:dk1><a:srgbClr val="000000"/></a:dk1>'
        f'<a:lt1><a:srgbClr val="FFFFFF"/></a:lt1>'
        f'<a:dk2><a:srgbClr val="222222"/></a:dk2>'
        f'<a:lt2><a:srgbClr val="EEEEEE"/></a:lt2>'
        f'<a:accent1><a:srgbClr val="4472C4"/></a:accent1>'
        f'<a:accent2><a:srgbClr val="ED7D31"/></a:accent2>'
        f'<a:accent3><a:srgbClr val="A5A5A5"/></a:accent3>'
        f'<a:accent4><a:srgbClr val="FFC000"/></a:accent4>'
        f'<a:accent5><a:srgbClr val="5B9BD5"/></a:accent5>'
        f'<a:accent6><a:srgbClr val="70AD47"/></a:accent6>'
        f'<a:hlink><a:srgbClr val="0563C1"/></a:hlink>'
        f'<a:folHlink><a:srgbClr val="954F72"/></a:folHlink>'
        f'</a:clrScheme></a:themeElements></a:theme>'
    ).encode("utf-8")
    cs_ns = "http://schemas.microsoft.com/office/drawing/2012/chartStyle"
    style1_xml = (
        f'<cs:chartStyle xmlns:cs="{cs_ns}" xmlns:a="{a_ns}" id="240">'
        f'<cs:axisTitle><cs:fontRef idx="minor"><a:srgbClr val="797979"/></cs:fontRef></cs:axisTitle>'
        f'<cs:chartArea><cs:fontRef idx="minor"><a:schemeClr val="tx1"/></cs:fontRef>'
        f'<cs:spPr><a:solidFill><a:schemeClr val="bg1"/></a:solidFill>'
        f'<a:ln w="9525"><a:solidFill><a:schemeClr val="tx1"><a:lumMod val="15000"/><a:lumOff val="85000"/></a:schemeClr></a:solidFill></a:ln>'
        f'</cs:spPr></cs:chartArea>'
        f'<cs:dataLabelCallout><cs:spPr><a:solidFill><a:schemeClr val="lt1"/></a:solidFill></cs:spPr></cs:dataLabelCallout>'
        f'</cs:chartStyle>'
    ).encode("utf-8")
    src = _build_docx(
        tmp_path / "p1_cs.docx",
        {
            "word/document.xml": doc_xml,
            "word/settings.xml": settings_xml,
            "word/theme/theme1.xml": theme_xml,
            "word/charts/style1.xml": style1_xml,
        },
    )
    out = tmp_path / "p1_cs_dark.docx"
    DocxDarkModeConverter("warm-charcoal").convert(src, out)
    cs_out = _read_zip_xml(out, "word/charts/style1.xml")
    assert not cs_out.findall(f".//{{{a_ns}}}schemeClr")
    area_fill = cs_out.find(f".//{{{cs_ns}}}chartArea/{{{cs_ns}}}spPr/{{{a_ns}}}solidFill/{{{a_ns}}}srgbClr").get("val")
    area_ln = cs_out.find(f".//{{{cs_ns}}}chartArea/{{{cs_ns}}}spPr/{{{a_ns}}}ln/{{{a_ns}}}solidFill/{{{a_ns}}}srgbClr").get("val")
    callout_fill = cs_out.find(f".//{{{cs_ns}}}dataLabelCallout/{{{cs_ns}}}spPr/{{{a_ns}}}solidFill/{{{a_ns}}}srgbClr").get("val")
    assert wcag_luminance(hex_to_rgb(area_fill)) < 0.05
    assert wcag_luminance(hex_to_rgb(area_ln)) < 0.15
    assert wcag_luminance(hex_to_rgb(callout_fill)) < 0.05


def test_docx_p2_lo_timeout_forwarding_and_recursive_docx(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify --lo-timeout forwards cleanly to export_docx_to_pdf and --recursive picks up nested .Docx files."""
    nested = tmp_path / "nested" / "sub"
    nested.mkdir(parents=True)
    doc_xml = f'<w:document xmlns:w="{W_TRANS}"><w:body><w:p><w:r><w:t>Hello Timeout</w:t></w:r></w:p></w:body></w:document>'.encode("utf-8")
    src = _build_docx(nested / "Sample.Docx", {"word/document.xml": doc_xml})

    seen_timeouts: List[int] = []

    def fake_export(docx_path: Path, pdf_out_path: Path, timeout: int = 120, progress_callback=None) -> None:
        seen_timeouts.append(timeout)
        pdf_out_path.write_bytes(b"%PDF-1.4\n")

    monkeypatch.setattr("darkpdf_core.cli.export_docx_to_pdf", fake_export)
    out_dir = tmp_path / "out_rec"
    rc = cli_main([str(tmp_path / "nested"), "--recursive", "--to", "pdf", "--lo-timeout", "45", "--out-dir", str(out_dir), "--quiet"])
    assert rc == EXIT_OK
    assert seen_timeouts == [45]
    assert (out_dir / "sub" / "Sample (Dark Mode).pdf").exists()



