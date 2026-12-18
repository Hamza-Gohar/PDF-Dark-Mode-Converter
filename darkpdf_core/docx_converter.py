"""OOXML (.docx) dark-mode converter reusing OKLab color science and image pipelines."""

from __future__ import annotations

import colorsys
import io
import os
import posixpath
import re
import shutil
import signal
import subprocess
import tempfile
import time
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple
from urllib.parse import unquote

from lxml import etree
from PIL import Image, ImageColor

from .colors import (
    RGB,
    Theme,
    ensure_contrast,
    get_theme,
    hex_to_rgb,
    lerp_oklab,
    linear_to_srgb,
    map_color,
    srgb_to_linear,
    wcag_contrast,
    wcag_luminance,
)
from .images import adapt_photo_pil, adapt_scan_or_diagram_pil, adapt_watermark_pil, classify_pil_image
from .progress import ProgressUpdate


class EncryptedDocxError(Exception):
    """Raised when a .docx file is encrypted as an OLE2 EncryptedPackage."""


OLE2_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"

XML_PARSER = etree.XMLParser(
    resolve_entities=False,
    no_network=True,
    dtd_validation=False,
    huge_tree=False,
    remove_blank_text=False,
)

# Transitional and Strict OOXML namespace constants
W_TRANS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
W_STRICT = "http://purl.oclc.org/ooxml/wordprocessingml/main"
A_TRANS = "http://schemas.openxmlformats.org/drawingml/2006/main"
A_STRICT = "http://purl.oclc.org/ooxml/drawingml/main"
R_TRANS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
R_STRICT = "http://purl.oclc.org/ooxml/officeDocument/relationships"
C_TRANS = "http://schemas.openxmlformats.org/drawingml/2006/chart"
C_STRICT = "http://purl.oclc.org/ooxml/drawingml/chart"
WP_TRANS = "http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing"
WP_STRICT = "http://purl.oclc.org/ooxml/drawingml/wordprocessingDrawing"
PIC_TRANS = "http://schemas.openxmlformats.org/drawingml/2006/picture"
PIC_STRICT = "http://purl.oclc.org/ooxml/drawingml/picture"
WPS_NS = "http://schemas.microsoft.com/office/word/2010/wordprocessingShape"
WPG_NS = "http://schemas.microsoft.com/office/word/2010/wordprocessingGroup"
V_NS = "urn:schemas-microsoft-com:vml"
O_NS = "urn:schemas-microsoft-com:office:office"
MC_NS = "http://schemas.openxmlformats.org/markup-compatibility/2006"
ASVG_NS = "http://schemas.microsoft.com/office/drawing/2016/SVG/main"
DGM_NS = "http://schemas.openxmlformats.org/drawingml/2006/diagram"
DSP_NS = "http://schemas.microsoft.com/office/drawing/2008/diagram"
RELS_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
CT_NS = "http://schemas.openxmlformats.org/package/2006/content-types"

SEQ_DML_RPR = (
    "ln",
    "noFill",
    "solidFill",
    "gradFill",
    "blipFill",
    "pattFill",
    "grpFill",
    "effectLst",
    "effectDag",
    "highlight",
    "uLnTx",
    "uLn",
    "uFillTx",
    "uFill",
    "latin",
    "ea",
    "cs",
    "sym",
    "hlinkClick",
    "hlinkMouseOver",
    "rtl",
    "extLst",
)
OMML_PR_TAGS = frozenset({
    "ctrlPr", "fPr", "radPr", "dPr", "sSupPr", "sSubPr", "sSubSupPr", "sPrePr",
    "limLowPr", "limUppPr", "naryPr", "mPr", "eqArrPr", "funcPr", "barPr",
    "accPr", "boxPr", "borderBoxPr", "groupChrPr", "phantPr", "limPr", "numPr",
})

# ECMA-376 Schema Sequences for safe element insertion
SEQ_DOCUMENT = ("background", "body")
SEQ_DOC_DEFAULTS = ("rPrDefault", "pPrDefault")
SEQ_SETTINGS = (
    "writeProtection",
    "view",
    "zoom",
    "removePersonalInformation",
    "removeDateAndTime",
    "doNotDisplayPageBoundaries",
    "displayBackgroundShape",
    "printPostScriptOverText",
    "printFractionalCharacterWidth",
    "printFormsData",
    "embedTrueTypeFonts",
    "embedSystemFonts",
    "saveSubsetFonts",
    "saveFormsData",
    "mirrorMargins",
    "alignBordersAndEdges",
    "bordersDoNotSurroundHeader",
    "bordersDoNotSurroundFooter",
    "gutterAtTop",
    "hideSpellingErrors",
    "hideGrammaticalErrors",
    "activeWritingStyle",
    "proofState",
    "formsDesign",
    "attachedTemplate",
    "linkStyles",
    "stylePaneFormatFilter",
    "stylePaneSortMethod",
    "documentType",
    "mailMerge",
    "revisionView",
    "trackRevisions",
    "doNotTrackMoves",
    "doNotTrackFormatting",
    "documentProtection",
    "autoFormatOverride",
    "styleLockTheme",
    "styleLockQFSet",
    "defaultTabStop",
    "autoHyphenation",
    "consecutiveHyphenLimit",
    "hyphenationZone",
    "doNotHyphenateCaps",
    "showEnvelope",
    "summaryLength",
    "clickAndTypeStyle",
    "defaultTableStyle",
    "evenAndOddHeaders",
    "bookFoldRevPrinting",
    "bookFoldPrinting",
    "bookFoldPrintingSheets",
    "drawingGridHorizontalSpacing",
    "drawingGridVerticalSpacing",
    "displayHorizontalDrawingGridEvery",
    "displayVerticalDrawingGridEvery",
    "doNotUseMarginsForDrawingGridOrigin",
    "drawingGridHorizontalOrigin",
    "drawingGridVerticalOrigin",
    "doNotShadeFormData",
    "punctuationKerning",
    "characterSpacingControl",
    "printTwoOnOne",
    "strictFirstAndLastChars",
    "noLineBreaksAfter",
    "noLineBreaksBefore",
    "savePreviewPicture",
    "doNotValidateAgainstSchema",
    "saveInvalidXml",
    "ignoreMixedContent",
    "alwaysShowPlaceholderText",
    "doNotDemarcateInvalidXml",
    "saveXmlDataOnly",
    "useXSLTWhenSaving",
    "saveThroughXslt",
    "showXMLTags",
    "alwaysMergeEmptyNamespace",
    "updateFields",
    "hdrShapeDefaults",
    "footnotePr",
    "endnotePr",
    "compat",
    "docVars",
    "rsids",
    "mathPr",
    "uiCompat97To2003",
    "attachedSchema",
    "themeFontLang",
    "clrSchemeMapping",
    "doNotIncludeSubdocsInStats",
    "doNotAutoCompressPictures",
    "forceUpgrade",
    "captions",
    "readModeInkLockDown",
    "smartTagType",
    "shapeDefaults",
    "doNotEmbedSmartTags",
    "decimalSymbol",
    "listSeparator",
)
SEQ_RPR = (
    "rStyle",
    "rFonts",
    "b",
    "bCs",
    "i",
    "iCs",
    "caps",
    "smallCaps",
    "strike",
    "dstrike",
    "outline",
    "shadow",
    "emboss",
    "imprint",
    "noProof",
    "snapToGrid",
    "vanish",
    "webHidden",
    "color",
    "spacing",
    "w",
    "kern",
    "position",
    "sz",
    "szCs",
    "highlight",
    "u",
    "effect",
    "bdr",
    "shd",
    "fitText",
    "vertAlign",
    "rtl",
    "cs",
    "em",
    "lang",
    "eastAsianLayout",
    "specVanish",
    "oMath",
    "rPrChange",
)
SEQ_PPR = (
    "pStyle",
    "keepNext",
    "keepLines",
    "pageBreakBefore",
    "framePr",
    "widowControl",
    "numPr",
    "suppressLineNumbers",
    "pBdr",
    "shd",
    "tabs",
    "suppressAutoHyphens",
    "kinsoku",
    "wordWrap",
    "overflowPunct",
    "topLinePunct",
    "autoSpaceDE",
    "autoSpaceDN",
    "bidi",
    "adjustRightInd",
    "snapToGrid",
    "spacing",
    "ind",
    "contextualSpacing",
    "mirrorIndents",
    "suppressOverlap",
    "jc",
    "textDirection",
    "textAlignment",
    "textboxTightWrap",
    "outlineLvl",
    "divId",
    "cnfStyle",
    "rPr",
    "sectPr",
    "pPrChange",
)
SEQ_TCPR = (
    "cnfStyle",
    "tcW",
    "gridSpan",
    "hMerge",
    "vMerge",
    "tcBorders",
    "shd",
    "noWrap",
    "tcMar",
    "textDirection",
    "tcFitText",
    "vAlign",
    "hideMark",
    "headers",
    "cellIns",
    "cellDel",
    "cellMerge",
    "tcPrChange",
)
SEQ_TBLPR = (
    "tblStyle",
    "tblpPr",
    "tblOverlap",
    "bidiVisual",
    "tblStyleRowBandSize",
    "tblStyleColBandSize",
    "tblW",
    "jc",
    "tblCellSpacing",
    "tblInd",
    "tblBorders",
    "shd",
    "tblLayout",
    "tblCellMar",
    "tblLook",
    "tblCaption",
    "tblDescription",
    "tblPrChange",
)
SEQ_CHART_SPACE = (
    "date1904",
    "lang",
    "roundedCorners",
    "style",
    "clrMapOvr",
    "pivotSource",
    "protection",
    "chart",
    "spPr",
    "txPr",
    "externalData",
    "printSettings",
    "userShapes",
    "extLst",
)
SEQ_PLOT_AREA = (
    "layout",
    "areaChart",
    "area3DChart",
    "lineChart",
    "line3DChart",
    "stockChart",
    "radarChart",
    "scatterChart",
    "pieChart",
    "pie3DChart",
    "doughnutChart",
    "barChart",
    "bar3DChart",
    "ofPieChart",
    "surfaceChart",
    "surface3DChart",
    "bubbleChart",
    "valAx",
    "catAx",
    "dateAx",
    "serAx",
    "dTable",
    "spPr",
    "extLst",
)

HIGHLIGHT_MAP: Dict[str, Optional[str]] = {
    "black": "000000",
    "blue": "0000FF",
    "cyan": "00FFFF",
    "darkBlue": "000080",
    "darkCyan": "008080",
    "darkGray": "808080",
    "darkGreen": "008000",
    "darkMagenta": "800080",
    "darkRed": "800000",
    "darkYellow": "808000",
    "green": "00FF00",
    "lightGray": "C0C0C0",
    "magenta": "FF00FF",
    "red": "FF0000",
    "white": "FFFFFF",
    "yellow": "FFFF00",
    "none": None,
}

SYS_COLOR_FALLBACKS: Dict[str, str] = {
    "windowText": "000000",
    "window": "FFFFFF",
    "windowFrame": "000000",
    "btnText": "000000",
    "btnFace": "F0F0F0",
    "btnHighlight": "FFFFFF",
    "btnShadow": "A0A0A0",
    "highlight": "0078D7",
    "highlightText": "FFFFFF",
    "grayText": "808080",
    "captionText": "000000",
    "activeCaption": "99B4D1",
    "inactiveCaption": "BFCDDB",
    "infoText": "000000",
    "infoBk": "FFFFE1",
    "hotLight": "0066CC",
    "menu": "F0F0F0",
    "menuText": "000000",
    "background": "000000",
}

PRESET_COLORS: Dict[str, str] = {
    "aliceBlue": "F0F8FF",
    "antiqueWhite": "FAEBD7",
    "aqua": "00FFFF",
    "aquamarine": "7FFFD4",
    "azure": "F0FFFF",
    "beige": "F5F5DC",
    "bisque": "FFE4C4",
    "black": "000000",
    "blanchedAlmond": "FFEBCD",
    "blue": "0000FF",
    "blueViolet": "8A2BE2",
    "brown": "A52A2A",
    "burlyWood": "DEB887",
    "cadetBlue": "5F9EA0",
    "chartreuse": "7FFF00",
    "chocolate": "D2691E",
    "coral": "FF7F50",
    "cornflowerBlue": "6495ED",
    "cornsilk": "FFF8DC",
    "crimson": "DC143C",
    "cyan": "00FFFF",
    "dkBlue": "00008B",
    "darkBlue": "00008B",
    "dkCyan": "008B8B",
    "darkCyan": "008B8B",
    "dkGoldenrod": "B8860B",
    "dkGray": "A9A9A9",
    "darkGray": "A9A9A9",
    "dkGreen": "006400",
    "darkGreen": "006400",
    "dkKhaki": "BDB76B",
    "dkMagenta": "8B008B",
    "darkMagenta": "8B008B",
    "dkOliveGreen": "556B2F",
    "dkOrange": "FF8C00",
    "dkOrchid": "9932CC",
    "dkRed": "8B0000",
    "darkRed": "8B0000",
    "dkSalmon": "E9967A",
    "dkSeaGreen": "8FBC8F",
    "dkSlateBlue": "483D8B",
    "dkSlateGray": "2F4F4F",
    "dkTurquoise": "00CED1",
    "dkViolet": "9400D3",
    "deepPink": "FF1493",
    "deepSkyBlue": "00BFFF",
    "dimGray": "696969",
    "dodgerBlue": "1E90FF",
    "firebrick": "B22222",
    "floralWhite": "FFFAF0",
    "forestGreen": "228B22",
    "fuchsia": "FF00FF",
    "gainsboro": "DCDCDC",
    "ghostWhite": "F8F8FF",
    "gold": "FFD700",
    "goldenrod": "DAA520",
    "gray": "808080",
    "green": "008000",
    "greenYellow": "ADFF2F",
    "honeydew": "F0FFF0",
    "hotPink": "FF69B4",
    "indianRed": "CD5C5C",
    "indigo": "4B0082",
    "ivory": "FFFFF0",
    "khaki": "F0E68C",
    "lavender": "E6E6FA",
    "lavenderBlush": "FFF0F5",
    "lawnGreen": "7CFC00",
    "lemonChiffon": "FFFACD",
    "ltBlue": "ADD8E6",
    "lightBlue": "ADD8E6",
    "ltCoral": "F08080",
    "ltCyan": "E0FFFF",
    "ltGoldenrodYellow": "FAFAD2",
    "ltGray": "D3D3D3",
    "lightGray": "D3D3D3",
    "ltGreen": "90EE90",
    "lightGreen": "90EE90",
    "ltPink": "FFB6C1",
    "ltSalmon": "FFA07A",
    "ltSeaGreen": "20B2AA",
    "ltSkyBlue": "87CEFA",
    "ltSlateGray": "778899",
    "ltSteelBlue": "B0C4DE",
    "ltYellow": "FFFFE0",
    "lime": "00FF00",
    "limeGreen": "32CD32",
    "linen": "FAF0E6",
    "magenta": "FF00FF",
    "maroon": "800000",
    "medAquamarine": "66CDAA",
    "medBlue": "0000CD",
    "medOrchid": "BA55D3",
    "medPurple": "9370DB",
    "medSeaGreen": "3CB371",
    "medSlateBlue": "7B68EE",
    "medSpringGreen": "00FA9A",
    "medTurquoise": "48D1CC",
    "medVioletRed": "C71585",
    "midnightBlue": "191970",
    "mintCream": "F5FFFA",
    "mistyRose": "FFE4E1",
    "moccasin": "FFE4B5",
    "navajoWhite": "FFDEAD",
    "navy": "000080",
    "oldLace": "FDF5E6",
    "olive": "808000",
    "oliveDrab": "6B8E23",
    "orange": "FFA500",
    "orangeRed": "FF4500",
    "orchid": "DA70D6",
    "paleGoldenrod": "EEE8AA",
    "paleGreen": "98FB98",
    "paleTurquoise": "AFEEEE",
    "paleVioletRed": "DB7093",
    "papayaWhip": "FFEFD5",
    "peachPuff": "FFDAB9",
    "peru": "CD853F",
    "pink": "FFC0CB",
    "plum": "DDA0DD",
    "powderBlue": "B0E0E6",
    "purple": "800080",
    "red": "FF0000",
    "rosyBrown": "BC8F8F",
    "royalBlue": "4169E1",
    "saddleBrown": "8B4513",
    "salmon": "FA8072",
    "sandyBrown": "F4A460",
    "seaGreen": "2E8B57",
    "seaShell": "FFF5EE",
    "sienna": "A0522D",
    "silver": "C0C0C0",
    "skyBlue": "87CEEB",
    "slateBlue": "6A5ACD",
    "slateGray": "708090",
    "snow": "FFFAFA",
    "springGreen": "00FF7F",
    "steelBlue": "4682B4",
    "tan": "D2B48C",
    "teal": "008080",
    "thistle": "D8BFD8",
    "tomato": "FF6347",
    "turquoise": "40E0D0",
    "violet": "EE82EE",
    "wheat": "F5DEB3",
    "white": "FFFFFF",
    "whiteSmoke": "F5F5F5",
    "yellow": "FFFF00",
    "yellowGreen": "9ACD32",
}

DEFAULT_SCHEME: Dict[str, str] = {
    "dk1": "000000",
    "lt1": "FFFFFF",
    "dk2": "1F497D",
    "lt2": "EEECE1",
    "accent1": "4472C4",
    "accent2": "ED7D31",
    "accent3": "A5A5A5",
    "accent4": "FFC000",
    "accent5": "5B9BD5",
    "accent6": "70AD47",
    "hlink": "0563C1",
    "folHlink": "954F72",
}

DEFAULT_SCHEME_MAP: Dict[str, str] = {
    "bg1": "lt1",
    "background1": "lt1",
    "tx1": "dk1",
    "text1": "dk1",
    "bg2": "lt2",
    "background2": "lt2",
    "tx2": "dk2",
    "text2": "dk2",
    "dark1": "dk1",
    "light1": "lt1",
    "dark2": "dk2",
    "light2": "lt2",
    "hyperlink": "hlink",
    "followedHyperlink": "folHlink",
}

THEME_ATTRS = (
    "themeColor",
    "themeTint",
    "themeShade",
    "themeFill",
    "themeFillTint",
    "themeFillShade",
)


def _lname(tag: Any) -> str:
    if not isinstance(tag, str):
        return ""
    return tag.split("}", 1)[-1]


def _ns_of(elem: etree._Element) -> str:
    if "}" in elem.tag:
        return elem.tag[1:].split("}", 1)[0]
    return W_TRANS


def _to_ooxml_hex(rgb: RGB) -> str:
    r = max(0, min(255, int(round(rgb[0] * 255))))
    g = max(0, min(255, int(round(rgb[1] * 255))))
    b = max(0, min(255, int(round(rgb[2] * 255))))
    return f"{r:02X}{g:02X}{b:02X}"


def _to_vml_hex(rgb: RGB) -> str:
    return f"#{_to_ooxml_hex(rgb)}"


def _parse_hex6(val: Optional[str]) -> Optional[RGB]:
    if not val:
        return None
    s = val.strip().lstrip("#")
    if len(s) == 3 and all(c in "0123456789abcdefABCDEF" for c in s):
        s = "".join(c * 2 for c in s)
    if len(s) == 6 and all(c in "0123456789abcdefABCDEF" for c in s):
        return hex_to_rgb(s)
    return None


def _parse_vml_color(val: Optional[str]) -> Optional[RGB]:
    if not val:
        return None
    s = val.strip()
    # Strip trailing Word theme annotation e.g. "#4472c4 [3201]"
    s = re.sub(r"\s*\[[^\]]+\]$", "", s).strip()
    hx = _parse_hex6(s)
    if hx is not None:
        return hx
    m = re.match(r"rgb\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*\)", s, re.I)
    if m:
        return (int(m.group(1)) / 255.0, int(m.group(2)) / 255.0, int(m.group(3)) / 255.0)
    for k, v in PRESET_COLORS.items():
        if k.lower() == s.lower():
            return hex_to_rgb(v)
    return None


def _apply_wml_tint_shade(rgb: RGB, tint_hex: Optional[str], shade_hex: Optional[str]) -> RGB:
    """Apply OOXML WML themeTint / themeShade (00..FF) in sRGB HLS space."""
    if tint_hex:
        try:
            t = int(tint_hex, 16) / 255.0
            h, l, s = colorsys.rgb_to_hls(*rgb)
            l = max(0.0, min(1.0, l * t + (1.0 - t)))
            return colorsys.hls_to_rgb(h, l, s)
        except ValueError:
            pass
    elif shade_hex:
        try:
            t = int(shade_hex, 16) / 255.0
            h, l, s = colorsys.rgb_to_hls(*rgb)
            l = max(0.0, min(1.0, l * t))
            return colorsys.hls_to_rgb(h, l, s)
        except ValueError:
            pass
    return rgb


def _apply_dml_modifiers(rgb: RGB, clr_elem: etree._Element) -> RGB:
    """Apply DrawingML child transforms (lumMod, lumOff, tint, shade, satMod, satOff) sequentially."""
    import numpy as np

    cur = rgb
    for child in clr_elem:
        name = _lname(child.tag)
        raw_val = child.get("val")
        if raw_val is None:
            continue
        try:
            f = float(raw_val) / 100000.0
        except ValueError:
            continue
        if name == "lumMod":
            h, l, s = colorsys.rgb_to_hls(*cur)
            cur = colorsys.hls_to_rgb(h, max(0.0, min(1.0, l * f)), s)
        elif name == "lumOff":
            h, l, s = colorsys.rgb_to_hls(*cur)
            cur = colorsys.hls_to_rgb(h, max(0.0, min(1.0, l + f)), s)
        elif name == "satMod":
            h, l, s = colorsys.rgb_to_hls(*cur)
            cur = colorsys.hls_to_rgb(h, l, max(0.0, min(1.0, s * f)))
        elif name == "satOff":
            h, l, s = colorsys.rgb_to_hls(*cur)
            cur = colorsys.hls_to_rgb(h, l, max(0.0, min(1.0, s + f)))
        elif name == "tint":
            lin = srgb_to_linear(np.array(cur, dtype=np.float32))
            lin = lin * f + (1.0 - f)
            srgb = linear_to_srgb(lin)
            cur = (float(srgb[0]), float(srgb[1]), float(srgb[2]))
        elif name == "shade":
            lin = srgb_to_linear(np.array(cur, dtype=np.float32))
            lin = lin * f
            srgb = linear_to_srgb(lin)
            cur = (float(srgb[0]), float(srgb[1]), float(srgb[2]))
    return cur


def _insert_schema_ordered(parent: etree._Element, elem: etree._Element, seq: Sequence[str]) -> None:
    """Insert or replace singleton elem into parent respecting ECMA-376 xsd:sequence ordering."""
    target_local = _lname(elem.tag)
    # Remove any existing instance of the same local tag unless it IS elem
    for existing in list(parent):
        if existing is not elem and _lname(existing.tag) == target_local:
            parent.remove(existing)
    if elem.getparent() is parent:
        parent.remove(elem)

    if target_local not in seq:
        parent.append(elem)
        return
    target_idx = seq.index(target_local)
    pos_map = {name: i for i, name in enumerate(seq)}
    insert_at = len(parent)
    for idx, child in enumerate(parent):
        cpos = pos_map.get(_lname(child.tag))
        if cpos is not None and cpos > target_idx:
            insert_at = idx
            break
    parent.insert(insert_at, elem)


def _strip_wml_theme_attrs(elem: etree._Element, w_ns: str) -> None:
    for attr in THEME_ATTRS:
        elem.attrib.pop(f"{{{w_ns}}}{attr}", None)
        elem.attrib.pop(attr, None)


def _w_get(elem: etree._Element, attr: str, w_ns: str) -> Optional[str]:
    v = elem.get(f"{{{w_ns}}}{attr}")
    return v if v is not None else elem.get(attr)


def _w_set(elem: etree._Element, attr: str, val: str, w_ns: str) -> None:
    elem.set(f"{{{w_ns}}}{attr}", val)


def _child(parent: etree._Element, local: str) -> Optional[etree._Element]:
    for ch in parent:
        if _lname(ch.tag) == local:
            return ch
    return None


def _children(parent: etree._Element, local: str) -> List[etree._Element]:
    return [ch for ch in parent if _lname(ch.tag) == local]


def _check_encrypted_ole2(path: Path) -> None:
    with open(path, "rb") as f:
        head = f.read(65536)
    if head.startswith(OLE2_MAGIC):
        if b"E\x00n\x00c\x00r\x00y\x00p\x00t\x00e\x00d\x00P\x00a\x00c\x00k\x00a\x00g\x00e" in head or (
            b"E\x00n\x00c\x00r\x00y\x00p\x00t\x00i\x00o\x00n\x00I\x00n\x00f\x00o" in head
        ):
            raise EncryptedDocxError("Encrypted .docx files (OLE2 EncryptedPackage) are not supported without decrypting first in Word.")
        raise ValueError("Legacy binary .doc or non-OOXML OLE2 file is not a valid .docx archive.")


@dataclass
class Surface:
    mapped_rgb: RGB
    orig_Y: float


@dataclass
class ThemePalette:
    clr_scheme: Dict[str, RGB] = field(default_factory=dict)
    scheme_map: Dict[str, str] = field(default_factory=lambda: dict(DEFAULT_SCHEME_MAP))
    fill_styles: List[Optional[RGB]] = field(default_factory=list)
    ln_styles: List[Optional[RGB]] = field(default_factory=list)

    def resolve_slot(self, name: str) -> RGB:
        key = self.scheme_map.get(name, name)
        if key in self.clr_scheme:
            return self.clr_scheme[key]
        key2 = self.scheme_map.get(key, key)
        if key2 in self.clr_scheme:
            return self.clr_scheme[key2]
        if name in self.clr_scheme:
            return self.clr_scheme[name]
        hx = DEFAULT_SCHEME.get(key2) or DEFAULT_SCHEME.get(key) or DEFAULT_SCHEME.get(name) or "000000"
        return hex_to_rgb(hx)


@dataclass
class StyleInfo:
    p_surfaces: Dict[str, Surface] = field(default_factory=dict)
    r_colors: Dict[str, Tuple[RGB, bool]] = field(default_factory=dict)  # styleId -> (mapped_fg, is_highlight_or_dark)
    tbl_styles: Dict[str, Dict[str, Surface]] = field(default_factory=dict)  # tblStyleId -> {tblStylePr_type: Surface}
    default_ink: RGB = (0.9, 0.88, 0.83)


class DocxDarkModeConverter:
    """Converts OOXML .docx files into editable dark-mode .docx documents."""

    _WM_NAME_RE = re.compile(r"(PowerPlusWaterMarkObject|WordPictureWatermark|\bwatermarks?\b)", re.IGNORECASE)

    def __init__(self, theme_name: str = "warm-charcoal", watermarks: str = "dim") -> None:
        if watermarks not in ("dim", "keep-original", "remove"):
            raise ValueError(f"Unknown watermarks mode '{watermarks}'. Choose from: dim, keep-original, remove")
        self.theme: Theme = get_theme(theme_name)
        self.watermarks = watermarks

    @classmethod
    def _has_wm_token(cls, val: Optional[str]) -> bool:
        return bool(val and cls._WM_NAME_RE.search(val))

    @staticmethod
    def _parse_vml_opacity(raw: Optional[str]) -> Optional[float]:
        if not raw:
            return None
        s = raw.strip().lower()
        try:
            if s.endswith("f"):
                return max(0.0, min(1.0, float(s[:-1]) / 65536.0))
            if s.endswith("%"):
                return max(0.0, min(1.0, float(s[:-1]) / 100.0))
            return max(0.0, min(1.0, float(s)))
        except ValueError:
            return None

    @classmethod
    def _is_sdt_watermark(cls, sdt_el: etree._Element) -> bool:
        sdt_pr = _child(sdt_el, "sdtPr")
        if sdt_pr is None:
            return False
        dp_obj = _child(sdt_pr, "docPartObj")
        if dp_obj is None:
            return False
        gal = _child(dp_obj, "docPartGallery")
        if gal is None:
            return False
        val = next((v for k, v in gal.attrib.items() if _lname(k) == "val"), "")
        return "watermark" in val.lower()

    @classmethod
    def _is_vml_watermark(cls, vml_el: etree._Element, is_hf: bool) -> bool:
        for check_el in (vml_el, *vml_el.iter()):
            for attr in ("id", "alt", "title", f"{{{O_NS}}}title"):
                if cls._has_wm_token(check_el.get(attr)):
                    return True
        if not is_hf:
            return False

        style_str = vml_el.get("style", "") or ""
        is_abs = bool(re.search(r"position\s*:\s*absolute", style_str, re.I))
        fill_el = _child(vml_el, "fill")
        fill_opacity = cls._parse_vml_opacity(fill_el.get("opacity")) if fill_el is not None else None

        for desc in vml_el.iter():
            ln = _lname(desc.tag)
            if ln == "textpath":
                return True
            if ln == "imagedata":
                if is_abs and ("gain" in desc.attrib or "blacklevel" in desc.attrib):
                    return True
                if fill_opacity is not None and fill_opacity <= 0.65:
                    return True
                if is_abs and re.search(r"z-index\s*:\s*-", style_str, re.I):
                    return True
            if ln == "textbox":
                rot_m = re.search(r"rotation\s*:\s*([+-]?\d+(?:\.\d+)?)", style_str, re.I)
                if rot_m:
                    try:
                        ang = abs(float(rot_m.group(1))) % 90.0
                        if 5.0 <= ang <= 85.0:
                            return True
                    except ValueError:
                        pass
                if fill_opacity is not None and fill_opacity <= 0.65:
                    return True
        return False

    @classmethod
    def _is_dml_anchor_watermark(cls, anchor_el: etree._Element, is_hf: bool, *, is_inline: bool = False) -> bool:
        has_blip = False
        has_text = False
        has_lum = False
        has_low_alpha = False
        has_diag_rot = False
        has_explicit_nofill_empty_frame = False

        for desc in anchor_el.iter():
            ln = _lname(desc.tag)
            if ln in ("docPr", "cNvPr"):
                for attr in ("name", "descr", "title"):
                    if cls._has_wm_token(desc.get(attr)):
                        return True
            elif ln == "blip":
                has_blip = True
                if _child(desc, "lum") is not None:
                    has_lum = True
                for sub in desc:
                    if _lname(sub.tag) == "alphaModFix":
                        amt_s = sub.get("amt")
                        if amt_s is not None:
                            try:
                                if int(amt_s) <= 65000:
                                    has_low_alpha = True
                            except ValueError:
                                pass
            elif ln in ("alpha", "alphaMod"):
                val_s = desc.get("val")
                if val_s is not None:
                    try:
                        if int(val_s) <= 65000:
                            has_low_alpha = True
                    except ValueError:
                        pass
            elif ln == "xfrm":
                rot_s = desc.get("rot")
                if rot_s is not None:
                    try:
                        if abs(int(rot_s)) % 5_400_000 != 0:
                            has_diag_rot = True
                    except ValueError:
                        pass
            elif ln == "t" and (desc.text or "").strip():
                has_text = True

        if not is_hf or is_inline:
            return False

        # Protect empty border frames (e.g. full-page decorative border shapes with noFill, no text, no image)
        if not has_blip and not has_text:
            for desc in anchor_el.iter():
                if _lname(desc.tag) in ("wsp", "sp"):
                    sp_pr = _child(desc, "spPr")
                    if sp_pr is not None and _child(sp_pr, "noFill") is not None:
                        has_explicit_nofill_empty_frame = True
                        break
        if has_explicit_nofill_empty_frame:
            return False

        behind = (anchor_el.get("behindDoc") or "0").lower() in ("1", "true")
        extent = _child(anchor_el, "extent")
        cx: Optional[int] = None
        cy: Optional[int] = None
        if extent is not None:
            try:
                cx = int(extent.get("cx", "0"))
                cy = int(extent.get("cy", "0"))
            except ValueError:
                cx = cy = None

        pos_h = _child(anchor_el, "positionH")
        pos_v = _child(anchor_el, "positionV")
        align_h = (_child(pos_h, "align").text or "").strip().lower() if (pos_h is not None and _child(pos_h, "align") is not None) else ""
        align_v = (_child(pos_v, "align").text or "").strip().lower() if (pos_v is not None and _child(pos_v, "align") is not None) else ""
        rel_v = (pos_v.get("relativeFrom") or "").lower() if pos_v is not None else ""
        off_v: Optional[int] = None
        if pos_v is not None and _child(pos_v, "posOffset") is not None:
            try:
                off_v = int((_child(pos_v, "posOffset").text or "0").strip())
            except ValueError:
                off_v = None

        if behind:
            is_edge_banner = (
                cy is not None
                and cy < 1_400_000
                and (
                    align_v in ("top", "bottom")
                    or (off_v is not None and off_v < 1_100_000 and rel_v in ("page", "topmargin", "header"))
                )
                and not (has_lum or has_low_alpha or has_diag_rot)
            )
            if is_edge_banner:
                return False

            is_corner_logo = (
                cx is not None
                and cy is not None
                and max(cx, cy) < 1_800_000
                and align_h in ("left", "right")
                and align_v in ("top", "bottom")
                and not (has_lum or has_low_alpha or has_diag_rot)
            )
            if is_corner_logo:
                return False
            return True

        # Non-behindDoc header/footer watermark (e.g. Google Docs / LibreOffice centered rotated/washout overlay)
        large_or_unsized = (cx is None or cy is None) or (cx >= 1_800_000 and cy >= 1_200_000)
        centered = (align_h == "center") or (align_v == "center")
        return bool(large_or_unsized and centered and (has_lum or has_low_alpha or has_diag_rot))

    @classmethod
    def _is_background_image_watermark(cls, bg_el: etree._Element) -> bool:
        for desc in bg_el.iter():
            ln = _lname(desc.tag)
            if ln == "imagedata":
                return True
            if ln in ("background", "fill"):
                for attr in ("id", "title", f"{{{O_NS}}}title"):
                    if cls._has_wm_token(desc.get(attr)):
                        return True
                for k in (
                    f"{{{R_TRANS}}}id",
                    f"{{{R_STRICT}}}id",
                    f"{{{R_TRANS}}}embed",
                    f"{{{R_STRICT}}}embed",
                    f"{{{O_NS}}}relid",
                    "src",
                    "relid",
                ):
                    if desc.get(k):
                        return True
        return False

    @staticmethod
    def _collect_rids_in_subtree(root_or_el: etree._Element) -> set[str]:
        rids: set[str] = set()
        rid_attrs = (
            f"{{{R_TRANS}}}embed",
            f"{{{R_STRICT}}}embed",
            f"{{{R_TRANS}}}id",
            f"{{{R_STRICT}}}id",
            f"{{{R_TRANS}}}link",
            f"{{{R_STRICT}}}link",
            f"{{{O_NS}}}relid",
        )
        for desc in root_or_el.iter():
            for attr in rid_attrs:
                val = desc.get(attr)
                if val:
                    rids.add(val)
            ln = _lname(desc.tag)
            if ln in ("imagedata", "fill", "blip", "svgBlip"):
                for bare in ("relid", "id"):
                    val = desc.get(bare)
                    if val and val.startswith("rId"):
                        rids.add(val)
        return rids

    @staticmethod
    def _resolve_rels_target(rels_path: str, raw_target: str) -> str:
        tgt = unquote(raw_target).replace("\\", "/")
        if tgt.startswith("/"):
            return tgt.lstrip("/")
        if rels_path == "_rels/.rels":
            base_dir = ""
        else:
            base_dir = posixpath.dirname(posixpath.dirname(rels_path))
        return posixpath.normpath(posixpath.join(base_dir, tgt)) if base_dir else posixpath.normpath(tgt)

    @classmethod
    def _cleanup_empty_run_and_paragraph(
        cls,
        run_el: Optional[etree._Element],
        para_el: Optional[etree._Element],
        w_ns: str,
    ) -> None:
        if run_el is not None and _lname(run_el.tag) == "r":
            r_par = run_el.getparent()
            if r_par is not None and all(_lname(ch.tag) == "rPr" for ch in run_el):
                r_par.remove(run_el)

        if para_el is not None and _lname(para_el.tag) == "p":
            p_par = para_el.getparent()
            if p_par is None:
                return
            has_only_ppr = all(_lname(ch.tag) == "pPr" for ch in para_el)
            if not has_only_ppr:
                return
            ppr = _child(para_el, "pPr")
            if ppr is not None and _child(ppr, "sectPr") is not None:
                return
            par_ln = _lname(p_par.tag)
            if par_ln in ("hdr", "ftr", "tc", "txbxContent", "sdtContent", "body"):
                other_blocks = [
                    ch for ch in p_par if ch is not para_el and _lname(ch.tag) in ("p", "tbl", "sdt")
                ]
                if other_blocks:
                    p_par.remove(para_el)

    @staticmethod
    def _ensure_block_container_non_empty(container: etree._Element, w_ns: str) -> None:
        if _lname(container.tag) not in ("hdr", "ftr", "tc", "txbxContent", "body"):
            return
        if any(_lname(ch.tag) in ("p", "tbl", "sdt") for ch in container):
            return
        new_p = etree.Element(f"{{{w_ns}}}p")
        if _lname(container.tag) == "body":
            sect = _child(container, "sectPr")
            if sect is not None:
                container.insert(list(container).index(sect), new_p)
                return
        container.append(new_p)

    @classmethod
    def _strip_docx_watermarks(
        cls,
        entries: Dict[str, bytes],
        doc_root: etree._Element,
        w_ns: str,
    ) -> Tuple[int, int]:
        """Remove OOXML watermarks across WML parts, purge dead .rels and orphaned media; returns (removed_count, parts_updated)."""
        total_removed = 0
        parts_updated = 0
        removed_media_candidates: set[str] = set()

        target_parts: List[Tuple[str, etree._Element]] = [("word/document.xml", doc_root)]
        for part_name in sorted(entries.keys()):
            if not part_name.startswith("word/") or not part_name.endswith(".xml"):
                continue
            if any(
                part_name.startswith(p)
                for p in ("word/header", "word/footer", "word/footnotes", "word/endnotes", "word/comments")
            ):
                target_parts.append((part_name, etree.fromstring(entries[part_name], XML_PARSER)))

        def _is_drawing_wm(drawing_el: etree._Element, is_hf: bool) -> bool:
            for ch in drawing_el:
                ln = _lname(ch.tag)
                if ln == "anchor" and cls._is_dml_anchor_watermark(ch, is_hf, is_inline=False):
                    return True
                if ln == "inline" and cls._is_dml_anchor_watermark(ch, is_hf, is_inline=True):
                    return True
            return False

        def _pict_has_wm(pict_el: etree._Element, is_hf: bool) -> bool:
            for ch in pict_el:
                if _lname(ch.tag) in ("shape", "rect", "roundrect", "oval", "group") and cls._is_vml_watermark(ch, is_hf):
                    return True
            return False

        def _container_has_wm(node: etree._Element, is_hf: bool) -> bool:
            for desc in node.iter():
                ln = _lname(desc.tag)
                if ln == "sdt" and cls._is_sdt_watermark(desc):
                    return True
                if ln == "drawing" and _is_drawing_wm(desc, is_hf):
                    return True
                if ln == "pict" and _pict_has_wm(desc, is_hf):
                    return True
            return False

        for part_name, root in target_parts:
            is_hf = part_name.startswith(("word/header", "word/footer"))
            part_removed = 0
            removed_rids: set[str] = set()

            if part_name == "word/document.xml":
                bg_el = _child(root, "background")
                if bg_el is not None and cls._is_background_image_watermark(bg_el):
                    removed_rids.update(cls._collect_rids_in_subtree(bg_el))
                    for ch in list(bg_el):
                        bg_el.remove(ch)
                    part_removed += 1

            def _nearest_anc(el: etree._Element, local: str) -> Optional[etree._Element]:
                cur = el.getparent()
                while cur is not None:
                    if _lname(cur.tag) == local:
                        return cur
                    cur = cur.getparent()
                return None

            def _walk_strip(el: etree._Element) -> None:
                nonlocal part_removed
                for ch in list(el):
                    ln = _lname(ch.tag)
                    if ln == "sdt" and cls._is_sdt_watermark(ch):
                        removed_rids.update(cls._collect_rids_in_subtree(ch))
                        par = ch.getparent()
                        para_anc = _nearest_anc(ch, "p")
                        if par is not None:
                            par.remove(ch)
                            part_removed += 1
                            if para_anc is not None:
                                cls._cleanup_empty_run_and_paragraph(None, para_anc, w_ns)
                            elif par is not None:
                                cls._ensure_block_container_non_empty(par, w_ns)
                        continue
                    if ln == "AlternateContent":
                        if any(
                            _lname(br.tag) in ("Choice", "Fallback") and _container_has_wm(br, is_hf)
                            for br in ch
                        ):
                            removed_rids.update(cls._collect_rids_in_subtree(ch))
                            run_anc = _nearest_anc(ch, "r")
                            para_anc = _nearest_anc(ch, "p")
                            ch.getparent().remove(ch)
                            part_removed += 1
                            cls._cleanup_empty_run_and_paragraph(run_anc, para_anc, w_ns)
                            continue
                    if ln == "drawing" and _is_drawing_wm(ch, is_hf):
                        removed_rids.update(cls._collect_rids_in_subtree(ch))
                        run_anc = _nearest_anc(ch, "r")
                        para_anc = _nearest_anc(ch, "p")
                        ch.getparent().remove(ch)
                        part_removed += 1
                        cls._cleanup_empty_run_and_paragraph(run_anc, para_anc, w_ns)
                        continue
                    if ln == "pict":
                        pict_removed = 0
                        for pch in list(ch):
                            pln = _lname(pch.tag)
                            if pln in ("shape", "rect", "roundrect", "oval", "group") and cls._is_vml_watermark(pch, is_hf):
                                removed_rids.update(cls._collect_rids_in_subtree(pch))
                                ch.remove(pch)
                                pict_removed += 1
                        if pict_removed > 0:
                            part_removed += pict_removed
                            # Prune unused shapetypes inside pict (and root) if no remaining VML shapes reference them
                            used_types = {
                                (el2.get("type") or "").lstrip("#")
                                for el2 in root.iter()
                                if _lname(el2.tag) in ("shape", "rect", "roundrect", "oval", "group") and el2.get("type")
                            }
                            for pch in list(ch):
                                if _lname(pch.tag) == "shapetype":
                                    stid = pch.get("id") or ""
                                    if not stid or stid not in used_types:
                                        ch.remove(pch)
                            has_drawable = any(
                                _lname(pch.tag) in ("shape", "rect", "roundrect", "oval", "line", "polyline", "group", "arc", "curve")
                                for pch in ch
                            )
                            if not has_drawable:
                                run_anc = _nearest_anc(ch, "r")
                                para_anc = _nearest_anc(ch, "p")
                                ch.getparent().remove(ch)
                                cls._cleanup_empty_run_and_paragraph(run_anc, para_anc, w_ns)
                            continue
                    _walk_strip(ch)

            _walk_strip(root)

            if part_removed > 0:
                total_removed += part_removed
                parts_updated += 1
                entries[part_name] = etree.tostring(root, xml_declaration=True, encoding="UTF-8", standalone=True)
                still_used_rids = cls._collect_rids_in_subtree(root)
                dead_rids = removed_rids - still_used_rids
                rels_path = str(Path(part_name).parent / "_rels" / f"{Path(part_name).name}.rels").replace("\\", "/")
                if dead_rids and rels_path in entries:
                    rels_root = etree.fromstring(entries[rels_path], XML_PARSER)
                    rels_changed = False
                    for rel in list(rels_root):
                        rid = rel.get("Id", "")
                        if rid in dead_rids and (rel.get("TargetMode") or "").lower() != "external":
                            raw_tgt = rel.get("Target", "")
                            if raw_tgt:
                                removed_media_candidates.add(cls._resolve_rels_target(rels_path, raw_tgt))
                            rels_root.remove(rel)
                            rels_changed = True
                    if rels_changed:
                        entries[rels_path] = etree.tostring(rels_root, xml_declaration=True, encoding="UTF-8", standalone=True)

        # Delete watermark media files that have zero remaining references across all package .rels
        if removed_media_candidates:
            all_remaining_targets: set[str] = set()
            for entry_name, raw_bytes in entries.items():
                if not entry_name.endswith(".rels"):
                    continue
                try:
                    rr = etree.fromstring(raw_bytes, XML_PARSER)
                except Exception:
                    continue
                for rel in rr:
                    if (rel.get("TargetMode") or "").lower() == "external":
                        continue
                    raw_tgt = rel.get("Target", "")
                    if raw_tgt:
                        all_remaining_targets.add(cls._resolve_rels_target(entry_name, raw_tgt))

            deleted_paths: set[str] = set()
            for cand in removed_media_candidates:
                if cand not in all_remaining_targets and cand in entries:
                    del entries[cand]
                    deleted_paths.add(f"/{cand}")

            if deleted_paths and "[Content_Types].xml" in entries:
                ct_root = etree.fromstring(entries["[Content_Types].xml"], XML_PARSER)
                ct_changed = False
                for el in list(ct_root):
                    if _lname(el.tag) == "Override" and (el.get("PartName") or "") in deleted_paths:
                        ct_root.remove(el)
                        ct_changed = True
                if ct_changed:
                    entries["[Content_Types].xml"] = etree.tostring(ct_root, xml_declaration=True, encoding="UTF-8", standalone=True)

        return total_removed, parts_updated

    def convert(
        self,
        input_path: Path,
        output_path: Path,
        force: bool = False,
        progress_callback: Optional[Callable[[ProgressUpdate], None]] = None,
    ) -> Dict[str, Any]:
        """Convert input .docx to dark-mode .docx atomically; returns conversion stats."""
        _check_encrypted_ole2(input_path)
        tmp_path = output_path.with_suffix(".tmp.docx")
        stats = {
            "pages": 1,
            "vector_pages": 0,
            "raster_pages": 0,
            "skipped_dark": 0,
            "watermarks_dimmed": 0,
            "watermarks_removed": 0,
            "parts_updated": 0,
            "images_adapted": 0,
        }

        try:
            if progress_callback is not None:
                progress_callback(ProgressUpdate("Scanning DOCX", 0, None))

            with zipfile.ZipFile(input_path, "r") as zin:
                # Deduplicate zip entries (keep last if duplicate names exist)
                entries: Dict[str, bytes] = {}
                for info in zin.infolist():
                    norm_name = info.filename.replace("\\", "/").lstrip("/")
                    entries[norm_name] = zin.read(info.filename)

            if "word/document.xml" not in entries:
                raise ValueError("Invalid .docx archive: missing word/document.xml.")

            doc_root = etree.fromstring(entries["word/document.xml"], XML_PARSER)
            w_ns = _ns_of(doc_root)
            r_ns = R_STRICT if w_ns == W_STRICT else R_TRANS

            settings_root = (
                etree.fromstring(entries["word/settings.xml"], XML_PARSER)
                if "word/settings.xml" in entries
                else None
            )

            palette = self._load_theme_palette(entries, settings_root)
            already_dark = self._is_already_dark(doc_root, settings_root, palette, w_ns)

            if self.watermarks == "remove":
                rm_count, rm_parts = self._strip_docx_watermarks(entries, doc_root, w_ns)
                stats["watermarks_removed"] = rm_count
            else:
                rm_count, rm_parts = 0, 0

            # Already-dark guard
            if not force and already_dark:
                if self.watermarks == "remove" and rm_count > 0:
                    stats["parts_updated"] = rm_parts
                    if progress_callback is not None:
                        progress_callback(ProgressUpdate("Writing DOCX", 0, None))
                    with zipfile.ZipFile(tmp_path, "w", compression=zipfile.ZIP_DEFLATED) as zout:
                        for fname, raw_bytes in entries.items():
                            zout.writestr(fname, raw_bytes)
                    tmp_path.replace(output_path)
                    stats["skipped_dark"] = 1
                    return stats
                shutil.copyfile(input_path, tmp_path)
                tmp_path.replace(output_path)
                stats["skipped_dark"] = 1
                return stats

            # Parse and rewrite styles.xml first (to extract style & table-style surfaces)
            style_info = StyleInfo(default_ink=self.theme.primary_ink)
            if "word/styles.xml" in entries:
                styles_root = etree.fromstring(entries["word/styles.xml"], XML_PARSER)
                style_info = self._process_styles(styles_root, palette, w_ns)
                entries["word/styles.xml"] = self._serialize_xml(styles_root)
                stats["parts_updated"] += 1

            # Ensure settings.xml exists and enables displayBackgroundShape
            if settings_root is None:
                settings_root = etree.Element(f"{{{w_ns}}}settings", nsmap={"w": w_ns, "r": r_ns})
            self._enable_display_bg(settings_root, w_ns)
            entries["word/settings.xml"] = self._serialize_xml(settings_root)
            stats["parts_updated"] += 1
            self._register_settings_part(entries, w_ns, r_ns)

            # Set page background on word/document.xml
            self._set_document_background(doc_root, w_ns)

            # Collect media context across XML parts and adapt images
            media_contexts, wm_media_paths = self._collect_media_contexts(entries, palette, style_info, w_ns, r_ns)
            media_remap = self._adapt_media_entries(
                entries, media_contexts, wm_media_paths, stats, progress_callback=progress_callback
            )

            # Process document.xml + all processable WML/chart parts
            extra_parts: List[Tuple[str, str]] = []
            for part_name in sorted(entries.keys()):
                kind = self._classify_extra_part(part_name)
                if kind is not None:
                    extra_parts.append((part_name, kind))

            total_xml = 1 + len(extra_parts)
            if progress_callback is not None:
                progress_callback(ProgressUpdate("Converting XML", 0, total_xml))

            page_surf = Surface(mapped_rgb=self.theme.bg, orig_Y=1.0)
            self._process_wml_tree(doc_root, page_surf, palette, style_info, w_ns, is_wm_part=False)
            entries["word/document.xml"] = self._serialize_xml(doc_root)
            stats["parts_updated"] += 1
            if progress_callback is not None:
                progress_callback(ProgressUpdate("Converting XML", 1, total_xml))

            for idx, (part_name, kind) in enumerate(extra_parts):
                if kind == "chart":
                    c_root = etree.fromstring(entries[part_name], XML_PARSER)
                    self._process_chart_tree(c_root, palette)
                    entries[part_name] = self._serialize_xml(c_root)
                elif kind == "chart_ex":
                    cx_root = etree.fromstring(entries[part_name], XML_PARSER)
                    self._process_chart_ex_tree(cx_root, palette)
                    entries[part_name] = self._serialize_xml(cx_root)
                elif kind == "chart_style":
                    cs_root = etree.fromstring(entries[part_name], XML_PARSER)
                    self._process_chart_style_tree(cs_root, palette)
                    entries[part_name] = self._serialize_xml(cs_root)
                elif kind == "diagram":
                    d_root = etree.fromstring(entries[part_name], XML_PARSER)
                    self._process_diagram_tree(d_root, page_surf, palette, style_info, w_ns, is_wm_part=False)
                    entries[part_name] = self._serialize_xml(d_root)
                else:
                    p_root = etree.fromstring(entries[part_name], XML_PARSER)
                    is_hf = part_name.startswith(("word/header", "word/footer"))
                    self._process_wml_tree(p_root, page_surf, palette, style_info, w_ns, is_wm_part=is_hf)
                    entries[part_name] = self._serialize_xml(p_root)
                stats["parts_updated"] += 1
                if progress_callback is not None:
                    progress_callback(ProgressUpdate("Converting XML", 2 + idx, total_xml))

            # Update .rels targets if any media was cloned or converted to PNG
            if media_remap:
                self._apply_media_rels_updates(entries, media_remap)

            stats["vector_pages"] = 1
            if progress_callback is not None:
                progress_callback(ProgressUpdate("Writing DOCX", 0, None))
            with zipfile.ZipFile(tmp_path, "w", compression=zipfile.ZIP_DEFLATED) as zout:
                for fname, raw_bytes in entries.items():
                    zout.writestr(fname, raw_bytes)
            tmp_path.replace(output_path)
            return stats
        finally:
            if tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass

    @staticmethod
    def _classify_extra_part(part_name: str) -> Optional[str]:
        if not part_name.startswith("word/") or not part_name.endswith(".xml"):
            return None
        if part_name in ("word/document.xml", "word/styles.xml", "word/settings.xml") or part_name.startswith("word/theme/"):
            return None
        if re.match(r"word/charts/chart\d+\.xml$", part_name):
            return "chart"
        if re.match(r"word/charts/chartEx\d+\.xml$", part_name):
            return "chart_ex"
        if re.match(r"word/charts/(?:colors|style)\d+\.xml$", part_name):
            return "chart_style"
        if re.match(r"word/diagrams/(?:colors|data|drawing)\d*\.xml$", part_name):
            return "diagram"
        if any(
            part_name.startswith(p)
            for p in ("word/header", "word/footer", "word/footnotes", "word/endnotes", "word/comments", "word/numbering")
        ):
            return "wml"
        return None

    def _serialize_xml(self, root: etree._Element) -> bytes:
        return etree.tostring(root, xml_declaration=True, encoding="UTF-8", standalone=True)

    def _load_theme_palette(
        self, entries: Dict[str, bytes], settings_root: Optional[etree._Element]
    ) -> ThemePalette:
        palette = ThemePalette()
        if settings_root is not None:
            csm = _child(settings_root, "clrSchemeMapping")
            if csm is not None:
                for attr, val in csm.attrib.items():
                    k = _lname(attr)
                    palette.scheme_map[k] = val

        # Discover theme XML via word/_rels/document.xml.rels
        theme_path = "word/theme/theme1.xml"
        if "word/_rels/document.xml.rels" in entries:
            rels_root = etree.fromstring(entries["word/_rels/document.xml.rels"], XML_PARSER)
            for rel in rels_root:
                if rel.get("Type", "").endswith("/theme"):
                    tgt = rel.get("Target", "").lstrip("/")
                    cand = tgt if tgt.startswith("word/") else f"word/{tgt}"
                    if cand in entries:
                        theme_path = cand
                    break

        if theme_path not in entries:
            return palette

        t_root = etree.fromstring(entries[theme_path], XML_PARSER)
        for el in t_root.iter():
            if _lname(el.tag) == "clrScheme":
                for slot in el:
                    sname = _lname(slot.tag)
                    rgb = self._eval_dml_container_color(slot, palette)
                    if rgb is not None:
                        palette.clr_scheme[sname] = rgb
            elif _lname(el.tag) == "fillStyleLst":
                for ch in el:
                    rgb = self._eval_dml_fill_color(ch, palette)
                    palette.fill_styles.append(rgb)
            elif _lname(el.tag) == "lnStyleLst":
                for ch in el:
                    fill = _child(ch, "solidFill")
                    palette.ln_styles.append(self._eval_dml_container_color(fill, palette) if fill is not None else None)
        return palette

    def _eval_dml_color_node(self, node: etree._Element, palette: ThemePalette) -> Optional[RGB]:
        lname = _lname(node.tag)
        base: Optional[RGB] = None
        if lname == "srgbClr":
            base = _parse_hex6(node.get("val"))
        elif lname == "schemeClr":
            val = node.get("val", "")
            if val != "phClr":
                base = palette.resolve_slot(val)
        elif lname == "sysClr":
            base = _parse_hex6(node.get("lastClr"))
            if base is None:
                hx = SYS_COLOR_FALLBACKS.get(node.get("val", ""), "000000")
                base = hex_to_rgb(hx)
        elif lname == "prstClr":
            hx = PRESET_COLORS.get(node.get("val", ""), "000000")
            base = hex_to_rgb(hx)
        if base is None:
            return None
        return _apply_dml_modifiers(base, node)

    def _eval_dml_container_color(self, parent: Optional[etree._Element], palette: ThemePalette) -> Optional[RGB]:
        if parent is None:
            return None
        for ch in parent:
            if _lname(ch.tag) in ("srgbClr", "schemeClr", "sysClr", "prstClr"):
                return self._eval_dml_color_node(ch, palette)
        return None

    def _eval_dml_fill_color(self, fill_el: Optional[etree._Element], palette: ThemePalette) -> Optional[RGB]:
        if fill_el is None:
            return None
        lname = _lname(fill_el.tag)
        if lname == "solidFill":
            return self._eval_dml_container_color(fill_el, palette)
        if lname == "gradFill":
            gs_lst = _child(fill_el, "gsLst")
            if gs_lst is not None:
                cols = [self._eval_dml_container_color(gs, palette) for gs in gs_lst]
                valid = [c for c in cols if c is not None]
                if valid:
                    return (
                        sum(c[0] for c in valid) / len(valid),
                        sum(c[1] for c in valid) / len(valid),
                        sum(c[2] for c in valid) / len(valid),
                    )
        return None

    def _resolve_wml_color(
        self,
        elem: etree._Element,
        palette: ThemePalette,
        w_ns: str,
        val_attr: str = "val",
        theme_attr: str = "themeColor",
        tint_attr: str = "themeTint",
        shade_attr: str = "themeShade",
        auto_rgb: Optional[RGB] = (0.0, 0.0, 0.0),
    ) -> Optional[RGB]:
        tc = _w_get(elem, theme_attr, w_ns)
        if tc and tc != "none":
            base = palette.resolve_slot(tc)
            return _apply_wml_tint_shade(
                base, _w_get(elem, tint_attr, w_ns), _w_get(elem, shade_attr, w_ns)
            )
        raw = _w_get(elem, val_attr, w_ns)
        if raw is None or raw == "auto":
            return auto_rgb
        return _parse_hex6(raw)

    def _is_already_dark(
        self,
        doc_root: etree._Element,
        settings_root: Optional[etree._Element],
        palette: ThemePalette,
        w_ns: str,
    ) -> bool:
        bg_el = _child(doc_root, "background")
        if bg_el is None or settings_root is None:
            return False
        dbs = _child(settings_root, "displayBackgroundShape")
        if dbs is None:
            return False
        dbs_val = _w_get(dbs, "val", w_ns)
        if dbs_val in ("0", "false", "off"):
            return False
        bg_rgb = self._resolve_wml_color(bg_el, palette, w_ns, val_attr="color", auto_rgb=None)
        if bg_rgb is None or wcag_luminance(bg_rgb) >= 0.10:
            return False
        # Check child v:background / v:fill isn't bright
        for ch in bg_el.iter():
            if _lname(ch.tag) in ("background", "fill"):
                fc = _parse_vml_color(ch.get("color") or ch.get("fillcolor"))
                if fc is not None and wcag_luminance(fc) >= 0.35:
                    return False
        return True

    def _enable_display_bg(self, settings_root: etree._Element, w_ns: str) -> None:
        dbs = _child(settings_root, "displayBackgroundShape")
        if dbs is None:
            dbs = etree.Element(f"{{{w_ns}}}displayBackgroundShape")
        else:
            dbs.attrib.pop(f"{{{w_ns}}}val", None)
            dbs.attrib.pop("val", None)
        _insert_schema_ordered(settings_root, dbs, SEQ_SETTINGS)

    def _register_settings_part(self, entries: Dict[str, bytes], w_ns: str, r_ns: str) -> None:
        if "word/_rels/document.xml.rels" in entries:
            rels_root = etree.fromstring(entries["word/_rels/document.xml.rels"], XML_PARSER)
        else:
            rels_root = etree.Element(f"{{{RELS_NS}}}Relationships", nsmap={None: RELS_NS})
        rel_type = f"{r_ns}/settings"
        if not any(r.get("Type") == rel_type for r in rels_root):
            existing_ids = {r.get("Id", "") for r in rels_root}
            idx = 1
            while f"rId{idx}" in existing_ids:
                idx += 1
            rel = etree.SubElement(rels_root, f"{{{RELS_NS}}}Relationship")
            rel.set("Id", f"rId{idx}")
            rel.set("Type", rel_type)
            rel.set("Target", "settings.xml")
            entries["word/_rels/document.xml.rels"] = self._serialize_xml(rels_root)
        elif "word/_rels/document.xml.rels" not in entries:
            entries["word/_rels/document.xml.rels"] = self._serialize_xml(rels_root)
        if "[Content_Types].xml" in entries:
            ct_root = etree.fromstring(entries["[Content_Types].xml"], XML_PARSER)
            if not any(el.get("PartName") == "/word/settings.xml" for el in ct_root):
                ov = etree.SubElement(ct_root, f"{{{CT_NS}}}Override")
                ov.set("PartName", "/word/settings.xml")
                ov.set("ContentType", "application/vnd.openxmlformats-officedocument.wordprocessingml.settings+xml")
                entries["[Content_Types].xml"] = self._serialize_xml(ct_root)

    def _set_document_background(self, doc_root: etree._Element, w_ns: str) -> None:
        bg_el = _child(doc_root, "background")
        if bg_el is None:
            bg_el = etree.Element(f"{{{w_ns}}}background")
        _strip_wml_theme_attrs(bg_el, w_ns)
        _w_set(bg_el, "color", _to_ooxml_hex(self.theme.bg), w_ns)
        # Clear any VML child fill inside w:background so solid dark theme background renders
        for ch in list(bg_el):
            bg_el.remove(ch)
        _insert_schema_ordered(doc_root, bg_el, SEQ_DOCUMENT)

    def _rewrite_shd(
        self, shd_el: etree._Element, enc_surf: Surface, palette: ThemePalette, w_ns: str
    ) -> Surface:
        """Resolve and rewrite a <w:shd> element in-place; returns effective new Surface."""
        shd_val = _w_get(shd_el, "val", w_ns) or "clear"
        fill_raw = _w_get(shd_el, "fill", w_ns)
        color_raw = _w_get(shd_el, "color", w_ns)
        has_theme_fill = _w_get(shd_el, "themeFill", w_ns) is not None
        has_theme_color = _w_get(shd_el, "themeColor", w_ns) is not None

        orig_fill = self._resolve_wml_color(
            shd_el, palette, w_ns, val_attr="fill", theme_attr="themeFill",
            tint_attr="themeFillTint", shade_attr="themeFillShade", auto_rgb=None
        )
        orig_fg = self._resolve_wml_color(
            shd_el, palette, w_ns, val_attr="color", theme_attr="themeColor",
            tint_attr="themeTint", shade_attr="themeShade", auto_rgb=(0.0, 0.0, 0.0)
        )
        _strip_wml_theme_attrs(shd_el, w_ns)

        if shd_val == "solid":
            eff_in = orig_fg if orig_fg is not None else (0.0, 0.0, 0.0)
            orig_y = wcag_luminance(eff_in)
            mapped = map_color(eff_in, "surface", self.theme, enc_surf.mapped_rgb, enc_surf.orig_Y)
            _w_set(shd_el, "val", "clear", w_ns)
            _w_set(shd_el, "color", "auto", w_ns)
            _w_set(shd_el, "fill", _to_ooxml_hex(mapped), w_ns)
            return Surface(mapped_rgb=mapped, orig_Y=orig_y)

        pct_match = re.match(r"pct(\d+)", shd_val)
        if pct_match:
            p = max(0.0, min(1.0, int(pct_match.group(1)) / 100.0))
            base_bg = orig_fill if orig_fill is not None else (1.0, 1.0, 1.0)
            fg = orig_fg if orig_fg is not None else (0.0, 0.0, 0.0)
            eff = tuple((1.0 - p) * base_bg[i] + p * fg[i] for i in range(3))  # type: ignore
            orig_y = wcag_luminance(eff)
            mapped = map_color(eff, "surface", self.theme, enc_surf.mapped_rgb, enc_surf.orig_Y)
            _w_set(shd_el, "val", "clear", w_ns)
            _w_set(shd_el, "color", "auto", w_ns)
            _w_set(shd_el, "fill", _to_ooxml_hex(mapped), w_ns)
            return Surface(mapped_rgb=mapped, orig_Y=orig_y)

        if shd_val in ("clear", "nil") or (fill_raw is not None and not has_theme_color and orig_fg == (0.0, 0.0, 0.0)):
            if orig_fill is None:
                # Transparent / auto shading
                if fill_raw == "FFFFFF":
                    _w_set(shd_el, "fill", "auto", w_ns)
                return enc_surf
            orig_y = wcag_luminance(orig_fill)
            if orig_y >= 0.96 and not has_theme_fill:
                if enc_surf.orig_Y >= 0.85:
                    # White strip/copy-paste box on light page -> make transparent auto
                    _w_set(shd_el, "fill", "auto", w_ns)
                    return enc_surf
                # Explicit white box inside dark/shaded container
                _w_set(shd_el, "fill", _to_ooxml_hex(self.theme.bg), w_ns)
                return Surface(mapped_rgb=self.theme.bg, orig_Y=1.0)
            mapped = map_color(orig_fill, "surface", self.theme, enc_surf.mapped_rgb, enc_surf.orig_Y)
            _w_set(shd_el, "fill", _to_ooxml_hex(mapped), w_ns)
            return Surface(mapped_rgb=mapped, orig_Y=orig_y)

        # Geometric hatch/stripe pattern
        new_fill_rgb = enc_surf.mapped_rgb
        orig_y = enc_surf.orig_Y
        if orig_fill is not None:
            orig_y = wcag_luminance(orig_fill)
            new_fill_rgb = map_color(orig_fill, "surface", self.theme, enc_surf.mapped_rgb, enc_surf.orig_Y)
            _w_set(shd_el, "fill", _to_ooxml_hex(new_fill_rgb), w_ns)
        if orig_fg is not None and (color_raw not in (None, "auto") or has_theme_color):
            fg_mapped = map_color(orig_fg, "border", self.theme, new_fill_rgb, orig_y)
            _w_set(shd_el, "color", _to_ooxml_hex(fg_mapped), w_ns)
        return Surface(mapped_rgb=new_fill_rgb, orig_Y=orig_y)

    def _rewrite_borders(self, borders_el: etree._Element, palette: ThemePalette, w_ns: str) -> None:
        for ch in borders_el:
            if _lname(ch.tag) not in (
                "top", "left", "start", "bottom", "right", "end",
                "insideH", "insideV", "between", "bar", "tl2br", "tr2bl",
            ):
                continue
            bval = _w_get(ch, "val", w_ns)
            if bval in ("none", "nil"):
                continue
            orig = self._resolve_wml_color(ch, palette, w_ns, val_attr="color", auto_rgb=(0.0, 0.0, 0.0))
            _strip_wml_theme_attrs(ch, w_ns)
            if orig is not None:
                mapped = map_color(orig, "border", self.theme)
                _w_set(ch, "color", _to_ooxml_hex(mapped), w_ns)

    def _rewrite_rpr_colors(
        self,
        rpr: etree._Element,
        enc_surf: Surface,
        palette: ThemePalette,
        w_ns: str,
        inherited_fg: Optional[RGB] = None,
        force_min_cr: float = 5.5,
        explicit_inherited: bool = False,
    ) -> Tuple[Surface, Optional[RGB]]:
        """Process highlight/shd FIRST, then text color/underline inside <w:rPr> in valid schema order."""
        local_surf = enc_surf
        hl_el = _child(rpr, "highlight")
        shd_el = _child(rpr, "shd")
        had_highlight = False

        if hl_el is not None:
            hl_name = _w_get(hl_el, "val", w_ns) or "none"
            rpr.remove(hl_el)
            if hl_name == "none":
                if shd_el is None:
                    shd_el = etree.Element(f"{{{w_ns}}}shd")
                    _w_set(shd_el, "val", "clear", w_ns)
                    _w_set(shd_el, "color", "auto", w_ns)
                    _w_set(shd_el, "fill", _to_ooxml_hex(enc_surf.mapped_rgb), w_ns)
                    _insert_schema_ordered(rpr, shd_el, SEQ_RPR)
            else:
                had_highlight = True
                hx = HIGHLIGHT_MAP.get(hl_name, "FFFF00") or "FFFF00"
                orig_hl = hex_to_rgb(hx)
                orig_y = wcag_luminance(orig_hl)
                mapped_hl = map_color(orig_hl, "surface", self.theme, enc_surf.mapped_rgb, enc_surf.orig_Y)
                if shd_el is None:
                    shd_el = etree.Element(f"{{{w_ns}}}shd")
                _strip_wml_theme_attrs(shd_el, w_ns)
                _w_set(shd_el, "val", "clear", w_ns)
                _w_set(shd_el, "color", "auto", w_ns)
                _w_set(shd_el, "fill", _to_ooxml_hex(mapped_hl), w_ns)
                _insert_schema_ordered(rpr, shd_el, SEQ_RPR)
                local_surf = Surface(mapped_rgb=mapped_hl, orig_Y=orig_y)
        elif shd_el is not None:
            local_surf = self._rewrite_shd(shd_el, enc_surf, palette, w_ns)

        # Underline & border inside run
        u_el = _child(rpr, "u")
        if u_el is not None and (_w_get(u_el, "color", w_ns) or _w_get(u_el, "themeColor", w_ns)):
            u_orig = self._resolve_wml_color(u_el, palette, w_ns, val_attr="color", auto_rgb=None)
            _strip_wml_theme_attrs(u_el, w_ns)
            if u_orig is not None:
                u_mapped = map_color(u_orig, "text", self.theme, local_surf.mapped_rgb, local_surf.orig_Y)
                _w_set(u_el, "color", _to_ooxml_hex(u_mapped), w_ns)

        bdr_el = _child(rpr, "bdr")
        if bdr_el is not None:
            b_orig = self._resolve_wml_color(bdr_el, palette, w_ns, val_attr="color", auto_rgb=(0.0, 0.0, 0.0))
            _strip_wml_theme_attrs(bdr_el, w_ns)
            if b_orig is not None:
                _w_set(bdr_el, "color", _to_ooxml_hex(map_color(b_orig, "border", self.theme)), w_ns)

        # Resolve text color
        clr_el = _child(rpr, "color")
        req_cr = 7.0 if (had_highlight or not explicit_inherited) else force_min_cr
        new_fg: Optional[RGB] = None
        if clr_el is not None:
            orig_fg = self._resolve_wml_color(clr_el, palette, w_ns, val_attr="val", auto_rgb=(0.0, 0.0, 0.0))
            _strip_wml_theme_attrs(clr_el, w_ns)
            if orig_fg is not None:
                mapped_fg = map_color(orig_fg, "text", self.theme, local_surf.mapped_rgb, local_surf.orig_Y)
                if had_highlight:
                    mapped_fg = ensure_contrast(mapped_fg, local_surf.mapped_rgb, 7.0, self.theme.primary_ink)
                _w_set(clr_el, "val", _to_ooxml_hex(mapped_fg), w_ns)
                new_fg = mapped_fg
        elif had_highlight or local_surf.orig_Y < 0.35:
            eff_in = inherited_fg if inherited_fg is not None else self.theme.primary_ink
            if wcag_contrast(eff_in, local_surf.mapped_rgb) < req_cr:
                eff_in = ensure_contrast(eff_in, local_surf.mapped_rgb, req_cr, self.theme.primary_ink)
            if local_surf.orig_Y < 0.35 or wcag_contrast(inherited_fg or self.theme.primary_ink, local_surf.mapped_rgb) < req_cr:
                new_clr = etree.Element(f"{{{w_ns}}}color")
                _w_set(new_clr, "val", _to_ooxml_hex(eff_in), w_ns)
                _insert_schema_ordered(rpr, new_clr, SEQ_RPR)
                new_fg = eff_in

        return local_surf, new_fg

    def _process_styles(self, styles_root: etree._Element, palette: ThemePalette, w_ns: str) -> StyleInfo:
        info = StyleInfo(default_ink=self.theme.primary_ink)
        page_surf = Surface(mapped_rgb=self.theme.bg, orig_Y=1.0)

        # Ensure docDefaults sets primary_ink so uncolored runs/styles inherit crisp dark-mode ink
        dd = _child(styles_root, "docDefaults")
        if dd is None:
            dd = etree.Element(f"{{{w_ns}}}docDefaults")
            styles_root.insert(0, dd)
        rpr_def = _child(dd, "rPrDefault")
        if rpr_def is None:
            rpr_def = etree.Element(f"{{{w_ns}}}rPrDefault")
            _insert_schema_ordered(dd, rpr_def, SEQ_DOC_DEFAULTS)
        rpr = _child(rpr_def, "rPr")
        if rpr is None:
            rpr = etree.Element(f"{{{w_ns}}}rPr")
            rpr_def.insert(0, rpr)
        clr = _child(rpr, "color")
        if clr is None:
            clr = etree.Element(f"{{{w_ns}}}color")
            _w_set(clr, "val", _to_ooxml_hex(self.theme.primary_ink), w_ns)
            _insert_schema_ordered(rpr, clr, SEQ_RPR)
        else:
            _, mapped = self._rewrite_rpr_colors(rpr, page_surf, palette, w_ns)
            if mapped is not None:
                info.default_ink = mapped

        # Topologically order styles by basedOn so children inherit parent shading/ink
        all_styles = _children(styles_root, "style")
        by_sid: Dict[str, etree._Element] = {}
        based_on_map: Dict[str, str] = {}
        for st in all_styles:
            sid = _w_get(st, "styleId", w_ns) or ""
            if sid:
                by_sid[sid] = st
                bo = _child(st, "basedOn")
                bval = _w_get(bo, "val", w_ns) if bo is not None else None
                if bval:
                    based_on_map[sid] = bval

        ordered_styles: List[etree._Element] = []
        visited: set = set()
        visiting: set = set()

        def _visit_style(st_el: etree._Element) -> None:
            sid_k = _w_get(st_el, "styleId", w_ns) or ""
            key = sid_k or str(id(st_el))
            if key in visited or key in visiting:
                return
            visiting.add(key)
            parent_id = based_on_map.get(sid_k)
            if parent_id and parent_id in by_sid:
                _visit_style(by_sid[parent_id])
            visiting.discard(key)
            visited.add(key)
            ordered_styles.append(st_el)

        for st in all_styles:
            _visit_style(st)

        for st in ordered_styles:
            sid = _w_get(st, "styleId", w_ns) or ""
            stype = _w_get(st, "type", w_ns) or ""
            parent_id = based_on_map.get(sid)
            ppr = _child(st, "pPr")
            tcpr = _child(st, "tcPr")
            tblpr = _child(st, "tblPr")
            st_rpr = _child(st, "rPr")

            inherited_surf = info.p_surfaces.get(parent_id, page_surf) if parent_id else page_surf
            if sid and stype == "paragraph" and inherited_surf is not page_surf:
                info.p_surfaces[sid] = inherited_surf
            local_surf = inherited_surf
            inherited_ink = info.r_colors[parent_id][0] if (parent_id and parent_id in info.r_colors) else info.default_ink
            if tblpr is not None:
                bdr = _child(tblpr, "tblBorders")
                if bdr is not None:
                    self._rewrite_borders(bdr, palette, w_ns)
                shd = _child(tblpr, "shd")
                if shd is not None:
                    local_surf = self._rewrite_shd(shd, local_surf, palette, w_ns)
                    if sid:
                        info.tbl_styles.setdefault(sid, {})["wholeTable"] = local_surf
            if tcpr is not None:
                bdr = _child(tcpr, "tcBorders")
                if bdr is not None:
                    self._rewrite_borders(bdr, palette, w_ns)
                shd = _child(tcpr, "shd")
                if shd is not None:
                    local_surf = self._rewrite_shd(shd, local_surf, palette, w_ns)
            if ppr is not None:
                bdr = _child(ppr, "pBdr")
                if bdr is not None:
                    self._rewrite_borders(bdr, palette, w_ns)
                shd = _child(ppr, "shd")
                if shd is not None:
                    local_surf = self._rewrite_shd(shd, local_surf, palette, w_ns)
                    if sid and stype == "paragraph":
                        info.p_surfaces[sid] = local_surf
                p_rpr = _child(ppr, "rPr")
                if p_rpr is not None:
                    self._rewrite_rpr_colors(p_rpr, local_surf, palette, w_ns, inherited_ink)

            if st_rpr is not None:
                r_surf, r_fg = self._rewrite_rpr_colors(st_rpr, local_surf, palette, w_ns, inherited_ink)
                if sid:
                    if r_fg is not None:
                        info.r_colors[sid] = (r_fg, r_surf.orig_Y < 0.35)
                    elif parent_id and parent_id in info.r_colors:
                        info.r_colors[sid] = info.r_colors[parent_id]
                    if stype == "character" and r_surf is not local_surf:
                        info.p_surfaces[sid] = r_surf
            elif sid and parent_id and parent_id in info.r_colors:
                info.r_colors[sid] = info.r_colors[parent_id]

            # Table style conditional overrides (<w:tblStylePr w:type="firstRow|band1Horz|...">)
            for tsp in _children(st, "tblStylePr"):
                cond = _w_get(tsp, "type", w_ns) or "wholeTable"
                tsp_surf = info.tbl_styles.get(sid, {}).get("wholeTable", local_surf)
                tsp_tblpr = _child(tsp, "tblPr")
                tsp_tcpr = _child(tsp, "tcPr")
                tsp_ppr = _child(tsp, "pPr")
                tsp_rpr = _child(tsp, "rPr")
                if tsp_tblpr is not None:
                    b = _child(tsp_tblpr, "tblBorders")
                    if b is not None:
                        self._rewrite_borders(b, palette, w_ns)
                    s = _child(tsp_tblpr, "shd")
                    if s is not None:
                        tsp_surf = self._rewrite_shd(s, tsp_surf, palette, w_ns)
                if tsp_tcpr is not None:
                    b = _child(tsp_tcpr, "tcBorders")
                    if b is not None:
                        self._rewrite_borders(b, palette, w_ns)
                    s = _child(tsp_tcpr, "shd")
                    if s is not None:
                        tsp_surf = self._rewrite_shd(s, tsp_surf, palette, w_ns)
                if tsp_ppr is not None:
                    s = _child(tsp_ppr, "shd")
                    if s is not None:
                        tsp_surf = self._rewrite_shd(s, tsp_surf, palette, w_ns)
                if sid:
                    info.tbl_styles.setdefault(sid, {})[cond] = tsp_surf
                if tsp_rpr is not None:
                    self._rewrite_rpr_colors(tsp_rpr, tsp_surf, palette, w_ns, info.default_ink)

        return info

    def _resolve_cell_style_surface(
        self,
        tc: etree._Element,
        tbl_conds: Dict[str, Surface],
        base_surf: Surface,
        row_idx: int,
        num_rows: int,
        col_idx: int,
        num_cols: int,
        tbl_look: Dict[str, bool],
        w_ns: str,
    ) -> Surface:
        if not tbl_conds:
            return base_surf
        surf = tbl_conds.get("wholeTable", base_surf)
        tcpr = _child(tc, "tcPr")
        cnf = _child(tcpr, "cnfStyle") if tcpr is not None else None
        active_flags: Dict[str, bool] = {}

        if cnf is not None:
            bits = _w_get(cnf, "val", w_ns) or ""
            bit_names = (
                "firstRow", "lastRow", "firstCol", "lastCol",
                "band1Vert", "band2Vert", "band1Horz", "band2Horz",
                "neCell", "nwCell", "seCell", "swCell",
            )
            for idx, bname in enumerate(bit_names):
                attr_v = _w_get(cnf, bname, w_ns)
                if attr_v in ("1", "true", "on"):
                    active_flags[bname] = True
                elif idx < len(bits) and bits[idx] == "1":
                    active_flags[bname] = True
        else:
            if tbl_look.get("firstRow", True) and row_idx == 0:
                active_flags["firstRow"] = True
            elif tbl_look.get("lastRow", False) and row_idx == num_rows - 1:
                active_flags["lastRow"] = True
            elif not tbl_look.get("noHBand", False):
                active_flags["band1Horz" if row_idx % 2 == 1 else "band2Horz"] = True
            if tbl_look.get("firstCol", False) and col_idx == 0:
                active_flags["firstCol"] = True
            elif tbl_look.get("lastCol", False) and col_idx == num_cols - 1:
                active_flags["lastCol"] = True

        # ECMA-376 precedence: bands -> firstRow/lastRow/firstCol/lastCol -> corners
        for key in ("band2Vert", "band1Vert", "band2Horz", "band1Horz", "lastCol", "firstCol", "lastRow", "firstRow", "seCell", "swCell", "neCell", "nwCell"):
            if active_flags.get(key) and key in tbl_conds:
                surf = tbl_conds[key]
        return surf

    @staticmethod
    def _has_dml_fill_child(container: etree._Element) -> bool:
        return any(
            _lname(c.tag) in ("noFill", "solidFill", "gradFill", "blipFill", "pattFill", "grpFill")
            for c in container
        )

    @staticmethod
    def _inject_sppr_solid_fill(sppr: etree._Element, a_ns: str, rgb: RGB) -> None:
        sf = etree.Element(f"{{{a_ns}}}solidFill")
        clr = etree.SubElement(sf, f"{{{a_ns}}}srgbClr")
        clr.set("val", _to_ooxml_hex(rgb))
        seq_sppr = ("xfrm", "custGeom", "prstGeom", "noFill", "solidFill", "gradFill", "blipFill", "pattFill", "grpFill", "ln", "effectLst", "effectDag", "scene3d", "sp3d", "extLst")
        _insert_schema_ordered(sppr, sf, seq_sppr)

    def _process_dml_fill(
        self, parent: etree._Element, enc_surf: Surface, palette: ThemePalette, role: str = "surface"
    ) -> Optional[Surface]:
        solid = _child(parent, "solidFill")
        if solid is not None:
            orig = self._eval_dml_container_color(solid, palette)
            if orig is not None:
                orig_y = wcag_luminance(orig)
                mapped = map_color(orig, role, self.theme, enc_surf.mapped_rgb, enc_surf.orig_Y)
                self._replace_dml_color(solid, mapped)
                return Surface(mapped_rgb=mapped, orig_Y=orig_y)
            return None

        grad = _child(parent, "gradFill")
        if grad is not None:
            gs_lst = _child(grad, "gsLst")
            if gs_lst is not None:
                mapped_stops: List[RGB] = []
                orig_ys: List[float] = []
                for gs in gs_lst:
                    orig = self._eval_dml_container_color(gs, palette)
                    if orig is not None:
                        orig_ys.append(wcag_luminance(orig))
                        mapped = map_color(orig, role, self.theme, enc_surf.mapped_rgb, enc_surf.orig_Y)
                        self._replace_dml_color(gs, mapped)
                        mapped_stops.append(mapped)
                if mapped_stops:
                    avg_m = (
                        sum(c[0] for c in mapped_stops) / len(mapped_stops),
                        sum(c[1] for c in mapped_stops) / len(mapped_stops),
                        sum(c[2] for c in mapped_stops) / len(mapped_stops),
                    )
                    avg_y = sum(orig_ys) / len(orig_ys)
                    return Surface(mapped_rgb=avg_m, orig_Y=avg_y)

        patt = _child(parent, "pattFill")
        if patt is not None:
            bg_clr = _child(patt, "bgClr")
            fg_clr = _child(patt, "fgClr")
            res_surf: Optional[Surface] = None
            if bg_clr is not None:
                orig_bg = self._eval_dml_container_color(bg_clr, palette)
                if orig_bg is not None:
                    bg_y = wcag_luminance(orig_bg)
                    mapped_bg = map_color(orig_bg, "surface", self.theme, enc_surf.mapped_rgb, enc_surf.orig_Y)
                    self._replace_dml_color(bg_clr, mapped_bg)
                    res_surf = Surface(mapped_rgb=mapped_bg, orig_Y=bg_y)
            if fg_clr is not None:
                orig_fg = self._eval_dml_container_color(fg_clr, palette)
                if orig_fg is not None:
                    tgt = res_surf or enc_surf
                    fg_role = "border" if role == "surface" else role
                    mapped_fg = map_color(orig_fg, fg_role, self.theme, tgt.mapped_rgb, tgt.orig_Y)
                    self._replace_dml_color(fg_clr, mapped_fg)
            return res_surf
        return None

    def _replace_dml_color(self, container: etree._Element, mapped_rgb: RGB) -> None:
        """Replace schemeClr/sysClr/prstClr/srgbClr with clean srgbClr preserving <a:alpha*>."""
        for ch in list(container):
            if _lname(ch.tag) in ("srgbClr", "schemeClr", "sysClr", "prstClr"):
                a_ns = _ns_of(ch)
                alphas = [c for c in ch if _lname(c.tag) in ("alpha", "alphaMod", "alphaOff")]
                new_el = etree.Element(f"{{{a_ns}}}srgbClr")
                new_el.set("val", _to_ooxml_hex(mapped_rgb))
                for al in alphas:
                    new_el.append(al)
                idx = list(container).index(ch)
                container.remove(ch)
                container.insert(idx, new_el)

    def _process_dml_shape(
        self,
        shape_el: etree._Element,
        enc_surf: Surface,
        palette: ThemePalette,
        style_info: StyleInfo,
        w_ns: str,
        is_wm_part: bool,
        fill_missing_text: bool = False,
    ) -> None:
        sp_pr = _child(shape_el, "spPr")
        sp_style = _child(shape_el, "style")
        shape_surf = enc_surf

        # Inherit style fillRef if spPr lacks explicit solidFill/gradFill/noFill
        if sp_pr is not None:
            if _child(sp_pr, "noFill") is None:
                res_s = self._process_dml_fill(sp_pr, enc_surf, palette, role="surface")
                if res_s is not None:
                    shape_surf = res_s
                elif sp_style is not None:
                    fref = _child(sp_style, "fillRef")
                    if fref is not None and fref.get("idx", "0") != "0":
                        orig = self._eval_dml_container_color(fref, palette)
                        if orig is not None:
                            mapped = map_color(orig, "surface", self.theme, enc_surf.mapped_rgb, enc_surf.orig_Y)
                            self._replace_dml_color(fref, mapped)
                            shape_surf = Surface(mapped_rgb=mapped, orig_Y=wcag_luminance(orig))

            ln = _child(sp_pr, "ln")
            if ln is not None and _child(ln, "noFill") is None:
                prst = _child(sp_pr, "prstGeom")
                geom = prst.get("prst", "rect") if prst is not None else "rect"
                w_emu = int(ln.get("w", "12700") or "12700")
                ln_role = "border" if (geom in ("rect", "roundRect", "line", "straightConnector1") and w_emu <= 38100) else "text"
                self._process_dml_fill(ln, enc_surf, palette, role=ln_role)
        if sp_style is not None:
            lref = _child(sp_style, "lnRef")
            if lref is not None and lref.get("idx", "0") != "0":
                orig = self._eval_dml_container_color(lref, palette)
                if orig is not None:
                    self._replace_dml_color(lref, map_color(orig, "border", self.theme))
            fontref = _child(sp_style, "fontRef")
            if fontref is not None:
                orig = self._eval_dml_container_color(fontref, palette)
                if orig is not None:
                    self._replace_dml_color(fontref, map_color(orig, "text", self.theme, shape_surf.mapped_rgb, shape_surf.orig_Y))

        # Strip washout lum effects on watermarks
        if is_wm_part and self.watermarks == "dim":
            blip_fill = _child(shape_el, "blipFill")
            if blip_fill is not None:
                blip = _child(blip_fill, "blip")
                if blip is not None:
                    for ch in list(blip):
                        if _lname(ch.tag) == "lum":
                            blip.remove(ch)

        # Process embedded textboxes (<wps:txbx><w:txbxContent>) and DML txBody
        txbx = _child(shape_el, "txbx")
        if txbx is not None:
            for ch in txbx:
                if _lname(ch.tag) == "txbxContent":
                    self._process_wml_tree(ch, shape_surf, palette, style_info, w_ns, is_wm_part)
        tx_body = _child(shape_el, "txBody")
        if tx_body is not None:
            self._process_dml_text_body(tx_body, shape_surf, palette, fill_missing=fill_missing_text)

    def _process_dml_text_body(
        self, tx_body: etree._Element, surf: Surface, palette: ThemePalette, fill_missing: bool = False
    ) -> None:
        a_ns = _ns_of(tx_body)
        if _lname(tx_body.tag) != "p" and len(tx_body) > 0:
            for ch in tx_body:
                c_ns = _ns_of(ch)
                if c_ns in (A_TRANS, A_STRICT):
                    a_ns = c_ns
                    break
        default_ink = ensure_contrast(self.theme.primary_ink, surf.mapped_rgb, 6.0, self.theme.primary_ink)
        for el in list(tx_body.iter()):
            ln = _lname(el.tag)
            if ln in ("rPr", "defRPr", "endParaRPr"):
                sf = _child(el, "solidFill")
                if sf is not None:
                    orig = self._eval_dml_container_color(sf, palette)
                    if orig is not None:
                        self._replace_dml_color(sf, map_color(orig, "text", self.theme, surf.mapped_rgb, surf.orig_Y))
                elif fill_missing and not self._has_dml_fill_child(el):
                    el_ns = _ns_of(el) if _ns_of(el) in (A_TRANS, A_STRICT) else a_ns
                    new_sf = etree.Element(f"{{{el_ns}}}solidFill")
                    clr = etree.SubElement(new_sf, f"{{{el_ns}}}srgbClr")
                    clr.set("val", _to_ooxml_hex(default_ink))
                    _insert_schema_ordered(el, new_sf, SEQ_DML_RPR)
            elif fill_missing and ln == "r" and _child(el, "rPr") is None:
                r_ns_cur = _ns_of(el) if _ns_of(el) in (A_TRANS, A_STRICT) else a_ns
                new_rpr = etree.Element(f"{{{r_ns_cur}}}rPr")
                new_sf = etree.SubElement(new_rpr, f"{{{r_ns_cur}}}solidFill")
                clr = etree.SubElement(new_sf, f"{{{r_ns_cur}}}srgbClr")
                clr.set("val", _to_ooxml_hex(default_ink))
                el.insert(0, new_rpr)

    def _process_vml_element(
        self,
        el: etree._Element,
        enc_surf: Surface,
        palette: ThemePalette,
        style_info: StyleInfo,
        w_ns: str,
        is_wm_part: bool,
    ) -> None:
        shape_surf = enc_surf
        is_vml_wm = self._is_vml_watermark(el, is_wm_part)

        if is_vml_wm and self.watermarks == "dim":
            # Text watermark (<v:textpath>) or picture watermark (<v:imagedata>)
            el.set("fillcolor", _to_vml_hex(self.theme.watermark_tint))
            el.set("strokecolor", "none")
            for ch in el:
                cl = _lname(ch.tag)
                if cl == "fill":
                    ch.set("color", _to_vml_hex(self.theme.watermark_tint))
                    ch.set("opacity", "0.14")
                elif cl == "imagedata":
                    ch.attrib.pop("gain", None)
                    ch.attrib.pop("blacklevel", None)
            return

        filled = (el.get("filled") or "t").lower() not in ("f", "false")
        if filled and _lname(el.tag) in ("shape", "rect", "roundrect", "oval"):
            fill_el = _child(el, "fill")
            fill_on = (fill_el.get("on") or "t").lower() not in ("f", "false") if fill_el is not None else True
            if fill_on:
                orig = _parse_vml_color((fill_el.get("color") if fill_el is not None else None) or el.get("fillcolor"))
                if orig is None:
                    orig = (1.0, 1.0, 1.0)
                orig_y = wcag_luminance(orig)
                mapped = map_color(orig, "surface", self.theme, enc_surf.mapped_rgb, enc_surf.orig_Y)
                el.set("fillcolor", _to_vml_hex(mapped))
                if fill_el is not None:
                    fill_el.set("color", _to_vml_hex(mapped))
                    if fill_el.get("color2"):
                        c2 = _parse_vml_color(fill_el.get("color2"))
                        if c2 is not None:
                            fill_el.set("color2", _to_vml_hex(map_color(c2, "surface", self.theme, enc_surf.mapped_rgb, enc_surf.orig_Y)))
                shape_surf = Surface(mapped_rgb=mapped, orig_Y=orig_y)

        stroked = (el.get("stroked") or "t").lower() not in ("f", "false")
        if stroked and _lname(el.tag) in ("shape", "rect", "roundrect", "oval", "line", "polyline"):
            sc = _parse_vml_color(el.get("strokecolor"))
            if sc is None and el.get("strokecolor") is None:
                sc = (0.0, 0.0, 0.0)
            if sc is not None:
                el.set("strokecolor", _to_vml_hex(map_color(sc, "border", self.theme)))

        tb = _child(el, "textbox")
        if tb is not None:
            for ch in tb:
                if _lname(ch.tag) == "txbxContent":
                    self._process_wml_tree(ch, shape_surf, palette, style_info, w_ns, is_wm_part)

    def _adapt_data_series_sppr(
        self, sp_pr: etree._Element, bg_surf: Surface, palette: ThemePalette
    ) -> None:
        """Adapt chart series/point fill & stroke preserving dark/saturated hues while maintaining >= 3.0:1 vs bg."""
        def _map_data_rgb(orig: RGB) -> RGB:
            if wcag_luminance(orig) >= 0.85:
                return map_color(orig, "surface", self.theme, bg_surf.mapped_rgb, bg_surf.orig_Y)
            return ensure_contrast(orig, bg_surf.mapped_rgb, 3.0, self.theme.primary_ink, max_L=0.84)

        if _child(sp_pr, "noFill") is None:
            solid = _child(sp_pr, "solidFill")
            if solid is not None:
                orig = self._eval_dml_container_color(solid, palette)
                if orig is not None:
                    self._replace_dml_color(solid, _map_data_rgb(orig))
            grad = _child(sp_pr, "gradFill")
            if grad is not None:
                gs_lst = _child(grad, "gsLst")
                if gs_lst is not None:
                    for gs in gs_lst:
                        orig = self._eval_dml_container_color(gs, palette)
                        if orig is not None:
                            self._replace_dml_color(gs, _map_data_rgb(orig))
            patt = _child(sp_pr, "pattFill")
            if patt is not None:
                for cn in ("bgClr", "fgClr"):
                    cel = _child(patt, cn)
                    if cel is not None:
                        orig = self._eval_dml_container_color(cel, palette)
                        if orig is not None:
                            self._replace_dml_color(cel, _map_data_rgb(orig))

        ln_el = _child(sp_pr, "ln")
        if ln_el is not None and _child(ln_el, "noFill") is None:
            self._process_dml_fill(ln_el, bg_surf, palette, role="text")

    def _process_chart_tree(self, chart_root: etree._Element, palette: ThemePalette) -> None:
        c_ns = _ns_of(chart_root)
        a_ns = A_STRICT if c_ns == C_STRICT else A_TRANS
        chart_surf = Surface(mapped_rgb=self.theme.bg, orig_Y=1.0)

        # Ensure chartSpace has dark background spPr
        cs_sppr = _child(chart_root, "spPr")
        if cs_sppr is None:
            cs_sppr = etree.Element(f"{{{c_ns}}}spPr")
            self._inject_sppr_solid_fill(cs_sppr, a_ns, self.theme.bg)
            _insert_schema_ordered(chart_root, cs_sppr, SEQ_CHART_SPACE)
        else:
            if not self._has_dml_fill_child(cs_sppr):
                self._inject_sppr_solid_fill(cs_sppr, a_ns, self.theme.bg)
            else:
                res = self._process_dml_fill(cs_sppr, chart_surf, palette, role="surface")
                if res is not None:
                    chart_surf = res
            ln_cs = _child(cs_sppr, "ln")
            if ln_cs is not None and _child(ln_cs, "noFill") is None:
                self._process_dml_fill(ln_cs, chart_surf, palette, role="border")

        # Ensure chartSpace txPr sets default readable chart ink
        txpr = _child(chart_root, "txPr")
        if txpr is None:
            txpr = etree.Element(f"{{{c_ns}}}txPr")
            etree.SubElement(txpr, f"{{{a_ns}}}bodyPr")
            etree.SubElement(txpr, f"{{{a_ns}}}lstStyle")
            ap = etree.SubElement(txpr, f"{{{a_ns}}}p")
            apPr = etree.SubElement(ap, f"{{{a_ns}}}pPr")
            def_rpr = etree.SubElement(apPr, f"{{{a_ns}}}defRPr")
            sf = etree.SubElement(def_rpr, f"{{{a_ns}}}solidFill")
            clr = etree.SubElement(sf, f"{{{a_ns}}}srgbClr")
            clr.set("val", _to_ooxml_hex(self.theme.primary_ink))
            _insert_schema_ordered(chart_root, txpr, SEQ_CHART_SPACE)

        # Resolve plotArea first so series/gridlines validate contrast against accurate plot_surf
        plot_surf = chart_surf
        chart_el = _child(chart_root, "chart")
        plot_el = _child(chart_el, "plotArea") if chart_el is not None else None
        if plot_el is not None:
            pa_sp = _child(plot_el, "spPr")
            if pa_sp is None:
                pa_sp = etree.Element(f"{{{c_ns}}}spPr")
                self._inject_sppr_solid_fill(pa_sp, a_ns, self.theme.surface_card)
                _insert_schema_ordered(plot_el, pa_sp, SEQ_PLOT_AREA)
                plot_surf = Surface(mapped_rgb=self.theme.surface_card, orig_Y=1.0)
            else:
                if not self._has_dml_fill_child(pa_sp):
                    self._inject_sppr_solid_fill(pa_sp, a_ns, self.theme.surface_card)
                    plot_surf = Surface(mapped_rgb=self.theme.surface_card, orig_Y=1.0)
                else:
                    pa_res = self._process_dml_fill(pa_sp, chart_surf, palette, role="surface")
                    if pa_res is not None:
                        plot_surf = pa_res
                ln_pa = _child(pa_sp, "ln")
                if ln_pa is not None and _child(ln_pa, "noFill") is None:
                    self._process_dml_fill(ln_pa, chart_surf, palette, role="border")

        # Walk chart elements
        plot_anc_set = set(plot_el.iter()) if plot_el is not None else set()
        for el in list(chart_root.iter()):
            ln = _lname(el.tag)
            local_surf = plot_surf if el in plot_anc_set else chart_surf
            if ln in ("majorGridlines", "minorGridlines", "catAx", "valAx", "serAx", "dateAx"):
                sp = _child(el, "spPr")
                if sp is not None:
                    l_el = _child(sp, "ln")
                    if l_el is not None and _child(l_el, "noFill") is None:
                        self._process_dml_fill(l_el, local_surf, palette, role="border")
            elif ln in ("ser", "dPt", "marker", "trendline", "errBars"):
                sp = _child(el, "spPr")
                if sp is not None:
                    self._adapt_data_series_sppr(sp, plot_surf, palette)
            elif ln in ("txPr", "rich"):
                self._process_dml_text_body(el, local_surf, palette, fill_missing=True)

    def _process_chart_ex_tree(self, cx_root: etree._Element, palette: ThemePalette) -> None:
        """Adapt modern 2014 chartEx (treemap/sunburst/waterfall/histogram) backgrounds, series, and labels."""
        cx_ns = _ns_of(cx_root)
        a_ns = A_TRANS
        chart_surf = Surface(mapped_rgb=self.theme.bg, orig_Y=1.0)
        cs_sppr = _child(cx_root, "spPr")
        if cs_sppr is None:
            cs_sppr = etree.Element(f"{{{cx_ns}}}spPr")
            self._inject_sppr_solid_fill(cs_sppr, a_ns, self.theme.bg)
            cx_root.append(cs_sppr)
        elif not self._has_dml_fill_child(cs_sppr):
            self._inject_sppr_solid_fill(cs_sppr, a_ns, self.theme.bg)
        else:
            res = self._process_dml_fill(cs_sppr, chart_surf, palette, role="surface")
            if res is not None:
                chart_surf = res

        plot_surf = chart_surf
        for el in list(cx_root.iter()):
            ln = _lname(el.tag)
            if ln == "plotArea":
                pa_sp = _child(el, "spPr")
                if pa_sp is not None:
                    if not self._has_dml_fill_child(pa_sp):
                        self._inject_sppr_solid_fill(pa_sp, a_ns, self.theme.surface_card)
                        plot_surf = Surface(mapped_rgb=self.theme.surface_card, orig_Y=1.0)
                    else:
                        res = self._process_dml_fill(pa_sp, chart_surf, palette, role="surface")
                        if res is not None:
                            plot_surf = res
            elif ln in ("series", "dataPoint", "dataLabels", "legend", "title"):
                sp = _child(el, "spPr")
                if sp is not None:
                    self._adapt_data_series_sppr(sp, plot_surf, palette)
            elif ln == "txPr":
                self._process_dml_text_body(el, plot_surf, palette, fill_missing=True)

    def _process_chart_style_tree(self, cs_root: etree._Element, palette: ThemePalette) -> None:
        """Adapt chart colors*.xml / style*.xml accent & style color definitions cleanly."""
        bg_surf = Surface(mapped_rgb=self.theme.surface_card, orig_Y=1.0)
        parent_map = {ch: par for par in cs_root.iter() for ch in par}
        for el in list(cs_root.iter()):
            ln = _lname(el.tag)
            if any(_lname(ch.tag) in ("srgbClr", "schemeClr", "sysClr", "prstClr") for ch in el):
                orig = self._eval_dml_container_color(el, palette)
                if orig is not None:
                    par = parent_map.get(el)
                    par_ln = _lname(par.tag) if par is not None else ""
                    if par_ln == "ln" or ln in ("gridlineMajor", "gridlineMinor", "border", "tickMark"):
                        mapped = map_color(orig, "border", self.theme, bg_surf.mapped_rgb, bg_surf.orig_Y)
                    elif wcag_luminance(orig) >= 0.85:
                        mapped = map_color(orig, "surface", self.theme, bg_surf.mapped_rgb, bg_surf.orig_Y)
                    else:
                        mapped = ensure_contrast(orig, bg_surf.mapped_rgb, 3.5, self.theme.primary_ink, max_L=0.84)
                    self._replace_dml_color(el, mapped)

    def _process_diagram_tree(
        self,
        dgm_root: etree._Element,
        page_surf: Surface,
        palette: ThemePalette,
        style_info: StyleInfo,
        w_ns: str,
        is_wm_part: bool,
    ) -> None:
        """Adapt SmartArt diagram colors*.xml, data*.xml, and drawing*.xml parts."""
        dark_text_surf = Surface(mapped_rgb=self.theme.surface_card, orig_Y=0.05)

        def walk_dgm(node: etree._Element) -> None:
            for ch in node:
                ln = _lname(ch.tag)
                if ln in ("sp", "wsp"):
                    self._process_dml_shape(
                        ch, page_surf, palette, style_info, w_ns, is_wm_part, fill_missing_text=True
                    )
                elif ln in ("txBody", "txPr"):
                    self._process_dml_text_body(ch, dark_text_surf, palette, fill_missing=True)
                elif ln == "spPr":
                    self._process_dml_fill(ch, page_surf, palette, role="surface")
                    ln_el = _child(ch, "ln")
                    if ln_el is not None and _child(ln_el, "noFill") is None:
                        self._process_dml_fill(ln_el, page_surf, palette, role="border")
                elif ln in ("fillClrLst", "linClrLst", "txFillClrLst", "txLinClrLst", "effectClrLst"):
                    if ln in ("txFillClrLst", "txLinClrLst"):
                        role = "text"
                        s_ctx = dark_text_surf
                    elif ln == "fillClrLst":
                        role = "surface"
                        s_ctx = page_surf
                    else:
                        role = "border"
                        s_ctx = page_surf
                    for clr_node in list(ch):
                        if _lname(clr_node.tag) in ("srgbClr", "schemeClr", "sysClr", "prstClr"):
                            a_ns = _ns_of(clr_node)
                            base = self._eval_dml_color_node(clr_node, palette)
                            if base is not None:
                                mapped = map_color(base, role, self.theme, s_ctx.mapped_rgb, s_ctx.orig_Y)
                                alphas = [c for c in clr_node if _lname(c.tag) in ("alpha", "alphaMod", "alphaOff")]
                                new_el = etree.Element(f"{{{a_ns}}}srgbClr")
                                new_el.set("val", _to_ooxml_hex(mapped))
                                for al in alphas:
                                    new_el.append(al)
                                idx = list(ch).index(clr_node)
                                ch.remove(clr_node)
                                ch.insert(idx, new_el)
                else:
                    walk_dgm(ch)

        walk_dgm(dgm_root)

    def _dispatch_wml_child(
        self,
        child: etree._Element,
        enc_surf: Surface,
        palette: ThemePalette,
        style_info: StyleInfo,
        w_ns: str,
        is_wm_part: bool,
        inherited_fg: Optional[RGB] = None,
        explicit_fg: bool = False,
    ) -> None:
        """Dispatch a single OOXML child element across WML, numbering, OMML, DML, and VML trees."""
        ln = _lname(child.tag)

        if ln == "sectPr":
            pg_bdr = _child(child, "pgBorders")
            if pg_bdr is not None:
                self._rewrite_borders(pg_bdr, palette, w_ns)
        elif ln == "tbl":
            self._process_table(child, enc_surf, palette, style_info, w_ns, is_wm_part)
        elif ln == "p":
            self._process_paragraph(child, enc_surf, palette, style_info, w_ns, is_wm_part)
        elif ln == "r":
            self._process_run(child, enc_surf, palette, style_info, w_ns, is_wm_part, inherited_fg, explicit_fg)
        elif ln == "rPr":
            # Handles direct <w:rPr> inside <w:lvl> (numbering.xml) and <m:ctrlPr> (OMML)
            if _ns_of(child) == w_ns:
                self._rewrite_rpr_colors(
                    child,
                    enc_surf,
                    palette,
                    w_ns,
                    inherited_fg or style_info.default_ink,
                    force_min_cr=5.5,
                    explicit_inherited=explicit_fg,
                )
        elif ln == "pPr":
            if _ns_of(child) == w_ns:
                p_surf = enc_surf
                pbdr = _child(child, "pBdr")
                if pbdr is not None:
                    self._rewrite_borders(pbdr, palette, w_ns)
                shd = _child(child, "shd")
                if shd is not None:
                    p_surf = self._rewrite_shd(shd, p_surf, palette, w_ns)
                prpr = _child(child, "rPr")
                if prpr is not None:
                    self._rewrite_rpr_colors(
                        prpr,
                        p_surf,
                        palette,
                        w_ns,
                        inherited_fg or style_info.default_ink,
                        force_min_cr=5.5,
                        explicit_inherited=explicit_fg,
                    )
        elif ln in ("wsp", "sp"):
            self._process_dml_shape(child, enc_surf, palette, style_info, w_ns, is_wm_part)
        elif ln in ("wgp", "grpSp"):
            grp_surf = enc_surf
            grp_pr = _child(child, "grpSpPr")
            if grp_pr is not None and _child(grp_pr, "noFill") is None:
                res_g = self._process_dml_fill(grp_pr, enc_surf, palette, role="surface")
                if res_g is not None:
                    grp_surf = res_g
            self._process_wml_tree(child, grp_surf, palette, style_info, w_ns, is_wm_part)
        elif ln == "pic":
            sp_pr = _child(child, "spPr")
            if sp_pr is not None:
                if _child(sp_pr, "noFill") is None:
                    self._process_dml_fill(sp_pr, enc_surf, palette, role="surface")
                ln_el = _child(sp_pr, "ln")
                if ln_el is not None and _child(ln_el, "noFill") is None:
                    self._process_dml_fill(ln_el, enc_surf, palette, role="border")
        elif ln in ("shape", "rect", "roundrect", "oval", "line", "polyline"):
            self._process_vml_element(child, enc_surf, palette, style_info, w_ns, is_wm_part)
        elif ln == "AlternateContent":
            for branch in child:
                if _lname(branch.tag) in ("Choice", "Fallback"):
                    self._process_wml_tree(
                        branch, enc_surf, palette, style_info, w_ns, is_wm_part, inherited_fg, explicit_fg
                    )
        elif ln in ("txbxContent", "textbox"):
            self._process_wml_tree(child, enc_surf, palette, style_info, w_ns, is_wm_part)
        elif (not ln.endswith("Pr")) or (ln in OMML_PR_TAGS):
            if ln not in ("tcPr", "tblPr", "trPr", "grpSpPr", "spPr", "docDefaults"):
                self._process_wml_tree(
                    child, enc_surf, palette, style_info, w_ns, is_wm_part, inherited_fg, explicit_fg
                )

    def _process_wml_tree(
        self,
        node: etree._Element,
        enc_surf: Surface,
        palette: ThemePalette,
        style_info: StyleInfo,
        w_ns: str,
        is_wm_part: bool,
        inherited_fg: Optional[RGB] = None,
        explicit_fg: bool = False,
    ) -> None:
        """Recursively walk WML, numbering, OMML, DML, and VML containers tracking enclosing surface."""
        for child in node:
            self._dispatch_wml_child(child, enc_surf, palette, style_info, w_ns, is_wm_part, inherited_fg, explicit_fg)

    @staticmethod
    def _iter_direct_wml_targets(
        container: etree._Element, target_local: str, stop_locals: Sequence[str]
    ) -> List[etree._Element]:
        """Collect target_local elements through sdt/ins/del wrappers without entering nested tables/rows."""
        out: List[etree._Element] = []
        stop_set = set(stop_locals)

        def walk(el: etree._Element) -> None:
            for ch in el:
                cl = _lname(ch.tag)
                if cl == target_local:
                    out.append(ch)
                elif cl in stop_set:
                    continue
                else:
                    walk(ch)

        walk(container)
        return out

    def _process_table(
        self,
        tbl: etree._Element,
        enc_surf: Surface,
        palette: ThemePalette,
        style_info: StyleInfo,
        w_ns: str,
        is_wm_part: bool,
    ) -> None:
        tbl_surf = enc_surf
        tbl_conds: Dict[str, Surface] = {}
        tbl_look = {"firstRow": True, "lastRow": False, "firstCol": True, "lastCol": False, "noHBand": False, "noVBand": True}

        tbl_pr = _child(tbl, "tblPr")
        if tbl_pr is not None:
            ts_el = _child(tbl_pr, "tblStyle")
            if ts_el is not None:
                sid = _w_get(ts_el, "val", w_ns) or ""
                tbl_conds = style_info.tbl_styles.get(sid, {})
                if "wholeTable" in tbl_conds:
                    tbl_surf = tbl_conds["wholeTable"]
            lk = _child(tbl_pr, "tblLook")
            if lk is not None:
                for flag in ("firstRow", "lastRow", "firstCol", "lastCol", "noHBand", "noVBand"):
                    v = _w_get(lk, flag, w_ns)
                    if v is not None:
                        tbl_look[flag] = v in ("1", "true", "on")
            bdr = _child(tbl_pr, "tblBorders")
            if bdr is not None:
                self._rewrite_borders(bdr, palette, w_ns)
            shd = _child(tbl_pr, "shd")
            if shd is not None:
                tbl_surf = self._rewrite_shd(shd, tbl_surf, palette, w_ns)

        rows = self._iter_direct_wml_targets(tbl, "tr", ("tbl", "tr", "tblPr", "tcPr", "tblGrid"))
        num_rows = len(rows)
        for r_idx, tr in enumerate(rows):
            row_surf = tbl_surf
            tr_pr = _child(tr, "trPr")
            if tr_pr is not None:
                tbl_pr_ex = _child(tr_pr, "tblPrEx")
                if tbl_pr_ex is not None:
                    eb = _child(tbl_pr_ex, "tblBorders")
                    if eb is not None:
                        self._rewrite_borders(eb, palette, w_ns)
                    es = _child(tbl_pr_ex, "shd")
                    if es is not None:
                        row_surf = self._rewrite_shd(es, row_surf, palette, w_ns)

            cells = self._iter_direct_wml_targets(tr, "tc", ("tbl", "tr", "tc", "trPr"))
            num_cols = len(cells)
            for c_idx, tc in enumerate(cells):
                cell_surf = self._resolve_cell_style_surface(
                    tc, tbl_conds, row_surf, r_idx, num_rows, c_idx, num_cols, tbl_look, w_ns
                )
                tc_pr = _child(tc, "tcPr")
                if tc_pr is not None:
                    bdr = _child(tc_pr, "tcBorders")
                    if bdr is not None:
                        self._rewrite_borders(bdr, palette, w_ns)
                    shd = _child(tc_pr, "shd")
                    if shd is not None:
                        cell_surf = self._rewrite_shd(shd, cell_surf, palette, w_ns)
                self._process_wml_tree(tc, cell_surf, palette, style_info, w_ns, is_wm_part)

    def _process_paragraph(
        self,
        p: etree._Element,
        enc_surf: Surface,
        palette: ThemePalette,
        style_info: StyleInfo,
        w_ns: str,
        is_wm_part: bool,
    ) -> None:
        p_surf = enc_surf
        p_fg: Optional[RGB] = None
        p_explicit_fg = False
        ppr = _child(p, "pPr")
        if ppr is not None:
            ps = _child(ppr, "pStyle")
            if ps is not None:
                sid = _w_get(ps, "val", w_ns) or ""
                if sid in style_info.p_surfaces:
                    p_surf = style_info.p_surfaces[sid]
                if sid in style_info.r_colors:
                    p_fg = style_info.r_colors[sid][0]
                    p_explicit_fg = True
            pbdr = _child(ppr, "pBdr")
            if pbdr is not None:
                self._rewrite_borders(pbdr, palette, w_ns)
            shd = _child(ppr, "shd")
            if shd is not None:
                p_surf = self._rewrite_shd(shd, p_surf, palette, w_ns)
            p_rpr = _child(ppr, "rPr")
            if p_rpr is not None:
                _, pr_fg = self._rewrite_rpr_colors(
                    p_rpr,
                    p_surf,
                    palette,
                    w_ns,
                    p_fg or style_info.default_ink,
                    force_min_cr=5.5,
                    explicit_inherited=p_explicit_fg,
                )
                if pr_fg is not None:
                    p_fg = pr_fg
                    p_explicit_fg = True

        for ch in p:
            if ch is ppr:
                continue
            self._dispatch_wml_child(ch, p_surf, palette, style_info, w_ns, is_wm_part, p_fg, p_explicit_fg)

    def _process_run(
        self,
        r: etree._Element,
        enc_surf: Surface,
        palette: ThemePalette,
        style_info: StyleInfo,
        w_ns: str,
        is_wm_part: bool,
        inherited_fg: Optional[RGB] = None,
        explicit_fg: bool = False,
    ) -> None:
        # For OMML math runs (<m:r>), ensure we only inspect <w:rPr> and place synthetic <w:rPr> after <m:rPr>
        w_rpr = next((ch for ch in r if _lname(ch.tag) == "rPr" and _ns_of(ch) == w_ns), None)
        eff_fg = inherited_fg if inherited_fg is not None else style_info.default_ink
        eff_explicit = explicit_fg
        if w_rpr is not None:
            rs = _child(w_rpr, "rStyle")
            if rs is not None:
                sid = _w_get(rs, "val", w_ns) or ""
                if sid in style_info.r_colors:
                    eff_fg = style_info.r_colors[sid][0]
                    eff_explicit = True
            self._rewrite_rpr_colors(
                w_rpr,
                enc_surf,
                palette,
                w_ns,
                eff_fg,
                force_min_cr=5.5,
                explicit_inherited=eff_explicit,
            )
        else:
            req_cr = 5.5 if eff_explicit else 7.0
            if enc_surf.orig_Y < 0.35 or wcag_contrast(eff_fg, enc_surf.mapped_rgb) < req_cr:
                # Bare run inside dark/colored container needs explicit light/contrasting ink
                new_rpr = etree.Element(f"{{{w_ns}}}rPr")
                clr = etree.SubElement(new_rpr, f"{{{w_ns}}}color")
                safe_fg = ensure_contrast(eff_fg, enc_surf.mapped_rgb, req_cr, self.theme.primary_ink)
                _w_set(clr, "val", _to_ooxml_hex(safe_fg), w_ns)
                insert_at = next(
                    (idx + 1 for idx, ch in enumerate(r) if _lname(ch.tag) == "rPr" and _ns_of(ch) != w_ns),
                    0,
                )
                r.insert(insert_at, new_rpr)

        for ch in r:
            if _lname(ch.tag) == "rPr" and _ns_of(ch) == w_ns:
                continue
            self._dispatch_wml_child(ch, enc_surf, palette, style_info, w_ns, is_wm_part, inherited_fg, explicit_fg)

    def _collect_media_contexts(
        self,
        entries: Dict[str, bytes],
        palette: ThemePalette,
        style_info: StyleInfo,
        w_ns: str,
        r_ns: str,
    ) -> Tuple[Dict[Tuple[str, bool, bool], List[Tuple[str, str]]], set]:
        """Map (media_path, is_wm, dark_bg) -> [(rels_path, rId), ...] to prevent shared-media corruption."""
        contexts: Dict[Tuple[str, bool, bool], List[Tuple[str, str]]] = {}
        wm_paths: set = set()

        for part_name, raw in list(entries.items()):
            if not part_name.startswith("word/") or not part_name.endswith(".xml"):
                continue
            rel_path = self._rels_for_part(part_name)
            if rel_path not in entries:
                continue
            rels_root = etree.fromstring(entries[rel_path], XML_PARSER)
            rid_to_target: Dict[str, str] = {}
            for rel in rels_root:
                if (rel.get("TargetMode") or "").lower() == "external":
                    continue
                rid = rel.get("Id", "")
                tgt = rel.get("Target", "").replace("\\", "/")
                if "media/" in tgt:
                    rid_to_target[rid] = self._resolve_rels_target(rel_path, tgt)

            if not rid_to_target:
                continue

            is_hf = part_name.startswith(("word/header", "word/footer"))
            root = etree.fromstring(raw, XML_PARSER)

            # Inspect each drawing/pict/SVG referencing an rId
            for el in root.iter():
                ln = _lname(el.tag)
                if ln in ("blip", "imagedata", "svgBlip"):
                    rid = (
                        el.get(f"{{{r_ns}}}embed")
                        or el.get(f"{{{r_ns}}}id")
                        or el.get(f"{{{O_NS}}}relid")
                        or el.get("id")
                    )
                    if not rid or rid not in rid_to_target:
                        continue
                    mpath = rid_to_target[rid]
                    if mpath not in entries:
                        continue
                    is_wm = False
                    dark_bg = False
                    anc = el.getparent()
                    while anc is not None:
                        aln = _lname(anc.tag)
                        if aln in ("anchor", "inline") and self._is_dml_anchor_watermark(anc, is_hf, is_inline=(aln == "inline")):
                            is_wm = True
                        if aln in ("shape", "rect", "roundrect", "oval", "group") and self._is_vml_watermark(anc, is_hf):
                            is_wm = True
                        if aln in ("wsp", "sp", "shape", "rect", "roundrect"):
                            # Check enclosing shape fill
                            sppr = _child(anc, "spPr")
                            if sppr is not None:
                                c = self._eval_dml_fill_color(_child(sppr, "solidFill"), palette)
                                if c is not None and wcag_luminance(c) < 0.35:
                                    dark_bg = True
                            fc = _parse_vml_color(anc.get("fillcolor"))
                            if fc is not None and wcag_luminance(fc) < 0.35:
                                dark_bg = True
                        if aln == "tc":
                            tcpr = _child(anc, "tcPr")
                            shd = _child(tcpr, "shd") if tcpr is not None else None
                            if shd is not None:
                                c = self._resolve_wml_color(
                                    shd, palette, w_ns, val_attr="fill", theme_attr="themeFill",
                                    tint_attr="themeFillTint", shade_attr="themeFillShade", auto_rgb=None
                                )
                                if c is not None and wcag_luminance(c) < 0.35:
                                    dark_bg = True
                        anc = anc.getparent()

                    if is_wm:
                        wm_paths.add(mpath)
                    contexts.setdefault((mpath, is_wm, dark_bg), []).append((rel_path, rid))

        return contexts, wm_paths

    def _rels_for_part(self, part_name: str) -> str:
        p = Path(part_name)
        return str(p.parent / "_rels" / f"{p.name}.rels").replace("\\", "/")

    @staticmethod
    def _parse_css_color(raw: str) -> Optional[Tuple[RGB, Optional[float]]]:
        """Parse CSS color string (#hex, rgb/rgba, hsl/hsla, named color) into (rgb, alpha)."""
        s = raw.strip()
        if "!" in s:
            s = s.split("!", 1)[0].strip()
        sl = s.lower()
        if sl in ("", "none", "transparent", "inherit", "currentcolor", "context-fill", "context-stroke") or sl.startswith("url("):
            return None
        try:
            m_rgba = re.match(r"^(rgb|hsl)a\(\s*([^,]+)\s*,\s*([^,]+)\s*,\s*([^,]+)\s*,\s*([^)]+)\s*\)$", sl)
            if m_rgba:
                fn, c0, c1, c2, a_raw = m_rgba.groups()
                rgb_tup = ImageColor.getrgb(f"{fn}({c0},{c1},{c2})")
                a_str = a_raw.strip()
                a_val = float(a_str[:-1]) / 100.0 if a_str.endswith("%") else float(a_str)
                a_val = max(0.0, min(1.0, a_val))
                return ((rgb_tup[0] / 255.0, rgb_tup[1] / 255.0, rgb_tup[2] / 255.0), a_val)
            res = ImageColor.getrgb(s)
            if len(res) >= 4:
                return ((res[0] / 255.0, res[1] / 255.0, res[2] / 255.0), res[3] / 255.0)
            return ((res[0] / 255.0, res[1] / 255.0, res[2] / 255.0), None)
        except Exception:
            return None

    @staticmethod
    def _format_css_color(rgb: RGB, alpha: Optional[float]) -> str:
        if alpha is not None and alpha < 0.999:
            r = max(0, min(255, int(round(rgb[0] * 255.0))))
            g = max(0, min(255, int(round(rgb[1] * 255.0))))
            b = max(0, min(255, int(round(rgb[2] * 255.0))))
            return f"rgba({r},{g},{b},{alpha:.3f})"
        return _to_vml_hex(rgb)

    @staticmethod
    def _parse_svg_num(val: Optional[str]) -> Optional[float]:
        if not val:
            return None
        m = re.match(r"^\s*([+-]?(?:\d+\.?\d*|\.\d+))", val)
        return float(m.group(1)) if m else None

    def _adapt_svg_bytes(self, raw_bytes: bytes, dark_bg: bool = False) -> Optional[bytes]:
        """Rewrite embedded SVG vector fills, strokes, stops, CSS rules, & unstyled black shapes cleanly."""
        try:
            svg_root = etree.fromstring(raw_bytes, XML_PARSER)
        except Exception:
            return None
        if _lname(svg_root.tag) != "svg":
            return None

        vb_w, vb_h = 100.0, 100.0
        vb_str = svg_root.get("viewBox")
        if vb_str:
            parts = re.split(r"[\s,]+", vb_str.strip())
            if len(parts) == 4:
                try:
                    vb_w = max(1.0, float(parts[2]))
                    vb_h = max(1.0, float(parts[3]))
                except ValueError:
                    pass
        else:
            pw = self._parse_svg_num(svg_root.get("width"))
            ph = self._parse_svg_num(svg_root.get("height"))
            if pw and ph:
                vb_w, vb_h = max(1.0, pw), max(1.0, ph)

        base_surf = Surface(
            mapped_rgb=self.theme.surface_card if dark_bg else self.theme.bg,
            orig_Y=0.05 if dark_bg else 1.0,
        )
        style_fill_selectors: set = set()

        def map_css_prop(prop: str, val_str: str, cur_surf: Surface, force_surface: bool = False) -> Optional[str]:
            parsed = self._parse_css_color(val_str)
            if parsed is None:
                return None
            rgb, alpha = parsed
            orig_y = wcag_luminance(rgb)
            if prop == "background-color" or force_surface or (prop == "fill" and orig_y >= 0.85):
                role = "surface"
            elif prop == "stroke":
                from .colors import rgb_to_oklch_scalar
                _, chroma, _ = rgb_to_oklch_scalar(rgb)
                role = "border" if chroma < 0.032 else "text"
            else:
                role = "text"
            mapped = map_color(rgb, role, self.theme, cur_surf.mapped_rgb, cur_surf.orig_Y)
            return self._format_css_color(mapped, alpha)

        def rewrite_css_decl(text: str, cur_surf: Surface) -> str:
            def repl(m: re.Match[str]) -> str:
                prop = m.group(1).lower()
                val = m.group(2)
                new_val = map_css_prop(prop, val, cur_surf)
                return f"{m.group(1)}:{new_val}" if new_val is not None else m.group(0)

            return re.sub(
                r"\b(fill|stroke|color|stop-color|background-color)\s*:\s*([^;}\n]+)",
                repl,
                text,
                flags=re.IGNORECASE,
            )

        for st_el in svg_root.iter():
            if _lname(st_el.tag) == "style" and st_el.text:
                for sel_str, body_str in re.findall(r"([^{}]+)\{([^}]+)\}", st_el.text):
                    if re.search(r"(?<![a-z-])fill\s*:", body_str, flags=re.IGNORECASE):
                        for s_tok in sel_str.split(","):
                            style_fill_selectors.add(s_tok.strip().lower())
                st_el.text = rewrite_css_decl(st_el.text, base_surf)

        prim_tags = {"path", "circle", "ellipse", "polygon", "polyline", "text", "tspan", "rect"}

        def _matched_style_fill(el: etree._Element, ln: str) -> bool:
            if not style_fill_selectors:
                return False
            if "*" in style_fill_selectors or "svg" in style_fill_selectors or ln.lower() in style_fill_selectors:
                return True
            for cls in (el.get("class") or "").split():
                if f".{cls.lower()}" in style_fill_selectors or f"{ln.lower()}.{cls.lower()}" in style_fill_selectors:
                    return True
            el_id = el.get("id")
            if el_id and f"#{el_id.lower()}" in style_fill_selectors:
                return True
            return False

        def walk_svg(el: etree._Element, cur_fill_set: bool, cur_surf: Surface) -> None:
            ln = _lname(el.tag)
            is_bg_rect = False
            if ln == "rect":
                rw_str, rh_str = (el.get("width") or ""), (el.get("height") or "")
                pct_w = rw_str.strip().endswith("%") and (self._parse_svg_num(rw_str) or 0.0) >= 35.0
                pct_h = rh_str.strip().endswith("%") and (self._parse_svg_num(rh_str) or 0.0) >= 35.0
                rw_n = self._parse_svg_num(rw_str) or 0.0
                rh_n = self._parse_svg_num(rh_str) or 0.0
                is_bg_rect = (pct_w and pct_h) or (rw_n >= 0.35 * vb_w and rh_n >= 0.35 * vb_h)

            next_surf = cur_surf
            has_local_fill = ("fill" in el.attrib) or _matched_style_fill(el, ln)

            style_attr = el.get("style")
            if style_attr:
                if re.search(r"(?<![a-z-])fill\s*:", style_attr, flags=re.IGNORECASE):
                    has_local_fill = True
                el.set("style", rewrite_css_decl(style_attr, cur_surf))

            if ln == "stop" and "stop-color" in el.attrib:
                sc_parsed = self._parse_css_color(el.get("stop-color") or "")
                if sc_parsed is not None:
                    sc_rgb, sc_a = sc_parsed
                    sc_role = "surface" if wcag_luminance(sc_rgb) >= 0.70 else "text"
                    sc_m = map_color(sc_rgb, sc_role, self.theme, cur_surf.mapped_rgb, cur_surf.orig_Y)
                    el.set("stop-color", self._format_css_color(sc_m, sc_a))

            if "fill" in el.attrib:
                f_raw = el.get("fill") or ""
                f_parsed = self._parse_css_color(f_raw)
                if f_parsed is not None:
                    f_rgb, f_a = f_parsed
                    f_y = wcag_luminance(f_rgb)
                    if is_bg_rect or (ln == "rect" and f_y >= 0.80):
                        m_rgb = map_color(f_rgb, "surface", self.theme, cur_surf.mapped_rgb, cur_surf.orig_Y)
                        el.set("fill", self._format_css_color(m_rgb, f_a))
                        next_surf = Surface(mapped_rgb=m_rgb, orig_Y=f_y)
                    else:
                        m_rgb = map_color(f_rgb, "text", self.theme, cur_surf.mapped_rgb, cur_surf.orig_Y)
                        el.set("fill", self._format_css_color(m_rgb, f_a))

            if "stroke" in el.attrib:
                s_val = map_css_prop("stroke", el.get("stroke") or "", cur_surf)
                if s_val is not None:
                    el.set("stroke", s_val)

            if "color" in el.attrib:
                c_val = map_css_prop("color", el.get("color") or "", cur_surf)
                if c_val is not None:
                    el.set("color", c_val)

            # Explicit SVG spec default: unstyled primitives default to fill="black"
            child_fill_set = cur_fill_set or has_local_fill
            if ln in prim_tags and (not has_local_fill) and (not cur_fill_set) and not is_bg_rect:
                def_black = map_color((0.0, 0.0, 0.0), "text", self.theme, cur_surf.mapped_rgb, cur_surf.orig_Y)
                el.set("fill", _to_vml_hex(def_black))

            for ch in el:
                walk_svg(ch, child_fill_set, next_surf)

        walk_svg(svg_root, False, base_surf)
        return etree.tostring(svg_root, xml_declaration=True, encoding="UTF-8")

    def _adapt_media_entries(
        self,
        entries: Dict[str, bytes],
        contexts: Dict[Tuple[str, bool, bool], List[Tuple[str, str]]],
        wm_media_paths: set,
        stats: Dict[str, Any],
        progress_callback: Optional[Callable[[ProgressUpdate], None]] = None,
    ) -> Dict[Tuple[str, str], str]:
        """Adapt word/media/* images (and inline SVGs) per context; returns (rel_path, rId) -> new_target."""
        remap: Dict[Tuple[str, str], str] = {}
        seen_paths: Dict[str, int] = {}
        for mpath, is_wm, dark_bg in contexts:
            seen_paths[mpath] = seen_paths.get(mpath, 0) + 1

        wm_dimmed_paths: set = set()
        total_media = len(contexts)
        if progress_callback is not None and total_media > 0:
            progress_callback(ProgressUpdate("Adapting images", 0, total_media))

        for item_idx, ((mpath, is_wm, dark_bg), refs) in enumerate(contexts.items()):
            try:
                ext = Path(mpath).suffix.lower()
                if ext == ".svg":
                    if is_wm and self.watermarks == "keep-original":
                        continue
                    out_svg = self._adapt_svg_bytes(entries[mpath], dark_bg=dark_bg)
                    if out_svg is None:
                        continue
                    stats["images_adapted"] += 1
                    need_clone = seen_paths.get(mpath, 1) > 1
                    if not need_clone:
                        entries[mpath] = out_svg
                    else:
                        stem = Path(mpath).stem
                        role_tag = "dk" if dark_bg else "dm"
                        new_path = f"word/media/{stem}_{role_tag}.svg"
                        idx = 1
                        while new_path in entries and new_path != mpath:
                            idx += 1
                            new_path = f"word/media/{stem}_{role_tag}_{idx}.svg"
                        entries[new_path] = out_svg
                        for rpath, rid in refs:
                            part_dir = posixpath.dirname(posixpath.dirname(rpath))
                            remap[(rpath, rid)] = posixpath.relpath(new_path, part_dir or ".")
                    continue

                # Binary vector metafiles (.emf/.wmf) lack pure-Python vector GDI parsers; skip safely without crashing.
                if ext not in (".png", ".jpg", ".jpeg", ".bmp", ".tif", ".tiff", ".webp", ".gif"):
                    continue
                try:
                    pil_in = Image.open(io.BytesIO(entries[mpath]))
                    pil_in.load()
                except Exception:
                    continue

                do_wm = is_wm and (self.watermarks == "dim")
                if is_wm and self.watermarks == "keep-original":
                    continue

                kind, _ = classify_pil_image(
                    pil_in,
                    is_watermark_hint=do_wm,
                    container_orig_Y=(0.05 if dark_bg else 1.0),
                )
                if kind == "already_dark":
                    continue

                if kind == "watermark":
                    pil_out = adapt_watermark_pil(pil_in, self.theme, alpha_scale=0.14)
                    out_ext = ".png"
                    wm_dimmed_paths.add(mpath)
                elif kind == "scan_or_diagram":
                    pil_out = adapt_scan_or_diagram_pil(pil_in, self.theme, is_scan_like=min(pil_in.width, pil_in.height) >= 900)
                    out_ext = ".png" if pil_out.mode == "RGBA" else (".jpg" if ext in (".jpg", ".jpeg") else ".png")
                else:
                    pil_out = adapt_photo_pil(pil_in, max_luma=0.90)
                    out_ext = ".png" if pil_out.mode == "RGBA" else (".jpg" if ext in (".jpg", ".jpeg") else ".png")

                buf = io.BytesIO()
                if out_ext == ".jpg":
                    pil_out.convert("RGB").save(buf, format="JPEG", quality=90, subsampling=0, optimize=True)
                else:
                    pil_out.save(buf, format="PNG", optimize=True)
                out_bytes = buf.getvalue()
                stats["images_adapted"] += 1

                need_clone = seen_paths.get(mpath, 1) > 1 or out_ext != ext
                if not need_clone:
                    entries[mpath] = out_bytes
                else:
                    stem = Path(mpath).stem
                    role_tag = "wm" if kind == "watermark" else ("dk" if dark_bg else "dm")
                    new_path = f"word/media/{stem}_{role_tag}{out_ext}"
                    idx = 1
                    while new_path in entries and new_path != mpath:
                        idx += 1
                        new_path = f"word/media/{stem}_{role_tag}_{idx}{out_ext}"
                    entries[new_path] = out_bytes
                    for rpath, rid in refs:
                        # Compute target path relative to the XML part owning this .rels file
                        part_dir = posixpath.dirname(posixpath.dirname(rpath))
                        rel_target = posixpath.relpath(new_path, part_dir or ".")
                        remap[(rpath, rid)] = rel_target
            finally:
                if progress_callback is not None:
                    progress_callback(ProgressUpdate("Adapting images", item_idx + 1, total_media))

        stats["watermarks_dimmed"] = len(wm_dimmed_paths)
        return remap

    def _apply_media_rels_updates(
        self, entries: Dict[str, bytes], remap: Dict[Tuple[str, str], str]
    ) -> None:
        by_rels: Dict[str, Dict[str, str]] = {}
        for (rpath, rid), new_tgt in remap.items():
            by_rels.setdefault(rpath, {})[rid] = new_tgt

        needs_png_ct = any(t.lower().endswith(".png") for t in remap.values())
        needs_svg_ct = any(t.lower().endswith(".svg") for t in remap.values())
        for rpath, mapping in by_rels.items():
            if rpath not in entries:
                continue
            rels_root = etree.fromstring(entries[rpath], XML_PARSER)
            for rel in rels_root:
                rid = rel.get("Id", "")
                if rid in mapping:
                    rel.set("Target", mapping[rid])
            entries[rpath] = self._serialize_xml(rels_root)

        if (needs_png_ct or needs_svg_ct) and "[Content_Types].xml" in entries:
            ct_root = etree.fromstring(entries["[Content_Types].xml"], XML_PARSER)
            changed_ct = False
            if needs_png_ct and not any(
                _lname(el.tag) == "Default" and (el.get("Extension") or "").lower() == "png"
                for el in ct_root
            ):
                d = etree.SubElement(ct_root, f"{{{CT_NS}}}Default")
                d.set("Extension", "png")
                d.set("ContentType", "image/png")
                changed_ct = True
            if needs_svg_ct and not any(
                _lname(el.tag) == "Default" and (el.get("Extension") or "").lower() == "svg"
                for el in ct_root
            ):
                d = etree.SubElement(ct_root, f"{{{CT_NS}}}Default")
                d.set("Extension", "svg")
                d.set("ContentType", "image/svg+xml")
                changed_ct = True
            if changed_ct:
                entries["[Content_Types].xml"] = self._serialize_xml(ct_root)


def _terminate_process_tree(proc: subprocess.Popen[Any]) -> None:
    """Terminate LibreOffice launcher and any child soffice.bin workers cleanly."""
    if proc.poll() is not None:
        return
    try:
        if os.name == "posix":
            os.killpg(proc.pid, signal.SIGTERM)
        else:
            proc.terminate()
    except OSError:
        pass
    try:
        proc.wait(timeout=3.0)
        return
    except subprocess.TimeoutExpired:
        pass
    try:
        if os.name == "posix":
            os.killpg(proc.pid, signal.SIGKILL)
        else:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                capture_output=True,
                timeout=5.0,
                check=False,
            )
            proc.kill()
    except OSError:
        pass
    try:
        proc.wait(timeout=2.0)
    except subprocess.TimeoutExpired:
        pass


def export_docx_to_pdf(
    docx_path: Path,
    pdf_out_path: Path,
    timeout: int = 120,
    progress_callback: Optional[Callable[[ProgressUpdate], None]] = None,
) -> None:
    """Export an already-converted dark-mode .docx to .pdf via isolated headless LibreOffice."""
    soffice = shutil.which("libreoffice") or shutil.which("soffice")
    if not soffice:
        raise RuntimeError(
            "Exporting .docx directly to .pdf requires LibreOffice (`libreoffice` / `soffice`) on PATH."
        )

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmpdir:
        tp = Path(tmpdir)
        prof_dir = tp / "lo_profile"
        out_dir = tp / "lo_out"
        stdout_log = tp / "lo_stdout.log"
        stderr_log = tp / "lo_stderr.log"
        prof_dir.mkdir()
        out_dir.mkdir()

        cmd = [
            soffice,
            "--headless",
            "--norestore",
            "--nofirststartwizard",
            f"-env:UserInstallation={prof_dir.as_uri()}",
            "--convert-to",
            "pdf:writer_pdf_Export",
            "--outdir",
            str(out_dir),
            str(docx_path),
        ]

        popen_kwargs: Dict[str, Any] = {}
        if os.name == "posix":
            popen_kwargs["start_new_session"] = True
        elif os.name == "nt":
            popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)

        start = time.perf_counter()
        if progress_callback is not None:
            progress_callback(ProgressUpdate("Exporting PDF (LibreOffice)", 0, None))

        with open(stdout_log, "wb") as f_out, open(stderr_log, "wb") as f_err:
            proc = subprocess.Popen(cmd, stdout=f_out, stderr=f_err, **popen_kwargs)
            try:
                while True:
                    rc = proc.poll()
                    if rc is not None:
                        break
                    if (time.perf_counter() - start) >= timeout:
                        _terminate_process_tree(proc)
                        raise subprocess.TimeoutExpired(cmd, timeout)
                    time.sleep(0.2)
                    if progress_callback is not None:
                        progress_callback(ProgressUpdate("Exporting PDF (LibreOffice)", 0, None))
            except BaseException:
                if proc.poll() is None:
                    _terminate_process_tree(proc)
                raise

        pdfs = list(out_dir.glob("*.pdf"))
        if rc != 0 or not pdfs:
            err_msg = stderr_log.read_text(encoding="utf-8", errors="replace").strip()
            out_msg = stdout_log.read_text(encoding="utf-8", errors="replace").strip()
            raise RuntimeError(f"LibreOffice PDF export failed: {err_msg or out_msg}")
        tmp_pdf = pdf_out_path.with_suffix(".tmp.pdf")
        shutil.copyfile(pdfs[0], tmp_pdf)
        tmp_pdf.replace(pdf_out_path)
