"""Tests for terminal progress reporting, ETA estimation, converter callbacks, and CLI flags."""

from __future__ import annotations

import io
import os
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path
from typing import Any, List
from unittest.mock import patch

import pikepdf
import pytest
from PIL import Image

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from darkpdf_core import DarkModeConverter, DocxDarkModeConverter, ProgressUpdate
from darkpdf_core.cli import EXIT_OK, main as cli_main
from darkpdf_core.docx_converter import W_TRANS, export_docx_to_pdf
from darkpdf_core.progress import EtaTracker, TerminalProgress, _display_width, format_duration

REL_PKG = "http://schemas.openxmlformats.org/package/2006/relationships"
REL_OFFICE = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
CT_PKG = "http://schemas.openxmlformats.org/package/2006/content-types"


class _FakeClock:
    def __init__(self, start: float = 100.0) -> None:
        self.t = start

    def __call__(self) -> float:
        return self.t

    def advance(self, dt: float) -> None:
        self.t += dt


class _FakeStream(io.StringIO):
    def __init__(self, *, tty: bool = True, enc: str = "utf-8") -> None:
        super().__init__()
        self._tty = tty
        self._enc = enc

    @property
    def encoding(self) -> str:
        return self._enc

    def isatty(self) -> bool:
        return self._tty

    def write(self, s: str) -> int:
        s.encode(self._enc, errors="strict")
        return super().write(s)


def test_eta_tracker_warmup_ema_hours_pause_and_reset() -> None:
    clk = _FakeClock(10.0)
    et = EtaTracker(alpha=0.5, clock=clk)

    # Guard total=None, total=0, completed=0
    assert et.update("Init", 0, None).eta_seconds is None
    assert et.update("Converting", 0, 0).eta_seconds is None
    assert et.update("Converting", 0, 20).eta_seconds is None

    # Total >= 10 requires BOTH elapsed >= 0.35 AND completed >= 2
    clk.advance(0.10)
    assert et.update("Converting", 2, 20).eta_seconds is None  # elapsed too small
    clk.advance(0.40)  # total elapsed = 0.50s
    et2 = EtaTracker(alpha=0.5, clock=clk)
    clk.advance(0.50)
    assert et2.update("Converting", 1, 20).eta_seconds is None  # completed < 2 for >=10 units

    snap = et2.update("Converting", 2, 20)
    assert snap.eta_seconds is not None and snap.eta_seconds > 0.0

    # Small total (< 10) unlocks after >= 1 unit and >= 0.35s
    clk_small = _FakeClock(0.0)
    et_small = EtaTracker(alpha=0.5, clock=clk_small)
    et_small.update("Adapting", 0, 4)
    clk_small.advance(0.40)
    s_small = et_small.update("Adapting", 1, 4)
    assert s_small.eta_seconds == pytest.approx(1.20, abs=0.05)

    # Slow transition raises EMA prediction smoothly
    clk_small.advance(2.0)
    s_slow = et_small.update("Adapting", 2, 4)
    assert s_slow.eta_seconds > 2.0

    # Pause/resume excludes wait time cleanly
    et_small.pause()
    clk_small.advance(30.0)
    et_small.resume()
    clk_small.advance(0.5)
    s_after = et_small.update("Adapting", 3, 4)
    assert s_after.elapsed_seconds < 4.0

    # Identical (stage, total) starting again at completed=0 triggers automatic phase reset
    s_next_file = et_small.update("Adapting", 0, 4)
    assert s_next_file.eta_seconds is None

    # format_duration rounds before crossing 1 hour threshold
    assert format_duration(-1.0) == "00:00"
    assert format_duration(59.4) == "00:59"
    assert format_duration(3599.7) == "1:00:00"
    assert format_duration(3661.2) == "1:01:01"


def test_terminal_progress_tty_width_encoding_bidi_and_clear() -> None:
    # 1) Narrow 40-col + 60-col cp1252 TTY with CJK + RTL Urdu filename never overflows or raises UnicodeEncodeError
    clk = _FakeClock(0.0)
    cp_stream = _FakeStream(tty=True, enc="cp1252")
    tp = TerminalProgress(enabled=True, stream=cp_stream, force_tty=True, width=60, clock=clk, min_interval=0.05)
    tp.begin_batch(3)
    tp.begin_file(2, "کتاب_日本語_very_long_name.pdf")
    tp(ProgressUpdate("Converting", 0, 20))
    clk.advance(0.50)
    tp(ProgressUpdate("Converting", 5, 20))
    rendered = cp_stream.getvalue()
    assert "#" in rendered  # ASCII bar fallback used for cp1252
    last_line = rendered.split("\r")[-1]
    assert _display_width(last_line.rstrip()) <= 59

    # Ultra-narrow 40-col layout also clamps cleanly below width-1
    tp_narrow = TerminalProgress(enabled=True, stream=cp_stream, force_tty=True, width=40, clock=clk, min_interval=0.05)
    tp_narrow.begin_file(2, "کتاب_日本語_very_long_name.pdf")
    tp_narrow(ProgressUpdate("Converting", 0, 20))
    clk.advance(0.50)
    tp_narrow(ProgressUpdate("Converting", 5, 20))
    last_narrow = cp_stream.getvalue().split("\r")[-1]
    assert _display_width(last_narrow.rstrip()) <= 39
    tp_narrow.clear()

    # Zero-width PTY reported by OS (e.g. unsized pty.openpty()) falls back to 80 cols cleanly
    zero_stream = _FakeStream(tty=True, enc="utf-8")
    with (
        patch("darkpdf_core.progress.os.get_terminal_size", return_value=os.terminal_size((0, 0))),
        patch("darkpdf_core.progress.shutil.get_terminal_size", return_value=os.terminal_size((0, 0))),
    ):
        tp_zero = TerminalProgress(enabled=True, stream=zero_stream, force_tty=True, clock=clk, min_interval=0.05)
        zero_stream.fileno = lambda: 1  # type: ignore[method-assign]
        tp_zero.begin_file(1, "unsized_pty.pdf")
        tp_zero(ProgressUpdate("Converting", 0, 10))
        clk.advance(0.50)
        tp_zero(ProgressUpdate("Converting", 5, 10))
        assert "50%" in zero_stream.getvalue()
        assert "ETA " in zero_stream.getvalue()
    after_clear = cp_stream.getvalue()
    assert after_clear.endswith("\r")
    assert len(after_clear.split("\r")[-2].strip()) == 0

    # 2) UTF-8 TTY uses Unicode block bars and suppresses sub-80ms flicker on single files
    utf_stream = _FakeStream(tty=True, enc="utf-8")
    tp_fast = TerminalProgress(enabled=True, stream=utf_stream, force_tty=True, width=100, clock=clk, min_interval=0.08)
    tp_fast.begin_batch(1)
    tp_fast.begin_file(1, "tiny.pdf")
    tp_fast(ProgressUpdate("Converting", 0, 2))
    clk.advance(0.01)
    tp_fast(ProgressUpdate("Converting", 1, 2))
    clk.advance(0.01)
    tp_fast(ProgressUpdate("Converting", 2, 2))
    assert utf_stream.getvalue() == ""  # zero flicker for <80ms file

    # Slow single file draws block bar and respects final 100% frame
    tp_fast.begin_file(1, "big.pdf")
    tp_fast(ProgressUpdate("Converting", 0, 20))
    clk.advance(0.45)
    tp_fast(ProgressUpdate("Converting", 10, 20))
    assert "█" in utf_stream.getvalue()
    assert "ETA " in utf_stream.getvalue()
    clk.advance(0.01)
    tp_fast(ProgressUpdate("Converting", 20, 20))
    assert "100%" in utf_stream.getvalue()


def test_terminal_progress_non_tty_milestones_and_headless_none() -> None:
    # Non-TTY never uses \r and suppresses sub-1.5s noise
    clk = _FakeClock(0.0)
    pipe = _FakeStream(tty=False, enc="utf-8")
    tp = TerminalProgress(enabled=True, stream=pipe, force_tty=False, width=80, clock=clk)
    tp.begin_batch(1)
    tp.begin_file(1, "report.pdf")
    tp(ProgressUpdate("Converting", 10, 100))
    clk.advance(0.50)
    tp(ProgressUpdate("Converting", 25, 100))
    assert pipe.getvalue() == ""

    clk.advance(1.20)  # elapsed 1.70s >= 1.5s; crossed 50% milestone
    tp(ProgressUpdate("Converting", 50, 100))
    tp(ProgressUpdate("Converting", 55, 100))  # throttled until next milestone/5s
    clk.advance(5.10)
    tp(ProgressUpdate("Saving PDF", 0, None))
    out = pipe.getvalue()
    assert "\r" not in out
    assert "[ 50%] Converting (50/100)" in out
    assert "Saving PDF... (" in out

    # Non-TTY tiny-file batch reports overall milestones once batch elapsed >= 1.5s
    pipe_batch = _FakeStream(tty=False, enc="utf-8")
    tp_b = TerminalProgress(enabled=True, stream=pipe_batch, force_tty=False, clock=clk)
    tp_b.begin_batch(4)
    for i in range(1, 5):
        tp_b.begin_file(i, f"f{i}.pdf")
        tp_b(ProgressUpdate("Converting", 1, 1))
        clk.advance(0.75)
    assert "[4/4]" in pipe_batch.getvalue() or "[3/4]" in pipe_batch.getvalue()

    # stream=None (e.g. pythonw headless GUI) must stay disabled cleanly
    tp_none = TerminalProgress(enabled=True, stream=None)
    assert tp_none.enabled is False
    tp_none(ProgressUpdate("Converting", 1, 2))
    tp_none.clear()


def test_converter_progress_callbacks_pdf_and_docx(tmp_path: Path) -> None:
    # 1) Multi-page mixed PDF: vector + already-dark skip + Type 4 Shading (raster fallback)
    pdf_in = tmp_path / "mixed.pdf"
    with pikepdf.Pdf.new() as pdf:
        for idx in range(3):
            page = pdf.add_blank_page(page_size=(300, 400))
            if idx == 1:
                page.Contents = pdf.make_stream(b"0.08 0.09 0.11 rg 0 0 300 400 re f")
            elif idx == 2:
                sh = pdf.make_stream(b"\x00" * 16)
                sh[pikepdf.Name.ShadingType] = 4
                sh[pikepdf.Name.ColorSpace] = pikepdf.Name.DeviceRGB
                sh[pikepdf.Name.BitsPerCoordinate] = 8
                sh[pikepdf.Name.BitsPerComponent] = 8
                sh[pikepdf.Name.BitsPerFlag] = 8
                sh[pikepdf.Name.Decode] = pikepdf.Array([0, 300, 0, 400, 0, 1, 0, 1, 0, 1])
                page[pikepdf.Name.Resources] = pikepdf.Dictionary(
                    Shading=pikepdf.Dictionary(Sh4=sh)
                )
                page.Contents = pdf.make_stream(b"/Sh4 sh")
            else:
                page.Contents = pdf.make_stream(b"0 0 0 rg 10 200 50 10 re f")
        pdf.save(pdf_in)

    pdf_events: List[ProgressUpdate] = []
    DarkModeConverter("warm-charcoal", raster_dpi=72).convert(
        pdf_in, tmp_path / "mixed_dark.pdf", progress_callback=pdf_events.append
    )
    stages = [e.stage for e in pdf_events]
    assert "Scanning watermarks" in stages
    assert "Converting" in stages
    assert stages[-1] == "Saving PDF"
    conv_counts = [e.completed for e in pdf_events if e.stage == "Converting"]
    assert conv_counts == [0, 1, 2, 3]
    assert all(e.total == 3 for e in pdf_events if e.stage == "Converting")

    # 2) DOCX with image + header/footer parts (all adapting steps emitted monotonically)
    img_buf = io.BytesIO()
    Image.new("RGB", (64, 64), (240, 240, 240)).save(img_buf, format="PNG")
    doc_xml = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<w:document xmlns:w="{W_TRANS}" xmlns:r="{REL_OFFICE}" xmlns:wp="http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing" xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" xmlns:pic="http://schemas.openxmlformats.org/drawingml/2006/picture">
  <w:body><w:p><w:r><w:drawing><wp:inline><a:graphic><a:graphicData>
    <pic:pic><pic:blipFill><a:blip r:embed="rIdImg"/></pic:blipFill></pic:pic>
  </a:graphicData></a:graphic></wp:inline></w:drawing></w:r></w:p></w:body>
</w:document>""".encode("utf-8")
    hdr_xml = f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?><w:hdr xmlns:w="{W_TRANS}"><w:p><w:r><w:t>H</w:t></w:r></w:p></w:hdr>'.encode("utf-8")
    docx_in = tmp_path / "with_media.docx"
    with zipfile.ZipFile(docx_in, "w") as zf:
        zf.writestr("[Content_Types].xml", f'<?xml version="1.0"?><Types xmlns="{CT_PKG}"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/><Default Extension="png" ContentType="image/png"/><Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/></Types>')
        zf.writestr("_rels/.rels", f'<?xml version="1.0"?><Relationships xmlns="{REL_PKG}"><Relationship Id="rId1" Type="{REL_OFFICE}/officeDocument" Target="word/document.xml"/></Relationships>')
        zf.writestr("word/_rels/document.xml.rels", f'<?xml version="1.0"?><Relationships xmlns="{REL_PKG}"><Relationship Id="rIdH" Type="{REL_OFFICE}/header" Target="header1.xml"/><Relationship Id="rIdImg" Type="{REL_OFFICE}/image" Target="media/box.png"/></Relationships>')
        zf.writestr("word/document.xml", doc_xml)
        zf.writestr("word/header1.xml", hdr_xml)
        zf.writestr("word/media/box.png", img_buf.getvalue())

    docx_events: List[ProgressUpdate] = []
    DocxDarkModeConverter("warm-charcoal").convert(
        docx_in, tmp_path / "with_media_dark.docx", progress_callback=docx_events.append
    )
    img_ev = [e for e in docx_events if e.stage == "Adapting images"]
    xml_ev = [e for e in docx_events if e.stage == "Converting XML"]
    assert [(e.completed, e.total) for e in img_ev] == [(0, 1), (1, 1)]
    assert [(e.completed, e.total) for e in xml_ev] == [(0, 2), (1, 2), (2, 2)]
    assert docx_events[-1].stage == "Writing DOCX"


def test_export_docx_to_pdf_polling_and_timeout_cleanup(tmp_path: Path) -> None:
    docx_dummy = tmp_path / "doc.docx"
    docx_dummy.write_bytes(b"zip")
    pdf_out = tmp_path / "out.pdf"

    class _FakeProc:
        def __init__(self, polls: list[Any], on_done: Any = None) -> None:
            self.pid = 424242
            self._polls = polls
            self._idx = 0
            self._on_done = on_done
            self.terminated = False

        def poll(self) -> Any:
            val = self._polls[min(self._idx, len(self._polls) - 1)]
            self._idx += 1
            if val == 0 and self._on_done:
                self._on_done()
            return val

        def terminate(self) -> None:
            self.terminated = True
            self._polls[-1] = -15

        def kill(self) -> None:
            self._polls[-1] = -9

        def wait(self, timeout: float = 0) -> int:
            return 0

    def _spawn_success(cmd: list[str], **kwargs: Any) -> _FakeProc:
        out_dir = Path(cmd[cmd.index("--outdir") + 1])
        return _FakeProc([None, None, 0], on_done=lambda: (out_dir / "doc.pdf").write_bytes(b"%PDF-1.4\n"))

    events: List[ProgressUpdate] = []
    with (
        patch("darkpdf_core.docx_converter.shutil.which", return_value="/usr/bin/libreoffice"),
        patch("darkpdf_core.docx_converter.subprocess.Popen", side_effect=_spawn_success),
        patch("darkpdf_core.docx_converter.time.sleep"),
    ):
        export_docx_to_pdf(docx_dummy, pdf_out, timeout=10, progress_callback=events.append)

    assert pdf_out.read_bytes() == b"%PDF-1.4\n"
    assert len(events) >= 3
    assert all(e.stage == "Exporting PDF (LibreOffice)" and e.total is None for e in events)

    # Timeout cleans up process group cleanly and raises TimeoutExpired
    fake_clock_vals = iter([0.0, 0.0, 5.0])
    with (
        patch("darkpdf_core.docx_converter.shutil.which", return_value="/usr/bin/libreoffice"),
        patch("darkpdf_core.docx_converter.subprocess.Popen", return_value=_FakeProc([None, None, None])),
        patch("darkpdf_core.docx_converter.os.killpg", side_effect=OSError("no such pg")),
        patch("darkpdf_core.docx_converter.time.perf_counter", side_effect=lambda: next(fake_clock_vals, 10.0)),
        patch("darkpdf_core.docx_converter.time.sleep"),
    ):
        with pytest.raises(subprocess.TimeoutExpired):
            export_docx_to_pdf(docx_dummy, pdf_out, timeout=1)


def test_cli_progress_flags_quiet_and_batch(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    pdf_a = tmp_path / "a.pdf"
    with pikepdf.Pdf.new() as pdf:
        pdf.add_blank_page(page_size=(200, 200))
        pdf.save(pdf_a)

    # --no-progress keeps [ok] stdout line and suppresses progress on stderr
    assert cli_main([str(pdf_a), "--out", str(tmp_path / "a1.pdf"), "--no-progress"]) == EXIT_OK
    cap = capsys.readouterr()
    assert "[ok]" in cap.out
    assert cap.err == ""

    # --quiet suppresses both stdout [ok] and stderr progress
    assert cli_main([str(pdf_a), "--out", str(tmp_path / "a2.pdf"), "--quiet"]) == EXIT_OK
    cap_q = capsys.readouterr()
    assert cap_q.out == ""
    assert cap_q.err == ""

    # Slow TTY CLI run writes progress + ETA to stderr and clears line before printing [ok] to stdout
    pdf_multi = tmp_path / "multi.pdf"
    with pikepdf.Pdf.new() as pdf:
        for _ in range(5):
            pdf.add_blank_page(page_size=(200, 200))
        pdf.save(pdf_multi)

    clk = _FakeClock(0.0)
    fake_tty = _FakeStream(tty=True, enc="utf-8")
    real_convert = DarkModeConverter.convert

    def _slow_convert(self: Any, inp: Path, out: Path, password: Any = None, progress_callback: Any = None) -> Any:
        def _wrapping_cb(ev: ProgressUpdate) -> None:
            clk.advance(0.15)
            if progress_callback is not None:
                progress_callback(ev)

        return real_convert(self, inp, out, password=password, progress_callback=_wrapping_cb)

    with (
        patch.object(sys, "stderr", fake_tty),
        patch("darkpdf_core.progress.time.perf_counter", side_effect=clk),
        patch("darkpdf_core.converter.DarkModeConverter.convert", new=_slow_convert),
    ):
        assert cli_main([str(pdf_multi), "--out", str(tmp_path / "multi_dark.pdf")]) == EXIT_OK

    cap_tty = capsys.readouterr()
    assert "[ok] multi.pdf" in cap_tty.out
    err_text = fake_tty.getvalue()
    assert "ETA " in err_text
    assert err_text.endswith("\r")  # cleared line at end before [ok]
