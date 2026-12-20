"""Local RapidOCR helper ("reading glasses") for panel text & hardcoded subtitles.

All software-specific crop boxes live in profiles/*.json (`ocr_regions`),
keeping this module 100% cross-software (AE / Blender / Houdini).
"""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
import threading
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Callable

import cv2
import numpy as np

from config import (
    HARD_SUB_MAX_INTERVAL,
    HARD_SUB_MAX_SAMPLES,
    HARD_SUB_MIN_INTERVAL,
    OCR_OPTIONS,
)
from core.models import format_timestamp

ProgressCallback = Callable[[str, int, str], None]

_OCR_LOCK = threading.Lock()
_OCR_ENGINE: Any | None = None

_PTS_RE = re.compile(r"pts_time:([0-9]+(?:\.[0-9]+)?)")
_TIMECODE_RE = re.compile(r"^\d{1,2}:\d{2}(?::\d{2})?(?::\d{2})?$")
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")

# Common software timeline noise words that sometimes enter the bottom strip when no subtitle exists
_UI_NOISE_TOKENS = {
    "源名称",
    "模式",
    "渲染队列",
    "正常",
    "无",
    "父级和链接",
    "活动摄像机",
    "完整",
    "一半",
    "三分之一",
    "四分之一",
}


def get_ocr_engine() -> Any:
    """Lazily initialize and warm up a shared RapidOCR engine with tuned options."""
    global _OCR_ENGINE
    with _OCR_LOCK:
        if _OCR_ENGINE is None:
            from rapidocr_onnxruntime import RapidOCR

            engine = RapidOCR(**OCR_OPTIONS)
            # Warmup once on a tiny dummy image so subsequent calls stay fast
            dummy = np.zeros((64, 240, 3), dtype=np.uint8)
            try:
                engine(dummy)
            except Exception:
                pass
            _OCR_ENGINE = engine
        return _OCR_ENGINE


def _imread_unicode(path: Path) -> np.ndarray | None:
    """Read image safely even when path contains Chinese characters on Windows."""
    try:
        raw = np.fromfile(str(path), dtype=np.uint8)
        if raw.size == 0:
            return None
        return cv2.imdecode(raw, cv2.IMREAD_COLOR)
    except Exception:
        return None


def get_ocr_regions(profile: dict[str, Any] | None) -> dict[str, Any]:
    regions = (profile or {}).get("ocr_regions") or {}
    return {
        "param_panel": regions.get("param_panel") or [0.0, 0.04, 0.36, 0.72],
        "subtitle_bar": regions.get("subtitle_bar") or [0.10, 0.78, 0.90, 0.96],
        "enhance_dark_blue": bool(regions.get("enhance_dark_blue", False)),
    }


def crop_normalized(img: np.ndarray, box: list[float]) -> np.ndarray:
    h, w = img.shape[:2]
    x1 = max(0, min(w - 1, int(round(box[0] * w))))
    y1 = max(0, min(h - 1, int(round(box[1] * h))))
    x2 = max(x1 + 1, min(w, int(round(box[2] * w))))
    y2 = max(y1 + 1, min(h, int(round(box[3] * h))))
    return img[y1:y2, x1:x2]


def _enhance_panel_crop(crop: np.ndarray, enhance_dark_blue: bool) -> np.ndarray:
    """Upscale slightly and lift dark-UI blue parameter values so RapidOCR reads them cleanly."""
    h, w = crop.shape[:2]
    scale = 1.45 if max(h, w) < 620 else 1.15
    up = cv2.resize(crop, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC)
    if not enhance_dark_blue:
        return up
    b, g, r = cv2.split(up)
    bf = b.astype(np.float32)
    gf = g.astype(np.float32)
    rf = r.astype(np.float32)
    b_out = np.clip(bf * 1.35, 0, 255).astype(np.uint8)
    g_out = np.clip(gf * 1.25 + bf * 0.32, 0, 255).astype(np.uint8)
    r_out = np.clip(rf * 1.20 + bf * 0.22, 0, 255).astype(np.uint8)
    return cv2.merge([b_out, g_out, r_out])


def _group_ocr_lines(
    items: list[tuple[Any, str, float]],
    min_score: float = 0.55,
    y_tol: float = 14.0,
) -> list[str]:
    """Group OCR boxes into human-readable rows sorted top-to-bottom, left-to-right."""
    parsed: list[tuple[float, float, str]] = []
    for box, text, score in items:
        clean = re.sub(r"\s+", " ", str(text or "")).strip()
        if not clean or float(score or 0.0) < min_score:
            continue
        xs = [float(p[0]) for p in box]
        ys = [float(p[1]) for p in box]
        parsed.append((sum(ys) / 4.0, min(xs), clean))

    if not parsed:
        return []

    parsed.sort(key=lambda t: (t[0], t[1]))
    rows: list[list[tuple[float, float, str]]] = []
    for entry in parsed:
        if not rows or abs(entry[0] - rows[-1][0][0]) > y_tol:
            rows.append([entry])
        else:
            rows[-1].append(entry)

    lines: list[str] = []
    for row in rows:
        row.sort(key=lambda t: t[1])
        joined = " | ".join(t[2] for t in row)
        if joined:
            lines.append(joined)
    return lines


def extract_panel_text(image_path: Path, profile: dict[str, Any] | None = None, max_lines: int = 24) -> str:
    """Run fast local OCR on the software's parameter panel region."""
    img = _imread_unicode(image_path)
    if img is None:
        return ""
    regions = get_ocr_regions(profile)
    crop = crop_normalized(img, regions["param_panel"])
    if crop.size == 0:
        return ""
    enhanced = _enhance_panel_crop(crop, regions["enhance_dark_blue"])
    engine = get_ocr_engine()
    with _OCR_LOCK:
        res, _ = engine(enhanced)
    if not res:
        return ""
    lines = _group_ocr_lines(res, min_score=0.55, y_tol=15.0)
    return "\n".join(lines[:max_lines])


def extract_frames_panel_ocr(
    frames: list[Any],
    profile: dict[str, Any] | None = None,
    progress_cb: ProgressCallback | None = None,
) -> dict[str, str]:
    """Batch-extract parameter panel OCR text for all keyframes."""
    out: dict[str, str] = {}
    total = len(frames)
    if total == 0:
        return out
    for idx, frame in enumerate(frames, start=1):
        try:
            text = extract_panel_text(frame.abs_path, profile=profile)
            if text:
                out[frame.rel_path] = text
        except Exception:
            continue
        if progress_cb and (idx == 1 or idx == total or idx % 4 == 0):
            pct = 62 + int(round((idx / total) * 8))
            progress_cb("ocr", pct, f"本地识字工具正在抄录第 {idx}/{total} 张原图参数...")
    return out


def _looks_like_subtitle(text: str) -> bool:
    """Filter out timeline timecodes and short UI labels from bottom-bar OCR."""
    s = re.sub(r"\s+", " ", text).strip()
    if len(s) < 3:
        return False
    if _TIMECODE_RE.match(s):
        return False
    if s in _UI_NOISE_TOKENS:
        return False
    # Remove punctuation/spaces to measure meaningful characters
    core = re.sub(r"[\W_]+", "", s)
    if len(core) < 3:
        return False
    # If mostly digits/symbols (e.g. timeline ruler "01s 02s 03s 04s"), skip
    digits = sum(ch.isdigit() for ch in core)
    if digits / max(1, len(core)) > 0.65 and not _CJK_RE.search(core):
        return False
    # Reject timeline-ruler patterns like "00s 01s 02s" or repeated single-char UI leaks ("无无无")
    if re.search(r"(?:\d{2}s\s*){2,}", s):
        return False
    if len(set(core)) <= 1:
        return False
    return True


def _merge_subtitle_entries(entries: list[tuple[float, str]]) -> str:
    """Deduplicate consecutive similar hardcoded subtitle lines while keeping earliest timestamp."""
    merged: list[tuple[float, str]] = []
    for ts, text in entries:
        compact = re.sub(r"\s+", " ", text).strip()
        if not compact:
            continue
        if merged:
            prev_ts, prev_text = merged[-1]
            sim = SequenceMatcher(None, prev_text, compact).ratio()
            if sim >= 0.76 or prev_text in compact or compact in prev_text:
                # Keep the longer (less truncated) text with the original timestamp
                if len(compact) > len(prev_text):
                    merged[-1] = (prev_ts, compact)
                continue
        merged.append((ts, compact))
    return "\n".join(f"[{format_timestamp(ts)}] {txt}" for ts, txt in merged)


def extract_hardcoded_subtitles(
    video_path: Path,
    duration_sec: float,
    profile: dict[str, Any] | None,
    temp_dir: Path,
    ffmpeg_exe: str,
    progress_cb: ProgressCallback | None = None,
) -> str:
    """Extract burned-in bottom subtitles locally via FFmpeg strip sampling + RapidOCR.

    Uses fast pixel-diff skipping so static frames are only OCR'd once.
    """
    dur = max(5.0, float(duration_sec or 0.0))
    interval = max(
        HARD_SUB_MIN_INTERVAL,
        min(HARD_SUB_MAX_INTERVAL, dur / float(HARD_SUB_MAX_SAMPLES)),
    )

    regions = get_ocr_regions(profile)
    sx1, sy1, sx2, sy2 = regions["subtitle_bar"]
    cw = max(0.2, sx2 - sx1)
    ch = max(0.08, sy2 - sy1)

    sub_tmp = temp_dir / "_hardsub_strips"
    if sub_tmp.exists():
        shutil.rmtree(sub_tmp, ignore_errors=True)
    sub_tmp.mkdir(parents=True, exist_ok=True)

    try:
        if progress_cb:
            progress_cb("subtitles", 41, "未抓到外挂字幕，正在用本地识字工具读取画面硬字幕...")

        vf = (
            f"fps=1/{interval:.2f},"
            f"crop=iw*{cw:.3f}:ih*{ch:.3f}:iw*{sx1:.3f}:ih*{sy1:.3f},"
            f"scale='min(420,iw)':-2,showinfo"
        )
        cmd = [
            ffmpeg_exe,
            "-hide_banner",
            "-y",
            "-i",
            str(video_path),
            "-vf",
            vf,
            "-q:v",
            "5",
            str(sub_tmp / "sub_%04d.jpg"),
        ]
        creationflags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
        res = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=180,
            creationflags=creationflags,
        )
        strips = sorted(sub_tmp.glob("sub_*.jpg"))
        if not strips:
            return ""
        pts_list = [float(m.group(1)) for m in _PTS_RE.finditer(res.stderr or "")]

        engine = get_ocr_engine()
        entries: list[tuple[float, str]] = []
        prev_gray: np.ndarray | None = None
        total = len(strips)

        for idx, fp in enumerate(strips):
            img = _imread_unicode(fp)
            if img is None:
                continue
            gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
            # Skip nearly identical consecutive subtitle strips to save time
            if prev_gray is not None and prev_gray.shape == gray.shape:
                diff = float(np.mean(cv2.absdiff(prev_gray, gray)))
                if diff < 4.5:
                    continue
            prev_gray = gray

            with _OCR_LOCK:
                ocr_res, _ = engine(img)
            if not ocr_res:
                continue

            # Pick confident lines near the lower-middle of the strip
            sh = img.shape[0]
            kept: list[tuple[float, str]] = []
            for box, text, score in ocr_res:
                if float(score or 0.0) < 0.72:
                    continue
                clean = re.sub(r"\s+", " ", str(text or "")).strip()
                if not _looks_like_subtitle(clean):
                    continue
                cy = sum(float(p[1]) for p in box) / 4.0
                # Favor actual subtitle text (skip tiny upper-edge UI leakage if lower text exists)
                kept.append((cy / max(1, sh), clean))

            if kept:
                # If multiple lines exist, keep bottom-most coherent subtitle lines
                kept.sort(key=lambda x: x[0])
                line_text = " ".join(t for _, t in kept[-2:])
                line_text = re.sub(r"(?:无){2,}", "", line_text).strip()
                if not _looks_like_subtitle(line_text):
                    continue
                ts = pts_list[idx] if idx < len(pts_list) else idx * interval
                entries.append((ts, line_text))

            if progress_cb and (idx == total - 1 or (idx + 1) % 20 == 0):
                pct = 42 + int(round(((idx + 1) / total) * 9))
                progress_cb("subtitles", pct, f"正在扫描画面硬字幕 ({idx + 1}/{total})...")

        # Require at least 3 distinct subtitle lines to treat it as genuine burned-in subtitles
        if len(entries) < 3:
            return ""
        return _merge_subtitle_entries(entries)
    except Exception:
        return ""
    finally:
        shutil.rmtree(sub_tmp, ignore_errors=True)
