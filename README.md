# ts-edit

**Pure-terminal frame-by-frame editor for `script` / `scriptreplay` session recordings.**

Trim lead-in and lead-out from a recorded terminal session without manually counting characters or recalculating delays. Mark a range visually on a timeline, preview with full ANSI fidelity (including caca/aa animations), and export a new pair of files that `scriptreplay` can play immediately.

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.8+](https://img.shields.io/badge/python-3.8+-blue.svg)](https://www.python.org/downloads/)

## Features

- **Frame-by-frame scrubbing** with original timing preserved
- **Visual selection** on a timeline (cyan = keep, yellow = playhead, dim = discard)
- **Live ANSI preview** with 16-colour and 256-colour support
- **Caca / aa renderer** — automatic detection and correct rendering of absolute-cursor content (e.g. `ffmpeg -f caca`)
- **Keyboard-first** workflow — no mouse required
- **Instant export** — produces a scriptreplay-compatible `.typescript` + `.timing` pair
- **Pure terminal** — uses only the Python standard library (`curses`)

## Requirements

- Python 3.8+
- A terminal that supports curses (virtually every Linux/macOS terminal)
- `script` / `scriptreplay` (util-linux) for recording and playback

No extra packages or GUI required.

## Installation

```bash
# Clone
git clone https://github.com/yourusername/ts-edit.git
cd ts-edit

# Optional: make executable
chmod +x ts-edit.py

# Optional: install man page
sudo cp ts-edit.1 /usr/local/share/man/man1/
sudo mandb
```

## Quick start

```bash
# Record a session
script --log-out my.session --log-timing my.timing
# … do work …
exit

# Edit / trim
python3 ts-edit.py my.session my.timing

# Or without a timing file (fixed per-character delays are synthesized)
python3 ts-edit.py my.session
```

## Keyboard

| Key | Action |
|-----|--------|
| `←` `→` or `,` `.` | Step one frame backward / forward |
| `PgUp` `PgDn` | Jump ±20 frames |
| `Space` | Play / pause (respects original delays) |
| **`b`** | **Begin selection here** |
| **`e`** | **Select up to here** (set end point) |
| **`x`** | Extend selection one frame right (moves playhead) |
| **`z`** | Shrink selection one frame from the right |
| `c` | Clear selection |
| `s` | **Export** selected range |
| `0` / `$` | Jump to first / last frame |
| `+` / `-` | Faster / slower playback |
| `q` / `Esc` | Quit |

### Typical edit workflow

1. Scrub to the first frame you want to keep → press **`b`**
2. Scrub to the last frame you want to keep → press **`e`**  
   (or repeatedly press **`x`** to grow the selection while the playhead advances)
3. Press **`s`** to export

## Interface

```
 ts-edit │ my.session  +  my.timing  [TIMING · CACA]  frame 42/312  sel 18–210
───────────────────────────────────────────────────────────────────────
… (live preview — classic ANSI or caca virtual terminal) …

 ░░░░░░░░████████████████████████████░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░
 0     cyan = selected (keep)   yellow = playhead   dim = discard
───────────────────────────────────────────────────────────────────────
 ←/→ step  Space play  b begin  e up-to-here  x extend  z shrink  …
 status message / last export path
```

- Top line shows both the typescript and timing file (or “(synthesized)”).
- Timeline: **cyan = selected**, **yellow block = playhead**, dim = unselected.
- Preview automatically switches to the **caca renderer** when absolute-cursor content is detected (status shows `· CACA`).

## Export

Pressing `s` writes:

- `*_edited_N.typescript`
- `*_edited_N.timing`

Replay immediately:

```bash
scriptreplay --timing my_edited_1.timing my_edited_1.typescript
```

Delays and byte counts inside the selected range are preserved exactly. Lead-in and lead-out frames are simply omitted. The conventional `Script started on …` header is kept so `scriptreplay` plays the export correctly.

## Caca / aa support

When the session contains absolute-cursor content (many `ESC[Nd`, `ESC[r;cH`, alt-screen switch, almost no newlines), ts-edit automatically uses a virtual-terminal renderer that:

- Tracks a character grid and cursor
- Handles absolute positioning, CR, and incremental overwrites
- Renders foreground + background colour pairs for correct shading

This correctly displays output from tools such as `ffmpeg -f caca` that would otherwise appear as scrolling garbage in a simple line-based preview.

## Timing handling

- **With a timing file** (classic `script` format: `delay bytecount` per line)  
  Each timing entry becomes one frame. Original chunk boundaries and exact delays are kept.

- **Without a timing file**  
  One frame per byte is synthesized with a fixed delay (default 0.05 s, changeable with `--delay`).

## Options

```
usage: ts-edit.py [-h] [--delay DELAY] typescript [timing]

positional arguments:
  typescript    Path to the typescript (session log) file
  timing        Optional timing file (classic format). If omitted,
                fixed per-character delays are used.

options:
  -h, --help    show this help message and exit
  --delay DELAY Default delay (seconds) per character when synthesizing
                timing (default: 0.05)
```

## Limitations

- Advanced multi-stream timing formats (input+output) are not yet parsed.
- Very large sessions rebuild the preview from the start on backward seeks (fine for typical interactive recordings).
- No mouse support (by design — keyboard-first).

## License

This is free and unencumbered software released into the public domain.

Anyone is free to copy, modify, publish, use, compile, sell, or distribute this software, either in source code form or as a compiled binary, for any purpose, commercial or non-commercial, and by any means.

In jurisdictions that recognize copyright laws, the author or authors of this software dedicate any and all copyright interest in the software to the public domain. We make this dedication for the benefit of the public at large and to the detriment of our heirs and successors.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY, FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE AUTHORS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM, OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE SOFTWARE.

For more information, please refer to https://unlicense.org

## See also

- `script(1)`, `scriptreplay(1)` — util-linux
- `caca(1)`, `ffmpeg(1)` — for aa/caca output
