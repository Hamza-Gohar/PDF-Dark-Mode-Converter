"""CLI and cross-platform desktop file-picker entrypoint for PDF-Dark-Mode-Converter."""

from __future__ import annotations

import argparse
import getpass
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import List, Optional

import pikepdf

from .colors import THEMES, rgb_to_hex
from .converter import DarkModeConverter

DARK_SUFFIX = " (Dark Mode)"
EXIT_OK = 0
EXIT_ERROR = 1
EXIT_USAGE = 2
EXIT_PASSWORD = 3


def _collect_inputs(raw_inputs: List[str], force: bool) -> List[Path]:
    """Expand files/directories into a deduplicated list of PDF paths."""
    found: List[Path] = []
    seen: set[Path] = set()
    for item in raw_inputs:
        p = Path(item).expanduser()
        if not p.exists():
            print(f"[warn] Path not found, skipping: {p}", file=sys.stderr)
            continue
        if p.is_dir():
            candidates = sorted(p.glob("*.pdf")) + sorted(p.glob("*.PDF"))
        else:
            candidates = [p]
        for cand in candidates:
            resolved = cand.resolve()
            if resolved in seen:
                continue
            if not force and cand.stem.endswith(DARK_SUFFIX):
                continue
            seen.add(resolved)
            found.append(cand)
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
                "--title=Select PDF file(s) to convert to Dark Mode",
                "--file-filter=PDF documents (*.pdf) | *.pdf *.PDF",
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
            title="Select PDF file(s) to convert to Dark Mode",
            filetypes=[("PDF files", "*.pdf *.PDF"), ("All files", "*.*")],
        )
        root.destroy()
        return (list(selected), "warm-charcoal")
    except Exception:
        return None


def _default_output_path(inp: Path, out_dir: Optional[Path]) -> Path:
    stem = inp.stem if inp.stem.endswith(DARK_SUFFIX) else f"{inp.stem}{DARK_SUFFIX}"
    target_dir = out_dir if out_dir is not None else inp.parent
    return target_dir / f"{stem}.pdf"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="darkpdf",
        description="Convert any PDF (Urdu, Arabic, English, CJK, tables, diagrams, and scans) into eye-friendly dark mode.",
    )
    parser.add_argument("inputs", nargs="*", help="PDF file(s) or folder(s) containing PDFs.")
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
        help="Conversion engine: auto (vector + raster fallback), vector, or raster (default: auto).",
    )
    parser.add_argument(
        "--watermarks",
        default="dim",
        choices=["dim", "keep-original"],
        help="Watermark handling: dim (remove white halo & soften, default) or keep-original.",
    )
    parser.add_argument(
        "--dpi",
        type=int,
        default=220,
        help="Rendering DPI for raster mode/fallback (default: 220).",
    )
    parser.add_argument("--out", type=Path, default=None, help="Explicit output file path (single input only).")
    parser.add_argument("--out-dir", type=Path, default=None, help="Directory to write converted PDFs into.")
    parser.add_argument("--password", default=None, help="Password for encrypted PDFs.")
    parser.add_argument(
        "--force",
        action="store_true",
        help="Overwrite existing output files and include files already ending in '(Dark Mode).pdf'.",
    )
    parser.add_argument("--quiet", "-q", action="store_true", help="Suppress per-file progress output.")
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

    pdfs = _collect_inputs(raw_inputs, force=args.force)
    if not pdfs:
        print("No eligible PDF files found (use --force to include '*(Dark Mode).pdf').", file=sys.stderr)
        return EXIT_ERROR

    if args.out is not None and len(pdfs) > 1:
        print("[error] --out can only be used with a single input PDF (use --out-dir for batch).", file=sys.stderr)
        return EXIT_USAGE

    if args.out_dir is not None:
        args.out_dir.mkdir(parents=True, exist_ok=True)

    errors = 0
    password_errors = 0
    converted_paths: List[Path] = []

    for inp in pdfs:
        out_path = args.out if args.out is not None else _default_output_path(inp, args.out_dir)
        out_path.parent.mkdir(parents=True, exist_ok=True)

        if inp.resolve() == out_path.resolve():
            print(f"[error] Refusing to overwrite input file in place: {inp}", file=sys.stderr)
            errors += 1
            continue

        if out_path.exists() and not args.force:
            if not args.quiet:
                print(f"[skip] Output already exists (pass --force to overwrite): {out_path}")
            continue

        converter = DarkModeConverter(
            theme_name=chosen_theme,
            mode=args.mode,
            watermarks=args.watermarks,
            raster_dpi=args.dpi,
        )

        pw = args.password
        try:
            try:
                stats = converter.convert(inp, out_path, password=pw)
            except pikepdf.PasswordError:
                if pw is None and sys.stdin.isatty():
                    pw = getpass.getpass(f"Password for {inp.name}: ")
                    stats = converter.convert(inp, out_path, password=pw)
                else:
                    raise

            converted_paths.append(out_path)
            if not args.quiet:
                print(
                    f"[ok] {inp.name} -> {out_path.name} "
                    f"(pages={stats['pages']}, vector={stats['vector_pages']}, "
                    f"raster={stats['raster_pages']}, skipped_dark={stats['skipped_dark']}, "
                    f"watermarks_dimmed={stats['watermarks_dimmed']}, theme={chosen_theme})"
                )
        except pikepdf.PasswordError:
            password_errors += 1
            print(f"[error] Encrypted PDF requires a valid --password: {inp}", file=sys.stderr)
        except Exception as exc:
            errors += 1
            print(f"[error] Failed to convert {inp}: {exc}", file=sys.stderr)

    if used_gui and converted_paths:
        zenity = shutil.which("zenity")
        if zenity:
            msg = "Converted to Dark Mode:\n" + "\n".join(str(p) for p in converted_paths[:10])
            subprocess.run([zenity, "--info", "--title=Dark Mode PDF Complete", f"--text={msg}"], check=False)

    if errors:
        return EXIT_ERROR
    if password_errors:
        return EXIT_PASSWORD
    return EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())
