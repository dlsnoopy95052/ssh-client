# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Running the applications

```bash
# Desktop client (primary)
python ssh_client.py

# Web client (legacy)
pip install -r requirements.txt
python app.py          # then open http://127.0.0.1:5000
```

## Tests

```bash
python -m unittest test_app.py      # web client's sanitize_output()
python -m unittest test_zmodem.py   # ZMODEM: loopback + real lrzsz via WSL
```

`test_zmodem.py`'s interop tests run real `sz`/`rz` inside WSL (skipped if unavailable). The loopback tests alone cannot catch protocol-convention bugs — both ends share any mistake — so always run the interop tests after touching `Zmodem`.  
The rest of `ssh_client.py` (UI, terminal) has no automated tests — verify manually by running the client.

## Two coexisting implementations

This repo contains two separate SSH client implementations:

| File | Stack | Purpose |
|------|-------|---------|
| `ssh_client.py` | tkinter + paramiko + pyte | **Primary** desktop client with full TUI |
| `app.py` + `index.html` | Flask + paramiko | Legacy web client, command-response only (no TUI) |

All active development happens in `ssh_client.py`. `app.py` is no longer the focus.

## ssh_client.py architecture

Three main classes:

### `_TerminalCanvas` (tk.Frame)
Canvas-based terminal renderer. Key responsibilities:
- **Font calibration**: Consolas for ASCII (`_cell_w = measure("M")`), then binary-searches a CJK font family so `measure("中") ≈ cell_w * 2` — this is what makes box-drawing TUI characters align correctly.
- **`set_screen(screen, hist_len, cursor_col, cursor_row)`**: primary render path. Reads directly from pyte `screen.history.top` (deque) and `screen.buffer` (dict-like). Resolves ANSI/256 colors via `_TERM_PALETTE`. Draws history rows first, then current screen rows, then block cursor, then selection overlay.
- **`set_lines(lines, ...)`**: secondary/plain-text render path, still called by `SSHApp._write()`.
- **Selection**: `_on_sel_press/drag/release` track mouse in cell coordinates `(row, col)`. On release, selected text is auto-copied to clipboard. `get_selection_text()` walks `screen.history.top` + `screen.buffer` to extract chars. Selection is rendered as solid `#0078d4` rectangle with text redrawn in white — do **not** use stipple.
- **Auto-scroll**: `scroll_to_bottom()` only scrolls if `yview()[1] >= 0.95`; leaves user in place if they've scrolled up.

### `SSHConnection`
Thin wrapper around `paramiko.Transport` (low-level, not `SSHClient.connect`). Handles:
- Password auth → falls back to keyboard-interactive if rejected
- Keyboard-interactive MFA: first round auto-fills password, subsequent rounds call `otp_callback` to show `_AuthDialog`
- `chan.get_pty(term="xterm", width=pty_cols, height=pty_rows)` — cols/rows come from the actual canvas pixel size at connect time

### `SSHApp`
Main application controller:
- `_poll_output()` runs every 40 ms via `root.after`. Drains `output_q`, scans raw bytes for `\x1b[?1h` / `\x1b[?1l` to toggle `_app_cursor` (DECCKM), feeds data into `pyte_stream`, then calls `_render_screen()`.
- `_terminal_key()`: Ctrl+V → paste; Ctrl+C with selection → copy (no SIGINT); Ctrl+C without selection → sends `\x03`. Arrow keys switch between `\x1b[ABCD` (normal) and `\x1bOABCD` (application/DECCKM) sequences.
- `_pty_size()`: computes actual cols/rows from canvas pixel dimensions so the server's dialog centering matches what the client displays.

### ZMODEM (`Zmodem` class + `SSHApp._run_zmodem`)
Pure-Python ZMODEM implementation compatible with lrzsz — no external deps.
- **Trigger detection**: `_read_loop` scans raw bytes (before UTF-8 decoding) for `**\x18B00` (ZRQINIT — remote ran `sz`, we download) and `**\x18B01` (ZRINIT — remote ran `rz`, we upload). A ≤6-byte `carry` holdback handles triggers split across `recv()` chunks; an incremental UTF-8 decoder replaced the old per-chunk `.decode()`.
- **Session runs in the reader thread** (`_run_zmodem`), which owns the channel during the transfer. GUI interactions (file dialogs, `_TransferDialog` progress window) are marshalled to the Tk thread via `_ui_call` (after + Event pattern, same as `_otp_prompt_callback`).
- Receive: replies ZRINIT with `CANFDX|CANOVIO|CANFC32`, pops save-as dialog on ZFILE (sz's ~10×10 s retry window covers user think time), streams ZDATA subpackets, handles ZCRCE/G/Q/W frame ends, resyncs with ZRPOS on CRC errors.
- Send: parses rz's ZRINIT flags to pick CRC16 vs CRC32, pops file-open dialog, streams 1 KB ZCRCG subpackets, honours mid-stream ZRPOS rewind, answers ZCRC with whole-file CRC32.
- CRC conventions: headers/subpackets use plain table CRC16-CCITT init 0, **no** zero-byte augmentation (`_crc16_final`; lrzsz's late-feed `updcrc` + its two-zero finalize is equivalent to this) big-endian, or `binascii.crc32` little-endian for BIN32 frames. Verified byte-for-byte against lrzsz 0.12.21 (`0100000023` → `be50`).
- During a transfer `_zmodem_active` blocks `_terminal_key` — keystrokes would corrupt the stream.
- Tests: `test_zmodem.py` (loopback + WSL lrzsz interop; see Tests section).

## Persistent state

- `settings.json` — font size/family, terminal fg/bg colours, app theme (`dark`/`light`/`system`). Managed by `_SettingsDialog`. UI chrome colours are `(light, dark)` tuples so all three themes render correctly; the terminal canvas keeps its own user-chosen colours. `tk` (non-CTk) widgets like the bookmarks Listbox don't follow appearance mode — they pick colours at dialog-open via `ctk.get_appearance_mode()`.
- **Runtime theme switch (freeze fix)**: `main()` sets `CTk._deactivate_windows_window_header_manipulation = True` (and the same on `CTkToplevel`). customtkinter's built-in Windows titlebar recolour withdraws the window, re-enters the loop via `update()`, then restores visibility with a delayed `after` — if that `after` is starved the window stays hidden and the app *looks* frozen. We disable that path entirely and recolour the titlebar ourselves with `_set_titlebar_dark()` (a direct `DwmSetWindowAttribute` call that never hides the window), invoked at startup and from `SSHApp._apply_theme`. Do **not** re-enable the built-in path or call `set_appearance_mode` without following up via `_apply_theme`.
- `bookmarks.json` — saved SSH connections (managed by `_BookmarkDialog`)

Both files live next to `ssh_client.py` and are auto-created on first use.

## Key constants / globals

- `_TERM_PALETTE` — 256-entry list built by `_build_palette()` (16 standard + 6×6×6 cube + 24 grayscale)
- `_COLOR_NAME_IDX` — maps pyte colour name strings to palette indices
- `TERM_COLS / TERM_ROWS` — fallback dimensions only; actual size comes from `_pty_size()`
