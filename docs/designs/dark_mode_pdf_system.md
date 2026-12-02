# Dark Mode PDF Conversion System Design (`darkpdf`)

## 1. Goal and Requirements
1. Convert a 67-page Urdu Nastaliq + Arabic + English study PDF into a low-strain, high-legibility dark-mode PDF.
2. Provide a repeatable, unified system (`darkpdf`) in this workspace so any future PDF (vector or scanned, single or batch) can be converted cleanly via CLI or desktop file picker.

## 2. Observed Source PDF Pitfalls
Direct inspection of real-world Word/`pdf-lib` Urdu study PDFs identified five failure modes:

1. **Broken Urdu Text Extraction (`CIDFont` ToUnicode Maps)**: `pdftotext` outputs garbled Urdu characters because Word-embedded `CIDFont`s map Nastaliq ligatures without complete ToUnicode tables. Re-typesetting extracted text is rejected; vector glyph streams and embedded fonts must be preserved intact.
2. **Halation & Chromostereopsis**: Pure `#FFFFFF` on `#000000` (21:1) blurs fine Urdu Nastaliq strokes and diacritics; pure `#FF0000` (142 uses) causes optical edge vibration on dark surfaces; dark navy headings (`#002060`, `#003366`, `#1F3A5F`) drop to ~1.2:1 contrast unless shifted in lightness while keeping hue.
3. **Table Gridlines as Thin Filled Rectangles + `2 Tr` Faux Bold**: Table borders across pages 3–10 and 55 are `0.48–0.64 pt` filled `#000000 rg` rectangles (`h f*` / `h f`), whereas bold headings (`200` uses) use `2 Tr` with `0.000 RG` and `0.125 w`. Text strokes (`Tr in {1,2,5,6}`) must follow ink color, while orthogonal geometric rules/borders outside `BT...ET` must map to muted slate borders.
4. **Dark Banner with Outlined Vector-Path Text & Logo (Page 2)**: A `#1B2A4A` banner holds vector-path `#FFFFFF` and `#FFFF00` text (`m l c ... f`) plus a 200×200 JPEG badge (`Obj 71`).
5. **Watermark White-Ring Halo (`Obj 336` + `SMask 406`)**: Drawn on top of every page at `ca = 0.1`. Inside the `SMask`, background pixels are `[255, 255, 255]`, creating a cloudy bright ring over dark backgrounds and dimming text underneath.

## 3. Simplified Unified Architecture
Reconciling simplicity with full PDF coverage yields a **single `pikepdf` (`libqpdf`) pipeline** (no duplicate `reportlab` PDF writer, no `opencv` dependency), preserving embedded fonts, bookmarks (`/Outlines`), links, page geometry, and `3 Tr` OCR layers:

```text
Input PDF ──► pikepdf Page Inspector (per page)
                 │
                 ├──► Already-Dark Guard ──► Pass through unchanged
                 │
                 ├──► Vector / Single-Image Scan ──► Vector Stream Rewriter (converter.py)
                 │       • Clones/normalizes page CropBox + q/Q balance + background rect
                 │       • Full graphics state stack (CTM, clip bbox, cs/CS, deferred colors, Tr)
                 │       • Z-ordered painted surface stack for container occlusion & white-text checks
                 │       • Paint-time color resolution via centralized OKLab mapper (colors.py)
                 │       • Image XObject classifier/adapter (images.py) + Form XObject clone-on-context
                 │
                 └──► Explicit `--mode raster` or Unsupported Complex Page
                         • Render page via pdftoppm ──► adapt via images.py ──► embed into pikepdf page
```

### 3.1 Workspace Layout
- `pyproject.toml` + `.venv/` — Python 3.12 environment (`pikepdf`, `numpy`, `pillow`).
- `darkpdf_core/`
  - `colors.py` — exact sRGB/WCAG/OKLab transforms, gamut binary search, contrast repair loop, theme definitions, and vectorized `(N, 3)` mapper.
  - `images.py` — watermark classification/halo-free ink extraction, diagram/scan vs photo classification, `Pillow` illumination smoothing, and `float32` 3D LUT (33³ trilinear) OKLab tone mapping.
  - `converter.py` — single `pikepdf` processor: already-dark guard, graphics state & clip-stack tracker, Z-ordered surface stack, paint-time color resolution, color-space normalization, `Form XObject` recursion with clone-on-context, and `pdftoppm` fallback embedding.
- `darkpdf.py` — CLI (`single`, `batch/glob`, `--theme`, `--mode`, `--watermarks`, `--dpi`, `--out`, `--out-dir`, `--force`).
- `darkpdf` — executable shell launcher using `.venv`; with zero arguments on a desktop session (`DISPLAY` or `WAYLAND_DISPLAY` + `zenity`), opens a single `zenity --file-selection` picker and converts using `warm-charcoal`; prints `--help` in headless shells.
- `tests/verify_pdf.py` — automated pixel-audit, contrast verification, contact-sheet generator, and synthetic edge-case regression suite (dev QA only, separate from runtime package).
- `README.md` — concise user guide.

## 4. Exact Color Scales, Math, and Themes (`colors.py`)

### 4.1 Explicit Color Scales
Every rule specifies its exact scale:
- `Y_wcag(rgb)`: WCAG 2.x linear relative luminance `0.2126*R_lin + 0.7152*G_lin + 0.0722*B_lin` (`c_lin = c/12.92` if `c <= 0.04045` else `((c+0.055)/1.055)^2.4`).
- `wcag_contrast(c1, c2)`: `(max(Y1, Y2) + 0.05) / (min(Y1, Y2) + 0.05)`.
- `(L_ok, a_ok, b_ok)`: Björn Ottosson D65 OKLab; `C_ok = hypot(a_ok, b_ok)`, `h_ok = atan2(b_ok, a_ok)`.

### 4.2 Gamut Mapping & Contrast Repair
1. **Chroma-Preserving Gamut Map**: Given `(L_ok, C_ok, h_ok)`, if linear sRGB falls outside `[0, 1]^3`, binary-search `c in [0, C_ok]` (16 steps) at fixed `(L_ok, h_ok)` until all linear channels fit `[0, 1]`, then encode to sRGB.
2. **Contrast Repair Loop**: Given mapped `fg_rgb`, underlying `surf_rgb`, and target contrast `min_cr`:
   - If `wcag_contrast(fg_rgb, surf_rgb) >= min_cr`, return `fg_rgb`.
   - Binary-search `L_ok` upward toward `0.94` (14 steps, gamut-mapping at fixed `h_ok` each step) until `wcag_contrast >= min_cr`. If unreachable while keeping chroma, blend linearly toward `theme.primary_ink` until `wcag_contrast >= min_cr`.

### 4.3 Complete Theme Definitions (`Theme` dataclass)
| Field | `warm-charcoal` (default) | `sepia-night` | `midnight-slate` | `oled-soft` |
|---|---|---|---|---|
| `bg` | `#16181D` | `#1A1714` | `#12161F` | `#0B0C0E` |
| `primary_ink` | `#E6E0D4` | `#E7DEC8` | `#E2E7F0` | `#DFD9CE` |
| `secondary_ink` | `#C8C2B6` | `#C9BEA6` | `#C0C8D6` | `#BDB7AC` |
| `muted_ink` | `#9CA3B0` | `#A49985` | `#949EB0` | `#918D86` |
| `surface_card` | `#22262E` | `#26221D` | `#1C2230` | `#16181D` |
| `surface_tinted_L` (`L_ok`) | `0.285` | `0.285` | `0.275` | `0.245` |
| `border` | `#3F4654` | `#453E36` | `#384256` | `#333842` |
| `watermark_tint` | `#6E7787` | `#7A7063` | `#65728A` | `#5B616E` |

### 4.4 Color Role Remapping Rules
1. **Neutral vs Chromatic**: `is_neutral = (C_ok < 0.032)`.
2. **Text & Non-Rule Ink** (`BT...ET` with `Tr != 3`, outlined vector glyphs, small shapes):
   - Neutral dark (`Y_wcag <= 0.15`): linear OKLab lerp from `primary_ink` (`Y=0`) to `muted_ink` (`Y=0.15`).
   - Neutral mid (`0.15 < Y_wcag <= 0.55`): map to `muted_ink` and enforce `>= 6.0:1` against underlying mapped surface.
   - Neutral light (`Y_wcag > 0.55`): if underlying *original* surface at element anchor had `Y_orig < 0.35` (dark banner or dark image), map toward `primary_ink` (clamped `Y_wcag <= 0.78`, `>= 7.0:1` vs mapped container); else (white-on-white hidden spacer/OCR text), map to `theme.bg` so it stays hidden.
   - Chromatic (`C_ok >= 0.032`): if inside dark original container (`Y_orig < 0.35`) and already bright (`L_ok >= 0.72`), preserve hue, clamp `C_ok <= 0.13`, `L_ok in [0.76, 0.88]`, and ensure `>= 6.0:1` vs mapped container (e.g. `#FFFF00` -> `#E8C86E`). Otherwise (colored text originally on white paper), set `L_ok = clamp(0.75 + 0.12 * (0.55 - L_ok), 0.71, 0.80)`, `C_ok = min(C_ok, 0.115)`, gamut-map, and run contrast repair (`>= 6.0:1` vs underlying mapped surface). This shifts `#FF0000` -> soft coral (zero chromostereopsis) and dark navy `#002060` -> luminous cerulean.
3. **Filled Surfaces** (non-text filled paths with clipped page-space `area >= 400 pt²`):
   - Page background (`area >= 0.65 * crop_area` and `Y_wcag > 0.80`): omit fill (underlying injected `theme.bg` serves as canvas) and record `theme.bg` on `surface_stack`.
   - Already-dark container (`Y_wcag < 0.10`, e.g., `#1B2A4A` banner `Y=0.024`): keep dark (`L_ok` clamped to `[0.22, 0.30]`, `C_ok <= 0.09`) and push `(clipped_bbox, mapped_rgb, orig_Y)` onto `surface_stack`.
   - Light surface (`Y_wcag >= 0.55`, e.g., `#D9E2F3` or `#EDEDED`): neutral -> `theme.surface_card`; chromatic -> `(L_ok = theme.surface_tinted_L, C_ok = min(C_ok, 0.055), h_ok)` + gamut-map. Push onto `surface_stack` (occludes earlier dark containers).
   - Mid-tone fill (`0.10 <= Y_wcag < 0.55`): compress `L_ok` into `[0.24, 0.36]`, `C_ok <= 0.08`, push onto `surface_stack`.
4. **Thin Rules & Table Borders** (outside `BT...ET`, non-curved `S`/`s` strokes with `length >= 12 pt`, OR filled 4-vertex orthogonal rectangles in page space with `min(w, h) <= 2.5 pt` and `max(w, h) >= 12.0 pt`):
   - Neutral dark (`is_neutral and Y_wcag < 0.30`) -> `theme.border`.
   - Chromatic rules (e.g., gold `#C9A34E` / `#8A6D1F`) -> muted accent (`L_ok in [0.64, 0.74]`, `C_ok <= 0.10`, gamut-mapped).

## 5. PDF Stream, Color Space, & XObject Mechanics (`converter.py`)

1. **Already-Dark Guard**: Before modifying a page, check if its first large fill covering `>= 65%` of `CropBox` has `Y_wcag < 0.10`, or if a full-page raster image (`>= 70%` of `CropBox`) has border median `Y_wcag < 0.10`. If so, leave the page untouched.
2. **Canvas Background & `q/Q` Normalization**: Normalize unbalanced `q`/`Q` across concatenated page `/Contents` streams. Inject `q <bg_rgb> rg <llx> <lly> <w> <h> re f Q` at index 0 of the top-level page stream using effective `/CropBox` (fallback `/MediaBox`) prior to any page `cm` transforms. Never inject backgrounds into Form XObjects.
3. **Full Graphics State & Clipping**: Track `q/Q` stack containing `ctm` (premultiplied `M_new @ ctm`), `clip_bbox` (initialized to `CropBox`, intersected on `W n`/`W* n`), `fill_cs`, `stroke_cs`, `raw_fill`, `raw_stroke` (initialized to `DeviceGray 0.0`), `alpha_fill`, `alpha_stroke`, `line_width`, `text_render_mode` (`Tr`), and text matrices (`Tm`, `Tlm`, `TL`).
4. **Z-Ordered Surface Stack (Not Popped on `Q`)**: Painted surfaces (filled regions + raster image bboxes with estimated `orig_Y`) remain in page-space Z-order across `Q`. Anchor lookup scans `surface_stack` in reverse draw order (topmost hit wins) for text anchors `(0, 0) @ Tm @ CTM` and vector path centroids.
5. **Deferred Paint-Time Emission**: Do not rewrite `rg`/`g`/`k`/`sc`/`scn` in-place; resolve colors only when a painting operator (`f`, `F`, `f*`, `S`, `s`, `B`, `B*`, `b`, `b*`, `Tj`, `TJ`, `'`, `"`) executes (`Tr == 3` skips color emission; `Tr in {1,2,5,6}` syncs `RG` to mapped text ink), emitting explicit `rg`/`RG` (which resets color spaces safely to `DeviceRGB`) only when changed.
6. **Color Spaces & Special Operators**:
   - `DeviceGray`, `DeviceRGB`, `DeviceCMYK`: direct conversion to RGB.
   - `ICCBased`: dispatch by `/N` (`1`->Gray, `3`->RGB, `4`->CMYK) or `/Alternate`.
   - `CalGray` / `CalRGB` / `Lab` / `Indexed`: decode via gamma/matrix or lookup palette into RGB.
   - `Separation`: `/None` -> skip; `/All` -> `(0,0,0)`; otherwise evaluate simple Type 2/0 tint or linear lerp from white to `/AlternateSpace` tint=1.
   - `ExtGState`: remap `/BM /Multiply` or `/Darken` to `/Normal`; capture `/ca`/`/CA`.
   - `Form XObjects` (`/Subtype /Form`): traverse recursively inside implicit `q...Q` with `/Matrix` premultiplied onto `CTM`, `/BBox` intersected with `clip_bbox`, and `/Resources` fallback to caller. Clone Form stream per distinct `(objnum, container_Y_bucket)` signature to prevent double-remapping.
   - `Inline Images` (`BI..ID..EI`): `/ImageMask true` inherits mapped fill color; non-mask inline RGB/Gray images checked/adapted via `images.py`.
   - Complex fallback (`Shading` `sh` / tiling `Pattern` / `DeviceN` Type 4 PostScript / `--mode raster`): render page via `pdftoppm` (`--dpi`, default `220`, matching `/Rotate 0`), adapt via `images.py`, and replace page contents inside `pikepdf` while preserving outlines and metadata.

## 6. Image & Watermark Processing (`images.py`)
1. **Watermark Classification**: An Image (or Form) XObject is treated as a watermark (`--watermarks dim`, default; `--watermarks keep-original` skips) only if:
   - Drawn with `ExtGState /ca <= 0.25` (or `/CA <= 0.25`), **OR**
   - Has an `/SMask` whose nonzero-alpha pixels have mean alpha `<= 0.35`, **OR**
   - Appears on `>= 50%` of pages (when total pages `>= 3`) AND its bbox covers `>= 15%` of `CropBox` overlapping the central 75% region (excluding small header/footer logos).
2. **Halo-Free Watermark Adaptation**:
   - Decode RGB + `/Decode` + `/SMask` alpha to `[0, 1]`.
   - Check pixels where `alpha > 0.04`: if `>= 25%` have `luma > 0.85` (white-backed stamp ring like `Obj 336`), compute `ink = clip((1.0 - luma) * 1.15, 0, 1) * alpha`; otherwise (white-ink watermark on transparent mask), keep `ink = alpha`.
   - Replace RGB with constant `theme.watermark_tint` (`#6E7787`), store `ink` in `/SMask` (`FlateDecode`), and clone `/ExtGState` with `ca = min(orig_ca, 0.08)` (`~5%` visual delta on `#16181D`, zero white ring halo).
3. **Diagram / Scan vs Natural Photo**:
   - Compute foreground pixels (`alpha > 0.08`): calculate near-white neutral fraction (`luma > 0.82` and `max-min < 0.14`) and quantized unique-color count (16-level per channel) + spatial border mode.
   - **Scan / Diagram** (`white_frac >= 0.55` and (`unique_qcolors <= 160` or bimodal edge-ink ratio)):
     - If uneven scan lighting (`std(paper_region) > 0.04`), normalize paper field via `Pillow` `GaussianBlur(radius=max(15, width//45))` with clamped gain `[0.65, 1.35]`.
     - Transform pixels via a precomputed `float32` **33³ trilinear OKLab LUT** mapping paper (`luma >= 0.88`) to `theme.bg`, black ink (`luma <= 0.12`) to `theme.primary_ink`, and chromatic strokes to hue-preserved theme accents, preserving `/SMask` alpha. Re-encode diagrams losslessly via `FlateDecode`; scans via JPEG 4:4:4 (`quality=90`, `subsampling=0`).
   - **Natural Photo / Colorful Badge** (e.g., publisher emblem/logo): preserve hues, compress highlight glare smoothly (`luma > 0.88` mapped softly to `[0.88, 0.92]`).
   - **Image Bbox Recording**: Every drawn Image XObject pushes `(bbox, estimated_orig_mean_Y, is_adapted)` onto `surface_stack` so overlaid text inherits true background contrast.

## 7. CLI & Verification (`darkpdf.py`, `tests/verify_pdf.py`)
- **CLI**: `darkpdf [INPUTS...] [--theme warm-charcoal|sepia-night|midnight-slate|oled-soft] [--mode auto|vector|raster] [--watermarks dim|keep-original] [--dpi 220] [--out FILE | --out-dir DIR] [--force]`
- **Safe Output Naming**: Default `foo.pdf` -> `foo (Dark Mode).pdf` via atomic temp file; skips files already ending in `(Dark Mode).pdf` unless `--force`.
- **Verification (`tests/verify_pdf.py`)**: Parameterized by active `Theme`:
  - Renders pages via `pdftoppm` (100 DPI full-book sweep; 150 DPI inspection contact sheets) and asserts:
    1. Outer margin / canvas median matches `theme.bg` (±4/255 per channel, excluding full-bleed image pages).
    2. Fraction of blinding pixels (`Y_wcag > 0.85`) is `< 0.2%` on vector pages (catches missed white boxes or watermark halos).
    3. Local foreground-to-surround contrast on ink strokes (`>= 6.0:1` accents, `>= 7.0:1` body text).
  - Synthetic regression tests cover: multi-stream `/Contents`, negative-Y `CTM`, non-zero `CropBox` + `/Rotate 90`, `DeviceGray`/`DeviceCMYK`/`ICCBased`/`Indexed`/`Separation`, `W n` clipped white rect, `Form XObject` reuse across dark/light containers, `BI..ID..EI` inline images, simulated yellowed scanned Urdu page (`--mode auto`), and already-dark PDF idempotency.
