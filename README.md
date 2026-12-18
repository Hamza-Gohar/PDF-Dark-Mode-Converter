# PDF Dark Mode Converter (`darkpdf`)

[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)
[![OKLab Contrast](https://img.shields.io/badge/OKLab_Contrast-13.5%3A1_WCAG_AAA-2EA44F)](README.md#why-use-this-instead-of-naive-pdf-color-inverters)

Convert any PDF or Word (`.docx`) document—textbooks, academic papers, Urdu/Arabic Nastaliq RTL documents, CJK/Devanagari books, complex tables, charts, UI slides, and scanned documents—into an eye-friendly dark-mode PDF or editable dark-mode `.docx` without breaking fonts, ligatures, diacritics, layout, bookmarks, or searchable text.

![Real PDF Dark Mode Converter before and after comparison using public-domain RTL Urdu/Arabic typography and CC BY 4.0 two-column academic diagrams and tables](assets/before-after-dark-mode.png)

*Preview documents converted with `darkpdf`: [Library of Congress Urdu Romanization Table](https://www.loc.gov/catdir/cpso/romanization/urdu.pdf) (Public Domain) and Jiang et al., [Mistral 7B (arXiv:2310.06825)](https://arxiv.org/abs/2310.06825) ([CC BY 4.0](https://creativecommons.org/licenses/by/4.0/)).*

---

## Why Use This Instead of Naive PDF Color Inverters?

Most PDF dark-mode extensions and simple inverters invert raw RGB values (`1 - x`), which causes harsh eye strain and visual defects:

| Problem with Naive Inverters | How `PDF-Dark-Mode-Converter` Solves It |
|---|---|
| **Pure `#FFFFFF` on `#000000` glare** (21:1 contrast triggers halation around thin strokes) | Uses warm charcoal (`#16181D`) + soft parchment ivory (`#E6E0D4`, **13.5:1 WCAG AAA**) tuned in perceptual **OKLab** space |
| **Broken Urdu / Arabic Nastaliq & harakaat** (when tools extract and re-render text) | Rewrites PDF content streams directly via `pikepdf`, keeping embedded `CIDFont` / `Type3` glyphs, ligatures, dots, and diacritics intact |
| **Painful red edge vibration** (chromostereopsis from `#FF0000` on dark canvas) | Maps saturated reds to soft coral (`#E08C80`) and shifts dark navies to calm cerulean (`#7EAFEC`) while preserving semantic hues |
| **Blinding table wireframes & lost row shading** | Separates orthogonal table gridlines (`#3F4654`) from text ink and keeps zebra-striped rows (`#16181D` / `#1B1E25`) and header cells (`#252E40`) distinct |
| **Inverted dark banners, photos, and gradients** | Tracks painted Z-order surfaces so dark banners (`#1B2A4A`) stay dark with light text, 2-stop gradients adapt in vector mode, and photos keep natural colors |
| **Pale halo rings or intrusive watermarks** | Converts white-backed translucent watermarks into halo-free low-opacity (`<= 0.08`) ink masks by default, or removes PDF & DOCX watermarks completely with `--remove-watermarks` / `--watermarks remove` |
| **Scanned books & OCR PDFs** | Detects scanned pages/diagrams automatically, smooths uneven lighting, tone-maps via a chunked 33³ OKLab 3D LUT, and preserves invisible `3 Tr` OCR layers |

---

## Eye-Comfort Themes

![Real output comparison of Original Light PDF against warm-charcoal, sepia-night, and midnight-slate themes on color charts and tables](assets/themes-comparison.png)

| Theme Flag | Canvas | Body Ink | Best For |
|---|---|---|---|
| `warm-charcoal` *(default)* | `#16181D` | `#E6E0D4` | Long reading sessions with zero pure-black glare |
| `sepia-night` | `#1A1714` | `#E7DEC8` | Late-night study with lowest blue-light emission |
| `midnight-slate` | `#12161F` | `#E2E7F0` | Cool deep-slate reading aesthetic |
| `oled-soft` | `#0B0C0E` | `#DFD9CE` | AMOLED tablets and OLED screens without harsh `#FFFFFF` bloom |

---

## Installation

Works on **Linux, macOS, and Windows** with zero external binary dependencies (`poppler` is not required).

> **New to terminals or starting on a blank machine?** See the step-by-step [Beginner Installation & Auto-Update Guide (INSTALL.md)](INSTALL.md) for zero-prerequisite setup and automatic GitHub updates on Windows, macOS, and Linux.

### Option 1: Install globally with `uv` or `pipx` (recommended)
```bash
uv tool install git+https://github.com/Hamza-Gohar/PDF-Dark-Mode-Converter.git
# or with pipx:
pipx install git+https://github.com/Hamza-Gohar/PDF-Dark-Mode-Converter.git
```

### Option 2: Install via `pip`
```bash
pip install git+https://github.com/Hamza-Gohar/PDF-Dark-Mode-Converter.git
```

### Option 3: Run directly from source clone
```bash
git clone https://github.com/Hamza-Gohar/PDF-Dark-Mode-Converter.git
cd PDF-Dark-Mode-Converter
python -m venv .venv
source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -e .
```

### Option 4: Global editable install (auto-picks up `git pull` & local edits)
```bash
uv tool install --editable /path/to/PDF-Dark-Mode-Converter
# or with pipx:
pipx install --editable /path/to/PDF-Dark-Mode-Converter
```

---

## Updating & Reinstalling

Whether you need to reinstall depends on how `darkpdf` was installed:

| Install Type | Reinstall after update? | Command to update |
|---|---|---|
| **`uv tool install`** *(snapshot)* | **Yes** | `uv tool upgrade pdf-dark-mode-converter` (or `uv tool install --reinstall git+https://github.com/Hamza-Gohar/PDF-Dark-Mode-Converter.git`) |
| **`pipx install`** *(snapshot)* | **Yes** | `pipx upgrade pdf-dark-mode-converter` |
| **`pip install git+...`** *(non-editable)* | **Yes** | `pip install --upgrade --force-reinstall git+https://github.com/Hamza-Gohar/PDF-Dark-Mode-Converter.git` |
| **`-e` / `--editable` clone or `./darkpdf`** | **No** *(code changes apply immediately; only re-run if `pyproject.toml` dependencies change)* | `git pull` (plus `pip install -e .` or `uv pip install -e .` if dependencies changed) |

Check which install your shell is using at any time:
```bash
darkpdf --version
which darkpdf        # Linux / macOS
where darkpdf        # Windows
```

---

## Usage

### Convert a single PDF or `.docx`
```bash
darkpdf "document.pdf"
# Output: "document (Dark Mode).pdf"

darkpdf "notes.docx"
# Output: "notes (Dark Mode).docx" (editable Word file; zero external binaries required)

# Optional: export a .docx straight to dark-mode PDF (requires LibreOffice on PATH)
darkpdf "notes.docx" --to pdf
# Output: "notes (Dark Mode).pdf"
```

### Batch convert multiple files or an entire folder
```bash
darkpdf *.pdf *.docx
darkpdf ./study_notes/ --out-dir ./dark_notes/
```
Files already ending in `(Dark Mode).pdf` or `(Dark Mode).docx`, Word lock files (`~$*.docx`), and already-dark pages/documents are skipped automatically unless `--force` is passed.

### Choose a theme, handle encrypted PDFs, or force raster mode
```bash
# Late-night warm sepia theme
darkpdf "book.pdf" --theme sepia-night

# Password-protected PDF
darkpdf "locked.pdf" --password "your-password"

# Force high-DPI raster conversion (useful for complex artwork)
darkpdf "slides.pdf" --mode raster --dpi 250
```

### Zero-Argument Desktop Picker
Running `darkpdf` with no arguments on a graphical desktop opens a file picker (`zenity` with theme selector on Linux, or native `tkinter` file dialog on Windows/macOS). On headless terminals it prints CLI help.

---

## CLI Reference

```text
darkpdf [INPUTS...] [OPTIONS]

Options:
  --theme {warm-charcoal,sepia-night,midnight-slate,oled-soft}
                        Eye-comfort color theme (default: warm-charcoal)
  --mode {auto,vector,raster}
                        PDF conversion engine (default: auto)
  --to {auto,docx,pdf}  Target format for .docx inputs (pdf requires LibreOffice; default: auto)
  --watermarks {dim,keep-original,remove}
                        dim removes white watermark halos & lowers opacity (default: dim); remove strips watermarks completely
  --remove-watermarks   Completely remove watermarks from PDF and DOCX files (shorthand for --watermarks remove; off by default)
  --dpi N               DPI when raster fallback or --mode raster runs (default: 220)
  --enhance {auto,always,off}
                        Adaptive heading hierarchy, safe boldness, bookmarks & links for flat PDFs (default: auto)
  -r, --recursive       Recursively scan input directories for PDF and DOCX files
  --lo-timeout N        Timeout in seconds for LibreOffice --to pdf export (default: 120)
  --out FILE            Explicit output path (single input only)
  --out-dir DIR         Output directory for batch conversion
  --password PASSWORD   Password for encrypted PDFs (prompts on TTY if omitted)
  --force               Overwrite existing outputs and re-process Dark Mode files
  -q, --quiet           Suppress per-file progress and summary logs
  --no-progress         Disable live terminal progress bar and ETA output
  --list-themes         Print theme hex values and exit
  --version             Show package version and exit
```

---

## How the Architecture Works

1. **Per-Page Inspector & Opt-In PDF Watermark Remover (`darkpdf_core/converter.py`)**: Checks for already-dark backgrounds, collects cross-page watermark statistics, inspects `Type 3` glyph usage, and detects unsupported shadings/tiling patterns inside pages and nested `Form` XObjects. When `--remove-watermarks` (`--watermarks remove`) is enabled, runs a four-layer removal pre-pass across `/Artifact /Watermark` / `/OCG` / annotations, alpha/`/SMask`/`/ImageMask`/`Multiply` images, diagonal or transparency-group `Form` XObjects, and `BT..ET` text clusters while preserving underlying body text, chart labels, and un-flagged corner logos.
2. **Adaptive Enhancement & Interactivity (`darkpdf_core/enhancer.py`)**: When `--enhance auto` detects a flat monochrome PDF without existing color hierarchy or bookmarks, classifies document headings across single/multi-column layouts and RTL/LTR scripts, adds theme-harmonious heading colors, collision-checked accent rules, safe `2 Tr` faux-bold (skipping delicate calligraphic/complex scripts), hierarchical `/Outlines` bookmarks, and non-overlapping `/Link` annotations (web URLs, offset-calibrated TOC rows, and unique cross-references) without overwriting existing colors, banners, bookmarks, or links.
3. **Deferred Paint-Time Stream Rewriter**: Tracks `q/Q` graphics state, affine CTM transforms, clip intersections (`W`/`W*`/`n`), color spaces (`DeviceGray`, `DeviceRGB`, `DeviceCMYK`, `ICCBased`, `Indexed`, `Separation`, `CalGray`/`CalRGB`), and a Z-ordered painted surface stack—resolving each element's role (`text`, `surface`, `border`) at paint time.
4. **Vector Gradients, Inline Images, & Annotations**: Rewrites 2-stop `ShadingType` 2/3 gradients and `PatternType 2` CSS linear gradients in vector mode, promotes glare-heavy inline charts (`BI..ID..EI`), adapts `/Highlight`/`/Ink`/`/AP` annotations while preserving `/Link` hyperlinks, and falls back to in-process `pypdfium2` rendering only for unsupported mesh shadings or tiling patterns.
5. **Perceptual OKLab Image & Scan Engine (`darkpdf_core/colors.py`, `darkpdf_core/images.py`)**: Distinguishes light-background scans/diagrams from natural photos, cleans black scanner-lid outer borders, lifts washed-out scan ink, flattens uneven scan illumination, and applies a chunked 33³ OKLab 3D LUT with WCAG contrast verification.
6. **OOXML `.docx` Engine (`darkpdf_core/docx_converter.py`)**: Parses Word XML parts (`document.xml`, `styles.xml`, `settings.xml`, `theme1.xml`, headers/footers, footnotes/endnotes, comments, charts) under Strict and Transitional OOXML schemas, maintains ECMA-376 child-element order so RTL Nastaliq shaping stays intact, resolves `themeColor`/`tblStylePr`/`basedOn` surfaces and highlights (`>= 7.0:1` contrast), dims VML/DrawingML watermarks by default (or removes `<w:sdt>`, `<mc:AlternateContent>`, VML, DrawingML/`<asvg:svgBlip>`, and image `<w:background>` watermarks plus orphaned `.rels` and `word/media/*` parts when `--remove-watermarks` is set), and clones adapted `word/media/*` assets per lighting context.

---

## Testing & Visual Quality Audit

```bash
pip install -e ".[dev]"
pytest -v tests/
python tests/verify_pdf.py --run-unit-tests
```

To audit any converted PDF (verifying margin background accuracy, zero glare leaks above `Y_wcag > 0.85`, and minimum ink contrast):
```bash
python tests/verify_pdf.py --pdf "document (Dark Mode).pdf" --theme warm-charcoal
```

See the [Real-World Stress Test & Capability Report](docs/reports/real_world_stress_test.md) for benchmark results, accuracy checks, and known limitations across 375 pages of public specifications, scanned technical notes, RTL tables, and arXiv papers.

---

## License

MIT License — see [LICENSE](LICENSE).
