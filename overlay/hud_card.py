"""Quiet Workbench & Calm HUD floating guide card for Wisp step-by-step guidance.

Features:
- True non-activating Win32 window (WS_EX_NOACTIVATE + SW_SHOWNOACTIVATE + WM_MOUSEACTIVATE
  subclass returning MA_NOACTIVATE) so clicking buttons never steals focus or closes target menus.
- Screen capture exclusion (WDA_EXCLUDEFROMCAPTURE) on main HUD and full-image preview windows
  so mss + RapidOCR never captures HUD text.
- Fixed three-row grid skeleton (thin draggable topbar / scrollable adaptive body / two-tier
  footer) so action buttons are never clipped at any window size or font scale.
- Unified tkfont scaling (A-/A+/Reset), free dragging, left/right/bottom/corner resizing with
  real-time wraplength/chip/thumbnail reflow, monitor work-area clamping, and atomic persistence.
"""

from __future__ import annotations

import ctypes
import sys
import tkinter as tk
from ctypes import wintypes
from pathlib import Path
from tkinter import font as tkfont
from typing import Any, Callable

import pyperclip
from PIL import Image, ImageTk

from core.models import ACTION_LABELS, GuideStep
from overlay.prefs import (
    DEFAULT_HEIGHT,
    DEFAULT_WIDTH,
    MAX_FONT_SCALE,
    MAX_HEIGHT,
    MAX_WIDTH,
    MIN_FONT_SCALE,
    MIN_HEIGHT,
    MIN_WIDTH,
    clamp_font_scale,
    clamp_window_geometry,
    default_overlay_prefs,
    get_monitor_work_area,
    load_overlay_prefs,
    save_overlay_prefs,
)

# Win32 window style / message constants
GWL_EXSTYLE = -20
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_NOACTIVATE = 0x08000000
HWND_TOPMOST = -1
SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOZORDER = 0x0004
SWP_NOACTIVATE = 0x0010
SWP_FRAMECHANGED = 0x0020
SW_SHOWNOACTIVATE = 4
WDA_EXCLUDEFROMCAPTURE = 0x00000011
WM_MOUSEACTIVATE = 0x0021
WM_NCDESTROY = 0x0082
MA_NOACTIVATE = 3
_SUBCLASS_UID = 0x57495350  # "WISP"

# Keep live ctypes subclass callbacks pinned until WM_NCDESTROY to prevent GC crashes
_SUBCLASS_REFS: dict[int, Any] = {}
# HWNDs temporarily allowed to take keyboard focus (e.g. while typing in the Q&A drawer)
_ALLOW_ACTIVATE_HWNDS: set[int] = set()

if sys.platform == "win32":
    _SUBCLASSPROC = ctypes.WINFUNCTYPE(
        ctypes.c_ssize_t,
        wintypes.HWND,
        wintypes.UINT,
        wintypes.WPARAM,
        wintypes.LPARAM,
        ctypes.c_size_t,
        ctypes.c_size_t,
    )
else:
    _SUBCLASSPROC = None  # type: ignore[assignment]

# Quiet Workbench & Calm HUD palette
_BG = "#13161C"
_CHROME_BG = "#161A22"
_CARD_BG = "#1B202A"
_CARD_HI = "#232A36"
_CARD_ACTIVE = "#2C3545"
_BORDER = "#2A313D"
_DIVIDER = "#242B37"
_FG = "#ECF2F8"
_BODY_FG = "#DEE6F0"
_MUTED = "#98A4B6"
_DIM = "#6C788B"

# Single primary CTA accent across the entire HUD
_PRIMARY_BG = "#3EC6BA"
_PRIMARY_ACTIVE = "#56D4C8"
_PRIMARY_FG = "#091716"

# Calm tinted secondary button for step check & spotlight active
_CHECK_BG = "#182A33"
_CHECK_ACTIVE = "#213945"
_CHECK_FG = "#7CE3DA"
_SPOT_ACTIVE_BG = "#1B343A"
_SPOT_ACTIVE_FG = "#6EE7DC"

# Feedback status palette: muted, low-saturation badges with clear semantic differentiation.
# Note: reasonable_deviation keeps #63B3ED fg for backward test compatibility.
_FEEDBACK_STYLES: dict[str, tuple[str, str, str, str]] = {
    # status: (badge_text, badge_bg, badge_fg, border_hex)
    "matched": ("✓ 已达成", "#163024", "#68D391", "#255B40"),
    "reasonable_deviation": ("✦ 合理微调", "#152B3D", "#63B3ED", "#2A5885"),
    "wrong_connection": ("△ 连线偏差", "#332224", "#E8A0A0", "#7A3B3E"),
    "disconnected": ("△ 节点未连线", "#332224", "#E8A0A0", "#7A3B3E"),
    "missing_param": ("△ 参数待补", "#33291B", "#E5B567", "#7A5524"),
    "warning_or_error": ("△ 节点告警", "#342224", "#EE9B9B", "#7E383C"),
    "bridge_disconnected": ("○ 桥未连接", "#252B35", "#A0AEC0", "#4A5568"),
    "scene_empty": ("◌ 场景为空", "#252B35", "#A0AEC0", "#4A5568"),
    "not_checkable": ("◐ 人工核对", "#2D2A1E", "#D6BC6A", "#6B5B2A"),
    "inconclusive": ("◐ 暂未判定", "#2D2A1E", "#D6BC6A", "#6B5B2A"),
    "checking": ("◌ 核验中", "#1A2533", "#90CDF4", "#2B4C73"),
}

_AUTO_EXPAND_FEEDBACK_STATUSES = frozenset(
    {
        "reasonable_deviation",
        "wrong_connection",
        "disconnected",
        "missing_param",
        "warning_or_error",
        "bridge_disconnected",
        "scene_empty",
        "not_checkable",
        "inconclusive",
    }
)

_MANUAL_CONFIRM_STATUSES = frozenset(
    {
        "not_checkable",
        "inconclusive",
        "reasonable_deviation",
        "wrong_connection",
        "disconnected",
        "missing_param",
        "warning_or_error",
        "scene_empty",
    }
)

_LOCATE_STATE_STYLES: dict[str, tuple[str, str, str]] = {
    # state: (prefix, fg_hex, default_msg)
    "idle": ("● ", _MUTED, "准备就绪"),
    "ready": ("● ", _MUTED, "准备就绪"),
    "locating": ("◌ ", "#E5B567", "正在定位界面目标..."),
    "scanning": ("◌ ", "#E5B567", "正在定位界面目标..."),
    "highlighted": ("◎ ", "#68D391", "已照亮界面目标"),
    "target_locked": ("◎ ", "#68D391", "已照亮界面目标"),
    "found": ("◎ ", "#68D391", "已照亮界面目标"),
    "ok": ("◎ ", "#68D391", "已照亮界面目标"),
    "expand_parent": ("▸ ", "#E5B567", "请先展开父级折叠项"),
    "relay": ("▸ ", "#E5B567", "请先展开父级折叠项"),
    "not_visible": ("○ ", "#E5B567", "目标当前不可见"),
    "target_not_visible": ("○ ", "#E5B567", "目标当前不可见"),
    "not_found": ("○ ", "#E5B567", "目标当前不可见"),
    "missing": ("○ ", "#E5B567", "目标当前不可见"),
    "hidden": ("○ ", "#E5B567", "目标当前不可见"),
    "hotkey": ("✓ ", "#68D391", "等待按键执行"),
    "manual": ("◎ ", "#7CE3DA", "已使用手动标注位置"),
}

_BRIDGE_STATE_STYLES: dict[str, tuple[str, str, str, bool]] = {
    # state: (label, bg, fg, show_reconnect)
    "connected": ("● 桥已连", "#172A22", "#68D391", False),
    "ok": ("● 桥已连", "#172A22", "#68D391", False),
    "ready": ("● 桥已连", "#172A22", "#68D391", False),
    "connecting": ("◌ 连桥中", "#2C261B", "#E5B567", False),
    "reconnecting": ("◌ 重连中", "#2C261B", "#E5B567", False),
    "checking": ("◌ 检测桥", "#1B2532", "#90CDF4", False),
    "disconnected": ("○ 桥未连", "#252B35", "#A0AEC0", True),
    "offline": ("○ 桥未连", "#252B35", "#A0AEC0", True),
    "unavailable": ("○ 桥未连", "#252B35", "#A0AEC0", True),
    "error": ("△ 桥异常", "#322225", "#E8A0A0", True),
}

_KNOWN_STATUS_PREFIXES = ("●", "◎", "✓", "✦", "△", "○", "◌", "◐", "▸", "▾", "✨", "⚠", "🔍", "🔎", "📂", "⚡", "👁", "🎉")


def _get_toplevel_hwnd(tk_win: tk.Tk | tk.Toplevel) -> int:
    if sys.platform != "win32":
        return 0
    try:
        tk_win.update_idletasks()
        wid = int(tk_win.winfo_id())
        parent = int(ctypes.windll.user32.GetParent(wintypes.HWND(wid)) or 0)
        return parent or wid
    except Exception:
        return 0


def _exclude_from_capture(hwnd: int) -> bool:
    """Prevent mss / screen capture from seeing the HUD window (Win10 2004+)."""
    if sys.platform != "win32" or not hwnd:
        return False
    try:
        user32 = ctypes.windll.user32
        user32.SetWindowDisplayAffinity.argtypes = [wintypes.HWND, wintypes.DWORD]
        user32.SetWindowDisplayAffinity.restype = wintypes.BOOL
        return bool(user32.SetWindowDisplayAffinity(wintypes.HWND(hwnd), WDA_EXCLUDEFROMCAPTURE))
    except Exception:
        return False


def _install_noactivate_subclass(hwnd: int) -> bool:
    """Subclass WM_MOUSEACTIVATE -> MA_NOACTIVATE so clicks never steal focus or close menus."""
    if sys.platform != "win32" or not hwnd or _SUBCLASSPROC is None:
        return False
    if hwnd in _SUBCLASS_REFS:
        return True
    try:
        comctl32 = ctypes.windll.comctl32
        comctl32.SetWindowSubclass.argtypes = [
            wintypes.HWND,
            _SUBCLASSPROC,
            ctypes.c_size_t,
            ctypes.c_size_t,
        ]
        comctl32.SetWindowSubclass.restype = wintypes.BOOL
        comctl32.RemoveWindowSubclass.argtypes = [
            wintypes.HWND,
            _SUBCLASSPROC,
            ctypes.c_size_t,
        ]
        comctl32.RemoveWindowSubclass.restype = wintypes.BOOL
        comctl32.DefSubclassProc.argtypes = [
            wintypes.HWND,
            wintypes.UINT,
            wintypes.WPARAM,
            wintypes.LPARAM,
        ]
        comctl32.DefSubclassProc.restype = ctypes.c_ssize_t

        def _wndproc(h: int, msg: int, wp: int, lp: int, uid: int, _ref: int) -> int:
            try:
                if msg == WM_MOUSEACTIVATE:
                    if int(h) not in _ALLOW_ACTIVATE_HWNDS:
                        return MA_NOACTIVATE
                if msg == WM_NCDESTROY:
                    _ALLOW_ACTIVATE_HWNDS.discard(int(h))
                    cb = _SUBCLASS_REFS.pop(int(h), None)
                    if cb is not None:
                        try:
                            comctl32.RemoveWindowSubclass(h, cb, uid)
                        except Exception:
                            pass
            except Exception:
                pass
            try:
                return int(comctl32.DefSubclassProc(h, msg, wp, lp))
            except Exception:
                return 0

        cb = _SUBCLASSPROC(_wndproc)
        _SUBCLASS_REFS[hwnd] = cb
        ok = bool(comctl32.SetWindowSubclass(wintypes.HWND(hwnd), cb, _SUBCLASS_UID, 0))
        if not ok:
            _SUBCLASS_REFS.pop(hwnd, None)
        return ok
    except Exception:
        _SUBCLASS_REFS.pop(hwnd, None)
        return False


def _setup_window_noactivate(tk_win: tk.Tk | tk.Toplevel) -> int:
    """Apply WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW, capture exclusion, and WM_MOUSEACTIVATE hook."""
    if sys.platform != "win32":
        return 0
    try:
        hwnd = _get_toplevel_hwnd(tk_win)
        if not hwnd:
            return 0
        user32 = ctypes.windll.user32
        get_wl = getattr(user32, "GetWindowLongPtrW", user32.GetWindowLongW)
        set_wl = getattr(user32, "SetWindowLongPtrW", user32.SetWindowLongW)
        get_wl.argtypes = [wintypes.HWND, ctypes.c_int]
        get_wl.restype = ctypes.c_ssize_t
        set_wl.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_ssize_t]
        set_wl.restype = ctypes.c_ssize_t

        style = get_wl(wintypes.HWND(hwnd), GWL_EXSTYLE)
        new_style = style | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW
        set_wl(wintypes.HWND(hwnd), GWL_EXSTYLE, new_style)

        user32.SetWindowPos.argtypes = [
            wintypes.HWND,
            wintypes.HWND,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_uint,
        ]
        user32.SetWindowPos.restype = wintypes.BOOL
        user32.SetWindowPos(
            wintypes.HWND(hwnd),
            wintypes.HWND(HWND_TOPMOST),
            0,
            0,
            0,
            0,
            SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_FRAMECHANGED,
        )
        _exclude_from_capture(hwnd)
        _install_noactivate_subclass(hwnd)
        return int(hwnd)
    except Exception:
        return 0


def _set_window_activatable(
    tk_win: tk.Tk | tk.Toplevel,
    activatable: bool,
    *,
    restore_hwnd: int = 0,
) -> int:
    """Temporarily toggle WS_EX_NOACTIVATE for typing inside the Q&A drawer, then strictly restore it.

    When `activatable=True`, captures and returns the previous foreground HWND (e.g. Houdini)
    so focus can be returned cleanly when the user submits, presses Esc, or closes the drawer.
    """
    if sys.platform != "win32":
        return 0
    try:
        hwnd = _get_toplevel_hwnd(tk_win)
        if not hwnd:
            return 0
        user32 = ctypes.windll.user32
        get_wl = getattr(user32, "GetWindowLongPtrW", user32.GetWindowLongW)
        set_wl = getattr(user32, "SetWindowLongPtrW", user32.SetWindowLongW)
        get_wl.argtypes = [wintypes.HWND, ctypes.c_int]
        get_wl.restype = ctypes.c_ssize_t
        set_wl.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_ssize_t]
        set_wl.restype = ctypes.c_ssize_t

        style = get_wl(wintypes.HWND(hwnd), GWL_EXSTYLE)
        if activatable:
            prev_fg = int(user32.GetForegroundWindow() or 0)
            _ALLOW_ACTIVATE_HWNDS.add(int(hwnd))
            new_style = (style & ~WS_EX_NOACTIVATE) | WS_EX_TOOLWINDOW
            set_wl(wintypes.HWND(hwnd), GWL_EXSTYLE, new_style)
            user32.SetWindowPos(
                wintypes.HWND(hwnd),
                wintypes.HWND(HWND_TOPMOST),
                0,
                0,
                0,
                0,
                SWP_NOMOVE | SWP_NOSIZE | SWP_FRAMECHANGED,
            )
            try:
                user32.SetForegroundWindow(wintypes.HWND(hwnd))
            except Exception:
                pass
            return prev_fg if prev_fg and prev_fg != hwnd else 0

        _ALLOW_ACTIVATE_HWNDS.discard(int(hwnd))
        new_style = style | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW
        set_wl(wintypes.HWND(hwnd), GWL_EXSTYLE, new_style)
        user32.SetWindowPos(
            wintypes.HWND(hwnd),
            wintypes.HWND(HWND_TOPMOST),
            0,
            0,
            0,
            0,
            SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_FRAMECHANGED,
        )
        if restore_hwnd and restore_hwnd != hwnd:
            try:
                if user32.IsWindow(wintypes.HWND(restore_hwnd)) and user32.IsWindowVisible(wintypes.HWND(restore_hwnd)):
                    user32.SetForegroundWindow(wintypes.HWND(restore_hwnd))
            except Exception:
                pass
        return 0
    except Exception:
        return 0


def _show_noactivate(tk_win: tk.Tk | tk.Toplevel) -> None:
    """Reveal a Tk window without stealing focus or dismissing target software menus."""
    if sys.platform != "win32":
        tk_win.deiconify()
        return
    hwnd = _setup_window_noactivate(tk_win)
    if hwnd:
        try:
            user32 = ctypes.windll.user32
            user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
            user32.ShowWindow.restype = wintypes.BOOL
            user32.ShowWindow(wintypes.HWND(hwnd), SW_SHOWNOACTIVATE)
            user32.SetWindowPos(
                wintypes.HWND(hwnd),
                wintypes.HWND(HWND_TOPMOST),
                0,
                0,
                0,
                0,
                SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE,
            )
            return
        except Exception:
            pass
    tk_win.deiconify()


class _SlimScrollbar(tk.Canvas):
    """Minimal dark canvas scrollbar that hides itself when content fits."""

    def __init__(
        self,
        parent: tk.Widget,
        command: Callable[..., Any],
        *,
        bg: str = _BG,
        thumb: str = "#323B4B",
        thumb_hover: str = "#4A566E",
        width: int = 7,
    ) -> None:
        super().__init__(
            parent,
            width=width,
            bg=bg,
            highlightthickness=0,
            bd=0,
            cursor="hand2",
        )
        self._command = command
        self._thumb_color = thumb
        self._thumb_hover = thumb_hover
        self._hover = False
        self._first = 0.0
        self._last = 1.0
        self._drag_y: float | None = None
        self._drag_first = 0.0

        self.bind("<Configure>", lambda _e: self._redraw())
        self.bind("<Enter>", self._on_enter)
        self.bind("<Leave>", self._on_leave)
        self.bind("<ButtonPress-1>", self._on_press)
        self.bind("<B1-Motion>", self._on_drag)
        self.bind("<ButtonRelease-1>", self._on_release)

    def set(self, first: str | float, last: str | float) -> None:
        try:
            f = max(0.0, min(1.0, float(first)))
            l = max(f, min(1.0, float(last)))
        except (TypeError, ValueError):
            f, l = 0.0, 1.0
        self._first = f
        self._last = l
        self._redraw()

    def _on_enter(self, _event: tk.Event) -> None:
        self._hover = True
        self._redraw()

    def _on_leave(self, _event: tk.Event) -> None:
        self._hover = False
        self._redraw()

    def _on_press(self, event: tk.Event) -> None:
        if self._last - self._first >= 0.999:
            return
        h = max(1, self.winfo_height())
        y0 = self._first * h
        y1 = self._last * h
        if y0 <= event.y <= y1:
            self._drag_y = float(event.y)
            self._drag_first = self._first
        else:
            frac = max(0.0, min(1.0 - (self._last - self._first), event.y / h - (self._last - self._first) / 2.0))
            self._command("moveto", frac)
            self._drag_y = float(event.y)
            self._drag_first = frac

    def _on_drag(self, event: tk.Event) -> None:
        if self._drag_y is None or self._last - self._first >= 0.999:
            return
        h = max(1, self.winfo_height())
        delta = (event.y - self._drag_y) / h
        target = max(0.0, min(1.0 - (self._last - self._first), self._drag_first + delta))
        self._command("moveto", target)

    def _on_release(self, _event: tk.Event) -> None:
        self._drag_y = None

    def _redraw(self) -> None:
        self.delete("all")
        if self._last - self._first >= 0.995:
            return
        h = max(1, self.winfo_height())
        w = max(4, self.winfo_width())
        y0 = max(2, int(round(self._first * h)))
        y1 = min(h - 2, max(y0 + 24, int(round(self._last * h))))
        color = self._thumb_hover if self._hover else self._thumb_color
        self.create_rectangle(1, y0, w - 1, y1, fill=color, outline="")


class WispHudCard:
    """Floating draggable, resizable, non-activating Wisp guide controller card."""

    def __init__(
        self,
        root: tk.Tk,
        guide_title: str,
        guide_folder: Path,
        accent_hex: str,
        on_prev: Callable[[], None],
        on_next: Callable[[], None],
        on_relocate: Callable[[], None],
        on_toggle_spotlight: Callable[[], None],
        on_quit: Callable[[], None],
        on_check_step: Callable[[], None] | None = None,
        on_reconnect_bridge: Callable[[], None] | None = None,
        on_manual_mark: Callable[[], None] | None = None,
        on_manual_confirm: Callable[[], None] | None = None,
        on_ask_tutor: Callable[[str], None] | None = None,
        prefs_path: Path | str | None = None,
        dock_hint: str = "left",
    ) -> None:
        self.root = root
        self._guide_title = guide_title
        self.guide_folder = Path(guide_folder)
        self.accent = accent_hex or "#4FD1C5"
        self._on_prev = on_prev
        self._on_next = on_next
        self._on_relocate = on_relocate
        self._on_toggle_spotlight = on_toggle_spotlight
        self._on_quit = on_quit
        self._on_check_step = on_check_step
        self._on_reconnect_bridge = on_reconnect_bridge
        self._on_manual_mark = on_manual_mark
        self._on_manual_confirm = on_manual_confirm
        self._on_ask_tutor = on_ask_tutor
        self._prefs_path = Path(prefs_path) if prefs_path is not None else None
        self._dock_hint = "right" if str(dock_hint or "").strip().lower() == "right" else "left"

        # Palette tokens
        self._bg = _BG
        self._chrome_bg = _CHROME_BG
        self._card = _CARD_BG
        self._card_hi = _CARD_HI
        self._border = _BORDER
        self._divider = _DIVIDER
        self._fg = _FG
        self._body_fg = _BODY_FG
        self._muted = _MUTED
        self._dim = _DIM

        # Load persisted preferences (read-only during init; saved only on user edits)
        prefs = load_overlay_prefs(self._prefs_path)
        self._font_scale: float = clamp_font_scale(prefs.get("font_scale", 1.0))
        self._expanded_w: int = int(prefs.get("width", DEFAULT_WIDTH))
        self._expanded_h: int = int(prefs.get("height", DEFAULT_HEIGHT))
        self._win_w: int = self._expanded_w
        self._win_h: int = self._expanded_h
        self._win_x: int | None = prefs.get("x")
        self._win_y: int | None = prefs.get("y")
        self._collapsed: bool = bool(prefs.get("collapsed", False))
        raw_sections = prefs.get("sections") or {}
        self._sections: dict[str, bool] = {
            "principle": bool(raw_sections.get("principle", False)),
            "preview": bool(raw_sections.get("preview", False)),
        }

        # Runtime UI state
        self._spotlight_active = False
        self._shortcuts_visible = False
        self._feedback_visible = False
        self._feedback_expanded = False
        self._feedback_status = ""
        self._feedback_has_detail = False
        self._has_principle = False
        self._has_preview = False
        self._chip_specs: list[dict[str, str]] = []
        self._current_frame_path: Path | None = None
        self._current_timestamp_label = "00:00"
        self._thumb_photo: ImageTk.PhotoImage | None = None
        self._thumb_rendered_width = 0
        self._zoom_win: tk.Toplevel | None = None
        self._zoom_photo: ImageTk.PhotoImage | None = None
        self._bridge_detail = ""
        # In-practice Q&A drawer state
        self._chat_open = False
        self._chat_typing = False
        self._chat_busy = False
        self._chat_prev_fg_hwnd = 0
        self._chat_messages: list[dict[str, str]] = []

        # Drag / resize state
        self._drag_dx = 0
        self._drag_dy = 0
        self._dragging = False
        self._resize_mode: str | None = None
        self._resize_origin: tuple[int, int, int, int, int, int] = (0, 0, 0, 0, 0, 0)
        self._reflow_after_id: str | None = None
        self._thumb_after_id: str | None = None

        self._init_fonts()
        self._setup_window()

    # ------------------------------------------------------------------
    # Unified Font System
    # ------------------------------------------------------------------

    def _init_fonts(self) -> None:
        self._font_bases: list[tuple[tkfont.Font, float]] = []

        def _mk(family: str, base_pt: float, weight: str = "normal") -> tkfont.Font:
            f = tkfont.Font(
                root=self.root,
                family=family,
                size=max(7, int(round(base_pt * self._font_scale))),
                weight=weight,
            )
            self._font_bases.append((f, base_pt))
            return f

        sans = "Microsoft YaHei UI"
        mono = "Consolas"
        self._font_step = _mk(sans, 9.0, "bold")
        self._font_micro = _mk(sans, 8.0, "normal")
        self._font_micro_bold = _mk(sans, 8.0, "bold")
        self._font_title = _mk(sans, 13.0, "bold")
        self._font_goal = _mk(sans, 9.5, "normal")
        self._font_chip = _mk(sans, 8.5, "bold")
        self._font_chip_mono = _mk(mono, 9.0, "bold")
        self._font_body = _mk(sans, 11.0, "normal")
        self._font_param_name = _mk(sans, 9.5, "normal")
        self._font_param_val = _mk(mono, 9.5, "bold")
        self._font_section = _mk(sans, 9.0, "bold")
        self._font_detail = _mk(sans, 9.0, "normal")
        self._font_badge = _mk(sans, 8.5, "bold")
        self._font_source = _mk(sans, 7.5, "normal")
        self._font_btn_primary = _mk(sans, 9.5, "bold")
        self._font_btn_tool = _mk(sans, 8.5, "normal")
        self._font_close = _mk(sans, 11.0, "bold")

    def _apply_font_scale(self, scale: float, *, persist: bool = False) -> None:
        clamped = clamp_font_scale(scale)
        self._font_scale = clamped
        # Cap compact Row 0 top-bar chrome fonts so A-/A+/重置/收起/× never clip off the right edge
        chrome_font_ids = {
            id(getattr(self, "_font_step", None)),
            id(getattr(self, "_font_micro", None)),
            id(getattr(self, "_font_micro_bold", None)),
            id(getattr(self, "_font_close", None)),
        }
        for font_obj, base_pt in self._font_bases:
            eff_scale = min(clamped, 1.08) if id(font_obj) in chrome_font_ids else clamped
            font_obj.configure(size=max(7, int(round(base_pt * eff_scale))))
        if hasattr(self, "_btn_font_dec"):
            self._btn_font_dec.configure(fg=self._dim if clamped <= MIN_FONT_SCALE + 1e-3 else self._muted)
            self._btn_font_inc.configure(fg=self._dim if clamped >= MAX_FONT_SCALE - 1e-3 else self._muted)
        self._reflow_layout(immediate_thumb=False)
        if self._collapsed:
            self._apply_collapsed_height()
        if persist:
            self._save_prefs()

    def set_font_scale(self, scale: float) -> None:
        """Update global HUD font scale, reflow text/chips immediately, and persist."""
        self._apply_font_scale(scale, persist=True)

    def _step_font_scale(self, delta: float) -> None:
        self.set_font_scale(round(self._font_scale + delta, 2))

    # ------------------------------------------------------------------
    # Window Setup & Three-Row Fixed Skeleton
    # ------------------------------------------------------------------

    def _setup_window(self) -> None:
        r = self.root
        r.withdraw()
        r.title("Wisp 小光灵悬浮卡")
        r.overrideredirect(True)
        try:
            r.attributes("-alpha", 0.96)
        except Exception:
            pass
        r.configure(bg=self._border)
        r.bind("<Destroy>", self._on_root_destroy, add="+")

        # Outer shell inside 1px subtle border
        self._shell = tk.Frame(r, bg=self._bg)
        self._shell.pack(fill="both", expand=True, padx=1, pady=1)
        self._shell.columnconfigure(0, weight=1)
        self._shell.rowconfigure(0, weight=0)
        self._shell.rowconfigure(1, weight=1)
        self._shell.rowconfigure(2, weight=0)

        self._build_row0_topbar()
        self._build_row1_scrollable_body()
        self._build_row2_footer()
        self._build_resize_grips()

        # Apply initial collapsed state & dock geometry
        self._apply_section_visibility()
        self._apply_initial_geometry()
        self._reflow_layout(immediate_thumb=False)

        if self._collapsed:
            self._body_container.grid_remove()
            self._btn_collapse.configure(text="展开")
            self._apply_collapsed_height()

        _show_noactivate(r)

    def _build_row0_topbar(self) -> None:
        wrap = tk.Frame(self._shell, bg=self._chrome_bg)
        wrap.grid(row=0, column=0, sticky="ew")
        wrap.columnconfigure(0, weight=1)

        bar = tk.Frame(wrap, bg=self._chrome_bg, padx=10, pady=6, cursor="fleur")
        bar.grid(row=0, column=0, sticky="ew")
        self._topbar = bar

        # Left draggable strip: software dot + step/timestamp + compact bridge badge
        left = tk.Frame(bar, bg=self._chrome_bg, cursor="fleur")
        left.pack(side="left", fill="x", expand=True)

        orb = tk.Canvas(
            left,
            width=12,
            height=12,
            bg=self._chrome_bg,
            highlightthickness=0,
            cursor="fleur",
        )
        orb.create_oval(2, 2, 10, 10, fill=self.accent, outline="")
        orb.pack(side="left", padx=(0, 6))

        self._lbl_step_counter = tk.Label(
            left,
            text="1 / 1 · 00:00",
            bg=self._chrome_bg,
            fg=self._fg,
            font=self._font_step,
            cursor="fleur",
        )
        self._lbl_step_counter.pack(side="left")

        self._bridge_wrap = tk.Frame(left, bg=self._chrome_bg)
        self._lbl_bridge = tk.Label(
            self._bridge_wrap,
            text="",
            bg=self._card,
            fg=self._muted,
            font=self._font_micro,
            padx=5,
            pady=1,
            cursor="fleur",
        )
        self._lbl_bridge.pack(side="left")

        self._btn_bridge_reconnect = tk.Button(
            self._bridge_wrap,
            text="重连",
            command=self._handle_reconnect_bridge,
            bg=self._card_hi,
            fg="#7CE3DA",
            activebackground=_CARD_ACTIVE,
            activeforeground="#FFFFFF",
            bd=0,
            font=self._font_micro_bold,
            cursor="hand2",
            padx=5,
            pady=1,
        )

        # Bind drag to entire topbar surface and passive labels
        for w in (bar, left, orb, self._lbl_step_counter, self._lbl_bridge):
            w.bind("<ButtonPress-1>", self._start_drag)
            w.bind("<B1-Motion>", self._do_drag)
            w.bind("<ButtonRelease-1>", self._end_drag)

        # Right compact controls: A- / A+ / 重置 / 收起 / ×
        right = tk.Frame(bar, bg=self._chrome_bg)
        right.pack(side="right")

        def _top_btn(text: str, cmd: Callable[[], None], *, font=None, fg: str = self._muted, abg: str = self._card_hi, afg: str = self._fg, padx: int = 4) -> tk.Button:
            return tk.Button(
                right,
                text=text,
                command=cmd,
                bg=self._chrome_bg,
                fg=fg,
                activebackground=abg,
                activeforeground=afg,
                bd=0,
                font=font or self._font_micro,
                cursor="hand2",
                padx=padx,
                pady=1,
            )

        self._btn_font_dec = _top_btn("A−", lambda: self._step_font_scale(-0.10))
        self._btn_font_dec.pack(side="left")

        self._btn_font_inc = _top_btn("A+", lambda: self._step_font_scale(0.10))
        self._btn_font_inc.pack(side="left")

        self._btn_reset = _top_btn("重置", self.reset_layout)
        self._btn_reset.pack(side="left", padx=(0, 3))

        self._btn_collapse = _top_btn("收起", self._toggle_collapse)
        self._btn_collapse.pack(side="left", padx=(0, 2))

        self._btn_close = _top_btn(
            "×",
            self._on_quit,
            font=self._font_close,
            abg="#382226",
            afg="#F5A3A3",
            padx=5,
        )
        self._btn_close.pack(side="left")

        # Subtle hairline divider
        tk.Frame(wrap, bg=self._divider, height=1).grid(row=1, column=0, sticky="ew")

    def _build_row1_scrollable_body(self) -> None:
        container = tk.Frame(self._shell, bg=self._bg)
        container.grid(row=1, column=0, sticky="nsew")
        container.columnconfigure(0, weight=1)
        container.columnconfigure(1, weight=0)
        container.rowconfigure(0, weight=1)
        self._body_container = container

        canvas = tk.Canvas(container, bg=self._bg, highlightthickness=0, bd=0)
        canvas.grid(row=0, column=0, sticky="nsew")
        self._scroll_canvas = canvas

        scrollbar = _SlimScrollbar(container, canvas.yview, bg=self._bg)
        scrollbar.grid(row=0, column=1, sticky="ns", padx=(0, 2), pady=4)
        self._scrollbar = scrollbar
        canvas.configure(yscrollcommand=scrollbar.set)

        content = tk.Frame(canvas, bg=self._bg, padx=14, pady=10)
        self._content = content
        self._content_win_id = canvas.create_window((0, 0), window=content, anchor="nw")

        content.bind("<Configure>", self._on_content_configure)
        canvas.bind("<Configure>", self._on_canvas_configure)

        # Mouse wheel scrolling scoped cleanly to hover over Row 1
        container.bind("<Enter>", self._bind_mousewheel)
        container.bind("<Leave>", self._unbind_mousewheel)
        canvas.bind("<MouseWheel>", self._on_mousewheel)

        # --- Default Clean Core Zone ---
        # 1. Step title + concise goal
        self._lbl_title = tk.Label(
            content,
            text="",
            bg=self._bg,
            fg=self._fg,
            font=self._font_title,
            anchor="w",
            justify="left",
            wraplength=360,
        )
        self._lbl_title.pack(fill="x")

        self._lbl_goal = tk.Label(
            content,
            text="",
            bg=self._bg,
            fg="#7DD8CE",
            font=self._font_goal,
            anchor="w",
            justify="left",
            wraplength=360,
        )

        # 2. Flow-wrapped action / target / panel chips
        self._chips_frame = tk.Frame(content, bg=self._bg)
        self._chips_frame.pack(fill="x", pady=(6, 6))

        # 3. High-contrast instruction body
        self._lbl_instr = tk.Label(
            content,
            text="",
            bg=self._bg,
            fg=self._body_fg,
            font=self._font_body,
            anchor="w",
            justify="left",
            wraplength=360,
        )
        self._lbl_instr.pack(fill="x", pady=(0, 8))

        # 4. Core parameters list (shown only when params exist)
        self._params_frame = tk.Frame(content, bg=self._bg)

        # 5. Single-line lightweight locate status bar
        self._locate_frame = tk.Frame(content, bg=self._card, padx=9, pady=6)
        self._locate_frame.pack(fill="x", pady=(0, 8))

        self._btn_manual_mark = tk.Button(
            self._locate_frame,
            text="手动标位置",
            command=self._handle_manual_mark,
            bg=self._card_hi,
            fg="#7CE3DA",
            activebackground=_CARD_ACTIVE,
            activeforeground="#FFFFFF",
            bd=0,
            font=self._font_micro_bold,
            cursor="hand2",
            padx=7,
            pady=2,
        )

        self._status_bar = tk.Label(
            self._locate_frame,
            text="● 准备就绪",
            bg=self._card,
            fg=self._muted,
            font=self._font_detail,
            anchor="w",
            justify="left",
            wraplength=320,
        )
        self._status_bar.pack(side="left", fill="x", expand=True)

        # --- On-Demand Collapsible Disclosure Zone (3 independent bars) ---
        # Disclosure 1: Principle
        self._principle_section = tk.Frame(content, bg=self._bg)
        self._btn_principle_toggle = tk.Button(
            self._principle_section,
            text="▸ 原理说明",
            command=lambda: self._toggle_section("principle"),
            bg=self._bg,
            fg=self._muted,
            activebackground=self._card,
            activeforeground=self._fg,
            bd=0,
            font=self._font_section,
            anchor="w",
            cursor="hand2",
            padx=2,
            pady=3,
        )
        self._btn_principle_toggle.pack(fill="x")

        self._principle_body = tk.Frame(self._principle_section, bg=self._card, padx=9, pady=7)
        self._lbl_principle = tk.Label(
            self._principle_body,
            text="",
            bg=self._card,
            fg="#BAC7D9",
            font=self._font_detail,
            anchor="w",
            justify="left",
            wraplength=340,
        )
        self._lbl_principle.pack(fill="x")

        # Disclosure 2: Reference Screenshot [MM:SS]
        self._preview_section = tk.Frame(content, bg=self._bg)
        self._btn_preview_toggle = tk.Button(
            self._preview_section,
            text="▸ 参考截图 [00:00]",
            command=lambda: self._toggle_section("preview"),
            bg=self._bg,
            fg=self._muted,
            activebackground=self._card,
            activeforeground=self._fg,
            bd=0,
            font=self._font_section,
            anchor="w",
            cursor="hand2",
            padx=2,
            pady=3,
        )
        self._btn_preview_toggle.pack(fill="x")

        self._preview_body = tk.Frame(self._preview_section, bg=self._card, padx=4, pady=4)
        self._thumb_label = tk.Label(self._preview_body, bg=self._card, cursor="hand2")
        self._thumb_label.pack(fill="x")
        self._thumb_label.bind("<Button-1>", lambda _e: self._toggle_zoom_preview())
        self._thumb_cap = tk.Label(
            self._preview_body,
            text="点击放大查看原视频参考帧",
            bg=self._card,
            fg=self._dim,
            font=self._font_micro,
            pady=2,
        )
        self._thumb_cap.pack(fill="x")

        # Disclosure 3: Verification Feedback (hidden when empty)
        self._feedback_section = tk.Frame(content, bg=self._bg)
        self._feedback_frame = tk.Frame(self._feedback_section, bg=self._border, padx=1, pady=1)
        self._feedback_frame.pack(fill="x")

        self._feedback_inner = tk.Frame(self._feedback_frame, bg=self._card, padx=9, pady=7)
        self._feedback_inner.pack(fill="both", expand=True)

        fb_top = tk.Frame(self._feedback_inner, bg=self._card, cursor="hand2")
        fb_top.pack(fill="x")
        self._fb_top = fb_top

        self._fb_arrow = tk.Label(
            fb_top,
            text="▸",
            bg=self._card,
            fg=self._muted,
            font=self._font_micro_bold,
            cursor="hand2",
        )
        self._fb_arrow.pack(side="left", padx=(0, 4))

        self._fb_badge = tk.Label(
            fb_top,
            text="",
            bg=self._card_hi,
            fg=self._fg,
            font=self._font_badge,
            padx=6,
            pady=1,
            cursor="hand2",
        )
        self._fb_badge.pack(side="left", padx=(0, 6))

        self._fb_source = tk.Label(
            fb_top,
            text="",
            bg=self._card,
            fg=self._dim,
            font=self._font_source,
            cursor="hand2",
        )
        self._fb_source.pack(side="right", padx=(4, 0))

        self._fb_headline = tk.Label(
            fb_top,
            text="",
            bg=self._card,
            fg=self._fg,
            font=self._font_section,
            anchor="w",
            justify="left",
            wraplength=200,
            cursor="hand2",
        )
        self._fb_headline.pack(side="left", fill="x", expand=True)

        for w in (fb_top, self._fb_arrow, self._fb_badge, self._fb_headline, self._fb_source):
            w.bind("<Button-1>", lambda _e: self._toggle_feedback_detail())

        self._feedback_body = tk.Frame(self._feedback_inner, bg=self._card)
        self._fb_detail = tk.Label(
            self._feedback_body,
            text="",
            bg=self._card,
            fg="#C9D4E3",
            font=self._font_detail,
            anchor="w",
            justify="left",
            wraplength=330,
        )
        self._fb_detail.pack(fill="x", pady=(5, 0))

        self._fb_actions = tk.Frame(self._feedback_body, bg=self._card)
        self._btn_fb_reconnect = tk.Button(
            self._fb_actions,
            text="重连桥",
            command=self._handle_reconnect_bridge,
            bg=self._card_hi,
            fg="#7CE3DA",
            activebackground=_CARD_ACTIVE,
            activeforeground="#FFFFFF",
            bd=0,
            font=self._font_micro_bold,
            cursor="hand2",
            padx=8,
            pady=3,
        )
        self._btn_fb_confirm = tk.Button(
            self._fb_actions,
            text="标记已确认",
            command=self._handle_manual_confirm,
            bg=self._card_hi,
            fg=self._fg,
            activebackground=_CARD_ACTIVE,
            activeforeground="#FFFFFF",
            bd=0,
            font=self._font_micro_bold,
            cursor="hand2",
            padx=8,
            pady=3,
        )
        self._btn_fb_ask = tk.Button(
            self._fb_actions,
            text="问助教为什么",
            command=lambda: self._quick_ask_tutor("我哪里错了？"),
            bg=_CHECK_BG,
            fg=_CHECK_FG,
            activebackground=_CHECK_ACTIVE,
            activeforeground="#FFFFFF",
            bd=0,
            font=self._font_micro_bold,
            cursor="hand2",
            padx=8,
            pady=3,
        )

        # Disclosure 4: Collapsible In-Practice Tutor Q&A Drawer (hidden by default)
        self._chat_section = tk.Frame(content, bg=self._bg)
        self._chat_box = tk.Frame(self._chat_section, bg=self._border, padx=1, pady=1)
        self._chat_box.pack(fill="x")
        self._chat_inner = tk.Frame(self._chat_box, bg=self._card, padx=9, pady=8)
        self._chat_inner.pack(fill="both", expand=True)

        chat_hdr = tk.Frame(self._chat_inner, bg=self._card)
        chat_hdr.pack(fill="x")
        tk.Label(
            chat_hdr,
            text="💬 问助教（结合当前步骤与 Houdini 状态）",
            bg=self._card,
            fg="#7CE3DA",
            font=self._font_section,
            anchor="w",
        ).pack(side="left", fill="x", expand=True)
        tk.Button(
            chat_hdr,
            text="收起",
            command=lambda: self.toggle_chat_drawer(False),
            bg=self._card,
            fg=self._muted,
            activebackground=self._card_hi,
            activeforeground=self._fg,
            bd=0,
            font=self._font_micro,
            cursor="hand2",
            padx=4,
            pady=1,
        ).pack(side="right")

        # 3 one-tap zero-focus quick-question pills
        self._chat_pills = tk.Frame(self._chat_inner, bg=self._card)
        self._chat_pills.pack(fill="x", pady=(6, 6))
        for q_text in ("这个节点干嘛的？", "我哪里错了？", "为什么和老师不一样？"):
            tk.Button(
                self._chat_pills,
                text=q_text,
                command=lambda q=q_text: self._quick_ask_tutor(q),
                bg="#1D2733",
                fg="#C9D8EB",
                activebackground="#28374A",
                activeforeground="#FFFFFF",
                bd=0,
                font=self._font_micro,
                cursor="hand2",
                padx=7,
                pady=3,
            ).pack(side="left", padx=(0, 4))

        # Conversation history list (latest turns)
        self._chat_history_frame = tk.Frame(self._chat_inner, bg=self._card)
        self._chat_history_frame.pack(fill="x", pady=(0, 6))

        # Recoverable focus input row
        self._chat_focus_hint = tk.Label(
            self._chat_inner,
            text="点击输入框可打字；回车发送或按 Esc 立即返回 Houdini",
            bg=self._card,
            fg=self._dim,
            font=self._font_micro,
            anchor="w",
            justify="left",
            wraplength=320,
        )
        self._chat_focus_hint.pack(fill="x", pady=(0, 4))

        input_row = tk.Frame(self._chat_inner, bg=self._card)
        input_row.pack(fill="x")
        self._chat_entry = tk.Entry(
            input_row,
            bg="#121720",
            fg=self._fg,
            insertbackground="#7CE3DA",
            relief="flat",
            highlightthickness=1,
            highlightbackground=self._border,
            highlightcolor="#3EC6BA",
            font=self._font_detail,
            state="disabled",
            disabledbackground="#151B24",
            disabledforeground=self._muted,
        )
        self._chat_entry.pack(side="left", fill="x", expand=True, ipady=4, padx=(0, 6))
        self._chat_entry.bind("<Button-1>", self._enter_chat_typing_mode)
        self._chat_entry.bind("<Return>", self._submit_chat_entry)
        self._chat_entry.bind("<Escape>", self._exit_chat_typing_mode)

        self._btn_chat_send = tk.Button(
            input_row,
            text="发送",
            command=self._submit_chat_entry,
            bg=_PRIMARY_BG,
            fg=_PRIMARY_FG,
            activebackground=_PRIMARY_ACTIVE,
            activeforeground=_PRIMARY_FG,
            bd=0,
            font=self._font_micro_bold,
            cursor="hand2",
            padx=9,
            pady=4,
        )
        self._btn_chat_send.pack(side="right")

    def _build_row2_footer(self) -> None:
        footer_wrap = tk.Frame(self._shell, bg=self._chrome_bg)
        footer_wrap.grid(row=2, column=0, sticky="ew")
        footer_wrap.columnconfigure(0, weight=1)
        self._footer_wrap = footer_wrap

        tk.Frame(footer_wrap, bg=self._divider, height=1).grid(row=0, column=0, sticky="ew")

        # Toggleable compact shortcut popover (hidden by default)
        self._shortcuts_panel = tk.Frame(footer_wrap, bg=self._card, padx=12, pady=7)
        self._shortcuts_panel.columnconfigure(0, weight=1)
        self._shortcuts_panel.columnconfigure(1, weight=1)
        shortcuts = [
            ("Alt+← / →", "切换步骤"),
            ("Alt+K", "检查这一步"),
            ("Alt+R", "重新照亮"),
            ("Alt+S", "切换聚光灯"),
            ("Alt+C", "复制目标名"),
            ("Alt+Esc", "退出悬浮卡"),
        ]
        for idx, (key, desc) in enumerate(shortcuts):
            r_idx, c_idx = divmod(idx, 2)
            cell = tk.Frame(self._shortcuts_panel, bg=self._card)
            cell.grid(row=r_idx, column=c_idx, sticky="ew", padx=(0 if c_idx == 0 else 8, 0), pady=1)
            tk.Label(cell, text=key, bg=self._card, fg="#7CE3DA", font=self._font_chip_mono).pack(side="left")
            tk.Label(cell, text=f"  {desc}", bg=self._card, fg=self._muted, font=self._font_micro).pack(side="left")

        inner = tk.Frame(footer_wrap, bg=self._chrome_bg, padx=12, pady=8)
        inner.grid(row=2, column=0, sticky="ew")
        inner.columnconfigure(0, weight=1)

        # Tier 1: Primary action row (Prev | Check | Next [only solid primary CTA])
        row_main = tk.Frame(inner, bg=self._chrome_bg)
        row_main.grid(row=0, column=0, sticky="ew")
        row_main.columnconfigure(0, weight=1, uniform="primary")
        row_main.columnconfigure(1, weight=1, uniform="primary")
        row_main.columnconfigure(2, weight=1, uniform="primary")

        self._btn_prev = tk.Button(
            row_main,
            text="← 上一步",
            command=self._on_prev,
            bg=self._card_hi,
            fg=self._fg,
            activebackground=_CARD_ACTIVE,
            activeforeground="#FFFFFF",
            bd=0,
            font=self._font_btn_primary,
            cursor="hand2",
            pady=7,
        )
        self._btn_prev.grid(row=0, column=0, sticky="ew", padx=(0, 4))

        self._btn_check = tk.Button(
            row_main,
            text="✓ 检查 (Alt+K)",
            command=self._handle_check_step,
            bg=_CHECK_BG,
            fg=_CHECK_FG,
            activebackground=_CHECK_ACTIVE,
            activeforeground="#FFFFFF",
            bd=0,
            font=self._font_btn_primary,
            cursor="hand2",
            pady=7,
        )
        self._btn_check.grid(row=0, column=1, sticky="ew", padx=3)

        self._btn_next = tk.Button(
            row_main,
            text="下一步 →",
            command=self._on_next,
            bg=_PRIMARY_BG,
            fg=_PRIMARY_FG,
            activebackground=_PRIMARY_ACTIVE,
            activeforeground=_PRIMARY_FG,
            bd=0,
            font=self._font_btn_primary,
            cursor="hand2",
            pady=7,
        )
        self._btn_next.grid(row=0, column=2, sticky="ew", padx=(4, 0))

        # Tier 2: Utility row (Locate | Spotlight | Ask Tutor | ? Shortcuts)
        row_util = tk.Frame(inner, bg=self._chrome_bg)
        row_util.grid(row=1, column=0, sticky="ew", pady=(6, 0))
        row_util.columnconfigure(0, weight=1, uniform="util")
        row_util.columnconfigure(1, weight=1, uniform="util")
        row_util.columnconfigure(2, weight=1, uniform="util")
        row_util.columnconfigure(3, weight=1, uniform="util")

        self._btn_relocate = tk.Button(
            row_util,
            text="◎ 照亮",
            command=self._on_relocate,
            bg=self._card,
            fg=self._muted,
            activebackground=self._card_hi,
            activeforeground=self._fg,
            bd=0,
            font=self._font_btn_tool,
            cursor="hand2",
            pady=4,
        )
        self._btn_relocate.grid(row=0, column=0, sticky="ew", padx=(0, 3))

        self._btn_spotlight = tk.Button(
            row_util,
            text="聚光灯",
            command=self._on_toggle_spotlight,
            bg=self._card,
            fg=self._muted,
            activebackground=self._card_hi,
            activeforeground=self._fg,
            bd=0,
            font=self._font_btn_tool,
            cursor="hand2",
            pady=4,
        )
        self._btn_spotlight.grid(row=0, column=1, sticky="ew", padx=2)

        self._btn_chat_toggle = tk.Button(
            row_util,
            text="💬 问助教",
            command=lambda: self.toggle_chat_drawer(),
            bg=self._card,
            fg="#7CE3DA",
            activebackground=self._card_hi,
            activeforeground="#FFFFFF",
            bd=0,
            font=self._font_btn_tool,
            cursor="hand2",
            pady=4,
        )
        self._btn_chat_toggle.grid(row=0, column=2, sticky="ew", padx=2)

        self._btn_shortcuts = tk.Button(
            row_util,
            text="? 快捷键",
            command=self._toggle_shortcuts_hint,
            bg=self._card,
            fg=self._muted,
            activebackground=self._card_hi,
            activeforeground=self._fg,
            bd=0,
            font=self._font_btn_tool,
            cursor="hand2",
            pady=4,
        )
        self._btn_shortcuts.grid(row=0, column=3, sticky="ew", padx=(3, 0))

    def _build_resize_grips(self) -> None:
        r = self.root
        grip_l = tk.Frame(r, bg=self._border, cursor="sb_h_double_arrow")
        grip_l.place(x=0, y=8, width=4, relheight=1.0, height=-16)
        self._bind_resize_grip(grip_l, "left")

        grip_r = tk.Frame(r, bg=self._border, cursor="sb_h_double_arrow")
        grip_r.place(relx=1.0, x=-4, y=8, width=4, relheight=1.0, height=-16)
        self._bind_resize_grip(grip_r, "right")

        grip_b = tk.Frame(r, bg=self._border, cursor="sb_v_double_arrow")
        grip_b.place(x=8, rely=1.0, y=-4, relwidth=1.0, width=-20, height=4)
        self._bind_resize_grip(grip_b, "bottom")

        grip_br = tk.Canvas(
            r,
            width=12,
            height=12,
            bg=self._chrome_bg,
            highlightthickness=0,
            cursor="size_nw_se",
        )
        grip_br.create_line(4, 10, 10, 4, fill="#445066", width=1)
        grip_br.create_line(7, 10, 10, 7, fill="#445066", width=1)
        grip_br.place(relx=1.0, rely=1.0, x=-13, y=-13, width=12, height=12)
        self._bind_resize_grip(grip_br, "bottom_right")

    def _bind_resize_grip(self, widget: tk.Widget, mode: str) -> None:
        widget.bind("<ButtonPress-1>", lambda e, m=mode: self._start_resize(e, m))
        widget.bind("<B1-Motion>", self._do_resize)
        widget.bind("<ButtonRelease-1>", self._end_resize)

    # ------------------------------------------------------------------
    # Geometry, Docking, Dragging, Resizing & Persistence
    # ------------------------------------------------------------------

    def _get_work_area_and_dpi(self, point: tuple[int, int] | None = None) -> tuple[tuple[int, int, int, int], float]:
        fallback = (
            max(800, int(self.root.winfo_screenwidth() or 1920)),
            max(600, int(self.root.winfo_screenheight() or 1080)),
        )
        hwnd = _get_toplevel_hwnd(self.root)
        return get_monitor_work_area(point=point, hwnd=hwnd, fallback_size=fallback)

    def _compute_default_dock_xy(
        self,
        w: int,
        h: int,
        work_area: tuple[int, int, int, int],
        dpi_scale: float,
    ) -> tuple[int, int]:
        wa_l, wa_t, wa_r, _wa_b = work_area
        side_pad = int(round(20 * dpi_scale))
        top_pad = int(round(48 * dpi_scale))
        if self._dock_hint == "right":
            x0 = wa_r - w - side_pad
        else:
            x0 = wa_l + side_pad
        y0 = wa_t + top_pad
        return x0, y0

    def _apply_initial_geometry(self) -> None:
        if self._win_x is not None and self._win_y is not None:
            work_area, dpi_scale = self._get_work_area_and_dpi(point=(self._win_x, self._win_y))
            raw_x, raw_y = self._win_x, self._win_y
        else:
            work_area, dpi_scale = self._get_work_area_and_dpi()
            raw_x, raw_y = self._compute_default_dock_xy(self._expanded_w, self._expanded_h, work_area, dpi_scale)

        cx, cy, cw, ch = clamp_window_geometry(
            raw_x,
            raw_y,
            self._expanded_w,
            self._expanded_h,
            work_area,
            dpi_scale,
            min_width=MIN_WIDTH,
            min_height=MIN_HEIGHT,
        )
        self._win_x, self._win_y = cx, cy
        self._expanded_w, self._expanded_h = cw, ch
        self._win_w, self._win_h = cw, ch
        self.root.geometry(f"{cw}x{ch}+{cx}+{cy}")

    def _clamp_and_apply_current(self, *, persist: bool = True) -> None:
        self.root.update_idletasks()
        cur_x = self.root.winfo_x()
        cur_y = self.root.winfo_y()
        cur_w = max(MIN_WIDTH, self._win_w)
        cur_h = self._win_h
        work_area, dpi_scale = self._get_work_area_and_dpi(point=(cur_x + cur_w // 2, cur_y + cur_h // 2))
        min_h = 96 if self._collapsed else MIN_HEIGHT
        cx, cy, cw, ch = clamp_window_geometry(
            cur_x,
            cur_y,
            cur_w,
            cur_h,
            work_area,
            dpi_scale,
            min_width=MIN_WIDTH,
            min_height=min_h,
        )
        self._win_x, self._win_y = cx, cy
        self._win_w, self._win_h = cw, ch
        self._expanded_w = cw
        if not self._collapsed:
            self._expanded_h = ch
        self.root.geometry(f"{cw}x{ch}+{cx}+{cy}")
        self._schedule_reflow(immediate_thumb=True)
        if persist:
            self._save_prefs()

    def _save_prefs(self) -> None:
        payload = {
            "schema_version": 1,
            "font_scale": self._font_scale,
            "width": self._expanded_w,
            "height": self._expanded_h,
            "x": self._win_x,
            "y": self._win_y,
            "collapsed": self._collapsed,
            "sections": {
                "principle": bool(self._sections.get("principle", False)),
                "preview": bool(self._sections.get("preview", False)),
            },
        }
        save_overlay_prefs(payload, self._prefs_path)

    def reset_layout(self) -> None:
        """Reset font scale, size, dock position, collapsed state, and disclosure preferences."""
        defaults = default_overlay_prefs()
        self._collapsed = False
        self._sections = dict(defaults["sections"])
        self._shortcuts_visible = False
        self._shortcuts_panel.grid_remove()

        self._body_container.grid(row=1, column=0, sticky="nsew")
        self._btn_collapse.configure(text="收起")
        self._apply_section_visibility()

        self._expanded_w = int(defaults["width"])
        self._expanded_h = int(defaults["height"])
        work_area, dpi_scale = self._get_work_area_and_dpi()
        x0, y0 = self._compute_default_dock_xy(self._expanded_w, self._expanded_h, work_area, dpi_scale)
        cx, cy, cw, ch = clamp_window_geometry(
            x0,
            y0,
            self._expanded_w,
            self._expanded_h,
            work_area,
            dpi_scale,
            min_width=MIN_WIDTH,
            min_height=MIN_HEIGHT,
        )
        self._win_x, self._win_y = cx, cy
        self._expanded_w, self._expanded_h = cw, ch
        self._win_w, self._win_h = cw, ch
        self.root.geometry(f"{cw}x{ch}+{cx}+{cy}")

        self._apply_font_scale(float(defaults["font_scale"]), persist=False)
        self._save_prefs()

    def _start_drag(self, event: tk.Event) -> None:
        self._dragging = True
        self._drag_dx = event.x_root - self.root.winfo_x()
        self._drag_dy = event.y_root - self.root.winfo_y()

    def _do_drag(self, event: tk.Event) -> None:
        if not self._dragging:
            return
        nx = event.x_root - self._drag_dx
        ny = event.y_root - self._drag_dy
        self._win_x, self._win_y = nx, ny
        self.root.geometry(f"{self._win_w}x{self._win_h}+{nx}+{ny}")

    def _end_drag(self, _event: tk.Event) -> None:
        if not self._dragging:
            return
        self._dragging = False
        self._clamp_and_apply_current(persist=True)

    def _start_resize(self, event: tk.Event, mode: str) -> None:
        self._resize_mode = mode
        self.root.update_idletasks()
        self._resize_origin = (
            event.x_root,
            event.y_root,
            self.root.winfo_x(),
            self.root.winfo_y(),
            max(MIN_WIDTH, self.root.winfo_width() or self._win_w),
            max(96, self.root.winfo_height() or self._win_h),
        )

    def _do_resize(self, event: tk.Event) -> None:
        if not self._resize_mode:
            return
        sx, sy, ox, oy, ow, oh = self._resize_origin
        dx = event.x_root - sx
        dy = event.y_root - sy
        nx, ny, nw, nh = ox, oy, ow, oh

        if self._resize_mode == "right":
            nw = max(MIN_WIDTH, min(MAX_WIDTH, ow + dx))
        elif self._resize_mode == "left":
            right_edge = ox + ow
            nw = max(MIN_WIDTH, min(MAX_WIDTH, ow - dx))
            nx = right_edge - nw
        elif self._resize_mode == "bottom":
            if not self._collapsed:
                nh = max(MIN_HEIGHT, min(MAX_HEIGHT, oh + dy))
        elif self._resize_mode == "bottom_right":
            nw = max(MIN_WIDTH, min(MAX_WIDTH, ow + dx))
            if not self._collapsed:
                nh = max(MIN_HEIGHT, min(MAX_HEIGHT, oh + dy))

        self._win_x, self._win_y = nx, ny
        self._win_w, self._win_h = nw, nh
        self._expanded_w = nw
        if not self._collapsed:
            self._expanded_h = nh
        self.root.geometry(f"{nw}x{nh}+{nx}+{ny}")
        self._schedule_reflow(immediate_thumb=False)

    def _end_resize(self, _event: tk.Event) -> None:
        if not self._resize_mode:
            return
        self._resize_mode = None
        self._clamp_and_apply_current(persist=True)

    def _toggle_collapse(self) -> None:
        self._collapsed = not self._collapsed
        if self._collapsed:
            self._body_container.grid_remove()
            self._btn_collapse.configure(text="展开")
            self._apply_collapsed_height()
        else:
            self._body_container.grid(row=1, column=0, sticky="nsew")
            self._btn_collapse.configure(text="收起")
            self._win_h = max(MIN_HEIGHT, self._expanded_h)
            self._clamp_and_apply_current(persist=False)
            self._reflow_layout(immediate_thumb=True)
        self._save_prefs()

    def _apply_collapsed_height(self) -> None:
        self.root.update_idletasks()
        top_h = self._topbar.winfo_reqheight() + 2
        foot_h = self._footer_wrap.winfo_reqheight() + 2
        ch = max(108, top_h + foot_h + 2)
        self._win_h = ch
        x = self._win_x if self._win_x is not None else self.root.winfo_x()
        y = self._win_y if self._win_y is not None else self.root.winfo_y()
        self.root.geometry(f"{self._win_w}x{ch}+{x}+{y}")

    def _toggle_shortcuts_hint(self) -> None:
        self._shortcuts_visible = not self._shortcuts_visible
        if self._shortcuts_visible:
            self._shortcuts_panel.grid(row=1, column=0, sticky="ew")
            self._btn_shortcuts.configure(bg=self._card_hi, fg=self._fg)
        else:
            self._shortcuts_panel.grid_remove()
            self._btn_shortcuts.configure(bg=self._card, fg=self._muted)
        if self._collapsed:
            self._apply_collapsed_height()

    # ------------------------------------------------------------------
    # Scroll & Real-Time Reflow
    # ------------------------------------------------------------------

    def _on_content_configure(self, _event: tk.Event) -> None:
        self._scroll_canvas.configure(scrollregion=self._scroll_canvas.bbox("all"))

    def _on_canvas_configure(self, event: tk.Event) -> None:
        width = max(180, int(event.width))
        self._scroll_canvas.itemconfigure(self._content_win_id, width=width)
        self._schedule_reflow(immediate_thumb=False)

    def _bind_mousewheel(self, _event: tk.Event) -> None:
        self.root.bind("<MouseWheel>", self._on_mousewheel)

    def _unbind_mousewheel(self, _event: tk.Event) -> None:
        self.root.unbind("<MouseWheel>")

    def _on_mousewheel(self, event: tk.Event) -> None:
        if self._collapsed:
            return
        bbox = self._scroll_canvas.bbox("all")
        if not bbox:
            return
        content_h = bbox[3] - bbox[1]
        canvas_h = self._scroll_canvas.winfo_height()
        if content_h <= canvas_h + 2:
            return
        delta = int(-1 * (event.delta / 120)) if event.delta else 0
        if delta != 0:
            self._scroll_canvas.yview_scroll(delta * 3, "units")

    def _on_root_destroy(self, event: tk.Event) -> None:
        if event.widget is not self.root:
            return
        try:
            self._exit_chat_typing_mode()
        except Exception:
            pass
        for attr in ("_reflow_after_id", "_thumb_after_id"):
            after_id = getattr(self, attr, None)
            if after_id is not None:
                try:
                    self.root.after_cancel(after_id)
                except Exception:
                    pass
                setattr(self, attr, None)
        self._zoom_win = None
        self._zoom_photo = None

    def _schedule_reflow(self, *, immediate_thumb: bool = False) -> None:
        if self._reflow_after_id is not None:
            try:
                self.root.after_cancel(self._reflow_after_id)
            except Exception:
                pass
            self._reflow_after_id = None
        self._reflow_after_id = self.root.after(
            18,
            lambda: self._reflow_layout(immediate_thumb=immediate_thumb),
        )

    def _available_content_width(self) -> int:
        canvas_w = self._scroll_canvas.winfo_width()
        if canvas_w <= 20:
            canvas_w = max(240, self._win_w - 14)
        return max(200, canvas_w - 28)

    def _reflow_layout(self, *, immediate_thumb: bool = True) -> None:
        self._reflow_after_id = None
        if not self.root.winfo_exists():
            return
        avail = self._available_content_width()
        inner_card = max(170, avail - 20)
        locate_wrap = max(140, inner_card - (92 if self._btn_manual_mark.winfo_ismapped() else 4))
        fb_head_wrap = max(110, inner_card - 130)

        self._lbl_title.configure(wraplength=avail)
        self._lbl_goal.configure(wraplength=avail)
        self._lbl_instr.configure(wraplength=avail)
        self._status_bar.configure(wraplength=locate_wrap)
        self._lbl_principle.configure(wraplength=inner_card)
        self._fb_headline.configure(wraplength=fb_head_wrap)
        self._fb_detail.configure(wraplength=inner_card)
        if hasattr(self, "_chat_focus_hint"):
            self._chat_focus_hint.configure(wraplength=inner_card)
        if hasattr(self, "_chat_history_frame") and self._chat_open:
            self._render_chat_messages(inner_card)

        self._layout_chips(avail)

        if self._has_preview and self._sections.get("preview", False):
            target_tw = max(180, avail - 10)
            if immediate_thumb:
                self._render_thumbnail(target_tw)
            elif abs(target_tw - self._thumb_rendered_width) >= 14:
                if self._thumb_after_id is not None:
                    try:
                        self.root.after_cancel(self._thumb_after_id)
                    except Exception:
                        pass
                self._thumb_after_id = self.root.after(90, lambda tw=target_tw: self._render_thumbnail(tw))

        self._scroll_canvas.configure(scrollregion=self._scroll_canvas.bbox("all"))

    def _layout_chips(self, avail_w: int) -> None:
        for child in self._chips_frame.winfo_children():
            child.destroy()
        if not self._chip_specs:
            return

        row = tk.Frame(self._chips_frame, bg=self._bg)
        row.pack(fill="x", anchor="w")
        used_w = 0
        gap = 6

        for spec in self._chip_specs:
            kind = spec["kind"]
            text = spec["text"]
            font_obj = self._font_chip_mono if kind == "target" else self._font_chip
            est_w = font_obj.measure(text) + (20 if kind != "panel" else 12)

            if used_w > 0 and used_w + gap + est_w > avail_w:
                row = tk.Frame(self._chips_frame, bg=self._bg)
                row.pack(fill="x", anchor="w", pady=(4, 0))
                used_w = 0

            wrap = avail_w - 18 if est_w > avail_w else 0
            if kind == "action":
                lbl = tk.Label(
                    row,
                    text=text,
                    bg=self._card_hi,
                    fg="#88D9D0",
                    font=self._font_chip,
                    padx=7,
                    pady=2,
                    wraplength=wrap,
                    justify="left",
                )
                lbl.pack(side="left", padx=(0, gap))
            elif kind == "target":
                raw_target = spec.get("copy", "")
                btn = tk.Button(
                    row,
                    text=text,
                    command=lambda t=raw_target: self._copy_text(t, f"已复制目标：{t}"),
                    bg="#1F2735",
                    fg=self._fg,
                    activebackground="#2C384C",
                    activeforeground="#FFFFFF",
                    bd=0,
                    font=self._font_chip_mono,
                    cursor="hand2",
                    padx=7,
                    pady=2,
                    wraplength=wrap,
                    justify="left",
                )
                btn.pack(side="left", padx=(0, gap))
            else:
                lbl = tk.Label(
                    row,
                    text=text,
                    bg=self._bg,
                    fg=self._muted,
                    font=self._font_micro,
                    padx=2,
                    pady=2,
                    wraplength=wrap,
                    justify="left",
                )
                lbl.pack(side="left", padx=(0, gap))

            used_w += min(est_w, avail_w) + gap

    # ------------------------------------------------------------------
    # Disclosure Sections (Principle / Preview / Feedback)
    # ------------------------------------------------------------------

    def _toggle_section(self, key: str) -> None:
        self._sections[key] = not bool(self._sections.get(key, False))
        self._apply_section_visibility()
        if key == "preview" and self._sections["preview"] and self._has_preview:
            self._render_thumbnail(max(180, self._available_content_width() - 10))
        self._scroll_canvas.configure(scrollregion=self._scroll_canvas.bbox("all"))
        self._save_prefs()

    def _apply_section_visibility(self) -> None:
        # 1. Principle
        p_open = bool(self._sections.get("principle", False))
        self._btn_principle_toggle.configure(text=("▾ 原理说明" if p_open else "▸ 原理说明"))
        if self._has_principle:
            if not self._principle_section.winfo_ismapped():
                self._principle_section.pack(fill="x", pady=(0, 6))
            if p_open:
                if not self._principle_body.winfo_ismapped():
                    self._principle_body.pack(fill="x", pady=(2, 0))
            else:
                self._principle_body.pack_forget()
        else:
            self._principle_section.pack_forget()

        # 2. Preview
        v_open = bool(self._sections.get("preview", False))
        ts = self._current_timestamp_label or "00:00"
        self._btn_preview_toggle.configure(text=(f"▾ 参考截图 [{ts}]" if v_open else f"▸ 参考截图 [{ts}]"))
        if self._has_preview:
            if not self._preview_section.winfo_ismapped():
                self._preview_section.pack(fill="x", pady=(0, 6))
            if v_open:
                if not self._preview_body.winfo_ismapped():
                    self._preview_body.pack(fill="x", pady=(2, 0))
            else:
                self._preview_body.pack_forget()
        else:
            self._preview_section.pack_forget()

        # 3. Feedback (keep at bottom of disclosure list when visible)
        if self._feedback_visible:
            if not self._feedback_section.winfo_ismapped():
                self._feedback_section.pack(fill="x", pady=(0, 6))
            self._apply_feedback_body_visibility()
        else:
            self._feedback_section.pack_forget()

        # 4. In-practice Q&A drawer
        if self._chat_open:
            if not self._chat_section.winfo_ismapped():
                self._chat_section.pack(fill="x", pady=(0, 6))
        else:
            self._chat_section.pack_forget()

    def _toggle_feedback_detail(self) -> None:
        if not self._feedback_visible:
            return
        if not self._feedback_has_detail and not self._has_feedback_actions():
            return
        self._feedback_expanded = not self._feedback_expanded
        self._apply_feedback_body_visibility()
        self._scroll_canvas.configure(scrollregion=self._scroll_canvas.bbox("all"))

    def _has_feedback_actions(self) -> bool:
        st = self._feedback_status
        return st == "bridge_disconnected" or st in _MANUAL_CONFIRM_STATUSES

    def _apply_feedback_body_visibility(self) -> None:
        has_body = self._feedback_has_detail or self._has_feedback_actions()
        if not has_body:
            self._fb_arrow.configure(text="·")
            self._feedback_body.pack_forget()
            return
        if self._feedback_expanded:
            self._fb_arrow.configure(text="▾")
            if not self._feedback_body.winfo_ismapped():
                self._feedback_body.pack(fill="x")
        else:
            self._fb_arrow.configure(text="▸")
            self._feedback_body.pack_forget()

    def _render_thumbnail(self, target_width: int) -> None:
        self._thumb_after_id = None
        try:
            if not self.root.winfo_exists():
                return
        except Exception:
            return
        fp = self._current_frame_path
        if not fp or not fp.exists():
            return
        tw = max(160, min(780, int(target_width)))
        th = max(100, int(round(tw * 0.60)))
        try:
            with Image.open(fp) as im:
                rgb = im.convert("RGB")
                rgb.thumbnail((tw, th), Image.Resampling.LANCZOS)
                self._thumb_photo = ImageTk.PhotoImage(rgb)
                self._thumb_label.configure(image=self._thumb_photo)
                self._thumb_rendered_width = tw
        except Exception:
            pass

    # ------------------------------------------------------------------
    # Callbacks
    # ------------------------------------------------------------------

    def _handle_check_step(self) -> None:
        if self._on_check_step is not None:
            self._on_check_step()

    def _handle_reconnect_bridge(self) -> None:
        if self._on_reconnect_bridge is not None:
            self._on_reconnect_bridge()

    def _handle_manual_mark(self) -> None:
        if self._on_manual_mark is not None:
            self._on_manual_mark()

    def _handle_manual_confirm(self) -> None:
        if self._on_manual_confirm is not None:
            self._on_manual_confirm()

    # ------------------------------------------------------------------
    # In-Practice Q&A Drawer & Recoverable Focus Management
    # ------------------------------------------------------------------

    def toggle_chat_drawer(self, open_state: bool | None = None) -> None:
        """Open or collapse the in-practice Q&A drawer without leaving the HUD card."""
        target_open = (not self._chat_open) if open_state is None else bool(open_state)
        self._chat_open = target_open
        if not target_open:
            self._exit_chat_typing_mode()
            self._btn_chat_toggle.configure(bg=self._card, fg="#7CE3DA")
        else:
            if self._collapsed:
                self._toggle_collapse()
            self._btn_chat_toggle.configure(bg=_SPOT_ACTIVE_BG, fg=_SPOT_ACTIVE_FG)
        self._apply_section_visibility()
        self._reflow_layout(immediate_thumb=False)
        if target_open:
            try:
                self._scroll_canvas.yview_moveto(1.0)
            except Exception:
                pass

    def _enter_chat_typing_mode(self, _event: tk.Event | None = None) -> str | None:
        if not self._chat_open or self._chat_busy:
            return None
        if not self._chat_typing:
            self._chat_prev_fg_hwnd = _set_window_activatable(self.root, True)
            self._chat_typing = True
        try:
            self._chat_entry.configure(state="normal")
            self._chat_entry.focus_set()
            self._chat_focus_hint.configure(
                text="⌨ 输入中 · 按回车发送，按 Esc 立即归还焦点给 Houdini",
                fg="#7CE3DA",
            )
        except Exception:
            pass
        return None

    def _exit_chat_typing_mode(self, _event: tk.Event | None = None) -> str | None:
        prev_hwnd = self._chat_prev_fg_hwnd
        self._chat_prev_fg_hwnd = 0
        was_typing = self._chat_typing
        self._chat_typing = False
        try:
            if hasattr(self, "_chat_entry") and self._chat_entry.winfo_exists():
                self._chat_entry.configure(state="disabled")
            if hasattr(self, "_chat_focus_hint") and self._chat_focus_hint.winfo_exists():
                self._chat_focus_hint.configure(
                    text="点击输入框可打字；回车发送或按 Esc 立即返回 Houdini",
                    fg=self._dim,
                )
        except Exception:
            pass
        if was_typing or prev_hwnd:
            _set_window_activatable(self.root, False, restore_hwnd=prev_hwnd)
        return "break"

    def _quick_ask_tutor(self, question: str) -> None:
        """Ask a preset question without stealing keyboard focus from Houdini."""
        q = str(question or "").strip()
        if not q or self._chat_busy:
            return
        if not self._chat_open:
            self.toggle_chat_drawer(True)
        self._exit_chat_typing_mode()
        self._dispatch_chat_question(q)

    def _submit_chat_entry(self, _event: tk.Event | None = None) -> str | None:
        if self._chat_busy:
            return "break"
        try:
            q = str(self._chat_entry.get() or "").strip()
            self._chat_entry.delete(0, "end")
        except Exception:
            q = ""
        # Always restore non-activating mode and hand focus back to Houdini immediately after submit
        self._exit_chat_typing_mode()
        if q:
            self._dispatch_chat_question(q)
        return "break"

    def _dispatch_chat_question(self, question: str) -> None:
        self.append_chat_message("user", question)
        self.append_chat_message("assistant", "正在结合当前步骤与 Houdini 状态思考...", pending=True)
        self.set_chat_busy(True)
        if self._on_ask_tutor is not None:
            self._on_ask_tutor(question)

    def set_chat_busy(self, busy: bool) -> None:
        self._chat_busy = bool(busy)
        try:
            self._btn_chat_send.configure(state=("disabled" if self._chat_busy else "normal"))
        except Exception:
            pass

    def append_chat_message(
        self,
        role: str,
        text: str,
        *,
        source: str = "",
        pending: bool = False,
    ) -> None:
        """Append or replace pending assistant reply in the in-practice Q&A drawer."""
        clean = str(text or "").strip()
        if not clean:
            return
        if role == "assistant" and not pending and self._chat_messages and self._chat_messages[-1].get("pending") == "1":
            self._chat_messages.pop()
        self._chat_messages.append(
            {
                "role": role,
                "text": clean,
                "source": source,
                "pending": "1" if pending else "0",
            }
        )
        # Cap rendered history to last 8 bubbles (4 turns)
        if len(self._chat_messages) > 8:
            self._chat_messages = self._chat_messages[-8:]
        inner_card = max(170, self._available_content_width() - 20)
        self._render_chat_messages(inner_card)
        self._scroll_canvas.configure(scrollregion=self._scroll_canvas.bbox("all"))
        try:
            self._scroll_canvas.yview_moveto(1.0)
        except Exception:
            pass

    def _render_chat_messages(self, wrap_w: int) -> None:
        if not hasattr(self, "_chat_history_frame"):
            return
        for child in self._chat_history_frame.winfo_children():
            child.destroy()
        if not self._chat_messages:
            tk.Label(
                self._chat_history_frame,
                text="随时点击上方快捷问题，或输入你的疑问（不退出跟练，不传屏）。",
                bg=self._card,
                fg=self._dim,
                font=self._font_micro,
                anchor="w",
                justify="left",
                wraplength=wrap_w,
            ).pack(fill="x", pady=2)
            return
        for msg in self._chat_messages[-6:]:
            is_user = msg["role"] == "user"
            bubble_bg = "#1D2836" if is_user else "#161E29"
            prefix = "你：" if is_user else "助教："
            fg = "#E5EFFA" if is_user else "#C7E9E5"
            if msg.get("pending") == "1":
                fg = self._muted
            box = tk.Frame(self._chat_history_frame, bg=bubble_bg, padx=7, pady=5)
            box.pack(fill="x", pady=2)
            src_tag = ""
            if not is_user and msg.get("source"):
                s = msg["source"].strip().lower()
                src_tag = " [AI助教]" if s in ("ai", "llm") else " [本地答疑]"
            tk.Label(
                box,
                text=f"{prefix}{msg['text']}{src_tag}",
                bg=bubble_bg,
                fg=fg,
                font=self._font_detail,
                anchor="w",
                justify="left",
                wraplength=max(150, wrap_w - 18),
            ).pack(fill="x")

    def _copy_text(self, value: str, toast: str) -> None:
        if not value:
            return
        try:
            pyperclip.copy(value)
            self.set_status(f"✓ {toast}", color="#68D391")
        except Exception:
            pass

    # ------------------------------------------------------------------
    # Public Contract Methods
    # ------------------------------------------------------------------

    def set_spotlight_active(self, active: bool) -> None:
        """Update visual state of the spotlight toggle button."""
        self._spotlight_active = bool(active)
        if self._spotlight_active:
            self._btn_spotlight.configure(
                text="● 聚光灯 (Alt+S)",
                bg=_SPOT_ACTIVE_BG,
                fg=_SPOT_ACTIVE_FG,
                activebackground="#24464E",
                activeforeground="#FFFFFF",
            )
        else:
            self._btn_spotlight.configure(
                text="聚光灯 (Alt+S)",
                bg=self._card,
                fg=self._muted,
                activebackground=self._card_hi,
                activeforeground=self._fg,
            )

    def set_bridge_state(self, state: str, detail: str = "") -> None:
        """Update the compact bridge connection micro-badge in Row 0."""
        key = str(state or "").strip().lower()
        self._bridge_detail = str(detail or "").strip()
        if not key or key in ("none", "hidden", "disabled"):
            self._bridge_wrap.pack_forget()
            return

        label, bg, fg, show_reconnect = _BRIDGE_STATE_STYLES.get(
            key,
            (f"○ {state.strip()}", self._card, self._muted, False),
        )
        self._lbl_bridge.configure(text=label, bg=bg, fg=fg)
        if show_reconnect:
            if not self._btn_bridge_reconnect.winfo_ismapped():
                self._btn_bridge_reconnect.pack(side="left", padx=(3, 0))
        else:
            self._btn_bridge_reconnect.pack_forget()

        if not self._bridge_wrap.winfo_ismapped():
            self._bridge_wrap.pack(side="left", padx=(7, 0))

    def set_locate_state(
        self,
        state: str,
        message: str = "",
        *,
        show_manual_mark: bool = False,
    ) -> None:
        """Update the single-line lightweight locate status bar and optional manual-mark button."""
        key = str(state or "").strip().lower()
        prefix, fg, default_msg = _LOCATE_STATE_STYLES.get(key, ("● ", self._muted, "准备就绪"))
        raw_msg = str(message or "").strip()
        if not raw_msg:
            text = f"{prefix}{default_msg}"
        elif raw_msg.startswith(_KNOWN_STATUS_PREFIXES):
            text = raw_msg
        else:
            text = f"{prefix}{raw_msg}"

        self._status_bar.configure(text=text, fg=fg)
        if show_manual_mark:
            if not self._btn_manual_mark.winfo_ismapped():
                self._btn_manual_mark.pack(side="right", padx=(8, 0))
        else:
            self._btn_manual_mark.pack_forget()
        self._reflow_layout(immediate_thumb=False)

    def set_status(self, text: str, color: str | None = None) -> None:
        """Update the lightweight status line (legacy-compatible entry point)."""
        self._status_bar.configure(text=str(text or ""), fg=color or self._muted)

    def set_feedback(self, status: str, headline: str, detail: str, source: str = "") -> None:
        """Render verification feedback inside the collapsible feedback disclosure section."""
        st_key = str(status or "").strip().lower()
        badge_text, badge_bg, badge_fg, border_hex = _FEEDBACK_STYLES.get(
            st_key,
            ("● 核验反馈", self._card_hi, self._fg, self._border),
        )
        self._feedback_status = st_key
        self._feedback_visible = True

        self._feedback_frame.configure(bg=border_hex)
        self._fb_badge.configure(text=badge_text, bg=badge_bg, fg=badge_fg)
        self._fb_headline.configure(text=str(headline or badge_text))

        src_label = ""
        if source:
            src_low = source.strip().lower()
            if src_low in ("ai", "llm"):
                src_label = "AI助教"
            elif src_low in ("rule", "rules", "local", "local_fallback"):
                src_label = "本地核验"
            else:
                src_label = source.strip()
        self._fb_source.configure(text=src_label)

        clean_detail = str(detail or "").strip()
        self._feedback_has_detail = bool(clean_detail)
        if clean_detail:
            self._fb_detail.configure(text=clean_detail)
            if not self._fb_detail.winfo_ismapped():
                self._fb_detail.pack(fill="x", pady=(5, 0))
        else:
            self._fb_detail.configure(text="")
            self._fb_detail.pack_forget()

        # Configure on-demand action buttons inside feedback detail
        self._btn_fb_reconnect.pack_forget()
        self._btn_fb_confirm.pack_forget()
        self._btn_fb_ask.pack_forget()
        show_actions = False
        if st_key == "bridge_disconnected":
            self._btn_fb_reconnect.pack(side="left", padx=(0, 6))
            show_actions = True
        if st_key in _MANUAL_CONFIRM_STATUSES:
            self._btn_fb_confirm.pack(side="left", padx=(0, 6))
            show_actions = True
        if st_key in ("wrong_connection", "disconnected", "missing_param", "warning_or_error", "reasonable_deviation"):
            self._btn_fb_ask.pack(side="left")
            show_actions = True
        if show_actions:
            if not self._fb_actions.winfo_ismapped():
                self._fb_actions.pack(fill="x", pady=(6, 0))
        else:
            self._fb_actions.pack_forget()

        # Auto-expand detail on deviations / issues; stay compact on matched / checking
        self._feedback_expanded = st_key in _AUTO_EXPAND_FEEDBACK_STATUSES
        self._apply_section_visibility()
        self._reflow_layout(immediate_thumb=False)

    def clear_feedback(self) -> None:
        """Hide and clear any previous step verification feedback."""
        self._feedback_visible = False
        self._feedback_expanded = False
        self._feedback_status = ""
        self._feedback_has_detail = False
        self._fb_badge.configure(text="")
        self._fb_headline.configure(text="")
        self._fb_source.configure(text="")
        self._fb_detail.configure(text="")
        self._btn_fb_reconnect.pack_forget()
        self._btn_fb_confirm.pack_forget()
        self._btn_fb_ask.pack_forget()
        self._fb_actions.pack_forget()
        self._feedback_body.pack_forget()
        self._feedback_section.pack_forget()
        self._scroll_canvas.configure(scrollregion=self._scroll_canvas.bbox("all"))

    def get_window_rect(self) -> tuple[int, int, int, int] | None:
        """Return ``(left, top, right, bottom)`` in screen coordinates, or ``None`` if closed."""
        try:
            if not self.root.winfo_exists():
                return None
        except Exception:
            return None

        if sys.platform == "win32":
            hwnd = _get_toplevel_hwnd(self.root)
            if hwnd:
                try:
                    rc = wintypes.RECT()
                    if ctypes.windll.user32.GetWindowRect(wintypes.HWND(hwnd), ctypes.byref(rc)):
                        if rc.right > rc.left and rc.bottom > rc.top:
                            return (int(rc.left), int(rc.top), int(rc.right), int(rc.bottom))
                except Exception:
                    pass

        try:
            self.root.update_idletasks()
            x = int(self.root.winfo_x())
            y = int(self.root.winfo_y())
            w = max(int(self.root.winfo_width()), self._win_w)
            h = max(int(self.root.winfo_height()), self._win_h)
            return (x, y, x + w, y + h)
        except Exception:
            return None

    def render_step(self, step: GuideStep, total_steps: int) -> None:
        """Populate HUD widgets for the given tutorial step."""
        self._close_zoom_preview()
        self._btn_manual_mark.pack_forget()

        ts_label = str(getattr(step, "timestamp_label", "") or "00:00").strip()
        self._current_timestamp_label = ts_label
        self._lbl_step_counter.configure(text=f"{step.index} / {max(1, total_steps)} · {ts_label}")
        self._lbl_title.configure(text=step.title or f"步骤 {step.index}")

        # Concise goal (always keep "目标：..." text for clarity & test contract)
        goal = str(getattr(step, "goal", "") or "").strip()
        if goal:
            self._lbl_goal.configure(text=f"目标：{goal}")
            if not self._lbl_goal.winfo_ismapped():
                self._lbl_goal.pack(fill="x", pady=(4, 0), before=self._chips_frame)
        else:
            self._lbl_goal.configure(text="")
            self._lbl_goal.pack_forget()

        # Action / target / panel chips (flow-wrapped)
        chips: list[dict[str, str]] = []
        act_cn = ACTION_LABELS.get(step.action_type, step.action_type)
        if act_cn:
            chips.append({"kind": "action", "text": act_cn})
        if step.target:
            chips.append({"kind": "target", "text": f"复制 · {step.target}", "copy": step.target})
        if step.panel:
            chips.append({"kind": "panel", "text": f"面板：{step.panel}"})
        self._chip_specs = chips

        # Instruction body
        self._lbl_instr.configure(text=step.instruction or "对照参考截图完成本步操作。")

        # Core parameters (rendered only when step has params)
        for child in self._params_frame.winfo_children():
            child.destroy()
        params = step.params or []
        if params:
            for p in params[:6]:
                row = tk.Frame(self._params_frame, bg=self._card)
                row.pack(fill="x", pady=2)
                tk.Label(
                    row,
                    text=p.name,
                    bg=self._card,
                    fg=self._muted,
                    font=self._font_param_name,
                    anchor="w",
                    padx=8,
                    pady=4,
                ).pack(side="left", fill="x", expand=True)
                tk.Button(
                    row,
                    text=p.value or "-",
                    command=lambda v=p.value, n=p.name: self._copy_text(v, f"已复制 {n} = {v}"),
                    bg="#202938",
                    fg="#7CE3DA",
                    activebackground="#2B394F",
                    activeforeground="#FFFFFF",
                    bd=0,
                    font=self._font_param_val,
                    cursor="hand2",
                    padx=8,
                    pady=2,
                ).pack(side="right", padx=5, pady=3)
            if len(params) > 6:
                tk.Label(
                    self._params_frame,
                    text=f"… 还有 {len(params) - 6} 项参数（见工作台完整笔记）",
                    bg=self._bg,
                    fg=self._dim,
                    font=self._font_micro,
                    anchor="w",
                ).pack(fill="x", pady=(2, 0))
            if not self._params_frame.winfo_ismapped():
                self._params_frame.pack(fill="x", pady=(0, 8), before=self._locate_frame)
        else:
            self._params_frame.pack_forget()

        # Principle disclosure: ALWAYS update _lbl_principle text even when collapsed!
        principle = str(getattr(step, "principle", "") or getattr(step, "reason", "") or "").strip()
        self._has_principle = bool(principle)
        if principle:
            self._lbl_principle.configure(text=f"原理：{principle}")
        else:
            self._lbl_principle.configure(text="")

        # Reference screenshot disclosure
        self._current_frame_path = None
        self._thumb_photo = None
        self._thumb_rendered_width = 0
        self._has_preview = False
        if step.frame_file:
            fp = self.guide_folder / step.frame_file
            if fp.exists():
                self._current_frame_path = fp
                self._has_preview = True
                self._thumb_cap.configure(text=f"原视频参照 [{ts_label}] · 点击放大")

        self._apply_section_visibility()
        self._reflow_layout(immediate_thumb=True)
        try:
            self._scroll_canvas.yview_moveto(0.0)
        except Exception:
            pass

    # ------------------------------------------------------------------
    # Centered Full-Size Reference Preview (Non-Activating + Capture-Excluded)
    # ------------------------------------------------------------------

    def _toggle_zoom_preview(self) -> None:
        if self._zoom_win is not None and self._zoom_win.winfo_exists():
            self._close_zoom_preview()
            return
        if not self._current_frame_path or not self._current_frame_path.exists():
            return
        try:
            win = tk.Toplevel(self.root)
            win.withdraw()
            win.overrideredirect(True)
            win.configure(bg=self._border)
            inner = tk.Frame(win, bg=self._bg, padx=2, pady=2)
            inner.pack(fill="both", expand=True, padx=1, pady=1)

            work_area, _dpi = self._get_work_area_and_dpi()
            wa_l, wa_t, wa_r, wa_b = work_area
            max_w = max(320, int((wa_r - wa_l) * 0.64))
            max_h = max(240, int((wa_b - wa_t) * 0.64))

            with Image.open(self._current_frame_path) as im:
                rgb = im.convert("RGB")
                rgb.thumbnail((max_w, max_h), Image.Resampling.LANCZOS)
                self._zoom_photo = ImageTk.PhotoImage(rgb)
                w, h = rgb.size

            lbl = tk.Label(inner, image=self._zoom_photo, bg="#0E1116", cursor="hand2")
            lbl.pack()
            lbl.bind("<Button-1>", lambda _e: self._close_zoom_preview())

            bar = tk.Label(
                inner,
                text="点击图片任意处关闭大图预览",
                bg=self._chrome_bg,
                fg=self._muted,
                font=self._font_detail,
                pady=5,
                cursor="hand2",
            )
            bar.pack(fill="x")
            bar.bind("<Button-1>", lambda _e: self._close_zoom_preview())

            cx = wa_l + max(16, ((wa_r - wa_l) - (w + 6)) // 2)
            cy = wa_t + max(16, ((wa_b - wa_t) - (h + 36)) // 2)
            win.geometry(f"+{cx}+{cy}")
            _show_noactivate(win)
            self._zoom_win = win
        except Exception:
            pass

    def _close_zoom_preview(self) -> None:
        if self._zoom_win is not None:
            try:
                self._zoom_win.destroy()
            except Exception:
                pass
            self._zoom_win = None
            self._zoom_photo = None
