"""Cross-software screen locator: target window detection, fast local RapidOCR, and icon matching.

Zero cloud calls during interactive guidance — local region OCR runs in ~100-160ms,
OpenCV icon template matching in ~20ms. All software layout hints come from profiles/*.json.
"""

from __future__ import annotations

import ctypes
import os
import re
import sys
import time
from ctypes import wintypes
from dataclasses import dataclass
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

import cv2
import mss
import numpy as np

from config import ICONS_DIR
from core.frame_ocr import get_ocr_engine, get_ocr_regions

_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_PATH_SPLIT_RE = re.compile(r"(?:->|[>→])+")

# Top-level menu bar labels across AE / Blender / Houdini (cleaned lowercase)
_MENU_ROOT_LABELS = {
    "文件",
    "编辑",
    "合成",
    "图层",
    "效果",
    "动画",
    "视图",
    "窗口",
    "帮助",
    "渲染",
    "资产",
    "file",
    "edit",
    "render",
    "assets",
    "windows",
    "window",
    "help",
    "view",
    "layer",
    "effect",
    "composition",
    "animation",
    "desktop",
    "take",
}


@dataclass
class TargetWindow:
    hwnd: int
    title: str
    rect: tuple[int, int, int, int]  # (left, top, right, bottom) in physical pixels
    matched_app: bool = True


@dataclass
class LocateHit:
    rect: tuple[int, int, int, int]  # (x1, y1, x2, y2) in physical screen coordinates
    matched_text: str
    score: float
    elapsed_ms: float
    method: str  # "ocr_local" | "ocr_window" | "icon"
    relay_stage: str = "target"  # "target" | "expand_parent"
    relay_hint: str = ""


def enable_dpi_awareness() -> None:
    """Ensure physical pixel alignment across Win32 rects, mss capture, and layered overlays."""
    if sys.platform != "win32":
        return
    try:
        # Prefer Win10+ Per-Monitor V2 DPI awareness (-4)
        ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
        return
    except Exception:
        pass
    try:
        # Fallback: PROCESS_PER_MONITOR_DPI_AWARE = 2
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def get_primary_screen_rect() -> tuple[int, int, int, int]:
    if sys.platform != "win32":
        return (0, 0, 1920, 1080)
    user32 = ctypes.windll.user32
    w = int(user32.GetSystemMetrics(0))
    h = int(user32.GetSystemMetrics(1))
    return (0, 0, max(640, w), max(480, h))


def get_virtual_screen_rect() -> tuple[int, int, int, int]:
    """Return full multi-monitor virtual desktop bounding box (supports negative coordinates)."""
    if sys.platform != "win32":
        return get_primary_screen_rect()
    try:
        user32 = ctypes.windll.user32
        vx = int(user32.GetSystemMetrics(76))  # SM_XVIRTUALSCREEN
        vy = int(user32.GetSystemMetrics(77))  # SM_YVIRTUALSCREEN
        vw = int(user32.GetSystemMetrics(78))  # SM_CXVIRTUALSCREEN
        vh = int(user32.GetSystemMetrics(79))  # SM_CYVIRTUALSCREEN
        if vw >= 640 and vh >= 480:
            return (vx, vy, vx + vw, vy + vh)
    except Exception:
        pass
    return get_primary_screen_rect()


def get_window_visible_rect(hwnd: int) -> tuple[int, int, int, int] | None:
    """Return visible window bounds excluding invisible DWM resize shadows where supported."""
    if sys.platform != "win32" or not hwnd:
        return None
    rect = wintypes.RECT()
    try:
        # DWMWA_EXTENDED_FRAME_BOUNDS = 9
        hr = ctypes.windll.dwmapi.DwmGetWindowAttribute(
            wintypes.HWND(hwnd),
            ctypes.c_uint(9),
            ctypes.byref(rect),
            ctypes.sizeof(rect),
        )
        if hr == 0 and rect.right > rect.left + 20 and rect.bottom > rect.top + 20:
            return (int(rect.left), int(rect.top), int(rect.right), int(rect.bottom))
    except Exception:
        pass
    try:
        if ctypes.windll.user32.GetWindowRect(wintypes.HWND(hwnd), ctypes.byref(rect)):
            if rect.right > rect.left + 20 and rect.bottom > rect.top + 20:
                return (int(rect.left), int(rect.top), int(rect.right), int(rect.bottom))
    except Exception:
        pass
    return None


def get_wisp_window_rects() -> list[tuple[int, int, int, int]]:
    """Return screen rects of visible windows owned strictly by THIS Wisp process PID.

    Never matches arbitrary external browser/editor windows whose title happens to contain 'Wisp'.
    """
    if sys.platform != "win32":
        return []
    user32 = ctypes.windll.user32
    EnumWindowsProc = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)
    own_pid = os.getpid()
    rects: list[tuple[int, int, int, int]] = []

    def _cb(hwnd: int, _lparam: int) -> bool:
        try:
            if not user32.IsWindowVisible(hwnd) or user32.IsIconic(hwnd):
                return True
            pid = wintypes.DWORD(0)
            user32.GetWindowThreadProcessId(wintypes.HWND(hwnd), ctypes.byref(pid))
            if int(pid.value) != own_pid:
                return True
            r = get_window_visible_rect(int(hwnd))
            if r is not None:
                rects.append(r)
        except Exception:
            pass
        return True

    try:
        user32.EnumWindows(EnumWindowsProc(_cb), 0)
    except Exception:
        pass
    return rects


def get_cursor_pos() -> tuple[int, int] | None:
    """Return current physical mouse cursor position (x, y) on Windows, or None."""
    if sys.platform != "win32":
        return None
    try:
        pt = wintypes.POINT()
        if ctypes.windll.user32.GetCursorPos(ctypes.byref(pt)):
            return (int(pt.x), int(pt.y))
    except Exception:
        pass
    return None


def resolve_panel_rect_phys(
    panel_hint: str,
    win_rect: tuple[int, int, int, int],
    ui_anchors: dict[str, Any] | None = None,
    profile: dict[str, Any] | None = None,
) -> tuple[int, int, int, int] | None:
    """Resolve the physical screen rectangle of a named panel, preferring native bridge anchors."""
    hint = (panel_hint or "").strip().lower()
    if not hint:
        return None

    # 1. Native bridge pane rects (exact physical bounds from Houdini HOM)
    if isinstance(ui_anchors, dict):
        panes = ui_anchors.get("panes") or []
        want_types: tuple[str, ...] = ()
        if any(k in hint for k in ("scene", "视口", "viewport")):
            want_types = ("sceneviewer",)
        elif any(k in hint for k in ("network", "节点", "网络")):
            want_types = ("networkeditor",)
        elif any(k in hint for k in ("param", "parm", "参数")):
            want_types = ("parm",)

        if want_types:
            candidates = [
                p
                for p in panes
                if isinstance(p, dict)
                and str(p.get("type") or "").strip().lower() in want_types
                and isinstance(p.get("rect_physical"), (list, tuple))
                and len(p["rect_physical"]) == 4
            ]
            if candidates:
                chosen = next((p for p in candidates if p.get("is_current")), candidates[0])
                x1, y1, x2, y2 = (int(v) for v in chosen["rect_physical"])
                if x2 > x1 + 20 and y2 > y1 + 20:
                    return (x1, y1, x2, y2)

    # 2. Fallback to profile panel_rois / _choose_local_roi
    panel_rois = (profile or {}).get("panel_rois") or {}
    wx1, wy1, wx2, wy2 = win_rect
    ww, wh = max(1, wx2 - wx1), max(1, wy2 - wy1)
    if isinstance(panel_rois, dict):
        for rk, rv in panel_rois.items():
            rkl = str(rk).lower()
            if (rkl == hint or rkl in hint or hint in rkl) and isinstance(rv, (list, tuple)) and len(rv) == 4:
                return (
                    int(round(wx1 + float(rv[0]) * ww)),
                    int(round(wy1 + float(rv[1]) * wh)),
                    int(round(wx1 + float(rv[2]) * ww)),
                    int(round(wy1 + float(rv[3]) * wh)),
                )
    if any(k in hint for k in ("scene", "视口", "network", "节点", "param", "参数", "shelf", "工具架")):
        return _choose_local_roi(win_rect, panel_hint, profile)
    return None


def is_cursor_in_expected_panel(
    panel_hint: str,
    win_rect: tuple[int, int, int, int],
    *,
    ui_anchors: dict[str, Any] | None = None,
    profile: dict[str, Any] | None = None,
    cursor_pos: tuple[int, int] | None = None,
) -> bool:
    """Return True if the mouse cursor lies inside the expected panel rect (when panel_hint is known)."""
    if not (panel_hint or "").strip():
        return True
    pos = cursor_pos if cursor_pos is not None else get_cursor_pos()
    if pos is None:
        return True
    rect = resolve_panel_rect_phys(panel_hint, win_rect, ui_anchors=ui_anchors, profile=profile)
    if rect is None:
        return True
    x1, y1, x2, y2 = rect
    # Allow slight 8px border tolerance
    return (x1 - 8) <= pos[0] <= (x2 + 8) and (y1 - 8) <= pos[1] <= (y2 + 8)


def is_target_window_foreground(profile: dict[str, Any] | None) -> bool:
    """Return True if the active foreground window matches profile['window_title_keywords'].

    Always excludes Wisp's own windows. Falls back to True when keywords are empty or off Windows.
    """
    keywords = [
        str(k).strip().lower()
        for k in ((profile or {}).get("window_title_keywords") or [])
        if str(k).strip()
    ]
    if not keywords:
        return True
    if sys.platform != "win32":
        return True

    try:
        user32 = ctypes.windll.user32
        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return False
        length = user32.GetWindowTextLengthW(hwnd)
        if length <= 0:
            return False
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buf, length + 1)
        title = buf.value or ""
        if "wisp" in title.lower():
            return False
        low = title.lower()
        return any(kw in low for kw in keywords)
    except Exception:
        return False


def find_target_window(profile: dict[str, Any] | None) -> TargetWindow:
    """Locate the target creative software window using profile['window_title_keywords']."""
    screen_rect = get_primary_screen_rect()
    if sys.platform != "win32":
        return TargetWindow(hwnd=0, title="主屏幕", rect=screen_rect, matched_app=False)

    keywords = [
        str(k).strip().lower()
        for k in ((profile or {}).get("window_title_keywords") or [])
        if str(k).strip()
    ]
    if not keywords:
        return TargetWindow(hwnd=0, title="主屏幕", rect=screen_rect, matched_app=False)

    user32 = ctypes.windll.user32
    EnumWindowsProc = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)
    candidates: list[TargetWindow] = []

    def _cb(hwnd: int, _lparam: int) -> bool:
        if not user32.IsWindowVisible(hwnd) or user32.IsIconic(hwnd):
            return True
        length = user32.GetWindowTextLengthW(hwnd)
        if length <= 0:
            return True
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buf, length + 1)
        title = buf.value
        if "Wisp" in title:
            return True
        low = title.lower()
        if any(kw in low for kw in keywords):
            vis_rect = get_window_visible_rect(int(hwnd))
            if vis_rect is not None:
                w = vis_rect[2] - vis_rect[0]
                h = vis_rect[3] - vis_rect[1]
                if w >= 300 and h >= 200:
                    candidates.append(
                        TargetWindow(
                            hwnd=int(hwnd),
                            title=title,
                            rect=vis_rect,
                            matched_app=True,
                        )
                    )
        return True

    user32.EnumWindows(EnumWindowsProc(_cb), 0)
    if candidates:
        # Prefer the largest visible matching window (main app window vs small floating toolbars)
        candidates.sort(key=lambda w: (w.rect[2] - w.rect[0]) * (w.rect[3] - w.rect[1]), reverse=True)
        return candidates[0]

    return TargetWindow(hwnd=0, title="当前屏幕", rect=screen_rect, matched_app=False)


def _grab_region_bgr(
    rect: tuple[int, int, int, int],
    exclude_rects: list[tuple[int, int, int, int]] | None = None,
) -> tuple[np.ndarray, tuple[int, int]]:
    """Capture a screen rectangle via mss (multi-monitor safe) and mask out any Wisp self-windows."""
    sx1, sy1, sx2, sy2 = get_virtual_screen_rect()
    x1 = max(sx1, min(sx2 - 10, int(rect[0])))
    y1 = max(sy1, min(sy2 - 10, int(rect[1])))
    x2 = max(x1 + 10, min(sx2, int(rect[2])))
    y2 = max(y1 + 10, min(sy2, int(rect[3])))

    mon = {"left": x1, "top": y1, "width": x2 - x1, "height": y2 - y1}
    with mss.MSS() as sct:
        shot = sct.grab(mon)
        bgra = np.array(shot, dtype=np.uint8)
    bgr = bgra[:, :, :3].copy()

    # Mask out Wisp's own UI rectangles so RapidOCR/matching NEVER falsely hits Wisp's own text
    mask_rects = exclude_rects if exclude_rects is not None else get_wisp_window_rects()
    if mask_rects:
        bh, bw = bgr.shape[:2]
        for ex1, ey1, ex2, ey2 in mask_rects:
            ix1 = max(0, int(ex1) - x1)
            iy1 = max(0, int(ey1) - y1)
            ix2 = min(bw, int(ex2) - x1)
            iy2 = min(bh, int(ey2) - y1)
            if ix2 > ix1 and iy2 > iy1:
                bgr[iy1:iy2, ix1:ix2] = (20, 22, 26)
    return bgr, (x1, y1)


def _clean_match_str(text: str) -> str:
    return re.sub(r"[\s·•:：\-_（）()\[\]【】,.，。°%]+", "", text).lower()


def _has_enough_chars_for_partial(cleaned: str) -> bool:
    cjk_count = len(_CJK_RE.findall(cleaned))
    if cjk_count > 0:
        return cjk_count >= 2
    return len(cleaned) >= 3


def _score_text_match(
    candidate: str,
    query_variants: list[str],
    exact_preferred: bool = False,
) -> float:
    """Score OCR candidate text against single-target query variants.

    Guards strictly against:
    - Short OCR noise reverse-matching long queries (e.g. 'et' vs 'Detect Collisions' -> 0.0)
    - Substring bleed on short/menu labels (e.g. '效果' vs '效果控件' when exact_preferred=True)
    """
    cand = _clean_match_str(candidate)
    if not cand:
        return 0.0
    cand_partial_ok = _has_enough_chars_for_partial(cand)

    best = 0.0
    for q in query_variants:
        qc = _clean_match_str(q)
        if not qc:
            continue

        if cand == qc:
            return 1.0

        if qc in cand:
            ratio = len(qc) / max(1, len(cand))
            if exact_preferred:
                # Strongly penalize extra characters so top-menu '效果' never hits '效果控件'
                if ratio >= 0.45:
                    best = max(best, 0.62 + 0.15 * min(1.0, ratio))
                else:
                    best = max(best, 0.35 + 0.20 * ratio)
            else:
                if ratio >= 0.45:
                    best = max(best, 0.76 + 0.16 * min(1.0, ratio))
                else:
                    best = max(best, 0.40 + 0.20 * ratio)
        elif cand in qc:
            # Reverse containment: candidate is shorter than query.
            # Require >=3 chars (or >=2 CJK chars) AND >=60% length coverage.
            ratio = len(cand) / max(1, len(qc))
            if cand_partial_ok and ratio >= 0.60:
                if exact_preferred:
                    best = max(best, 0.58 + 0.15 * min(1.0, ratio))
                else:
                    best = max(best, 0.70 + 0.16 * min(1.0, ratio))
            else:
                continue
        else:
            if not cand_partial_ok:
                continue
            len_ratio = min(len(cand), len(qc)) / max(1, max(len(cand), len(qc)))
            if len_ratio < 0.55:
                continue
            sim = SequenceMatcher(None, qc, cand).ratio()
            if exact_preferred:
                if sim >= 0.85:
                    best = max(best, sim * 0.82)
            else:
                if sim >= 0.68:
                    best = max(best, sim * 0.90)

    return round(best, 4)


def split_ui_path(target_text: str) -> list[str]:
    """Split hierarchical UI path strings like '效果 > 模糊和锐化 > 方向模糊' into ordered levels."""
    raw = (target_text or "").strip()
    if not raw:
        return []
    parts = [p.strip() for p in _PATH_SPLIT_RE.split(raw) if p.strip()]
    return parts if parts else [raw]


def _build_query_variants(target_text: str) -> list[str]:
    """Build variants for a SINGLE UI label (never flattens parent path levels)."""
    raw = (target_text or "").strip()
    if not raw:
        return []
    variants = [raw]
    # Strip English/Chinese parenthetical aliases only
    no_paren = re.sub(r"[（(][^）)]+[）)]", "", raw).strip()
    if no_paren and no_paren not in variants:
        variants.append(no_paren)
    return variants


def _looks_like_menu_root(label: str) -> bool:
    cleaned = _clean_match_str(label)
    return cleaned in _MENU_ROOT_LABELS


def _choose_local_roi(
    win_rect: tuple[int, int, int, int],
    panel_hint: str,
    profile: dict[str, Any] | None,
) -> tuple[int, int, int, int]:
    """Select the fastest high-probability sub-region inside the software window."""
    wx1, wy1, wx2, wy2 = win_rect
    ww = max(1, wx2 - wx1)
    wh = max(1, wy2 - wy1)
    hint = (panel_hint or "").lower()

    panel_rois = (profile or {}).get("panel_rois") or {}
    if isinstance(panel_rois, dict) and hint:
        for rk, rv in panel_rois.items():
            if rk.lower() == hint or rk.lower() in hint:
                if isinstance(rv, (list, tuple)) and len(rv) == 4:
                    box = [float(rv[0]), float(rv[1]), float(rv[2]), float(rv[3])]
                    return (
                        int(wx1 + box[0] * ww),
                        int(wy1 + box[1] * wh),
                        int(wx1 + box[2] * ww),
                        int(wy1 + box[3] * wh),
                    )

    if any(k in hint for k in ("时间轴", "timeline", "图层")):
        box = [0.0, 0.55, 0.65, 1.0]
    elif any(k in hint for k in ("菜单", "menu", "顶部")):
        # Strictly left half of the top menu bar to avoid tabs below or workspace tabs on the right
        box = [0.0, 0.0, 0.45, 0.06]
    elif any(k in hint for k in ("shelf", "工具架")):
        # Left half of top shelf bar first so 1:1 OCR never downscales tiny shelf labels to blur
        box = [0.0, 0.025, 0.52, 0.115]
    elif any(k in hint for k in ("scene_view", "scene view", "视口")):
        box = [0.0, 0.10, 0.68, 0.90]
    elif any(k in hint for k in ("network", "节点")):
        box = [0.50, 0.45, 1.0, 0.96]
    elif any(k in hint for k in ("项目", "project", "大纲", "outliner")):
        box = [0.0, 0.04, 0.42, 0.76]
    else:
        regions = get_ocr_regions(profile)
        px1, py1, px2, py2 = regions["param_panel"]
        # Expand slightly for real desktop margins
        box = [
            max(0.0, px1 - 0.02),
            max(0.0, py1 - 0.02),
            min(1.0, px2 + 0.04),
            min(1.0, py2 + 0.06),
        ]

    return (
        int(wx1 + box[0] * ww),
        int(wy1 + box[1] * wh),
        int(wx1 + box[2] * ww),
        int(wy1 + box[3] * wh),
    )


def _choose_menu_dropdown_roi(win_rect: tuple[int, int, int, int]) -> tuple[int, int, int, int]:
    """Sub-region covering open top-bar dropdown menus and cascading submenus."""
    wx1, wy1, wx2, wy2 = win_rect
    ww = max(1, wx2 - wx1)
    wh = max(1, wy2 - wy1)
    return (
        int(wx1 + 0.0 * ww),
        int(wy1 + 0.03 * wh),
        int(wx1 + 0.68 * ww),
        int(wy1 + 0.88 * wh),
    )


def _run_ocr_search(
    bgr: np.ndarray,
    origin: tuple[int, int],
    query_variants: list[str],
    max_side: int = 860,
    exact_preferred: bool = False,
    min_score: float | None = None,
) -> tuple[tuple[int, int, int, int], str, float] | None:
    h, w = bgr.shape[:2]
    scale = 1.0
    if max(h, w) > max_side:
        scale = max_side / float(max(h, w))
        work = cv2.resize(bgr, (int(w * scale), int(h * scale)), interpolation=cv2.INTER_AREA)
    else:
        work = bgr

    import core.frame_ocr as _frame_ocr

    engine = get_ocr_engine()
    ocr_lock = getattr(_frame_ocr, "_OCR_LOCK", None)
    if ocr_lock is not None:
        with ocr_lock:
            res, _ = engine(work)
    else:
        res, _ = engine(work)
    if not res:
        return None

    threshold = min_score if min_score is not None else (0.78 if exact_preferred else 0.72)
    best_hit: tuple[tuple[int, int, int, int], str, float] | None = None
    best_score = 0.0
    ox, oy = origin

    for box, text, conf in res:
        if float(conf or 0.0) < 0.45:
            continue
        match_score = _score_text_match(
            str(text or ""),
            query_variants,
            exact_preferred=exact_preferred,
        )
        if match_score > best_score and match_score >= threshold:
            xs = [float(p[0]) / scale for p in box]
            ys = [float(p[1]) / scale for p in box]
            rect = (
                int(round(ox + min(xs))) - 6,
                int(round(oy + min(ys))) - 4,
                int(round(ox + max(xs))) + 6,
                int(round(oy + max(ys))) + 4,
            )
            best_score = match_score
            best_hit = (rect, str(text).strip(), round(match_score, 3))

    return best_hit


def _expand_shelf_icon_rect(
    text_rect: tuple[int, int, int, int],
    win_rect: tuple[int, int, int, int],
    dpi_scale: float = 1.0,
) -> tuple[int, int, int, int]:
    """Expand a top-shelf OCR text box upward so the highlight encloses both 3D icon and text label."""
    x1, y1, x2, y2 = text_rect
    scale = max(1.0, float(dpi_scale or 1.0))
    icon_h = int(round(30 * scale))
    pad_x = int(round(4 * scale))
    wy1 = int(win_rect[1])
    return (max(int(win_rect[0]), x1 - pad_x), max(wy1, y1 - icon_h), min(int(win_rect[2]), x2 + pad_x), y2 + 2)


def _expand_param_input_rect(
    label_rect: tuple[int, int, int, int],
    roi_rect: tuple[int, int, int, int],
    dpi_scale: float = 1.0,
) -> tuple[int, int, int, int]:
    """Extend a parameter label box to the right so it also encompasses the adjacent value input field."""
    x1, y1, x2, y2 = label_rect
    rx2 = int(roi_rect[2])
    scale = max(1.0, float(dpi_scale or 1.0))
    # Extend rightward by ~180px * dpi (bounded by panel right edge) to cover numeric/vector fields
    ext_x2 = min(rx2 - 6, max(x2 + int(round(90 * scale)), x2 + int(round(160 * scale))))
    if ext_x2 > x2 + 12:
        return (x1, y1 - 2, ext_x2, y2 + 2)
    return label_rect


def locate_progressive_target(
    ui_path: list[str],
    panel_hint: str = "",
    profile: dict[str, Any] | None = None,
    win_rect: tuple[int, int, int, int] | None = None,
    explicit_roi: tuple[int, int, int, int] | None = None,
    folder_chain: list[dict[str, Any]] | None = None,
    *,
    is_shelf_button: bool = False,
    expand_param_input: bool = False,
    dpi_scale: float = 1.0,
) -> LocateHit | None:
    """Locate a UI target via strict ordered progressive relay (never flattens multi-level paths).

    Rule 1 (Native collapse state first):
      If `folder_chain` reports any collapsed ancestor folder, locate ONLY the outermost
      collapsed folder within `explicit_roi` (or param panel ROI) and return
      `relay_stage="expand_parent"`. Never fall back to full-screen scans.

    Rule 2 (Ordered progressive relay):
      Search ONLY the leaf target `Lk` first. If not visible, walk upward `L(k-1) -> L0`
      searching ONE level at a time so the user is guided to open/expand the deepest visible
      parent first. Full-window fallback is strictly disabled for multi-level/menu/explicit-ROI
      targets and only allowed with high threshold (>=0.85) for single non-menu labels.
    """
    clean_path = [str(p).strip() for p in (ui_path or []) if str(p).strip()]
    if not clean_path and not folder_chain:
        return None

    t0 = time.perf_counter()
    if win_rect is None:
        win_rect = find_target_window(profile).rect

    base_roi = explicit_roi if explicit_roi is not None else _choose_local_roi(win_rect, panel_hint, profile)

    # --- Rule 1: Native collapsed folder takes strict priority ---
    if folder_chain:
        for folder in folder_chain:
            if not isinstance(folder, dict):
                continue
            if not bool(folder.get("expanded", True)):
                parent_name = str(folder.get("name") or "").strip()
                if not parent_name:
                    continue
                variants = _build_query_variants(parent_name)
                if not variants:
                    return None
                exact_pref = len(_clean_match_str(parent_name)) <= 2
                bgr_local, origin_local = _grab_region_bgr(base_roi)
                hit = _run_ocr_search(
                    bgr_local,
                    origin_local,
                    variants,
                    max_side=820,
                    exact_preferred=exact_pref,
                )
                if hit is not None:
                    rect, matched, score = hit
                    return LocateHit(
                        rect=rect,
                        matched_text=matched,
                        score=score,
                        elapsed_ms=(time.perf_counter() - t0) * 1000.0,
                        method="ocr_local",
                        relay_stage="expand_parent",
                        relay_hint=f"请先点击展开「{parent_name}」，展开后再按 Alt+R 定位子项",
                    )
                # Collapsed parent not found in local ROI: return None rather than scanning wildly
                return None

    if not clean_path:
        return None

    hint_low = (panel_hint or "").lower()
    is_menu_hint = any(k in hint_low for k in ("菜单", "menu", "顶部"))
    is_shelf_hint = is_shelf_button or any(k in hint_low for k in ("shelf", "工具架"))
    root_is_menu = (not is_shelf_hint) and (is_menu_hint or _looks_like_menu_root(clean_path[0]))
    strict_menu_roi = _choose_local_roi(win_rect, "menu", profile)
    dropdown_roi = _choose_menu_dropdown_roi(win_rect)

    # Cache region grabs per ROI rect so we don't recapture the same screen box repeatedly
    grab_cache: dict[tuple[int, int, int, int], tuple[np.ndarray, tuple[int, int]]] = {}

    def _get_grab(roi: tuple[int, int, int, int]) -> tuple[np.ndarray, tuple[int, int]]:
        if roi not in grab_cache:
            grab_cache[roi] = _grab_region_bgr(roi)
        return grab_cache[roi]

    # --- Rule 2-Shelf: 1:1 split shelf OCR (left half -> right half) + upward expansion to cover icon ---
    if is_shelf_hint and clean_path:
        wx1, wy1, wx2, wy2 = win_rect
        ww, wh = max(1, wx2 - wx1), max(1, wy2 - wy1)
        shelf_y1 = int(round(wy1 + 0.022 * wh))
        shelf_y2 = int(round(wy1 + 0.125 * wh))
        half_x = wx1 + int(round(0.52 * ww))
        shelf_rois = [
            (wx1, shelf_y1, half_x, shelf_y2),
            (wx1 + int(round(0.46 * ww)), shelf_y1, wx2, shelf_y2),
        ]
        leaf = clean_path[-1]
        leaf_variants = _build_query_variants(leaf)
        for s_roi in shelf_rois:
            bgr_s, orig_s = _get_grab(s_roi)
            hit_s = _run_ocr_search(
                bgr_s,
                orig_s,
                leaf_variants,
                max_side=1400,
                exact_preferred=(len(_clean_match_str(leaf)) <= 2),
            )
            if hit_s is not None:
                rect, matched, score = hit_s
                full_btn_rect = _expand_shelf_icon_rect(rect, win_rect, dpi_scale=dpi_scale)
                return LocateHit(
                    rect=full_btn_rect,
                    matched_text=matched,
                    score=score,
                    elapsed_ms=(time.perf_counter() - t0) * 1000.0,
                    method="ocr_local",
                    relay_stage="target",
                    relay_hint="",
                )
        # If leaf shelf button not found and a shelf tab parent exists (e.g. ["Create", "Sphere"]), highlight tab!
        if len(clean_path) > 1:
            parent_tab = clean_path[0]
            p_variants = _build_query_variants(parent_tab)
            for s_roi in shelf_rois:
                bgr_s, orig_s = _get_grab(s_roi)
                hit_p = _run_ocr_search(bgr_s, orig_s, p_variants, max_side=1400, exact_preferred=True)
                if hit_p is not None:
                    rect, matched, score = hit_p
                    return LocateHit(
                        rect=rect,
                        matched_text=matched,
                        score=score,
                        elapsed_ms=(time.perf_counter() - t0) * 1000.0,
                        method="ocr_local",
                        relay_stage="expand_parent",
                        relay_hint=f"请先点击顶部工具架页签「{parent_tab}」，再点击「{leaf}」",
                    )
        return None

    # --- Rule 2a: Search leaf target Lk ONLY ---
    leaf = clean_path[-1]
    leaf_variants = _build_query_variants(leaf)
    if leaf_variants:
        if explicit_roi is not None:
            leaf_roi = explicit_roi
        elif len(clean_path) == 1 and root_is_menu:
            leaf_roi = strict_menu_roi
        elif len(clean_path) > 1 and root_is_menu:
            leaf_roi = dropdown_roi
        else:
            leaf_roi = base_roi

        leaf_exact = (len(_clean_match_str(leaf)) <= 2) or (len(clean_path) == 1 and root_is_menu)
        bgr_leaf, origin_leaf = _get_grab(leaf_roi)
        hit = _run_ocr_search(
            bgr_leaf,
            origin_leaf,
            leaf_variants,
            max_side=1200 if explicit_roi is not None else 960,
            exact_preferred=leaf_exact,
        )
        if hit is not None:
            rect, matched, score = hit
            if expand_param_input:
                rect = _expand_param_input_rect(rect, leaf_roi, dpi_scale=dpi_scale)
            return LocateHit(
                rect=rect,
                matched_text=matched,
                score=score,
                elapsed_ms=(time.perf_counter() - t0) * 1000.0,
                method="ocr_local",
                relay_stage="target",
                relay_hint="",
            )

    # --- Rule 2b: Walk upward from L(k-1) down to L0, single level at a time ---
    if len(clean_path) > 1:
        for i in range(len(clean_path) - 2, -1, -1):
            parent_label = clean_path[i]
            child_label = clean_path[i + 1]
            parent_variants = _build_query_variants(parent_label)
            if not parent_variants:
                continue

            if explicit_roi is not None:
                level_roi = explicit_roi
            elif i == 0 and root_is_menu:
                level_roi = strict_menu_roi
            elif root_is_menu:
                level_roi = dropdown_roi
            else:
                level_roi = base_roi

            level_exact = (i == 0 and root_is_menu) or (len(_clean_match_str(parent_label)) <= 2)
            bgr_lvl, origin_lvl = _get_grab(level_roi)
            hit = _run_ocr_search(
                bgr_lvl,
                origin_lvl,
                parent_variants,
                max_side=820,
                exact_preferred=level_exact,
            )
            if hit is not None:
                rect, matched, score = hit
                return LocateHit(
                    rect=rect,
                    matched_text=matched,
                    score=score,
                    elapsed_ms=(time.perf_counter() - t0) * 1000.0,
                    method="ocr_local",
                    relay_stage="expand_parent",
                    relay_hint=f"请先打开/展开「{parent_label}」，再按 Alt+R 定位「{child_label}」",
                )
        # Multi-level path: never scan full window wildly across unrelated panels
        return None

    # --- Rule 2c: Cautious full-window fallback ONLY for single non-menu labels without explicit_roi ---
    if explicit_roi is None and not root_is_menu and leaf_variants:
        bgr_full, origin_full = _grab_region_bgr(win_rect)
        hit_full = _run_ocr_search(
            bgr_full,
            origin_full,
            leaf_variants,
            max_side=1280,
            exact_preferred=(len(_clean_match_str(leaf)) <= 2),
            min_score=0.85,
        )
        if hit_full is not None:
            rect, matched, score = hit_full
            return LocateHit(
                rect=rect,
                matched_text=matched,
                score=score,
                elapsed_ms=(time.perf_counter() - t0) * 1000.0,
                method="ocr_window",
                relay_stage="target",
                relay_hint="",
            )

    return None


def locate_text_on_screen(
    target_text: str,
    panel_hint: str = "",
    profile: dict[str, Any] | None = None,
    win_rect: tuple[int, int, int, int] | None = None,
) -> LocateHit | None:
    """Locate UI label via fast local ROI RapidOCR (~120ms); delegates paths to progressive relay."""
    parts = split_ui_path(target_text)
    if not parts:
        return None
    return locate_progressive_target(
        ui_path=parts,
        panel_hint=panel_hint,
        profile=profile,
        win_rect=win_rect,
    )


def locate_icon_on_screen(
    icon_name: str,
    profile: dict[str, Any] | None = None,
    win_rect: tuple[int, int, int, int] | None = None,
    threshold: float = 0.80,
) -> LocateHit | None:
    """Match a small fixed icon template via local OpenCV (~20ms) if present in assets/icons/."""
    clean = re.sub(r"[^A-Za-z0-9_\-\u4e00-\u9fff]", "_", icon_name.strip())
    if not clean:
        return None
    pid = str((profile or {}).get("id", "ae"))
    candidates = [
        ICONS_DIR / pid / f"{clean}.png",
        ICONS_DIR / f"{clean}.png",
    ]
    tpl_path = next((p for p in candidates if p.exists()), None)
    if tpl_path is None:
        return None

    t0 = time.perf_counter()
    raw = np.fromfile(str(tpl_path), dtype=np.uint8)
    tpl = cv2.imdecode(raw, cv2.IMREAD_COLOR)
    if tpl is None:
        return None

    if win_rect is None:
        win_rect = find_target_window(profile).rect
    bgr, (ox, oy) = _grab_region_bgr(win_rect)
    if bgr.shape[0] < tpl.shape[0] or bgr.shape[1] < tpl.shape[1]:
        return None

    res = cv2.matchTemplate(bgr, tpl, cv2.TM_CCOEFF_NORMED)
    _, max_val, _, max_loc = cv2.minMaxLoc(res)
    if float(max_val) < threshold:
        return None

    th, tw = tpl.shape[:2]
    rect = (
        ox + max_loc[0] - 4,
        oy + max_loc[1] - 4,
        ox + max_loc[0] + tw + 4,
        oy + max_loc[1] + th + 4,
    )
    return LocateHit(
        rect=rect,
        matched_text=icon_name,
        score=round(float(max_val), 3),
        elapsed_ms=(time.perf_counter() - t0) * 1000.0,
        method="icon",
        relay_stage="target",
        relay_hint="",
    )
