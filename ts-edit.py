#!/usr/bin/env python3
"""
ts-edit: Terminal session (script/scriptreplay) frame-by-frame editor.

Pure terminal UI (curses). Load a typescript + optional timing file,
scrub frame-by-frame, mark a selection (blue = keep, grey = discard),
and export a new pair of files that scriptreplay can play immediately.

Usage:
  ts-edit.py <typescript> [timingfile]
  ts-edit.py typescript timing.tm

If no timing file is given, a fixed delay per character is synthesized.
"""

from __future__ import annotations

import argparse
import curses
import os
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional, Tuple


# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------

@dataclass
class Frame:
    delay: float          # seconds before this chunk was output
    data: bytes           # the raw bytes that were output


@dataclass
class Session:
    header: bytes         # everything up to (and including) the first newline
                          # after "Script started..."  (kept verbatim on export)
    frames: List[Frame]
    typescript_path: str
    timing_path: Optional[str]
    synthesized: bool     # True if we invented the timing


# ---------------------------------------------------------------------------
# Caca / absolute-cursor renderer
# ---------------------------------------------------------------------------

class CacaRenderer:
    """Minimal virtual terminal for caca / aa-style output.

    Handles absolute cursor addressing (ESC[H, ESC[Nd, ESC[NG, ESC[r;cH),
    CR, SGR colours (including background), charset switches, and clears.
    Subsequent frames are incremental overwrites, matching ffmpeg -f caca.
    """

    def __init__(self, rows: int = 62, cols: int = 210):
        self.rows = rows
        self.cols = cols
        # grid[row][col] = (char, fg_pair, bg_code, flags)
        # fg_pair: 0=default, 10-17=normal, 18-25=bright, 1000+n=256-color
        # bg_code: 0=default, 40-47=normal bg, 100-107=bright bg
        self.grid: List[List[Tuple[str, int, int, int]]] = [
            [(" ", 0, 0, 0) for _ in range(cols)] for _ in range(rows)
        ]
        self.cursor_r = 0
        self.cursor_c = 0
        self.fg = 0
        self.bg = 0
        self.flags = 0

    def reset(self) -> None:
        self.grid = [
            [(" ", 0, 0, 0) for _ in range(self.cols)] for _ in range(self.rows)
        ]
        self.cursor_r = 0
        self.cursor_c = 0
        self.fg = 0
        self.bg = 0
        self.flags = 0

    def feed(self, data: bytes) -> None:
        """Process a chunk of bytes, updating the grid and cursor."""
        try:
            s = data.decode("utf-8", errors="surrogateescape")
        except Exception:
            s = data.decode("latin-1", errors="replace")

        i = 0
        n = len(s)
        while i < n:
            ch = s[i]
            # ESC sequences
            if ch == "\x1b" and i + 1 < n:
                nxt = s[i + 1]
                if nxt == "[":
                    # CSI
                    j = i + 2
                    while j < n and not (0x40 <= ord(s[j]) <= 0x7E):
                        j += 1
                    if j >= n:
                        break
                    final = s[j]
                    params = s[i + 2:j]
                    i = j + 1
                    self._handle_csi(final, params)
                    continue
                elif nxt in "()":
                    # Charset designation ESC(B, ESC)0, etc. — skip
                    i += 3 if i + 2 < n else i + 2
                    continue
                elif nxt == "]":
                    # OSC — skip until BEL or ST
                    j = i + 2
                    while j < n and s[j] != "\x07" and not (s[j] == "\x1b" and j + 1 < n and s[j + 1] == "\\"):
                        j += 1
                    i = j + 1 if j < n and s[j] == "\x07" else j + 2
                    continue
                else:
                    # Other ESC sequence — skip next char
                    i += 2
                    continue

            if ch == "\r":
                self.cursor_c = 0
            elif ch == "\n":
                self.cursor_r = min(self.rows - 1, self.cursor_r + 1)
                self.cursor_c = 0
            elif ch == "\t":
                self.cursor_c = min(self.cols - 1, (self.cursor_c + 8) & ~7)
            elif ord(ch) >= 32:
                self._put(ch)
            i += 1

    def _put(self, ch: str) -> None:
        if 0 <= self.cursor_r < self.rows and 0 <= self.cursor_c < self.cols:
            self.grid[self.cursor_r][self.cursor_c] = (ch, self.fg, self.bg, self.flags)
        self.cursor_c += 1
        if self.cursor_c >= self.cols:
            self.cursor_c = 0
            self.cursor_r = min(self.rows - 1, self.cursor_r + 1)

    def _handle_csi(self, final: str, params: str) -> None:
        parts = [p for p in params.split(";") if p] if params else []

        if final == "H" or final == "f":
            if len(parts) >= 2:
                try:
                    r = max(1, int(parts[0])) - 1
                    c = max(1, int(parts[1])) - 1
                    self.cursor_r = min(self.rows - 1, r)
                    self.cursor_c = min(self.cols - 1, c)
                except ValueError:
                    self.cursor_r = self.cursor_c = 0
            else:
                self.cursor_r = self.cursor_c = 0
        elif final == "d":
            if parts:
                try:
                    r = max(1, int(parts[0])) - 1
                    self.cursor_r = min(self.rows - 1, r)
                except ValueError:
                    pass
        elif final == "G":
            if parts:
                try:
                    c = max(1, int(parts[0])) - 1
                    self.cursor_c = min(self.cols - 1, c)
                except ValueError:
                    pass
        elif final == "A":
            # CUU: cursor up
            n = int(parts[0]) if parts else 1
            self.cursor_r = max(0, self.cursor_r - n)
        elif final == "B":
            n = int(parts[0]) if parts else 1
            self.cursor_r = min(self.rows - 1, self.cursor_r + n)
        elif final == "C":
            n = int(parts[0]) if parts else 1
            self.cursor_c = min(self.cols - 1, self.cursor_c + n)
        elif final == "D":
            n = int(parts[0]) if parts else 1
            self.cursor_c = max(0, self.cursor_c - n)
        elif final == "J":
            mode = int(parts[0]) if parts else 0
            if mode == 2:
                for r in range(self.rows):
                    for c in range(self.cols):
                        self.grid[r][c] = (" ", 0, 0, 0)
                self.cursor_r = self.cursor_c = 0
            elif mode == 0:
                # Erase from cursor to end
                for c in range(self.cursor_c, self.cols):
                    if 0 <= self.cursor_r < self.rows:
                        self.grid[self.cursor_r][c] = (" ", 0, 0, 0)
                for r in range(self.cursor_r + 1, self.rows):
                    for c in range(self.cols):
                        self.grid[r][c] = (" ", 0, 0, 0)
        elif final == "K":
            for c in range(self.cursor_c, self.cols):
                if 0 <= self.cursor_r < self.rows:
                    self.grid[self.cursor_r][c] = (" ", 0, 0, 0)
        elif final == "m":
            self._handle_sgr(parts)

    def _handle_sgr(self, parts: List[str]) -> None:
        if not parts:
            self.fg = 0
            self.bg = 0
            self.flags = 0
            return
        k = 0
        while k < len(parts):
            try:
                code = int(parts[k])
            except ValueError:
                k += 1
                continue
            k += 1
            if code == 0:
                self.fg = 0
                self.bg = 0
                self.flags = 0
            elif code == 1:
                self.flags |= curses.A_BOLD
            elif code == 2:
                self.flags |= curses.A_DIM
            elif code == 22:
                self.flags &= ~(curses.A_BOLD | curses.A_DIM)
            elif code == 7:
                self.flags |= curses.A_REVERSE
            elif code == 27:
                self.flags &= ~curses.A_REVERSE
            elif 30 <= code <= 37:
                self.fg = 10 + (code - 30)
            elif 90 <= code <= 97:
                self.fg = 18 + (code - 90)
                self.flags |= curses.A_BOLD
            elif 40 <= code <= 47:
                self.bg = code  # 40-47
            elif 100 <= code <= 107:
                self.bg = code  # 100-107 bright bg
            elif code in (38, 48):
                if k < len(parts) and parts[k] == "5" and k + 1 < len(parts):
                    try:
                        n = int(parts[k + 1])
                        if code == 38:
                            self.fg = 1000 + max(0, min(255, n))
                        else:
                            self.bg = 2000 + max(0, min(255, n))
                    except ValueError:
                        pass
                    k += 2
                elif k < len(parts) and parts[k] == "2":
                    k += 4

    def snapshot(self) -> List[List[Tuple[str, int, int, int]]]:
        """Return a copy of the current grid."""
        return [row[:] for row in self.grid]



def is_caca_style(session: Session) -> bool:
    """Detect whether the session is primarily caca / absolute-cursor content.

    Heuristic: high ratio of absolute cursor moves (ESC[Nd, ESC[r;cH) versus
    newlines.  Samples enough data to catch content that starts after a shell
    prompt, and works even when frames are single characters (synthesized timing).
    """
    # Collect up to ~30 KB of body data
    sample = bytearray()
    for f in session.frames:
        sample.extend(f.data)
        if len(sample) >= 30000:
            break
    if len(sample) < 100:
        return False
    import re
    moves = len(re.findall(rb"\x1b\[\d+d", sample)) + len(re.findall(rb"\x1b\[\d+;\d+H", sample))
    newlines = sample.count(b"\n")
    # Also treat alt-screen switch as a strong signal
    alt = b"\x1b[?1049h" in sample
    return (moves > 15 and moves > newlines * 3) or (alt and moves > 5)



def parse_session(ts_path: str, timing_path: Optional[str],
                  default_delay: float = 0.05) -> Session:
    """Load typescript + timing into a list of Frame objects.

    Classic timing format (one line per chunk):
        <delay_seconds> <byte_count>

    The typescript file normally begins with a header line that
    scriptreplay skips.  We preserve that header exactly.
    """
    raw = Path(ts_path).read_bytes()

    # Split off the conventional header (first line).
    # scriptreplay historically ignores the first line.
    if b"\n" in raw:
        first_nl = raw.index(b"\n") + 1
        header = raw[:first_nl]
        body = raw[first_nl:]
    else:
        header = b""
        body = raw

    frames: List[Frame] = []

    if timing_path and Path(timing_path).is_file():
        timing_lines = Path(timing_path).read_text(encoding="utf-8",
                                                   errors="replace").splitlines()
        offset = 0
        for line in timing_lines:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            parts = line.split()
            if len(parts) < 2:
                continue
            try:
                delay = float(parts[0])
                count = int(parts[1])
            except ValueError:
                continue
            if count < 0:
                continue
            chunk = body[offset:offset + count]
            # If the file is shorter than expected we still keep what we have
            frames.append(Frame(delay=delay, data=chunk))
            offset += count
        # Any trailing bytes that were not accounted for by the timing file
        # are attached as a final zero-delay frame so nothing is lost.
        if offset < len(body):
            frames.append(Frame(delay=0.0, data=body[offset:]))
        synthesized = False
    else:
        # Synthesize one frame per character with a fixed delay.
        # This is the "logical / easy-to-work-with" fallback.
        for i, byte in enumerate(body):
            # First character gets a tiny delay so replay starts cleanly.
            d = 0.0 if i == 0 else default_delay
            frames.append(Frame(delay=d, data=bytes([byte])))
        synthesized = True

    return Session(
        header=header,
        frames=frames,
        typescript_path=ts_path,
        timing_path=timing_path,
        synthesized=synthesized,
    )



def export_session(session: Session, start: int, end: int,
                   out_ts: str, out_timing: str) -> None:
    """Write a new typescript + timing pair that scriptreplay can play.

    start/end are inclusive frame indices.
    Delays of the selected frames are kept as-is (the first delay of the
    selection becomes the initial pause of the new recording).

    The conventional ``Script started on …`` header line is preserved so
    that scriptreplay plays the export correctly.
    """
    if start > end:
        start, end = end, start
    start = max(0, start)
    end = min(len(session.frames) - 1, end)

    selected = session.frames[start:end + 1]

    # Build body and prepend the original header (required by scriptreplay)
    body = b"".join(f.data for f in selected)
    Path(out_ts).write_bytes(session.header + body)

    # Write timing file (classic format)
    with open(out_timing, "w", encoding="utf-8") as fh:
        for f in selected:
            # Keep original delay; scriptreplay will honour it.
            fh.write(f"{f.delay:.6f} {len(f.data)}\n")

    # Quick sanity: total bytes must match
    total = sum(len(f.data) for f in selected)
    assert total == len(body)


# ---------------------------------------------------------------------------
# Curses UI
# ---------------------------------------------------------------------------

class App:
    def __init__(self, session: Session):
        self.session = session
        self.n = len(session.frames)
        self.pos = 0                    # current frame index
        self.sel_start: Optional[int] = None
        self.sel_end: Optional[int] = None
        self.playing = False
        self.play_speed = 1.0           # higher = faster
        self.status = ""
        self.last_export: Optional[Tuple[str, str]] = None

        # Detect caca / absolute-cursor content
        self.caca_mode = is_caca_style(session)
        self.caca: Optional[CacaRenderer] = None
        if self.caca_mode:
            self.caca = CacaRenderer(rows=40, cols=120)
            self.status = "caca renderer active"

        # For the classic preview pane we keep a rolling buffer of recent output
        self.preview_buf = bytearray()
        self._rebuild_preview()


    # ---- helpers ---------------------------------------------------------

    def _in_selection(self, idx: int) -> bool:
        if self.sel_start is None or self.sel_end is None:
            return False
        a, b = sorted((self.sel_start, self.sel_end))
        return a <= idx <= b

    def _selection_range(self) -> Tuple[int, int]:
        if self.sel_start is None or self.sel_end is None:
            return 0, self.n - 1
        return sorted((self.sel_start, self.sel_end))

    # Clear-screen markers: only sequences that erase the display.
    # Bare ESC[H (cursor home) is intentionally omitted — it only moves the
    # cursor; treating it as a clear caused needless blank flashes.
    _CLEAR_MARKERS = (
        b"\x1b[H\x1b[2J",
        b"\x1b[2J\x1b[H",
        b"\x1b[H\x1b[J",
        b"\x1b[2J",
        b"\x1b[H\x1b[3J",
        b"\x1b[3J\x1b[H",
    )

    def _apply_chunk(self, chunk: bytes, max_bytes: int = 12000) -> None:
        """Append one frame's data to the preview, honouring clear-screen sequences.

        Timing files often split a clear and the following redraw into two
        entries (e.g. 11-byte ESC[H ESC[2J ESC[3J, then ~2 KB of content).
        If we blank the buffer on the clear-only entry, the UI shows empty
        for the whole inter-frame gap.  When a clear leaves the buffer empty
        we *hold* the previous frame until real content arrives — matching
        what the eye sees under scriptreplay (clear+redraw is effectively
        instantaneous).

        ``_pending_clear`` tracks that a clear was seen and the next content
        must *replace* the held frame, not append to it.
        """
        if not hasattr(self, "_pending_clear"):
            self._pending_clear = False

        previous = bytes(self.preview_buf)

        # If a clear is pending, don't append onto the held frame — start
        # from empty so new content replaces what was held.
        base = b"" if self._pending_clear else previous
        combined = base + chunk

        last_clear_end = -1
        for marker in self._CLEAR_MARKERS:
            idx = combined.rfind(marker)
            if idx != -1:
                end = idx + len(marker)
                if end > last_clear_end:
                    last_clear_end = end
        if last_clear_end >= 0:
            new_buf = bytearray(combined[last_clear_end:])
            saw_clear = True
        else:
            new_buf = bytearray(combined)
            saw_clear = False

        # Consume a stray ESC[3J / ESC[H] left after the main clear marker
        for extra in (b"\x1b[3J", b"\x1b[H"):
            if new_buf.startswith(extra):
                new_buf = bytearray(new_buf[len(extra):])

        if len(new_buf) > max_bytes:
            new_buf = bytearray(new_buf[-max_bytes:])

        if len(new_buf) < 10:
            # Clear-only (or empty) gap: keep showing the last good frame
            if len(previous) >= 10:
                self.preview_buf = bytearray(previous)
            else:
                self.preview_buf = new_buf
            if saw_clear or self._pending_clear:
                self._pending_clear = True
        else:
            self.preview_buf = new_buf
            self._pending_clear = False

    def _rebuild_preview(self, max_bytes: int = 12000) -> None:
        """Full rebuild from frame 0 … pos.  Used for backward seeks."""
        self.preview_buf = bytearray()
        self._pending_clear = False
        if self.caca is not None:
            self.caca.reset()
        for i in range(self.pos + 1):
            self._apply_chunk(self.session.frames[i].data, max_bytes)
            if self.caca is not None:
                self.caca.feed(self.session.frames[i].data)

    def step(self, delta: int) -> None:
        new = max(0, min(self.n - 1, self.pos + delta))
        if new == self.pos:
            return
        if new == self.pos + 1:
            # Fast path: append only the new frame
            self.pos = new
            self._apply_chunk(self.session.frames[self.pos].data)
            if self.caca is not None:
                self.caca.feed(self.session.frames[self.pos].data)
        elif new > self.pos:
            # Jump forward: append the intervening frames
            for i in range(self.pos + 1, new + 1):
                self._apply_chunk(self.session.frames[i].data)
                if self.caca is not None:
                    self.caca.feed(self.session.frames[i].data)
            self.pos = new
        else:
            # Backward: full rebuild
            self.pos = new
            self._rebuild_preview()


    def begin_selection(self) -> None:
        """Begin selection at the current frame."""
        self.sel_start = self.pos
        self.sel_end = self.pos
        self.status = f"Selection begun at frame {self.pos}"

    def select_up_to_here(self) -> None:
        """Set the end of the selection to the current frame.
        If no selection has been started yet, begin one here as well.
        """
        if self.sel_start is None:
            self.sel_start = self.pos
        self.sel_end = self.pos
        a, b = self._selection_range()
        self.status = f"Selection {a}–{b}"

    def extend_selection(self) -> None:
        """Advance one frame and grow the right edge of the selection to it.
        If no selection exists yet, begin one at the new position.
        """
        if self.pos >= self.n - 1:
            self.status = "Already at last frame"
            return
        self.step(1)
        if self.sel_start is None:
            self.sel_start = self.pos
            self.sel_end = self.pos
        else:
            # Keep the left edge; move the right edge to the new playhead
            a, _ = self._selection_range()
            self.sel_start = a
            self.sel_end = self.pos
        a, b = self._selection_range()
        self.status = f"Selection {a}–{b}"

    def shrink_selection(self) -> None:
        """Move the right edge one frame left (and move playhead with it).
        Does nothing if the selection is a single frame or empty.
        """
        if self.sel_start is None or self.sel_end is None:
            self.status = "No selection to shrink"
            return
        a, b = self._selection_range()
        if a >= b:
            self.status = "Selection is already a single frame"
            return
        self.sel_start = a
        self.sel_end = b - 1
        self.pos = self.sel_end
        self._rebuild_preview()
        self.status = f"Selection {self.sel_start}–{self.sel_end}"

    def clear_selection(self) -> None:
        self.sel_start = self.sel_end = None
        self.status = "Selection cleared"

    def do_export(self) -> None:
        a, b = self._selection_range()
        base = Path(self.session.typescript_path).stem + "_edited"
        # Avoid clobbering in the current directory by using a simple counter
        i = 1
        while True:
            out_ts = f"{base}_{i}.typescript"
            out_tm = f"{base}_{i}.timing"
            if not (Path(out_ts).exists() or Path(out_tm).exists()):
                break
            i += 1
        try:
            export_session(self.session, a, b, out_ts, out_tm)
            self.last_export = (out_ts, out_tm)
            self.status = f"Exported frames {a}-{b} → {out_ts} + {out_tm}"
        except Exception as e:
            self.status = f"Export failed: {e}"

    # ---- drawing ---------------------------------------------------------

    def _init_colors(self) -> None:
        """Set up color pairs used by the UI and by the ANSI preview renderer.

        Supports both the classic 16-colour SGR codes and 256-colour
        ``38;5;N`` / ``48;5;N`` sequences.  When the terminal reports
        ``curses.COLORS >= 256`` we allocate pairs for the full cube;
        otherwise we fall back to a nearest-16 approximation.
        """
        curses.start_color()
        try:
            curses.use_default_colors()
        except curses.error:
            pass

        self._has_256 = curses.COLORS >= 256

        # UI pairs (1–7)
        curses.init_pair(1, curses.COLOR_CYAN, -1)             # header
        curses.init_pair(2, curses.COLOR_BLACK, curses.COLOR_CYAN)   # timeline selected
        curses.init_pair(3, curses.COLOR_BLACK, curses.COLOR_YELLOW) # playhead
        curses.init_pair(4, curses.COLOR_GREEN, -1)
        curses.init_pair(5, curses.COLOR_YELLOW, -1)            # status
        curses.init_pair(6, curses.COLOR_WHITE, -1)             # normal timeline
        curses.init_pair(7, curses.COLOR_BLACK, curses.COLOR_BLUE)

        # Classic 16-colour pairs (10–25)
        ansi16 = [
            curses.COLOR_BLACK, curses.COLOR_RED, curses.COLOR_GREEN,
            curses.COLOR_YELLOW, curses.COLOR_BLUE, curses.COLOR_MAGENTA,
            curses.COLOR_CYAN, curses.COLOR_WHITE,
        ]
        for i, c in enumerate(ansi16):
            curses.init_pair(10 + i, c, -1)   # normal 30–37
            curses.init_pair(18 + i, c, -1)   # bright 90–97

        # Background-aware pairs for caca (pairs 50–113)
        # Layout: for each of 8 fg × 8 bg = 64 pairs, starting at 50
        # fg index 0-7 maps to colors 0-7, bg index 0-7 maps to colors 0-7
        self._fgbg_base = 50
        bg_colors = [
            curses.COLOR_BLACK, curses.COLOR_RED, curses.COLOR_GREEN,
            curses.COLOR_YELLOW, curses.COLOR_BLUE, curses.COLOR_MAGENTA,
            curses.COLOR_CYAN, curses.COLOR_WHITE,
        ]
        for fg_i in range(8):
            for bg_i in range(8):
                pair = self._fgbg_base + fg_i * 8 + bg_i
                try:
                    curses.init_pair(pair, ansi16[fg_i], bg_colors[bg_i])
                except curses.error:
                    pass

        # 256-colour pairs: use pair numbers 30 … 30+255 when available.
        self._pair_256_base = 30
        if self._has_256:
            pass

    def _fgbg_pair(self, fg: int, bg: int) -> int:
        """Return a color pair for the given fg/bg combination.

        fg: 0=default, 10-17=normal, 18-25=bright
        bg: 0=default, 40-47=normal, 100-107=bright
        """
        # Map fg to 0-7
        if 10 <= fg <= 17:
            fg_i = fg - 10
        elif 18 <= fg <= 25:
            fg_i = fg - 18
        else:
            fg_i = 7  # default to white

        # Map bg to 0-7
        if 40 <= bg <= 47:
            bg_i = bg - 40
        elif 100 <= bg <= 107:
            bg_i = bg - 100
        else:
            bg_i = 0  # default to black

        return self._fgbg_base + fg_i * 8 + bg_i


    def _color256_pair(self, n: int) -> int:
        """Return a curses color-pair number for ANSI 256-colour index *n*.

        Always maps through a tuned 16-colour approximation.  Passing raw
        256-colour indices to curses.init_pair is unreliable: many terminals
        report COLORS=256 yet display the wrong hue (e.g. 226→green, 196→blue),
        which is exactly the broken fire palette we were seeing.  The exported
        typescript still carries the original 256-colour codes for accurate
        scriptreplay playback.
        """
        n = max(0, min(255, n))
        return 10 + self._approx_16(n)

    @staticmethod
    def _approx_16(n: int) -> int:
        """Map a 256-colour index to the nearest basic ANSI colour 0–7.

        0 black, 1 red, 2 green, 3 yellow, 4 blue, 5 magenta, 6 cyan, 7 white.

        Tuned so the common “fire” palette (reds / oranges / yellows /
        near-white) lands on red, yellow, or white — never green or blue.
        """
        if n < 16:
            return n % 8

        if n >= 232:
            # Greyscale ramp 232 (dark) … 255 (white)
            level = n - 232  # 0..23
            if level <= 4:
                return 0
            return 7

        # 6×6×6 colour cube (indices 16–231)
        # channel values 0–5 ↔ intensities ≈ [0, 95, 135, 175, 215, 255]
        idx = n - 16
        r, g, b = idx // 36, (idx // 6) % 6, idx % 6

        if r <= 1 and g <= 1 and b <= 1:
            return 0  # near black

        # Bright warm colours (fire): high R, some G, low B → yellow or red
        # Catches 202, 208, 214, 220, 226, 227, etc.
        if r >= 3 and b <= 1 and r >= g:
            if g >= 2:
                return 3  # orange / yellow
            return 1      # deep red-orange / red

        if r >= 4 and g >= 4 and b >= 4:
            return 7  # near white

        # Channels that are "on" (threshold 2 ≈ intensity 135)
        R, G, B = r >= 2, g >= 2, b >= 2

        if R and G and B:
            return 7          # light grey / white
        if R and G and not B:
            return 3          # yellow
        if R and B and not G:
            return 5          # magenta
        if G and B and not R:
            return 6          # cyan
        if R and not G and not B:
            return 1          # red
        if G and not R and not B:
            return 2          # green
        if B and not R and not G:
            return 4          # blue

        # Fallback: strongest single channel
        if r >= g and r >= b:
            return 1
        if g >= r and g >= b:
            return 2
        return 4

    def _ansi_to_spans(self, data: bytes) -> List[Tuple[str, int, int]]:
        """Parse raw session bytes into (text, pair_number, attr_flags) spans.

        Supports:
          - classic 16-colour SGR (30–37, 90–97, …)
          - 256-colour SGR (38;5;N and 48;5;N)
          - bold / dim / reverse

        pair_number is resolved at draw time via color_pair().  Clear-screen
        and other non-SGR CSI sequences are simply dropped so they do not
        appear as garbage in the preview.
        """
        spans: List[Tuple[str, int, int]] = []
        pair = 0
        flags = 0
        i = 0
        text_buf: List[str] = []

        def flush() -> None:
            if text_buf:
                spans.append(("".join(text_buf), pair, flags))
                text_buf.clear()

        try:
            s = data.decode("utf-8", errors="surrogateescape")
        except Exception:
            s = data.decode("latin-1", errors="replace")

        while i < len(s):
            ch = s[i]
            if ch == "\x1b" and i + 1 < len(s) and s[i + 1] == "[":
                flush()
                j = i + 2
                while j < len(s) and not (0x40 <= ord(s[j]) <= 0x7E):
                    j += 1
                if j >= len(s):
                    break
                final = s[j]
                params_str = s[i + 2:j]
                i = j + 1

                if final != "m":
                    # Non-SGR CSI (cursor moves, clears, …) – already handled
                    # by the clear-screen logic in _rebuild_preview; drop here.
                    continue

                # Parse SGR parameter list, handling 38;5;N / 48;5;N
                parts: List[str] = params_str.split(";") if params_str else ["0"]
                k = 0
                while k < len(parts):
                    p = parts[k].strip()
                    k += 1
                    if not p:
                        continue
                    try:
                        code = int(p)
                    except ValueError:
                        continue

                    if code == 0:
                        pair, flags = 0, 0
                    elif code == 1:
                        flags |= curses.A_BOLD
                    elif code == 2:
                        flags |= curses.A_DIM
                    elif code == 7:
                        flags |= curses.A_REVERSE
                    elif code == 22:
                        flags &= ~(curses.A_BOLD | curses.A_DIM)
                    elif code == 27:
                        flags &= ~curses.A_REVERSE
                    elif 30 <= code <= 37:
                        pair = 10 + (code - 30)
                    elif 90 <= code <= 97:
                        pair = 18 + (code - 90)
                        flags |= curses.A_BOLD
                    elif 40 <= code <= 47 or 100 <= code <= 107:
                        flags |= curses.A_REVERSE
                    elif code in (38, 48):
                        # 256-colour or RGB: 38;5;N  or  38;2;r;g;b
                        if k < len(parts) and parts[k].strip() == "5":
                            k += 1
                            if k < len(parts):
                                try:
                                    n = int(parts[k].strip())
                                    k += 1
                                    # Store the 256-index encoded as
                                    # pair = 1000 + n  (decoded at draw time)
                                    pair = 1000 + max(0, min(255, n))
                                except ValueError:
                                    pass
                        elif k < len(parts) and parts[k].strip() == "2":
                            # Truecolour – skip the three RGB components
                            k += 1
                            k += 3
                    # else: ignore other codes
                continue

            if ch == "\r":
                # CR+LF → single newline; bare CR → ignore (cursor-to-col-0
                # without a full terminal emulator isn't worth the complexity
                # here and was doubling blank lines in the fire animation)
                if i + 1 < len(s) and s[i + 1] == "\n":
                    pass  # absorb; the following \n will emit the newline
                # else: drop bare CR
            elif ch == "\n":
                flush()
                text_buf.append("\n")
                flush()
            elif ch == "\t":
                text_buf.append("    ")
            elif ord(ch) < 32:
                text_buf.append("·")
            else:
                text_buf.append(ch)
            i += 1

        flush()
        return spans

    def _draw_preview(self, stdscr, start_y: int, height: int, width: int) -> None:
        """Render the preview.  Uses the caca virtual terminal when active."""
        if self.caca is not None:
            self._draw_caca(stdscr, start_y, height, width)
            return

        # Classic line-based preview
        spans = self._ansi_to_spans(bytes(self.preview_buf))

        # Expand into lines of (char, pair_code, flags)
        lines: List[List[Tuple[str, int, int]]] = [[]]
        for text, pair, flags in spans:
            for ch in text:
                if ch == "\n":
                    lines.append([])
                else:
                    lines[-1].append((ch, pair, flags))

        visible = lines[-height:] if len(lines) > height else lines

        for row, line in enumerate(visible):
            y = start_y + row
            x = 0
            for ch, pair, flags in line:
                if x >= width - 1:
                    break
                try:
                    attr = flags
                    if pair >= 1000:
                        # 256-colour index encoded as 1000+N
                        p = self._color256_pair(pair - 1000)
                        attr |= curses.color_pair(p)
                    elif pair:
                        attr |= curses.color_pair(pair)
                    stdscr.addstr(y, x, ch, attr)
                except curses.error:
                    pass
                x += 1
            try:
                stdscr.addstr(y, x, " " * (width - 1 - x))
            except curses.error:
                pass

    def _draw_caca(self, stdscr, start_y: int, height: int, width: int) -> None:
        """Draw the caca virtual-terminal grid into the preview area."""
        grid = self.caca.snapshot()
        for row in range(min(height, len(grid))):
            y = start_y + row
            for col in range(min(width - 1, len(grid[row]))):
                ch, fg, bg, flags = grid[row][col]
                try:
                    attr = flags
                    # Use combined fg/bg pair when we have a background
                    if bg:
                        p = self._fgbg_pair(fg, bg)
                        attr |= curses.color_pair(p)
                    elif fg >= 1000:
                        p = self._color256_pair(fg - 1000)
                        attr |= curses.color_pair(p)
                    elif fg:
                        attr |= curses.color_pair(fg)
                    stdscr.addstr(y, col, ch, attr)
                except curses.error:
                    pass
            try:
                stdscr.addstr(y, min(width - 1, len(grid[row])),
                              " " * max(0, width - 1 - len(grid[row])))
            except curses.error:
                pass




    def draw(self, stdscr) -> None:
        stdscr.erase()
        h, w = stdscr.getmaxyx()
        if h < 10 or w < 40:
            stdscr.addstr(0, 0, "Terminal too small")
            stdscr.refresh()
            return

        if not getattr(self, "_colors_ready", False):
            self._init_colors()
            self._colors_ready = True

        # ---- top status bar ----
        ts_name = Path(self.session.typescript_path).name
        tm_name = (Path(self.session.timing_path).name
                   if self.session.timing_path else "(synthesized)")
        mode = "SYNTH" if self.session.synthesized else "TIMING"
        if self.caca_mode:
            mode += " · CACA"
        a, b = self._selection_range()

        sel_info = (f"sel {a}–{b}" if self.sel_start is not None
                    else "no selection")
        top = (f" ts-edit │ {ts_name}  +  {tm_name}  [{mode}]  "
               f"frame {self.pos}/{max(0, self.n-1)}  {sel_info}")
        top = top[:w - 1]
        stdscr.attron(curses.color_pair(1) | curses.A_BOLD)
        stdscr.addstr(0, 0, top.ljust(w - 1))
        stdscr.attroff(curses.color_pair(1) | curses.A_BOLD)

        # ---- preview pane (lines 2 .. h-6) ----
        preview_h = max(3, h - 7)
        self._draw_preview(stdscr, 2, preview_h, w)

        # ---- timeline (near bottom) ----
        tl_y = h - 4
        tl_width = w - 2

        # Build cells.  Playhead uses a high-contrast yellow block;
        # selection uses cyan; everything else is dim.
        cells: List[Tuple[str, int]] = []
        if self.n <= tl_width:
            for i in range(self.n):
                if i == self.pos:
                    cells.append(("█", 3))          # playhead – yellow bg
                elif self._in_selection(i):
                    cells.append(("█", 2))          # selected – cyan bg
                else:
                    cells.append(("░", 6))
        else:
            for col in range(tl_width):
                f0 = int(col * self.n / tl_width)
                f1 = max(f0 + 1, int((col + 1) * self.n / tl_width))
                selected = any(self._in_selection(i) for i in range(f0, f1))
                has_playhead = f0 <= self.pos < f1
                if has_playhead:
                    cells.append(("█", 3))
                elif selected:
                    cells.append(("█", 2))
                else:
                    cells.append(("░", 6))

        try:
            stdscr.addstr(tl_y, 0, " ")
        except curses.error:
            pass
        for i, (ch, pair) in enumerate(cells):
            try:
                # Playhead also gets bold + reverse for maximum visibility
                attr = curses.color_pair(pair)
                if pair == 3:
                    attr |= curses.A_BOLD
                stdscr.addstr(tl_y, 1 + i, ch, attr)
            except curses.error:
                pass

        # Timeline labels
        try:
            label = f"0{'':>{max(0, tl_width // 2 - 3)}}{self.n - 1}"
            stdscr.addstr(tl_y + 1, 1, label[:tl_width])
        except curses.error:
            pass

        # ---- transport / help line ----
        help1 = (" ←/→ step  Space play  b begin  e up-to-here  "
                 "x extend  z shrink  c clear  s export  q quit")
        try:
            stdscr.addstr(h - 2, 0, help1[:w - 1])
        except curses.error:
            pass

        # Status
        try:
            stdscr.attron(curses.color_pair(5))
            stdscr.addstr(h - 1, 0, self.status[:w - 1].ljust(w - 1))
            stdscr.attroff(curses.color_pair(5))
        except curses.error:
            pass

        stdscr.refresh()

    # ---- main loop -------------------------------------------------------

    def run(self, stdscr) -> None:
        curses.curs_set(0)
        stdscr.nodelay(True)
        stdscr.timeout(10)          # 10 ms tick – responsive play catch-up

        # Playback clock: wall-time when we started playing from play_origin_pos
        play_origin_wall = 0.0
        play_origin_pos = 0
        # Precompute cumulative time at each frame for O(1) deadline checks
        cum = [0.0] * self.n
        t = 0.0
        for i, fr in enumerate(self.session.frames):
            cum[i] = t
            t += fr.delay

        while True:
            self.draw(stdscr)
            key = stdscr.getch()

            if key == -1:
                if self.playing and self.pos < self.n - 1:
                    now = time.monotonic()
                    # How far (in session-time) should we be?
                    elapsed = (now - play_origin_wall) * self.play_speed
                    target = cum[play_origin_pos] + elapsed
                    # Cap individual long pauses so a multi-second delay
                    # doesn't freeze the UI for the full duration
                    max_pause = 0.4 * self.play_speed
                    # Advance as many frames as needed to catch up
                    advanced = False
                    while self.pos < self.n - 1:
                        next_t = cum[self.pos + 1]
                        # Effective wait for this step (clamped)
                        step_delay = self.session.frames[self.pos + 1].delay
                        if step_delay > max_pause:
                            # Treat oversized gaps as max_pause
                            if elapsed < (cum[self.pos] - cum[play_origin_pos]
                                          + max_pause):
                                break
                        elif next_t > target:
                            break
                        self.step(1)
                        advanced = True
                        if self.pos >= self.n - 1:
                            self.playing = False
                            self.status = "Reached end"
                            break
                    # If we didn't move and there's a long gap, still nudge
                    # after max_pause so the UI doesn't look frozen
                    if (not advanced and self.pos < self.n - 1
                            and self.session.frames[self.pos + 1].delay > max_pause
                            and elapsed >= (cum[self.pos] - cum[play_origin_pos]
                                            + max_pause)):
                        self.step(1)
                continue

            # Key handling
            if key in (ord("q"), ord("Q"), 27):          # q or Esc
                break
            elif key in (curses.KEY_RIGHT, ord("."), ord("l")):
                self.step(1)
                self.playing = False
            elif key in (curses.KEY_LEFT, ord(","), ord("h")):
                self.step(-1)
                self.playing = False
            elif key in (curses.KEY_NPAGE,):             # Page Down
                self.step(20)
                self.playing = False
            elif key in (curses.KEY_PPAGE,):             # Page Up
                self.step(-20)
                self.playing = False
            elif key in (ord(" "),):
                self.playing = not self.playing
                if self.playing:
                    play_origin_wall = time.monotonic()
                    play_origin_pos = self.pos
                    self.status = "Playing…"
                else:
                    self.status = "Paused"
            elif key in (ord("b"), ord("B")):
                self.begin_selection()
            elif key in (ord("e"), ord("E")):
                self.select_up_to_here()
            elif key in (ord("x"), ord("X")):
                self.extend_selection()
                self.playing = False
            elif key in (ord("z"), ord("Z")):
                self.shrink_selection()
                self.playing = False
            elif key in (ord("c"), ord("C")):
                self.clear_selection()
            elif key in (ord("s"), ord("S")):
                self.do_export()
            elif key in (ord("0"),):
                self.pos = 0
                self._rebuild_preview()
                self.playing = False
            elif key in (ord("$"), ord("G")):
                self.pos = self.n - 1
                self._rebuild_preview()
                self.playing = False
            elif key in (ord("+"), ord("=")):
                self.play_speed = min(8.0, self.play_speed * 1.5)
                self.status = f"Play speed ×{self.play_speed:.1f}"
            elif key in (ord("-"),):
                self.play_speed = max(0.25, self.play_speed / 1.5)
                self.status = f"Play speed ×{self.play_speed:.1f}"


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main() -> int:
    parser = argparse.ArgumentParser(
        description="Frame-by-frame editor for script/scriptreplay typescripts",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Keyboard:
  ← →  or  , .     step one frame
  PgUp/PgDn        jump 20 frames
  Space            play / pause

  Selection (recommended workflow):
  b                begin selection here
  e                select up to here (set end point)
  x                extend selection one frame right (moves playhead too)
  z                shrink selection one frame from the right
  c                clear selection

  s                export selected range (new .typescript + .timing)
  0 / $            jump to start / end
  + / -            faster / slower playback
  q / Esc          quit

Typical edit:
  1. Move to the first frame you want to keep  →  press b
  2. Move to the last frame you want to keep   →  press e
     (or repeatedly press x to grow the selection while scrubbing)
  3. Press s to export

Export produces a pair of files that can be played immediately with:
  scriptreplay --timing <new.timing> <new.typescript>
""")
    parser.add_argument("typescript",
                        help="Path to the typescript (session log) file")
    parser.add_argument("timing", nargs="?", default=None,
                        help="Optional timing file (classic format). "
                             "If omitted, fixed per-character delays are used.")
    parser.add_argument("--delay", type=float, default=0.05,
                        help="Default delay (seconds) per character when "
                             "synthesizing timing (default: 0.05)")
    args = parser.parse_args()

    if not Path(args.typescript).is_file():
        print(f"error: typescript not found: {args.typescript}", file=sys.stderr)
        return 1

    try:
        session = parse_session(args.typescript, args.timing, args.delay)
    except Exception as e:
        print(f"error loading session: {e}", file=sys.stderr)
        return 1

    if not session.frames:
        print("error: no frames found (empty typescript?)", file=sys.stderr)
        return 1

    print(f"Loaded {len(session.frames)} frames "
          f"({'synthesized timing' if session.synthesized else 'from timing file'})")
    print("Starting UI… (q to quit)")
    time.sleep(0.4)

    app = App(session)
    try:
        curses.wrapper(app.run)
    except KeyboardInterrupt:
        pass

    if app.last_export:
        print(f"\nLast export: {app.last_export[0]}  +  {app.last_export[1]}")
        print(f"Replay with:  scriptreplay --timing {app.last_export[1]} {app.last_export[0]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
