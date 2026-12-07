"""Zero-dependency terminal progress bar, non-TTY logger, and ETA estimator."""

from __future__ import annotations

import os
import shutil
import sys
import time
import unicodedata
from dataclasses import dataclass
from typing import Any, Callable, Optional, TextIO, Tuple


@dataclass(frozen=True)
class ProgressUpdate:
    """Progress payload emitted by PDF/DOCX converters and exporters."""

    stage: str
    completed: int = 0
    total: Optional[int] = None


@dataclass(frozen=True)
class EtaSnapshot:
    """Elapsed seconds and smoothed remaining-time estimate for a phase."""

    elapsed_seconds: float
    eta_seconds: Optional[float]


def format_duration(seconds: float) -> str:
    """Format seconds as MM:SS (< 1 hour) or H:MM:SS (>= 1 hour)."""
    secs = max(0, int(round(seconds)))
    if secs >= 3600:
        hours, rem = divmod(secs, 3600)
        mins, sec = divmod(rem, 60)
        return f"{hours}:{mins:02d}:{sec:02d}"
    mins, sec = divmod(secs, 60)
    return f"{mins:02d}:{sec:02d}"


def _char_width(ch: str) -> int:
    """Return terminal display column width (0 for combining/invisible, 2 for East Asian wide/full)."""
    if not ch or ord(ch) == 0:
        return 0
    cat = unicodedata.category(ch)
    if cat in ("Mn", "Me", "Cf"):
        return 0
    if unicodedata.east_asian_width(ch) in ("W", "F"):
        return 2
    return 1


def _display_width(text: str) -> int:
    """Return total terminal display width in columns."""
    return sum(_char_width(ch) for ch in text)


def _truncate_to_width(text: str, max_cols: int, ellipsis: str = "...") -> str:
    """Truncate text cleanly to fit at most max_cols display columns."""
    if max_cols <= 0:
        return ""
    if _display_width(text) <= max_cols:
        return text

    ew = _display_width(ellipsis)
    limit = max_cols - ew if max_cols > ew else max_cols
    out: list[str] = []
    cols = 0
    for ch in text:
        cw = _char_width(ch)
        if cols + cw > limit:
            break
        out.append(ch)
        cols += cw
    if max_cols > ew:
        out.append(ellipsis)
    return "".join(out)


def _supports_chars(stream: TextIO, chars: str) -> bool:
    """Check whether stream encoding natively supports chars without raising."""
    enc = getattr(stream, "encoding", None) or "utf-8"
    try:
        chars.encode(enc, errors="strict")
        return True
    except (UnicodeEncodeError, LookupError):
        return False


def _safe_write(stream: TextIO, text: str) -> None:
    """Write text to stream, substituting unencodable characters if needed."""
    try:
        stream.write(text)
    except UnicodeEncodeError:
        enc = getattr(stream, "encoding", None) or "ascii"
        safe = text.encode(enc, errors="replace").decode(enc, errors="replace")
        stream.write(safe)


class EtaTracker:
    """Smoothed ETA estimator with phase-reset detection and warmup gating."""

    def __init__(
        self,
        alpha: float = 0.30,
        clock: Optional[Callable[[], float]] = None,
    ) -> None:
        self._alpha = alpha
        self._clock: Callable[[], float] = time.perf_counter if clock is None else clock
        self._phase_key: Optional[Tuple[str, Optional[int]]] = None
        self._phase_start: float = self._clock()
        self._last_step_time: float = self._phase_start
        self._last_completed: int = 0
        self._ema_rate: Optional[float] = None
        self._paused_at: Optional[float] = None

    def _now(self) -> float:
        return self._paused_at if self._paused_at is not None else self._clock()

    def reset(self) -> None:
        """Reset all tracked timing and rate state."""
        now = self._clock()
        self._phase_key = None
        self._phase_start = now
        self._last_step_time = now
        self._last_completed = 0
        self._ema_rate = None
        self._paused_at = None

    def pause(self) -> None:
        """Freeze elapsed/step clocks while awaiting user input."""
        if self._paused_at is None:
            self._paused_at = self._clock()

    def resume(self) -> None:
        """Shift clocks forward by the paused duration."""
        if self._paused_at is not None:
            paused_dt = max(0.0, self._clock() - self._paused_at)
            self._phase_start += paused_dt
            self._last_step_time += paused_dt
            self._paused_at = None

    def update(self, stage: str, completed: int, total: Optional[int]) -> EtaSnapshot:
        """Record progress for stage and return elapsed + smoothed ETA."""
        now = self._now()
        phase_key = (stage, total)

        if (self._phase_key is not None and phase_key != self._phase_key) or completed < self._last_completed:
            self._phase_start = now
            self._last_step_time = now
            self._last_completed = 0
            self._ema_rate = None
        self._phase_key = phase_key

        elapsed = max(0.0, now - self._phase_start)
        if total is None or total <= 0:
            return EtaSnapshot(elapsed, None)

        clamped = max(0, min(completed, total))
        delta = clamped - self._last_completed
        dt = now - self._last_step_time

        if delta > 0:
            if dt > 0:
                inst_rate = dt / delta
                if self._ema_rate is None:
                    self._ema_rate = inst_rate
                else:
                    self._ema_rate = self._alpha * inst_rate + (1.0 - self._alpha) * self._ema_rate
            self._last_completed = clamped
            self._last_step_time = now

        if clamped == 0:
            return EtaSnapshot(elapsed, None)
        if clamped >= total:
            return EtaSnapshot(elapsed, 0.0)

        warmup_units = 2 if total >= 10 else 1
        if elapsed < 0.35 or clamped < warmup_units:
            return EtaSnapshot(elapsed, None)

        rate = self._ema_rate if self._ema_rate is not None else (elapsed / clamped)
        eta = max(0.0, rate * (total - clamped))
        return EtaSnapshot(elapsed, eta)


_UNSET: Any = object()


class TerminalProgress:
    """TTY single-line bar and non-TTY milestone logger with safe width/encoding handling."""

    _SPINNER = ("|", "/", "-", "\\")

    def __init__(
        self,
        *,
        enabled: bool = True,
        stream: Any = _UNSET,
        force_tty: Optional[bool] = None,
        width: Optional[int] = None,
        clock: Optional[Callable[[], float]] = None,
        min_interval: float = 0.08,
    ) -> None:
        resolved_stream = sys.stderr if stream is _UNSET else stream
        resolved_clock = time.perf_counter if clock is None else clock
        self._stream: Optional[TextIO] = resolved_stream
        self._enabled = bool(enabled and resolved_stream is not None)
        self._width_override = width
        self._clock = resolved_clock
        self._min_interval = min_interval

        if resolved_stream is None:
            self._is_tty = False
            self._fill_ch, self._empty_ch = "#", "-"
        else:
            if force_tty is not None:
                self._is_tty = force_tty
            else:
                try:
                    self._is_tty = bool(resolved_stream.isatty())
                except Exception:
                    self._is_tty = False

            if _supports_chars(resolved_stream, "█░"):
                self._fill_ch, self._empty_ch = "█", "░"
            else:
                self._fill_ch, self._empty_ch = "#", "-"

        self._file_tracker = EtaTracker(clock=resolved_clock)
        self._batch_tracker = EtaTracker(clock=resolved_clock)
        self._total_files: int = 1
        self._file_index: int = 1
        self._filename: str = ""
        self._batch_start: float = self._clock()
        self._file_start: float = self._batch_start
        self._paused_at: Optional[float] = None
        self._batch_eta: Optional[float] = None

        self._last_render_time: float = self._batch_start
        self._last_width: int = 0
        self._rendered_any_for_file: bool = False
        self._spin_idx: int = 0
        self._last_non_tty_time: float = float("-inf")
        self._last_non_tty_milestone: int = 0
        self._last_non_tty_stage: Optional[str] = None

    @property
    def enabled(self) -> bool:
        return self._enabled

    def begin_batch(self, total_files: int) -> None:
        """Initialize batch counter and reset batch ETA tracking."""
        self._total_files = max(1, total_files)
        self._batch_start = self._clock()
        self._last_render_time = self._batch_start
        self._last_non_tty_time = float("-inf")
        self._last_non_tty_milestone = 0
        self._batch_tracker.reset()
        self._batch_eta = None

    def begin_file(self, file_index: int, filename: str) -> None:
        """Reset per-file progress state and update batch tracker for the completed prior file."""
        self.clear()
        self._file_index = max(1, file_index)
        self._filename = filename
        self._file_start = self._clock()
        self._paused_at = None
        self._file_tracker.reset()
        if self._total_files <= 1:
            self._last_render_time = self._file_start
            self._last_non_tty_time = float("-inf")
            self._last_non_tty_milestone = 0
            self._last_non_tty_stage = None
        self._rendered_any_for_file = False
        self._spin_idx = 0

        if self._total_files > 1:
            snap = self._batch_tracker.update("Batch", max(0, file_index - 1), self._total_files)
            self._batch_eta = snap.eta_seconds
        else:
            self._batch_eta = None

    def pause(self) -> None:
        """Pause timers while waiting for interactive prompt input."""
        if self._paused_at is None:
            self._paused_at = self._clock()
        self._file_tracker.pause()
        self._batch_tracker.pause()

    def resume(self) -> None:
        """Resume timers after interactive prompt input."""
        if self._paused_at is not None:
            paused_dt = max(0.0, self._clock() - self._paused_at)
            self._batch_start += paused_dt
            self._file_start += paused_dt
            self._paused_at = None
        self._file_tracker.resume()
        self._batch_tracker.resume()

    def _terminal_max_cols(self) -> int:
        if self._width_override is not None:
            cols = self._width_override
        else:
            cols = 0
            stream = self._stream
            if stream is not None and self._is_tty:
                try:
                    cols = os.get_terminal_size(stream.fileno()).columns
                except (OSError, ValueError, AttributeError):
                    cols = 0
            if cols <= 0:
                cols = shutil.get_terminal_size((80, 24)).columns
            if cols <= 0:
                cols = 80
        return max(1, cols - 1)

    def clear(self) -> None:
        """Erase the active TTY progress line safely before printing normal output."""
        if not self._enabled or not self._is_tty or self._stream is None or self._last_width <= 0:
            return
        max_cols = self._terminal_max_cols()
        erase_w = min(self._last_width, max_cols)
        _safe_write(self._stream, "\r" + (" " * erase_w) + "\r")
        self._stream.flush()
        self._last_width = 0

    def _format_tty_line(self, snap: EtaSnapshot, update: ProgressUpdate, now: float, max_cols: int) -> str:
        batch_pfx = f"[{self._file_index}/{self._total_files}] " if self._total_files > 1 else ""
        file_elapsed = max(0.0, now - self._file_start)
        elapsed_str = format_duration(file_elapsed)

        active_eta = snap.eta_seconds if snap.eta_seconds is not None else self._batch_eta
        eta_str = format_duration(active_eta) if active_eta is not None else "--:--"

        if update.total is not None and update.total > 0:
            clamped = max(0, min(update.completed, update.total))
            pct = int((clamped * 100) // update.total)
            if max_cols >= 68:
                bar_w = 16
                filled = int(round((clamped / update.total) * bar_w))
                bar = f"[{self._fill_ch * filled}{self._empty_ch * (bar_w - filled)}]"
                head = f"{batch_pfx}{bar} {pct:3d}% ({clamped}/{update.total}) | {update.stage} | {elapsed_str} | ETA {eta_str}"
            elif max_cols >= 48:
                bar_w = 10
                filled = int(round((clamped / update.total) * bar_w))
                bar = f"[{self._fill_ch * filled}{self._empty_ch * (bar_w - filled)}]"
                head = f"{batch_pfx}{bar} {pct:3d}% | {update.stage} | ETA {eta_str}"
            elif max_cols >= 30:
                head = f"{batch_pfx}{pct:3d}% ({clamped}/{update.total}) ETA {eta_str}"
            else:
                head = f"{pct:3d}% ETA {eta_str}"
        else:
            sp = self._SPINNER[self._spin_idx % len(self._SPINNER)]
            self._spin_idx += 1
            if max_cols >= 48:
                head = f"{batch_pfx}[{sp}] {update.stage} | {elapsed_str} elapsed | ETA {eta_str}"
            elif max_cols >= 30:
                head = f"{batch_pfx}[{sp}] {update.stage} {elapsed_str}"
            else:
                head = f"[{sp}] {elapsed_str}"

        if not self._filename:
            return _truncate_to_width(head, max_cols)

        sep = " | "
        rem = max_cols - _display_width(head) - _display_width(sep)
        if rem >= 6:
            fname = _truncate_to_width(self._filename, rem)
            return f"{head}{sep}{fname}"
        return _truncate_to_width(head, max_cols)

    def _emit_tty(self, snap: EtaSnapshot, update: ProgressUpdate, now: float) -> None:
        if self._stream is None:
            return
        is_indet = update.total is None or update.total <= 0
        is_complete = (not is_indet) and (update.completed >= update.total)
        due = (now - self._last_render_time) >= self._min_interval

        # Suppress transient bar flicker on sub-80ms operations while ensuring final frames update when a bar was drawn
        if not due and not (is_complete and self._rendered_any_for_file):
            return

        max_cols = self._terminal_max_cols()
        line = self._format_tty_line(snap, update, now, max_cols)
        line_w = _display_width(line)
        pad = " " * max(0, min(self._last_width, max_cols) - line_w)
        _safe_write(self._stream, f"\r{line}{pad}")
        self._stream.flush()
        self._last_width = line_w
        self._last_render_time = now
        self._rendered_any_for_file = True

    def _emit_non_tty(self, snap: EtaSnapshot, update: ProgressUpdate, now: float) -> None:
        if self._stream is None:
            return
        file_elapsed = max(0.0, now - self._file_start)
        run_elapsed = max(0.0, now - self._batch_start) if self._total_files > 1 else file_elapsed
        if run_elapsed < 1.5:
            return

        time_due = (now - self._last_non_tty_time) >= 5.0
        elapsed_str = format_duration(run_elapsed if self._total_files > 1 else file_elapsed)
        active_eta = snap.eta_seconds if snap.eta_seconds is not None else self._batch_eta
        eta_str = format_duration(active_eta) if active_eta is not None else "--:--"

        if self._total_files > 1:
            # Measure non-TTY milestones across overall batch to avoid noisy 3-lines-per-file bursts
            pct = int(((self._file_index - 1) * 100) // self._total_files)
            crossed = (pct // 25) * 25
            milestone_due = crossed in (25, 50, 75) and crossed > self._last_non_tty_milestone
            if not milestone_due and not time_due:
                return
            if milestone_due:
                self._last_non_tty_milestone = crossed
            if update.total is not None and update.total > 0:
                clamped = max(0, min(update.completed, update.total))
                unit_desc = f"{update.stage} ({clamped}/{update.total})"
            else:
                unit_desc = f"{update.stage}..."
            line = (
                f"  [{self._file_index}/{self._total_files}] {unit_desc} | "
                f"{elapsed_str} | ETA {eta_str} | {self._filename}"
            )
        else:
            if update.stage != self._last_non_tty_stage:
                self._last_non_tty_stage = update.stage
                self._last_non_tty_milestone = 0
            if update.total is not None and update.total > 0:
                clamped = max(0, min(update.completed, update.total))
                pct = int((clamped * 100) // update.total)
                if pct >= 100:
                    return
                crossed = (pct // 25) * 25
                milestone_due = crossed in (25, 50, 75) and crossed > self._last_non_tty_milestone
                if not milestone_due and not time_due:
                    return
                if milestone_due:
                    self._last_non_tty_milestone = crossed
                line = (
                    f"  [{pct:3d}%] {update.stage} ({clamped}/{update.total}) | "
                    f"{elapsed_str} | ETA {eta_str} | {self._filename}"
                )
            else:
                if not time_due:
                    return
                line = f"  [ .. ] {update.stage}... ({elapsed_str} elapsed) | {self._filename}"

        _safe_write(self._stream, line + "\n")
        self._stream.flush()
        self._last_non_tty_time = now

    def __call__(self, update: ProgressUpdate) -> None:
        """Handle a ProgressUpdate emission from converters or exporters."""
        if not self._enabled or self._stream is None:
            return
        now = self._clock()
        snap = self._file_tracker.update(update.stage, update.completed, update.total)
        if self._is_tty:
            self._emit_tty(snap, update, now)
        else:
            self._emit_non_tty(snap, update, now)
