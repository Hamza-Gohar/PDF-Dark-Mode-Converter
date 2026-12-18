"""CLI and cross-platform desktop file-picker entrypoint for PDF-Dark-Mode-Converter."""

from __future__ import annotations

import argparse
import getpass
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import pikepdf

from .colors import THEMES, rgb_to_hex
from .converter import DarkModeConverter
from .docx_converter import DocxDarkModeConverter, EncryptedDocxError, export_docx_to_pdf
from .progress import TerminalProgress

DARK_SUFFIX = " (Dark Mode)"
EXIT_OK = 0
EXIT_ERROR = 1
EXIT_USAGE = 2
EXIT_PASSWORD = 3


def _collect_inputs(
    raw_inputs: List[str],
    force: bool,
    to_fmt: str = "auto",
    out_ext: str = "",
    recursive: bool = False,
    exclude_dir: Optional[Path] = None,
) -> List[Tuple[Path, Optional[Path]]]:
    """Expand files/directories into deduplicated (path, relative_subdir_or_None) inputs."""
    found: List[Tuple[Path, Optional[Path]]] = []
    seen: set[Path] = set()
    for item in raw_inputs:
        p = Path(item).expanduser()
        if not p.exists():
            print(f"[warn] Path not found, skipping: {p}", file=sys.stderr)
            continue
        if p.is_dir():
            raw_cands = sorted(p.rglob("*") if recursive else p.iterdir())
            candidates: List[Tuple[Path, Optional[Path]]] = []
            for cand in raw_cands:
                if not cand.is_file() or cand.suffix.lower() not in (".pdf", ".docx"):
                    continue
                if exclude_dir is not None:
                    try:
                        cand.resolve().relative_to(exclude_dir)
                        continue
                    except ValueError:
                        pass
                rel_sub = cand.parent.relative_to(p) if recursive else None
                if rel_sub == Path("."):
                    rel_sub = None
                candidates.append((cand, rel_sub))
        else:
            candidates = [(p, None)]
        for cand, rel_sub in candidates:
            if cand.name.startswith("~$"):
                continue
            resolved = cand.resolve()
            if resolved in seen:
                continue
            is_docx_to_pdf = cand.suffix.lower() == ".docx" and (to_fmt == "pdf" or out_ext == ".pdf")
            if not force and cand.stem.endswith(DARK_SUFFIX) and not is_docx_to_pdf:
                continue
            seen.add(resolved)
            found.append((cand, rel_sub))
    return found


def _has_graphical_session() -> bool:
    if sys.platform in ("win32", "darwin"):
        return True
    return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


def _pick_files_desktop() -> Optional[tuple[List[str], Optional[str]]]:
    """Prompt for PDF files (and optional theme) via zenity on Linux or tkinter fallback."""
    if not _has_graphical_session():
        return None

    zenity = shutil.which("zenity")
    if zenity:
        res = subprocess.run(
            [
                zenity,
                "--file-selection",
                "--multiple",
                "--separator=\n",
                "--title=Select PDF or DOCX file(s) to convert to Dark Mode",
                "--file-filter=Documents (*.pdf, *.docx) | *.pdf *.PDF *.docx *.DOCX",
                "--file-filter=PDF documents (*.pdf) | *.pdf *.PDF",
                "--file-filter=Word documents (*.docx) | *.docx *.DOCX",
            ],
            capture_output=True,
            text=True,
        )
        if res.returncode != 0 or not res.stdout.strip():
            return ([], None)
        files = [line.strip() for line in res.stdout.splitlines() if line.strip()]

        # Optional quick theme selector with default pre-selected
        t_args = [
            zenity,
            "--list",
            "--radiolist",
            "--title=Choose Eye-Comfort Theme",
            "--text=Select dark-mode palette:",
            "--width=560",
            "--height=260",
            "--column=Pick",
            "--column=Theme",
            "--column=Description",
        ]
        for idx, (tname, th) in enumerate(THEMES.items()):
            t_args.extend(["TRUE" if idx == 0 else "FALSE", tname, th.description])
        t_res = subprocess.run(t_args, capture_output=True, text=True)
        chosen_theme = t_res.stdout.strip() if t_res.returncode == 0 and t_res.stdout.strip() else "warm-charcoal"
        return (files, chosen_theme)

    # Cross-platform tkinter fallback (Windows / macOS / Linux with python3-tk)
    try:
        import tkinter as tk
        from tkinter import filedialog

        root = tk.Tk()
        root.withdraw()
        selected = filedialog.askopenfilenames(
            title="Select PDF or DOCX file(s) to convert to Dark Mode",
            filetypes=[
                ("Documents", "*.pdf *.PDF *.docx *.DOCX"),
                ("PDF files", "*.pdf *.PDF"),
                ("Word files", "*.docx *.DOCX"),
                ("All files", "*.*"),
            ],
        )
        root.destroy()
        return (list(selected), "warm-charcoal")
    except Exception:
        return None


def _default_output_path(
    inp: Path,
    out_dir: Optional[Path],
    target_ext: str,
    rel_subpath: Optional[Path] = None,
) -> Path:
    stem = inp.stem if inp.stem.endswith(DARK_SUFFIX) else f"{inp.stem}{DARK_SUFFIX}"
    base_dir = out_dir if out_dir is not None else inp.parent
    target_dir = (base_dir / rel_subpath) if (out_dir is not None and rel_subpath is not None) else base_dir
    return target_dir / f"{stem}{target_ext}"


class _StoreWatermarkMode(argparse.Action):
    """Store --watermarks value while recording explicit CLI presence."""

    def __call__(self, parser, namespace, values, option_string=None):
        setattr(namespace, self.dest, values)
        setattr(namespace, "_watermarks_explicit", True)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="darkpdf",
        description="Convert PDF and DOCX documents (Urdu, Arabic, English, CJK, tables, diagrams, and scans) into eye-friendly dark mode.",
    )
    parser.set_defaults(_watermarks_explicit=False)
    parser.add_argument("inputs", nargs="*", help="PDF/DOCX file(s) or folder(s) containing PDFs/DOCXs.")
    parser.add_argument(
        "--theme",
        default="warm-charcoal",
        choices=list(THEMES.keys()),
        help="Eye-comfort color theme (default: warm-charcoal).",
    )
    parser.add_argument(
        "--mode",
        default="auto",
        choices=["auto", "vector", "raster"],
        help="PDF conversion engine: auto (vector + raster fallback), vector, or raster (default: auto).",
    )
    parser.add_argument(
        "--to",
        default="auto",
        choices=["auto", "docx", "pdf"],
        help="Target format for .docx inputs: auto/docx (.docx) or pdf (requires LibreOffice). Default: auto.",
    )
    parser.add_argument(
        "--watermarks",
        default="dim",
        choices=["dim", "keep-original", "remove"],
        action=_StoreWatermarkMode,
        help="Watermark handling: dim (remove white halo & soften, default), keep-original, or remove (strip watermarks completely).",
    )
    parser.add_argument(
        "--remove-watermarks",
        action="store_true",
        help="Completely remove watermarks from PDF and DOCX files (shorthand for --watermarks remove; off by default).",
    )
    parser.add_argument(
        "--dpi",
        type=int,
        default=220,
        help="Rendering DPI for PDF raster mode/fallback (default: 220).",
    )
    parser.add_argument(
        "--enhance",
        default="auto",
        choices=["auto", "always", "off"],
        help="Adaptive heading hierarchy, safe boldness, bookmarks & links for flat PDFs (default: auto).",
    )
    parser.add_argument(
        "--recursive",
        "-r",
        action="store_true",
        help="Recursively scan input directories for PDF and DOCX files.",
    )
    parser.add_argument(
        "--lo-timeout",
        type=int,
        default=120,
        help="Timeout in seconds for LibreOffice --to pdf export (default: 120).",
    )
    parser.add_argument("--out", type=str, default=None, help="Explicit output file path (single input only).")
    parser.add_argument("--out-dir", type=Path, default=None, help="Directory to write converted files into.")
    parser.add_argument("--password", default=None, help="Password for encrypted PDFs.")
    parser.add_argument(
        "--force",
        action="store_true",
        help="Overwrite existing output files and include files already ending in '(Dark Mode)'.",
    )
    parser.add_argument("--quiet", "-q", action="store_true", help="Suppress per-file progress output.")
    parser.add_argument(
        "--no-progress",
        action="store_true",
        help="Disable live terminal progress and ETA display.",
    )
    parser.add_argument("--list-themes", action="store_true", help="Print available themes and exit.")
    parser.add_argument("--version", action="store_true", help="Print version and exit.")
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.version:
        from . import __version__

        print(f"pdf-dark-mode-converter {__version__}")
        return EXIT_OK

    if args.list_themes:
        for name, th in THEMES.items():
            print(
                f"{name:15s} | bg={rgb_to_hex(th.bg)} ink={rgb_to_hex(th.primary_ink)} "
                f"card={rgb_to_hex(th.surface_card)} border={rgb_to_hex(th.border)} | {th.description}"
            )
        return EXIT_OK

    if args.dpi <= 0 or args.dpi > 1200:
        print(f"[error] --dpi must be between 1 and 1200 (got {args.dpi}).", file=sys.stderr)
        return EXIT_USAGE

    if args.lo_timeout <= 0:
        print(f"[error] --lo-timeout must be a positive integer (got {args.lo_timeout}).", file=sys.stderr)
        return EXIT_USAGE

    if args.remove_watermarks and getattr(args, "_watermarks_explicit", False) and args.watermarks in ("dim", "keep-original"):
        print(
            f"[error] --remove-watermarks conflicts with --watermarks {args.watermarks}.",
            file=sys.stderr,
        )
        return EXIT_USAGE
    chosen_watermarks = "remove" if args.remove_watermarks else args.watermarks

    out_arg: Optional[Path] = None
    if args.out is not None:
        raw_out = args.out
        has_trailing_sep = raw_out == "" or raw_out.endswith(("/", os.sep)) or bool(os.altsep and raw_out.endswith(os.altsep))
        if has_trailing_sep:
            print(f"[error] --out must be a file path, not a directory (use --out-dir): {raw_out!r}", file=sys.stderr)
            return EXIT_USAGE
        out_arg = Path(raw_out).expanduser()
        if out_arg.exists() and out_arg.is_dir():
            print(f"[error] --out must be a file path, not an existing directory (use --out-dir): {out_arg}", file=sys.stderr)
            return EXIT_USAGE

    out_dir_arg: Optional[Path] = args.out_dir.expanduser() if args.out_dir is not None else None
    if out_dir_arg is not None and out_dir_arg.exists() and not out_dir_arg.is_dir():
        print(f"[error] --out-dir exists and is not a directory: {out_dir_arg}", file=sys.stderr)
        return EXIT_USAGE

    used_gui = False
    raw_inputs = list(args.inputs)
    chosen_theme = args.theme

    if not raw_inputs:
        picked = _pick_files_desktop()
        if picked is None:
            parser.print_help()
            return EXIT_OK
        files, picked_theme = picked
        if not files:
            return EXIT_OK
        raw_inputs = files
        if picked_theme in THEMES:
            chosen_theme = picked_theme
        used_gui = True

    out_ext_arg = out_arg.suffix.lower() if out_arg is not None else ""
    exclude_dir = out_dir_arg.resolve() if (args.recursive and out_dir_arg is not None) else None
    docs = _collect_inputs(
        raw_inputs,
        force=args.force,
        to_fmt=args.to,
        out_ext=out_ext_arg,
        recursive=args.recursive,
        exclude_dir=exclude_dir,
    )
    if not docs:
        print(
            "No eligible PDF or DOCX files found (use --force to include '*(Dark Mode).*').",
            file=sys.stderr,
        )
        return EXIT_ERROR

    if out_arg is not None and len(docs) > 1:
        print("[error] --out can only be used with a single input file (use --out-dir for batch).", file=sys.stderr)
        return EXIT_USAGE

    if out_arg is not None and args.to != "auto":
        if args.to == "docx" and out_ext_arg and out_ext_arg != ".docx":
            print(f"[error] --to docx conflicts with --out extension '{out_arg.suffix}'.", file=sys.stderr)
            return EXIT_USAGE
        if args.to == "pdf" and out_ext_arg and out_ext_arg != ".pdf":
            print(f"[error] --to pdf conflicts with --out extension '{out_arg.suffix}'.", file=sys.stderr)
            return EXIT_USAGE

    for inp, _ in docs:
        inp_ext = inp.suffix.lower()
        if inp_ext == ".pdf" and (args.to == "docx" or out_ext_arg == ".docx"):
            print(f"[error] Cannot convert PDF input to .docx: {inp}", file=sys.stderr)
            return EXIT_USAGE

    if out_dir_arg is not None:
        out_dir_arg.mkdir(parents=True, exist_ok=True)

    errors = 0
    password_errors = 0
    converted_paths: List[Path] = []
    planned_outputs: set[Path] = set()
    reporter = TerminalProgress(enabled=(not args.quiet) and (not args.no_progress))
    reporter.begin_batch(len(docs))
    progress_cb = reporter if reporter.enabled else None

    for file_idx, (inp, rel_sub) in enumerate(docs, start=1):
        inp_ext = inp.suffix.lower()
        if inp_ext == ".docx":
            want_pdf = (args.to == "pdf") or (args.to == "auto" and out_ext_arg == ".pdf")
            target_ext = ".pdf" if want_pdf else ".docx"
        elif inp_ext == ".pdf":
            target_ext = ".pdf"
        else:
            reporter.clear()
            print(f"[error] Unsupported input file type '{inp.suffix}': {inp}", file=sys.stderr)
            errors += 1
            continue

        out_path = out_arg if out_arg is not None else _default_output_path(inp, out_dir_arg, target_ext, rel_subpath=rel_sub)
        out_path.parent.mkdir(parents=True, exist_ok=True)

        if inp.resolve() == out_path.resolve():
            reporter.clear()
            print(f"[error] Refusing to overwrite input file in place: {inp}", file=sys.stderr)
            errors += 1
            continue

        resolved_out = out_path.resolve()
        if resolved_out in planned_outputs:
            reporter.clear()
            print(f"[error] Output path collision in batch (skipping {inp.name}): {out_path}", file=sys.stderr)
            errors += 1
            continue
        planned_outputs.add(resolved_out)

        if out_path.exists() and not args.force:
            reporter.clear()
            if not args.quiet:
                print(f"[skip] Output already exists (pass --force to overwrite): {out_path}", flush=True)
            continue

        reporter.begin_file(file_idx, inp.name)

        if inp_ext == ".docx":
            docx_conv = DocxDarkModeConverter(theme_name=chosen_theme, watermarks=chosen_watermarks)
            tmp_dark_docx: Optional[Path] = None
            try:
                if target_ext == ".pdf":
                    tmp_dark_docx = out_path.with_suffix(".dark_export.tmp.docx")
                    stats = docx_conv.convert(inp, tmp_dark_docx, force=False, progress_callback=progress_cb)
                    export_docx_to_pdf(tmp_dark_docx, out_path, timeout=args.lo_timeout, progress_callback=progress_cb)
                else:
                    stats = docx_conv.convert(inp, out_path, force=False, progress_callback=progress_cb)

                reporter.clear()
                converted_paths.append(out_path)
                if not args.quiet:
                    wm_stat = (
                        f"watermarks_removed={stats['watermarks_removed']}"
                        if chosen_watermarks == "remove"
                        else f"watermarks_dimmed={stats['watermarks_dimmed']}"
                    )
                    print(
                        f"[ok] {inp.name} -> {out_path.name} "
                        f"(parts={stats['parts_updated']}, images={stats['images_adapted']}, "
                        f"skipped_dark={stats['skipped_dark']}, {wm_stat}, "
                        f"theme={chosen_theme})",
                        flush=True,
                    )
            except EncryptedDocxError as exc:
                reporter.clear()
                password_errors += 1
                print(f"[error] {exc}: {inp}", file=sys.stderr)
            except Exception as exc:
                reporter.clear()
                errors += 1
                print(f"[error] Failed to convert {inp}: {exc}", file=sys.stderr)
            finally:
                reporter.clear()
                if tmp_dark_docx is not None and tmp_dark_docx.exists():
                    try:
                        tmp_dark_docx.unlink()
                    except OSError:
                        pass
            continue

        converter = DarkModeConverter(
            theme_name=chosen_theme,
            mode=args.mode,
            watermarks=chosen_watermarks,
            raster_dpi=args.dpi,
            enhance=args.enhance,
        )

        pw = args.password
        try:
            try:
                stats = converter.convert(inp, out_path, password=pw, progress_callback=progress_cb)
            except pikepdf.PasswordError:
                if pw is None and sys.stdin.isatty():
                    reporter.clear()
                    reporter.pause()
                    try:
                        pw = getpass.getpass(f"Password for {inp.name}: ")
                    except (EOFError, KeyboardInterrupt):
                        print(file=sys.stderr)
                        pw = None
                    finally:
                        reporter.resume()
                    if pw is None:
                        raise
                    stats = converter.convert(inp, out_path, password=pw, progress_callback=progress_cb)
                else:
                    raise

            reporter.clear()
            converted_paths.append(out_path)
            if stats.get("stripped_encryption") and not args.quiet:
                print(
                    f"[warn] Source PDF was encrypted; output saved unencrypted: {out_path.name}",
                    file=sys.stderr,
                    flush=True,
                )
            if not args.quiet:
                extra_parts = []
                if stats.get("pages_enhanced", 0):
                    extra_parts.append(f"enhanced={stats['pages_enhanced']}")
                if stats.get("outlines_added", 0):
                    extra_parts.append(f"bookmarks={stats['outlines_added']}")
                if stats.get("links_added", 0):
                    extra_parts.append(f"links={stats['links_added']}")
                extra_str = (", " + ", ".join(extra_parts)) if extra_parts else ""
                wm_stat = (
                    f"watermarks_removed={stats['watermarks_removed']}"
                    if chosen_watermarks == "remove"
                    else f"watermarks_dimmed={stats['watermarks_dimmed']}"
                )
                print(
                    f"[ok] {inp.name} -> {out_path.name} "
                    f"(pages={stats['pages']}, vector={stats['vector_pages']}, "
                    f"raster={stats['raster_pages']}, skipped_dark={stats['skipped_dark']}, "
                    f"{wm_stat}{extra_str}, theme={chosen_theme})",
                    flush=True,
                )
        except pikepdf.PasswordError:
            reporter.clear()
            password_errors += 1
            print(f"[error] Encrypted PDF requires a valid --password: {inp}", file=sys.stderr)
        except Exception as exc:
            reporter.clear()
            errors += 1
            print(f"[error] Failed to convert {inp}: {exc}", file=sys.stderr)
        finally:
            reporter.clear()

    if used_gui and converted_paths:
        zenity = shutil.which("zenity")
        if zenity:
            msg = "Converted to Dark Mode:\n" + "\n".join(str(p) for p in converted_paths[:10])
            subprocess.run([zenity, "--info", "--title=Dark Mode Conversion Complete", f"--text={msg}"], check=False)

    if errors:
        return EXIT_ERROR
    if password_errors:
        return EXIT_PASSWORD
    return EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())
