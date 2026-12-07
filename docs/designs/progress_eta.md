# Design: Terminal Progress & Estimated Time to Completion (`ETA`)

## 1. Goal & Scope
Provide live terminal progress and estimated time remaining (`ETA`) during PDF and `.docx` conversions in `darkpdf` without adding runtime dependencies or altering default programmatic `convert()` behavior.

Files changed or added:
- `darkpdf_core/progress.py` (new): `ProgressUpdate`, `EtaTracker`, `TerminalProgress`, display-width/encoding helpers.
- `darkpdf_core/converter.py`: optional `progress_callback` on `DarkModeConverter.convert`.
- `darkpdf_core/docx_converter.py`: optional `progress_callback` on `DocxDarkModeConverter.convert` and `export_docx_to_pdf`.
- `darkpdf_core/cli.py`: `--no-progress` flag, `TerminalProgress` lifecycle wiring across single/batch PDF & `.docx` flows, `clear()` + `pause()`/`resume()` around `getpass`, and `stdout`/`stderr` flushing.
- `tests/test_progress.py` (new): unit + CLI integration suite.

---

## 2. Reconciled Architecture & Exact Contracts

### 2.1 Callback Payload (`darkpdf_core/progress.py`)
```python
@dataclass(frozen=True)
class ProgressUpdate:
    stage: str
    completed: int = 0
    total: Optional[int] = None
```
- `DarkModeConverter.convert(self, input_path: Path, output_path: Path, password: Optional[str] = None, progress_callback: Optional[Callable[[ProgressUpdate], None]] = None) -> Dict[str, Any]`
- `DocxDarkModeConverter.convert(self, input_path: Path, output_path: Path, force: bool = False, progress_callback: Optional[Callable[[ProgressUpdate], None]] = None) -> Dict[str, Any]`
- `export_docx_to_pdf(docx_path: Path, pdf_out_path: Path, timeout: int = 120, progress_callback: Optional[Callable[[ProgressUpdate], None]] = None) -> None`

`progress_callback` defaults to `None` so library calls produce zero terminal output. Notice all internal emitter helpers safely guard `if progress_callback is not None:`.

### 2.2 `EtaTracker` Contract (`darkpdf_core/progress.py`)
```python
@dataclass(frozen=True)
class EtaSnapshot:
    elapsed_seconds: float
    eta_seconds: Optional[float]

class EtaTracker:
    def __init__(self, alpha: float = 0.30, clock: Callable[[], float] = time.perf_counter) -> None: ...
    def reset(self) -> None: ...
    def pause(self) -> None: ...
    def resume(self) -> None: ...
    def update(self, stage: str, completed: int, total: Optional[int]) -> EtaSnapshot: ...

def format_duration(seconds: float) -> str: ...
```

Exact rules:
1. **Clock**: Uses injectable `clock` (`time.perf_counter` default) so Windows avoids coarse `GetTickCount64` ticks and tests simulate time deterministically without sleeping.
2. **Phase / File Reset**: Resets phase tracking automatically whenever `(stage, total) != self._phase_key` OR `completed < self._last_completed`. Explicit `reset()` resets everything including overall tracker start time (`self._paused_at = None`, `self._paused_total = 0.0`).
3. **Pause / Resume**: `pause()` records pause timestamp; `resume()` shifts `start_time` and `last_step_time` forward by paused duration so interactive password input never distorts rates.
4. **Zero & Bounds Guards**:
   - If `total is None or total <= 0`: return `EtaSnapshot(elapsed, None)`.
   - Clamp `completed` to `0 <= completed <= total`.
   - If `completed == 0`: return `EtaSnapshot(elapsed, None)`.
5. **Rate & ETA Calculation**:
   - When `delta = completed - last_completed > 0` and `dt = now - last_step_time > 0`:
     `inst_rate = dt / delta`
     `ema_rate = inst_rate if ema_rate is None else (alpha * inst_rate + (1.0 - alpha) * ema_rate)`
   - Effective rate: `rate = ema_rate if ema_rate is not None else (elapsed / completed)`.
   - If `completed >= total`: `eta = 0.0`.
   - Otherwise enforce unambiguous **AND** warmup gate:
     `warmup_units = 2 if total >= 10 else 1`
     Return `eta = None` unless `elapsed >= 0.35 and completed >= warmup_units`.
     When met: `eta = max(0.0, rate * (total - completed))`.
6. **Duration Formatting (`format_duration`)**:
   - Round first: `secs = max(0, int(round(seconds)))`.
   - If `secs >= 3600`: format `f"{h}:{m:02d}:{s:02d}"`.
   - Else: format `f"{m:02d}:{s:02d}"`.

### 2.3 Workload Progress Emissions

#### A. PDF (`DarkModeConverter.convert`)
1. After opening PDF (`total = len(pdf.pages)`):
   - If `self.watermarks == "dim" and self.mode != "raster"`:
     emit `ProgressUpdate("Scanning watermarks", 0, None)` once before `self._prescan_watermarks(pdf)` (no separate noisy `0..N` reset bar).
2. Emit `ProgressUpdate("Converting", 0, total)` before page loop.
3. Inside `for page_idx, page in enumerate(pdf.pages):`:
   - Refactor early `continue` branches into `if / elif / else` so **every** iteration (including `skipped_dark` and `raster` fallback) unconditionally emits `ProgressUpdate("Converting", page_idx + 1, total)` at the end of the iteration.
4. Right before `pdf.save(...)`: emit `ProgressUpdate("Saving PDF", 0, None)`.

#### B. DOCX (`DocxDarkModeConverter.convert`)
Avoid mixing slow PIL image LUTs (`~100-1000 ms`) and fast `<w:p>` XML nodes (`<0.1 ms`) in one denominator:
1. Emit `ProgressUpdate("Scanning DOCX", 0, None)` right before parsing styles/settings and collecting media contexts.
2. Skip path (`not force and self._is_already_dark(...)`): immediately return without failing; optionally emit nothing beyond initial scan (final `[ok]` reports `skipped_dark=1`).
3. If `media_contexts` is non-empty:
   - `_adapt_media_entries(..., progress_callback=progress_callback)` takes exact `total_media = len(media_contexts)` and emits `ProgressUpdate("Adapting images", 0, total_media)` then increments and emits `(idx + 1, total_media)` on **every** loop item (including early `continue` skips for non-raster/unreadable/`keep-original`/`already_dark`).
4. Extract `_is_processable_extra_part(part_name: str) -> bool` matching charts (`word/charts/chart\d+\.xml`) and WML prefixes (`word/header`, `word/footer`, `word/footnotes`, `word/endnotes`, `word/comments`, `word/numbering`). Count `xml_parts = [p for p in sorted(entries) if _is_processable_extra_part(p)]`, then set `total_xml = 1 + len(xml_parts)` (`word/document.xml` + secondary parts):
   - Emit `ProgressUpdate("Converting XML", 0, total_xml)` before `doc_root`, `1/total_xml` after `doc_root`, and `(2 + k)/total_xml` after each extra XML part.
5. Before writing output zip archive: emit `ProgressUpdate("Writing DOCX", 0, None)`.

#### C. LibreOffice PDF Export (`export_docx_to_pdf`)
1. Redirect LibreOffice `stdout` and `stderr` to open log files (`lo_stdout.log`, `lo_stderr.log`) inside `TemporaryDirectory(ignore_cleanup_errors=True)` — never `PIPE` during polling (prevents OS pipe-buffer deadlocks).
2. Launch `subprocess.Popen` in an isolated process group (`start_new_session=True` on POSIX; `CREATE_NEW_PROCESS_GROUP` on Windows).
3. Poll `proc.poll()` every `0.2s` inside `try ... finally`:
   - Emit `ProgressUpdate("Exporting PDF (LibreOffice)", 0, None)` before loop and on each poll tick.
   - If elapsed exceeds `timeout`, terminate/kill the entire process group (`os.killpg` on POSIX, `taskkill /F /T /PID` fallback + `proc.kill()` on Windows), wait, close log files, and raise `subprocess.TimeoutExpired(cmd, timeout)`.
   - On `BaseException` (e.g. `KeyboardInterrupt`), terminate/kill process group cleanly before propagating.

### 2.4 Terminal Renderer (`TerminalProgress`)
```python
class TerminalProgress:
    def __init__(
        self,
        *,
        enabled: bool = True,
        stream: Optional[TextIO] = None,
        force_tty: Optional[bool] = None,
        width: Optional[int] = None,
        clock: Callable[[], float] = time.perf_counter,
        min_interval: float = 0.08,
    ) -> None: ...
    def begin_batch(self, total_files: int) -> None: ...
    def begin_file(self, file_index: int, filename: str) -> None: ...
    def __call__(self, update: ProgressUpdate) -> None: ...
    def pause(self) -> None: ...
    def resume(self) -> None: ...
    def clear(self) -> None: ...
```

Exact rendering and safety rules:
1. **Stream Binding & Encoding**:
   - Resolve `self._stream = sys.stderr if stream is None else stream` inside `__init__`. If `self._stream is None`, disable progress (`self._enabled = False`).
   - Probe stream encoding: use `"█░"` if both characters encode cleanly in `stream.encoding`, else `"#-"`. Sanitize any fallback write with `.encode(enc, errors="replace").decode(enc, errors="replace")` so non-UTF8 Windows/C locales never raise `UnicodeEncodeError`.
2. **Terminal Width & CJK/BiDi Safe Layout**:
   - Determine columns via `width` override -> `os.get_terminal_size(stream.fileno()).columns` (when TTY with valid `fileno`) -> `shutil.get_terminal_size((80, 24)).columns`. Enforce `max_cols = max(1, cols - 1)`.
   - Compute display columns using `unicodedata.east_asian_width` (`W`/`F` = 2, `Mn`/`Me`/`Cf` = 0, else 1).
   - Place filename at the **end** of the line (isolated from RTL/LTR BiDi bleed into metrics) and truncate only filename (or whole string cleanly if `< 25` cols) with `"..."` to fit `<= max_cols`.
   - TTY Determinate format: `[1/4] [████████████████]  50% (50/100) | Converting | 00:05 | ETA 00:05 | doc.pdf` (omitting `[1/4]` when `total_files <= 1`; shrinking/omitting bar when `max_cols < 55`).
   - TTY Indeterminate (`total=None`) format: `[1/4] [ / ] Exporting PDF (LibreOffice) | 00:04 elapsed | ETA --:-- | doc.pdf` with rotating `| / - \`.
   - Batch Tiny-File ETA Fallback: When `total_files >= 2`, maintain a secondary `batch_tracker` counting completed files (`0..total_files`); if active file ETA is `None` and `batch_tracker` has a valid ETA, show that batch ETA cleanly.
3. **TTY Overwrite, Throttle, & Clean Clearing**:
   - Throttle redraws to `min_interval` (`0.08s`) except when `completed == total` AND at least one TTY frame has already been rendered for the current file (avoids flashing transient bars on fast sub-80ms files). `total=None` ticks render at `min_interval` cadence cleanly.
   - Pad short lines or use space padding up to `min(prev_display_width, max_cols)` followed by `\r` and `self._stream.flush()`.
   - `clear()` writes `\r` + `" " * min(self._last_width, max_cols)` + `\r` + `flush()`, resetting `_last_width = 0`.
4. **Non-TTY Output**:
   - Never emit `\r` or escape codes.
   - Emit plain newline summary (`[ 50%] Converting (50/100) | 00:05 | ETA 00:05 | doc.pdf` or `[ .. ] Exporting PDF... | 00:05 elapsed | doc.pdf`) only once file/stage `elapsed >= 1.5s`, at crossed `25%`, `50%`, `75%` milestones (emitting only the latest crossed milestone if a step jumps across thresholds, suppressing `100%` because `[ok]` follows immediately) OR every `>= 5.0s` since the previous non-TTY line.

### 2.5 CLI Integration (`darkpdf_core/cli.py`)
- Add `--no-progress` (`action="store_true"`, help `"Disable live terminal progress and ETA display."`).
- `enabled = (not args.quiet) and (not args.no_progress)`.
- Call `reporter.clear()` before every `[skip]`, `[ok]`, `[warn]`, `[error]` print, and `stdout.flush()` on `[ok]`/`[skip]` when `reporter` is enabled.
- Around `getpass.getpass(...)`: call `reporter.clear()`, `reporter.pause()`, catch `(EOFError, KeyboardInterrupt)` (printing `\n` on stderr if interrupted, treating `EOFError` as `pikepdf.PasswordError` / `EXIT_PASSWORD`), and `reporter.resume()` in `finally`.
- Wrap file loop body in `try ... finally: reporter.clear()`.
