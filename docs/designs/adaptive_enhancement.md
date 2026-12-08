# Adaptive PDF Enhancement & Interactivity Design (`darkpdf`)

## 1. Objective
Upgrade `DarkModeConverter` (`darkpdf`) so plain, visually flat, static PDFs receive non-destructive typographic hierarchy (multi-tier heading colors, safe heading boldness, collision-checked accent rules, and scan border/contrast cleanup) plus viewer-portable native PDF interactivity (hierarchical `/Outlines` bookmarks, clickable Table of Contents links, clickable web URLs, and verified cross-reference links) — triggered **only** by an objective flatness/deficit gate and **never** overwriting existing colors, banners, bookmarks, or hyperlinks.

---

## 2. Explicit Scope, CLI Control, & Non-Overwrite Rules

1. **CLI & Constructor Control (`--enhance`)**:
   - Options: `auto` *(default)*, `always`, `off`.
   - `DarkModeConverter(..., enhance: str = "auto")`, validated in `__init__` (`ValueError` otherwise).
   - `cli.py` passes `enhance=args.enhance` to `DarkModeConverter` only (never to `DocxDarkModeConverter`).
   - `off`: skips `analyze_document_enhancement` completely (zero PDFium overhead on standard conversions).
   - `auto`: enables visual polish ONLY when the document flatness gate triggers; enables outline/link enrichment ONLY where outlines/links are missing.
   - `always`: forces visual heading polish on eligible non-dark vector pages even when sparse accent colors exist, while still obeying every non-overwrite guard below.
2. **Hard Non-Overwrite & Safety Invariants**:
   - **Never modify existing `/Outlines`**: Check `outlines_obj = pdf.Root.get("/Outlines")` -> if `isinstance(outlines_obj, pikepdf.Dictionary) and "/First" in outlines_obj`, skip outline creation (`outlines_added = 0`). If `/Outlines` is `Null` or malformed non-dict, remove it safely before `pdf.open_outline()`.
   - **Never overwrite existing `/Link` annotations**: Skip any candidate link whose rect overlaps any preexisting `/Link` rect OR any already-added new `/Link` rect on that page by `>= 15%` of candidate area (guarding `cand_area <= 1e-3`).
   - **Never recolor already-chromatic or hidden-white text runs**: In `_rewrite_instructions`, heading/link color overrides apply ONLY when `state.raw_fill` is neutral (`C_in < 0.032`, matching `colors.py:282`) AND dark/mid-tone (`L_in <= 0.68`, preserving hidden white-on-white anti-copy/spacer text kept invisible by `colors.py:339-344`) AND over a light original surface (`surf.orig_Y >= 0.35`, preserving dark banners and dark photo overlays).
   - **Never enhance already-dark pages or mutate `/PageMode`**: Pages with `analysis.is_already_dark == True` receive zero visual polish, zero vector rules, and zero link annotations (preserving re-run idempotency). Never force `pdf.Root.PageMode` so existing viewer panel preferences remain untouched.
   - **Never swap embedded fonts or emit PDF JavaScript**: Preserves subsetted `CIDFont` / Nastaliq / CJK glyph encodings and line metrics across all viewers.

---

## 3. Theme Multi-Tier Accent Palette (`darkpdf_core/colors.py`)

Extend `Theme` by appending 5 defaulted fields **after** `chroma_cap: float = 0.105` (preserving backwards compatibility for external `Theme(...)` callers) and specifying explicit values on all 4 `THEMES`. All colors satisfy `wcag_contrast >= 6.0` on `theme.bg` and `wcag_luminance <= 0.65` (well below `verify_pdf.py`'s `0.85` glare threshold). Critically, `sepia-night` uses warm amber/terracotta/olive-sage hues to preserve its low-blue-light guarantee:

| Field | Role | `warm-charcoal` | `sepia-night` | `midnight-slate` | `oled-soft` |
|---|---|---|---|---|---|
| `heading_h1` | Title (`0`) & `H1` (`1`) | `#E2BE74` | `#E4BD6C` | `#DFC07C` | `#DBB870` |
| `heading_h2` | Subsection (`2`) | `#7DB8E8` | `#D89C74` | `#7FC1EA` | `#7AB3E0` |
| `heading_h3` | Sub-heading (`3`) | `#94CBA8` | `#A7BF82` | `#96CBB8` | `#8EC2A0` |
| `link_ink` | Clickable URLs | `#72B8EA` | `#8BB8A2` | `#74C2F0` | `#6EB0DE` |
| `accent_rule` | Title/H1 accent rule/bar | `#7B6B4A` | `#7E6A47` | `#6F6854` | `#6E5F42` |

When resolving a heading or link ink color over a non-background mapped surface `surf.mapped_rgb`, enforce `ensure_contrast(accent, surf.mapped_rgb, 5.5, theme.primary_ink)` with an OKLab `L_ok` ceiling `<= 0.85` (via a `max_L: float = 0.94` optional parameter on `ensure_contrast` defaulted to `0.94` for backwards compatibility, passed as `0.85` for accents) so accents never exceed `Y_wcag = 0.85` glare.

---

## 4. Two-Pass Conversion & Document Structure Engine (`darkpdf_core/enhancer.py`)

### 4.1 Unified Pipeline Order in `DarkModeConverter.convert`
1. **Pass 1 (`_analyze_page` across all pages)**:
   Extend `PageAnalysis` with:
   - `has_styled_card_surface: bool` — `True` if the page contains `>= 1` non-white surface fill (`0.02 <= area / crop_area < 0.65`) that is either chromatic (`C_in >= 0.018` and `orig_Y < 0.92`) OR dark/mid-tone (`orig_Y < 0.72`). Track `W`/`W*`/`n` clip bboxes and `v`/`y` Bézier operators accurately inside `_analyze_page`, and apply the same `is_thin_ortho` / `is_vector_glyph_run` exclusions as `_rewrite_instructions`.
   - `existing_rule_bboxes: List[BBox]` — thin orthogonal filled rules (`is_thin_ortho`) and thin H/V stroked segments (`all_hv`, `page_lw <= 3.0`, `max(pw, ph) >= 12.0`), decomposing rectangles/segments into individual thin H/V edge rects inflated by `max(0.5, 0.5 * page_lw)` **before** `_intersect_bbox(..., crop)` so zero-thickness `m..l S` lines never collapse to zero area.
   - `existing_obstacle_bboxes: List[BBox]` — bounding boxes of Image XObjects, non-white filled surface fills (`area < 0.65 * crop_area`, `orig_Y < 0.92`), and non-rule curved/diagonal vector paths.
   - Cache `analyses = [self._analyze_page(p) for p in pdf.pages]` so Pass 2 reuses `analyses[idx]` without re-parsing streams.
2. **Enhancement Analysis Pass (`analyze_document_enhancement`)**:
   - Skips if `self.enhance == "off"` or all pages have `is_already_dark == True`.
   - Opens `pdfium.PdfDocument(str(input_path), password=password)` once (reused for any raster fallback pages, closed in `finally`). If PDFium cannot parse a malformed PDF, gracefully skips enhancement without breaking conversion.
   - Emits `ProgressUpdate("Analyzing layout", idx + 1, total_pages)` per page so `TerminalProgress` stays responsive.
   - Outputs `DocumentEnhancementPlan` (including resolved `draw_rule`/`rule_bbox` and `draw_underline` checked against `analyses[idx].existing_rule_bboxes`, `analyses[idx].existing_obstacle_bboxes`, and all other `TextLine.bbox`es).
3. **Pass 2 (Per-Page Conversion)**:
   - Converts each page via cached `analyses[idx]`.
   - On vector pages (`_convert_vector_page`), wraps `processed` instructions inside `q ... Q`, applies heading/link styling + safe faux-bold inside `_rewrite_instructions` (skipping `mode == "raster"`), and emits collision-free accent rules & URL underlines in clean identity page space after `Q`.
   - Appends new non-overlapping `/Link` annotations (`URI` and `GoTo`) to `page.Annots` on converted pages (on raster-fallback pages where `orig_rotate != 0`, skips `/Link` rect injection because `_convert_page_via_raster` resets `Rotate=0`).
4. **Document Outlines Pass**:
   - When `plan.apply_outlines` and `len(plan.outline_items) >= 2`, constructs `/Outlines` via `pdf.open_outline()` prior to `pdf.save(...)`.

### 4.2 Visual Coordinate Normalization (`/Rotate` Safe)
Define `_to_visual_bbox(bbox, crop, rotate)` and `_from_visual_bbox(vbox, crop, rotate)` for `rotate = int(page.get("/Rotate", 0)) % 360`:
- `0°`: `(vx0, vy0, vx1, vy1) = (x0 - cx0, y0 - cy0, x1 - cx0, y1 - cy0)` (origin at bottom-left, width `W = cx1 - cx0`, height `H = cy1 - cy0`).
- `90°` CW: visual width `W = cy1 - cy0`, visual height `H = cx1 - cx0`; `vx = y - cy0`, `vy = cx1 - x` (normalized via `min/max`).
- `180°`: `vx = cx1 - x`, `vy = cy1 - y`.
- `270°` CW: `vx = cy1 - y`, `vy = x - cx0`.
All line clustering, column detection, running-HF bounds, `gap_above`, and rule offsets run in **visual coordinates** `(0..W, 0..H)`, then rules map back to PDF user space via `_from_visual_bbox`.

### 4.3 Verified PDFium Extraction & Memory-Bounded `TextLine`
On each non-dark page `p_idx` (wrapping `f_page`, `tp`, `weblinks` in per-page `try...finally` `close()`):
1. **Verified C-API Signatures**:
   - `FPDFText_GetCharBox(tp, ci, byref(l), byref(r), byref(b), byref(t))` -> `(l.value, b.value, r.value, t.value)`.
   - `FPDFLink_GetRect(links, li, ri, byref(l), byref(t), byref(r), byref(b))` -> `(l.value, b.value, r.value, t.value)`.
   - `FPDFLink_GetURL(links, li, url_buf, 2048)` -> UTF-16LE decoded from `bytes(url_buf)[: ulen * 2]`.
   - `tobj = FPDFText_GetTextObject(tp, ci)`; **null-check** `if tobj:` before `FPDFTextObj_GetTextRenderMode(tobj)` (NOT `FPDFPageObj_GetTextRenderMode`), `FPDFText_GetMatrix(tp, ci, &fmat)` (scaling raw `FPDFText_GetFontSize` across `Tm`/`cm`/scaled `Form`s), `FPDFText_GetFillColor`, and `FPDFPageObj_GetBounds(...)`.
2. **Fast Color Neutrality & Hue Binning**:
   - Maintain a per-document `_color_bin_cache: Dict[Tuple[int, int, int], Tuple[bool, Optional[int]]]` keyed by `(r8, g8, b8)`.
   - On cache miss: `is_neutral = (C_in < 0.032)`; if chromatic, `hue_bin = int(((h_rad + math.pi) / (2.0 * math.pi)) * 12.0) % 12`.
3. **`TextLine` Data Model**:
```python
@dataclass
class TextLine:
    page_idx: int
    text: str
    raw_char_indices: Tuple[int, ...]  # 1:1 with characters in text (-1 for synthetic space)
    bbox: BBox                         # PDF user space
    v_bbox: BBox                       # Visual display space
    v_baseline_y: float
    font_size: float
    is_bold: bool
    is_ocr: bool
    is_neutral: bool
    unicode_ok: bool
    is_rtl: bool
    is_complex_script: bool
    is_double_strike: bool = False
    is_running_hf: bool = False
    in_table_row: bool = False
    col_id: str = "0"
    col_width: float = 0.0
```
4. **Nastaliq & BiDi-Safe Visual Line Clustering**:
   - Skip `FPDFText_IsGenerated` newlines; collect non-generated char samples `(ci, ch, v_bbox, v_ox, v_oy, fs, rm, is_bold, is_neutral, has_uerr)` on the page.
   - **Baseline band clustering**: cluster characters into horizontal visual bands by vertical overlap (`overlap_y >= 0.25 * min_h`) OR baseline proximity (`|v_oy - band_y| <= (0.65 if is_rtl_script_char(ch) else 0.48) * max_fs`, ignoring `Mn`/`Me` diacritic mark vertical excursions).
   - **Horizontal splitting**: sort characters inside each baseline band by `v_bbox[0]` (`vx0`) ascending and start a new `TextLine` whenever `cur_vx0 - prev_vx1 > 2.2 * max_fs` OR a vertical table rule (`existing_rule_bboxes` with `h >= 12 pt`, `w <= 6 pt`) sits horizontally between `prev_vx1 - 2 pt` and `cur_vx0 + 2 pt` at `band_y` (preventing adjacent bordered table cells from merging). Reconstruct `line.text` by ordering indices inside each horizontally-isolated chunk in PDFium `ci` reading order (`sorted(chunk, key=lambda s: s[0])`), inserting `' '` when symmetric `h_gap > 0.40 * max(fs, 5.0)` between consecutive non-whitespace chars.
   - **Line `is_bold` & `is_neutral`**: `is_bold` if weighted majority of non-ws chars have `(FPDFText_GetFontWeight >= 600)` OR `(font_flags & (1 << 18))` OR any bold token (`bold`, `semibold`, `demi`, `heavy`, `black`, `bx`) in `font_name.lower()` OR `rm in (1, 2)`. `is_neutral` if `>= 70%` of visible non-ws chars have `C_in < 0.032`.
   - **Double-Strike Deduplication**: Before discarding page char data, if two lines on a page have identical normalized `text` and `IoU(v_bbox_a, v_bbox_b) >= 0.65` with center offset `<= 2.0 pt`, merge them into one line with `is_bold = True` and `is_double_strike = True`!
   - **`unicode_ok` Sanity**: Strip isolated leading PUA bullet characters (`0xE000..0xF8FF`) when computing clean title text. Set `unicode_ok = False` if any remaining non-ws char triggers `FPDFText_HasUnicodeMapError`, is `\ufffd`, is control (`ord(c) < 0x20` or `0x7F <= ord(c) <= 0x9F`, explicitly **exempting** `Cf` formatting chars like ZWNJ/ZWJ/LRM/RLM `\u200c..\u200f`), or mixes conflicting non-Latin/non-Common scripts inside the same whitespace-delimited token (e.g., Arabic/Urdu mixed with Tagbanwa/Runic/Syllabics inside one word).
   - **Release page char buffers** at the end of page extraction (retaining only compact `char_vboxes` temporarily on pages with cross-ref hits, cleared once cross-refs are resolved!).

### 4.4 Column Segmentation, Running H/F, Table Guard, & Heading Tiering
1. **Running Header/Footer Filter**:
   - Normalize `text` with `re.sub(r"\d+", "#", text).strip()` (multi-digit collapse so `Page 1`, `Page 10`, `Page 100` match!).
   - Any line inside the top `11%` or bottom `11%` of visual page height whose normalized text appears on `>= max(3, int(0.35 * num_non_dark_pages))` distinct pages within `±8 pt` `v_baseline_y` (or matches alternating odd/even parity `>= max(3, int(0.25 * num_non_dark_pages))`) is marked `is_running_hf = True`.
2. **Column Detection & Table-Row Guard**:
   - Build X-projection histogram (1pt bins) over body-sized non-HF lines on each page; interior X gaps `>= 14 pt` spanning `>= 40%` of body lines split the page into columns `[(col_x0, col_x1), ...]` only when each side contains `>= 3` multi-char (`len >= 12`) lines (preventing TOC trailing page numbers from creating spurious columns); else single column `[(0, W)]`. Lines spanning `>= 65%` across multiple columns get `col_id = "span"`, `col_width = W`.
   - Group non-HF lines by `v_baseline_y` (`±4 pt`). Mark `in_table_row = True` if `>= 3` separated spans share that baseline OR `2` spans share that baseline on a single-column page where spans sit inside `existing_rule_bboxes` or one span is `< 0.25 * W` numeric/short cell text, OR on pages with `>= 4` horizontal rules (`w >= 40 pt`, `h <= 6 pt`) where a line is tightly framed both above and below (`<= 18 pt` clearance) by full-span horizontal rules covering its X extent.
3. **Document `body_fs` & `median_leading`**:
   - `body_fs` = character-weighted median `font_size` over visible (or OCR if `total_visible_chars == 0`) lines with `fs >= 5.0`, `not is_running_hf`, and `not in_table_row` (fallback `11.0`).
   - `median_leading` = median `(prev.v_baseline_y - cur.v_baseline_y) / prev.font_size` for consecutive same-column lines where `0.9 <= ratio <= 2.0` (fallback `1.20`).
4. **Wrapped Heading Merging (Runs BEFORE Candidate Filtering)**:
   - Merge consecutive same-column, non-HF, non-table lines if `abs(round(a.font_size, 1) - round(b.font_size, 1)) <= 0.3`, `a.is_bold == b.is_bold`, `a.is_ocr == b.is_ocr`, `(a.v_bbox[1] - b.v_bbox[3]) <= 0.60 * a.font_size` (visual edge-to-edge gap), X alignment matches (`|a.x0 - b.x0| <= 12` or `|a.cx - b.cx| <= 14` or `|a.x1 - b.x1| <= 12`), no horizontal rule (`horiz_rules`) separates their baselines across their X span, and combined `len <= 160`.
5. **Heading Candidate Classification & Tiering**:
   - Exclude TOC entry rows detected on TOC pages (`toc_entry_line_ids`), dot/underscore/dash leader rows (`\.{4,}|_{4,}|-{4,}`), inline key-value metadata lines (`Document ID: ...`, `Date: ...`, colons at `r < 1.25`), `is_running_hf`, `in_table_row`, vertical labels (`(vx1 - vx0) < (vy1 - vy0) * 0.8` when `len >= 3`), non-alphabetic/numeric KPIs (`not any(c.isalpha() for c in text)`), captions (`^(?:Figure|Fig\.|Table|Chart|Diagram|Source|Note)\s*(?:\d+[:.\-\s]|[:.\-])`), `len < 3` (when `unicode_ok`) or `len > 140`, word count `> 16`, trailing sentence punctuation (`.`, `,`, `;`, `۔`, `。`) unless `r >= 1.35` or explicit heading prefix (plus numbered prose sentences ending in `.`/`,`/`;`/`۔`/`。` with `>= 6` words or interior sentence periods at `r < 1.15`).
   - Normalize `NFKC` before prefix regexes.
   - `gap_above_ok`: `True` iff first non-HF line in column (AND (`r >= 1.12` or `is_bold` or explicit prefix)) OR `(prev.v_baseline_y - cur.v_baseline_y) >= max(1.38 * cur.font_size, (median_leading + 0.18) * cur.font_size)` OR `(prev.v_bbox[1] - cur.v_bbox[3]) >= 0.45 * cur.font_size`.
   - For `is_ocr == True` (`3 Tr`), enforce stricter guards: require `>= 4` alpha characters and explicit hierarchy (`r >= 1.45`, OR `r >= 1.15` with explicit prefix, OR all-caps `<= 8` words, OR explicit prefix with `gap_above_ok` and `len <= 70`).
   - Otherwise qualifies as heading if:
     - `r = fs / body_fs >= 1.25` (clear size jump), OR
     - `1.10 <= r < 1.25` AND `gap_above_ok`, OR
     - `0.96 <= r < 1.10` AND `gap_above_ok` AND `(width <= 0.78 * col_width or word_count <= 9)` AND (`is_bold` followed by non-bold body, OR `is_all_caps` with `>= 4` alpha chars, OR structural prefix: `^\d+(?:\.\d+){1,3}\.?\s+[A-Za-z\u0600-\u06FF\u0900-\u0D7F\u4E00-\u9FFF]` or `^\d+\.\s+[A-Z\u0600-\u06FF\u0900-\u0D7F\u4E00-\u9FFF]` or `^(?:Chapter|Section|Part|Appendix|Unit|Lesson|Module|Abstract|Introduction|Conclusion|References|Bibliography|Table of Contents|Contents)\b` or Roman `^[IVXLC]+\.\s+\S` or `^(?:باب|فصل|سبق|حصہ|موضوع|عنوان|فہرست)\b`).
   - **Tier Ranking**: Sort distinct `(round(fs, 1), is_bold if r < 1.15 else True)` clusters descending (so equal-size headings across mixed scripts/fonts remain in the same tier unless near body size):
     - Promote largest cluster on `page_idx == 0` with `r >= 1.45` to `tier = 0` ONLY if it has a single occurrence on page 0 and does not repeat on other pages.
     - Map remaining clusters into `tier = 1, 2, 3` (clamping deeper sizes to `3`; enforcing minimum `tier = 2` for `^\d+\.\d+\s` and `tier = 3` for `^\d+\.\d+\.\d+`).

### 4.5 Unambiguous "Ugly / Flat PDF Threat" Decision Gate (`auto` mode)
- **`apply_visual_polish`** (`True` in `auto` iff ALL hold):
  1. Substantial vector text: `total_visible_chars >= 120`, `total_visible_chars > total_ocr_chars`, and at least 1 non-dark vector page with `max_single_img_coverage < 0.70` (prevents triggering on `0 Tr`-behind-scan PDFs).
  2. Color monotony: `neutral_chars / max(1, total_visible_chars) >= 0.975`, at most `1` hue bucket reaches `>= 0.5%` of visible chars, and `< 15%` of detected non-OCR headings are already chromatic (`chromatic_headings_frac < 0.15`).
  3. Surface flatness: `pages_with_styled_cards / max(1, non_dark_vector_pages) < 0.50`.
  4. Visual hierarchy deficit: `len(non_ocr_headings) >= 1` AND (`(sum(not h.is_bold for h in non_ocr_headings) / len(non_ocr_headings)) >= 0.50` OR `(median_heading_fs / body_fs) < 1.35` OR `neutral_chars / total_visible_chars >= 0.98`).
- Per-page visual guard: in both `auto` and `always`, apply visual styling on page `p_idx` ONLY when `not analysis.is_already_dark` and `analysis.max_single_img_coverage < 0.70` and `page_visible_chars > page_ocr_chars`.
- **`apply_outlines`**: `True` iff `enhance != "off"` and no valid `/Outlines` exists and `len([h for h in headings if h.unicode_ok]) >= 2`.
- **`apply_links`**: `True` iff `enhance != "off"`.

### 4.6 Safe Faux-Bold & Collision-Checked Accent Rules
- `needs_faux_bold = True` iff `tier in (0, 1, 2)` and `not is_bold` and `not is_double_strike` and `not is_ocr` and `font_size >= 11.5` and `unicode_ok` and `not is_complex_script` (`is_complex_script` covers Arabic/Urdu/Syriac/Thaana `0x0600..0x07BF`, `0xFB50..0xFEFF`, Indic `0x0900..0x0DFF`, and dense CJK `0x4E00..0x9FFF`, `0xAC00..0xD7AF` so delicate calligraphic strokes and dense ideographs stay crisp).
- **Accent Rules** (non-OCR headings on vector pages, `tier in (0, 1)`):
  - `tier == 0`: `"underline"` in visual space `(vx0, vy0 - 3.5, min(vx1 + 10.0, W - 8.0), vy0 - 2.3)` (`1.2pt` thickness).
  - `tier == 1`: `"right_bar"` if `is_rtl` (`(vx1 + 4.5, vy0 - 1.0, vx1 + 6.9, vy1 + 1.0)`) else `"left_bar"` (`(vx0 - 6.9, vy0 - 1.0, vx0 - 4.5, vy1 + 1.0)`); fallback `"underline"` if margin `< 8 pt`.
  - **Strict Collision Gate**: Map candidate visual rule rect to PDF user space via `_from_visual_bbox`, pad by `2.0 pt`, and **reject** (`draw_rule = None`) if outside `CropBox` (4pt margin) OR overlapping ANY other `TextLine.bbox`, `existing_rule_bboxes`, or `existing_obstacle_bboxes`.

---

## 5. Interactive Links & `/Outlines` Pipeline

1. **Web URLs / Emails**:
   - Normalize `www.` -> `https://www.`, validate scheme (`http://`, `https://`, `mailto:`), percent-encode non-ASCII URI characters cleanly before `pikepdf.String`.
   - Merge per-character rects returned by `FPDFLink_CountRects` into one continuous rect per visual line (clustering by vertical overlap `>= -1.0` or baseline center proximity, and horizontal gap `<= max(10.0, 0.9 * vh)`).
   - Use `FPDFLink_GetTextRange` + `FPDFText_GetTextObject` / `FPDFPageObj_GetBounds`: set `tint_run = True` ONLY when the URL spans one merged line rect matching the text object width (`abs(obj_w - rect_w) <= 8.0`); otherwise `tint_run = False` and set `draw_underline = True` (`0.6pt` `link_ink` underline `1.0..1.6pt` below `rect`, collision-checked against `TextLine`, `existing_rule_bboxes`, and `existing_obstacle_bboxes`, emitted via `re f`).
2. **Table of Contents (TOC) Links**:
   - Identify candidate TOC pages (`p_idx < min(15, N)`) containing an exact normalized heading in `{"contents", "table of contents", "فہرست"}` OR `>= 4` same-baseline TOC lines.
   - **Reassemble split TOC lines**: Group `TextLine`s on each candidate page by `v_baseline_y` (`±4.0 pt`) sorted by `vx0` so dotless right-aligned TOC page numbers (`"1. Introduction"` + `"5"`) join into one candidate row `(title_text, pno_int, union_bbox)`.
   - **Calibrate Offset**: Match normalized multi-char TOC titles against document `HeadingInfo` (`token_jaccard >= 0.70` or normalized substring for `len >= 8`). Require `>= 2` agreeing matches for `offset = heading.page_idx - (pno - 1)`, OR for single-match/no-heading TOCs allow `offset = 0` ONLY when `target_idx = pno - 1 != toc_p_idx` and `>= 2` distinct non-stopword tokens (`len >= 4`) or exact phrase from `title_text` appear on `target_idx`.
   - Emit GoTo `/Link` (`Dest=[target_page.obj, Name.XYZ, None, target_top, None]`) if `rot == 0` (else `[target_page.obj, Name.Fit]`).
3. **Unique Cross-Reference Links**:
   - Register headings with explicit `(prefix_family, id_token)` where `prefix_family in {"section", "chapter", "appendix", "part"}` (multi-segment `X.Y` registers under `"section"` and `"numbered"`), keeping ONLY keys that appear **once** globally (never bare single `"1"`/`"A"` across mismatched prefixes).
   - On non-TOC, non-heading lines where `char_vboxes` were retained for regex hits (`re.finditer(r"\b(Section|Sec\.|Chapter|Ch\.|Appendix|Part)\s+([A-Z0-9]+(?:\.[0-9]+)*)\b", line.text)`), map `(match.start(), match.end())` via `line.raw_char_indices` -> exact `FPDFText_GetCharBox` union rect! Emit GoTo `/Link` (`target_page_idx != line.page_idx`, `tint_run=False`, `draw_underline=False`).
4. **Hierarchical `/Outlines`**:
   - Filter `headings` to `unicode_ok == True`. Keep `tier 0` and `tier 1` at root level (`outline.root`) so a single Title never collapses an entire book under one node; nest `tier 2` under `tier 1` and `tier 3` under `tier 2`; set `is_closed = (tier >= 2 and min_tier <= 1)` so flat docs starting at `tier 2` open expanded! Use `destination=page_idx, page_location=pikepdf.PageLocation.XYZ, top=top_y` (`None` on `rot in (90, 270)` with `PageLocation.Fit`).

---

## 6. Scanned & OCR-Layered Image Polish (`darkpdf_core/images.py`)

Keep `images.py` independent of layout/text concepts (`enhance_scan: bool = False` on `adapt_scan_or_diagram_pil` and `_get_or_adapt_image`, passed `True` only when `self.enhance != "off"` and NOT inside `_convert_page_via_raster` vector-fallback pages):
1. **Scanner Dark-Margin Classification Fix (`classify_pil_image`)**:
   - Before rejecting `border_luma < 0.22` as `"already_dark"` or `"photo"`, inspect the inner `12%..88%` crop (`interior`): if `border_luma < 0.25` AND `interior` has `white_frac >= 0.50` and `unique_q <= 180` (black scanner lid framing white paper!), classify as `"scan_or_diagram"`.
2. **Execution Order inside `adapt_scan_or_diagram_pil`** (all bounded to 256-row strips / C LUTs):
   - **Step A (`_clean_scan_dark_margins`, when `enhance_scan=True`)**: Check outer `3.5%` edge strips independently on the `320px` sample. Only for an edge whose outer strip has `median_luma < 0.28` AND adjacent `4%..10%` band has `median_luma > 0.72` (`sat < 0.14`), replace dark pixels (`luma < 0.35`) ONLY inside that outer `3.5%` strip with the measured adjacent paper RGB (feathered cleanly across the `3.0%..3.5%` boundary in 256-row strips — never entering `> 3.5%` page margins, preserving ornate book frames!).
   - **Step B (`_normalize_scan_paper_rgb`)**: Existing strip-chunked illumination smoothing.
   - **Step C (`_boost_faded_scan_contrast`, when `enhance_scan=True`)**: Measure on `320px` sample excluding outer `4%` margins: require `paper_p85 >= 0.72`, `sat_p92 < 0.14` (protects colored illustrations), `dark_frac = mean(luma < 0.50) >= 0.015`, and washed-out ink `0.18 <= ink_p02 <= 0.42`. Anchor at `paper_p85 -> 0.95` with `gain = min(1.60, (0.95 - 0.04) / max(0.25, paper_p85 - ink_p02 + 0.03))` and apply via a **256-entry C-speed `PIL.Image.point()`** table (`out = clamp(0.95 - gain * (paper_p85 - x), 0, 1)`) BEFORE `_build_pil_lut`!

---

## 7. Vector Stream Rewriter Mechanics (`darkpdf_core/converter.py`)

1. **`_convert_vector_page`**:
   - Inject `theme.bg` backdrop rect over `union_box`.
   - Wrap `processed` + `extra_q` in `q ... Q` so page-space rules emitted afterwards execute with identity CTM and unclipped state.
   - Emit collision-checked heading `draw_rule` rects (`<accent_rule> rg <x> <y> <w> <h> re f`) and URL `draw_underline` rects (`<link_ink> rg <x> <y> <w> <h> re f`) inside `q ... Q`.
2. **`_rewrite_instructions` Heading & Faux-Bold Handling**:
   - Track active font `/Subtype` (`active_font_is_type3`) on `Tf`.
   - On `Tj`/`TJ`/`'`/`"`: when `page_enhance_plan` is active, `state.tr != 3`, `state.raw_fill` is neutral (`C_in < 0.032`) with `L_in <= 0.68`, and `surf.orig_Y >= 0.35`:
     - Match `(ax, ay)` against `page_enhance_plan.headings` (and standalone `tint_run` URLs). Heading color takes precedence over link tint if overlapping.
     - Compute `mapped` via `ensure_contrast(tier_accent, surf.mapped_rgb, 5.5, self.theme.primary_ink, max_L=0.85)`.
     - Apply `2 Tr` faux-bold ONLY when `heading.needs_faux_bold`, `state.tr == 0`, `active_stroke_pat is None`, and `not active_font_is_type3`:
       - Compute `tm_ctm_scale = 0.5 * (hypot(tm_ctm[0], tm_ctm[1]) + hypot(tm_ctm[2], tm_ctm[3]))`, guard `scale = max(tm_ctm_scale, 1e-4)`, emit `target_lw / scale w`, `mapped RG`, `2 Tr`, emit text operator, then restore `state.tr Tr` and `state.line_width w` and set `state.emitted_RG = (r, g, b)` (so subsequent stroked paths automatically re-emit `mapped_stroke` via `emit_RG_if_needed`!).
   - **`_form_cache` isolation**: When `form_bbox` intersects any enhancement target on `page_idx`, append `f"_p{page_idx}_{round(eff_ctm[4], 1)}_{round(eff_ctm[5], 1)}"` to `ctx_key` so page-specific styling never leaks across shared Form XObjects.
3. **Stats & CLI Summary**:
   - `DarkModeConverter.convert` returns existing keys plus `"pages_enhanced"`, `"outlines_added"`, `"links_added"`.
   - `cli.py` adds `--enhance {auto,always,off}` and appends `enhanced=..., bookmarks=..., links=...` to `[ok]` when non-zero.

---

## 8. Verification Plan (`tests/test_enhancement.py` + `tests/verify_pdf.py`)
- Flat monochrome vector PDF (`auto` triggers): H1/H2/H3 distinct colors, `2 Tr` faux-bold on Latin headings (and skipped on Arabic/Urdu complex scripts), collision-checked accent rules (skipped when colliding with text/images/rules), web URL `/Link` + underline, calibrated TOC `/Link` (with front-matter offset and dotless row), unique cross-ref `/Link`, and hierarchical `/Outlines` verified via `pypdfium2` `get_toc()` + `audit_pdf_pixels`.
- Already-styled multi-color PDF + existing `/Outlines` + existing `/Link`: verifies `apply_visual_polish == False`, zero overwrites.
- Multi-column 2-col academic paper + 2-col/3-col tables + `/Rotate 90`/`270` + negative `CropBox` + Form XObject reuse.
- Multi-script RTL Urdu/Arabic (including broken-`ToUnicode` `CIDFont` skipping corrupted bookmarks while styling visually without clogging strokes).
- OCR-layered scanned PDF (`3 Tr`) + dark-margin faded scan: verifies `/Outlines` & `/Link` added cleanly, black scanner edge cleaned (`audit_pdf_pixels` passes), faded ink lifted cleanly.
- Idempotency on converted dark PDF (`skipped_dark == pages`, zero duplicate rules/links/outlines).
