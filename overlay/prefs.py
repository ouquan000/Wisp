"""Persistent UI preferences and safe screen geometry clamping for the Wisp HUD card.

Stores font scale, window geometry, collapsed state, and disclosure section preferences
atomically in ``config.WORK_DIR / "overlay_prefs.json"`` (reading ``config.WORK_DIR``
dynamically so tests can isolate storage without monkeypatching internals).
"""

from __future__ import annotations

import ctypes
import json
import math
import os
import sys
import tempfile
from ctypes import wintypes
from pathlib import Path
from typing import Any

import config

SCHEMA_VERSION = 1

MIN_FONT_SCALE = 0.85
MAX_FONT_SCALE = 1.60
DEFAULT_FONT_SCALE = 1.0

DEFAULT_WIDTH = 416
DEFAULT_HEIGHT = 460
MIN_WIDTH = 340
MAX_WIDTH = 860
MIN_HEIGHT = 280
MAX_HEIGHT = 1400

DEFAULT_SECTIONS: dict[str, bool] = {
    "principle": False,
    "preview": False,
}


def default_overlay_prefs() -> dict[str, Any]:
    """Return a fresh copy of the default HUD preferences dictionary."""
    return {
        "schema_version": SCHEMA_VERSION,
        "font_scale": DEFAULT_FONT_SCALE,
        "width": DEFAULT_WIDTH,
        "height": DEFAULT_HEIGHT,
        "x": None,
        "y": None,
        "collapsed": False,
        "sections": dict(DEFAULT_SECTIONS),
    }


def get_prefs_path(prefs_path: Path | str | None = None) -> Path:
    """Resolve the preferences JSON file path, dynamically reading ``config.WORK_DIR``."""
    if prefs_path is not None:
        return Path(prefs_path)
    return Path(config.WORK_DIR) / "overlay_prefs.json"


def _parse_finite_float(val: Any) -> float | None:
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, (int, float)):
        f = float(val)
        return f if math.isfinite(f) else None
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return None
        try:
            f = float(s)
            return f if math.isfinite(f) else None
        except ValueError:
            return None
    return None


def _parse_finite_int(val: Any) -> int | None:
    f = _parse_finite_float(val)
    if f is None:
        return None
    return int(round(f))


def _parse_bool(val: Any, default: bool) -> bool:
    if isinstance(val, bool):
        return val
    return default


def clamp_font_scale(scale: Any) -> float:
    """Clamp font scale safely to ``[0.85, 1.60]`` with fallback to ``1.0``."""
    parsed = _parse_finite_float(scale)
    if parsed is None:
        return DEFAULT_FONT_SCALE
    clamped = max(MIN_FONT_SCALE, min(MAX_FONT_SCALE, parsed))
    return round(clamped, 3)


def sanitize_overlay_prefs(raw: Any) -> dict[str, Any]:
    """Validate and sanitize raw preferences data with per-field safe fallbacks."""
    out = default_overlay_prefs()
    if not isinstance(raw, dict):
        return out

    out["font_scale"] = clamp_font_scale(raw.get("font_scale"))

    raw_w = _parse_finite_int(raw.get("width"))
    if raw_w is not None:
        out["width"] = max(MIN_WIDTH, min(MAX_WIDTH, raw_w))

    raw_h = _parse_finite_int(raw.get("height"))
    if raw_h is not None:
        out["height"] = max(MIN_HEIGHT, min(MAX_HEIGHT, raw_h))

    raw_x = _parse_finite_int(raw.get("x"))
    raw_y = _parse_finite_int(raw.get("y"))
    if raw_x is not None and raw_y is not None and abs(raw_x) <= 32768 and abs(raw_y) <= 32768:
        out["x"] = raw_x
        out["y"] = raw_y
    else:
        out["x"] = None
        out["y"] = None

    out["collapsed"] = _parse_bool(raw.get("collapsed"), False)

    raw_sections = raw.get("sections")
    sections = dict(DEFAULT_SECTIONS)
    if isinstance(raw_sections, dict):
        for key, default_val in DEFAULT_SECTIONS.items():
            sections[key] = _parse_bool(raw_sections.get(key), default_val)
    out["sections"] = sections
    out["schema_version"] = SCHEMA_VERSION
    return out


def load_overlay_prefs(prefs_path: Path | str | None = None) -> dict[str, Any]:
    """Load HUD preferences from disk; never raises on missing or corrupted files."""
    path = get_prefs_path(prefs_path)
    try:
        if not path.exists():
            return default_overlay_prefs()
        text = path.read_text(encoding="utf-8")
        data = json.loads(text)
    except Exception:
        return default_overlay_prefs()
    return sanitize_overlay_prefs(data)


def save_overlay_prefs(
    prefs: dict[str, Any],
    prefs_path: Path | str | None = None,
) -> dict[str, Any]:
    """Sanitize and atomically persist HUD preferences via same-dir temp file + ``os.replace``."""
    sanitized = sanitize_overlay_prefs(prefs)
    path = get_prefs_path(prefs_path)
    tmp_path: str | None = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(sanitized, ensure_ascii=False, indent=2) + "\n"
        fd, tmp_path = tempfile.mkstemp(
            prefix=f".{path.name}.",
            suffix=".tmp",
            dir=str(path.parent),
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
        except Exception:
            try:
                os.close(fd)
            except OSError:
                pass
            raise
        os.replace(tmp_path, path)
        tmp_path = None
    except Exception:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
    return sanitized


def clamp_window_geometry(
    x: int | float | None,
    y: int | float | None,
    w: int | float,
    h: int | float,
    work_area: tuple[int, int, int, int] | list[int] | None,
    dpi_scale: float = 1.0,
    *,
    min_width: int = MIN_WIDTH,
    min_height: int = 120,
    margin: int = 8,
) -> tuple[int, int, int, int]:
    """Clamp ``(x, y, w, h)`` so the HUD stays fully inside ``work_area`` without clipping.

    Returns ``(clamped_x, clamped_y, clamped_w, clamped_h)``.
    """
    wa_l, wa_t, wa_r, wa_b = 0, 0, 1920, 1040
    if isinstance(work_area, (tuple, list)) and len(work_area) == 4:
        parsed = [_parse_finite_int(v) for v in work_area]
        if all(v is not None for v in parsed):
            l_, t_, r_, b_ = (int(parsed[0]), int(parsed[1]), int(parsed[2]), int(parsed[3]))  # type: ignore[arg-type]
            if r_ > l_ and b_ > t_:
                wa_l, wa_t, wa_r, wa_b = l_, t_, r_, b_

    scale = _parse_finite_float(dpi_scale)
    if scale is None or scale <= 0:
        scale = 1.0
    scale = max(0.75, min(3.0, scale))

    wa_w = max(1, wa_r - wa_l)
    wa_h = max(1, wa_b - wa_t)

    eff_margin = max(0, int(round(margin * scale)))
    if wa_w <= 2 * eff_margin + 200:
        eff_margin_x = 0
    else:
        eff_margin_x = eff_margin
    if wa_h <= 2 * eff_margin + 120:
        eff_margin_y = 0
    else:
        eff_margin_y = eff_margin

    max_w = max(120, wa_w - 2 * eff_margin_x)
    max_h = max(80, wa_h - 2 * eff_margin_y)

    scaled_min_w = int(round(max(120, min_width) * min(scale, 1.5)))
    scaled_min_h = int(round(max(80, min_height) * min(scale, 1.5)))
    eff_min_w = min(scaled_min_w, max_w)
    eff_min_h = min(scaled_min_h, max_h)

    raw_w = _parse_finite_int(w)
    raw_h = _parse_finite_int(h)
    target_w = DEFAULT_WIDTH if raw_w is None else raw_w
    target_h = DEFAULT_HEIGHT if raw_h is None else raw_h

    cw = max(eff_min_w, min(target_w, max_w))
    ch = max(eff_min_h, min(target_h, max_h))

    min_x = wa_l + eff_margin_x
    max_x = max(min_x, wa_r - eff_margin_x - cw)
    min_y = wa_t + eff_margin_y
    max_y = max(min_y, wa_b - eff_margin_y - ch)

    raw_x = _parse_finite_int(x)
    raw_y = _parse_finite_int(y)
    cx = min_x if raw_x is None else max(min_x, min(raw_x, max_x))
    cy = min_y if raw_y is None else max(min_y, min(raw_y, max_y))

    return int(cx), int(cy), int(cw), int(ch)


def get_monitor_work_area(
    point: tuple[int, int] | None = None,
    hwnd: int = 0,
    fallback_size: tuple[int, int] = (1920, 1080),
) -> tuple[tuple[int, int, int, int], float]:
    """Return ``((left, top, right, bottom), dpi_scale)`` for the target monitor's work area."""
    fb_w = max(320, int(fallback_size[0] or 1920))
    fb_h = max(240, int(fallback_size[1] or 1080))
    work_area = (0, 0, fb_w, max(200, fb_h - 40))
    dpi_scale = 1.0

    if sys.platform != "win32":
        return work_area, dpi_scale

    try:
        user32 = ctypes.windll.user32

        class _MONITORINFO(ctypes.Structure):
            _fields_ = [
                ("cbSize", wintypes.DWORD),
                ("rcMonitor", wintypes.RECT),
                ("rcWork", wintypes.RECT),
                ("dwFlags", wintypes.DWORD),
            ]

        MONITOR_DEFAULTTONEAREST = 2
        hmon = None
        if point is not None:
            pt = wintypes.POINT(int(point[0]), int(point[1]))
            user32.MonitorFromPoint.argtypes = [wintypes.POINT, wintypes.DWORD]
            user32.MonitorFromPoint.restype = wintypes.HMONITOR
            hmon = user32.MonitorFromPoint(pt, MONITOR_DEFAULTTONEAREST)
        elif hwnd:
            user32.MonitorFromWindow.argtypes = [wintypes.HWND, wintypes.DWORD]
            user32.MonitorFromWindow.restype = wintypes.HMONITOR
            hmon = user32.MonitorFromWindow(wintypes.HWND(hwnd), MONITOR_DEFAULTTONEAREST)

        if hmon:
            mi = _MONITORINFO()
            mi.cbSize = ctypes.sizeof(_MONITORINFO)
            user32.GetMonitorInfoW.argtypes = [wintypes.HMONITOR, ctypes.POINTER(_MONITORINFO)]
            user32.GetMonitorInfoW.restype = wintypes.BOOL
            if user32.GetMonitorInfoW(hmon, ctypes.byref(mi)):
                rc = mi.rcWork
                if rc.right > rc.left and rc.bottom > rc.top:
                    work_area = (int(rc.left), int(rc.top), int(rc.right), int(rc.bottom))
        else:
            SPI_GETWORKAREA = 0x0030
            rc = wintypes.RECT()
            if user32.SystemParametersInfoW(SPI_GETWORKAREA, 0, ctypes.byref(rc), 0):
                if rc.right > rc.left and rc.bottom > rc.top:
                    work_area = (int(rc.left), int(rc.top), int(rc.right), int(rc.bottom))

        # Query DPI scale safely (Windows 10 1607+ GetDpiForWindow / GetDpiForSystem)
        dpi = 96
        if hwnd and hasattr(user32, "GetDpiForWindow"):
            try:
                user32.GetDpiForWindow.argtypes = [wintypes.HWND]
                user32.GetDpiForWindow.restype = wintypes.UINT
                val = int(user32.GetDpiForWindow(wintypes.HWND(hwnd)) or 0)
                if val >= 72:
                    dpi = val
            except Exception:
                pass
        elif hasattr(user32, "GetDpiForSystem"):
            try:
                user32.GetDpiForSystem.restype = wintypes.UINT
                val = int(user32.GetDpiForSystem() or 0)
                if val >= 72:
                    dpi = val
            except Exception:
                pass
        dpi_scale = max(0.75, min(3.0, round(dpi / 96.0, 2)))
    except Exception:
        pass

    return work_area, dpi_scale
