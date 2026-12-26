"""Pure Win32 UpdateLayeredWindow click-through, non-activating luminous overlay layer.

Guarantees:
- WS_EX_NOACTIVATE | WS_EX_TRANSPARENT | WS_EX_TOPMOST | WS_EX_LAYERED | WS_EX_TOOLWINDOW
- True per-pixel alpha soft glow (breathing highlight box, glass keycaps, hold-to-spotlight mask)
- Never steals focus, never closes AE/Blender/Houdini right-click or dropdown menus
- Dynamic bounding-box sizing when spotlight is off (~1-2ms per frame, negligible CPU)
"""

from __future__ import annotations

import ctypes
import math
import queue
import sys
import threading
import time
from ctypes import wintypes
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image, ImageDraw, ImageFont

from overlay.locator import enable_dpi_awareness, get_primary_screen_rect, get_virtual_screen_rect

# Win32 constants
WS_POPUP = 0x80000000
WS_EX_TOPMOST = 0x00000008
WS_EX_TRANSPARENT = 0x00000020
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_LAYERED = 0x00080000
WS_EX_NOACTIVATE = 0x08000000

SW_HIDE = 0
SW_SHOWNOACTIVATE = 4
HWND_TOPMOST = -1
SWP_NOMOVE = 0x0002
SWP_NOSIZE = 0x0001
SWP_NOACTIVATE = 0x0010
SWP_SHOWWINDOW = 0x0040

WM_DESTROY = 0x0002
WM_MOUSEACTIVATE = 0x0021
WM_NCHITTEST = 0x0084
MA_NOACTIVATE = 3
HTTRANSPARENT = -1
PM_REMOVE = 0x0001

ULW_ALPHA = 0x00000002
AC_SRC_OVER = 0x00
AC_SRC_ALPHA = 0x01
DIB_RGB_COLORS = 0
BI_RGB = 0


class _POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


class _SIZE(ctypes.Structure):
    _fields_ = [("cx", ctypes.c_long), ("cy", ctypes.c_long)]


class _BLENDFUNCTION(ctypes.Structure):
    _fields_ = [
        ("BlendOp", ctypes.c_ubyte),
        ("BlendFlags", ctypes.c_ubyte),
        ("SourceConstantAlpha", ctypes.c_ubyte),
        ("AlphaFormat", ctypes.c_ubyte),
    ]


class _BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wintypes.DWORD),
        ("biWidth", ctypes.c_long),
        ("biHeight", ctypes.c_long),
        ("biPlanes", wintypes.WORD),
        ("biBitCount", wintypes.WORD),
        ("biCompression", wintypes.DWORD),
        ("biSizeImage", wintypes.DWORD),
        ("biXPelsPerMeter", ctypes.c_long),
        ("biYPelsPerMeter", ctypes.c_long),
        ("biClrUsed", wintypes.DWORD),
        ("biClrImportant", wintypes.DWORD),
    ]


class _BITMAPINFO(ctypes.Structure):
    _fields_ = [
        ("bmiHeader", _BITMAPINFOHEADER),
        ("bmiColors", wintypes.DWORD * 3),
    ]


WNDPROC = ctypes.WINFUNCTYPE(
    ctypes.c_ssize_t, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM
)


class _WNDCLASSEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.UINT),
        ("style", wintypes.UINT),
        ("lpfnWndProc", WNDPROC),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", wintypes.HINSTANCE),
        ("hIcon", wintypes.HICON),
        ("hCursor", wintypes.HANDLE),
        ("hbrBackground", wintypes.HBRUSH),
        ("lpszMenuName", wintypes.LPCWSTR),
        ("lpszClassName", wintypes.LPCWSTR),
        ("hIconSm", wintypes.HICON),
    ]


def _setup_win32_apis():
    user32 = ctypes.windll.user32
    gdi32 = ctypes.windll.gdi32
    kernel32 = ctypes.windll.kernel32

    kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
    kernel32.GetModuleHandleW.restype = wintypes.HMODULE

    user32.RegisterClassExW.argtypes = [ctypes.POINTER(_WNDCLASSEXW)]
    user32.RegisterClassExW.restype = wintypes.ATOM

    user32.CreateWindowExW.argtypes = [
        wintypes.DWORD,
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        wintypes.DWORD,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.HWND,
        wintypes.HMENU,
        wintypes.HINSTANCE,
        wintypes.LPVOID,
    ]
    user32.CreateWindowExW.restype = wintypes.HWND

    user32.DefWindowProcW.argtypes = [
        wintypes.HWND,
        wintypes.UINT,
        wintypes.WPARAM,
        wintypes.LPARAM,
    ]
    user32.DefWindowProcW.restype = ctypes.c_ssize_t

    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.ShowWindow.restype = wintypes.BOOL

    user32.DestroyWindow.argtypes = [wintypes.HWND]
    user32.DestroyWindow.restype = wintypes.BOOL

    user32.GetDC.argtypes = [wintypes.HWND]
    user32.GetDC.restype = wintypes.HDC

    user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
    user32.ReleaseDC.restype = ctypes.c_int

    user32.UpdateLayeredWindow.argtypes = [
        wintypes.HWND,
        wintypes.HDC,
        ctypes.POINTER(_POINT),
        ctypes.POINTER(_SIZE),
        wintypes.HDC,
        ctypes.POINTER(_POINT),
        wintypes.COLORREF,
        ctypes.POINTER(_BLENDFUNCTION),
        wintypes.DWORD,
    ]
    user32.UpdateLayeredWindow.restype = wintypes.BOOL

    user32.PeekMessageW.argtypes = [
        ctypes.POINTER(wintypes.MSG),
        wintypes.HWND,
        wintypes.UINT,
        wintypes.UINT,
        wintypes.UINT,
    ]
    user32.PeekMessageW.restype = wintypes.BOOL

    user32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
    user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]

    gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
    gdi32.CreateCompatibleDC.restype = wintypes.HDC

    gdi32.DeleteDC.argtypes = [wintypes.HDC]
    gdi32.DeleteDC.restype = wintypes.BOOL

    gdi32.CreateDIBSection.argtypes = [
        wintypes.HDC,
        ctypes.POINTER(_BITMAPINFO),
        wintypes.UINT,
        ctypes.POINTER(ctypes.c_void_p),
        wintypes.HANDLE,
        wintypes.DWORD,
    ]
    gdi32.CreateDIBSection.restype = wintypes.HBITMAP

    gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
    gdi32.SelectObject.restype = wintypes.HGDIOBJ

    gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
    gdi32.DeleteObject.restype = wintypes.BOOL

    return user32, gdi32, kernel32


def _hex_to_rgb(color_hex: str) -> tuple[int, int, int]:
    s = (color_hex or "#4FD1C5").strip().lstrip("#")
    if len(s) != 6:
        return (79, 209, 197)
    try:
        return (int(s[0:2], 16), int(s[2:4], 16), int(s[4:6], 16))
    except ValueError:
        return (79, 209, 197)


_FONT_CACHE: dict[tuple[str, int], ImageFont.FreeTypeFont | ImageFont.ImageFont] = {}


def _get_font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    key = ("b" if bold else "r", size)
    if key in _FONT_CACHE:
        return _FONT_CACHE[key]
    paths = (
        (r"C:\Windows\Fonts\msyhbd.ttc", r"C:\Windows\Fonts\msyh.ttc", r"C:\Windows\Fonts\arialbd.ttf")
        if bold
        else (r"C:\Windows\Fonts\msyh.ttc", r"C:\Windows\Fonts\simhei.ttf", r"C:\Windows\Fonts\arial.ttf")
    )
    for p in paths:
        if Path(p).exists():
            f = ImageFont.truetype(p, size)
            _FONT_CACHE[key] = f
            return f
    f = ImageFont.load_default()
    _FONT_CACHE[key] = f
    return f


def _rgba_to_premul_bgra(img: Image.Image) -> bytes:
    """Fast vectorized RGBA -> premultiplied BGRA conversion for Win32 UpdateLayeredWindow."""
    arr = np.asarray(img, dtype=np.uint8)
    alpha = arr[:, :, 3:4].astype(np.uint16)
    r = ((arr[:, :, 0:1].astype(np.uint16) * alpha + 127) // 255).astype(np.uint8)
    g = ((arr[:, :, 1:2].astype(np.uint16) * alpha + 127) // 255).astype(np.uint8)
    b = ((arr[:, :, 2:3].astype(np.uint16) * alpha + 127) // 255).astype(np.uint8)
    bgra = np.concatenate([b, g, r, arr[:, :, 3:4]], axis=2)
    return bgra.tobytes()


class LuminousCanvasLayer:
    """Background Win32 layered overlay thread drawing glow boxes, keycaps, and spotlight dim."""

    def __init__(self, accent_hex: str = "#4FD1C5") -> None:
        self._accent_rgb = _hex_to_rgb(accent_hex)
        self._lock = threading.Lock()
        self._state: dict[str, Any] = {
            "highlight_rect": None,  # (x1, y1, x2, y2) physical screen coords
            "highlight_label": "",
            "keycap_keys": [],  # ["Ctrl", "Y"]
            "keycap_sub": "",
            "keycap_anchor": None,  # (cx, bottom_y)
            "flash_green_until": 0.0,
            "spotlight": False,
            "visible": True,
        }
        self._dirty = True
        self._stop_event = threading.Event()
        self._ready_event = threading.Event()
        self._thread: threading.Thread | None = None
        self.hwnd: int = 0
        self._class_atom: int = 0
        self._wndproc_ref: Any = None

    def set_accent(self, accent_hex: str) -> None:
        with self._lock:
            self._accent_rgb = _hex_to_rgb(accent_hex)
            self._dirty = True

    def set_highlight(self, rect: tuple[int, int, int, int] | None, label: str = "") -> None:
        with self._lock:
            self._state["highlight_rect"] = rect
            self._state["highlight_label"] = label
            self._dirty = True

    def set_keycap(
        self,
        keys: list[str] | None,
        subtitle: str = "",
        anchor: tuple[int, int] | None = None,
    ) -> None:
        with self._lock:
            self._state["keycap_keys"] = list(keys or [])
            self._state["keycap_sub"] = subtitle
            self._state["keycap_anchor"] = anchor
            self._dirty = True

    def flash_success(self, duration_sec: float = 0.42) -> None:
        with self._lock:
            self._state["flash_green_until"] = time.monotonic() + duration_sec
            self._dirty = True

    def set_spotlight(self, enabled: bool) -> None:
        with self._lock:
            if self._state["spotlight"] != enabled:
                self._state["spotlight"] = enabled
                self._dirty = True

    def clear(self) -> None:
        with self._lock:
            self._state["highlight_rect"] = None
            self._state["highlight_label"] = ""
            self._state["keycap_keys"] = []
            self._state["keycap_sub"] = ""
            self._state["spotlight"] = False
            self._dirty = True

    def start(self) -> None:
        if self._thread is not None:
            return
        self._stop_event.clear()
        self._ready_event.clear()
        self._thread = threading.Thread(target=self._run_loop, name="WispCanvasLayer", daemon=True)
        self._thread.start()
        self._ready_event.wait(timeout=3.0)

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None

    def _run_loop(self) -> None:
        if sys.platform != "win32":
            self._ready_event.set()
            return

        enable_dpi_awareness()
        user32, gdi32, kernel32 = _setup_win32_apis()
        hinst = kernel32.GetModuleHandleW(None)
        class_name = f"WispLuminousOverlay_{threading.get_ident()}"

        def _wndproc(hwnd, msg, wparam, lparam):
            if msg == WM_MOUSEACTIVATE:
                return MA_NOACTIVATE
            if msg == WM_NCHITTEST:
                return HTTRANSPARENT
            return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

        self._wndproc_ref = WNDPROC(_wndproc)
        wc = _WNDCLASSEXW()
        wc.cbSize = ctypes.sizeof(_WNDCLASSEXW)
        wc.lpfnWndProc = self._wndproc_ref
        wc.hInstance = hinst
        wc.lpszClassName = class_name
        self._class_atom = user32.RegisterClassExW(ctypes.byref(wc))

        ex_style = (
            WS_EX_LAYERED
            | WS_EX_TRANSPARENT
            | WS_EX_TOPMOST
            | WS_EX_NOACTIVATE
            | WS_EX_TOOLWINDOW
        )
        hwnd = user32.CreateWindowExW(
            ex_style,
            class_name,
            "Wisp Luminous Layer",
            WS_POPUP,
            0,
            0,
            10,
            10,
            None,
            None,
            hinst,
            None,
        )
        self.hwnd = int(hwnd or 0)
        if self.hwnd:
            # Exclude Wisp overlay layer from screen captures so mss never re-captures our own glow/labels
            try:
                user32.SetWindowDisplayAffinity(wintypes.HWND(self.hwnd), ctypes.c_uint(0x00000011))
            except Exception:
                pass
        self._ready_event.set()
        if not self.hwnd:
            return

        msg = wintypes.MSG()
        shown = False
        last_render = 0.0

        try:
            while not self._stop_event.is_set():
                # Drain any window messages so Windows never marks the overlay unresponsive
                while user32.PeekMessageW(ctypes.byref(msg), self.hwnd, 0, 0, PM_REMOVE):
                    user32.TranslateMessage(ctypes.byref(msg))
                    user32.DispatchMessageW(ctypes.byref(msg))

                now = time.monotonic()
                with self._lock:
                    st = dict(self._state)
                    accent = self._accent_rgb
                    dirty = self._dirty
                    self._dirty = False

                # Spotlight dim ONLY activates when a verified highlight_rect exists (never black out empty screen!)
                effective_spotlight = bool(st["spotlight"] and st["highlight_rect"])
                has_content = bool(st["highlight_rect"] or st["keycap_keys"] or effective_spotlight)
                if not has_content:
                    if shown:
                        user32.ShowWindow(self.hwnd, SW_HIDE)
                        shown = False
                    time.sleep(0.05)
                    continue

                # Render at ~14 FPS for smooth breathing glow, or immediately when state changed
                if dirty or (now - last_render) >= 0.072:
                    last_render = now
                    pulse = 0.5 + 0.5 * math.sin(now * 4.2)
                    flashing = now < st["flash_green_until"]
                    draw_rgb = (72, 224, 138) if flashing else accent
                    ox, oy, rgba_img = self._compose_frame(st, draw_rgb, pulse, flashing)
                    self._blit_layered(user32, gdi32, ox, oy, rgba_img)
                    if not shown:
                        user32.ShowWindow(self.hwnd, SW_SHOWNOACTIVATE)
                        shown = True
                else:
                    time.sleep(0.025)
        finally:
            if self.hwnd:
                user32.DestroyWindow(self.hwnd)
                self.hwnd = 0

    def _compute_keycap_box(
        self,
        keys: list[str],
        subtitle: str,
        anchor: tuple[int, int] | None,
        screen_rect: tuple[int, int, int, int],
    ) -> tuple[int, int, int, int]:
        vx1, vy1, vx2, vy2 = screen_rect
        f_key = _get_font(24, bold=True)
        f_sub = _get_font(15, bold=False)
        tmp_draw = ImageDraw.Draw(Image.new("RGBA", (10, 10)))

        # Measure row of keycaps
        key_w = 0
        for i, k in enumerate(keys):
            bb = tmp_draw.textbbox((0, 0), k, font=f_key)
            tw = bb[2] - bb[0]
            cap_w = max(56, tw + 34)
            key_w += cap_w
            if i < len(keys) - 1:
                key_w += 34  # '+' spacing

        sub_w = 0
        if subtitle:
            sb = tmp_draw.textbbox((0, 0), subtitle, font=f_sub)
            sub_w = sb[2] - sb[0]

        box_w = max(280, max(key_w, sub_w) + 64)
        box_h = 114 if subtitle else 88

        if anchor is not None:
            cx, by = anchor
        else:
            cx = (vx1 + vx2) // 2
            by = vy2 - 120

        x1 = max(vx1 + 24, min(vx2 - box_w - 24, cx - box_w // 2))
        y1 = max(vy1 + 24, min(vy2 - box_h - 24, by - box_h))
        return (x1, y1, x1 + box_w, y1 + box_h)

    def _compose_frame(
        self,
        st: dict[str, Any],
        rgb: tuple[int, int, int],
        pulse: float,
        flashing: bool,
    ) -> tuple[int, int, Image.Image]:
        vx1, vy1, vx2, vy2 = get_virtual_screen_rect()
        h_rect = st["highlight_rect"]
        keys = st["keycap_keys"]
        subtitle = st["keycap_sub"]
        # Spotlight ONLY draws when a verified highlight_rect exists (never blacks out empty screen)
        spotlight = bool(st["spotlight"] and h_rect)

        k_rect = (
            self._compute_keycap_box(keys, subtitle, st["keycap_anchor"], (vx1, vy1, vx2, vy2))
            if keys
            else None
        )

        # Compute minimal bounding window unless spotlight dim is active
        if spotlight:
            ox, oy, cw, ch = vx1, vy1, max(16, vx2 - vx1), max(16, vy2 - vy1)
        else:
            rects: list[tuple[int, int, int, int]] = []
            if h_rect:
                # Extra padding for soft outer halo + floating label pill
                rects.append(
                    (
                        max(vx1, h_rect[0] - 32),
                        max(vy1, h_rect[1] - 54),
                        min(vx2, h_rect[2] + 32),
                        min(vy2, h_rect[3] + 54),
                    )
                )
            if k_rect:
                rects.append(
                    (
                        max(vx1, k_rect[0] - 24),
                        max(vy1, k_rect[1] - 24),
                        min(vx2, k_rect[2] + 24),
                        min(vy2, k_rect[3] + 24),
                    )
                )
            if not rects:
                return vx1, vy1, Image.new("RGBA", (8, 8), (0, 0, 0, 0))
            ox = min(r[0] for r in rects)
            oy = min(r[1] for r in rects)
            rx2 = max(r[2] for r in rects)
            ry2 = max(r[3] for r in rects)
            cw = max(16, rx2 - ox)
            ch = max(16, ry2 - oy)

        img = Image.new("RGBA", (cw, ch), (10, 13, 18, 138) if spotlight else (0, 0, 0, 0))
        draw = ImageDraw.Draw(img, "RGBA")

        # Punch a crisp transparent cutout inside the spotlight dim mask around target rect
        if spotlight and h_rect:
            cx1 = max(0, h_rect[0] - ox - 8)
            cy1 = max(0, h_rect[1] - oy - 8)
            cx2 = min(cw, h_rect[2] - ox + 8)
            cy2 = min(ch, h_rect[3] - oy + 8)
            cut_mask = Image.new("L", (cw, ch), 255)
            ImageDraw.Draw(cut_mask).rounded_rectangle([cx1, cy1, cx2, cy2], radius=10, fill=0)
            a_ch = img.getchannel("A")
            img.putalpha(Image.composite(a_ch, Image.new("L", (cw, ch), 0), cut_mask))
            draw = ImageDraw.Draw(img, "RGBA")

        # Draw restrained, crisp 2-layer highlight frame (no heavy neon bloom)
        if h_rect:
            hx1 = h_rect[0] - ox
            hy1 = h_rect[1] - oy
            hx2 = h_rect[2] - ox
            hy2 = h_rect[3] - oy
            r, g, b = rgb

            glow_layers = (
                (6, int(48 + 26 * pulse), 2),
                (1, int(210 + 35 * pulse), 2),
            )
            for pad, alpha, width in glow_layers:
                draw.rounded_rectangle(
                    [hx1 - pad, hy1 - pad, hx2 + pad, hy2 + pad],
                    radius=8 + pad // 2,
                    outline=(r, g, b, min(255, alpha)),
                    width=width,
                )

            # Floating pill tag above (or below if near top edge)
            label = st["highlight_label"].strip()
            if label:
                f_lbl = _get_font(13, bold=True)
                tb = draw.textbbox((0, 0), label, font=f_lbl)
                tw = tb[2] - tb[0]
                th = tb[3] - tb[1]
                pw = tw + 28
                ph = th + 12
                px1 = max(4, min(cw - pw - 4, hx1))
                py1 = hy1 - ph - 10 if hy1 - ph - 10 >= 4 else hy2 + 10
                draw.rounded_rectangle(
                    [px1, py1, px1 + pw, py1 + ph],
                    radius=8,
                    fill=(19, 22, 27, 236),
                    outline=(r, g, b, 195),
                    width=1,
                )
                dot_y = py1 + ph // 2
                draw.ellipse([px1 + 9, dot_y - 3, px1 + 15, dot_y + 3], fill=(r, g, b, 255))
                draw.text((px1 + 21, py1 + 4), label, fill=(237, 241, 247, 255), font=f_lbl)

        # Draw luminous floating keycaps (hotkey / quick_search)
        if k_rect and keys:
            kx1 = k_rect[0] - ox
            ky1 = k_rect[1] - oy
            kx2 = k_rect[2] - ox
            ky2 = k_rect[3] - oy
            r, g, b = rgb

            # Outer subtle glow behind glass dock
            for pad, alpha in ((10, int(25 + 22 * pulse)), (4, int(65 + 45 * pulse))):
                draw.rounded_rectangle(
                    [kx1 - pad, ky1 - pad, kx2 + pad, ky2 + pad],
                    radius=20 + pad // 2,
                    outline=(r, g, b, alpha),
                    width=2,
                )
            draw.rounded_rectangle(
                [kx1, ky1, kx2, ky2],
                radius=18,
                fill=(17, 20, 27, 228),
                outline=(r, g, b, 215),
                width=2,
            )

            f_key = _get_font(24, bold=True)
            f_plus = _get_font(20, bold=True)
            f_sub = _get_font(15, bold=False)

            # Calculate total key row width for centering
            cap_specs: list[tuple[str, int]] = []
            row_w = 0
            for i, k in enumerate(keys):
                bb = draw.textbbox((0, 0), k, font=f_key)
                cw_k = max(56, (bb[2] - bb[0]) + 34)
                cap_specs.append((k, cw_k))
                row_w += cw_k + (34 if i < len(keys) - 1 else 0)

            cur_x = kx1 + ((kx2 - kx1) - row_w) // 2
            cap_y1 = ky1 + 16
            cap_h = 52
            for i, (k_txt, cw_k) in enumerate(cap_specs):
                # Keycap shadow + 3D bottom lip
                draw.rounded_rectangle(
                    [cur_x, cap_y1 + 4, cur_x + cw_k, cap_y1 + cap_h + 4],
                    radius=11,
                    fill=(8, 10, 14, 240),
                )
                cap_fill = (28, 72, 48, 248) if flashing else (30, 36, 48, 245)
                draw.rounded_rectangle(
                    [cur_x, cap_y1, cur_x + cw_k, cap_y1 + cap_h],
                    radius=11,
                    fill=cap_fill,
                    outline=(r, g, b, 235),
                    width=2,
                )
                bb = draw.textbbox((0, 0), k_txt, font=f_key)
                tx = cur_x + (cw_k - (bb[2] - bb[0])) // 2
                ty = cap_y1 + (cap_h - (bb[3] - bb[1])) // 2 - bb[1]
                draw.text((tx, ty), k_txt, fill=(246, 250, 255, 255), font=f_key)
                cur_x += cw_k

                if i < len(cap_specs) - 1:
                    pb = draw.textbbox((0, 0), "+", font=f_plus)
                    px = cur_x + (34 - (pb[2] - pb[0])) // 2
                    py = cap_y1 + (cap_h - (pb[3] - pb[1])) // 2 - pb[1]
                    draw.text((px, py), "+", fill=(r, g, b, 220), font=f_plus)
                    cur_x += 34

            sub_txt = "✓ 已触发，进入下一步！" if flashing else subtitle
            if sub_txt:
                sb = draw.textbbox((0, 0), sub_txt, font=f_sub)
                sx = kx1 + ((kx2 - kx1) - (sb[2] - sb[0])) // 2
                sy = cap_y1 + cap_h + 14
                sub_col = (120, 245, 175, 255) if flashing else (196, 206, 220, 240)
                draw.text((sx, sy), sub_txt, fill=sub_col, font=f_sub)

        return ox, oy, img

    def _blit_layered(self, user32, gdi32, ox: int, oy: int, rgba_img: Image.Image) -> None:
        w, h = rgba_img.size
        bgra_bytes = _rgba_to_premul_bgra(rgba_img)

        screen_dc = user32.GetDC(None)
        mem_dc = gdi32.CreateCompatibleDC(screen_dc)

        bmi = _BITMAPINFO()
        bmi.bmiHeader.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
        bmi.bmiHeader.biWidth = w
        bmi.bmiHeader.biHeight = -h  # top-down DIB
        bmi.bmiHeader.biPlanes = 1
        bmi.bmiHeader.biBitCount = 32
        bmi.bmiHeader.biCompression = BI_RGB

        bits_ptr = ctypes.c_void_p()
        hbmp = gdi32.CreateDIBSection(
            screen_dc, ctypes.byref(bmi), DIB_RGB_COLORS, ctypes.byref(bits_ptr), None, 0
        )
        old_bmp = gdi32.SelectObject(mem_dc, hbmp)
        ctypes.memmove(bits_ptr, bgra_bytes, len(bgra_bytes))

        pt_dst = _POINT(ox, oy)
        pt_src = _POINT(0, 0)
        sz = _SIZE(w, h)
        blend = _BLENDFUNCTION(AC_SRC_OVER, 0, 255, AC_SRC_ALPHA)

        user32.UpdateLayeredWindow(
            self.hwnd,
            screen_dc,
            ctypes.byref(pt_dst),
            ctypes.byref(sz),
            mem_dc,
            ctypes.byref(pt_src),
            0,
            ctypes.byref(blend),
            ULW_ALPHA,
        )

        gdi32.SelectObject(mem_dc, old_bmp)
        gdi32.DeleteObject(hbmp)
        gdi32.DeleteDC(mem_dc)
        user32.ReleaseDC(None, screen_dc)
