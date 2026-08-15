"""
Simple SSH Client — customtkinter + paramiko + pyte
Supports password auth, key auth, and keyboard-interactive OTP/MFA
"""

import binascii
import codecs
import json
import os
import sys
import socket
import threading
import queue
import time
import unicodedata
import re
import subprocess
import shutil
from urllib.parse import unquote, urlsplit
import tkinter as tk
from tkinter import messagebox, filedialog
import customtkinter as ctk
import paramiko
import pyte


# Application chrome.  Terminal colours remain user-configurable and separate.
UI_BG = ("#f4f6f8", "#181a1f")
UI_SURFACE = ("#ffffff", "#22252b")
UI_SURFACE_RAISED = ("#eef1f4", "#2a2e36")
UI_BORDER = ("#d6dbe1", "#353a44")
UI_TEXT = ("#20242a", "#f1f3f5")
UI_TEXT_MUTED = ("#657080", "#a8afba")
UI_PRIMARY = "#4c8dff"
UI_PRIMARY_HOVER = "#3678e5"
UI_SUCCESS = "#3fb950"
UI_DANGER = "#e5534b"
UI_DANGER_HOVER = "#c9433d"
UI_FONT = "Segoe UI"


def _is_wide(ch: str) -> bool:
    if not ch or ch == ' ':
        return False
    try:
        return unicodedata.east_asian_width(ch) in ('W', 'F')
    except (TypeError, ValueError):
        return False


def _render_row(buf_row, columns: int) -> str:
    chars = []
    skip = False
    for c in range(columns):
        if skip:
            skip = False
            continue
        ch = buf_row[c].data
        if _is_wide(ch):
            chars.append(ch)
            skip = True
        else:
            chars.append(ch if ch else ' ')
    return ''.join(chars).rstrip()


TERM_COLS = 180
TERM_ROWS = 50


def _win_scale() -> float:
    """Return the Windows display scale factor (1.0 = 100%, 1.25 = 125%, …)."""
    try:
        import ctypes
        dpi = ctypes.windll.user32.GetDpiForSystem()
        return dpi / 96.0
    except Exception:
        return 1.0


def _set_titlebar_dark(win, dark: bool) -> None:
    """Recolour a window's OS titlebar via DWM, without touching visibility.

    customtkinter's built-in titlebar recolour withdraws the window, re-enters
    the event loop with update(), then restores visibility 5 ms later via an
    `after` callback. If that callback is starved the window stays hidden — an
    apparent freeze. We disable that path (see main) and set the colour here
    directly, which never hides the window, so it cannot freeze.
    """
    if not sys.platform.startswith("win"):
        return
    try:
        import ctypes
        win.update_idletasks()
        hwnd = ctypes.windll.user32.GetParent(win.winfo_id())
        value = ctypes.c_int(1 if dark else 0)
        for attr in (20, 19):  # DWMWA_USE_IMMERSIVE_DARK_MODE (+ pre-20H1 fallback)
            if ctypes.windll.dwmapi.DwmSetWindowAttribute(
                    hwnd, attr, ctypes.byref(value), ctypes.sizeof(value)) == 0:
                break
    except Exception:
        pass


class _TerminalCanvas(tk.Frame):
    """Canvas-based terminal display.

    ASCII chars are rendered with Consolas 11 at a fixed cell_w.
    CJK/wide chars are rendered with a CJK font calibrated so that
      measure('中') == cell_w * 2
    giving pixel-accurate column alignment for box-drawing TUI apps.
    """

    _CJK_FAMILIES = ("NSimSun", "SimSun", "MingLiU", "PMingLiU", "MS Gothic")

    def __init__(self, parent, fg: str = "#ccffcc", bg: str = "#0c0c0c", size: int = 9):
        super().__init__(parent, bg=bg)

        self._fg = fg
        self._bg = bg
        self._calibrate_fonts(size)

        xsb = ctk.CTkScrollbar(self, orientation="horizontal")
        xsb.pack(side=tk.BOTTOM, fill=tk.X)
        ysb = ctk.CTkScrollbar(self, orientation="vertical")
        ysb.pack(side=tk.RIGHT, fill=tk.Y)

        self.canvas = tk.Canvas(
            self, bg=bg, relief=tk.FLAT, cursor="xterm",
            highlightthickness=2,
            highlightbackground="#444",
            highlightcolor="#007acc",
            xscrollcommand=xsb.set, yscrollcommand=ysb.set,
        )
        self.canvas.pack(fill=tk.BOTH, expand=True)
        xsb.configure(command=self.canvas.xview)
        ysb.configure(command=self.canvas.yview)

        self._sel_start:  tuple | None = None
        self._sel_end:    tuple | None = None
        self._sel_active: bool         = False
        self._screen_ref     = None
        self._hist_len_ref   = 0
        self._cursor_col_ref = -1
        self._cursor_row_ref = -1
        self._cursor_visible = True
        self._cursor_blink_job = self.after(500, self._blink_cursor)

        self.canvas.bind("<ButtonPress-1>",   self._on_sel_press)
        self.canvas.bind("<B1-Motion>",       self._on_sel_drag)
        self.canvas.bind("<ButtonRelease-1>", self._on_sel_release)

    # ------------------------------------------------------------------

    def _blink_cursor(self):
        """Toggle only the rendered terminal cursor at a steady interval."""
        try:
            self._cursor_visible = not self._cursor_visible
            self.canvas.itemconfigure(
                "terminal_cursor",
                state=tk.NORMAL if self._cursor_visible else tk.HIDDEN,
            )
            self._cursor_blink_job = self.after(500, self._blink_cursor)
        except tk.TclError:
            # The session tab was destroyed while this callback was pending.
            self._cursor_blink_job = None

    def set_lines(self, lines: list, cursor_col: int = -1, cursor_row: int = -1):
        c   = self.canvas
        cw  = self._cell_w
        ch  = self._cell_h
        f_a = self._f_ascii
        f_k = self._f_cjk
        fg  = self._fg

        c.delete("all")
        for row, line in enumerate(lines):
            y     = row * ch
            x     = 0
            buf   = []
            buf_x = 0
            for glyph in line:
                if _is_wide(glyph):
                    if buf:
                        c.create_text(buf_x, y, text="".join(buf),
                                      font=f_a, fill=fg, anchor=tk.NW)
                        buf.clear()
                    c.create_text(x, y, text=glyph,
                                  font=f_k, fill=fg, anchor=tk.NW)
                    x    += cw * 2
                    buf_x = x
                else:
                    buf.append(glyph if glyph else " ")
                    x += cw
            if buf:
                c.create_text(buf_x, y, text="".join(buf),
                              font=f_a, fill=fg, anchor=tk.NW)

        if cursor_col >= 0 and 0 <= cursor_row < len(lines):
            cx = cursor_col * cw
            cy = cursor_row * ch
            c.create_rectangle(cx, cy, cx + cw, cy + ch,
                                fill="#ccffcc", outline="",
                                tags="terminal_cursor")
            line = lines[cursor_row]
            term_col = 0
            for glyph in line:
                if term_col == cursor_col:
                    if glyph and glyph != " ":
                        font = f_k if _is_wide(glyph) else f_a
                        c.create_text(cx, cy, text=glyph, font=font,
                                      fill=self._bg, anchor=tk.NW,
                                      tags="terminal_cursor")
                    break
                term_col += 2 if _is_wide(glyph) else 1

        total_h = max(len(lines), TERM_ROWS) * ch
        c.configure(scrollregion=(0, 0, TERM_COLS * cw + 40, total_h))

    def set_screen(self, screen, hist_len: int, cursor_col: int, cursor_row: int):
        """Render directly from pyte buffers with full ANSI/256 colour support."""
        c   = self.canvas
        cw  = self._cell_w
        ch  = self._cell_h
        f_a = self._f_ascii
        f_k = self._f_cjk
        dfg = self._fg
        dbg = self._bg
        cols = screen.columns

        def resolve(val, bold=False, is_bg=False):
            if val == "default":
                return dbg if is_bg else dfg
            if isinstance(val, int):
                return _TERM_PALETTE[val] if 0 <= val < 256 else (dbg if is_bg else dfg)
            if isinstance(val, str):
                idx = _COLOR_NAME_IDX.get(val)
                if idx is not None:
                    return _TERM_PALETTE[idx + (8 if bold and not is_bg and idx < 8 else 0)]
            if isinstance(val, (list, tuple)) and len(val) == 3:
                return "#{:02x}{:02x}{:02x}".format(*val)
            return dbg if is_bg else dfg

        def flush(chars, x, y, fg, bg, font):
            text = "".join(chars).rstrip()
            if not text:
                return
            if bg != dbg:
                c.create_rectangle(x, y, x + len(chars) * cw, y + ch,
                                   fill=bg, outline="")
            c.create_text(x, y, text=text, font=font, fill=fg, anchor=tk.NW)

        def draw_row(buf_row, ri):
            y = ri * ch
            x = 0
            rt, rx, rfg, rbg, rfont = [], 0, dfg, dbg, f_a
            skip = False
            for col in range(cols):
                if skip:
                    skip = False
                    continue
                cell = buf_row[col]
                d    = cell.data or " "
                bold = cell.bold
                rev  = cell.reverse
                cfg  = resolve(cell.bg if rev else cell.fg, bold, is_bg=False)
                cbg  = resolve(cell.fg if rev else cell.bg, bold, is_bg=True)
                wide = _is_wide(d)
                cfnt = f_k if wide else f_a
                if wide:
                    flush(rt, rx, y, rfg, rbg, rfont); rt = []
                    if cbg != dbg:
                        c.create_rectangle(x, y, x + cw * 2, y + ch, fill=cbg, outline="")
                    c.create_text(x, y, text=d, font=f_k, fill=cfg, anchor=tk.NW)
                    x += cw * 2; rx = x; rfg = cfg; rbg = cbg; rfont = f_a; skip = True
                else:
                    if rt and (cfg != rfg or cbg != rbg or cfnt != rfont):
                        flush(rt, rx, y, rfg, rbg, rfont); rt = []; rx = x
                        rfg, rbg, rfont = cfg, cbg, cfnt
                    if not rt:
                        rfg, rbg, rfont, rx = cfg, cbg, cfnt, x
                    rt.append(d); x += cw
            flush(rt, rx, y, rfg, rbg, rfont)

        c.delete("all")
        ri = 0
        for hist_row in screen.history.top:
            draw_row(hist_row, ri); ri += 1
        for r in range(screen.lines):
            draw_row(screen.buffer[r], ri); ri += 1

        if cursor_col >= 0 and 0 <= cursor_row < ri:
            self._cursor_visible = True
            cx = cursor_col * cw
            cy = cursor_row * ch
            buf_r = cursor_row - hist_len
            if 0 <= buf_r < screen.lines:
                cell = screen.buffer[buf_r][cursor_col]
                cch  = cell.data or " "
                cfnt = f_k if _is_wide(cch) else f_a
            else:
                cch, cfnt = " ", f_a
            c.create_rectangle(cx, cy, cx + cw, cy + ch, fill=dfg, outline="",
                               tags="terminal_cursor")
            if cch.strip():
                c.create_text(cx, cy, text=cch, font=cfnt, fill=dbg, anchor=tk.NW,
                              tags="terminal_cursor")

        total_h = max(ri, TERM_ROWS) * ch
        c.configure(scrollregion=(0, 0, cols * cw + 40, total_h))

        self._screen_ref     = screen
        self._hist_len_ref   = hist_len
        self._cursor_col_ref = cursor_col
        self._cursor_row_ref = cursor_row

        if self._sel_start and self._sel_end and self._sel_start != self._sel_end:
            sr1, sc1 = self._sel_start
            sr2, sc2 = self._sel_end
            if (sr1, sc1) > (sr2, sc2):
                sr1, sc1, sr2, sc2 = sr2, sc2, sr1, sc1
            SEL_BG = "#0078d4"
            SEL_FG = "#ffffff"
            hist_list = list(screen.history.top)
            for srow in range(sr1, sr2 + 1):
                sc = sc1 if srow == sr1 else 0
                ec = sc2 if srow == sr2 else cols - 1
                y  = srow * ch
                c.create_rectangle(sc * cw, y, (ec + 1) * cw, y + ch,
                                   fill=SEL_BG, outline="")
                if srow < hist_len:
                    buf_row = hist_list[srow] if srow < len(hist_list) else None
                else:
                    br = srow - hist_len
                    buf_row = screen.buffer[br] if br < screen.lines else None
                if buf_row is None:
                    continue
                x    = sc * cw
                skip = False
                for col in range(sc, min(ec + 1, cols)):
                    if skip:
                        skip = False
                        continue
                    cell = buf_row[col]
                    d    = (cell.data or " ") if cell else " "
                    wide = _is_wide(d)
                    if d.strip():
                        c.create_text(x, y, text=d,
                                      font=f_k if wide else f_a,
                                      fill=SEL_FG, anchor=tk.NW)
                    x += cw * 2 if wide else cw
                    if wide:
                        skip = True

    # ----------------------------------------------------------------- selection

    def _pixel_to_cell(self, ex: int, ey: int) -> tuple:
        cx = int(self.canvas.canvasx(ex) // self._cell_w)
        cy = int(self.canvas.canvasy(ey) // self._cell_h)
        return max(0, cy), max(0, cx)

    def _on_sel_press(self, event):
        self.canvas.focus_set()
        pos = self._pixel_to_cell(event.x, event.y)
        self._sel_start  = pos
        self._sel_end    = pos
        self._sel_active = True

    def _on_sel_drag(self, event):
        if not self._sel_active:
            return
        self._sel_end = self._pixel_to_cell(event.x, event.y)
        if self._screen_ref is not None:
            self.set_screen(self._screen_ref, self._hist_len_ref,
                            self._cursor_col_ref, self._cursor_row_ref)

    def _on_sel_release(self, event):
        if not self._sel_active:
            return
        self._sel_end    = self._pixel_to_cell(event.x, event.y)
        self._sel_active = False
        txt = self.get_selection_text()
        if txt:
            try:
                self.canvas.clipboard_clear()
                self.canvas.clipboard_append(txt)
            except Exception:
                pass

    def get_selection_text(self) -> str:
        if self._sel_start is None or self._sel_end is None or self._screen_ref is None:
            return ""
        r1, c1 = self._sel_start
        r2, c2 = self._sel_end
        if (r1, c1) > (r2, c2):
            r1, c1, r2, c2 = r2, c2, r1, c1
        if r1 == r2 and c1 == c2:
            return ""

        screen    = self._screen_ref
        hist_len  = self._hist_len_ref
        hist_list = list(screen.history.top)
        cols      = screen.columns
        lines     = []
        for row in range(r1, r2 + 1):
            sc = c1 if row == r1 else 0
            ec = c2 if row == r2 else cols - 1
            if row < hist_len:
                buf_row = hist_list[row] if row < len(hist_list) else None
            else:
                br = row - hist_len
                buf_row = screen.buffer[br] if br < screen.lines else None
            if buf_row is None:
                lines.append("")
                continue
            chars = []
            skip  = False
            for col in range(sc, min(ec + 1, cols)):
                if skip:
                    skip = False
                    continue
                cell = buf_row[col]
                d = (cell.data or " ") if cell else " "
                if _is_wide(d):
                    chars.append(d)
                    skip = True
                else:
                    chars.append(d)
            lines.append("".join(chars).rstrip())
        return "\n".join(lines)

    # ------------------------------------------------------------------

    def _calibrate_fonts(self, size: int, family: str = "Consolas"):
        import tkinter.font as tkfont
        # Negative Tk font sizes are pixel-based.  Point-based fonts are
        # rescaled whenever Tk/customtkinter refreshes Windows DPI awareness,
        # which can make an already-open terminal suddenly become larger.
        # Convert the configured point-like size to pixels once.  The 96/72
        # factor preserves the familiar Tk size at 100% display scaling.
        scaled_size = max(6, round(size * _win_scale() * 96 / 72))
        self._f_ascii = tkfont.Font(family=family, size=-scaled_size)
        self._cell_w  = self._f_ascii.measure("M")
        self._cell_h  = self._f_ascii.metrics("linespace")
        target = self._cell_w * 2
        avail  = set(tkfont.families())
        self._f_cjk = self._f_ascii
        for family in self._CJK_FAMILIES:
            if family not in avail:
                continue
            prev = None
            for s in range(6, 72):
                f = tkfont.Font(family=family, size=-s)
                w = f.measure("中")
                if w >= target:
                    if prev is not None:
                        pw = prev.measure("中")
                        self._f_cjk = f if abs(w - target) <= abs(pw - target) else prev
                    else:
                        self._f_cjk = f
                    break
                prev = f
            if self._f_cjk is not self._f_ascii:
                break

    def update_appearance(self, size: int, fg: str, bg: str, family: str = "Consolas"):
        self._fg = fg
        self._bg = bg
        self.canvas.configure(bg=bg)
        self._calibrate_fonts(size, family)

    def is_following_output(self) -> bool:
        """Return whether the viewport is showing the live terminal screen."""
        try:
            live_screen_y = self._hist_len_ref * self._cell_h
            viewport_y = self.canvas.canvasy(0)
            return viewport_y >= live_screen_y - (self._cell_h * 2)
        except Exception:
            return True

    def scroll_to_live_screen(self, hist_len: int, screen_lines: int,
                              follow_output: bool = True):
        """Show the live screen without hiding its first rows below blank space."""
        if not follow_output:
            return
        try:
            self.canvas.update_idletasks()
            total_rows = max(hist_len + screen_lines, TERM_ROWS)
            self.canvas.yview_moveto(hist_len / total_rows)
        except Exception:
            pass

    def focus_set(self):
        self.canvas.focus_set()


def _app_dir() -> str:
    # When frozen by PyInstaller, use the exe's directory; otherwise the script's directory
    if getattr(sys, 'frozen', False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.abspath(__file__))

BOOKMARKS_FILE = os.path.join(_app_dir(), "bookmarks.json")
SETTINGS_FILE  = os.path.join(_app_dir(), "settings.json")

_DEFAULT_SETTINGS = {"font_size": 11, "font_family": "Consolas", "fg": "#ccffcc",
                     "bg": "#0c0c0c", "theme": "system", "wsl_distro": ""}
_DISPLAY_SETTING_KEYS = ("font_size", "font_family", "fg", "bg")


def _display_settings(settings: dict) -> dict:
    """Return only the terminal appearance values stored with a bookmark."""
    defaults = _DEFAULT_SETTINGS
    if not isinstance(settings, dict):
        settings = {}
    return {key: settings.get(key, defaults[key]) for key in _DISPLAY_SETTING_KEYS}


def _wsl_distros() -> list[str]:
    """Return installed WSL distribution names (wsl.exe writes UTF-16 when piped)."""
    try:
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        result = subprocess.run(
            ["wsl.exe", "--list", "--quiet"], capture_output=True,
            timeout=10, creationflags=flags,
        )
        raw = result.stdout
        encoding = "utf-16-le" if b"\x00" in raw else "utf-8"
        text = raw.decode(encoding, "replace").lstrip("\ufeff")
        return [line.strip().replace("\x00", "") for line in text.splitlines()
                if line.strip().replace("\x00", "")]
    except (OSError, subprocess.SubprocessError):
        return []


def _load_settings() -> dict:
    s = dict(_DEFAULT_SETTINGS)
    try:
        with open(SETTINGS_FILE, encoding="utf-8") as f:
            s.update(json.load(f))
    except (FileNotFoundError, json.JSONDecodeError):
        pass
    return s


def _save_settings(s: dict) -> None:
    with open(SETTINGS_FILE, "w", encoding="utf-8") as f:
        json.dump(s, f, ensure_ascii=False, indent=2)


# ── ANSI / 256-colour palette ─────────────────────────────────────────────────

def _build_palette() -> list:
    p = [
        "#000000", "#cc0000", "#4e9a06", "#c4a000",
        "#3465a4", "#75507b", "#06989a", "#d3d7cf",
        "#555753", "#ef2929", "#8ae234", "#fce94f",
        "#729fcf", "#ad7fa8", "#34e2e2", "#eeeeec",
    ]
    for r in range(6):
        for g in range(6):
            for b in range(6):
                p.append("#{:02x}{:02x}{:02x}".format(
                    0 if r == 0 else 55 + r * 40,
                    0 if g == 0 else 55 + g * 40,
                    0 if b == 0 else 55 + b * 40))
    for i in range(24):
        v = 8 + i * 10
        p.append(f"#{v:02x}{v:02x}{v:02x}")
    return p

_TERM_PALETTE = _build_palette()

_COLOR_NAME_IDX = {
    "black": 0, "red": 1, "green": 2, "brown": 3,
    "blue": 4, "magenta": 5, "cyan": 6, "white": 7,
}


def _load_bookmarks() -> list:
    try:
        with open(BOOKMARKS_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return []


def _save_bookmarks(bookmarks: list) -> None:
    with open(BOOKMARKS_FILE, "w", encoding="utf-8") as f:
        json.dump(bookmarks, f, ensure_ascii=False, indent=2)

# ── ZMODEM (sz / rz) ──────────────────────────────────────────────────────────
#
# Minimal ZMODEM implementation compatible with lrzsz.
#   remote `sz file` → emits ZRQINIT  (**\x18B00…) → we receive/download
#   remote `rz`      → emits ZRINIT   (**\x18B01…) → we send/upload

_ZDLE = 0x18
_ZPAD = 0x2A  # '*'
_ZBIN, _ZHEX, _ZBIN32 = 0x41, 0x42, 0x43  # 'A', 'B', 'C'

(ZRQINIT, ZRINIT, ZSINIT, ZACK, ZFILE, ZSKIP, ZNAK, ZABORT, ZFIN, ZRPOS,
 ZDATA, ZEOF, ZFERR, ZCRC, ZCHALLENGE, ZCOMPL, ZCAN, ZFREECNT,
 ZCOMMAND) = range(19)

ZCRCE, ZCRCG, ZCRCQ, ZCRCW = 0x68, 0x69, 0x6A, 0x6B
_ZRUB0, _ZRUB1 = 0x6C, 0x6D

_CANFDX, _CANOVIO, _CANFC32 = 0x01, 0x02, 0x20

_Z_TRIG_RECV = b'**\x18B00'  # ZRQINIT hex header prefix
_Z_TRIG_SEND = b'**\x18B01'  # ZRINIT  hex header prefix


def _find_zmodem_trigger(buf: bytes):
    """Return (index, 'recv'|'send') of the earliest trigger, or (None, None)."""
    i_rx = buf.find(_Z_TRIG_RECV)
    i_tx = buf.find(_Z_TRIG_SEND)
    if i_rx == -1 and i_tx == -1:
        return None, None
    if i_tx == -1 or (i_rx != -1 and i_rx < i_tx):
        return i_rx, 'recv'
    return i_tx, 'send'


def _zmodem_holdback(buf: bytes) -> int:
    """Length of a buffer tail that could be the start of a split trigger."""
    for n in range(min(6, len(buf)), 0, -1):
        tail = buf[-n:]
        if _Z_TRIG_RECV.startswith(tail) or _Z_TRIG_SEND.startswith(tail):
            return n
    return 0


def _make_crc16_table():
    tab = []
    for i in range(256):
        crc = i << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) & 0xFFFF if crc & 0x8000 else (crc << 1) & 0xFFFF
        tab.append(crc)
    return tab

_CRC16_TAB = _make_crc16_table()


def _crc16(data: bytes, crc: int = 0) -> int:
    for b in data:
        crc = ((crc << 8) & 0xFFFF) ^ _CRC16_TAB[((crc >> 8) ^ b) & 0xFF]
    return crc


def _crc16_final(data: bytes) -> int:
    # lrzsz feeds bytes into the CRC register "late" and then augments with two
    # zero bytes; that combination equals the plain table CRC16-CCITT (init 0)
    # over the message with NO augmentation.
    return _crc16(data)


class ZmodemError(Exception):
    pass


class ZmodemCancel(ZmodemError):
    pass


class Zmodem:
    """One ZMODEM session over a paramiko channel (runs in the reader thread)."""

    _RXFLAGS = bytes([0, 0, 0, _CANFDX | _CANOVIO | _CANFC32])
    _ESCAPED = frozenset({0x10, 0x90, 0x11, 0x91, 0x13, 0x93, _ZDLE})

    def __init__(self, chan, cancel_event=None, on_file=None, on_progress=None):
        self.chan = chan
        self.buf = bytearray()
        self.cancel = cancel_event or threading.Event()
        self.on_file = on_file          # (name, size) -> local path, or None to skip
        self.on_progress = on_progress  # (bytes_transferred) -> None
        self._rx_bin32 = False          # last received header was ZBIN32

    def feed(self, data: bytes):
        self.buf += data

    # ── low-level I/O ─────────────────────────────────────────────────

    def _fill(self, deadline: float):
        self.chan.settimeout(0.3)
        while True:
            if self.cancel.is_set():
                raise ZmodemCancel("cancelled by user")
            try:
                data = self.chan.recv(8192)
                if not data:
                    raise ZmodemError("channel closed")
                self.buf += data
                return
            except socket.timeout:
                if time.time() > deadline:
                    raise TimeoutError("zmodem timeout")

    def _getc(self, timeout: float = 10.0) -> int:
        deadline = time.time() + timeout
        while not self.buf:
            self._fill(deadline)
        b = self.buf[0]
        del self.buf[:1]
        return b

    def _put(self, data: bytes):
        self.chan.sendall(data)

    def _rx_zbyte(self, timeout: float = 10.0):
        """Read one ZDLE-decoded byte. Returns (value, frameend|None)."""
        c = self._getc(timeout)
        if c != _ZDLE:
            return c, None
        cans = 1
        while True:
            c = self._getc(timeout)
            if c == _ZDLE:
                cans += 1
                if cans >= 5:
                    raise ZmodemCancel("remote cancelled transfer")
                continue
            break
        if c in (ZCRCE, ZCRCG, ZCRCQ, ZCRCW):
            return c, c
        if c == _ZRUB0:
            return 0x7F, None
        if c == _ZRUB1:
            return 0xFF, None
        if c & 0x60 == 0x40:
            return c ^ 0x40, None
        raise ZmodemError(f"bad ZDLE escape 0x{c:02x}")

    # ── frame receive ─────────────────────────────────────────────────

    def _rx_header(self, timeout: float = 10.0):
        """Hunt for and parse one header. Returns (ftype, hdr 4 bytes)."""
        deadline = time.time() + timeout
        cans = 0
        while True:
            if time.time() > deadline:
                raise TimeoutError("zmodem header timeout")
            remaining = max(0.1, deadline - time.time())
            c = self._getc(remaining)
            if c == _ZDLE:
                cans += 1
                if cans >= 5:
                    raise ZmodemCancel("remote cancelled transfer")
                continue
            cans = 0
            if c != _ZPAD:
                continue
            while c == _ZPAD:
                c = self._getc(remaining)
            if c != _ZDLE:
                continue
            c = self._getc(remaining)
            if c == _ZHEX:
                return self._rx_hex_header(remaining)
            if c in (_ZBIN, _ZBIN32):
                return self._rx_bin_header(remaining, c == _ZBIN32)
            # not a header start — keep hunting

    def _rx_hex_header(self, timeout: float):
        hx = bytes(self._getc(timeout) for _ in range(14))
        try:
            raw = binascii.unhexlify(hx)
        except (binascii.Error, ValueError):
            raise ZmodemError("bad hex header")
        if _crc16_final(raw[:5]) != int.from_bytes(raw[5:7], 'big'):
            raise ZmodemError("hex header CRC mismatch")
        self._rx_bin32 = False
        while self.buf and self.buf[0] in (0x0D, 0x0A, 0x11, 0x8A, 0x8D, 0x91):
            del self.buf[:1]
        return raw[0], raw[1:5]

    def _rx_bin_header(self, timeout: float, crc32: bool):
        vals = bytearray()
        for _ in range(5):
            v, fe = self._rx_zbyte(timeout)
            if fe is not None:
                raise ZmodemError("unexpected frame end in header")
            vals.append(v)
        if crc32:
            rx = 0
            for k in range(4):
                v, _ = self._rx_zbyte(timeout)
                rx |= v << (8 * k)
            if binascii.crc32(bytes(vals)) != rx:
                raise ZmodemError("bin32 header CRC mismatch")
        else:
            hi, _ = self._rx_zbyte(timeout)
            lo, _ = self._rx_zbyte(timeout)
            if _crc16_final(bytes(vals)) != (hi << 8) | lo:
                raise ZmodemError("bin16 header CRC mismatch")
        self._rx_bin32 = crc32
        return vals[0], bytes(vals[1:5])

    def _rx_subpacket(self, timeout: float = 10.0):
        """Read one data subpacket. Returns (data, frameend)."""
        out = bytearray()
        fe = None
        while fe is None:
            i = self.buf.find(_ZDLE)
            if i == -1:
                out += self.buf
                self.buf.clear()
                self._fill(time.time() + timeout)
                continue
            out += self.buf[:i]
            del self.buf[:i]
            v, fe = self._rx_zbyte(timeout)
            if fe is None:
                out.append(v)
        payload = bytes(out) + bytes([fe])
        if self._rx_bin32:
            rx = 0
            for k in range(4):
                v, _ = self._rx_zbyte(timeout)
                rx |= v << (8 * k)
            if binascii.crc32(payload) != rx:
                raise ZmodemError("data CRC32 mismatch")
        else:
            hi, _ = self._rx_zbyte(timeout)
            lo, _ = self._rx_zbyte(timeout)
            if _crc16_final(payload) != (hi << 8) | lo:
                raise ZmodemError("data CRC16 mismatch")
        return bytes(out), fe

    # ── frame send ────────────────────────────────────────────────────

    def _zdle_escape(self, data: bytes) -> bytes:
        out = bytearray()
        prev = 0
        for b in data:
            if b in self._ESCAPED or ((b & 0x7F) == 0x0D and (prev & 0x7F) == 0x40):
                out.append(_ZDLE)
                out.append(b ^ 0x40)
            else:
                out.append(b)
            prev = b
        return bytes(out)

    def _send_hex_header(self, ftype: int, hdr: bytes = b'\x00\x00\x00\x00'):
        raw = bytes([ftype]) + hdr
        crc = _crc16_final(raw)
        pkt = b'**\x18B' + binascii.hexlify(raw + crc.to_bytes(2, 'big')) + b'\r\n'
        if ftype not in (ZFIN, ZACK):
            pkt += b'\x11'  # XON
        self._put(pkt)

    def _send_bin_header(self, ftype: int, hdr: bytes, crc32: bool):
        raw = bytes([ftype]) + hdr
        if crc32:
            pkt = b'*\x18C' + self._zdle_escape(raw + binascii.crc32(raw).to_bytes(4, 'little'))
        else:
            pkt = b'*\x18A' + self._zdle_escape(raw + _crc16_final(raw).to_bytes(2, 'big'))
        self._put(pkt)

    def _send_subpacket(self, data: bytes, frameend: int, crc32: bool):
        tail = bytes([frameend])
        if crc32:
            crc = binascii.crc32(data + tail).to_bytes(4, 'little')
        else:
            crc = _crc16_final(data + tail).to_bytes(2, 'big')
        pkt = self._zdle_escape(data) + b'\x18' + tail + self._zdle_escape(crc)
        if frameend == ZCRCW:
            pkt += b'\x11'
        self._put(pkt)

    def abort(self):
        try:
            self._put(b'\x18' * 8 + b'\x08' * 10)
        except Exception:
            pass

    # ── receive session (remote sz) ───────────────────────────────────

    def receive(self):
        """Receive files offered by remote `sz`. Returns [(name, path, size), …]."""
        received = []
        fobj = None
        fname = fpath = None
        rxbytes = 0
        retries = 0
        self._send_hex_header(ZRINIT, self._RXFLAGS)
        try:
            while True:
                try:
                    ftype, hdr = self._rx_header(timeout=10)
                except (TimeoutError, ZmodemError) as exc:
                    if isinstance(exc, ZmodemCancel):
                        raise
                    retries += 1
                    if retries > 10:
                        raise ZmodemError("too many errors, giving up")
                    if fobj:
                        self._send_hex_header(ZRPOS, rxbytes.to_bytes(4, 'little'))
                    else:
                        self._send_hex_header(ZRINIT, self._RXFLAGS)
                    continue
                retries = 0
                pos = int.from_bytes(hdr, 'little')

                if ftype == ZRQINIT:
                    self._send_hex_header(ZRINIT, self._RXFLAGS)

                elif ftype == ZSINIT:
                    try:
                        self._rx_subpacket()
                        self._send_hex_header(ZACK)
                    except ZmodemError:
                        self._send_hex_header(ZNAK)

                elif ftype == ZFILE:
                    try:
                        info, _fe = self._rx_subpacket()
                    except ZmodemError:
                        self._send_hex_header(ZNAK)
                        continue
                    if fobj is None:
                        name_b, _, meta = info.partition(b'\x00')
                        fname = name_b.decode('utf-8', 'replace')
                        parts = meta.split()
                        fsize = int(parts[0]) if parts else 0
                        fpath = self.on_file(fname, fsize) if self.on_file else fname
                        if not fpath:
                            self._send_hex_header(ZSKIP)
                            fname = fpath = None
                            continue
                        fobj = open(fpath, 'wb')
                        rxbytes = 0
                    self._send_hex_header(ZRPOS, rxbytes.to_bytes(4, 'little'))

                elif ftype == ZDATA:
                    if fobj is None or pos != rxbytes:
                        self._send_hex_header(ZRPOS, rxbytes.to_bytes(4, 'little'))
                        continue
                    while True:
                        try:
                            data, fe = self._rx_subpacket()
                        except ZmodemCancel:
                            raise
                        except ZmodemError:
                            self._send_hex_header(ZRPOS, rxbytes.to_bytes(4, 'little'))
                            break
                        fobj.write(data)
                        rxbytes += len(data)
                        if self.on_progress:
                            self.on_progress(rxbytes)
                        if fe == ZCRCW:
                            self._send_hex_header(ZACK, rxbytes.to_bytes(4, 'little'))
                            break
                        if fe == ZCRCQ:
                            self._send_hex_header(ZACK, rxbytes.to_bytes(4, 'little'))
                        elif fe == ZCRCE:
                            break
                        # ZCRCG: keep streaming

                elif ftype == ZEOF:
                    if fobj is not None and pos == rxbytes:
                        fobj.close()
                        fobj = None
                        received.append((fname, fpath, rxbytes))
                    self._send_hex_header(ZRINIT, self._RXFLAGS)

                elif ftype == ZFIN:
                    self._send_hex_header(ZFIN)
                    try:
                        self._getc(1.0)
                        self._getc(1.0)  # trailing "OO"
                    except (TimeoutError, ZmodemError):
                        pass
                    return received

                elif ftype in (ZABORT, ZFERR):
                    self._send_hex_header(ZFIN)
                    raise ZmodemCancel("remote aborted transfer")
                # ZNAK and anything else: ignore; peer retransmits
        finally:
            if fobj is not None:
                fobj.close()

    # ── send session (remote rz) ──────────────────────────────────────

    def send(self, path: str):
        """Send one local file to remote `rz`. Returns (name, size)."""
        size = os.path.getsize(path)
        name = os.path.basename(path)

        ftype, hdr = self._rx_header(timeout=10)
        for _ in range(10):
            if ftype == ZRINIT:
                break
            ftype, hdr = self._rx_header(timeout=10)
        if ftype != ZRINIT:
            raise ZmodemError("receiver never sent ZRINIT")
        use32 = bool(hdr[3] & _CANFC32)

        finfo = (name.encode('utf-8') + b'\x00' +
                 b'%d %o' % (size, int(os.path.getmtime(path))))

        def send_zfile():
            self._send_bin_header(ZFILE, bytes([0, 0, 0, 1]), use32)  # ZF0 = ZCVBIN
            self._send_subpacket(finfo, ZCRCW, use32)

        with open(path, 'rb') as f:
            send_zfile()
            pos = None
            errs = 0
            while pos is None:
                errs += 1
                if errs > 12:
                    raise ZmodemError("no response to ZFILE")
                try:
                    ftype, hdr = self._rx_header(timeout=10)
                except (TimeoutError, ZmodemError) as exc:
                    if isinstance(exc, ZmodemCancel):
                        raise
                    send_zfile()
                    continue
                if ftype == ZRPOS:
                    pos = int.from_bytes(hdr, 'little')
                elif ftype == ZSKIP:
                    raise ZmodemError("remote skipped the file")
                elif ftype in (ZRINIT, ZNAK):
                    send_zfile()
                elif ftype == ZCRC:
                    crc = 0
                    with open(path, 'rb') as g:
                        while True:
                            chunk = g.read(65536)
                            if not chunk:
                                break
                            crc = binascii.crc32(chunk, crc)
                    self._send_hex_header(ZCRC, crc.to_bytes(4, 'little'))
                elif ftype in (ZABORT, ZFIN, ZFERR):
                    raise ZmodemCancel("remote aborted transfer")

            while True:
                f.seek(pos)
                txbytes = pos
                self._send_bin_header(ZDATA, txbytes.to_bytes(4, 'little'), use32)
                interrupted = False
                while True:
                    if self.cancel.is_set():
                        raise ZmodemCancel("cancelled by user")
                    chunk = f.read(1024)
                    last = len(chunk) < 1024
                    self._send_subpacket(chunk, ZCRCE if last else ZCRCG, use32)
                    txbytes += len(chunk)
                    if self.on_progress:
                        self.on_progress(txbytes)
                    if last:
                        break
                    # receiver only talks mid-stream to report an error (ZRPOS)
                    if self.buf or self.chan.recv_ready():
                        try:
                            ftype, hdr = self._rx_header(timeout=2)
                        except (TimeoutError, ZmodemError) as exc:
                            if isinstance(exc, ZmodemCancel):
                                raise
                            continue
                        if ftype == ZRPOS:
                            pos = int.from_bytes(hdr, 'little')
                            interrupted = True
                            break
                if interrupted:
                    continue
                self._send_bin_header(ZEOF, txbytes.to_bytes(4, 'little'), use32)
                got = None
                for _ in range(10):
                    try:
                        ftype, hdr = self._rx_header(timeout=10)
                    except (TimeoutError, ZmodemError) as exc:
                        if isinstance(exc, ZmodemCancel):
                            raise
                        self._send_bin_header(ZEOF, txbytes.to_bytes(4, 'little'), use32)
                        continue
                    if ftype == ZRINIT:
                        got = 'done'
                        break
                    if ftype == ZRPOS:
                        pos = int.from_bytes(hdr, 'little')
                        got = 'rewind'
                        break
                if got == 'rewind':
                    continue
                if got != 'done':
                    raise ZmodemError("no ZRINIT after ZEOF")
                break

        self._send_hex_header(ZFIN)
        for _ in range(5):
            try:
                ftype, _h = self._rx_header(timeout=5)
            except (TimeoutError, ZmodemError):
                break
            if ftype == ZFIN:
                self._put(b'OO')
                break
        return name, size


_OTP_KEYWORDS  = ('otp', 'token', 'code', 'verification', 'authenticator',
                   '2fa', 'totp', 'passcode', 'one-time')
_PASS_KEYWORDS = ('password', 'passwd', 'passphrase')


class _AuthDialog(ctk.CTkToplevel):
    """Modal dialog for SSH keyboard-interactive prompts."""

    def __init__(self, parent, title: str, instructions: str,
                 prompt_text: str, is_secret: bool):
        super().__init__(parent)
        self.result = None
        self.title("Authentication Required")
        self.resizable(True, False)
        self.transient(parent)
        self.grab_set()

        if title.strip():
            ctk.CTkLabel(
                self, text=title.strip(), text_color=("#0b5394", "#9cdcfe"),
                font=ctk.CTkFont("Segoe UI", 12, weight="bold"),
            ).pack(padx=16, pady=(12, 4))

        if instructions.strip():
            textbox = ctk.CTkTextbox(
                self, width=500, height=160,
                font=ctk.CTkFont("Consolas", 12), wrap="none",
            )
            textbox.pack(padx=16, pady=(8, 4), fill=tk.BOTH)
            textbox.insert("end", instructions)
            textbox.configure(state="disabled")

        ctk.CTkLabel(
            self, text=prompt_text, text_color=("#3a3a3a", "#d4d4d4"),
            font=ctk.CTkFont("Segoe UI", 11),
        ).pack(padx=16, pady=(8, 2))

        self.v_input = tk.StringVar()
        self._entry = ctk.CTkEntry(
            self, textvariable=self.v_input,
            show="*" if is_secret else "",
            width=320, font=ctk.CTkFont("Consolas", 13),
        )
        self._entry.pack(padx=16, pady=(0, 8))

        btn_frame = ctk.CTkFrame(self, fg_color="transparent")
        btn_frame.pack(pady=(4, 14))
        ctk.CTkButton(
            btn_frame, text="OK", width=90, command=self._ok,
            fg_color="#0e7c45", hover_color="#0a5e33",
            font=ctk.CTkFont("Segoe UI", 11, weight="bold"),
        ).pack(side=tk.LEFT, padx=6)
        ctk.CTkButton(
            btn_frame, text="Cancel", width=90, command=self._cancel,
            fg_color=("#9a9a9a", "#555555"), hover_color=("#8a8a8a", "#444444"),
        ).pack(side=tk.LEFT, padx=6)

        self.bind("<Return>", lambda e: self._ok())
        self.bind("<Escape>", lambda e: self._cancel())

        self.update_idletasks()
        px, py = parent.winfo_x(), parent.winfo_y()
        pw, ph = parent.winfo_width(), parent.winfo_height()
        w, h = self.winfo_width(), self.winfo_height()
        self.geometry(f"+{px + (pw - w) // 2}+{py + (ph - h) // 2}")

        self._entry.focus_set()
        self.wait_window()

    def _ok(self):
        self.result = self.v_input.get()
        self.destroy()

    def _cancel(self):
        self.result = None
        self.destroy()


class _BookmarkDialog(ctk.CTkToplevel):
    """Create, edit and launch saved SSH or local WSL sessions."""

    def __init__(self, parent, on_load):
        super().__init__(parent)
        self.title("Session Bookmarks")
        self.resizable(True, True)
        self.minsize(600, 620)
        self.transient(parent)
        self.grab_set()
        self._on_load     = on_load
        self._bookmarks   = _load_bookmarks()

        self.v_name = tk.StringVar()
        self.v_type = tk.StringVar(value="SSH")
        self.v_host = tk.StringVar()
        self.v_port = tk.StringVar(value="22")
        self.v_user = tk.StringVar()
        self.v_pass = tk.StringVar()
        self.v_otp = tk.StringVar()
        self.v_key = tk.StringVar()
        self.v_distro = tk.StringVar()
        self._display = _display_settings(_load_settings())

        ctk.CTkLabel(
            self, text="Saved sessions", text_color=UI_TEXT,
            font=ctk.CTkFont(UI_FONT, 16, weight="bold"),
        ).pack(padx=20, pady=(18, 8), anchor=tk.W)

        # tk.Listbox doesn't follow the CTk appearance mode — pick per open
        if ctk.get_appearance_mode() == "Dark":
            lb_bg, lb_fg = "#0c0c0c", "#ccffcc"
        else:
            lb_bg, lb_fg = "#ffffff", "#1a1a1a"
        list_frame = ctk.CTkFrame(self, fg_color=lb_bg, corner_radius=6)
        list_frame.pack(padx=20, fill=tk.BOTH, expand=True)

        sb = tk.Scrollbar(list_frame)
        sb.pack(side=tk.RIGHT, fill=tk.Y)

        self.listbox = tk.Listbox(
            list_frame, yscrollcommand=sb.set,
            bg=lb_bg, fg=lb_fg, selectbackground="#007acc",
            font=(UI_FONT, 12), width=58, height=8,
            relief=tk.FLAT, activestyle="none", highlightthickness=0,
        )
        self.listbox.pack(side=tk.LEFT, fill=tk.BOTH)
        sb.config(command=self.listbox.yview)
        self.listbox.bind("<Double-Button-1>", lambda _e: self._load())
        self.listbox.bind("<<ListboxSelect>>", lambda _e: self._edit_selected())

        self._refresh_list()

        act = ctk.CTkFrame(self, fg_color="transparent")
        act.pack(padx=20, pady=(10, 0), fill=tk.X)
        ctk.CTkButton(
            act, text="Connect selected", width=140, height=36, command=self._load,
            fg_color=UI_PRIMARY, hover_color=UI_PRIMARY_HOVER,
            font=ctk.CTkFont(UI_FONT, 12, weight="bold"),
        ).pack(side=tk.LEFT, padx=(0, 6))
        ctk.CTkButton(
            act, text="Delete", width=90, height=36, command=self._delete,
            fg_color=UI_SURFACE_RAISED, hover_color=UI_BORDER, text_color=UI_TEXT,
        ).pack(side=tk.LEFT)

        ctk.CTkFrame(self, height=1, fg_color=UI_BORDER).pack(fill=tk.X, padx=20, pady=14)

        editor = ctk.CTkFrame(self)
        editor.pack(padx=20, pady=(0, 20), fill=tk.X)
        head = ctk.CTkFrame(editor, fg_color="transparent")
        head.pack(fill=tk.X, padx=10, pady=(10, 4))
        ctk.CTkLabel(head, text="Name", width=55, anchor=tk.W).pack(side=tk.LEFT)
        ctk.CTkEntry(head, textvariable=self.v_name, width=210).pack(side=tk.LEFT, padx=(0, 8))
        ctk.CTkLabel(head, text="Type").pack(side=tk.LEFT, padx=(0, 4))
        ctk.CTkComboBox(
            head, values=["SSH", "WSL", "Windows Prompt", "PowerShell"],
            variable=self.v_type, width=145,
            state="readonly", command=lambda _v: self._build_editor(),
        ).pack(side=tk.LEFT)

        self.editor_fields = ctk.CTkFrame(editor, fg_color="transparent")
        self.editor_fields.pack(fill=tk.X, padx=10, pady=4)
        self._build_editor()

        display_row = ctk.CTkFrame(editor, fg_color="transparent")
        display_row.pack(fill=tk.X, padx=10, pady=(4, 2))
        ctk.CTkLabel(display_row, text="Display", width=80, anchor=tk.W).pack(side=tk.LEFT)
        self._display_summary = ctk.CTkLabel(
            display_row, text="", text_color=UI_TEXT_MUTED, anchor=tk.W,
        )
        self._display_summary.pack(side=tk.LEFT, fill=tk.X, expand=True)
        ctk.CTkButton(
            display_row, text="Customize...", width=105,
            command=self._edit_display_settings,
            fg_color=UI_SURFACE_RAISED, hover_color=UI_BORDER, text_color=UI_TEXT,
        ).pack(side=tk.RIGHT)
        self._update_display_summary()

        save_row = ctk.CTkFrame(editor, fg_color="transparent")
        save_row.pack(padx=10, pady=(4, 10), fill=tk.X)
        ctk.CTkButton(
            save_row, text="Connect", width=110, height=36, command=self._create_session,
            fg_color=UI_PRIMARY, hover_color=UI_PRIMARY_HOVER,
            font=ctk.CTkFont(UI_FONT, 12, weight="bold"),
        ).pack(side=tk.LEFT, padx=(0, 6))
        ctk.CTkButton(
            save_row, text="Save bookmark", width=130, height=36, command=self._save,
            fg_color=UI_SURFACE_RAISED, hover_color=UI_BORDER, text_color=UI_TEXT,
            font=ctk.CTkFont(UI_FONT, 12, weight="bold"),
        ).pack(side=tk.LEFT)
        ctk.CTkButton(
            save_row, text="Clear", width=75, command=self._clear_editor,
            fg_color=("#999999", "#555555"),
        ).pack(side=tk.LEFT, padx=6)

        self.update_idletasks()
        px, py = parent.winfo_x(), parent.winfo_y()
        pw, ph = parent.winfo_width(), parent.winfo_height()
        w, h = self.winfo_width(), self.winfo_height()
        self.geometry(f"+{px + (pw - w) // 2}+{py + (ph - h) // 2}")
        self.wait_window()

    def _refresh_list(self):
        self.listbox.delete(0, tk.END)
        for bm in self._bookmarks:
            kind = bm.get("type", "ssh").lower()
            kind_label = {"ssh": "SSH", "wsl": "WSL", "cmd": "CMD",
                          "powershell": "PS"}.get(kind, kind.upper())
            if kind == "wsl":
                detail = bm.get("distro", "Default")
            elif kind == "ssh":
                detail = f"{bm.get('user', '')}@{bm.get('host', '')}:{bm.get('port', '22')}"
            else:
                detail = "Local Windows"
            label = f"[{kind_label:<3}]  {bm['name']:<18}  {detail}"
            self.listbox.insert(tk.END, label)

    def _build_editor(self):
        for child in self.editor_fields.winfo_children():
            child.destroy()

        def field(row, label, variable, show="", width=260):
            ctk.CTkLabel(self.editor_fields, text=label, width=80, anchor=tk.W).grid(
                row=row, column=0, sticky="w", pady=3)
            entry = ctk.CTkEntry(self.editor_fields, textvariable=variable,
                                 width=width, show=show)
            entry.grid(row=row, column=1, sticky="w", pady=3)
            return entry

        if self.v_type.get() == "WSL":
            distros = _wsl_distros()
            if not self.v_distro.get() and distros:
                self.v_distro.set(distros[0])
            ctk.CTkLabel(self.editor_fields, text="Distribution", width=80,
                         anchor=tk.W).grid(row=0, column=0, sticky="w", pady=3)
            ctk.CTkComboBox(
                self.editor_fields, values=distros or ["No WSL distro"],
                variable=self.v_distro, state="readonly", width=260,
            ).grid(row=0, column=1, sticky="w", pady=3)
        elif self.v_type.get() == "SSH":
            field(0, "Host", self.v_host)
            field(1, "Port", self.v_port)
            field(2, "User", self.v_user)
            field(3, "Password", self.v_pass, "*")
            field(4, "OTP", self.v_otp, "*")
            field(5, "Key", self.v_key, width=220)
            ctk.CTkButton(
                self.editor_fields, text="Browse", width=70,
                command=lambda: self.v_key.set(filedialog.askopenfilename(parent=self) or self.v_key.get()),
            ).grid(row=5, column=2, padx=(6, 0), pady=3)
        else:
            ctk.CTkLabel(
                self.editor_fields,
                text=f"{self.v_type.get()} will open as a local terminal session.",
                text_color=("#555555", "#bbbbbb"),
            ).grid(row=0, column=0, columnspan=3, sticky="w", pady=8)

    def _selected_index(self):
        sel = self.listbox.curselection()
        return sel[0] if sel else None

    def _load(self):
        idx = self._selected_index()
        if idx is None:
            messagebox.showwarning("Bookmarks", "Please select a bookmark first.", parent=self)
            return
        self._on_load(self._bookmarks[idx])
        self.destroy()

    def _edit_selected(self):
        idx = self._selected_index()
        if idx is None:
            return
        bm = self._bookmarks[idx]
        self.v_name.set(bm.get("name", ""))
        type_name = {"ssh": "SSH", "wsl": "WSL", "cmd": "Windows Prompt",
                     "powershell": "PowerShell"}.get(bm.get("type", "ssh").lower(), "SSH")
        self.v_type.set(type_name)
        self.v_host.set(bm.get("host", ""))
        self.v_port.set(str(bm.get("port", "22")))
        self.v_user.set(bm.get("user", ""))
        self.v_pass.set(bm.get("password", ""))
        self.v_otp.set(bm.get("otp", ""))
        self.v_key.set(bm.get("key", ""))
        self.v_distro.set(bm.get("distro", ""))
        self._display = _display_settings(bm.get("display", _load_settings()))
        self._update_display_summary()
        self._build_editor()

    def _delete(self):
        idx = self._selected_index()
        if idx is None:
            messagebox.showwarning("Bookmarks", "Please select a bookmark first.", parent=self)
            return
        name = self._bookmarks[idx]["name"]
        if messagebox.askyesno("Delete", f'Delete bookmark "{name}"?', parent=self):
            self._bookmarks.pop(idx)
            _save_bookmarks(self._bookmarks)
            self._refresh_list()

    def _save(self):
        name = self.v_name.get().strip()
        if not name:
            messagebox.showwarning("Bookmarks", "Please enter a name.", parent=self)
            return
        current = self._session_from_editor()
        if current is None:
            return
        for bm in self._bookmarks:
            if bm["name"] == name:
                bm.clear()
                bm.update({"name": name, **current})
                break
        else:
            self._bookmarks.append({"name": name, **current})
        _save_bookmarks(self._bookmarks)
        self._refresh_list()
        self._clear_editor()

    def _session_from_editor(self):
        kind = self.v_type.get()
        if kind == "WSL":
            distro = self.v_distro.get().strip()
            if not distro or distro == "No WSL distro":
                messagebox.showwarning("Bookmarks", "Select a WSL distribution.", parent=self)
                return None
            session = {"type": "wsl", "distro": distro}
        elif kind == "SSH":
            if not self.v_host.get().strip() or not self.v_user.get().strip():
                messagebox.showwarning("Bookmarks", "Host and user are required.", parent=self)
                return None
            session = {
                "type": "ssh", "host": self.v_host.get().strip(),
                "port": self.v_port.get().strip() or "22",
                "user": self.v_user.get().strip(), "password": self.v_pass.get(),
                "otp": self.v_otp.get().strip(), "key": self.v_key.get().strip(),
            }
        elif kind == "Windows Prompt":
            session = {"type": "cmd"}
        else:
            session = {"type": "powershell"}
        session["display"] = dict(self._display)
        return session

    def _edit_display_settings(self):
        def on_apply(settings: dict):
            self._display = _display_settings(settings)
            self._update_display_summary()

        _SettingsDialog(self, self._display, on_apply=on_apply, include_theme=False)
        if self.winfo_exists():
            self.grab_set()

    def _update_display_summary(self):
        if not hasattr(self, "_display_summary"):
            return
        self._display_summary.configure(
            text=(f"{self._display['font_family']} {self._display['font_size']}  "
                  f"{self._display['fg']} / {self._display['bg']}")
        )

    def _create_session(self):
        session = self._session_from_editor()
        if session is None:
            return
        name = self.v_name.get().strip()
        if name:
            session["name"] = name
        self._on_load(session)
        self.destroy()

    def _clear_editor(self):
        self.v_name.set("")
        self.v_host.set("")
        self.v_port.set("22")
        self.v_user.set("")
        self.v_pass.set("")
        self.v_otp.set("")
        self.v_key.set("")
        self._display = _display_settings(_load_settings())
        self._update_display_summary()


class _SettingsDialog(ctk.CTkToplevel):
    """Display settings: font size, text colour, background colour."""

    _PRESETS = [
        ("Green",     "#ccffcc", "#0c0c0c"),
        ("Amber",     "#ffb000", "#0c0c0c"),
        ("White",     "#e0e0e0", "#1e1e1e"),
        ("Solarized", "#839496", "#002b36"),
        ("Matrix",    "#00ff41", "#000000"),
        ("Blue",      "#79c0ff", "#0d1117"),
    ]

    def __init__(self, parent, settings: dict, on_apply, include_theme=True):
        super().__init__(parent)
        self.title("Display Settings")
        self.resizable(True, True)
        self.minsize(560, 440)
        self.transient(parent)
        self.grab_set()

        self._on_apply = on_apply
        self._v_size = tk.IntVar(value=settings.get("font_size", 9))
        self._v_fg   = tk.StringVar(value=settings.get("fg",   "#ccffcc"))
        self._v_bg   = tk.StringVar(value=settings.get("bg",   "#0c0c0c"))
        self._v_font = tk.StringVar(value=settings.get("font_family", "Consolas"))
        self._v_theme = tk.StringVar(
            value=settings.get("theme", "system").capitalize())
        self._swatch: list = []

        ctk.CTkLabel(
            self, text="Appearance", text_color=UI_TEXT,
            font=ctk.CTkFont(UI_FONT, 16, weight="bold"),
        ).pack(padx=20, pady=(18, 2), anchor=tk.W)
        ctk.CTkLabel(
            self, text=("Tune the app chrome and terminal for comfortable reading."
                       if include_theme else
                       "Choose the terminal appearance for this bookmarked session."),
            text_color=UI_TEXT_MUTED, font=ctk.CTkFont(UI_FONT, 11),
        ).pack(padx=20, pady=(0, 8), anchor=tk.W)

        import tkinter.font as _tkfont
        _MONO_FONTS = [
            "Consolas", "Cascadia Code", "Cascadia Mono", "Courier New",
            "Lucida Console", "JetBrains Mono", "Fira Code", "Source Code Pro",
            "DejaVu Sans Mono", "Ubuntu Mono",
        ]
        _avail = set(_tkfont.families())
        _font_choices = [f for f in _MONO_FONTS if f in _avail]
        current_family = self._v_font.get()
        if current_family not in _font_choices:
            _font_choices.insert(0, current_family)

        # ── font size ──────────────────────────────────────────────────
        sf = ctk.CTkFrame(self, fg_color="transparent")
        sf.pack(padx=20, pady=(8, 8), fill=tk.X)
        ctk.CTkLabel(
            sf, text="Font size:", text_color=("#0b5394", "#9cdcfe"),
            font=ctk.CTkFont("Segoe UI", 11), width=110, anchor="w",
        ).pack(side=tk.LEFT)

        self._size_display = ctk.CTkLabel(
            sf, text=str(self._v_size.get()), text_color=("#3a3a3a", "#d4d4d4"),
            font=ctk.CTkFont("Segoe UI", 11), width=28,
        )

        def on_size_slide(val):
            v = round(float(val))
            self._v_size.set(v)
            self._size_display.configure(text=str(v))

        ctk.CTkSlider(
            sf, from_=7, to=18, number_of_steps=11,
            command=on_size_slide, width=200,
            variable=self._v_size,
        ).pack(side=tk.LEFT, padx=(8, 4))
        self._size_display.pack(side=tk.LEFT)

        # ── font family ────────────────────────────────────────────────
        ff = ctk.CTkFrame(self, fg_color="transparent")
        ff.pack(padx=16, pady=(0, 8), fill=tk.X)
        ctk.CTkLabel(
            ff, text="Font family:", text_color=("#0b5394", "#9cdcfe"),
            font=ctk.CTkFont("Segoe UI", 11), width=110, anchor="w",
        ).pack(side=tk.LEFT)
        ctk.CTkOptionMenu(
            ff, values=_font_choices, variable=self._v_font, width=210,
        ).pack(side=tk.LEFT, padx=(8, 0))

        # ── app theme ──────────────────────────────────────────────────
        if include_theme:
            tf = ctk.CTkFrame(self, fg_color="transparent")
            tf.pack(padx=16, pady=(0, 8), fill=tk.X)
            ctk.CTkLabel(
                tf, text="App theme:", text_color=("#0b5394", "#9cdcfe"),
                font=ctk.CTkFont("Segoe UI", 11), width=110, anchor="w",
            ).pack(side=tk.LEFT)
            ctk.CTkSegmentedButton(
                tf, values=["Dark", "Light", "System"],
                variable=self._v_theme, width=210,
                font=ctk.CTkFont("Segoe UI", 11),
            ).pack(side=tk.LEFT, padx=(8, 0))

        # ── colour rows ────────────────────────────────────────────────
        self._colour_row("Text color:", self._v_fg)
        self._colour_row("Background:", self._v_bg)

        # ── presets ────────────────────────────────────────────────────
        ctk.CTkFrame(self, height=1, fg_color=("#d6d6d6", "#3c3c3c")).pack(fill=tk.X, padx=16, pady=10)
        ctk.CTkLabel(
            self, text="Presets:", text_color=("#0b5394", "#9cdcfe"),
            font=ctk.CTkFont("Segoe UI", 11),
        ).pack(padx=16, anchor=tk.W)
        pf = ctk.CTkFrame(self, fg_color="transparent")
        pf.pack(padx=16, pady=(6, 0), fill=tk.X)
        for name, fg, bg in self._PRESETS:
            ctk.CTkButton(
                pf, text=name, width=72,
                command=lambda f=fg, b=bg: self._set_preset(f, b),
                fg_color=("#d6d6d6", "#3c3c3c"), hover_color=("#c4c4c4", "#505050"), text_color=("#3a3a3a", "#d4d4d4"),
                font=ctk.CTkFont("Segoe UI", 11),
            ).pack(side=tk.LEFT, padx=(0, 4))

        # ── action buttons ─────────────────────────────────────────────
        ctk.CTkFrame(self, height=1, fg_color=("#d6d6d6", "#3c3c3c")).pack(fill=tk.X, padx=16, pady=10)
        bf = ctk.CTkFrame(self, fg_color="transparent")
        bf.pack(padx=16, pady=(0, 16), fill=tk.X)
        ctk.CTkButton(
            bf, text="Apply", width=96, height=36, command=self._apply,
            fg_color=UI_PRIMARY, hover_color=UI_PRIMARY_HOVER,
            font=ctk.CTkFont(UI_FONT, 12, weight="bold"),
        ).pack(side=tk.LEFT, padx=(0, 8))
        ctk.CTkButton(
            bf, text="Close", width=96, height=36, command=self.destroy,
            fg_color=UI_SURFACE_RAISED, hover_color=UI_BORDER, text_color=UI_TEXT,
        ).pack(side=tk.LEFT)

        self._sync_swatches()
        self.update_idletasks()
        px, py = parent.winfo_x(), parent.winfo_y()
        pw, ph = parent.winfo_width(), parent.winfo_height()
        w, h   = self.winfo_width(), self.winfo_height()
        self.geometry(f"+{px+(pw-w)//2}+{py+(ph-h)//2}")
        self.wait_window()

    def _colour_row(self, label: str, var: tk.StringVar):
        row = ctk.CTkFrame(self, fg_color="transparent")
        row.pack(padx=16, pady=4, fill=tk.X)
        ctk.CTkLabel(
            row, text=label, text_color=("#0b5394", "#9cdcfe"),
            font=ctk.CTkFont("Segoe UI", 11), width=110, anchor="w",
        ).pack(side=tk.LEFT)
        swatch = tk.Button(row, width=3, relief=tk.FLAT, cursor="hand2",
                           command=lambda v=var: self._pick(v))
        swatch.pack(side=tk.LEFT, padx=(8, 4))
        self._swatch.append((var, swatch))
        ctk.CTkEntry(
            row, textvariable=var, width=90,
            font=ctk.CTkFont("Consolas", 11),
        ).pack(side=tk.LEFT, padx=(0, 6))
        ctk.CTkButton(
            row, text="Pick…", width=65, command=lambda v=var: self._pick(v),
            fg_color=("#d6d6d6", "#3c3c3c"), hover_color=("#c4c4c4", "#505050"), text_color=("#3a3a3a", "#d4d4d4"),
        ).pack(side=tk.LEFT)

    def _pick(self, var: tk.StringVar):
        from tkinter.colorchooser import askcolor
        res = askcolor(color=var.get(), parent=self, title="Choose colour")
        if res and res[1]:
            var.set(res[1].upper())
            self._sync_swatches()

    def _sync_swatches(self):
        for var, btn in self._swatch:
            try:
                btn.configure(bg=var.get())
            except tk.TclError:
                pass

    def _set_preset(self, fg: str, bg: str):
        self._v_fg.set(fg)
        self._v_bg.set(bg)
        self._sync_swatches()

    def _apply(self):
        self._on_apply({
            "font_size":   self._v_size.get(),
            "font_family": self._v_font.get(),
            "fg":          self._v_fg.get(),
            "bg":          self._v_bg.get(),
            "theme":       self._v_theme.get().lower(),
        })


class _TransferDialog(ctk.CTkToplevel):
    """ZMODEM transfer progress window (non-modal, updated via root.after)."""

    def __init__(self, parent, direction: str):
        super().__init__(parent)
        self.title("ZMODEM " + ("Download" if direction == "recv" else "Upload"))
        self.resizable(False, False)
        self.transient(parent)

        self.cancel_event = threading.Event()
        self._size  = 0
        self._start = None

        self._v_name  = tk.StringVar(value="Waiting for file information…")
        self._v_stats = tk.StringVar(value="")

        ctk.CTkLabel(
            self, textvariable=self._v_name, text_color=("#0b5394", "#9cdcfe"),
            font=ctk.CTkFont("Segoe UI", 12, weight="bold"),
        ).pack(padx=24, pady=(16, 6))
        self._bar = ctk.CTkProgressBar(self, width=380)
        self._bar.set(0)
        self._bar.pack(padx=24, pady=4)
        ctk.CTkLabel(
            self, textvariable=self._v_stats, text_color=("#3a3a3a", "#d4d4d4"),
            font=ctk.CTkFont("Consolas", 11),
        ).pack(padx=24, pady=4)
        ctk.CTkButton(
            self, text="Cancel", width=90, command=self._cancel,
            fg_color="#c0392b", hover_color="#922b21",
        ).pack(pady=(6, 14))
        self.protocol("WM_DELETE_WINDOW", self._cancel)

        self.update_idletasks()
        px, py = parent.winfo_x(), parent.winfo_y()
        pw, ph = parent.winfo_width(), parent.winfo_height()
        w, h = self.winfo_width(), self.winfo_height()
        self.geometry(f"+{px + (pw - w) // 2}+{py + (ph - h) // 2}")

    def _cancel(self):
        self.cancel_event.set()

    def set_file(self, name: str, size: int):
        self._v_name.set(name)
        self._size  = size
        self._start = time.time()

    def set_progress(self, nbytes: int):
        if self._size > 0:
            self._bar.set(min(1.0, nbytes / self._size))
        rate = ""
        if self._start:
            dt = time.time() - self._start
            if dt > 0.2:
                r = nbytes / dt
                rate = (f"  @ {r / 1048576:,.1f} MB/s" if r >= 1048576
                        else f"  @ {r / 1024:,.0f} KB/s")
        total = f" / {self._size:,}" if self._size else ""
        self._v_stats.set(f"{nbytes:,}{total} bytes{rate}")


class SSHConnection:
    def __init__(self):
        self.client: paramiko.SSHClient | None = None
        self.channel: paramiko.Channel | None = None
        self._transport: paramiko.Transport | None = None
        self.connected = False

    def connect(self, host: str, port: int, username: str, password: str,
                key_path: str = "", otp: str = "", otp_callback=None,
                pty_cols: int = TERM_COLS, pty_rows: int = TERM_ROWS):
        sock = socket.create_connection((host, port), timeout=10)
        transport = paramiko.Transport(sock)
        transport.start_client(timeout=10)
        self._transport = transport

        if key_path:
            self._auth_key(transport, username, key_path)
        elif otp:
            self._auth_mfa(transport, username, password, otp, otp_callback)
        else:
            try:
                transport.auth_password(username, password)
            except paramiko.AuthenticationException:
                self._auth_mfa(transport, username, password, otp, otp_callback)

        chan = transport.open_session()
        chan.get_pty(term="xterm", width=pty_cols, height=pty_rows)
        chan.invoke_shell()
        self.channel = chan

        self.client = paramiko.SSHClient()
        self.client._transport = transport
        self.connected = True

    def _auth_key(self, transport: paramiko.Transport, username: str, key_path: str):
        for cls in (paramiko.RSAKey, paramiko.Ed25519Key, paramiko.ECDSAKey):
            try:
                transport.auth_publickey(username, cls(filename=key_path))
                return
            except Exception:
                continue
        raise paramiko.AuthenticationException("Could not load private key")

    def _auth_mfa(self, transport: paramiko.Transport, username: str,
                  password: str, otp: str, otp_callback):
        first_round = [True]

        def ki_handler(title, instructions, prompt_list):
            responses = []
            for prompt_text, _echo in prompt_list:
                p = prompt_text.strip().lower()
                is_pass = any(k in p for k in _PASS_KEYWORDS)

                if is_pass and first_round[0]:
                    responses.append(password)
                else:
                    if otp:
                        responses.append(otp)
                    elif otp_callback:
                        answer = otp_callback(title, instructions, prompt_text.strip())
                        if answer is None:
                            raise paramiko.AuthenticationException("Cancelled by user")
                        responses.append(answer)
                    else:
                        responses.append("")
                first_round[0] = False
            return responses

        try:
            transport.auth_interactive(username, ki_handler)
            return
        except paramiko.AuthenticationException:
            pass

        transport.auth_password(username, password)

    def send(self, text: str):
        if self.channel and self.connected:
            self.channel.send(text)

    def disconnect(self):
        self.connected = False
        for obj in (self.channel, self._transport):
            if obj:
                try:
                    obj.close()
                except Exception:
                    pass
        self.channel = None
        self.client = None
        self._transport = None


class _WinPtyChannel:
    """Paramiko-channel-like wrapper around a Windows ConPTY process."""

    def __init__(self, process):
        self.process = process
        self._q = queue.Queue()
        self._buf = b""
        self._closed = False
        threading.Thread(target=self._pump, daemon=True).start()

    def _pump(self):
        try:
            while self.process.isalive():
                data = self.process.read(4096)
                if data:
                    payload = data if isinstance(data, bytes) else data.encode("utf-8", "replace")
                    self._q.put(payload)
        except (EOFError, OSError):
            pass
        finally:
            self._closed = True
            self._q.put(b"")

    @property
    def closed(self):
        return self._closed

    def recv_ready(self):
        return bool(self._buf) or not self._q.empty()

    def recv(self, n):
        if not self._buf:
            self._buf = self._q.get()
        out, self._buf = self._buf[:n], self._buf[n:]
        return out

    def send(self, text):
        self.process.write(text)

    def sendall(self, data):
        text = data.decode("utf-8", "replace") if isinstance(data, bytes) else data
        self.process.write(text)

    def exit_status_ready(self):
        return self._closed

    def settimeout(self, _timeout):
        pass

    def resize_pty(self, width, height):
        self.process.setwinsize(height, width)

    def close(self):
        self._closed = True
        try:
            self.process.close()
        except Exception:
            pass


class WSLConnection:
    """Local WSL terminal backed by Windows ConPTY through pywinpty."""

    def __init__(self):
        self.channel = None
        self.connected = False

    def connect(self, distro="", pty_cols=TERM_COLS, pty_rows=TERM_ROWS):
        try:
            from winpty import PtyProcess
        except ImportError as exc:
            raise RuntimeError(
                "Local WSL requires pywinpty. Run: pip install pywinpty"
            ) from exc
        argv = ["wsl.exe"]
        if distro:
            argv += ["--distribution", distro]
        argv += ["--cd", "~"]
        process = PtyProcess.spawn(argv, dimensions=(pty_rows, pty_cols))
        self.channel = _WinPtyChannel(process)
        self.connected = True

    def send(self, text):
        if self.channel and self.connected:
            self.channel.send(text)

    def disconnect(self):
        self.connected = False
        if self.channel:
            self.channel.close()
        self.channel = None


class LocalShellConnection(WSLConnection):
    """Local cmd.exe or PowerShell session using the same ConPTY backend."""

    def connect(self, shell_kind="powershell", pty_cols=TERM_COLS, pty_rows=TERM_ROWS):
        try:
            from winpty import PtyProcess
        except ImportError as exc:
            raise RuntimeError(
                "Local shells require pywinpty. Run: pip install pywinpty"
            ) from exc

        if shell_kind == "cmd":
            argv = [os.environ.get("COMSPEC", "cmd.exe")]
        else:
            executable = shutil.which("pwsh.exe") or shutil.which("powershell.exe")
            if not executable:
                raise RuntimeError("PowerShell was not found on this computer.")
            argv = [executable, "-NoLogo"]
        process = PtyProcess.spawn(argv, dimensions=(pty_rows, pty_cols))
        self.channel = _WinPtyChannel(process)
        self.connected = True


class SSHApp:
    def __init__(self, root: ctk.CTk, parent=None, title_callback=None,
                 session_launcher=None, connection_state_callback=None,
                 activation_callback=None):
        self.root = root
        self.parent = parent or root
        self._title_callback = title_callback
        self._session_launcher = session_launcher
        self._connection_state_callback = connection_state_callback
        self._activation_callback = activation_callback
        self._window_title = "Simple SSH Client"

        self.ssh = SSHConnection()
        self.output_q: queue.Queue = queue.Queue()

        self.pyte_screen = pyte.HistoryScreen(TERM_COLS, TERM_ROWS, history=5000)
        self.pyte_stream = pyte.Stream(self.pyte_screen)
        self._app_cursor = False
        self._remote_user = ""
        self._remote_host = ""
        self._remote_path = ""
        self._osc_scan_buffer = ""
        self._settings   = _load_settings()
        self._zmodem_active = False
        self._connection_mode = "ssh"
        self._closed = False
        self._resize_after_id = None
        self._resize_verify_id = None
        self._last_pty_size = None
        self._applied_theme = self._settings.get("theme", "system")

        self._build_ui()
        self.parent.bind("<Configure>", self._schedule_pty_resize, add="+")
        s = self._settings
        self._term_widget.update_appearance(s["font_size"], s["fg"], s["bg"], s.get("font_family", "Consolas"))
        self._poll_output()

    # ------------------------------------------------------------------ UI --

    def _build_ui(self):
        self.v_host = tk.StringVar()
        self.v_port = tk.StringVar(value="22")
        self.v_user = tk.StringVar()
        self.v_pass = tk.StringVar()
        self.v_otp = tk.StringVar()
        self.v_key = tk.StringVar()
        self.v_wsl_distro = tk.StringVar()

        self._term_widget = _TerminalCanvas(self.parent)
        self._term_widget.pack(fill=tk.BOTH, expand=True, padx=6, pady=(6, 0))

        self.terminal = self._term_widget.canvas
        self.terminal.bind("<FocusIn>", self._terminal_activated, add="+")

        self.terminal.bind("<Key>",      self._terminal_key)
        for _k in ("<Up>", "<Down>", "<Left>", "<Right>",
                   "<Prior>", "<Next>", "<Home>", "<End>",
                   "<Return>", "<KP_Enter>", "<BackSpace>", "<Delete>",
                   "<Tab>", "<Escape>",
                   "<F1>", "<F2>", "<F3>", "<F4>", "<F5>",
                   "<F6>", "<F7>", "<F8>", "<F9>", "<F10>"):
            self.terminal.bind(_k, self._terminal_key)

        menu_font = (UI_FONT, 12)
        self._terminal_menu = tk.Menu(
            self.root, tearoff=False, font=menu_font,
            activeborderwidth=2, borderwidth=2,
        )
        self._terminal_menu.add_command(
            label="  Copy  ", command=self._copy_terminal_selection)
        self._terminal_menu.add_command(
            label="  Paste  ", command=self._paste_from_clipboard)
        self.terminal.bind("<Button-3>", self._show_terminal_menu)

        self.v_status = tk.StringVar(value="  ○  Not connected")
        self.status_label = tk.Label(
            self.parent, textvariable=self.v_status,
            bg="#22252b", fg="#a8afba", anchor=tk.W, padx=12, pady=6,
            font=(UI_FONT, 13),
        )
        self.status_label.pack(fill=tk.X, side=tk.BOTTOM)

    def _terminal_activated(self, _event=None):
        if self._activation_callback:
            self._activation_callback(self)

    # ---------------------------------------------------------- connection --

    def _toggle_connect(self):
        if self.ssh.connected:
            self._do_disconnect()
        else:
            self._do_connect()

    def _toggle_wsl(self):
        if self.ssh.connected:
            self._do_disconnect()
        else:
            self._do_connect_wsl()

    def _set_disconnect_enabled(self, enabled: bool):
        if self._connection_state_callback:
            self._connection_state_callback(self, enabled)

    def _on_wsl_distro_selected(self, distro: str):
        if distro and distro != "No WSL distro":
            self._settings["wsl_distro"] = distro
            _save_settings(self._settings)

    def _pty_size(self) -> tuple[int, int]:
        self._term_widget.canvas.update_idletasks()
        cw = self._term_widget._cell_w
        ch = self._term_widget._cell_h
        px_w = self._term_widget.canvas.winfo_width()
        px_h = self._term_widget.canvas.winfo_height()
        cols = max(20, px_w // cw) if px_w > 0 and cw > 0 else TERM_COLS
        rows = max(6, px_h // ch) if px_h > 0 and ch > 0 else TERM_ROWS
        return cols, rows

    def _resize_screen(self, rows: int, cols: int):
        """Resize pyte and keep its cursor inside the new viewport."""
        self.pyte_screen.resize(rows, cols)
        # pyte 0.8.x clips columns during resize but does not clamp cursor.x.
        # Echo then renders beyond the right edge until the shell sends CR/LF.
        self.pyte_screen.ensure_hbounds()
        self.pyte_screen.ensure_vbounds()

    def _schedule_pty_resize(self, _event=None):
        if self._closed:
            return
        if self._resize_after_id is not None:
            self.root.after_cancel(self._resize_after_id)
        self._resize_after_id = self.root.after(120, self._resize_pty)
        if self._resize_verify_id is not None:
            self.root.after_cancel(self._resize_verify_id)
        self._resize_verify_id = self.root.after(320, self._verify_pty_resize)

    def _verify_pty_resize(self):
        self._resize_verify_id = None
        self._resize_pty()

    def _resize_pty(self):
        self._resize_after_id = None
        if self._closed or not self.ssh.connected:
            return
        cols, rows = self._pty_size()
        if self._last_pty_size == (cols, rows):
            return
        channel = getattr(self.ssh, "channel", None)
        if channel is not None and hasattr(channel, "resize_pty"):
            try:
                channel.resize_pty(width=cols, height=rows)
            except (OSError, EOFError):
                pass
        self._last_pty_size = (cols, rows)
        if (self.pyte_screen.columns, self.pyte_screen.lines) != (cols, rows):
            self._resize_screen(rows, cols)
        self._render_screen(force_follow=True)

    def _do_connect(self):
        self._connection_mode = "ssh"
        self.ssh = SSHConnection()
        host = self.v_host.get().strip()
        user = self.v_user.get().strip()
        pwd  = self.v_pass.get()
        otp  = self.v_otp.get().strip()
        key  = self.v_key.get().strip()
        try:
            port = int(self.v_port.get().strip())
        except ValueError:
            messagebox.showerror("Error", "Port must be a number.")
            return
        if not host or not user:
            messagebox.showerror("Error", "Host and username are required.")
            return

        pty_cols, pty_rows = self._pty_size()
        if (self.pyte_screen.columns, self.pyte_screen.lines) != (pty_cols, pty_rows):
            self._resize_screen(pty_rows, pty_cols)
        self._last_pty_size = (pty_cols, pty_rows)

        self.v_status.set(f"  ◌  Connecting to {host}:{port} …")
        self._set_disconnect_enabled(False)

        def worker():
            try:
                self.ssh.connect(host, port, user, pwd, key, otp,
                                 otp_callback=self._otp_prompt_callback,
                                 pty_cols=pty_cols, pty_rows=pty_rows)
                self.root.after(0, self._on_connected, host)
            except Exception as exc:
                self.root.after(0, self._on_error, str(exc))

        threading.Thread(target=worker, daemon=True).start()

    def _otp_prompt_callback(self, title: str, instructions: str, prompt_text: str):
        result = [None]
        event  = threading.Event()

        def show_dialog():
            self.root.lift()
            self.root.attributes("-topmost", True)
            self.root.after(100, lambda: self.root.attributes("-topmost", False))

            is_secret = any(k in prompt_text.lower()
                            for k in (*_PASS_KEYWORDS, *_OTP_KEYWORDS))
            dlg = _AuthDialog(self.root, title, instructions, prompt_text, is_secret)
            result[0] = dlg.result
            event.set()

        self.root.after(0, lambda: self.v_status.set("  ◌  Waiting for authentication input …"))
        self.root.after(0, show_dialog)
        event.wait(timeout=120)
        return result[0]

    def _on_connected(self, host: str):
        self._remote_user = self.v_user.get().strip()
        self._remote_host = host
        self._remote_path = ""
        self._osc_scan_buffer = ""
        self._update_window_title()
        self._set_disconnect_enabled(True)
        self._term_widget.focus_set()
        self._set_input_hint("terminal")
        self._write(f"\r\n[Connected to {host}]\r\n")
        threading.Thread(target=self._read_loop, daemon=True).start()
        self._schedule_pty_resize()

    def _do_connect_wsl(self):
        if self.ssh.connected:
            return
        distro = self.v_wsl_distro.get().strip()
        if not distro or distro == "No WSL distro":
            messagebox.showerror("Local WSL", "No installed WSL distribution was found.")
            return
        self._settings["wsl_distro"] = distro
        _save_settings(self._settings)
        pty_cols, pty_rows = self._pty_size()
        if (self.pyte_screen.columns, self.pyte_screen.lines) != (pty_cols, pty_rows):
            self._resize_screen(pty_rows, pty_cols)
        self._last_pty_size = (pty_cols, pty_rows)
        self.v_status.set("  ◌  Starting Local WSL …")
        self._set_disconnect_enabled(False)
        self._connection_mode = "wsl"
        self.ssh = WSLConnection()

        def worker():
            try:
                self.ssh.connect(distro=distro, pty_cols=pty_cols, pty_rows=pty_rows)
                self.root.after(0, self._on_connected_wsl)
            except Exception as exc:
                self.root.after(0, self._on_error, str(exc))

        threading.Thread(target=worker, daemon=True).start()

    def _on_connected_wsl(self):
        threading.Thread(target=self._read_loop, daemon=True).start()
        self._schedule_pty_resize()
        self._set_disconnect_enabled(True)
        distro = self.v_wsl_distro.get().strip()
        self._remote_user = distro
        self._remote_host = ""
        self._remote_path = ""
        self._osc_scan_buffer = ""
        self._update_window_title()
        self._term_widget.focus_set()
        self.v_status.set(f"  ●  Local WSL — {distro}  │  Terminal ready")

    def _do_connect_local(self, shell_kind: str):
        label = "Windows Prompt" if shell_kind == "cmd" else "PowerShell"
        pty_cols, pty_rows = self._pty_size()
        if (self.pyte_screen.columns, self.pyte_screen.lines) != (pty_cols, pty_rows):
            self._resize_screen(pty_rows, pty_cols)
        self._last_pty_size = (pty_cols, pty_rows)
        self.v_status.set(f"  ◌  Starting {label} …")
        self._set_disconnect_enabled(False)
        self._connection_mode = shell_kind
        self.ssh = LocalShellConnection()

        def worker():
            try:
                self.ssh.connect(shell_kind=shell_kind, pty_cols=pty_cols, pty_rows=pty_rows)
                self.root.after(0, self._on_connected_local, label)
            except Exception as exc:
                self.root.after(0, self._on_error, str(exc))

        threading.Thread(target=worker, daemon=True).start()

    def _on_connected_local(self, label: str):
        # Start consuming ConPTY output before accepting input.  Do not inject
        # synthetic text into pyte here: doing so advances only pyte's cursor,
        # not the real shell cursor, and makes the first command render at the
        # wrong location until the first newline resynchronises both sides.
        threading.Thread(target=self._read_loop, daemon=True).start()
        self._schedule_pty_resize()
        self._set_disconnect_enabled(True)
        self._remote_user = label
        self._remote_host = ""
        self._remote_path = ""
        self._osc_scan_buffer = ""
        self._update_window_title()
        self._term_widget.focus_set()
        self.v_status.set(f"  ●  {label}  │  Terminal ready")

    def _on_error(self, msg: str):
        self._last_pty_size = None
        self._set_disconnect_enabled(False)
        self.v_status.set("  !  Connection failed")
        messagebox.showerror("Connection failed", msg)

    def _do_disconnect(self):
        host = self.v_host.get().strip()
        if self._connection_mode == "cmd":
            host = "Windows Prompt"
        elif self._connection_mode == "powershell":
            host = "PowerShell"
        elif self._connection_mode == "wsl":
            host = self.v_wsl_distro.get().strip() or "Local WSL"
        self.ssh.disconnect()
        self._last_pty_size = None
        self._set_disconnect_enabled(False)
        self.v_status.set("  ○  Not connected")
        self._remote_user = ""
        self._remote_host = ""
        self._remote_path = ""
        self._osc_scan_buffer = ""
        self._set_window_title("Simple SSH Client")
        cols, rows = self.pyte_screen.columns, self.pyte_screen.lines
        self.pyte_screen = pyte.HistoryScreen(cols, rows, history=5000)
        self.pyte_stream = pyte.Stream(self.pyte_screen)
        self._write(f"[Disconnected from {host}]\r\n")

    # ------------------------------------------------------- bookmarks -------

    def _open_bookmarks(self):
        def on_load(bm: dict):
            if self._session_launcher is not None:
                self._session_launcher(bm)
                return
            self._connect_bookmark(bm)

        _BookmarkDialog(self.root, on_load)

    def _connect_bookmark(self, bm: dict):
        """Load and connect a bookmark in this session."""
        if self.ssh.connected:
            if not messagebox.askyesno(
                    "Open session", "Disconnect the current session and open this bookmark?",
                    parent=self.root):
                return
            self._do_disconnect()

        display = bm.get("display")
        if isinstance(display, dict):
            self._apply_session_display(display)

        kind = bm.get("type", "ssh").lower()
        if kind == "wsl":
            self.v_wsl_distro.set(bm.get("distro", ""))
            self._do_connect_wsl()
            return
        if kind in ("cmd", "powershell"):
            self._do_connect_local(kind)
            return
        self.v_host.set(bm.get("host", ""))
        self.v_port.set(bm.get("port", "22"))
        self.v_user.set(bm.get("user", ""))
        self.v_pass.set(bm.get("password", ""))
        self.v_otp.set(bm.get("otp", ""))
        self.v_key.set(bm.get("key", ""))
        self._do_connect()

    def _apply_session_display(self, display: dict):
        """Apply bookmark-specific terminal styling without changing global defaults."""
        self._settings.update(_display_settings(display))
        self._term_widget.update_appearance(
            self._settings["font_size"], self._settings["fg"], self._settings["bg"],
            self._settings["font_family"],
        )
        self._render_screen()

    # ------------------------------------------------------- settings --------

    def _open_settings(self):
        _SettingsDialog(self.root, self._settings, on_apply=self._apply_settings)

    def _apply_settings(self, s: dict):
        self._settings = s
        _save_settings(s)
        self._term_widget.update_appearance(s["font_size"], s["fg"], s["bg"], s.get("font_family", "Consolas"))
        self._render_screen()
        theme = s.get("theme", "system")
        if theme != self._applied_theme:
            self._applied_theme = theme
            self._apply_theme(theme)

    def _apply_theme(self, theme: str):
        """Switch appearance mode and recolour the titlebar (freeze-safe)."""
        ctk.set_appearance_mode(theme)
        _set_titlebar_dark(self.root, ctk.get_appearance_mode() == "Dark")

    # ------------------------------------------------- terminal direct input --

    _KEY_MAP = {
        "Return":    "\r",
        "KP_Enter":  "\r",
        "BackSpace": "\x7f",
        "Tab":       "\t",
        "Escape":    "\x1b",
        "Delete":    "\x1b[3~",
        "Home":      "\x1b[H",
        "End":       "\x1b[F",
        "Prior":     "\x1b[5~",
        "Next":      "\x1b[6~",
        "F1":  "\x1bOP", "F2":  "\x1bOQ", "F3":  "\x1bOR", "F4":  "\x1bOS",
        "F5":  "\x1b[15~", "F6": "\x1b[17~", "F7": "\x1b[18~",
        "F8":  "\x1b[19~", "F9": "\x1b[20~", "F10": "\x1b[21~",
    }
    _ARROW_NORMAL = {"Up": "\x1b[A", "Down": "\x1b[B", "Right": "\x1b[C", "Left": "\x1b[D"}
    _ARROW_APP    = {"Up": "\x1bOA", "Down": "\x1bOB", "Right": "\x1bOC", "Left": "\x1bOD"}

    def _paste_from_clipboard(self):
        if not self.ssh.connected or self._zmodem_active:
            return
        try:
            text = self.root.clipboard_get()
            if text:
                text = text.replace('\r\n', '\r').replace('\n', '\r')
                self.ssh.send(text)
        except tk.TclError:
            pass

    def _copy_terminal_selection(self):
        txt = self._term_widget.get_selection_text()
        if not txt:
            return
        try:
            self.root.clipboard_clear()
            self.root.clipboard_append(txt)
            self.root.update_idletasks()
        except tk.TclError:
            pass

    def _show_terminal_menu(self, event):
        self.terminal.focus_set()
        has_selection = bool(self._term_widget.get_selection_text())
        self._terminal_menu.entryconfigure(
            0, state="normal" if has_selection else "disabled")
        can_paste = self.ssh.connected and not self._zmodem_active
        self._terminal_menu.entryconfigure(
            1, state="normal" if can_paste else "disabled")
        try:
            self._terminal_menu.tk_popup(event.x_root, event.y_root)
        finally:
            self._terminal_menu.grab_release()

    def _terminal_key(self, event):
        if not self.ssh.connected:
            return "break"

        if self._zmodem_active:
            return "break"  # keystrokes would corrupt the ZMODEM stream

        ctrl = bool(event.state & 0x4)
        shift = bool(event.state & 0x1)

        if ((ctrl and event.keysym.lower() == "v") or
                (shift and event.keysym == "Insert")):
            self._paste_from_clipboard()
            return "break"

        if ctrl and event.keysym.lower() == "c":
            txt = self._term_widget.get_selection_text()
            if txt:
                self._copy_terminal_selection()
                return "break"

        if ctrl:
            char = event.keysym
            if len(char) == 1:
                code = ord(char.upper()) - 64
                if 1 <= code <= 31:
                    self.ssh.send(chr(code))
                    return "break"

        if event.keysym in self._ARROW_NORMAL:
            table = self._ARROW_APP if self._app_cursor else self._ARROW_NORMAL
            self.ssh.send(table[event.keysym])
            return "break"

        seq = self._KEY_MAP.get(event.keysym)
        if seq:
            self.ssh.send(seq)
        elif event.char and event.char != "\x00":
            self.ssh.send(event.char)
        return "break"

    def _set_input_hint(self, mode: str):
        if not self.ssh.connected:
            return
        if self._connection_mode == "wsl":
            distro = self.v_wsl_distro.get().strip()
            self.v_status.set(f"  ●  Local WSL — {distro}  │  Terminal ready")
            return
        if self._connection_mode in ("cmd", "powershell"):
            label = "Windows Prompt" if self._connection_mode == "cmd" else "PowerShell"
            self.v_status.set(f"  ●  {label}  │  Terminal ready")
            return
        host = self.v_host.get().strip()
        self.v_status.set(f"  ●  Connected — {host}  │  Terminal ready")

    # -------------------------------------------------------- SSH I/O loop --

    def _read_loop(self):
        chan = self.ssh.channel
        decoder = codecs.getincrementaldecoder("utf-8")("replace")
        carry = b""
        while self.ssh.connected and chan and not chan.closed:
            try:
                if chan.recv_ready():
                    raw = chan.recv(4096)
                    if not raw:
                        break
                    buf = carry + raw
                    carry = b""
                    while True:
                        idx, direction = ((None, None) if self._connection_mode != "ssh"
                                          else _find_zmodem_trigger(buf))
                        if idx is None:
                            break
                        if buf[:idx]:
                            self.output_q.put(decoder.decode(buf[:idx]))
                        buf = self._run_zmodem(direction, buf[idx:])
                    hb = _zmodem_holdback(buf)
                    if hb:
                        carry = buf[-hb:]
                        buf = buf[:-hb]
                    if buf:
                        self.output_q.put(decoder.decode(buf))
                elif chan.exit_status_ready():
                    break
                else:
                    time.sleep(0.03)
            except Exception:
                break
        self.output_q.put(None)

    # ------------------------------------------------------------ ZMODEM ----

    def _ui_call(self, fn):
        """Run fn() on the Tk thread and return its result (from worker threads)."""
        result = {}
        done = threading.Event()

        def wrapper():
            try:
                result["v"] = fn()
            finally:
                done.set()

        self.root.after(0, wrapper)
        done.wait()
        return result.get("v")

    def _run_zmodem(self, direction: str, initial: bytes) -> bytes:
        """Handle one ZMODEM session in the reader thread. Returns leftover bytes."""
        self._zmodem_active = True
        chan = self.ssh.channel
        dlg = self._ui_call(lambda: _TransferDialog(self.root, direction))

        zm = Zmodem(chan, cancel_event=dlg.cancel_event)
        zm.feed(initial)

        def on_file(name, size):
            path = self._ui_call(lambda: filedialog.asksaveasfilename(
                parent=self.root, title="Save incoming file as…",
                initialfile=name))
            if path:
                self.root.after(0, dlg.set_file, os.path.basename(path), size)
            return path or None

        last_upd = [0.0]

        def on_progress(n):
            now = time.time()
            if now - last_upd[0] >= 0.1:
                last_upd[0] = now
                self.root.after(0, dlg.set_progress, n)

        zm.on_file = on_file
        zm.on_progress = on_progress

        msg = ""
        try:
            if direction == "recv":
                files = zm.receive()
                if files:
                    msg = "".join(
                        f"\r\n[ZMODEM] received {n} ({sz:,} bytes) → {p}"
                        for n, p, sz in files) + "\r\n"
                else:
                    msg = "\r\n[ZMODEM] no file received\r\n"
            else:
                path = self._ui_call(lambda: filedialog.askopenfilename(
                    parent=self.root, title="Send file via ZMODEM"))
                if not path:
                    zm.abort()
                    msg = "\r\n[ZMODEM] send cancelled\r\n"
                else:
                    self.root.after(0, dlg.set_file,
                                    os.path.basename(path), os.path.getsize(path))
                    name, size = zm.send(path)
                    msg = f"\r\n[ZMODEM] sent {name} ({size:,} bytes)\r\n"
        except ZmodemCancel as exc:
            zm.abort()
            msg = f"\r\n[ZMODEM] cancelled: {exc}\r\n"
        except Exception as exc:
            zm.abort()
            msg = f"\r\n[ZMODEM] failed: {exc}\r\n"
        finally:
            try:
                chan.settimeout(None)
            except Exception:
                pass
            self.root.after(0, dlg.destroy)
            self._zmodem_active = False
        self.output_q.put(msg)
        return bytes(zm.buf)

    def _poll_output(self):
        if self._closed:
            return
        changed = False
        try:
            while True:
                item = self.output_q.get_nowait()
                if item is None:
                    if self.ssh.connected:
                        self._do_disconnect()
                else:
                    self._scan_remote_title(item)
                    if "\x1b[?1h" in item:
                        self._app_cursor = True
                    if "\x1b[?1l" in item:
                        self._app_cursor = False
                    self.pyte_stream.feed(item)
                    changed = True
        except queue.Empty:
            pass
        if changed:
            self._render_screen()
        if not self._closed:
            self.root.after(40, self._poll_output)

    def close(self):
        """Stop this tab's connection and polling before its widgets are removed."""
        self._closed = True
        if self._resize_after_id is not None:
            self.root.after_cancel(self._resize_after_id)
            self._resize_after_id = None
        if self._resize_verify_id is not None:
            self.root.after_cancel(self._resize_verify_id)
            self._resize_verify_id = None
        if self.ssh.connected:
            self.ssh.disconnect()

    _OSC_RE = re.compile(r"\x1b\](?P<kind>[027]);(?P<value>.*?)(?:\x07|\x1b\\)", re.DOTALL)
    _SHELL_TITLE_RE = re.compile(r"^(?P<user>[^@\s]+)@[^:\s]+:\s*(?P<path>.+)$")

    def _scan_remote_title(self, text: str):
        """Extract shell title/cwd sequences, including ones split across recv calls."""
        self._osc_scan_buffer += text
        changed = False
        while True:
            match = self._OSC_RE.search(self._osc_scan_buffer)
            if not match:
                start = self._osc_scan_buffer.rfind("\x1b]")
                self._osc_scan_buffer = (
                    self._osc_scan_buffer[start:][-4096:] if start >= 0 else ""
                )
                break

            self._osc_scan_buffer = self._osc_scan_buffer[match.end():]
            kind = match.group("kind")
            value = "".join(ch for ch in match.group("value") if ch >= " " or ch == "\t")

            if kind == "7":
                try:
                    uri = urlsplit(value)
                    if uri.scheme == "file" and uri.path:
                        self._remote_path = unquote(uri.path)
                        changed = True
                except ValueError:
                    pass
            else:
                shell_title = self._SHELL_TITLE_RE.match(value.strip())
                if shell_title:
                    self._remote_user = shell_title.group("user")
                    self._remote_path = shell_title.group("path")
                    changed = True

        if changed:
            self._update_window_title()

    def _update_window_title(self):
        identity = self._remote_user
        if self._remote_host:
            identity = f"{identity}@{self._remote_host}" if identity else self._remote_host
        parts = [part for part in (identity, self._remote_path, "Simple SSH Client") if part]
        self._set_window_title(" — ".join(parts))

    def _set_window_title(self, title: str):
        self._window_title = title
        if self._title_callback:
            self._title_callback(self, title)
        else:
            self.root.title(title)

    def _write(self, text: str):
        self.pyte_stream.feed(text)
        self._render_screen()

    def _render_screen(self, force_follow=False):
        screen   = self.pyte_screen
        hist_len = len(screen.history.top)
        follow_output = force_follow or self._term_widget.is_following_output()
        self._term_widget.set_screen(
            screen, hist_len,
            screen.cursor.x,
            hist_len + screen.cursor.y,
        )
        self._term_widget.scroll_to_live_screen(
            hist_len, screen.lines, follow_output
        )


# --------------------------------------------------------------------------- #

class TabbedSSHApp:
    """Owns independent SSHApp sessions inside a closable tab notebook."""

    _TAB_ACCENTS = (
        "#4da3ff",  # blue
        "#ff8a65",  # coral
        "#66bb6a",  # green
        "#ab7df6",  # violet
        "#f2c94c",  # amber
        "#26c6da",  # cyan
        "#ec6fa9",  # pink
        "#9ccc65",  # lime
    )

    def __init__(self, root: ctk.CTk):
        self.root = root
        self.sessions = {}
        self.tab_buttons = {}
        self.tab_colors = {}
        self.tab_order = []
        self._dividers = []
        self._split_x = 0.5
        self._split_y = 0.5
        self._counter = 0
        dark = ctk.get_appearance_mode() == "Dark"
        self._tab_bar_bg = "#181a1f" if dark else "#f4f6f8"
        self._tab_bg = "#22252b" if dark else "#ffffff"
        self._tab_hover = "#2a2e36" if dark else "#eef1f4"
        self._tab_text = "#f1f3f5" if dark else "#20242a"
        self._tab_muted = "#a8afba" if dark else "#657080"
        import tkinter.font as _tkfont
        self._tab_title_font = _tkfont.Font(family=UI_FONT, size=14)
        self.tabs_bar = tk.Frame(
            root, height=58, bg=self._tab_bar_bg, bd=0, highlightthickness=0
        )
        self.tabs_bar.pack(fill=tk.X, padx=0, pady=0)
        self.tabs_bar.pack_propagate(False)
        plus = tk.Canvas(self.tabs_bar, width=50, height=52, bg=self._tab_bar_bg,
                         highlightthickness=0, bd=0, cursor="hand2")
        plus.create_text(25, 27, text="+", fill=self._tab_text,
                         font=(UI_FONT, 27, "bold"))
        plus.bind("<Button-1>", lambda _event: self._open_bookmarks())
        plus.pack(side=tk.LEFT, padx=(7, 3), pady=(3, 0))

        self._layout_mode = tk.StringVar(value="1")
        layout_menu = tk.OptionMenu(
            self.tabs_bar, self._layout_mode,
            "1", "2 Side", "2 Stack", "3", "4",
            command=lambda _value: self._layout_sessions(),
        )
        layout_menu.configure(
            width=8, bg=self._tab_bg, fg=self._tab_text,
            activebackground=self._tab_hover, activeforeground=self._tab_text,
            highlightthickness=0, bd=0, font=(UI_FONT, 12),
        )
        layout_menu["menu"].configure(
            bg=self._tab_bg, fg=self._tab_text,
            activebackground=UI_PRIMARY, activeforeground="#ffffff",
            font=(UI_FONT, 12),
        )
        layout_menu.pack(side=tk.RIGHT, padx=(6, 12), pady=(8, 5))
        tk.Label(
            self.tabs_bar, text="View", bg=self._tab_bar_bg, fg=self._tab_muted,
            font=(UI_FONT, 12, "bold"),
        ).pack(side=tk.RIGHT, pady=(8, 5))

        self.btn_settings = ctk.CTkButton(
            self.tabs_bar, text="Settings", width=92, height=36,
            fg_color="transparent", hover_color=UI_SURFACE_RAISED,
            text_color=UI_TEXT_MUTED, font=ctk.CTkFont(UI_FONT, 12),
            command=self._open_global_settings,
        )
        self.btn_settings.pack(side=tk.RIGHT, padx=(3, 5), pady=(8, 5))
        self.btn_disconnect = ctk.CTkButton(
            self.tabs_bar, text="Disconnect", width=104, height=36, state="disabled",
            fg_color=UI_SURFACE_RAISED, hover_color=UI_DANGER,
            text_color=UI_TEXT, font=ctk.CTkFont(UI_FONT, 12),
            command=self._disconnect_selected,
        )
        self.btn_disconnect.pack(side=tk.RIGHT, padx=3, pady=(8, 5))
        self.btn_bookmarks = ctk.CTkButton(
            self.tabs_bar, text="Bookmarks", width=104, height=36,
            fg_color=UI_SURFACE_RAISED, hover_color=UI_BORDER,
            text_color=UI_TEXT, font=ctk.CTkFont(UI_FONT, 12),
            command=self._open_bookmarks,
        )
        self.btn_bookmarks.pack(side=tk.RIGHT, padx=3, pady=(8, 5))

        # A plain frame stack is intentional: ttk.Notebook reserves internal
        # border/tab space even when its native tabs are hidden.  Directly
        # stacking the active session below tabs_bar guarantees a zero-pixel gap.
        self.content_host = tk.Frame(root, bg=self._tab_bar_bg, bd=0, highlightthickness=0)
        self.content_host.pack(fill=tk.BOTH, expand=True, padx=0, pady=0)
        self.empty_label = tk.Label(
            self.content_host,
            text="No sessions open\nUse Bookmarks or + to launch a session",
            bg=self._tab_bar_bg, fg=self._tab_muted, font=(UI_FONT, 16),
            justify=tk.CENTER,
        )
        self.empty_label.place(relx=0.5, rely=0.5, anchor=tk.CENTER)
        self.selected_tab_id = None
        root.bind("<Control-t>", lambda _e: self._open_bookmarks())
        root.bind("<Control-w>", lambda _e: self.close_current_tab())
        root.protocol("WM_DELETE_WINDOW", self.close_all)

    def new_tab(self, bookmark=None):
        self.empty_label.place_forget()
        self._counter += 1
        frame = tk.Frame(self.content_host, bg=self._tab_bar_bg, bd=0, highlightthickness=0)
        app = SSHApp(
            self.root, parent=frame,
            title_callback=self._session_title_changed,
            session_launcher=self.new_tab,
            connection_state_callback=self._connection_state_changed,
            activation_callback=self._session_activated,
        )
        tab_id = str(frame)
        self.sessions[tab_id] = app
        self.tab_order.append(tab_id)
        # Keep the colour attached to the session for its whole lifetime.  The
        # counter intentionally does not rewind when tabs close, so new tabs do
        # not unexpectedly copy the colour of a nearby existing session.
        self.tab_colors[tab_id] = self._TAB_ACCENTS[
            (self._counter - 1) % len(self._TAB_ACCENTS)
        ]
        tab = tk.Canvas(self.tabs_bar, width=200, height=52, bg=self._tab_bar_bg,
                        highlightthickness=0, bd=0, cursor="hand2")
        tab.pack(side=tk.LEFT, padx=(3, 0), pady=(3, 0))
        tab.create_rectangle(0, 4, 200, 52, fill=self._tab_bg,
                             outline="", tags="tab_bg")
        tab.create_rectangle(0, 48, 200, 52, fill=self._tab_bg,
                             outline="", tags="active_line")
        tab.create_oval(13, 22, 23, 32, fill=self._tab_muted,
                        outline="", tags="active_dot")
        tab.create_text(34, 27, text=f"Session {self._counter}", fill=self._tab_text,
                        anchor=tk.W, font=self._tab_title_font, tags="title")
        tab.create_text(178, 27, text="×", fill=self._tab_text,
                        font=(UI_FONT, 21, "bold"), tags="close")
        tab.bind("<Button-1>", lambda event, tid=tab_id:
                 self.close_tab(tid) if event.x >= 150 else self.select_tab(tid))
        tab.bind("<Enter>", lambda _event, tid=tab_id: self._paint_tab(tid, True))
        tab.bind("<Leave>", lambda _event, tid=tab_id: self._paint_tab(tid))
        tab.bind("<Button-3>", lambda event, tid=tab_id: self._show_tab_menu(event, tid))
        self.tab_buttons[tab_id] = tab
        self.select_tab(tab_id)
        app._term_widget.focus_set()
        if bookmark is not None:
            app._connect_bookmark(bookmark)
        return "break"

    def _open_bookmarks(self):
        _BookmarkDialog(self.root, self.new_tab)

    def _selected_app(self):
        return self.sessions.get(self.selected_tab_id)

    def _disconnect_selected(self):
        app = self._selected_app()
        if app and app.ssh.connected:
            app._do_disconnect()

    def _open_global_settings(self):
        app = self._selected_app()
        if app:
            app._open_settings()
            return

        settings = _load_settings()

        def apply_without_session(updated):
            updated["wsl_distro"] = settings.get("wsl_distro", "")
            _save_settings(updated)
            ctk.set_appearance_mode(updated.get("theme", "system"))
            _set_titlebar_dark(self.root, ctk.get_appearance_mode() == "Dark")

        _SettingsDialog(self.root, settings, on_apply=apply_without_session)

    def _connection_state_changed(self, app, connected):
        if app is self._selected_app():
            self.btn_disconnect.configure(state="normal" if connected else "disabled")

    def _session_activated(self, app):
        tab_id = next((key for key, value in self.sessions.items() if value is app), None)
        if tab_id and tab_id != self.selected_tab_id:
            self.select_tab(tab_id)

    def _session_title_changed(self, app, title: str):
        tab_id = next((key for key, value in self.sessions.items() if value is app), None)
        if not tab_id:
            return
        label = title.replace(" — Simple SSH Client", "").replace("Simple SSH Client", "")
        label = label.strip() or "Session"
        max_title_width = 112
        if self._tab_title_font.measure(label) > max_title_width:
            while label and self._tab_title_font.measure(label + "…") > max_title_width:
                label = label[:-1]
            label = label.rstrip() + "…"
        try:
            button = self.tab_buttons.get(tab_id)
            if button:
                button.itemconfigure("title", text=label)
            if self.selected_tab_id == tab_id:
                self.root.title(title)
        except tk.TclError:
            pass

    def _tab_changed(self, _event=None):
        selected = self.selected_tab_id
        for tab_id in self.tab_buttons:
            self._paint_tab(tab_id)
        app = self.sessions.get(selected)
        if app:
            self.root.title(app._window_title)
            app._term_widget.focus_set()
            self.btn_disconnect.configure(
                state="normal" if app.ssh.connected else "disabled"
            )
        else:
            self.btn_disconnect.configure(state="disabled")

    def select_tab(self, tab_id):
        if tab_id not in self.sessions:
            return
        visible_count = self._requested_count()
        if visible_count > 1 and tab_id not in self.tab_order[:visible_count]:
            old_index = self.tab_order.index(tab_id)
            target_index = min(visible_count - 1, len(self.tab_order) - 1)
            self.tab_order[old_index], self.tab_order[target_index] = (
                self.tab_order[target_index], self.tab_order[old_index]
            )
            self._repack_tabs()
        self.selected_tab_id = tab_id
        self._layout_sessions()
        self._tab_changed()

    def _requested_count(self):
        mode = self._layout_mode.get()
        return 2 if mode.startswith("2") else int(mode)

    def _visible_tabs(self):
        count = min(self._requested_count(), len(self.tab_order))
        if count == 1 and self.selected_tab_id in self.sessions:
            return [self.selected_tab_id]
        return self.tab_order[:count]

    def _layout_sessions(self):
        count = min(self._requested_count(), len(self.tab_order))
        if (count > 1 and self.selected_tab_id in self.sessions
                and self.selected_tab_id not in self.tab_order[:count]):
            selected_index = self.tab_order.index(self.selected_tab_id)
            self.tab_order[selected_index], self.tab_order[count - 1] = (
                self.tab_order[count - 1], self.tab_order[selected_index]
            )
            self._repack_tabs()
        for app in self.sessions.values():
            app.parent.pack_forget()
            app.parent.place_forget()
        for divider in self._dividers:
            divider.destroy()
        self._dividers.clear()

        visible = self._visible_tabs()
        if not visible:
            return
        self._position_sessions(visible)
        mode = self._effective_layout(len(visible))
        if mode in ("2 Side", "3", "4"):
            self._make_divider("x")
        if mode in ("2 Stack", "3", "4"):
            self._make_divider("y", right_only=(mode == "3"))

    def _effective_layout(self, count):
        if count <= 1:
            return "1"
        requested = self._layout_mode.get()
        if count == 2:
            return "2 Stack" if requested == "2 Stack" else "2 Side"
        if count == 3:
            return "3"
        return "4"

    def _position_sessions(self, visible=None):
        visible = visible or self._visible_tabs()
        mode = self._effective_layout(len(visible))
        x, y, gap = self._split_x, self._split_y, 3

        def place(index, **kwargs):
            if index < len(visible):
                self.sessions[visible[index]].parent.place(**kwargs)

        if mode == "1":
            place(0, x=0, y=0, relwidth=1, relheight=1)
        elif mode == "2 Side":
            place(0, x=0, y=0, relwidth=x, width=-gap, relheight=1)
            place(1, relx=x, x=gap, y=0, relwidth=1-x, width=-gap, relheight=1)
        elif mode == "2 Stack":
            place(0, x=0, y=0, relwidth=1, relheight=y, height=-gap)
            place(1, x=0, rely=y, y=gap, relwidth=1, relheight=1-y, height=-gap)
        elif mode == "3":
            place(0, x=0, y=0, relwidth=x, width=-gap, relheight=1)
            place(1, relx=x, x=gap, y=0, relwidth=1-x, width=-gap,
                  relheight=y, height=-gap)
            place(2, relx=x, x=gap, rely=y, y=gap, relwidth=1-x, width=-gap,
                  relheight=1-y, height=-gap)
        else:
            place(0, x=0, y=0, relwidth=x, width=-gap, relheight=y, height=-gap)
            place(1, relx=x, x=gap, y=0, relwidth=1-x, width=-gap,
                  relheight=y, height=-gap)
            place(2, x=0, rely=y, y=gap, relwidth=x, width=-gap,
                  relheight=1-y, height=-gap)
            place(3, relx=x, x=gap, rely=y, y=gap, relwidth=1-x, width=-gap,
                  relheight=1-y, height=-gap)

    def _make_divider(self, axis, right_only=False):
        cursor = "sb_h_double_arrow" if axis == "x" else "sb_v_double_arrow"
        divider = tk.Frame(self.content_host, bg=self._tab_muted, cursor=cursor)
        if axis == "x":
            divider.place(relx=self._split_x, x=-3, y=0, width=6, relheight=1)
        elif right_only:
            divider.place(relx=self._split_x, x=3, rely=self._split_y, y=-3,
                          relwidth=1-self._split_x, width=-6, height=6)
        else:
            divider.place(x=0, rely=self._split_y, y=-3, relwidth=1, height=6)
        divider.bind("<B1-Motion>", lambda event, a=axis: self._resize_layout(a, event))
        divider._split_axis = axis
        divider._right_only = right_only
        divider.lift()
        self._dividers.append(divider)

    def _resize_layout(self, axis, event):
        width = max(1, self.content_host.winfo_width())
        height = max(1, self.content_host.winfo_height())
        if axis == "x":
            value = (event.x_root - self.content_host.winfo_rootx()) / width
            self._split_x = min(0.8, max(0.2, value))
        else:
            value = (event.y_root - self.content_host.winfo_rooty()) / height
            self._split_y = min(0.8, max(0.2, value))
        self._position_sessions()
        for divider in self._dividers:
            if divider._split_axis == "x":
                divider.place_configure(relx=self._split_x)
            elif divider._right_only:
                divider.place_configure(
                    relx=self._split_x, rely=self._split_y,
                    relwidth=1-self._split_x,
                )
            else:
                divider.place_configure(rely=self._split_y)

    def _show_tab_menu(self, event, tab_id):
        menu = tk.Menu(self.root, tearoff=False)
        menu.add_command(label="Move earlier", command=lambda: self._move_tab(tab_id, -1))
        menu.add_command(label="Move later", command=lambda: self._move_tab(tab_id, 1))
        menu.tk_popup(event.x_root, event.y_root)

    def _move_tab(self, tab_id, delta):
        index = self.tab_order.index(tab_id)
        target = min(len(self.tab_order) - 1, max(0, index + delta))
        if target == index:
            return
        self.tab_order[index], self.tab_order[target] = self.tab_order[target], self.tab_order[index]
        self._repack_tabs()
        self._layout_sessions()

    def _repack_tabs(self):
        for tab_id in self.tab_order:
            self.tab_buttons[tab_id].pack_forget()
            self.tab_buttons[tab_id].pack(side=tk.LEFT, padx=(3, 0), pady=(3, 0))

    def _paint_tab(self, tab_id, hovered=False):
        tab = self.tab_buttons.get(tab_id)
        if not tab:
            return
        accent = self.tab_colors[tab_id]
        selected = self.selected_tab_id == tab_id
        color = self._tab_hover if hovered or selected else self._tab_bg
        tab.itemconfigure("tab_bg", fill=color)
        tab.itemconfigure("active_line", fill=accent if selected else color)
        tab.itemconfigure("active_dot", fill=accent)
        tab.itemconfigure("title", fill=self._tab_text)
        tab.itemconfigure("close", fill=UI_DANGER if hovered else self._tab_muted)

    def close_current_tab(self):
        return self.close_tab(self.selected_tab_id)

    def close_tab(self, tab_id):
        was_selected = tab_id == self.selected_tab_id
        app = self.sessions.pop(tab_id, None)
        tab = self.tab_buttons.pop(tab_id, None)
        self.tab_colors.pop(tab_id, None)
        if tab_id in self.tab_order:
            self.tab_order.remove(tab_id)
        if tab:
            tab.destroy()
        if app:
            app.close()
            app.parent.destroy()
        if not self.sessions:
            self.selected_tab_id = None
            self.root.title("Simple SSH Client")
            self.btn_disconnect.configure(state="disabled")
            self.empty_label.place(relx=0.5, rely=0.5, anchor=tk.CENTER)
        elif was_selected:
            self.select_tab(self.tab_order[0])
        else:
            self._layout_sessions()
            self._tab_changed()
        return "break"

    def close_all(self):
        for app in list(self.sessions.values()):
            app.close()
        self.sessions.clear()
        self.tab_order.clear()
        self.root.destroy()


def main():
    try:
        import paramiko  # noqa: F401
    except ImportError:
        import sys
        print("paramiko is not installed.\nRun:  pip install paramiko")
        sys.exit(1)

    # Disable customtkinter's built-in Windows titlebar recolour on every
    # window: it withdraws + re-enters the event loop + restores via a delayed
    # `after`, which can leave a window hidden ("frozen") on a runtime theme
    # switch. We drive the titlebar colour ourselves via _set_titlebar_dark.
    ctk.CTk._deactivate_windows_window_header_manipulation = True
    ctk.CTkToplevel._deactivate_windows_window_header_manipulation = True

    theme = _load_settings().get("theme", "system")
    ctk.set_appearance_mode(theme)
    ctk.set_default_color_theme("dark-blue")

    root = ctk.CTk()
    root.title("Simple SSH Client")
    root.geometry("1280x720")
    root.minsize(900, 500)
    try:
        root.iconbitmap(default="")
    except Exception:
        pass
    _set_titlebar_dark(root, ctk.get_appearance_mode() == "Dark")
    TabbedSSHApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
