# Real-World Stress Test & Capability Report (`--enhance auto`)

**Date**: 2026-12-08  
**Version Tested**: `pdf-dark-mode-converter` (`v0.3.0`) with `--theme warm-charcoal --enhance auto`  
**Total Corpus**: 7 publicly available, redistributable documents (**375 pages total**): plain IETF specs, FIPS/NIST standards, dense multi-column arXiv math/AI papers, multilingual Arabic/Latin romanization tables, and a 1972 scanned NASA report with an OCR text layer.

---

## 1. Critique First: Defects Uncovered & Remaining Limitations

Testing messy real-world PDFs exposed concrete parser and heuristic failures that synthetic unit fixtures initially missed. Five defects were fixed during testing, while five boundary limitations remain open.

### Fixed During Testing
1. **1D Stroked Rules Collapsed in `_analyze_page` (`converter.py`)**: Single-segment horizontal (`y0 == y1`) and vertical (`x0 == x1`) `m ... l S` strokes had zero pre-padding thickness, causing `_intersect_bbox(raw_bbox, clip_bbox)` (`x1 <= x0 or y1 <= y0`) to return empty `(x0, y0, x0, y0)` boxes. Table dividers and bordered rules built from 1D strokes never populated `existing_rule_bboxes`. Padding stroked bounding boxes by `pad_lw = max(0.5, 0.5 * page_lw)` before clipping resolved this.
2. **Table Cell Merging Across Vertical Gridlines (`enhancer.py`)**: Inside tight comparison tables where cell gaps are `< 2.2 * font_size` (e.g., `nist_fips197.pdf` page 1 `"Related Information"` adjacent to `"This update makes no technical changes..."`), PDFium baseline clustering merged adjacent cells into one text chunk. Splitting baseline chunks across vertical `existing_rule_bboxes` isolated each cell.
3. **Enclosed Table Row Headers & Cross-Rule Wrapping (`enhancer.py`)**: Tightly framed bordered table rows (`<= 18 pt` clearance top/bottom, with glyph ascenders/descenders grazing border strokes within `-4 pt`) leaked into candidate headings, and stacked `13 pt` table cells merged vertically across horizontal borders. Adding tighter enclosure bounds plus a horizontal-rule separator check inside `_merge_wrapped_headings` suppressed those false merges.
4. **TOC Dot Leaders, Inline Metadata, and Prose List Sentences (`enhancer.py`)**: Plain-text TOC dot leaders (`14.18.1 ... ....`), colon metadata lines (`Document ID: ...`), and body-sized numbered summary items ending in `.`/`;` at `r < 1.15` previously entered `/Outlines` cleanly on RFC/NIST docs. Explicit regex, punctuation, and word-count guards pruned them.
5. **Over-Permissive `3 Tr` OCR Candidate Threshold (`enhancer.py`)**: Mixed-case OCR body lines separated by wide scan gaps and short roman numerals (`iii`) generated dozens of noisy bookmarks (`105` -> `24`) until OCR candidate matching required `>= 4` alpha characters plus explicit size jump (`r >= 1.45`), all-caps (`<= 8` words), or structured prefix with spacing.

### Remaining Known Limitations
1. **Rasterized Form Grids in OCR Scans (`nasa_apollo_entry.pdf`)**: Because the Standard Form 298 cover boxes on scanned pages are raster pixels rather than vector `existing_rule_bboxes`, numbered form box labels (`"5. Reoort Date"`, `"7. Author(s)"`, `"8. Performing Organization Report No."`)—including OCR spelling artifacts from the underlying document—still enter `/Outlines` alongside real report chapters.
2. **Wrapped Numbered Prose Lists (`nist_fips197.pdf`)**: Two-line numbered prose items in the Preface whose terminating `;` wraps onto a more indented continuation line (`"3.  Notation and conventions used in the algorithm specification, including the ordering and"`, `"6.  Implementation issues, such as key length support, keying restrictions, and additional"`) lack trailing punctuation on line 1 and survive as body-sized bookmarks when continuation `x0` exceeds the `14 pt` alignment threshold.
3. **Monochrome Text Threshold on Styled-Figure LaTeX Papers (`arxiv_2111.03309.pdf`, `arxiv_2310_06825.pdf`)**: Both papers kept existing `/Outlines` untouched (`outlines_added = 0`), yet visual polish triggered (`28/80` and `7/9` pages) because `>= 97.5%` of text characters used neutral black ink (most document color lived in link annotations or bitmap figures rather than colored section headings).
4. **Opaque-White Multi-Hue Bitmap Wordmarks (`arxiv_2310_06825.pdf`)**: Multi-hue gradient logos embedded on opaque white backgrounds (such as the `Mistral.AI` bitmap on page 1) classify as `"photo"` to avoid corrupting natural imagery, leaving a dimmed off-white container (`glare_frac = 0.0`, softened luminance) instead of alpha-knocked-out lettering.
5. **Scan Throughput vs. Vector Speed (`nasa_apollo_entry.pdf`)**: Full-page raster normalization/LUT work ran at `1.91s/page` (`57.23s` for `30` pages), compared to `0.09–0.23s/page` for vector specs (`rfc2616.pdf`: `114` pages in `14.34s`). Additionally, malformed bookmarks pre-existing in source files (e.g., `"1.  "` in `nist_sp800_115.pdf`) are preserved unmodified per the non-overwrite policy.

---

## 2. Corpus Quantitative Summary

All metrics below were measured after the final edits using `DarkModeConverter("warm-charcoal", enhance="auto")` and `tests/verify_pdf.py::audit_pdf_pixels(..., dpi=100)`:

| Document | Type / Challenge | Pages (Vec/Rast) | Elapsed | Visual Enh Pages | Outlines (Orig -> Post) | Links (Orig -> Post) | Max Bg Err | Max Glare | Min Est CR | Audit Fails |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| `rfc2616.pdf` | Plain monospace HTTP/1.1 spec, ASCII art, dot TOC | 114 (114 / 0) | 14.34s | 99 | 0 -> 279 (+279) | 0 -> 77 (+77) | 0.0 | 0.0 | 7.76 | **0** |
| `nist_fips197.pdf` | AES standard, math formulas, nested tables, cover grid | 52 (52 / 0) | 9.80s | 32 | 0 -> 54 (+54) | 45 -> 98 (+53) | 0.0 | 0.0 | 9.81 | **0** |
| `nist_sp800_115.pdf` | Pre-bookmarked NIST security guide, text boxes | 80 (80 / 0) | 10.12s | 56 | 74 -> 74 (+0) | 194 -> 216 (+22) | 0.0 | 0.0 | 8.69 | **0** |
| `loc_arabic.pdf` | RTL/LTR Arabic–Latin table, combining vowel diacritics | 10 (10 / 0) | 1.88s | 5 | 0 -> 8 (+8) | 2 -> 2 (+0) | 0.0 | 0.0 | 10.33 | **0** |
| `nasa_apollo_entry.pdf` | 1972 scanned engineering TN + invisible `3 Tr` OCR | 30 (30* / 0) | 57.23s | 0 | 0 -> 24 (+24) | 0 -> 30 (+30) | 1.0 | 0.0 | 1.74** | **0** |
| `arxiv_2111.03309.pdf` | 80pp LaTeX math survey with existing outlines & links | 80 (80 / 0) | 18.37s | 28 | 24 -> 24 (+0) | 696 -> 701 (+5) | 0.0 | 0.0 | 7.85 | **0** |
| `arxiv_2310_06825.pdf` | 2-col ML paper, figures, bitmaps, existing outlines | 9 (9 / 0) | 14.38s | 7 | 8 -> 8 (+0) | 53 -> 53 (+0) | 0.0 | 0.0 | 8.98 | **0** |

\* `nasa_apollo_entry.pdf` pages are processed in the vector pipeline because PDF content streams wrap full-page scan XObjects plus an invisible `3 Tr` OCR layer; scan images themselves pass through `adapt_scan_or_diagram_pil` with `enhance_scan=True`.  
\** `min_est_cr = 1.74` occurs strictly on blank verso sheet backs (pages 2, 4, 8) that contain zero foreground text ink.

---

## 3. Observed Behavioral Checks

- **Hierarchy & Typography on Flat Monochrome Specs (`rfc2616.pdf`, `nist_fips197.pdf`)**:
  - `rfc2616.pdf` converted a flat black-and-white 114-page specification with zero navigation metadata into `279` multi-tier outlines and `77` clickable TOC/URI links, pairing muted warm gold title/underline styling and left accent bars on section headers while leaving running headers/footers untouched.
  - `nist_fips197.pdf` generated `54` outlines and `53` new calibrated TOC/URI/cross-ref links (`98` total) without corrupting tight `Bit Pattern | Character` tables or bold superscript math (`GF(2^8)`).
- **Complex Script & RTL Integrity (`loc_arabic.pdf`)**:
  - Preserved Arabic contextual forms (`Initial`, `Medial`, `Final`, `Alone`), stacked vowel diacritics, and Latin transliteration macrons/dots without `2 Tr` stroke clogging, extracting all `8` section outlines and keeping existing external links intact.
- **Scan Restoration & Offset-Calibrated TOC Links (`nasa_apollo_entry.pdf`)**:
  - Normalized uneven 1972 paper shading to `#16181D` (`max_bg_err = 1.0`, `max_glare_frac = 0.0`) with zero vector overlays (`pages_enhanced = 0`), while injecting `30` calibrated clickable TOC and List-of-Figures destinations aligned across front-matter offsets (e.g., printed page `1` -> PDF page `9`, printed page `2` -> PDF page `10`, printed page `22` -> PDF page `30`).
- **Non-Overwrite & Idempotency**:
  - Source outlines were preserved untouched (`outlines_added = 0`) on all three pre-bookmarked PDFs (`arxiv_2111.03309.pdf`, `arxiv_2310_06825.pdf`, `nist_sp800_115.pdf`).
  - Re-converting `rfc2616_dark.pdf` with `--enhance auto` skipped all `114` dark pages cleanly (`skipped_dark = 114`, `pages_enhanced = 0`, `outlines_added = 0`, `links_added = 0`).
  - Running `rfc2616.pdf` with `--enhance off` produced `pages_enhanced = 0`, `outlines_added = 0`, `links_added = 0`.

---

## 4. Test Document Sources & Licensing

| File ID | Document & Attribution | Source / License Status |
|---|---|---|
| `rfc2616.pdf` | R. Fielding, J. Gettys, J. Mogul, H. Frystyk, L. Masinter, P. Leach, T. Berners-Lee, *Hypertext Transfer Protocol -- HTTP/1.1*, IETF RFC 2616 (June 1999). Rendered from canonical RFC source (`tools.ietf.org` / IETF distribution). | Copyright (C) The Internet Society (1999); unlimited copying and distribution permitted by RFC 2616 notice (not public domain). |
| `nist_fips197.pdf` | National Institute of Standards and Technology, *Advanced Encryption Standard (AES)*, Federal Information Processing Standards Publication 197 (Nov 2001, updated withdrawal cover May 2023). | U.S. Federal Government Work — Public Domain (17 U.S.C. § 105). |
| `nist_sp800_115.pdf` | K. Scarfone, M. Souppaya, A. Cody, A. Orebaugh, *Technical Guide to Information Security Testing and Assessment*, NIST Special Publication 800-115 (Sep 2008). | U.S. Federal Government Work — Public Domain (17 U.S.C. § 105). |
| `loc_arabic.pdf` | Library of Congress, *ALA-LC Romanization Tables: Arabic* (2012 version). | U.S. Federal Government Work — Public Domain (17 U.S.C. § 105). |
| `nasa_apollo_entry.pdf` | C. A. Graves and J. C. Harpold, *Apollo Experience Report: Mission Planning for Apollo Entry*, NASA Technical Note D-6725 (March 1972). | U.S. Federal Government Work — Public Domain (17 U.S.C. § 105). |
| `arxiv_2111.03309.pdf` | Y. Li, W. Liu, L. Feng, *A survey on spectral conditions for some extremal graph problems*, `arXiv:2111.03309v2` (May 2022). | Licensed under `CC BY 4.0`. |
| `arxiv_2310_06825.pdf` | A. Q. Jiang et al., *Mistral 7B*, `arXiv:2310.06825v1` (Oct 2023). | Licensed under `CC BY 4.0`. |
