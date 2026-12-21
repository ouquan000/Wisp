"""Cross-software screen locator: target window detection, fast local RapidOCR, and icon matching.

Zero cloud calls during interactive guidance — local region OCR runs in ~100-160ms,
OpenCV icon template matching in ~20ms. All software layout hints come from profiles/*.json.
"""

from __future__ import annotations

import ctypes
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


def enable_dpi_awareness() -> None:
    """Ensure physical pixel alignment across Win32 rects, mss capture, and layered overlays."""
    if sys.platform != "win32":
        return
    try:
        # PROCESS_PER_MONITOR_DPI_AWARE = 2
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
            rect = wintypes.RECT()
            if user32.GetWindowRect(hwnd, ctypes.byref(rect)):
                w = rect.right - rect.left
                h = rect.bottom - rect.top
                if w >= 300 and h >= 200:
                    candidates.append(
                        TargetWindow(
                            hwnd=int(hwnd),
                            title=title,
                            rect=(int(rect.left), int(rect.top), int(rect.right), int(rect.bottom)),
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


def _grab_region_bgr(rect: tuple[int, int, int, int]) -> tuple[np.ndarray, tuple[int, int]]:
    """Capture a screen rectangle via mss and return (BGR ndarray, (origin_x, origin_y))."""
    sx1, sy1, sx2, sy2 = get_primary_screen_rect()
    x1 = max(sx1, min(sx2 - 10, int(rect[0])))
    y1 = max(sy1, min(sy2 - 10, int(rect[1])))
    x2 = max(x1 + 10, min(sx2, int(rect[2])))
    y2 = max(y1 + 10, min(sy2, int(rect[3])))

    mon = {"left": x1, "top": y1, "width": x2 - x1, "height": y2 - y1}
    with mss.MSS() as sct:
        shot = sct.grab(mon)
        bgra = np.array(shot, dtype=np.uint8)
    bgr = bgra[:, :, :3].copy()
    return bgr, (x1, y1)


def _clean_match_str(text: str) -> str:
    return re.sub(r"[\s·•:：\-_（）()\[\]【】,.，。°%]+", "", text).lower()


def _score_text_match(candidate: str, query_variants: list[str]) -> float:
    cand = _clean_match_str(candidate)
    if not cand:
        return 0.0
    best = 0.0
    for q in query_variants:
        qc = _clean_match_str(q)
        if not qc:
            continue
        if cand == qc:
            return 1.0
        if qc in cand:
            # Prefer tight matches over huge lines containing the word
            ratio = len(qc) / max(1, len(cand))
            best = max(best, 0.86 + 0.12 * min(1.0, ratio))
        elif cand in qc and len(cand) >= 2:
            ratio = len(cand) / max(1, len(qc))
            best = max(best, 0.72 + 0.14 * min(1.0, ratio))
        else:
            sim = SequenceMatcher(None, qc, cand).ratio()
            if sim >= 0.62:
                best = max(best, sim * 0.92)
    return best


def _build_query_variants(target_text: str) -> list[str]:
    raw = target_text.strip()
    if not raw:
        return []
    variants = [raw]
    # Handle menu paths like "效果 > 发光" or "时间 -> 冻结帧"
    parts = [p.strip() for p in re.split(r"[>→/\\]+", raw) if p.strip()]
    if len(parts) > 1:
        variants.append(parts[-1])
        variants.extend(parts[:-1])
    # Strip English/Chinese parenthetical aliases
    no_paren = re.sub(r"[（(][^）)]+[）)]", "", raw).strip()
    if no_paren and no_paren not in variants:
        variants.append(no_paren)
    return variants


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

    if any(k in hint for k in ("时间轴", "timeline", "图层")):
        box = [0.0, 0.55, 0.65, 1.0]
    elif any(k in hint for k in ("菜单", "menu", "顶部")):
        box = [0.0, 0.0, 0.65, 0.12]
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


def _run_ocr_search(
    bgr: np.ndarray,
    origin: tuple[int, int],
    query_variants: list[str],
    max_side: int = 860,
) -> tuple[tuple[int, int, int, int], str, float] | None:
    h, w = bgr.shape[:2]
    scale = 1.0
    if max(h, w) > max_side:
        scale = max_side / float(max(h, w))
        work = cv2.resize(bgr, (int(w * scale), int(h * scale)), interpolation=cv2.INTER_AREA)
    else:
        work = bgr

    engine = get_ocr_engine()
    res, _ = engine(work)
    if not res:
        return None

    best_hit: tuple[tuple[int, int, int, int], str, float] | None = None
    best_score = 0.0
    ox, oy = origin

    for box, text, conf in res:
        if float(conf or 0.0) < 0.45:
            continue
        match_score = _score_text_match(str(text or ""), query_variants)
        if match_score > best_score and match_score >= 0.64:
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


def locate_text_on_screen(
    target_text: str,
    panel_hint: str = "",
    profile: dict[str, Any] | None = None,
    win_rect: tuple[int, int, int, int] | None = None,
) -> LocateHit | None:
    """Locate UI label via fast local ROI RapidOCR (~120ms), with full-window fallback."""
    variants = _build_query_variants(target_text)
    if not variants:
        return None

    t0 = time.perf_counter()
    if win_rect is None:
        win_rect = find_target_window(profile).rect

    # Tier 1: fast local ROI (param panel / timeline / menu)
    roi = _choose_local_roi(win_rect, panel_hint, profile)
    bgr_local, origin_local = _grab_region_bgr(roi)
    hit = _run_ocr_search(bgr_local, origin_local, variants, max_side=820)
    if hit is not None:
        rect, matched, score = hit
        return LocateHit(
            rect=rect,
            matched_text=matched,
            score=score,
            elapsed_ms=(time.perf_counter() - t0) * 1000.0,
            method="ocr_local",
        )

    # Tier 2: fallback scan across the full target window (downscaled for speed)
    bgr_full, origin_full = _grab_region_bgr(win_rect)
    hit_full = _run_ocr_search(bgr_full, origin_full, variants, max_side=1280)
    if hit_full is not None:
        rect, matched, score = hit_full
        return LocateHit(
            rect=rect,
            matched_text=matched,
            score=score,
            elapsed_ms=(time.perf_counter() - t0) * 1000.0,
            method="ocr_window",
        )

    return None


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
    )
