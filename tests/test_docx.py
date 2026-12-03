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
