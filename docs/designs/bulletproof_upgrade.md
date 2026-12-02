# Bulletproof Upgrade & Public Release Design (`PDF-Dark-Mode-Converter`)

## 1. Objective
Upgrade `darkpdf` into a portable, leak-free, crash-safe dark-mode PDF converter supporting arbitrary PDF generators, table layouts, UI banners, gradients, multilingual scripts (Urdu/Arabic RTL, CJK, Devanagari, Latin, Math), and scanned documents, then publish to GitHub as `Hamza-Gohar/PDF-Dark-Mode-Converter` with zero leakage of local copyrighted documents.

## 2. Reconciled Fixes (Post-Goldfish Review)

### 2.1 Continuous Table & Surface Mapping (`colors.py`)
- Keep the 4 distinct curated themes (`warm-charcoal`, `sepia-night`, `midnight-slate`, `oled-soft` already delivering ~15.4:1 contrast).
- Replace discrete surface cliffs with one continuous OKLab ramp:
  - Widen `is_neutral_surface` for bright fills to `C_ok < 0.018` so warm off-whites (`#FFFDF5`) stay neutral.
  - For neutral light fills (`Y_wcag >= 0.55`, `L_ok in [~0.79, 1.0]`): compute `t = clamp((1.0 - L_ok) / 0.12, 0.0, 1.0) ** 0.75`, interpolating smoothly in OKLab from `theme.bg` (at `t = 0`, explicit `#FFFFFF` white cell/padding fills) to `lerp_oklab(theme.surface_card, theme.border, 0.30)` (at `t = 1`, `L_ok <= 0.88`). Zebra rows (`#FFFFFF` vs `#F2F2F2`) stay visibly distinct without solid white boxes.
  - For pastel tinted fills (`Y_wcag >= 0.55`, `C_ok >= 0.018`): preserve hue and scale `L_out = theme.surface_tinted_L - 0.04 * clamp((L_ok - 0.88) / 0.10, 0.0, 1.0)` so two-tone tinted table rows stay distinct.
  - Process `apply_lut` in `256`-row horizontal strips so peak RAM on 300+ DPI scanned pages stays `< 30 MB` per page.

### 2.2 Segment-Tracked Borders, CTM Line Width, & White Icons (`converter.py`)
- Read effective page dimensions via `pikepdf.Page` `.mediabox` and `.cropbox` properties (respecting `/Parent` inheritance); inject background rect over `union(mediabox, cropbox)` while using `cropbox` for area thresholds.
- Track actual path segments `(p0, p1)` across `l`, `h` (explicit close `cur_pt -> subpath_start`), and `re` (4 edges).
- Compute effective page-space line width: `page_lw = state.line_width * 0.5 * (hypot(a, b) + hypot(c, d))`.
- Classify a stroke (`S`/`s`/`B`/`B*`/`b`/`b*`) as `"border"` only when `not in_text and not has_curves and all_segments_hv_in_page_space and page_lw <= 3.0 and max(pw, ph) >= 12.0`. Curved diagrams (`has_curves`), diagonal plot lines, and small UI icons stay `"text"` (`>= 6.0:1`).
- Skip `"border"` mapping for filled hairline strips that are near-white (`Y_orig >= 0.92`) so white padding spacers do not turn into visible gray rules.
- Treat small/medium or curved white fills (`Y_orig >= 0.90` and (`has_curves` or `area < 2500.0`)) sitting inside dark containers (`surf_orig_Y < 0.35`) as `"text"`/`"ink"` so white logos/icons on dark banners remain bright ivory.

### 2.3 Gradients (`Shading`), `Pattern`, `Type 3`, Inline Images, & `/Annots` (`converter.py`)
- **2-stop Vector `Shading`**: Rewrite `/ShadingType` 2 or 3 with single `/FunctionType 2` (`Domain=[0, 1]`, `N=1`) in `DeviceRGB`/`DeviceGray`/`DeviceCMYK`/`ICCBased(1,3,4)` directly to `/DeviceRGB` (remapping `C0`, `C1`, and `/Background` as `"surface"`) and push a `PaintedSurface` onto `surface_stack`.
- **Recursive Form Complex Check + Portable `pypdfium2` Raster Fallback**: `_analyze_page` descends into nested `/Subtype /Form` XObjects (tracking clip state); any unsupported `/Shading`, `/Pattern`, or `d0` colored `Type 3` glyph with internal colors routes cleanly to in-process `pypdfium2` raster rendering (zero external Poppler binary required; supports passwords and `CropBox` + `/Rotate` natively). Standard uncolored `d1` `Type 3` fonts are left untouched to inherit caller ink.
- **Inline Images (`BI..ID..EI`)**: Check both `/ImageMask` and abbreviated `/IM`. Decode non-mask inline images with `min(w, h) >= 32` safely (`try/except`, resolving `/Resources /ColorSpace`), promote adapted diagrams/glare-heavy photos (`mean_Y > 0.72` or `max_luma > 0.92`) to indirect XObject `Im_inl_N` + `Do`, and push `PaintedSurface`.
- **Annotations (`/Annots`)**: Preserve `/Link` rects; remap `/Highlight`/`/Underline`/`/StrikeOut`/`/Squiggly` `/C` via `map_color(..., "surface")` (capping `/CA <= 0.38`) and `/Ink`/`/Square`/`/Circle`/`/Line`/`/FreeText` `/C` via `"text"`; rewrite `/AP /N` (Stream or state Dictionary) seeded with underlying surface luminance at `annot["/Rect"]`.

### 2.4 Bounded LRU Caches & Deterministic Scan Pipeline (`converter.py`, `images.py`)
- Keep `adapt_scan_or_diagram_pil` pure and deterministic (`_normalize_scan_paper` + chunked 3D LUT + capped sharpen), without morphological dark-banner masking.
- Shallow-copy `/XObject`, `/ExtGState`, `/Shading`, `/ColorSpace`, `/Pattern`, and `/Font` sub-dicts on every page and Form `/Resources`.
- Return `mean_ink` directly from `_get_or_adapt_image`; use `OrderedDict` LRU caches (`maxsize=32`) for `_image_cache` and `_form_cache`, clearing all per-document state in `convert()` start/`finally`.

### 2.5 Packaging, Cross-Platform GUI, Safety, & Public GitHub Release
- `pyproject.toml`: `[build-system]` (`setuptools>=68.0`), `[tool.setuptools] packages = ["darkpdf_core"]`, dependencies (`pikepdf`, `numpy`, `pillow`, `pypdfium2`), dev extra (`pytest`), `[project.scripts] darkpdf = "darkpdf_core.cli:main"`.
- Cross-platform GUI when launched with no arguments on a graphical session (`sys.platform in ("win32", "darwin")` or `DISPLAY`/`WAYLAND_DISPLAY`): `zenity` file-picker + theme radiolist on Linux, or `tkinter.filedialog` fallback on Windows/macOS; CLI `--help` on headless terminals.
- Password support (`--password`), `PasswordError` exit code `3`, 0-page/corrupt PDF exit code `1`, `try/finally` `.tmp.pdf` cleanup.
- Strict `.gitignore` (`*.pdf`, `*.PDF`, `*.tmp.pdf`, `.venv/`, `scratch/`, `compare/`, `build/`, `dist/`, `*.egg-info/`), scrubbed `README.md` + comments (zero copyrighted filenames), MIT `LICENSE`, original multilingual showcase assets in `assets/`, GitHub Actions CI (`.github/workflows/ci.yml`), and GitHub repo `Hamza-Gohar/PDF-Dark-Mode-Converter` with SEO description and 20 search topics.
