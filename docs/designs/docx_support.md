# Editable `.docx` Dark Mode Support Design (`darkpdf_core/docx_converter.py`)

## 1. Goal
Add native `.docx` (OOXML) dark-mode conversion to `PDF-Dark-Mode-Converter`, reusing `darkpdf_core/colors.py` and `darkpdf_core/images.py`:
1. **Default `.docx -> editable dark-mode .docx`** (`<name> (Dark Mode).docx`) with **zero external binaries** (pure Python `zipfile` + `lxml` + `colors.py` + `images.py` across Linux, macOS, Windows).
2. **Optional `--to pdf` / `--out *.pdf` export**: Converts `.docx` -> dark-mode `.docx` in a temp directory, then exports to `.pdf` via isolated headless LibreOffice (`-env:UserInstallation=file://...`, 120s timeout), returning an actionable error if `libreoffice`/`soffice` is absent.

## 2. Reconciled OOXML & Design Specifications

### 2.1 Namespaces, Security, & Hex Conventions
- Detect Transitional (`http://schemas.openxmlformats.org/.../2006/...`) vs Strict (`http://purl.oclc.org/ooxml/...`) URIs dynamically from each XML root's `nsmap`.
- Parse all XML with hardened `lxml.etree.XMLParser(resolve_entities=False, no_network=True, dtd_validation=False, huge_tree=False)`.
- Serialize with `xml_declaration=True, encoding="UTF-8", standalone=True`.
- Format WordprocessingML (`w:color`, `w:fill`) and DrawingML (`a:srgbClr/@val`) as bare 6-char uppercase hex (`RRGGBB`), and VML (`fillcolor`, `strokecolor`, `v:fill/@color`) as `#RRGGBB`.
- Detect OLE2 encrypted `.docx` (`D0 CF 11 E0 A1 B1 1A E1` + UTF-16LE `EncryptedPackage`/`EncryptionInfo`) and raise `EncryptedDocxError` (CLI exit code `3`).
- Declare `"lxml>=5.0.0"` in `pyproject.toml` dependencies.

### 2.2 Schema-Ordered Element Insertion (`_insert_schema_ordered`)
All upserted/created OOXML elements MUST obey ECMA-376 `xsd:sequence` ordering to prevent Word "Unreadable Content" warnings:
- `CT_Document`: `background` before `body`.
- `CT_Settings`: `displayBackgroundShape` inserted immediately after the last present element among `[writeProtection, view, zoom, removePersonalInformation, removeDateAndTime, doNotDisplayPageBoundaries]` (or index `0`). Strip `w:val="0"|"false"|"off"` if present. Create `word/settings.xml` + `.rels` + `[Content_Types].xml` `<Override>` if missing.
- `CT_DocDefaults`: `rPrDefault` before `pPrDefault`; create `<w:rPr>` if missing.
- `EG_RPrBase` / `EG_RPrContent`: canonical sequence (`rStyle, rFonts, b, bCs, i, iCs, caps, smallCaps, strike, dstrike, outline, shadow, emboss, imprint, noProof, snapToGrid, vanish, webHidden, color, spacing, w, kern, position, sz, szCs, highlight, u, effect, bdr, shd, fitText, vertAlign, rtl, cs, em, lang, eastAsianLayout, specVanish, oMath, rPrChange`).
- `CT_PPrBase`, `CT_TcPrInner`, `CT_TblPrBase`, `CT_ChartSpace`, `CT_PlotArea`: canonical `xsd:sequence` lists used by `_insert_schema_ordered`.

### 2.3 Read-Only Theme Palette & Exact Color Math
- Treat `word/theme/theme1.xml` (located via `word/_rels/document.xml.rels`) as **read-only** lookup data (avoids role-blind `accent1..6` double-mapping).
- Parse `<a:clrScheme>` (`dk1`, `lt1`, `dk2`, `lt2`, `accent1..6`, `hlink`, `folHlink`, resolving `<a:sysClr/@lastClr>` with standard Windows fallback table) and `<w:clrSchemeMapping>` from `word/settings.xml` (defaults: `bg1->lt1, tx1->dk1, bg2->lt2, tx2->dk2, hyperlink->hlink, followedHyperlink->folHlink`).
- WordprocessingML `w:themeTint`/`w:themeShade` (`00..FF` hex): sRGB HLS luminance adjustment via `colorsys` (`L' = clamp(L * t + (1 - t), 0, 1)` for tint, `L' = clamp(L * t, 0, 1)` for shade; `themeTint` takes precedence if both present).
- DrawingML modifiers (`0..100000`): apply `lumMod`/`lumOff` in HLS, `tint`/`shade` in linear sRGB (`srgb_to_linear`/`linear_to_srgb`), and `satMod`/`satOff` in HLS; strip color modifiers while preserving `<a:alpha>`, `<a:alphaMod>`, `<a:alphaOff>` when converting `<a:schemeClr>`/`<a:sysClr>`/`<a:prstClr>` to `<a:srgbClr>`.

### 2.4 Style Inheritance, Shading, Highlights, Borders, & Text Colors
- **Already-Dark Guard**: Skip (`skipped_dark=1`, atomic copy to output unless `--force`) if resolved `<w:background>` has `Y_wcag < 0.10` (and any `<v:background><v:fill>` is not light) AND `<w:displayBackgroundShape>` is truthy (`val not in ("0", "false", "off")`).
- **`styles.xml` & Inheritance**:
  - Set `<w:docDefaults><w:rPrDefault><w:rPr><w:color w:val="<primary_ink>"/>` (and map any existing explicit `<w:color>`).
  - Resolve style inheritance chains (`basedOn`, `pStyle`, `rStyle`, `tblStyle`, `tblStylePr` in ECMA-376 precedence, `cnfStyle` / `tblLook` row/col flags, `tblPrEx`) so shaded table headers (`firstRow`), banded rows (`band1Horz`), or shaded paragraph styles pass their `(orig_Y, mapped_rgb)` surface into `document.xml` cells/runs.
  - Inside every `<w:style>`, `<w:tblStylePr>`, `<w:tcPr>`, `<w:pPr>`, and `<w:rPr>`, ALWAYS resolve `<w:highlight>` and `<w:shd>` BEFORE mapping `<w:color>`.
- **`<w:shd>` & `<w:highlight>`**:
  - Strip all six theme attributes (`themeColor`, `themeTint`, `themeShade`, `themeFill`, `themeFillTint`, `themeFillShade`) when rewriting `<w:shd>`.
  - `w:val="clear"|"nil"` with `w:fill="FFFFFF"|"auto"`: normalize `w:fill="auto"` on light canvas (`orig_Y >= 0.85`) to prevent opaque white strips over `<w:background>`, or map to `theme.bg` inside dark containers (`orig_Y < 0.35`).
  - `w:val="solid"`: resolve `w:color` as `"surface"`, map, rewrite, and push onto surface stack.
  - `w:val="pctXX"`: blend `eff = p * color + (1 - p) * fill`, map as `"surface"`, emit `<w:shd w:val="clear" w:color="auto" w:fill="..."/>`; hatch patterns map `w:fill` as `"surface"` and `w:color` as `"border"`.
  - `<w:highlight>`: map the 16 named `ST_HighlightColor` enums (`yellow: FFFF00`, `lightGray: C0C0C0`, etc.) via `"surface"` into `<w:shd>` (merging with any existing `<w:shd>`, or handling `none` by removing `<w:highlight>`), then enforce `ensure_contrast(fg, mapped_hl, 7.0, theme.primary_ink)` on the run's `<w:color>`.
- **Text & Borders**:
  - Bare `<w:r>` or `w:val="auto"` runs inside containers where `orig_Y < 0.35` or where effective inherited ink contrasts `< 5.5:1` get explicit schema-ordered `<w:color>` ensuring readability.
  - Map all border children (`top, left, start, bottom, right, end, insideH, insideV, between, bar, tl2br, tr2bl`) with `val not in ("none", "nil")` (including missing `w:color` or `w:color="auto"`) via `map_color(..., "border", theme)`, stripping `theme*` attrs.

### 2.5 DrawingML, Textboxes, VML, Charts, & Shared Media
- **Traversal**: Cover `document.xml`, `styles.xml`, `header*.xml`, `footer*.xml`, `footnotes.xml`, `endnotes.xml`, `comments.xml`, `numbering.xml`, `<mc:AlternateContent>` (`Choice` + `Fallback`), `<w:sdtContent>`, `<w:hyperlink>`, `<w:ins>`, `<m:oMath>`, `<wps:spPr>` + `<wps:style>` (`fillRef`, `lnRef`, `fontRef`) + `<wps:txbx>/<w:txbxContent>`, and `<v:textbox>/<w:txbxContent>` + VML watermarks (`PowerPlusWaterMarkObject`, `WordPictureWatermark`, `<v:background>`).
- **Charts (`word/charts/chart*.xml`)**: Ensure `<c:chartSpace>` / `<c:plotArea>` `<c:spPr>` get dark fills (inserting `<c:spPr>` in valid schema order if missing), and remap axis/legend/title/gridline colors and `<a:rPr>`/`<a:defRPr>` text fills.
- **Media (`word/media/*`)**: Track usage per `(media_path, is_watermark, container_is_dark)`. Clone to `word/media/<stem>_<role>.png` (updating `.rels` `Target` and `[Content_Types].xml` PNG `<Default>`) when contexts conflict or format changes (e.g., JPEG -> RGBA PNG). Add transparency-aware handling over `images.py` so black-on-transparent MathType/signatures invert to `primary_ink` (instead of `"already_dark"`) and white-on-transparent logos in dark banners stay bright. Strip VML `gain`/`blacklevel` and DrawingML `<a:lum>` washout effects on watermarks while scaling watermark alpha `<= 0.14`.

## 3. CLI, Privacy, & Testing
- **CLI**: `darkpdf` accepts `.pdf` and `.docx` (ignoring `~$*.docx` Office lock files), supports `--to {auto,docx,pdf}`, sets compatible `DocxDarkModeConverter.convert(...) -> Dict[str, Any]` stats, and exposes `DocxDarkModeConverter` from `darkpdf_core`.
- **`.gitignore`**: Includes `*.docx`, `*.DOCX`, `*.tmp.docx`, `*.docm`, `*.dotx` prior to any local testing.
- **Tests (`tests/test_docx.py`)**: Dynamic synthetic OOXML suite covering RTL Urdu/Arabic + `pgBorders` + `TableGrid`, `tblStylePr` (`firstRow`, `band1Horz`, `cnfStyle`), `<w:highlight>`, `themeColor`+`themeTint`/`themeShade`, DrawingML shapes + `<wps:style>` + `<mc:AlternateContent>`, charts, transparent PNG equations/logos, watermarks, Strict OOXML, encrypted OLE2 `.docx` (exit code `3`), idempotency, and optional headless LibreOffice PDF-render pixel audit (`audit_pdf_pixels`).
