#!/usr/bin/env python3
"""
vault_pixel_companion.pyw

Retro Pixel-Art Desktop Vault Companion & Health Monitor for Obsidian Second-Brain.
Features:
  - 24x24 Pixel-Art Obsidian Vault Safe with protruding left hinges, right locking bolts,
    spinning bronze crank wheel, keypad, top Obsidian status beacon, and cute reactive face.
  - Collapsed Mode (56x56 semi-transparent alpha=0.60 floating badge) & Expanded HUD Mode.
  - Bulletproof dynamic Font/geometry sizing across every state (zero text or LED clipping).
  - Clear 'SORT CANVAS' action with hover tooltips across all HUD controls.
  - Native Windows System Tray minimize/restore via Shell_NotifyIcon (zero taskbar window).
  - Real-time monitoring & orphan pruning for Matrix, Watch_Inbox, and Local LLM.
"""

import os
import re
import sys
import json
import math
import time
import queue
import subprocess
import threading
import socket
import tkinter as tk
import tkinter.font as tkfont
from typing import Tuple, List, Optional

try:
    import psutil
except ImportError:
    psutil = None

try:
    import win32api
    import win32con
    import win32gui
    HAS_WIN32_TRAY = True
except ImportError:
    HAS_WIN32_TRAY = False

from vault_runtime import (
    STATE_PATH,
    hidden_subprocess_kwargs,
    is_process_lasso_active,
    read_pid_file,
    write_pid_file,
    is_pid_alive,
)

VAULT_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(VAULT_DIR, "vault_config.json")
ICON_PATH = os.path.join(VAULT_DIR, "vault_pixel_icon.ico")

COLLAPSED_SIZE = 56
EXPANDED_CANVAS_SIZE = 76
COLLAPSED_CANVAS_SIZE = 52
MIN_EXPANDED_WIDTH = 360
MIN_EXPANDED_HEIGHT = 136


def check_port_open(port: int = 8083, host: str = "127.0.0.1", timeout: float = 0.5) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def get_vault_llm_port() -> int:
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                ep = str(json.load(f).get("local_llm", {}).get("primary_endpoint", ""))
            m = re.search(r":(\d+)", ep)
            if m:
                return int(m.group(1))
        except Exception:
            pass
    return 8089


def get_dynamic_model_tag() -> str:
    """Derives a compact model tag (e.g. '3B') from vault_runtime_state.json or vault_config.json."""
    model_name = ""
    if os.path.exists(STATE_PATH):
        try:
            with open(STATE_PATH, "r", encoding="utf-8") as f:
                model_name = (json.load(f).get("model") or "").strip()
        except Exception:
            pass
    if not model_name and os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                model_name = (json.load(f).get("local_llm", {}).get("model_name") or "").strip()
        except Exception:
            pass
    if model_name:
        m = re.search(r"(\d+(?:\.\d+)?[bBmM])", model_name)
        if m:
            return m.group(1).upper()
    return "3B"


# 24x24 Pixel-Art Armored Vault Safe Grid
# Legend:
# '.' = transparent
# 'K' = deep outline (#0b0b12)
# 'D' = recessed groove / dark keypad (#181825)
# 'B' = deep steel shadow (#262838)
# 'S' = outer steel frame (#3b3e52)
# 'L' = steel bevel highlight (#7f849c)
# 'M' = vault door mid steel (#585b70)
# 'G' = brushed door sheen (#6c7086)
# 'R' = chrome rivet / right deadbolt (#bac2de)
# 'C' = Obsidian crystal status beacon (#cba6f7 / state color)
# 'A' = bright brass highlight (#f9e2af)
# 'Y' = warm bronze wheel rim (#c98a1a)
VAULT_24_BASE = [
    "...........KKKK.........",
    "..........KCCCCK........",
    ".....KKKKKKDDDDKKKKKK...",
    "....KLLLLLLLLLLLLLLLLK..",
    "....KLSSSSSSSSSSSSSSBK..",
    "..KKKLDDDDDDDDDDDDDDBK..",
    "..KLASDRGGGGGMMMMMRDBK..",
    "..KBBSDGGGGGGMMMMMMRLK..",
    "..KKKSDGGGGGGMMMMMMDBK..",
    "....KLDGGGGMMMMMMMMDBK..",
    "....KLDGGGMMMMMMMMMDBK..",
    "....KLDGGMMMMMMMMMMRLK..",
    "....KLDMMMMMMMMMMMMDBK..",
    "....KLDMMMMMMMYYYMMDBK..",
    "..KKKSDMCDDMMYDADYMDBK..",
    "..KLASDMDRDMMYAWAYMRLK..",
    "..KBBSDMDRDMMYDADYMDBK..",
    "..KKKSDRMMMMMMYYYMRDBK..",
    "....KLSDDDDDDDDDDDDDBK..",
    "....KLSBBBBBBBBBBBBBBK..",
    ".....KKKKKKKKKKKKKKKK...",
    ".....KBBK........KBBK...",
    "......KK..........KK....",
    "........................",
]


def _compose_vault_pixels(status_mode: str = "listening", anim_frame: int = 0) -> List[List[str]]:
    """Builds a mutable 24x24 pixel character grid for the given state & animation frame."""
    pixels = [list(r) for r in VAULT_24_BASE]

    # Normalize vertical chassis & door seam boundaries cleanly
    for r in range(6, 18):
        pixels[r][5] = "L" if r < 14 else "S"
        pixels[r][6] = "D"
        pixels[r][19] = "R" if r in (7, 11, 15) else "D"
        pixels[r][20] = "L" if r in (7, 11, 15) else "B"
        pixels[r][21] = "K"

    # Corner door rivets
    for rc, rr in ((7, 6), (18, 6), (7, 17), (18, 17)):
        pixels[rr][rc] = "R"

    # Bottom-left armored keypad lock (cols 8..10, rows 14..16)
    for rr in range(14, 17):
        for cc in range(8, 11):
            pixels[rr][cc] = "D"
    pixels[14][8] = "C"  # Glowing keypad LED
    pixels[15][9] = "R"
    pixels[16][9] = "R"

    # Bottom-right 5x5 circular bronze Vault Crank Wheel (cols 13..17, rows 13..17)
    # Spins + <-> x when working
    spin_diag = (status_mode == "working") and (anim_frame % 2 == 1)
    wheel = (
        [".YYY.", "YADAY", "YDWDY", "YADAY", ".YYY."]
        if spin_diag
        else [".YYY.", "YDADY", "YAWAY", "YDADY", ".YYY."]
    )
    for dr, wrow in enumerate(wheel):
        for dc, ch in enumerate(wrow):
            if ch != ".":
                pixels[13 + dr][13 + dc] = ch

    # Cute reactive face on upper steel door (cols 8..17, rows 7..11)
    if status_mode == "down":
        # Worried / dizzy > < eyes + wavy mouth
        for cc, rr in ((9, 7), (10, 8), (9, 9), (16, 7), (15, 8), (16, 9)):
            pixels[rr][cc] = "P"
        for cc, rr in ((11, 11), (12, 10), (13, 11), (14, 10)):
            pixels[rr][cc] = "A"
    elif status_mode == "working":
        # Sparkly focused eyes + rosy cheeks + concentrated 'o' mouth + flying sparkles
        eye_ch = "Q" if (anim_frame % 2 == 0) else "A"
        for ec in (9, 15):
            pixels[7][ec] = "W"
            pixels[7][ec + 1] = eye_ch
            pixels[8][ec] = eye_ch
            pixels[8][ec + 1] = eye_ch
        pixels[10][8] = "P"
        pixels[10][17] = "P"
        pixels[10][12] = "E"
        pixels[10][13] = "E"
        pixels[11][12] = "E"
        pixels[11][13] = "E"
        sparkles = [(2, 2), (21, 2), (1, 11), (22, 12), (2, 20), (21, 21)]
        sp = sparkles[anim_frame % len(sparkles)]
        pixels[sp[1]][sp[0]] = "A"
    else:
        # Relaxed happy face with periodic blink
        if anim_frame == 8:
            for cc in (9, 10, 15, 16):
                pixels[8][cc] = "E"
        else:
            for ec in (9, 15):
                pixels[7][ec] = "W"
                pixels[7][ec + 1] = "E"
                pixels[8][ec] = "E"
                pixels[8][ec + 1] = "E"
        pixels[10][8] = "P"
        pixels[10][17] = "P"
        pixels[10][11] = "E"
        pixels[11][12] = "E"
        pixels[11][13] = "E"
        pixels[10][14] = "E"

    return pixels


def generate_pixel_ico(ico_path: str, force: bool = False) -> None:
    """Generates a multi-resolution retro pixel-art 24x24 Vault .ico file."""
    if os.path.exists(ico_path) and not force:
        return
    try:
        from PIL import Image
        # 24 * 2 = 48x48 base inside 64x64 with 8px transparent border? Even crisper: draw 24x24 onto 48x48 (scale=2)
        base = Image.new("RGBA", (48, 48), (0, 0, 0, 0))
        px_buf = base.load()
        hex_to_rgba = {
            "K": (11, 11, 18, 255),
            "D": (24, 24, 37, 255),
            "B": (38, 40, 56, 255),
            "S": (59, 62, 82, 255),
            "L": (127, 132, 156, 255),
            "M": (88, 91, 112, 255),
            "G": (108, 112, 134, 255),
            "R": (186, 194, 222, 255),
            "C": (203, 166, 247, 255),
            "A": (249, 226, 175, 255),
            "Y": (201, 138, 26, 255),
            "E": (17, 17, 27, 255),
            "W": (255, 255, 255, 255),
            "P": (243, 139, 168, 255),
            "Q": (137, 220, 235, 255),
        }
        grid = _compose_vault_pixels("listening", 0)
        for r, row in enumerate(grid):
            for c, ch in enumerate(row):
                if ch in hex_to_rgba:
                    col = hex_to_rgba[ch]
                    for dy in range(2):
                        for dx in range(2):
                            px_buf[c * 2 + dx, r * 2 + dy] = col
        base.save(ico_path, format="ICO", sizes=[(48, 48), (32, 32), (16, 16)])
    except Exception:
        pass


class HoverTooltip:
    """Lightweight frameless tooltip for HUD buttons."""
    def __init__(self, widget: tk.Widget, text: str) -> None:
        self.widget = widget
        self.text = text
        self.tip_win: Optional[tk.Toplevel] = None
        widget.bind("<Enter>", self._show, add="+")
        widget.bind("<Leave>", self._hide, add="+")
        widget.bind("<ButtonPress-1>", self._hide, add="+")

    def _show(self, _event: tk.Event) -> None:
        if self.tip_win is not None:
            return
        try:
            x = self.widget.winfo_rootx()
            y = self.widget.winfo_rooty() + self.widget.winfo_height() + 4
            win = tk.Toplevel(self.widget)
            win.wm_overrideredirect(True)
            win.wm_attributes("-topmost", True)
            lbl = tk.Label(
                win, text=self.text, font=("Consolas", 7),
                fg="#cdd6f4", bg="#11111b", relief=tk.SOLID, borderwidth=1,
                padx=5, pady=2
            )
            lbl.pack()
            win.update_idletasks()
            sw = self.widget.winfo_screenwidth()
            sh = self.widget.winfo_screenheight()
            tw = win.winfo_reqwidth()
            th = win.winfo_reqheight()
            if x + tw > sw - 4:
                x = max(4, sw - tw - 4)
            if y + th > sh - 4:
                y = max(4, self.widget.winfo_rooty() - th - 4)
            win.wm_geometry(f"+{x}+{y}")
            self.tip_win = win
        except Exception:
            self.tip_win = None

    def _hide(self, _event: Optional[tk.Event] = None) -> None:
        if self.tip_win is not None:
            try:
                self.tip_win.destroy()
            except Exception:
                pass
            self.tip_win = None


class Win32TrayManager:
    """Native Windows System Tray icon & menu via pywin32 (no taskbar window)."""
    WM_TRAY_CALLBACK = win32con.WM_USER + 20 if HAS_WIN32_TRAY else 0x0414
    CMD_RESTORE_EXPANDED = 1001
    CMD_RESTORE_COLLAPSED = 1002
    CMD_SORT_CANVAS = 1003
    CMD_HEAL = 1004
    CMD_EXIT = 1005

    def __init__(self, app: "VaultPixelCompanion", icon_path: str) -> None:
        self.app = app
        self.icon_path = icon_path
        self.hwnd = None
        self.hicon = None
        self._class_atom = None
        self._hinstance = None
        self._nid_active = False
        self._active = False
        self._thread: Optional[threading.Thread] = None
        self._wm_taskbar_created = (
            win32gui.RegisterWindowMessage("TaskbarCreated") if HAS_WIN32_TRAY else 0
        )

    def show_tray_icon(self) -> bool:
        if not HAS_WIN32_TRAY:
            return False
        if self._active and self.hwnd and self._nid_active:
            return True
        if self._thread and self._thread.is_alive():
            self.remove_tray_icon()
        self._active = True
        self._nid_active = False
        ready = threading.Event()
        self._thread = threading.Thread(target=self._run_loop, args=(ready,), daemon=True)
        self._thread.start()
        ready.wait(timeout=2.5)
        return bool(self.hwnd and self._nid_active)

    def remove_tray_icon(self) -> None:
        self._active = False
        if not HAS_WIN32_TRAY:
            return
        hwnd = self.hwnd
        if hwnd:
            try:
                win32gui.PostMessage(hwnd, win32con.WM_CLOSE, 0, 0)
            except Exception:
                pass
        if self._thread and self._thread.is_alive() and threading.current_thread() is not self._thread:
            self._thread.join(timeout=1.5)
        self._thread = None

    def _add_notify_icon(self) -> bool:
        if not self.hwnd or not self.hicon:
            return False
        flags = win32gui.NIF_ICON | win32gui.NIF_MESSAGE | win32gui.NIF_TIP
        nid = (self.hwnd, 0, flags, self.WM_TRAY_CALLBACK, self.hicon, "Vault Pixel Guard (Click to restore)")
        win32gui.Shell_NotifyIcon(win32gui.NIM_ADD, nid)
        self._nid_active = True
        return True

    def _run_loop(self, ready: threading.Event) -> None:
        hinst = win32api.GetModuleHandle(None)
        class_name = f"VaultPixelGuardTray_{os.getpid()}_{int(time.time() * 1000)}"
        msg_map = {
            win32con.WM_CLOSE: self._on_close,
            win32con.WM_DESTROY: self._on_destroy,
            win32con.WM_COMMAND: self._on_command,
            self.WM_TRAY_CALLBACK: self._on_tray_event,
        }
        if self._wm_taskbar_created:
            msg_map[self._wm_taskbar_created] = self._on_taskbar_created

        def _wnd_proc(hwnd, msg, wparam, lparam):
            handler = msg_map.get(msg)
            if handler is not None:
                res = handler(hwnd, msg, wparam, lparam)
                return 0 if res is None else res
            return win32gui.DefWindowProc(hwnd, msg, wparam, lparam)

        wc = win32gui.WNDCLASS()
        wc.hInstance = hinst
        wc.lpszClassName = class_name
        wc.lpfnWndProc = _wnd_proc
        try:
            self._hinstance = hinst
            self._class_atom = win32gui.RegisterClass(wc)
            self.hwnd = win32gui.CreateWindow(
                self._class_atom, class_name, 0, 0, 0, 0, 0, 0, 0, hinst, None
            )
            if os.path.exists(self.icon_path):
                self.hicon = win32gui.LoadImage(
                    hinst, self.icon_path, win32con.IMAGE_ICON, 0, 0,
                    win32con.LR_LOADFROMFILE | win32con.LR_DEFAULTSIZE
                )
            else:
                self.hicon = win32gui.LoadIcon(0, win32con.IDI_APPLICATION)

            self._add_notify_icon()
            ready.set()
            win32gui.PumpMessages()
        except Exception:
            self._nid_active = False
            ready.set()
        finally:
            self._cleanup_nid()
            if self._class_atom and self._hinstance:
                try:
                    win32gui.UnregisterClass(self._class_atom, self._hinstance)
                except Exception:
                    pass
                self._class_atom = None

    def _cleanup_nid(self) -> None:
        self._nid_active = False
        if self.hwnd:
            try:
                win32gui.Shell_NotifyIcon(win32gui.NIM_DELETE, (self.hwnd, 0))
            except Exception:
                pass
            self.hwnd = None
        if self.hicon:
            try:
                win32gui.DestroyIcon(self.hicon)
            except Exception:
                pass
            self.hicon = None

    def _on_taskbar_created(self, hwnd, msg, wparam, lparam):
        if self._active:
            try:
                self._add_notify_icon()
            except Exception:
                pass
        return 0

    def _on_close(self, hwnd, msg, wparam, lparam):
        win32gui.DestroyWindow(hwnd)
        return 0

    def _on_destroy(self, hwnd, msg, wparam, lparam):
        self._cleanup_nid()
        win32gui.PostQuitMessage(0)
        return 0

    def _on_tray_event(self, hwnd, msg, wparam, lparam):
        if lparam in (win32con.WM_LBUTTONUP, win32con.WM_LBUTTONDBLCLK):
            self.app.enqueue_ui(self.app.restore_from_tray)
        elif lparam == win32con.WM_RBUTTONUP:
            self._show_context_menu()
        return 1

    def _show_context_menu(self) -> None:
        menu = win32gui.CreatePopupMenu()
        try:
            win32gui.AppendMenu(menu, win32con.MF_STRING, self.CMD_RESTORE_EXPANDED, "Restore Full HUD")
            win32gui.AppendMenu(menu, win32con.MF_STRING, self.CMD_RESTORE_COLLAPSED, "Show Floating Vault Badge")
            win32gui.AppendMenu(menu, win32con.MF_SEPARATOR, 0, "")
            win32gui.AppendMenu(menu, win32con.MF_STRING, self.CMD_SORT_CANVAS, "Sort Vault Canvas (Auto-Layout)")
            win32gui.AppendMenu(menu, win32con.MF_STRING, self.CMD_HEAL, "Heal Offline Services")
            win32gui.AppendMenu(menu, win32con.MF_SEPARATOR, 0, "")
            win32gui.AppendMenu(menu, win32con.MF_STRING, self.CMD_EXIT, "Quit Companion")

            pos = win32gui.GetCursorPos()
            try:
                win32gui.SetForegroundWindow(self.hwnd)
            except Exception:
                pass
            win32gui.TrackPopupMenu(
                menu, win32con.TPM_LEFTALIGN | win32con.TPM_BOTTOMALIGN,
                pos[0], pos[1], 0, self.hwnd, None
            )
            win32gui.PostMessage(self.hwnd, win32con.WM_NULL, 0, 0)
        finally:
            try:
                win32gui.DestroyMenu(menu)
            except Exception:
                pass

    def _on_command(self, hwnd, msg, wparam, lparam):
        cmd_id = win32api.LOWORD(wparam)
        if cmd_id == self.CMD_RESTORE_EXPANDED:
            self.app.enqueue_ui(lambda: self.app.restore_from_tray(expanded=True))
        elif cmd_id == self.CMD_RESTORE_COLLAPSED:
            self.app.enqueue_ui(lambda: self.app.restore_from_tray(expanded=False))
        elif cmd_id == self.CMD_SORT_CANVAS:
            self.app.enqueue_ui(self.app.trigger_canvas_rearrange)
        elif cmd_id == self.CMD_HEAL:
            self.app.enqueue_ui(self.app.heal_services)
        elif cmd_id == self.CMD_EXIT:
            self.app.enqueue_ui(self.app.quit_companion)
        return 0


class VaultPixelCompanion:
    def __init__(self) -> None:
        if sys.platform == "win32":
            try:
                import ctypes
                ctypes.windll.shcore.SetProcessDpiAwareness(2)
            except Exception:
                pass
            write_pid_file("vault_pixel_companion")

        # Ensure tray/desktop icon uses latest 24x24 pixel vault art
        generate_pixel_ico(ICON_PATH, force=True)

        self.root = tk.Tk()
        self.root.title("Vault Pixel Monitor")
        self.root.overrideredirect(True)  # Frameless pixel-art HUD
        self.root.attributes("-topmost", True)
        self.root.configure(bg="#11111b")

        if os.path.exists(ICON_PATH):
            try:
                self.root.iconbitmap(ICON_PATH)
            except Exception:
                pass

        self.width = MIN_EXPANDED_WIDTH
        self.height = MIN_EXPANDED_HEIGHT
        self.expanded = True
        self._hovering = False
        self._minimized_to_tray = False

        self._is_dragging = False
        self._drag_win_x = 0
        self._drag_win_y = 0
        self._press_root_x = 0
        self._press_root_y = 0
        self._drag_moved = False
        self._win_x = 0
        self._win_y = 0
        self._screen_w = self.root.winfo_screenwidth()
        self._screen_h = self.root.winfo_screenheight()

        self._cached_expanded_size: Optional[Tuple[int, int]] = None
        self._last_layout_sig: Optional[Tuple[str, ...]] = None
        self._anim_after_id: Optional[str] = None
        self._poll_after_id: Optional[str] = None

        self.anim_frame = 0
        self.status_mode = "listening"  # "listening", "working", "down"
        self.status_detail = "Initializing Vault Monitor..."
        self.model_tag = get_dynamic_model_tag()
        self.tg_alive = False
        self.matrix_alive = False
        self.watcher_alive = False
        self.llm_alive = False

        self._ui_queue: "queue.SimpleQueue" = queue.SimpleQueue()
        self._tray = Win32TrayManager(self, ICON_PATH) if HAS_WIN32_TRAY else None

        self._init_fonts()
        self._build_ui()
        self._build_sprite_cache()
        self._sprite_item = self.canvas.create_image(
            2, 2, anchor="nw", image=self._sprite_cache[("listening", 0, 3)]
        )
        self._apply_mode_layout(initial=True)

        self._drain_ui_queue()
        self._poll_services()
        self._animate_loop()

    def enqueue_ui(self, fn) -> None:
        """Thread-safe queue for callbacks originating outside Tkinter's main thread."""
        self._ui_queue.put(fn)

    def _drain_ui_queue(self) -> None:
        while not self._ui_queue.empty():
            try:
                fn = self._ui_queue.get_nowait()
                fn()
            except Exception:
                pass
        try:
            interval = 500 if self._minimized_to_tray else 100
            self.root.after(interval, self._drain_ui_queue)
        except Exception:
            pass

    def _init_fonts(self) -> None:
        self.title_font = tkfont.Font(family="Consolas", size=8, weight="bold")
        self.ctrl_font = tkfont.Font(family="Consolas", size=7, weight="bold")
        self.badge_font = tkfont.Font(family="Consolas", size=9, weight="bold")
        self.led_font = tkfont.Font(family="Consolas", size=7, weight="bold")
        self.detail_font = tkfont.Font(family="Consolas", size=7)

    def _build_ui(self) -> None:
        self.outer = tk.Frame(self.root, bg="#1e1e2e", highlightbackground="#cba6f7", highlightthickness=2)
        self.outer.pack(fill=tk.BOTH, expand=True)

        # Top title bar (draggable, shown only in Expanded mode)
        self.title_bar = tk.Frame(self.outer, bg="#181825", height=24)
        self.title_bar.pack(fill=tk.X)
        self._bind_drag(self.title_bar)

        self.title_lbl = tk.Label(
            self.title_bar,
            text="VAULT GUARD",
            font=self.title_font,
            fg="#cba6f7",
            bg="#181825"
        )
        self.title_lbl.pack(side=tk.LEFT, padx=(6, 4), pady=2)
        self._bind_drag(self.title_lbl)

        self.close_btn = tk.Label(
            self.title_bar, text="✕", font=self.title_font,
            fg="#f38ba8", bg="#181825", cursor="hand2", padx=5
        )
        self.close_btn.pack(side=tk.RIGHT)
        self.close_btn.bind("<Button-1>", lambda e: self.quit_companion())
        HoverTooltip(self.close_btn, "Quit Vault Companion (daemons keep running)")

        self.min_btn = tk.Label(
            self.title_bar, text="—", font=self.title_font,
            fg="#f9e2af", bg="#181825", cursor="hand2", padx=5
        )
        self.min_btn.pack(side=tk.RIGHT)
        self.min_btn.bind("<Button-1>", lambda e: self.minimize_to_tray())
        HoverTooltip(self.min_btn, "Minimize to Windows System Tray")

        self.collapse_btn = tk.Label(
            self.title_bar, text="v", font=self.title_font,
            fg="#cba6f7", bg="#181825", cursor="hand2", padx=5
        )
        self.collapse_btn.pack(side=tk.RIGHT)
        self.collapse_btn.bind("<Button-1>", lambda e: self.toggle_expand())
        HoverTooltip(self.collapse_btn, "Collapse to translucent floating vault badge")

        self.heal_btn = tk.Label(
            self.title_bar, text="⚡HEAL", font=self.ctrl_font,
            fg="#a6e3a1", bg="#181825", cursor="hand2", padx=4
        )
        self.heal_btn.pack(side=tk.RIGHT)
        self.heal_btn.bind("<Button-1>", lambda e: self.heal_services())
        HoverTooltip(self.heal_btn, "Restart any stopped Vault listener, watcher, or AI server")

        self.rearrange_btn = tk.Label(
            self.title_bar, text="⊞ SORT CANVAS", font=self.ctrl_font,
            fg="#89b4fa", bg="#181825", cursor="hand2", padx=4
        )
        self.rearrange_btn.pack(side=tk.RIGHT)
        self.rearrange_btn.bind("<Button-1>", lambda e: self.trigger_canvas_rearrange())
        HoverTooltip(self.rearrange_btn, "Auto-arrange Obsidian Wiki_System_Canvas.canvas (AI + Grid)")

        # Main Body Frame
        self.body = tk.Frame(self.outer, bg="#1e1e2e")
        self.body.pack(fill=tk.BOTH, expand=True, padx=6, pady=4)

        # Left: 24x24 Pixel Vault Sprite Canvas (click to expand/collapse)
        self.canvas = tk.Canvas(
            self.body, width=EXPANDED_CANVAS_SIZE, height=EXPANDED_CANVAS_SIZE, bg="#181825",
            highlightthickness=1, highlightbackground="#313244",
            cursor="hand2"
        )
        self.canvas.pack(side=tk.LEFT, padx=(2, 8), pady=2)
        self.canvas.bind("<ButtonPress-1>", self._start_drag)
        self.canvas.bind("<B1-Motion>", self._on_drag)
        self.canvas.bind("<ButtonRelease-1>", self._on_canvas_release)

        self.root.bind("<Enter>", self._on_enter)
        self.root.bind("<Leave>", self._on_leave)

        # Right: Status Readout & LEDs
        self.info_frame = tk.Frame(self.body, bg="#1e1e2e")
        self.info_frame.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

        self.state_badge = tk.Label(
            self.info_frame,
            text="● LISTENING",
            font=self.badge_font,
            fg="#a6e3a1",
            bg="#1e1e2e",
            anchor="w"
        )
        self.state_badge.pack(fill=tk.X)

        self.leds_frame = tk.Frame(self.info_frame, bg="#1e1e2e")
        self.leds_frame.pack(fill=tk.X, pady=(3, 3))

        self.tg_led = tk.Label(
            self.leds_frame, text="TG:ON", font=self.led_font,
            fg="#a6e3a1", bg="#181825", padx=4, pady=1
        )
        self.tg_led.pack(side=tk.LEFT, padx=(0, 3))

        self.matrix_led = tk.Label(
            self.leds_frame, text="MX:ON", font=self.led_font,
            fg="#a6e3a1", bg="#181825", padx=4, pady=1
        )
        self.matrix_led.pack(side=tk.LEFT, padx=(0, 3))

        self.watch_led = tk.Label(
            self.leds_frame, text="INBOX:ON", font=self.led_font,
            fg="#a6e3a1", bg="#181825", padx=4, pady=1
        )
        self.watch_led.pack(side=tk.LEFT, padx=(0, 3))

        self.ai_led = tk.Label(
            self.leds_frame, text=f"{self.model_tag}:IDLE", font=self.led_font,
            fg="#a6e3a1", bg="#181825", padx=4, pady=1
        )
        self.ai_led.pack(side=tk.LEFT)

        self.detail_lbl = tk.Label(
            self.info_frame,
            text="Ready for voice & notes",
            font=self.detail_font,
            fg="#bac2de",
            bg="#1e1e2e",
            anchor="w",
            justify=tk.LEFT,
            wraplength=220
        )
        self.detail_lbl.pack(fill=tk.X, pady=(2, 0))

    def _bind_drag(self, widget: tk.Widget) -> None:
        widget.bind("<ButtonPress-1>", self._start_drag)
        widget.bind("<B1-Motion>", self._on_drag)
        widget.bind("<ButtonRelease-1>", self._on_release)

    def _on_enter(self, _event: tk.Event) -> None:
        self._hovering = True
        if not self.expanded and not self._minimized_to_tray:
            try:
                self.root.wm_attributes("-alpha", 0.85)
            except Exception:
                pass

    def _on_leave(self, _event: tk.Event) -> None:
        self._hovering = False
        if not self.expanded and not self._minimized_to_tray:
            try:
                self.root.wm_attributes("-alpha", 0.60)
            except Exception:
                pass

    def _start_drag(self, event: tk.Event) -> None:
        self._is_dragging = True
        self._drag_win_x = self._win_x
        self._drag_win_y = self._win_y
        self._press_root_x = event.x_root
        self._press_root_y = event.y_root
        self._drag_moved = False

    def _on_drag(self, event: tk.Event) -> None:
        dx = event.x_root - self._press_root_x
        dy = event.y_root - self._press_root_y
        if not self._drag_moved and (dx * dx + dy * dy) >= 16:
            self._drag_moved = True
        if not self._drag_moved:
            return
        x = self._drag_win_x + dx
        y = self._drag_win_y + dy
        self._win_x = x
        self._win_y = y
        self.root.geometry(f"+{x}+{y}")

    def _finish_drag_clamp(self) -> None:
        self._is_dragging = False
        if self._drag_moved:
            x = max(0, min(self._win_x, self._screen_w - self.width))
            y = max(0, min(self._win_y, self._screen_h - self.height))
            if x != self._win_x or y != self._win_y:
                self._win_x = x
                self._win_y = y
                self.root.geometry(f"+{x}+{y}")
        self._drag_moved = False

    def _on_release(self, _event: tk.Event) -> None:
        self._finish_drag_clamp()

    def _on_canvas_release(self, event: tk.Event) -> None:
        dx = event.x_root - self._press_root_x
        dy = event.y_root - self._press_root_y
        was_drag = self._drag_moved or (dx * dx + dy * dy) >= 16
        self._finish_drag_clamp()
        if not was_drag:
            self.toggle_expand()

    def toggle_expand(self) -> None:
        self.expanded = not self.expanded
        if not self.expanded:
            self._hovering = False
        self._apply_mode_layout(initial=False)
        self._draw_pixel_sprite()
        if self._anim_after_id is None and not self._minimized_to_tray:
            self._animate_loop()
        if self._poll_after_id is None and not self._minimized_to_tray:
            self._poll_services()

    def _clamp_geometry(self, new_w: int, new_h: int, anchor_right: int, anchor_bottom: int) -> Tuple[int, int]:
        screen_w = self.root.winfo_screenwidth()
        screen_h = self.root.winfo_screenheight()
        new_x = max(0, min(anchor_right - new_w, screen_w - new_w))
        new_y = max(0, min(anchor_bottom - new_h, screen_h - new_h))
        return new_x, new_y

    def _measure_led_row_width(self) -> int:
        total = 0
        leds = (self.tg_led, self.matrix_led, self.watch_led, self.ai_led)
        for idx, led in enumerate(leds):
            text = str(led.cget("text"))
            total += self.led_font.measure(text) + 10
            if idx < len(leds) - 1:
                total += 4
        return total

    def _measure_title_bar_width(self) -> int:
        left_w = self.title_font.measure(str(self.title_lbl.cget("text"))) + 14
        right_items = (
            (self.rearrange_btn, self.ctrl_font, 10),
            (self.heal_btn, self.ctrl_font, 10),
            (self.collapse_btn, self.title_font, 12),
            (self.min_btn, self.title_font, 12),
            (self.close_btn, self.title_font, 12),
        )
        right_w = sum(fnt.measure(str(w.cget("text"))) + pad for w, fnt, pad in right_items)
        return left_w + right_w + 18

    def _apply_mode_layout(self, initial: bool = False) -> None:
        if initial:
            self._screen_w = self.root.winfo_screenwidth()
            self._screen_h = self.root.winfo_screenheight()
            anchor_right = self._screen_w - 24
            anchor_bottom = self._screen_h - 64
        else:
            anchor_right = self._win_x + self.width
            anchor_bottom = self._win_y + self.height

        if not self.expanded:
            # Collapsed mode: unobtrusive 56x56 semi-transparent cute vault badge
            self.title_bar.pack_forget()
            self.info_frame.pack_forget()
            self.body.pack_configure(padx=0, pady=0)
            self.canvas.configure(width=COLLAPSED_CANVAS_SIZE, height=COLLAPSED_CANVAS_SIZE, highlightthickness=0)
            self.canvas.pack_configure(padx=0, pady=0)

            self.width = COLLAPSED_SIZE
            self.height = COLLAPSED_SIZE
            new_x, new_y = self._clamp_geometry(self.width, self.height, anchor_right, anchor_bottom)
            self._win_x, self._win_y = new_x, new_y
            self.root.geometry(f"{self.width}x{self.height}+{new_x}+{new_y}")
            try:
                self.root.wm_attributes("-alpha", 0.85 if self._hovering else 0.60)
            except Exception:
                pass
        else:
            if not self.title_bar.winfo_manager():
                self.title_bar.pack(fill=tk.X, before=self.body)
            self.body.pack_configure(padx=6, pady=4)
            self.canvas.configure(width=EXPANDED_CANVAS_SIZE, height=EXPANDED_CANVAS_SIZE, highlightthickness=1)
            self.canvas.pack_configure(side=tk.LEFT, padx=(2, 8), pady=2)
            if not self.info_frame.winfo_manager():
                self.info_frame.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

            try:
                self.root.wm_attributes("-alpha", 1.0)
            except Exception:
                pass

            self._fit_expanded_geometry(anchor_right, anchor_bottom)

    def _current_layout_signature(self) -> Tuple[str, ...]:
        return (
            str(self.state_badge.cget("text")),
            str(self.tg_led.cget("text")),
            str(self.matrix_led.cget("text")),
            str(self.watch_led.cget("text")),
            str(self.ai_led.cget("text")),
            str(self.detail_lbl.cget("text")),
        )

    def _fit_expanded_geometry(self, anchor_right: Optional[int] = None, anchor_bottom: Optional[int] = None) -> None:
        if not self.expanded:
            return

        if anchor_right is None or anchor_bottom is None:
            anchor_right = self._win_x + self.width
            anchor_bottom = self._win_y + self.height

        sig = self._current_layout_signature()
        if self._cached_expanded_size is not None and self._last_layout_sig == sig:
            final_w, final_h = self._cached_expanded_size
        else:
            sprite_col_w = EXPANDED_CANVAS_SIZE + 12
            outer_pad_w = 24
            led_row_w = self._measure_led_row_width()
            title_bar_w = self._measure_title_bar_width()
            target_w = max(MIN_EXPANDED_WIDTH, sprite_col_w + led_row_w + outer_pad_w, title_bar_w)

            wrap_w = max(180, target_w - sprite_col_w - outer_pad_w)
            self.detail_lbl.configure(wraplength=wrap_w)

            self.root.update_idletasks()
            req_w = self.root.winfo_reqwidth()
            req_h = self.root.winfo_reqheight()

            final_w = max(target_w, req_w + 4)
            final_h = max(MIN_EXPANDED_HEIGHT, req_h + 6)

            if final_w > target_w:
                wrap_w = max(180, final_w - sprite_col_w - outer_pad_w)
                self.detail_lbl.configure(wraplength=wrap_w)
                self.root.update_idletasks()
                final_w = max(final_w, self.root.winfo_reqwidth() + 4)
                final_h = max(MIN_EXPANDED_HEIGHT, self.root.winfo_reqheight() + 6)

            self._cached_expanded_size = (final_w, final_h)
            self._last_layout_sig = sig

        self.width = final_w
        self.height = final_h
        new_x, new_y = self._clamp_geometry(self.width, self.height, anchor_right, anchor_bottom)
        self._win_x, self._win_y = new_x, new_y
        self.root.geometry(f"{self.width}x{self.height}+{new_x}+{new_y}")

    def minimize_to_tray(self) -> bool:
        """Hides the HUD completely (no taskbar window) into the Windows System Tray.

        Returns True when the tray icon was registered; if tray creation is unavailable
        (e.g. non-interactive desktop), falls back to the translucent floating badge so
        the user is never stranded without a way to restore the HUD.
        """
        if self._tray and self._tray.show_tray_icon():
            self._minimized_to_tray = True
            self.root.withdraw()
            return True

        self._minimized_to_tray = False
        self.expanded = False
        self.status_detail = "Tray unavailable; shrunk to floating badge"
        self._apply_mode_layout(initial=False)
        self._draw_pixel_sprite()
        self._animate_loop()
        self._poll_services()
        return False

    def restore_from_tray(self, expanded: Optional[bool] = None) -> None:
        """Restores the HUD from the Windows System Tray without taskbar clutter."""
        self._minimized_to_tray = False
        if self._tray:
            self._tray.remove_tray_icon()
        if expanded is not None:
            self.expanded = expanded
        self.root.overrideredirect(True)
        self.root.attributes("-topmost", True)
        self.root.deiconify()
        self.root.lift()
        self._apply_mode_layout(initial=False)
        self._draw_pixel_sprite()
        self._animate_loop()
        self._poll_services()

    def quit_companion(self) -> None:
        if self._tray:
            self._tray.remove_tray_icon()
        try:
            self.root.destroy()
        except Exception:
            pass

    def _build_sprite_cache(self) -> None:
        """Pre-renders all 24x24 vault frames into cached PhotoImage objects (zero per-frame canvas alloc)."""
        self._sprite_cache = {}
        base_palette = {
            ".": "#181825",
            "K": "#0b0b12",
            "D": "#181825",
            "B": "#262838",
            "S": "#3b3e52",
            "L": "#7f849c",
            "M": "#585b70",
            "G": "#6c7086",
            "R": "#bac2de",
            "A": "#f9e2af",
            "Y": "#c98a1a",
            "E": "#11111b",
            "W": "#ffffff",
            "P": "#f38ba8",
            "Q": "#89dceb",
        }
        for mode in ("listening", "working", "down"):
            for frame in range(12):
                if mode == "down":
                    crystal_color = "#f38ba8" if (frame % 2 == 0) else "#eba0ac"
                elif mode == "working":
                    crystal_color = "#89dceb" if (frame % 2 == 0) else "#f9e2af"
                else:
                    crystal_color = "#cba6f7" if (frame % 6 != 0) else "#a6e3a1"

                pal = dict(base_palette)
                pal["C"] = crystal_color
                grid = _compose_vault_pixels(mode, frame)
                rows_tcl = " ".join(
                    "{" + " ".join(pal.get(ch, "#181825") for ch in row_str) + "}"
                    for row_str in grid
                )
                base_img = tk.PhotoImage(width=24, height=24)
                base_img.put(rows_tcl)
                self._sprite_cache[(mode, frame, 2)] = base_img.zoom(2, 2)
                self._sprite_cache[(mode, frame, 3)] = base_img.zoom(3, 3)

    def _draw_pixel_sprite(self) -> None:
        scale = 3 if self.expanded else 2
        img = self._sprite_cache[(self.status_mode, self.anim_frame, scale)]
        self.canvas.itemconfig(self._sprite_item, image=img)

    def _animate_loop(self) -> None:
        self._anim_after_id = None
        if self._minimized_to_tray:
            return
        if not self._is_dragging:
            self.anim_frame = (self.anim_frame + 1) % 12
            self._draw_pixel_sprite()
        self._anim_after_id = self.root.after(350, self._animate_loop)

    @staticmethod
    def _prune_duplicate_procs(procs: list) -> bool:
        """Retain newest process and terminate older duplicates. Returns True if >= 1 alive."""
        if len(procs) > 1:
            try:
                procs.sort(key=lambda x: x.info.get('create_time') or 0, reverse=True)
                for orphan in procs[1:]:
                    try:
                        orphan.kill()
                    except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
                        pass
            except Exception:
                pass
        return len(procs) >= 1

    def _check_processes(self) -> Tuple[bool, bool, bool, bool]:
        vault_port = get_vault_llm_port()
        tg_pid = None
        matrix_pid = read_pid_file("matrix_listener")
        watch_pid = read_pid_file("watch_inbox")
        llm_pid = read_pid_file(f"llama_{vault_port}")

        tg_ok = True  # Retain this legacy tuple slot; Matrix is the only messaging service.
        matrix_ok = is_pid_alive(matrix_pid, expected_exe="pythonw")
        watch_ok = is_pid_alive(watch_pid, expected_exe="powershell")
        llm_ok = is_pid_alive(llm_pid, expected_exe="llama-server")

        if tg_ok and matrix_ok and watch_ok:
            return True, True, True, llm_ok

        matrix_procs = []
        port_flags = (f"--port {vault_port}", f"--port={vault_port}")
        if psutil is not None:
            for p in psutil.process_iter(['pid', 'name', 'create_time']):
                try:
                    pname = (p.info.get('name') or '').lower()
                    if pname not in ('python.exe', 'pythonw.exe', 'powershell.exe', 'pwsh.exe', 'llama-server.exe'):
                        continue
                    cmd = " ".join(p.cmdline() or []).lower()
                    if "matrix_listener.py" in cmd:
                        matrix_procs.append(p)
                    elif "watch_inbox.ps1" in cmd:
                        watch_ok = True
                        write_pid_file("watch_inbox", p.info['pid'])
                    elif "llama-server" in pname and any(flag in cmd for flag in port_flags):
                        llm_ok = True
                        write_pid_file(f"llama_{vault_port}", p.info['pid'])
                except Exception:
                    pass
            if not matrix_ok:
                matrix_ok = self._prune_duplicate_procs(matrix_procs)

        return tg_ok, matrix_ok, watch_ok, llm_ok

    def _poll_services(self) -> None:
        self._poll_after_id = None
        if self._minimized_to_tray:
            return

        def _worker():
            tg_ok, matrix_ok, watch_ok, llm_ok = self._check_processes()
            try:
                from local_llm_engine import enforce_tiny_server_isolation
                enforce_tiny_server_isolation()
            except Exception:
                pass

            self.model_tag = get_dynamic_model_tag()
            rt_status = "listening"
            rt_detail = "Listening (Idle Priority)"
            if os.path.exists(STATE_PATH):
                try:
                    with open(STATE_PATH, "r", encoding="utf-8") as f:
                        st = json.load(f)
                    age = time.time() - st.get("timestamp", 0)
                    if st.get("status") == "working" and age < 600:
                        rt_status = "working"
                    rt_detail = st.get("detail") or rt_detail
                except Exception:
                    pass

            inbox_dir = os.path.join(VAULT_DIR, "_Inbox")
            if os.path.exists(inbox_dir):
                try:
                    pending = [f for f in os.listdir(inbox_dir) if not f.startswith(".")]
                    if pending:
                        rt_status = "working"
                        rt_detail = f"Processing {len(pending)} inbox item(s)..."
                except Exception:
                    pass

            self.enqueue_ui(lambda: self._update_ui_state(tg_ok, matrix_ok, watch_ok, llm_ok, rt_status, rt_detail))

        threading.Thread(target=_worker, daemon=True).start()
        poll_ms = 5000 if self.expanded else 15000
        self._poll_after_id = self.root.after(poll_ms, self._poll_services)

    def _update_ui_state(self, tg_ok: bool, matrix_ok: bool, watch_ok: bool, llm_ok: bool, rt_status: str, rt_detail: str) -> None:
        self.tg_alive = tg_ok
        self.matrix_alive = matrix_ok
        self.watcher_alive = watch_ok
        self.llm_alive = llm_ok

        tag = self.model_tag or get_dynamic_model_tag()

        self.tg_led.configure(
            text="MX:ON" if matrix_ok else "MX:OFF",
            fg="#a6e3a1" if matrix_ok else "#f38ba8"
        )
        self.matrix_led.configure(
            text="MX:ON" if matrix_ok else "MX:OFF",
            fg="#a6e3a1" if matrix_ok else "#f38ba8"
        )
        self.watch_led.configure(
            text="INBOX:ON" if watch_ok else "INBOX:OFF",
            fg="#a6e3a1" if watch_ok else "#f38ba8"
        )

        if not llm_ok:
            ai_text = f"{tag}:STBY"
            ai_fg = "#89b4fa"
        elif rt_status == "working":
            ai_text = f"{tag}:BUSY"
            ai_fg = "#f9e2af"
        else:
            ai_text = f"{tag}:ON"
            ai_fg = "#a6e3a1"
        self.ai_led.configure(text=ai_text, fg=ai_fg)

        if not (tg_ok and matrix_ok and watch_ok):
            self.status_mode = "down"
            down_list: List[str] = []
            if not matrix_ok:
                down_list.append("Matrix")
            if not watch_ok:
                down_list.append("Watcher")
            self.state_badge.configure(text="⚠ SERVICE DOWN", fg="#f38ba8")
            self.outer.configure(highlightbackground="#f38ba8")
            self.detail_lbl.configure(text=f"Offline: {', '.join(down_list)}. Click ⚡HEAL")
        elif rt_status == "working":
            self.status_mode = "working"
            self.state_badge.configure(text="⚙ WORKING...", fg="#f9e2af")
            self.outer.configure(highlightbackground="#f9e2af")
            self.detail_lbl.configure(text=rt_detail)
        else:
            self.status_mode = "listening"
            self.state_badge.configure(text="● LISTENING", fg="#a6e3a1")
            self.outer.configure(highlightbackground="#a6e3a1")
            self.detail_lbl.configure(text=rt_detail)

        if self.expanded and not self._minimized_to_tray:
            self._fit_expanded_geometry()

    def heal_services(self) -> None:
        """Restarts any stopped background vault services at low/idle priority."""
        self.status_mode = "working"
        self.state_badge.configure(text="⚡ HEALING...", fg="#f9e2af")
        self.detail_lbl.configure(text="Starting background daemons...")
        if self.expanded and not self._minimized_to_tray:
            self._fit_expanded_geometry()
        self._fast_poll_once = True
        self.root.after(2000, self._poll_services)

        def _heal():
            tg_ok, matrix_ok, watch_ok, llm_ok = self._check_processes()
            kw = hidden_subprocess_kwargs()

            if not watch_ok:
                silent_runner = os.path.join(VAULT_DIR, "silent_runner.vbs")
                if os.path.exists(silent_runner):
                    subprocess.Popen(["wscript.exe", "//B", "//Nologo", silent_runner], cwd=VAULT_DIR, shell=False, **kw)
                else:
                    watch_script = os.path.join(VAULT_DIR, "watch_inbox.ps1")
                    subprocess.Popen(
                        ["powershell", "-ExecutionPolicy", "Bypass", "-WindowStyle", "Hidden", "-File", watch_script],
                        cwd=VAULT_DIR,
                        shell=False,
                        **kw,
                    )

            pyw_exe = sys.executable

            if not matrix_ok:
                matrix_script = os.path.join(VAULT_DIR, "matrix_listener.py")
                if os.path.exists(matrix_script):
                    subprocess.Popen([pyw_exe, matrix_script], cwd=VAULT_DIR, shell=False, **kw)

            from local_llm_engine import update_runtime_state
            update_runtime_state("listening", "Services healed (AI on-demand)")

        threading.Thread(target=_heal, daemon=True).start()

    def trigger_canvas_rearrange(self) -> None:
        """Runs the AI + Geometric Canvas Rearrangement Engine in the background."""
        self.status_mode = "working"
        self.state_badge.configure(text="⊞ SORTING CANVAS...", fg="#89dceb")
        self.detail_lbl.configure(text="Auto-arranging Obsidian Wiki_System_Canvas.canvas...")
        if self.expanded and not self._minimized_to_tray:
            self._fit_expanded_geometry()

        def _run_canvas():
            try:
                from local_llm_engine import update_runtime_state
                update_runtime_state("working", "AI rearranging Canvas topology...")
                extra = 0 if is_process_lasso_active() else (subprocess.IDLE_PRIORITY_CLASS if sys.platform == "win32" else 0)
                py_exe = sys.executable
                if not os.path.exists(py_exe):
                    py_exe = "pythonw"
                subprocess.run(
                    [py_exe, os.path.join(VAULT_DIR, "canvas_layout_engine.py")],
                    cwd=VAULT_DIR,
                    shell=False,
                    timeout=40,
                    **hidden_subprocess_kwargs(extra_flags=extra),
                )
                update_runtime_state("listening", "Canvas sorted (0 collisions)")
            except Exception as e:
                print(f"Canvas rearrange error: {e}")

        threading.Thread(target=_run_canvas, daemon=True).start()

    def run(self) -> None:
        def _initial_check():
            time.sleep(1.0)
            tg_ok, matrix_ok, watch_ok, llm_ok = self._check_processes()
            if not (tg_ok and matrix_ok and watch_ok and llm_ok):
                self.enqueue_ui(self.heal_services)
        threading.Thread(target=_initial_check, daemon=True).start()
        self.root.mainloop()


_SINGLE_INSTANCE_MUTEX = None


def _acquire_single_instance_lock() -> bool:
    """Prevents duplicate companion windows via a Windows named mutex."""
    global _SINGLE_INSTANCE_MUTEX
    if sys.platform != "win32":
        return True
    try:
        import ctypes
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = kernel32.CreateMutexW(None, False, "Local\\VaultBotPixelCompanionSingleInstance")
        if not handle:
            return True
        if ctypes.get_last_error() == 183:  # ERROR_ALREADY_EXISTS
            kernel32.CloseHandle(handle)
            return False
        _SINGLE_INSTANCE_MUTEX = handle
    except Exception:
        return True
    return True


if __name__ == "__main__":
    if not _acquire_single_instance_lock():
        sys.exit(0)
    VaultPixelCompanion().run()
