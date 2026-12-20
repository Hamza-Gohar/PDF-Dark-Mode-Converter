# Complete Watermark Removal Design (`--watermarks remove`)

## 1. Goal & Scope
Add an opt-in watermark removal mode (`remove`) to `pdf-dark-mode-converter` (`darkpdf`) that completely removes watermarks from both `.pdf` and `.docx` documents during conversion, while keeping watermark removal **disabled by default** (`dim` remains the default mode).

Supported formats:
- `.pdf` (vector streams, Form XObjects, Image XObjects, `/ImageMask` stencils, Optional Content layers, `/Artifact` marked content, and `/Watermark`/`/Stamp` annotations across `auto`, `vector`, and `raster` engine modes).
- `.docx` (Transitional and Strict OOXML archives, including direct `--to pdf` export via LibreOffice). Legacy binary pre-2007 `.doc` continues to raise `ValueError` / exit code `1`.

---

## 2. CLI & Public API Contract

### 2.1 CLI Options (`darkpdf_core/cli.py`)
- Extend `--watermarks` choices from `["dim", "keep-original"]` to `["dim", "keep-original", "remove"]`.
  - Keep `default="dim"` on `--watermarks` via a custom `argparse.Action` (`_StoreWatermarkMode`) that also sets `namespace._watermarks_explicit = True` whenever `--watermarks` is explicitly passed on the command line (so `build_parser().parse_args([]).watermarks == "dim"` stays intact while explicit `--watermarks dim` is distinguishable from omitted `--watermarks`).
- Add convenience flag `--remove-watermarks` (`action="store_true"`, default `False`):
  - If `args.remove_watermarks and getattr(args, "_watermarks_explicit", False) and args.watermarks in ("dim", "keep-original")`: print error and return `EXIT_USAGE (2)`.
  - Compute `chosen_watermarks = "remove" if args.remove_watermarks else args.watermarks` and pass `chosen_watermarks` to `DocxDarkModeConverter`, `DarkModeConverter`, and `[ok]` summary log branches.
- Keep zero-argument desktop picker (`_pick_files_desktop()`) unchanged in signature and default (`watermarks="dim"`).

### 2.2 Python API, Validation, & Stats
- Validate `watermarks in ("dim", "keep-original", "remove")` in both `DarkModeConverter.__init__` and `DocxDarkModeConverter.__init__`, raising `ValueError` otherwise.
- Validate `mode in ("auto", "vector", "raster")` in `DarkModeConverter.__init__`, raising `ValueError` otherwise. Retain `raster_dpi: int = 220` and `enhance: str = "auto"` defaults.
- Retain `"watermarks_dimmed": 0` and add `"watermarks_removed": 0` in `stats` returned by both `DarkModeConverter.convert()` and `DocxDarkModeConverter.convert()`.
  - `"dim"`: `"watermarks_dimmed"` populates as before; `"watermarks_removed"` is `0`.
  - `"keep-original"`: both are `0`.
  - `"remove"`: `"watermarks_dimmed"` is `0`; `"watermarks_removed"` records removed watermark units (exact counting rules below).
- CLI `[ok]` summary prints `watermarks_removed={stats['watermarks_removed']}` when `chosen_watermarks == "remove"`, and `watermarks_dimmed={stats['watermarks_dimmed']}` otherwise.
- In `cli.py`, `args.force` controls file discovery (`_collect_inputs`) and overwriting existing outputs (`out_path.exists()`); pass `force=False` to `DocxDarkModeConverter.convert(...)` so already-dark `.docx` files re-processed with `--force --watermarks remove` do not bypass `_is_already_dark()` (which would otherwise treat light ivory text as light-on-light and darken it).

---

## 3. PDF Watermark Detection & Complete Removal (`darkpdf_core/converter.py`, `darkpdf_core/images.py`)

### 3.1 Pipeline Order, Temp File, & Progress Contract
When `self.watermarks == "remove"`:
1. Emit `ProgressUpdate("Scanning watermarks", 0, None)`.
2. Run `_prescan_watermarks_remove(pdf, progress_callback=progress_callback)` (two-stage prescan across all pages, nested Forms, `/OCProperties`, marked content, and `/Annots`). Do **not** populate `self._watermark_objgens` (which is reserved for `"dim"` mode so kept opaque instances of shared images remain eligible for `photo_placements` and `existing_obstacle_bboxes` in `_analyze_page()`).
3. If the resulting strip plan is non-empty (`plan.total_targets > 0`):
   - Emit `ProgressUpdate("Removing watermarks", 0, total_pages)` and per-page updates `(page_idx + 1, total_pages)`.
   - Run `_strip_pdf_watermarks(pdf, plan)`, setting `stats["watermarks_removed"] = removed_count`.
   - Call `pdf.remove_unreferenced_resources()` (wrapped in `try/except Exception`) when `removed_count > 0`.
4. Run `analyses = [self._analyze_page(page, idx) for idx, page in enumerate(pdf.pages)]`.
5. Compute upfront before entering the page conversion loop:
   - `all_dark = all(a.is_already_dark for a in analyses)`
   - `need_pdfium = (not all_dark) and (self.enhance != "off" or self.mode == "raster" or (self.mode == "auto" and any(a.has_unsupported_complex and not a.is_already_dark for a in analyses)))`
   - If `need_pdfium and removed_count > 0`: save the stripped `pdf` once to `wm_tmp_path = output_path.with_suffix(".wmstrip.tmp.pdf")` using `object_stream_mode=pikepdf.ObjectStreamMode.preserve` (fast, zero multi-hundred-MB RAM spike), and point **all three** `pdfium.PdfDocument(...)` open sites (`enhance`, `mode == "raster"`, and `mode == "auto"` `has_unsupported_complex` fallback) to `str(wm_tmp_path)` with `password=None` (since `wm_tmp_path` is unencrypted).
   - Otherwise, open `str(input_path)` with `password=password` as before.
   - In `finally:`, always close `pdfium_doc` **before** unlinking `wm_tmp_path` and `tmp_path` (prevents Windows/NTFS file-lock leaks).

When `self.watermarks == "dim"` and `self.mode != "raster"`, existing `_prescan_watermarks(pdf)` and `stats["watermarks_dimmed"]` remain unchanged.

### 3.2 Shared State Tracking & Coordinate Geometry
To avoid duplicating operator state machines across prescan and stripping:
- Extend `GState` with `font_size: float = 12.0`, `tz: float = 100.0`, and `bm_name: Optional[str] = None`.
- Extract a shared helper `_apply_nonpaint_state_op(inst, state, stack, gs_stacks, resources, parent_resources, ...)` or shared stream-state stepper so `Tf`, `Tz`, `Tr`, `TL`, `Tm`, `Td`, `TD`, `T*`, `gs` (`ca`, `CA`, `bm_name`, `bm_alpha_cap`), `cs`/`CS`/`g`/`G`/`rg`/`RG`/`k`/`K`/`sc`/`scn`/`SC`/`SCN`, `q`/`Q`, `cm`, and `W`/`W*`/`n` behave identically across passes.
- **Form XObject state inheritance**:
  - Track `group_alpha_mult: float = 1.0` in `GState`. When entering a Form XObject:
    - Inherit parent `ctm` (`form_matrix @ state.ctm`), `clip_bbox` (intersected with transformed Form `/BBox`), `ca`, `CA`, `bm_name`, `bm_alpha_cap`, `fill_cs`, `stroke_cs`, `raw_fill`, `raw_stroke`, `tr`, `line_width`, `font_size`, `tz`, `tl`, and `font_is_type3`.
    - If Form has `/Group` with `/S == /Transparency`, multiply `group_alpha_mult *= min(state.ca, state.bm_alpha_cap)` and reset inner `ca = 1.0, CA = 1.0` (ISO 32000-1 transparency group isolation); effective alpha inside is `min(group_alpha_mult, 1.0) * min(inner_ca, inner_bm_cap)` (and similarly `group_CA_mult` for strokes).
    - Resolve resource subkeys via per-subkey fallback (`form_res[subkey]` else `parent_res[subkey]`), matching `_rewrite_instructions`.
- **Rotation-invariant center test (`in_center`)**:
  - Transform any page-space bbox to visual coordinates via `vbbox = _to_visual_bbox(bbox, crop, rotate)` and `vis_w, vis_h = _visual_dims(crop, rotate)`.
  - Define `in_center(vbbox, vis_w, vis_h)` as:
    `cx = 0.5 * (vbbox[0] + vbbox[2])`, `cy = 0.5 * (vbbox[1] + vbbox[3])`, returning `True` iff `(0.15 * vis_w <= cx <= 0.85 * vis_w)` **and** `(0.14 * vis_h <= cy <= 0.86 * vis_h)`.
- **Text-run bbox, midpoint, advance, and clustering (`BT ... ET`)**:
  - When `Tf` runs: `state.font_size = float(args[1])`, and resolve font metadata `(is_2byte_cid, avg_width_ratio)` once per `(font_dict.objgen)` (checking `/Subtype == /Type0` or `/Encoding == /Identity-H`/`/Identity-V` for 2-byte glyph counts; defaulting `avg_width_ratio = 0.52`).
  - Effective font size: `eff_fs = abs(state.font_size) * 0.5 * (hypot(text_ctm[0], text_ctm[1]) + hypot(text_ctm[2], text_ctm[3]))`.
  - Baseline direction from `(text_ctm[0], text_ctm[1])`: `ux = hypot(text_ctm[0], text_ctm[1])`; `cos_t = text_ctm[0] / ux`, `sin_t = text_ctm[1] / ux` (fallback `(1.0, 0.0)` if `ux <= 1e-6`).
  - `is_diagonal = (abs(sin_t) > 0.15) and (abs(cos_t) > 0.15)` (excludes `0°/180°` horizontal text and `90°/270°` chart Y-axis titles).
  - Glyph count `n_glyphs` and horizontal advance `adv_user` (scaled by `state.tz / 100.0`): sum glyph widths for string chunks (`n_bytes // 2` if `is_2byte_cid` else `n_bytes`) minus `TJ` numeric kerning offsets `* 0.001 * abs(state.font_size) * (state.tz / 100.0)`. Advance `state.tm` by `adv_user` along X in text space after each `Tj`/`TJ`/`'`/`"` so consecutive `Tj` calls inside `BT..ET` compute true positions.
  - Cluster consecutive/collinear text-show ops within the same `BT..ET` block having matching `(round(eff_fs, 1), round(cos_t, 2), round(sin_t, 2), round(eff_ca, 2), tr, orig_color_bucket)` and gap `<= 2.5 * eff_fs` into a single **TextCluster** (`inst_indices`, `bbox`, `vbbox`, `mid_pt`, `eff_fs`, `is_diagonal`, `eff_ca`, `orig_y`, `surf_orig_y`, `surf_mapped_rgb`, `payload_key`, `char_count`, `tr`, `in_layer1`). Removing a cluster removes all its member ops atomically.

### 3.3 Two-Stage Prescan & Exact 5-Layer Detection Rules (`_prescan_watermarks_remove`)

#### Stage 1: Collect Document Placements & Page Content Index
Walk every page `p_idx` (`ProgressUpdate("Scanning watermarks", p_idx, total_pages)` or throttled updates):
- Track `surface_stack` (`_SurfaceIndex` seeded with `(union_box, theme.bg, 1.0)` updated by filled paths, adapted images, and shadings — using downsampled mean Y for images so white text over a dark photo sees `surf_orig_y < 0.35`).
- Collect for each page:
  - **Layer 1 explicit placements**:
    - Marked content `BDC`/`BMC .. EMC` matching `/Artifact` with `/Subtype == /Watermark`, tag `/Watermark`, or `/OC` resolving to a watermark `/OCG` / positive `/OCMD` (unwrapping `/OCMD /OCGs` while respecting `/P` policy: ignore `/AllOff` / `/AnyOff` unless explicitly negated; an `/OCG` is a watermark iff `/Usage /CreatorInfo /Subtype == /Watermark` OR `/Usage /PageElement /Subtype == /Watermark` OR `/Name` matches `r"\bwatermarks?\b"` case-insensitively). Evaluated **even when `cur_oc_off` is True** so print-only/hidden watermark layers are purged.
    - XObjects (`/Form` or `/Image`) with `/PieceInfo /ADBE_CompoundType /Private == /Watermark`, `/Subtype2 == /Watermark`, or `/OC` resolving to a watermark OCG/OCMD.
    - Annotations (`/Annots`): `/Subtype == /Watermark` always; `/Subtype == /Stamp` when `str(annot.get("/Name", "")).lstrip("/")`, `/Subj`, or `/Contents` matches `r"\b(draft|confidential|watermark|do[\s_-]?not[\s_-]?copy|sample|experimental|void|expired|top[\s_-]?secret|copy)\b"` (case-insensitive) OR `float(annot.get("/CA", 1.0)) <= 0.45` OR (`in_center(v_rect)` and clipped `area >= 0.12 * crop_area` and `/AP /N` contains pale/translucent content `orig_y >= 0.40` or `ca <= 0.45`). Record linked `/Popup` indices for cascade removal.
  - **Image placements** (including `/ImageMask true` using `state.raw_fill` + `eff_ca`): record `(container_key, inst_idx, og, p_idx, vbbox, cov, in_center, eff_ca, eff_bm, mask_fill_rgb, surf_orig_y, in_layer1)`.
    - Image metrics cached per `og` via bounded helper `images.analyze_watermark_image_metrics(pil_img)` using `_resized_rgba_sample(pil_img, 192)` and `_luma_709`: returns `(p02_luma, mean_luma, max_sat_p98, white_frac, smask_nz_mean)`.
    - For `/SMask` streams: decode at bounded resolution (`max_dim=192` when PDFium-decoded) and apply non-default `/Decode [d0, d1]` linearly before computing nonzero-alpha (`alpha > 0.02`) mean.
  - **Form placements**: walk inside Form to compute actual `painted_vbbox` (union of painted paths/text/images intersected with transformed Form `/BBox` and clips), `has_opaque_fills`, `has_strokes`, `min_orig_y`, `has_diagonal_text`, `all_images_wm`, `inner_eff_ca_max`.
  - **TextCluster** runs (`tr not in (3, 7)`; for `tr in (1, 5)` use `raw_stroke` + `eff_CA`; for `tr in (2, 6)` use `raw_fill` + `max(eff_ca, eff_CA)`; for `tr in (0, 4)` use `raw_fill` + `eff_ca`).
  - **Non-watermark content index** (`_BBoxIndex` per page): index visual bboxes of all **non-Layer-1** content except full-page backgrounds (`area >= 0.65 * crop_area`), `tr in (3, 7)` invisible text, and unstroked card/container surface fills (`area >= 0.02 * crop_area`). To prevent stacked watermark elements from validating each other, also exclude placements already flagged by Layer 1 or low-alpha (`eff_ca <= 0.35`) when testing `overlaps_body_content` in Stage 2.

#### Stage 2: Resolve Watermark Candidates
1. **Layer 1**: Always remove every flagged Layer 1 `BDC/BMC..EMC`, XObject `Do`, and `/Annots` item (ignoring `surf_orig_y` and `cur_oc_off`).
2. **Layer 2 (Images)**: Remove an image placement when:
   - `eff_ca <= 0.30` and (`cov >= 0.03` or `in_center` or `smask_nz_mean <= 0.35`), OR
   - `smask_nz_mean <= 0.35` (or `<= 0.55` when `cov >= 0.10` and `in_center` and (`len(pages) >= 2` or `p02_luma >= 0.45` or `overlaps_body_content`)), OR
   - **Repeated across pages** (`num_pages >= 2`, `len(pages) >= max(2, ceil(0.5 * num_pages))`): `cov >= 0.15` and `in_center` and (`smask_nz_mean <= 0.55` or `eff_ca <= 0.55` or (`p02_luma >= 0.55` and `white_frac >= 0.40` and (`overlaps_body_content` or `eff_bm in ("/Multiply", "/Darken")`))`), OR
   - **Single-page Multiply/Darken pale stamp**: `cov >= 0.10` and `cov < 0.85` and `in_center` and `overlaps_body_content` and `eff_bm in ("/Multiply", "/Darken")` and `p02_luma >= 0.50` and `white_frac >= 0.40`.
   *(Single-page opaque `Normal`-blend images are NOT deleted by Layer 2 unless tagged by Layer 1, avoiding false positives on pale diagrams with overlaid labels.)*
   - For `/ImageMask true`: evaluate using `mask_fill_rgb` luminance (`orig_y`) + `eff_ca` with the same alpha/repeat/multiply rules.
3. **Layer 3 (Forms)**: Remove a Form `Do` placement using its `painted_vbbox` (`area`, `in_center`, `overlaps_body_content`) when:
   - `eff_ca <= 0.30` (or `eff_CA <= 0.30` when `has_strokes and not has_opaque_fills`) with `area >= 0.05 * crop_area`, OR
   - `0.30 < eff_ca <= 0.55` and `in_center` and `area >= 0.08 * crop_area` and (`repeated` or `overlaps_body_content` or (`has_diagonal_text` and `min_orig_y >= 0.40`)), OR
   - **Repeated opaque central Form** (`num_pages >= 2`, `len(pages) >= max(2, ceil(0.5 * num_pages))`): `0.06 * crop_area <= area < 0.85 * crop_area` and `in_center` and (`inner_eff_ca_max <= 0.55` or `min_orig_y >= 0.35` or `has_diagonal_text` or `all_images_wm`).
   *(Non-removed Form XObjects are still entered recursively to strip any inner Layer 1–5 watermarks inside them.)*
4. **Layer 4 (Direct Text Clusters)**:
   - On light surfaces (`surf_orig_y >= 0.45`): remove a `TextCluster` when:
     - `eff_ca <= 0.35` and (`is_diagonal` or `eff_fs >= 22.0` or (`in_center(vbbox)` and `overlaps_body_content`) or `repeated_same_payload_pos`), OR
     - `is_diagonal` and (`eff_fs >= 20.0` or `repeated_same_payload_pos`) and (`orig_y >= 0.30` or `eff_ca <= 0.55`), OR
     - Horizontal large pale stamp (`eff_fs >= 24.0` and `in_center(vbbox)` and `char_count >= 4` and (`orig_y >= 0.42` or `eff_ca <= 0.45`) and (`overlaps_body_content` or `repeated_same_payload_pos`)), OR
     - Repeated central pale stamp (`num_pages >= 2`, `repeated_same_payload_pos`, `in_center(vbbox)`, (`orig_y >= 0.42` or `eff_ca <= 0.45`), and (`eff_fs >= 14.0` or `overlaps_body_content`)).
   - On dark surfaces (`surf_orig_y < 0.35`, e.g., already-dark PDFs): remove ONLY when `eff_ca <= 0.35` OR (`wcag_contrast(fg_rgb, surf_mapped_rgb) < 5.0` and (`(is_diagonal and eff_fs >= 20.0)` or (`repeated_same_payload_pos` and `in_center(vbbox)` and `overlaps_body_content`))).
   - `repeated_same_payload_pos` requires `>= max(2, ceil(0.5 * num_pages))` pages matching `(payload_key, round(vax, 1), round(vay, 1), round(eff_fs, 0), round(angle_deg, 0))`.
   - `overlaps_body_content` is checked against `_BBoxIndex` with `1.0pt` tolerance, excluding containing surface cards (`>= 0.02 * crop_area`) and other watermark candidates.
5. **Layer 5 (Flattened Outlined-Glyph Vector-Path Watermarks)**:
   - Virtual PDF printers (such as `Microsoft: Print To PDF` and `Foxit Reader Printer`) flatten Word/Docs semi-transparent text watermarks directly into main-stream filled Bézier paths (`m/l/c/v/y/h` + `f`/`F`/`f*`, or `B`/`B*`/`b`/`b*`) outside any Form/OCG — sometimes wrapped in `/Artifact /Footer BDC ... EMC` (Foxit) and sometimes as separate `q cm gs rg ... Q` blocks (Microsoft Print to PDF).
   - **Candidate collection (`_WmPathItem`)** in `scan_container`:
     - Record every non-Layer-1, non-clip (`not pending_clip`), filled (`does_fill=True`, `state.raw_fill is not None`) path with `area >= 4.0` (cap `< 0.85 * crop_area` for `has_curves and nondeg_subpath_count >= 4`, else `< 0.70 * crop_area`) using **explicit alpha** (`state.ca * state.group_alpha_mult`, `state.CA * state.group_CA_mult`, separate from `bm_alpha_cap` so opaque `Multiply` shapes are not mistaken for translucent watermarks):
       - Non-`re` filled path with `0.0 < explicit_ca <= 0.65` (for `B`/`B*`/`b`/`b*`, allow if `explicit_ca <= 0.55`, `explicit_CA <= 0.65`, `line_width <= 0.01`, or matching stroke/fill luminance `|oy_s - oy_c| <= 0.25`) OR opaque pale curved path (`explicit_ca > 0.65 and has_curves and orig_y >= 0.30`).
       - Optional stroke-only (`S`/`s`) curved path when `0.0 < explicit_CA <= 0.55`.
       - Rotated thin `re` segments (`abs(ctm[1]) > 0.05` and pre-rotation transformed `min(w, h) < 0.04 * min(vis_w, vis_h)`) are captured only as non-seed members attachable inside an already-triggered cluster's bbox.
     - Reuse a single `path_eid` across fill and stroke entries in `page_bbox_indices` so `B`/`B*`/`b`/`b*` cannot self-overlap; clamp `vbbox` to `crop` before normalizing; record per-subpath `(cx, cy, c_cnt, l_cnt)` for non-degenerate subpaths only; add `explicit_ca <= 0.35` non-`re` paths to `obvious_wm_ids_by_page`; exclude all `path_ids_by_page` from `overlaps_body` checks; skip pushing `explicit_ca <= 0.65` non-`re` paths (and opaque pale curved paths) onto `surface_stack`; reset path state on unmatched `Q`/`EMC`.
   - **Tolerance clustering, PCA collinearity & detection**:
     - Cluster non-`re` items per `container_key` by `(is_stroke_only, |dca| <= 0.02, max(|dr|, |dg|, |db|) <= 0.03)`.
     - Cross-page repetition (Path A) uses O(N) spatial prototype buckets keyed by `(is_stroke_only, curve_count > 0, int(norm_cx / 0.04))` matching neighboring buckets with normalized `(cx, cy, w, h)` tolerance `<= 0.02`, `|dca| <= 0.025`, `max(|dr|, |dg|, |db|) <= 0.04`, and `15%` curve/line/subpath tolerance against `rep_thresh`.
     - Replace Pearson `r` with 2D PCA (`_pca_line_metrics`) returning `(explained_ratio, angle_deg_0_90, ortho_rms_norm)` — safe at `0°`, `90°`, and `45°` and on single compound-path words via subpath centroids. `is_col = explained >= 0.94 and ortho <= 0.25`; `is_diag = is_col and 12.0 <= angle <= 78.0`.
     - **Dark-surface guard**: when median `surf_orig_y < 0.35`, reject `med_ca > 0.65` and reject `med_ca > 0.35` when `wcag_contrast(fill_rgb, surf_mapped_rgb) >= 5.0`.
     - **Path A (Cross-page repeated, `num_pages >= 2`)**: requires `_in_center_l5(ub)` (margin `0.16` landscape / `0.12` portrait), `((len >= 3 and total_c >= 4) or (any(c >= 12) and max(ub_w, ub_h) >= 0.25 * min(vw, vh)))`, shape-variety rejection of uniform `len >= 4` non-diagonal marker/step-bar arrays when `med_ca > 0.35`, and:
       - If `med_ca > 0.65`: `(med_y >= 0.45 or (med_y >= 0.30 and rgb_sat <= 0.60))` and (`overlaps_body` or (`is_diag` and `span_frac >= 0.30`)).
       - If `med_ca <= 0.35`: `overlaps_body or is_diag or span_frac >= 0.35`.
       - Else (`0.35 < med_ca <= 0.65`): `overlaps_body or is_diag`.
     - **Path B (Single-page / non-repeating fallback)**: requires `med_ca <= 0.58`, `_in_center_l5(ub)`, `span_frac >= 0.30`, `total_c >= 16`, (`len == 1` with `subpaths >= 4, total_c >= 20` OR `len >= 4`), shape-complexity variety (`>= 2` unique shapes for 4 items/subpaths, `>= 3` for `>= 5`), `is_col`, AND (`is_diag` or (`overlaps_body` and `avg_curves_per_glyph >= 6.0`)).
   - **Stream stripping**: filter strictly by `op in _PATH_OPS_AND_PAINT` inside each targeted `(start_idx, end_idx)` span (never removing `W`, `W*`, `n`, `q`, `Q`, `cm`, `gs`, `rg`, `BDC`, or `EMC`). Track `path_strip_spans_by_container` and `path_cluster_count_by_container` on `_WmPlan`, include `pa_i` in `compute_ck_sig` and `has_stream_targets`, store `(cloned_form, f_rm)` in `form_clone_cache`, and increment `removed_count` only when `modified` is `True`.

### 3.4 Stream-Safe Stripping & Resource Cleanup (`_strip_pdf_watermarks`)
- Track per-container strip targets (`inst_indices`, `path_strip_spans_by_container`, `bdc_spans`, `form_rewrites`, `annot_indices`).
- **`BDC/BMC .. EMC` removal**: during prescan, record `mc_depth`, `min_q_depth`, `exit_q_depth`, and `clip_leaked` for each watermark marked-content span.
  - If `min_q_depth >= entry_q_depth and exit_q_depth == entry_q_depth and not clip_leaked`: drop the entire `BDC/BMC .. EMC` span cleanly.
  - Otherwise (unbalanced fallback): drop `BDC`/`EMC` markers if desired or keep markers, drop painting ops (`Tj/TJ/'/"`, `Do`, `sh`, `ContentStreamInlineImage`), drop non-clipping `path_insts`, and if `pending_clip` (`W`/`W*`) precedes `f/S/B`, emit `path_insts + [n]` so clipping never corrupts subsequent ops.
- **Targeted `Do` & `TextCluster` removal**:
  - When dropping `'` inside a kept `BT..ET` block: emit `T*`.
  - When dropping `"` (`aw ac str "`): emit `aw Tw`, `ac Tc`, `T*`.
  - When dropping a `Tj`/`TJ` immediately followed by another `Tj`/`TJ` (before `Td/TD/Tm/T*/ET`): emit `[ -advance_1000 ] TJ` so subsequent text does not shift horizontally.
  - Drop empty `BT..ET` wrappers ONLY when no remaining text-show ops AND no persistent non-text-matrix state ops (`rg/RG/g/G/k/K/cs/CS/sc/scn/SC/SCN/gs/w/Tr/Tf/TL/Tc/Tw/Tz/Ts`) exist inside the block.
- **Form XObjects & Resource Pruning**:
  - Clone `_clone_resource_dict` including `"/Properties"`.
  - When a kept Form XObject has inner items stripped, clone and cache it by `(og, stripped_sig)` with a unique non-colliding XObject key (e.g., `Name(f"{xname}_wmc{n}")` avoiding `_dm` suffix collisions). Preserve omitted `/Resources` inheritance by copying only referenced keys from `parent_resources` if creating `/Resources` on a cloned Form.
  - For each rewritten stream (page or Form), record surviving referenced `/XObject`, `/Properties`, and `/ExtGState` keys and delete unreferenced keys from the cloned `/Resources` dict; delete watermark `/OCG` entries unreferenced elsewhere from `/OCProperties /D (/ON, /OFF, /Order)` and `/OCProperties /OCGs` before calling `pdf.remove_unreferenced_resources()`.
- **Counting `stats["watermarks_removed"]`**:
  - `+1` per removed `/Watermark` or watermark `/Stamp` annotation (linked `/Popup` excluded from count).
  - `+1` per removed Layer 1 `BDC/BMC..EMC` span.
  - `+1` per removed `Image` or `Form` `Do` placement.
  - `+1` per removed `TextCluster` (within page or stripped Form revision).
  - `+1` per removed Layer 5 flattened outlined-glyph path cluster (per container).

---

## 4. OOXML `.docx` Watermark Detection & Removal (`darkpdf_core/docx_converter.py`)

### 4.1 Unified Watermark Predicates (Shared by `dim` and `remove`)
Centralize predicate helpers reused across `_collect_media_contexts`, `_process_dml_shape`, `_process_vml_element`, and `_strip_docx_watermarks`:
- `_is_sdt_watermark(sdt_el)`: `<w:sdtPr><w:docPartObj><w:docPartGallery w:val="..."/>` where `val` (case-insensitive) contains `"watermark"`.
- `_is_vml_watermark(vml_el, is_hf)`:
  - `id`, `alt`, or `o:title` matches `r"(?i)(PowerPlusWaterMarkObject|WordPictureWatermark|\bwatermarks?\b)"`, OR
  - Inside `header*.xml`/`footer*.xml` (`is_hf`): contains `<v:textpath>` OR contains `<v:imagedata>` with washout (`gain` or `blacklevel` attr on `<v:imagedata>`) + `position\s*:\s*absolute` in ancestor `style`, OR contains `<v:imagedata>` with `<v:fill opacity<=0.65>`, OR contains rotated/pale `<v:textbox>`.
- `_is_dml_anchor_watermark(anchor_el, is_hf)`:
  - Check `name`/`descr`/`title` on `<wp:docPr>`, `<pic:cNvPr>`, `<wps:cNvPr>`, `<wpg:cNvPr>` for explicit watermark tokens (`r"(?i)(PowerPlusWaterMarkObject|WordPictureWatermark|\bwatermarks?\b)"`) — matches even when `behindDoc="0"` or on `<wp:inline>` or in `document.xml`/`footnotes`/`endnotes`/`comments`.
  - In `header*.xml`/`footer*.xml` (`is_hf`):
    - If `behindDoc in ("1", "true")`: return `True` **unless** explicitly excluded as a non-watermark header/footer banner, corner logo, or border frame:
      - Empty border frame: `<wps:wsp>` with `<a:noFill/>`, no `<wps:txbx>`/`<a:t>` text, no `<pic:pic>`/`<a:blip>`, and no watermark name.
      - Header/footer edge banner: `<wp:extent>` has `cy < 1_400_000` and `<wp:positionV>` places it in top/bottom edge (`align in ("top", "bottom")` or `posOffset < 1_100_000` from page/topMargin) without watermark name/washout/alpha/diagonal rotation.
      - Corner logo: `<wp:extent>` has `max(cx, cy) < 1_800_000` and `<wp:positionH>`/`<wp:positionV>` align to non-center corner (`align in ("left", "right")` and `align in ("top", "bottom")`, never `center`) without watermark name/washout/alpha (`<a:alphaModFix amt<=65000>`, `<a:alpha>`, `<a:alphaMod>`) or diagonal `<a:xfrm rot>` (`abs(int(rot)) % 5_400_000 != 0`).
    - If `behindDoc` is `"0"`/omitted in `is_hf`: match when `extent >= 1_800_000 x 1_200_000` (or omitted) AND centered (`positionH/align == "center"` or `positionV/align == "center"`) AND carries watermark washout (`<a:lum>`), low alpha (`amt <= 65000`), or diagonal `<a:xfrm rot>`.
- `_is_background_image_watermark(bg_el)`: `True` iff `<w:background>` contains `<v:imagedata>`, watermark `id`/`o:title`, or `<v:background>`/`<v:fill>` carrying image relationship/source attrs (`r:id`, `o:relid`, `r:embed`, `src`). Solid-color `<v:background fillcolor="..."/>` without image attrs returns `False`.

### 4.2 Execution Order, Schema-Safe Cleanup, & Orphan Media Purge
1. **Execution order in `DocxDarkModeConverter.convert()`**:
   - Parse `doc_root`, `w_ns`, `r_ns`, `settings_root`, `palette`.
   - Evaluate `already_dark = self._is_already_dark(...)`.
   - If `self.watermarks == "remove"`:
     - Run `_strip_docx_watermarks(entries, doc_root, w_ns, r_ns)` **before** `_set_document_background`, `_collect_media_contexts`, `_adapt_media_entries`, and `_process_wml_tree` (mutating `doc_root` in-place AND updating `entries["word/document.xml"]` + modified header/footer/WML parts).
   - If `already_dark and not force`:
     - If `self.watermarks == "remove"` and `stats["watermarks_removed"] > 0`: write updated `entries` via `zipfile.ZipFile(tmp_path, "w", ...)` (emitting `ProgressUpdate("Writing DOCX", 0, None)`), `stats["skipped_dark"] = 1`, return `stats`.
     - Else: `shutil.copyfile(input_path, tmp_path)`, `stats["skipped_dark"] = 1`, return `stats`.
2. **Schema-safe XML removal**:
   - `<mc:AlternateContent>`: if `<mc:Choice>` or `<mc:Fallback>` contains a watermark, remove the entire `<mc:AlternateContent>` (counted as `1`).
   - `<w:sdt>`: if `_is_sdt_watermark` is `True`, remove `<w:sdt>` (counted as `1`).
   - `<w:pict>`: remove only watermark `<v:shape>`/`<v:group>` children (plus unreferenced `<v:shapetype>` definitions); remove `<w:pict>` itself only if no drawable children remain (`1` count per removed watermark shape/group).
   - `<w:drawing>`: remove if watermark (`1` count).
   - Run & block cleanup: remove emptied `<w:r>` (only `<w:rPr>` or no children); remove emptied `<w:p>` (no children other than `<w:pPr>` without `<w:sectPr>`) only if enclosing `<w:hdr>`, `<w:ftr>`, `<w:tc>`, `<w:txbxContent>`, `<w:sdtContent>`, or `<w:body>` retains at least one other block (`p`, `tbl`, `sdt`). If removing `<w:sdt>` leaves any block container (`hdr`, `ftr`, `tc`, `txbxContent`, `body`) with zero blocks (`p`/`tbl`/`sdt`), insert `<w:p/>` in `w_ns` (immediately before `<w:sectPr>` in `<w:body>`).
3. **Orphan `.rels` & `word/media/*` purge**:
   - Collect removed relationship IDs (`R_TRANS`, `R_STRICT` `embed`/`id`/`link`, `O_NS:relid`, and bare `id`) from removed watermark nodes (and from `_is_background_image_watermark` before `_set_document_background` wipes children).
   - For each modified XML part, scan remaining XML attributes; remove unreferenced watermark `<Relationship>` entries (ignoring `TargetMode="External"`) from its `.rels` file, recording normalized zip targets (`unquote` + `posixpath.normpath`) into `removed_media_candidates`.
   - Scan all remaining `.rels` files across the archive (using `posixpath.dirname(posixpath.dirname(rpath))` for `word/_rels/*` and `word/*/_rels/*`, `""` for `_rels/.rels`); delete any file in `removed_media_candidates` whose normalized path has zero remaining `.rels` references, along with any matching `<Override PartName="/...">` in `[Content_Types].xml`.

---

## 5. Verification Acceptance Criteria
- Automated pytest suite (`tests/test_watermarks.py`) verifies:
  1. **Default-off invariant** across CLI and converters (`--watermarks` default is `"dim"`, `watermarks_removed == 0`; invalid mode raises `ValueError` / `EXIT_USAGE (2)`).
  2. **PDF coverage**: Layer 1–5 types (Images, `/ImageMask`, `/SMask /Decode [1, 0]`, shared logo split, Forms with `/PieceInfo`/`/Group /S /Transparency` + inherited color/full-page `/BBox`, `/Artifact /Watermark`, `/OCG`/`/OCMD` hidden+visible, diagonal/horizontal/per-glyph/mixed `BT..ET` with `'`/`"`/`TJ`, `/Watermark`+`/Stamp`+`/Popup`, and print-driver flattened outlined-glyph Bézier paths in `/Artifact /Footer` and `q cm gs rg ... f* Q`, compound single-`f*` diagonal words, vertical `90°`, `B`/`B*`, rotated thin `re` stems, and Layer 5 inside kept Forms), `vector`/`raster`/`auto` fallback, `enhance="auto"` non-promotion of removed watermarks, already-dark PDF re-run, residual byte purge, and false-positive guards (chart axes, `fill_between` bands, uniform/mixed scatter plots, 4-circle `Multiply` Venn diagrams, rounded-rect flowcharts, pie charts, corner logos, dark banners, already-dark pale curved logos, headers/footers).
  3. **DOCX coverage**: `<w:sdt>` Watermarks, VML `PowerPlusWaterMarkObject`/`WordPictureWatermark`/`<v:shapetype>`, `<mc:AlternateContent>`, DrawingML (`behindDoc="1"`/`"0"`, `<wps:wsp>`, `<asvg:svgBlip>`), `<w:background>` image, Strict OOXML, shared media preservation vs orphan purge, empty header/body schema validity, already-dark `.docx` `--force --watermarks remove`, corner/banner protections, and LibreOffice `--to pdf` `audit_pdf_pixels` verification.
  4. **CLI & scale**: `--watermarks remove`, `--remove-watermarks`, conflict rejection, batch/recursive PDF+DOCX, progress callbacks, and `< 200 MB` `tracemalloc` on 50+ page PDFs.
