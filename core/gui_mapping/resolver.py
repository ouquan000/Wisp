"""Built-in cross-software GUI target mapping & on-demand WB Set-of-Mark disambiguation.

Design invariants:
- Software-specific UI knowledge lives declaratively in `profiles/<id>.json` (`ui_targets`, `panel_rois`)
  and optional read-only bridges (e.g., Houdini HOM pane/toolbar anchors).
- Generic action types (`hotkey`, `quick_search`, `ocr_text`, `icon`, `hint`) remain cross-software.
- NEVER hardcodes tutorial step numbers or static screen pixel coordinates.
- NEVER guesses a box on blank space: low-confidence / blank / occluded / uncertain cases return
  `rect=None` with an explicit state (`not_found` / `expand_parent` / `occluded`) and manual-mark support.
- On-demand WB disambiguation runs ONLY through Wisp's own configured `cn:` model settings, sends ONLY
  a sanitized numbered local toolbar strip (~130px wide) plus compact cartridge metadata, and validates
  the returned candidate ID locally before computing real-time screen coordinates.
"""

from __future__ import annotations

import base64
import json
import os
import re
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable

import cv2
import httpx
import numpy as np

import config
from core.json_parse import JsonParseError, extract_json_object
from core.model_settings import build_auth_headers, get_runtime_settings, redact_secret

_CLEAN_RE = re.compile(r"[\s·•:：\-_（）()\[\]【】,.，。/]+")
_CACHE_SCHEMA_VERSION = 1

# Strict 4-gate local template validation thresholds (empirically verified on Houdini 17.5 vs 22.0)
MIN_TEMPLATE_SCORE = 0.82
MIN_TEMPLATE_MARGIN = 0.08
MIN_PATCH_STDDEV = 8.0


@dataclass
class TargetSpec:
    target_id: str
    canonical_name: str
    aliases: list[str] = field(default_factory=list)
    panel: str = ""
    toolbar_region: str = ""
    visual_hint: str = ""
    shortcut_fallback: str = ""
    expand_entry: str = ""
    verify_state: str = ""
    matched_from_profile: bool = False


@dataclass
class LayoutSignature:
    profile_id: str
    app_version: str = "unknown"
    desktop_name: str = "default"
    dpi_scale: float = 1.0
    toolbar_region: str = ""

    def cache_key(self, target_id: str) -> str:
        dpi_str = f"{round(float(self.dpi_scale or 1.0), 2):.2f}"
        ver = re.sub(r"[^A-Za-z0-9._\-]", "_", (self.app_version or "unknown").strip())[:32]
        desk = re.sub(r"[^A-Za-z0-9._\-]", "_", (self.desktop_name or "default").strip())[:32]
        reg = re.sub(r"[^A-Za-z0-9._\-]", "_", (self.toolbar_region or "any").strip())[:32]
        return f"{self.profile_id}|{ver}|{desk}|{dpi_str}|{reg}|{target_id}"


@dataclass
class ToolbarSlot:
    cid: str
    local_rect: tuple[int, int, int, int]
    screen_rect: tuple[int, int, int, int]
    size: tuple[int, int]
    non_blank_ratio: float = 0.0
    is_highlighted: bool = False


@dataclass
class GuiLocateOutcome:
    state: str  # "target_locked" | "expand_parent" | "not_found" | "occluded"
    rect: tuple[int, int, int, int] | None
    matched_text: str
    confidence: float
    elapsed_ms: float
    method: str  # "gui_cache" | "gui_template" | "gui_wb_som" | "gui_native_pane" | "gui_manual_cache" | "none"
    target_id: str = ""
    relay_stage: str = "target"  # "target" | "expand_parent"
    relay_hint: str = ""
    reason: str = ""
    shortcut_fallback: str = ""
    telemetry: dict[str, Any] = field(default_factory=dict)


def _norm(text: str) -> str:
    return _CLEAN_RE.sub("", (text or "").strip()).lower()


def resolve_target_spec(step: Any, profile: dict[str, Any] | None) -> TargetSpec:
    """Resolve a GuideStep against profile['ui_targets'] declarative mapping."""
    target_raw = str(getattr(step, "target", "") or "").strip()
    title_raw = str(getattr(step, "title", "") or "").strip()
    panel_raw = str(getattr(step, "panel", "") or "").strip()
    ui_path = getattr(step, "ui_path", None) or []
    leaf_raw = str(ui_path[-1]).strip() if ui_path else target_raw

    queries = [q for q in (_norm(target_raw), _norm(leaf_raw), _norm(title_raw)) if q]
    panel_norm = _norm(panel_raw)

    action_type = str(getattr(step, "action_type", "") or "").strip().lower()
    entries = (profile or {}).get("ui_targets") or []
    best_entry: dict[str, Any] | None = None
    best_score = 0

    for entry in entries:
        if not isinstance(entry, dict):
            continue
        tid = str(entry.get("target_id") or "").strip()
        cname = str(entry.get("canonical_name") or "").strip()
        aliases = [str(a).strip() for a in (entry.get("aliases") or []) if str(a).strip()]
        all_names = [_norm(tid), _norm(cname), *[_norm(a) for a in aliases]]
        all_names = [n for n in all_names if n]

        entry_panel = _norm(str(entry.get("panel") or ""))
        panel_matches = (
            not panel_norm
            or not entry_panel
            or panel_norm == entry_panel
            or panel_norm in entry_panel
            or entry_panel in panel_norm
        )

        # Prevent cross-panel hijacking (e.g. 'Uniform Scale' in Parameters hijacked to left toolbar 'Scale')
        if panel_norm and entry_panel and not panel_matches:
            continue

        score = 0
        # Exact match against target or leaf gets highest score; disallow loose substring match on ocr_text steps
        for q_idx, q in enumerate(queries):
            weight = 100 if q_idx < 2 else 60
            for n in all_names:
                if q == n:
                    score = max(score, weight)
                elif (
                    action_type == "icon"
                    and len(n) >= 3
                    and len(q) >= 3
                    and (n in q or q in n)
                ):
                    score = max(score, weight - 25)
        if score <= 0:
            continue

        if panel_norm and entry_panel and panel_matches:
            score += 15

        if score > best_score:
            best_score = score
            best_entry = entry

    if best_entry is not None and best_score >= 60:
        return TargetSpec(
            target_id=str(best_entry.get("target_id") or ""),
            canonical_name=str(best_entry.get("canonical_name") or target_raw),
            aliases=[str(a).strip() for a in (best_entry.get("aliases") or []) if str(a).strip()],
            panel=str(best_entry.get("panel") or panel_raw),
            toolbar_region=str(best_entry.get("toolbar_region") or ""),
            visual_hint=str(best_entry.get("visual_hint") or ""),
            shortcut_fallback=str(best_entry.get("shortcut_fallback") or ""),
            expand_entry=str(best_entry.get("expand_entry") or ""),
            verify_state=str(best_entry.get("verify_state") or ""),
            matched_from_profile=True,
        )

    # Generic fallback spec (still allows bounded toolbar/panel resolution without hardcoding)
    pid = str((profile or {}).get("id") or "generic").strip().lower()
    slug = re.sub(r"[^a-z0-9_\u4e00-\u9fff]+", "_", (target_raw or title_raw).lower()).strip("_")[:48] or "target"
    toolbar_region = ""
    if "scene" in panel_norm or "视口" in panel_raw:
        toolbar_region = "scene_left_toolbar"
    return TargetSpec(
        target_id=f"{pid}.custom.{slug}",
        canonical_name=target_raw or title_raw,
        aliases=[x for x in (target_raw, leaf_raw) if x],
        panel=panel_raw,
        toolbar_region=toolbar_region,
        matched_from_profile=False,
    )


def gui_cache_path(profile_id: str, work_dir: Path | None = None) -> Path:
    base = Path(work_dir) if work_dir is not None else Path(config.WORK_DIR)
    safe_pid = re.sub(r"[^A-Za-z0-9_\-]", "_", (profile_id or "generic").strip()) or "generic"
    return base / "gui_mapping_cache" / f"{safe_pid}.json"


def load_gui_cache(profile_id: str, work_dir: Path | None = None) -> dict[str, Any]:
    path = gui_cache_path(profile_id, work_dir=work_dir)
    if not path.is_file():
        return {"schema_version": _CACHE_SCHEMA_VERSION, "entries": {}}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict) and raw.get("schema_version") == _CACHE_SCHEMA_VERSION and isinstance(raw.get("entries"), dict):
            return raw
    except Exception:
        pass
    return {"schema_version": _CACHE_SCHEMA_VERSION, "entries": {}}


def _save_gui_cache(profile_id: str, data: dict[str, Any], work_dir: Path | None = None) -> Path:
    path = gui_cache_path(profile_id, work_dir=work_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    payload = json.dumps(data, ensure_ascii=False, indent=2)
    with tmp.open("w", encoding="utf-8") as fh:
        fh.write(payload)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)
    return path


def clear_gui_cache(profile_id: str, work_dir: Path | None = None) -> None:
    path = gui_cache_path(profile_id, work_dir=work_dir)
    try:
        if path.exists():
            path.unlink()
    except Exception:
        pass


def _encode_png_b64(bgr: np.ndarray) -> str:
    ok, buf = cv2.imencode(".png", bgr)
    if not ok:
        return ""
    return base64.b64encode(buf.tobytes()).decode("ascii")


def _decode_png_b64(b64_str: str) -> np.ndarray | None:
    if not b64_str:
        return None
    try:
        raw = base64.b64decode(b64_str)
        arr = np.frombuffer(raw, dtype=np.uint8)
        return cv2.imdecode(arr, cv2.IMREAD_COLOR)
    except Exception:
        return None


def _is_non_blank_patch(bgr: np.ndarray) -> bool:
    if bgr is None or bgr.size == 0 or bgr.shape[0] < 8 or bgr.shape[1] < 8:
        return False
    gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
    std = float(np.std(gray))
    if std >= MIN_PATCH_STDDEV:
        return True
    # Colored thin icons on dark background can have low gray std but strong chroma range
    hsv = cv2.cvtColor(bgr, cv2.COLOR_BGR2HSV)
    return float(np.percentile(hsv[:, :, 1], 95)) >= 35.0


def detect_toolbar_slots(
    strip_bgr: np.ndarray,
    origin_xy: tuple[int, int],
    *,
    orientation: str = "vertical",
    dpi_scale: float = 1.0,
) -> list[ToolbarSlot]:
    """Detect distinct icon button slots along a dark/light toolbar strip using local contrast + saturation.

    Calibrated empirically against Houdini 22.0.368 Scene View left/right toolbars so thin dark-red
    icons (like Show Handle) and subtle gray icons are reliably segmented while stowbar edges are ignored.
    """
    if strip_bgr is None or strip_bgr.size == 0:
        return []
    h, w = strip_bgr.shape[:2]
    if h < 20 or w < 14:
        return []

    gray = cv2.cvtColor(strip_bgr, cv2.COLOR_BGR2GRAY)
    bg_gray = float(np.median(gray))
    diff = np.abs(gray.astype(np.float32) - bg_gray)

    # Also measure per-channel deviation from median BGR background (catches thin red/blue lines!)
    bg_bgr = np.median(strip_bgr.reshape(-1, 3), axis=0).astype(np.float32)
    ch_diff = np.max(np.abs(strip_bgr.astype(np.float32) - bg_bgr), axis=2)

    hsv = cv2.cvtColor(strip_bgr, cv2.COLOR_BGR2HSV)
    sat = hsv[:, :, 1].astype(np.float32)

    mask = ((diff > 11.0) | (ch_diff > 14.0) | (sat > 26.0)).astype(np.uint8)

    scale = max(1.0, float(dpi_scale or 1.0))
    if orientation == "vertical":
        # Ignore left stowbar arrow (typically leftmost 5-6px) and right 2px pane border
        left_skip = min(w // 4, int(round(6 * scale)))
        right_skip = min(w // 6, int(round(2 * scale)))
        if w > left_skip + right_skip + 8:
            mask[:, :left_skip] = 0
            mask[:, w - right_skip :] = 0

        row_energy = mask.sum(axis=1)
        min_row_px = max(3, int(round(w * 0.10)))
        active = row_energy >= min_row_px
        min_seg_h = max(10, int(round(11 * scale)))
        max_single_h = int(round(42 * scale))
        gap_bridge = max(2, int(round(3 * scale)))

        segments: list[tuple[int, int]] = []
        in_seg = False
        start = 0
        gap = 0
        for y in range(h):
            if active[y]:
                if not in_seg:
                    start = y
                    in_seg = True
                gap = 0
            elif in_seg:
                gap += 1
                if gap > gap_bridge:
                    end = y - gap
                    if end - start + 1 >= min_seg_h:
                        segments.append((start, end))
                    in_seg = False
        if in_seg and h - start >= min_seg_h:
            segments.append((start, h - 1))

        slots: list[ToolbarSlot] = []
        ox, oy = origin_xy
        cid_num = 0
        pad = max(2, int(round(3 * scale)))
        lo_step = int(round(20 * scale))
        hi_step = int(round(38 * scale))

        for y1, y2 in segments:
            seg_h = y2 - y1 + 1
            sub_ranges: list[tuple[int, int]] = []
            if seg_h > max_single_h:
                cur = y1
                while cur < y2 - min_seg_h:
                    lo = min(y2, cur + lo_step)
                    hi = min(y2, cur + hi_step)
                    if hi <= lo:
                        sub_ranges.append((cur, y2))
                        break
                    cut = lo + int(np.argmin(row_energy[lo : hi + 1]))
                    if cut - cur >= min_seg_h:
                        sub_ranges.append((cur, cut))
                    cur = cut + 1
                if cur <= y2 and y2 - cur + 1 >= min_seg_h:
                    sub_ranges.append((cur, y2))
            else:
                sub_ranges.append((y1, y2))

            for sy1, sy2 in sub_ranges:
                sub_mask = mask[sy1 : sy2 + 1, :]
                cols = np.where(sub_mask.sum(axis=0) > 0)[0]
                if len(cols) == 0:
                    continue
                sx1, sx2 = int(cols[0]), int(cols[-1])
                bw, bh = sx2 - sx1 + 1, sy2 - sy1 + 1
                if bw < max(8, int(8 * scale)) or bh < min_seg_h:
                    continue
                # Reject thin separator lines (very wide & flat) or huge text banners
                if bh < 6 or bw > int(round(48 * scale)) * 2:
                    continue
                bx1 = max(left_skip, sx1 - pad)
                by1 = max(0, sy1 - pad)
                bx2 = min(w - 1, sx2 + pad)
                by2 = min(h - 1, sy2 + pad)
                patch = strip_bgr[by1 : by2 + 1, bx1 : bx2 + 1]
                if not _is_non_blank_patch(patch):
                    continue
                cid_num += 1
                non_blank = float(mask[by1 : by2 + 1, bx1 : bx2 + 1].mean())
                mean_luma = float(np.mean(gray[by1 : by2 + 1, bx1 : bx2 + 1]))
                slots.append(
                    ToolbarSlot(
                        cid=f"c{cid_num}",
                        local_rect=(bx1, by1, bx2, by2),
                        screen_rect=(ox + bx1, oy + by1, ox + bx2, oy + by2),
                        size=(bx2 - bx1, by2 - by1),
                        non_blank_ratio=round(non_blank, 3),
                        is_highlighted=(mean_luma > bg_gray + 12.0),
                    )
                )
        return slots

    # Horizontal toolbar fallback
    col_energy = mask.sum(axis=0)
    active = col_energy >= max(3, int(round(h * 0.12)))
    slots = []
    ox, oy = origin_xy
    cid_num = 0
    in_seg = False
    start = 0
    gap = 0
    for x in range(w):
        if active[x]:
            if not in_seg:
                start = x
                in_seg = True
            gap = 0
        elif in_seg:
            gap += 1
            if gap > 3:
                end = x - gap
                if end - start >= 12:
                    sub = mask[:, start : end + 1]
                    rows = np.where(sub.sum(axis=1) > 0)[0]
                    if len(rows) > 0:
                        sy1, sy2 = int(rows[0]), int(rows[-1])
                        patch = strip_bgr[sy1 : sy2 + 1, start : end + 1]
                        if _is_non_blank_patch(patch):
                            cid_num += 1
                            slots.append(
                                ToolbarSlot(
                                    cid=f"c{cid_num}",
                                    local_rect=(start, sy1, end, sy2),
                                    screen_rect=(ox + start, oy + sy1, ox + end, oy + sy2),
                                    size=(end - start, sy2 - sy1),
                                    non_blank_ratio=round(float(sub.mean()), 3),
                                )
                            )
                in_seg = False
    return slots


def match_template_in_strip(
    strip_bgr: np.ndarray,
    tpl_bgr: np.ndarray,
    origin_xy: tuple[int, int],
    *,
    min_score: float = MIN_TEMPLATE_SCORE,
    min_margin: float = MIN_TEMPLATE_MARGIN,
    scales: tuple[float, ...] = (0.92, 1.0, 1.08),
) -> tuple[tuple[int, int, int, int], float, float] | None:
    """Strict 4-gate local multi-scale template matching inside a bounded toolbar strip.

    Returns (screen_rect, top1_score, margin) only when ALL 4 gates pass:
      1. Bounded strip input & valid non-blank template;
      2. top1_score >= min_score (default 0.82);
      3. Peak-to-second-peak NMS margin >= min_margin (default 0.08);
      4. Matched live patch is non-blank (rejects uniform background matches).
    """
    if strip_bgr is None or tpl_bgr is None or strip_bgr.size == 0 or tpl_bgr.size == 0:
        return None
    if not _is_non_blank_patch(tpl_bgr):
        return None

    sh, sw = strip_bgr.shape[:2]
    sg = cv2.cvtColor(strip_bgr, cv2.COLOR_BGR2GRAY)
    tg_base = cv2.cvtColor(tpl_bgr, cv2.COLOR_BGR2GRAY)

    best_score = -1.0
    best_second = -1.0
    best_local: tuple[int, int, int, int] | None = None

    for sc in scales:
        tw = max(8, int(round(tg_base.shape[1] * sc)))
        th = max(8, int(round(tg_base.shape[0] * sc)))
        if tw >= sw or th >= sh:
            continue
        tg = cv2.resize(tg_base, (tw, th), interpolation=cv2.INTER_AREA if sc < 1.0 else cv2.INTER_LINEAR)
        res = cv2.matchTemplate(sg, tg, cv2.TM_CCOEFF_NORMED)
        _, max_v, _, max_loc = cv2.minMaxLoc(res)
        if float(max_v) > best_score:
            px, py = max_loc
            res2 = res.copy()
            r_y1 = max(0, py - int(th * 0.7))
            r_y2 = min(res2.shape[0], py + int(th * 0.7) + 1)
            r_x1 = max(0, px - int(tw * 0.7))
            r_x2 = min(res2.shape[1], px + int(tw * 0.7) + 1)
            res2[r_y1:r_y2, r_x1:r_x2] = -1.0
            _, sec_v, _, _ = cv2.minMaxLoc(res2)
            best_score = float(max_v)
            best_second = float(sec_v) if float(sec_v) > -0.99 else 0.0
            best_local = (px, py, px + tw, py + th)

    if best_local is None:
        return None
    margin = best_score - best_second
    if best_score < min_score or margin < min_margin:
        return None

    lx1, ly1, lx2, ly2 = best_local
    live_patch = strip_bgr[ly1:ly2, lx1:lx2]
    if not _is_non_blank_patch(live_patch):
        return None

    ox, oy = origin_xy
    return (ox + lx1 - 2, oy + ly1 - 2, ox + lx2 + 2, oy + ly2 + 2), round(best_score, 4), round(margin, 4)


def _render_som_strip_image(strip_bgr: np.ndarray, slots: list[ToolbarSlot]) -> np.ndarray:
    """Create a compact, near-square Set-of-Mark contact sheet (zero viewport content).

    Combines:
      - Left column: trimmed vertical strip (only covering detected slots, dropping blank tail)
        with numbered callouts so vertical adjacency & group order stay crystal clear.
      - Right grid: 3x-zoomed 64x64 individual icon tiles labeled c1..cN so vision models can
        easily distinguish tiny 24px icons (e.g. Move vs Rotate vs Scale vs Pose vs Show Handle)
        without tall-image downscaling blur.
    """
    h, w = strip_bgr.shape[:2]
    if not slots:
        return strip_bgr.copy()

    # 1. Build trimmed vertical overview strip (drop long blank tails so aspect ratio stays healthy)
    min_y = max(0, min(s.local_rect[1] for s in slots) - 10)
    max_y = min(h, max(s.local_rect[3] for s in slots) + 12)
    trimmed = strip_bgr[min_y:max_y, :]
    th, tw = trimmed.shape[:2]

    # Keep overview strip <= 760px tall so vision encoders never crush tiny icons
    overview_scale = 1.5 if (tw <= 64 and th * 1.5 <= 760) else min(1.0, 760.0 / max(1, th))
    ov_w = max(24, int(round(tw * overview_scale)))
    ov_h = max(40, int(round(th * overview_scale)))
    ov_img = cv2.resize(
        trimmed,
        (ov_w, ov_h),
        interpolation=cv2.INTER_CUBIC if overview_scale > 1.0 else cv2.INTER_AREA,
    )
    callout_w = 56
    left_w = ov_w + callout_w

    # 2. Build 3x-zoomed contact-sheet gallery of every slot on the right
    cols = 4 if len(slots) > 12 else 3
    rows = (len(slots) + cols - 1) // cols
    tile_img_size = 64
    tile_header_h = 22
    tile_pad = 8
    cell_w = tile_img_size + tile_pad * 2
    cell_h = tile_img_size + tile_header_h + tile_pad * 2
    grid_pad = 14
    right_w = cols * cell_w + grid_pad * 2
    right_h = rows * cell_h + grid_pad * 2 + 26

    total_w = left_w + 14 + right_w
    total_h = max(ov_h + 24, right_h)
    canvas = np.full((total_h, total_w, 3), (20, 23, 29), dtype=np.uint8)

    # Paste trimmed vertical strip + callouts on the left
    ox_strip = 8
    oy_strip = 12
    canvas[oy_strip : oy_strip + ov_h, ox_strip : ox_strip + ov_w] = ov_img
    for s in slots:
        bx1 = ox_strip + int(round(s.local_rect[0] * overview_scale))
        by1 = oy_strip + int(round((s.local_rect[1] - min_y) * overview_scale))
        bx2 = ox_strip + int(round(s.local_rect[2] * overview_scale))
        by2 = oy_strip + int(round((s.local_rect[3] - min_y) * overview_scale))
        cv2.rectangle(canvas, (bx1, by1), (bx2, by2), (186, 198, 62), 1)
        cy = (by1 + by2) // 2
        cv2.line(canvas, (bx2 + 1, cy), (ox_strip + ov_w + 6, cy), (186, 198, 62), 1)
        cv2.putText(
            canvas,
            s.cid,
            (ox_strip + ov_w + 9, min(total_h - 4, max(14, cy + 4))),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.42,
            (236, 242, 248),
            1,
            cv2.LINE_AA,
        )

    # Vertical divider
    div_x = left_w + 6
    cv2.line(canvas, (div_x, 8), (div_x, total_h - 8), (52, 58, 70), 1)

    # Title above right tile gallery
    gx0 = left_w + 14 + grid_pad
    gy0 = 32
    cv2.putText(
        canvas,
        "ZOOMED SLOTS (top-to-bottom order: c1 -> cN)",
        (gx0, 22),
        cv2.FONT_HERSHEY_SIMPLEX,
        0.44,
        (180, 192, 206),
        1,
        cv2.LINE_AA,
    )

    for idx, s in enumerate(slots):
        r = idx // cols
        c = idx % cols
        cx = gx0 + c * cell_w
        cy = gy0 + r * cell_h
        # Card background + subtle border
        cv2.rectangle(canvas, (cx, cy), (cx + cell_w - 4, cy + cell_h - 4), (30, 34, 42), -1)
        cv2.rectangle(canvas, (cx, cy), (cx + cell_w - 4, cy + cell_h - 4), (66, 74, 88), 1)
        # Bold cid header
        cv2.putText(
            canvas,
            s.cid,
            (cx + 8, cy + 16),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.52,
            (186, 198, 62),
            1,
            cv2.LINE_AA,
        )
        # Crop slot with slight padding and upscale cleanly to fit 64x64 preserving aspect ratio
        lx1, ly1, lx2, ly2 = s.local_rect
        patch = strip_bgr[max(0, ly1) : min(h, ly2 + 1), max(0, lx1) : min(w, lx2 + 1)]
        if patch.size > 0:
            ph, pw = patch.shape[:2]
            sc = min(tile_img_size / max(1, pw), tile_img_size / max(1, ph))
            nw = max(4, int(round(pw * sc)))
            nh = max(4, int(round(ph * sc)))
            up_patch = cv2.resize(patch, (nw, nh), interpolation=cv2.INTER_NEAREST if sc >= 2.0 else cv2.INTER_CUBIC)
            px = cx + tile_pad + (tile_img_size - nw) // 2
            py = cy + tile_header_h + tile_pad + (tile_img_size - nh) // 2
            canvas[py : py + nh, px : px + nw] = up_patch

    return canvas


def disambiguate_slots_via_wb(
    strip_bgr: np.ndarray,
    slots: list[ToolbarSlot],
    spec: TargetSpec,
    profile: dict[str, Any] | None,
    *,
    context_info: dict[str, Any] | None = None,
    model_override: str | None = None,
    timeout_sec: float = 45.0,
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """On-demand Set-of-Mark disambiguation via Wisp's OWN configured WB cn: model.

    Never sends full-screen captures, private file paths, or credentials.
    Returns (parsed_decision_or_None, telemetry).
    """
    runtime = get_runtime_settings()
    model = str(model_override or runtime.planner_model or runtime.advisor_model).strip()
    base_url = runtime.base_url.rstrip("/")
    api_key = runtime.api_key
    telemetry: dict[str, Any] = {
        "caller": "wisp_gui_mapping",
        "model": model,
        "slot_count": len(slots),
        "target_id": spec.target_id,
    }
    if not model or not base_url or not slots:
        telemetry["skipped"] = "missing_model_or_slots"
        return None, telemetry

    som_img = _render_som_strip_image(strip_bgr, slots)
    ok_jpg, jpg_buf = cv2.imencode(".jpg", som_img, [int(cv2.IMWRITE_JPEG_QUALITY), 92])
    if not ok_jpg:
        telemetry["skipped"] = "encode_failed"
        return None, telemetry
    som_b64 = base64.b64encode(jpg_buf.tobytes()).decode("ascii")

    # Provide only compact, relevant cartridge knowledge for the same toolbar region
    same_region_targets = []
    for item in (profile or {}).get("ui_targets") or []:
        if not isinstance(item, dict):
            continue
        if spec.toolbar_region and item.get("toolbar_region") != spec.toolbar_region:
            continue
        same_region_targets.append(
            {
                "target_id": item.get("target_id"),
                "name": item.get("canonical_name"),
                "visual_hint": item.get("visual_hint", ""),
                "shortcut": item.get("shortcut_fallback", ""),
            }
        )

    cand_meta = [
        {
            "cid": s.cid,
            "y_order": idx + 1,
            "size": list(s.size),
            "is_highlighted": s.is_highlighted,
        }
        for idx, s in enumerate(slots)
    ]

    sys_prompt = (
        "你是 Wisp 内置的软件界面控件视觉识别器。你会收到一张脱敏的局部工具栏放大条带图（已对每个本地检测到的图标槽位标出编号 c1, c2, ...）以及目标控件描述。\n"
        "严格规则：\n"
        "1. 只能从给定的 `cid` 列表中选择，绝不编造坐标或不存在的编号。\n"
        "2. 仔细辨认每个编号框内的实际图标图形（形状、颜色、相邻上下位置关系），切勿把邻近相似图标混为一谈。\n"
        "3. 如果工具栏中根本没有该目标图标、图像太糊或无法确信，必须返回 `decision: \"uncertain\"`、`selected_cid: \"\"`，严禁瞎猜。\n"
        "4. 只输出纯 JSON 对象（不要 Markdown 代码块）：\n"
        "{\n"
        '  "decision": "select | expand_parent | uncertain",\n'
        '  "selected_cid": "c10",\n'
        '  "confidence": 0.92,\n'
        '  "evidence": "简明说明该编号框内图标的外观与上下文位置依据"\n'
        "}"
    )

    user_payload = {
        "software": str((profile or {}).get("name") or "Software"),
        "target_id": spec.target_id,
        "target_name": spec.canonical_name,
        "aliases": spec.aliases[:6],
        "visual_hint": spec.visual_hint,
        "shortcut_fallback": spec.shortcut_fallback,
        "toolbar_region": spec.toolbar_region,
        "runtime_context": context_info or {},
        "known_region_tools": same_region_targets[:18],
        "candidates": cand_meta,
    }

    messages = [
        {"role": "system", "content": sys_prompt},
        {
            "role": "user",
            "content": [
                {
                    "type": "text",
                    "text": "请对照下方工具栏编号图识别目标控件：\n" + json.dumps(user_payload, ensure_ascii=False),
                },
                {
                    "type": "image_url",
                    "image_url": {"url": f"data:image/jpeg;base64,{som_b64}"},
                },
            ],
        },
    ]

    t0 = time.perf_counter()
    timeout = httpx.Timeout(timeout_sec, connect=min(10.0, timeout_sec))
    try:
        with httpx.Client(trust_env=False, timeout=timeout) as client:
            resp = client.post(
                f"{base_url}/chat/completions",
                headers=build_auth_headers(api_key),
                json={"model": model, "messages": messages, "temperature": 0.1},
            )
    except Exception as exc:
        telemetry["elapsed_ms"] = round((time.perf_counter() - t0) * 1000, 1)
        telemetry["error"] = redact_secret(str(exc), api_key)
        return None, telemetry

    telemetry["elapsed_ms"] = round((time.perf_counter() - t0) * 1000, 1)
    telemetry["http_status"] = resp.status_code
    if resp.status_code != 200:
        telemetry["error"] = f"HTTP {resp.status_code}"
        return None, telemetry

    try:
        data = resp.json()
        telemetry["usage"] = data.get("usage")
        content = data["choices"][0]["message"]["content"]
        parsed = extract_json_object(content if isinstance(content, str) else "")
    except (JsonParseError, Exception) as exc:
        telemetry["error"] = f"parse_error: {redact_secret(str(exc), api_key)}"
        return None, telemetry

    decision = str(parsed.get("decision") or "uncertain").strip().lower()
    selected_cid = str(parsed.get("selected_cid") or "").strip()
    try:
        conf = float(parsed.get("confidence", 0.0))
    except Exception:
        conf = 0.0
    evidence = str(parsed.get("evidence") or "").strip()

    telemetry["decision"] = decision
    telemetry["selected_cid"] = selected_cid
    telemetry["confidence"] = round(conf, 3)
    telemetry["evidence"] = evidence[:160]

    valid_cids = {s.cid for s in slots}
    if decision == "select" and selected_cid in valid_cids and conf >= 0.72:
        return {
            "decision": "select",
            "selected_cid": selected_cid,
            "confidence": round(conf, 3),
            "evidence": evidence,
        }, telemetry
    return {
        "decision": "expand_parent" if decision == "expand_parent" else "uncertain",
        "selected_cid": "",
        "confidence": round(conf, 3),
        "evidence": evidence,
    }, telemetry


def save_manual_calibration(
    step: Any,
    profile: dict[str, Any] | None,
    click_xy: tuple[int, int],
    strip_bgr: np.ndarray,
    strip_origin: tuple[int, int],
    signature: LayoutSignature,
    *,
    work_dir: Path | None = None,
    patch_radius: int = 16,
) -> tuple[tuple[int, int, int, int], str] | None:
    """Persist a user's manual single-click calibration as a version/layout/DPI-scoped icon template."""
    spec = resolve_target_spec(step, profile)
    ox, oy = strip_origin
    cx = int(click_xy[0]) - ox
    cy = int(click_xy[1]) - oy
    h, w = strip_bgr.shape[:2]
    if not (0 <= cx < w and 0 <= cy < h):
        return None

    r = max(10, int(round(patch_radius * max(1.0, signature.dpi_scale))))
    x1 = max(0, cx - r)
    y1 = max(0, cy - r)
    x2 = min(w, cx + r)
    y2 = min(h, cy + r)
    patch = strip_bgr[y1:y2, x1:x2]
    if not _is_non_blank_patch(patch):
        return None

    b64 = _encode_png_b64(patch)
    if not b64:
        return None

    cache = load_gui_cache(signature.profile_id, work_dir=work_dir)
    key = signature.cache_key(spec.target_id)
    cache["entries"][key] = {
        "target_id": spec.target_id,
        "canonical_name": spec.canonical_name,
        "source": "manual_calibration",
        "rel_center": [round(cx / max(1, w), 4), round(cy / max(1, h), 4)],
        "template_png_b64": b64,
        "updated_at": int(time.time()),
    }
    _save_gui_cache(signature.profile_id, cache, work_dir=work_dir)
    return (ox + x1, oy + y1, ox + x2, oy + y2), key


def _get_window_dpi_scale(win_hwnd: int = 0) -> float:
    """Return physical DPI scale factor for a Windows HWND (1.0 for 96 DPI)."""
    if os.name != "nt":
        return 1.0
    try:
        import ctypes

        user32 = ctypes.windll.user32
        dpi = 0
        if win_hwnd and hasattr(user32, "GetDpiForWindow"):
            dpi = int(user32.GetDpiForWindow(int(win_hwnd)) or 0)
        if dpi <= 0 and hasattr(user32, "GetDpiForSystem"):
            dpi = int(user32.GetDpiForSystem() or 0)
        if dpi >= 72:
            return round(max(1.0, min(3.0, dpi / 96.0)), 2)
    except Exception:
        pass
    return 1.0


def _resolve_toolbar_strip_rect(
    spec: TargetSpec,
    profile: dict[str, Any] | None,
    win_rect: tuple[int, int, int, int],
    ui_anchors: dict[str, Any] | None,
    *,
    dpi_scale: float = 1.0,
) -> tuple[tuple[int, int, int, int] | None, str, tuple[int, int, int, int] | None]:
    """Return (strip_rect_phys, visibility_state, expand_rect_phys).

    visibility_state: "visible" | "collapsed" | "unknown"
    """
    region = spec.toolbar_region
    sv = (ui_anchors or {}).get("scene_viewer") if isinstance(ui_anchors, dict) else None

    if isinstance(sv, dict) and sv.get("present"):
        if region == "scene_left_toolbar":
            if sv.get("show_selection_bar") is False:
                stow = sv.get("left_stow_rect_physical")
                stow_t = tuple(int(v) for v in stow) if isinstance(stow, (list, tuple)) and len(stow) == 4 else None
                return None, "collapsed", stow_t
            rect = sv.get("left_toolbar_rect_physical")
            if isinstance(rect, (list, tuple)) and len(rect) == 4:
                return tuple(int(v) for v in rect), "visible", None
        elif region == "scene_right_display_bar":
            if sv.get("show_display_bar") is False:
                stow = sv.get("right_stow_rect_physical")
                stow_t = tuple(int(v) for v in stow) if isinstance(stow, (list, tuple)) and len(stow) == 4 else None
                return None, "collapsed", stow_t
            rect = sv.get("right_display_bar_rect_physical")
            if isinstance(rect, (list, tuple)) and len(rect) == 4:
                return tuple(int(v) for v in rect), "visible", None

    # Fallback to profile panel_rois ONLY when no collapsed flag from bridge
    panel_rois = (profile or {}).get("panel_rois") or {}
    roi_norm = panel_rois.get(region) or panel_rois.get(spec.panel)
    if isinstance(roi_norm, (list, tuple)) and len(roi_norm) == 4:
        wx1, wy1, wx2, wy2 = win_rect
        ww = max(1, wx2 - wx1)
        wh = max(1, wy2 - wy1)
        rx1 = int(round(wx1 + float(roi_norm[0]) * ww))
        ry1 = int(round(wy1 + float(roi_norm[1]) * wh))
        rx2 = int(round(wx1 + float(roi_norm[2]) * ww))
        ry2 = int(round(wy1 + float(roi_norm[3]) * wh))

        # Single-column vertical toolbars have a near-constant physical pixel width (~44-52px * DPI).
        # On 2K/4K/ultrawide monitors, percentage width leaks 3D viewport background into the strip
        # and breaks slot segmentation; clamp to physical toolbar width when bridge anchors are absent.
        scale = max(1.0, float(dpi_scale or 1.0))
        max_vbar_w = int(round(52 * scale))
        if region == "scene_left_toolbar":
            rx2 = min(rx2, rx1 + max_vbar_w)
        elif region == "scene_right_display_bar":
            rx1 = max(rx1, rx2 - max_vbar_w)

        if rx2 > rx1 + 12 and ry2 > ry1 + 16:
            return (rx1, ry1, rx2, ry2), "visible", None

    return None, "unknown", None


def resolve_gui_target(
    step: Any,
    profile: dict[str, Any] | None,
    win_rect: tuple[int, int, int, int],
    *,
    matched_app: bool = True,
    win_hwnd: int = 0,
    ui_anchors: dict[str, Any] | None = None,
    grab_fn: Callable[[tuple[int, int, int, int]], tuple[np.ndarray, tuple[int, int]]] | None = None,
    allow_model: bool = True,
    model_override: str | None = None,
    work_dir: Path | None = None,
) -> GuiLocateOutcome:
    """End-to-end built-in GUI target locator (zero hardcoded steps, zero blank-area guessing).

    Resolution tiers:
      L0. Native visibility check (if toolbar/panel is stowed -> `expand_parent`, never guess!)
      L1. Layout/version/DPI-scoped local cache template match inside live bounded strip (<2ms, 0 cost)
      L2. Built-in icon template inside `assets/icons/<pid>/<target_id>.png` with strict 4-gate check
      L3. Local slot segmentation + on-demand Wisp WB Set-of-Mark disambiguation (cached on success)
      L4. Explicit `not_found` (rect=None) with shortcut hint & manual calibration option
    """
    t0 = time.perf_counter()
    spec = resolve_target_spec(step, profile)
    pid = str((profile or {}).get("id") or "generic").strip().lower()

    if not matched_app:
        return GuiLocateOutcome(
            state="not_found",
            rect=None,
            matched_text=spec.canonical_name,
            confidence=0.0,
            elapsed_ms=round((time.perf_counter() - t0) * 1000, 1),
            method="none",
            target_id=spec.target_id,
            reason="未检测到目标软件窗口，禁止在空白屏幕猜框",
            shortcut_fallback=spec.shortcut_fallback,
        )

    raw_dpi = (ui_anchors or {}).get("dpi_scale") if isinstance(ui_anchors, dict) else None
    dpi_scale = float(raw_dpi) if raw_dpi else _get_window_dpi_scale(win_hwnd)

    # Check native pane visibility / toolbar strip rect
    strip_rect, vis_state, expand_rect = _resolve_toolbar_strip_rect(
        spec,
        profile,
        win_rect,
        ui_anchors,
        dpi_scale=dpi_scale,
    )
    if vis_state == "collapsed":
        return GuiLocateOutcome(
            state="expand_parent",
            rect=expand_rect,
            matched_text=spec.expand_entry or "展开工具栏",
            confidence=1.0,
            elapsed_ms=round((time.perf_counter() - t0) * 1000, 1),
            method="gui_native_pane",
            target_id=spec.target_id,
            relay_stage="expand_parent",
            relay_hint=f"目标所在工具栏当前已隐藏，请先点击边缘展开条显示工具栏，再按 Alt+R 重新定位「{spec.canonical_name}」",
            reason="toolbar_collapsed",
            shortcut_fallback=spec.shortcut_fallback,
        )

    if strip_rect is None or grab_fn is None:
        return GuiLocateOutcome(
            state="not_found",
            rect=None,
            matched_text=spec.canonical_name,
            confidence=0.0,
            elapsed_ms=round((time.perf_counter() - t0) * 1000, 1),
            method="none",
            target_id=spec.target_id,
            reason="未找到可用的工具栏区域边界，无法可靠定位",
            shortcut_fallback=spec.shortcut_fallback,
        )

    app_ver = str((ui_anchors or {}).get("version") or (profile or {}).get("version") or "unknown")
    desktop_name = str((ui_anchors or {}).get("desktop_name") or "default")
    sig = LayoutSignature(
        profile_id=pid,
        app_version=app_ver,
        desktop_name=desktop_name,
        dpi_scale=dpi_scale,
        toolbar_region=spec.toolbar_region,
    )

    strip_bgr, origin_xy = grab_fn(strip_rect)
    if not _is_non_blank_patch(strip_bgr):
        return GuiLocateOutcome(
            state="not_found",
            rect=None,
            matched_text=spec.canonical_name,
            confidence=0.0,
            elapsed_ms=round((time.perf_counter() - t0) * 1000, 1),
            method="none",
            target_id=spec.target_id,
            reason="目标工具栏区域为空白或被遮挡，禁止猜框",
            shortcut_fallback=spec.shortcut_fallback,
        )

    # --- L1: Layout/Version/DPI-scoped local cache template match ---
    cache = load_gui_cache(pid, work_dir=work_dir)
    ckey = sig.cache_key(spec.target_id)
    cached = (cache.get("entries") or {}).get(ckey)
    if isinstance(cached, dict) and cached.get("template_png_b64"):
        tpl = _decode_png_b64(str(cached["template_png_b64"]))
        if tpl is not None:
            matched = match_template_in_strip(strip_bgr, tpl, origin_xy)
            if matched is not None:
                rect, score, margin = matched
                src_method = "gui_manual_cache" if cached.get("source") == "manual_calibration" else "gui_cache"
                return GuiLocateOutcome(
                    state="target_locked",
                    rect=rect,
                    matched_text=spec.canonical_name,
                    confidence=score,
                    elapsed_ms=round((time.perf_counter() - t0) * 1000, 1),
                    method=src_method,
                    target_id=spec.target_id,
                    shortcut_fallback=spec.shortcut_fallback,
                    telemetry={"cache_hit": True, "cache_key": ckey, "score": score, "margin": margin},
                )

    # --- L2: Built-in icon template inside bounded strip (4-gate validated) ---
    safe_tid = re.sub(r"[^A-Za-z0-9_.\-]", "_", spec.target_id)
    tpl_candidates = [
        Path(config.ICONS_DIR) / pid / f"{safe_tid}.png",
        Path(config.ICONS_DIR) / f"{safe_tid}.png",
    ]
    for tpl_p in tpl_candidates:
        if tpl_p.is_file():
            raw = np.fromfile(str(tpl_p), dtype=np.uint8)
            tpl_img = cv2.imdecode(raw, cv2.IMREAD_COLOR)
            if tpl_img is not None:
                matched = match_template_in_strip(strip_bgr, tpl_img, origin_xy)
                if matched is not None:
                    rect, score, margin = matched
                    return GuiLocateOutcome(
                        state="target_locked",
                        rect=rect,
                        matched_text=spec.canonical_name,
                        confidence=score,
                        elapsed_ms=round((time.perf_counter() - t0) * 1000, 1),
                        method="gui_template",
                        target_id=spec.target_id,
                        shortcut_fallback=spec.shortcut_fallback,
                        telemetry={"template_file": tpl_p.name, "score": score, "margin": margin},
                    )

    # --- L3: Local slot segmentation + on-demand Wisp WB Set-of-Mark disambiguation ---
    orientation = "horizontal" if (strip_bgr.shape[1] > strip_bgr.shape[0] * 1.5) else "vertical"
    slots = detect_toolbar_slots(strip_bgr, origin_xy, orientation=orientation, dpi_scale=dpi_scale)
    if not slots:
        return GuiLocateOutcome(
            state="not_found",
            rect=None,
            matched_text=spec.canonical_name,
            confidence=0.0,
            elapsed_ms=round((time.perf_counter() - t0) * 1000, 1),
            method="none",
            target_id=spec.target_id,
            reason="工具栏内未检测到有效图标槽位，禁止猜框",
            shortcut_fallback=spec.shortcut_fallback,
        )

    if allow_model:
        sv = (ui_anchors or {}).get("scene_viewer") if isinstance(ui_anchors, dict) else {}
        ctx_info = {
            "desktop": desktop_name,
            "houdini_version": app_ver,
            "current_state": sv.get("current_state", "") if isinstance(sv, dict) else "",
        }
        decision_obj, tel = disambiguate_slots_via_wb(
            strip_bgr,
            slots,
            spec,
            profile,
            context_info=ctx_info,
            model_override=model_override,
        )
        if decision_obj and decision_obj.get("decision") == "select":
            cid = decision_obj["selected_cid"]
            chosen = next((s for s in slots if s.cid == cid), None)
            if chosen is not None:
                lx1, ly1, lx2, ly2 = chosen.local_rect
                patch = strip_bgr[ly1 : ly2 + 1, lx1 : lx2 + 1]
                # Locally verify chosen patch is non-blank and cache it for zero-cost future hits
                if _is_non_blank_patch(patch):
                    b64 = _encode_png_b64(patch)
                    if b64:
                        cache["entries"][ckey] = {
                            "target_id": spec.target_id,
                            "canonical_name": spec.canonical_name,
                            "source": "wb_som",
                            "model": tel.get("model", ""),
                            "evidence": decision_obj.get("evidence", "")[:160],
                            "template_png_b64": b64,
                            "updated_at": int(time.time()),
                        }
                        try:
                            _save_gui_cache(pid, cache, work_dir=work_dir)
                        except Exception:
                            pass
                    return GuiLocateOutcome(
                        state="target_locked",
                        rect=chosen.screen_rect,
                        matched_text=spec.canonical_name,
                        confidence=float(decision_obj.get("confidence", 0.85)),
                        elapsed_ms=round((time.perf_counter() - t0) * 1000, 1),
                        method="gui_wb_som",
                        target_id=spec.target_id,
                        shortcut_fallback=spec.shortcut_fallback,
                        telemetry={**tel, "cache_key": ckey, "slots_detected": len(slots)},
                    )
        reason = "模型未确认唯一匹配目标（已拒判，不画猜框）"
        if tel.get("error"):
            reason = f"模型消歧不可用（{tel['error']}），已安全拒判"
        return GuiLocateOutcome(
            state="not_found",
            rect=None,
            matched_text=spec.canonical_name,
            confidence=0.0,
            elapsed_ms=round((time.perf_counter() - t0) * 1000, 1),
            method="none",
            target_id=spec.target_id,
            reason=reason,
            shortcut_fallback=spec.shortcut_fallback,
            telemetry={**tel, "slots_detected": len(slots)},
        )

    return GuiLocateOutcome(
        state="not_found",
        rect=None,
        matched_text=spec.canonical_name,
        confidence=0.0,
        elapsed_ms=round((time.perf_counter() - t0) * 1000, 1),
        method="none",
        target_id=spec.target_id,
        reason="离线本地未命中已缓存图标（不猜框；可联网识别或手动标一次位置）",
        shortcut_fallback=spec.shortcut_fallback,
        telemetry={"slots_detected": len(slots)},
    )


def _match_network_node(nodes: list[dict[str, Any]], query: str) -> dict[str, Any] | None:
    """Find a Houdini network node by exact name, base_type/alias, or prefix."""
    q = (query or "").strip().lower()
    if not q:
        return None
    alias_map = {"transform": "xform", "geometry": "geo"}
    q_canon = alias_map.get(q, q)

    for n in nodes:
        if str(n.get("name") or "").strip().lower() == q:
            return n
    for n in nodes:
        bt = str(n.get("base_type") or n.get("type") or "").split("::", 1)[0].strip().lower()
        if bt in (q, q_canon):
            return n
    for n in nodes:
        name_l = str(n.get("name") or "").strip().lower()
        if name_l and (q in name_l or name_l in q or name_l.startswith(q_canon)):
            return n
    return None


def resolve_houdini_network_target(
    step: Any,
    ui_anchors: dict[str, Any] | None,
) -> GuiLocateOutcome | None:
    """L0 HOM pixel-accurate locator for movable Houdini network nodes, display flags, and ports.

    Returns None when the step is not a Network View dynamic target or bridge data is absent.
    Enforces strict inner-canvas visibility clipping so off-canvas nodes prompt 'press H' instead of
    drawing outside the Network View.
    """
    if not isinstance(ui_anchors, dict):
        return None
    ne = ui_anchors.get("network_editor")
    if not isinstance(ne, dict) or not ne.get("present"):
        return None

    nodes = ne.get("nodes") or []
    canvas_rect_raw = ne.get("canvas_rect_physical") or ne.get("pane_rect_physical")
    canvas_rect = (
        tuple(int(v) for v in canvas_rect_raw)
        if isinstance(canvas_rect_raw, (list, tuple)) and len(canvas_rect_raw) == 4
        else None
    )

    panel_low = str(getattr(step, "panel", "") or "").strip().lower()
    target_raw = str(getattr(step, "target", "") or "").strip()
    title_raw = str(getattr(step, "title", "") or "").strip()
    instr_raw = str(getattr(step, "instruction", "") or "").strip()
    combined = f"{target_raw} {title_raw} {instr_raw}".lower()
    exp = getattr(step, "expected_state", None)
    req = exp.get("required") if isinstance(exp, dict) and isinstance(exp.get("required"), dict) else {}

    is_network_panel = any(k in panel_low for k in ("network", "节点", "网络"))
    wants_display_flag = any(k in combined for k in ("蓝灯", "display flag", "显示旗标", "显示标记"))
    wants_connection = (
        bool(req.get("connections"))
        and any(k in combined for k in ("连接", "连线", "接入", "输出", "输入", "wire", "connect"))
    )

    if not is_network_panel and not wants_display_flag and not wants_connection:
        return None

    t0 = time.perf_counter()

    # 1. Display Flag (blue pill on right side of node)
    if wants_display_flag:
        disp_type = str(req.get("display_node_type") or "").strip()
        node = _match_network_node(nodes, disp_type) if disp_type else None
        if node is None:
            for nt in (req.get("node_types") or []):
                node = _match_network_node(nodes, str(nt))
                if node is not None:
                    break
        if node is None and target_raw:
            node = _match_network_node(nodes, target_raw)
        if node is not None:
            if not node.get("in_canvas", True):
                return GuiLocateOutcome(
                    state="expand_parent",
                    rect=canvas_rect,
                    matched_text=f"{node.get('name', '节点')} (画布外)",
                    confidence=1.0,
                    elapsed_ms=round((time.perf_counter() - t0) * 1000, 1),
                    method="gui_native_pane",
                    relay_stage="expand_parent",
                    relay_hint=f"目标节点「{node.get('name')}」当前在节点图视野外，请把鼠标移到节点图按 H 居中归位后再按 Alt+R",
                    shortcut_fallback="H",
                )
            df_rect = node.get("display_flag_rect_physical") or node.get("rect_physical")
            if isinstance(df_rect, (list, tuple)) and len(df_rect) == 4:
                return GuiLocateOutcome(
                    state="target_locked",
                    rect=tuple(int(v) for v in df_rect),
                    matched_text=f"{node.get('name')} 蓝灯",
                    confidence=1.0,
                    elapsed_ms=round((time.perf_counter() - t0) * 1000, 1),
                    method="gui_native_pane",
                    target_id=f"houdini.node.{node.get('name')}.display_flag",
                )

    # 2. Connection port guidance (highlight source output dot or target input dot)
    if wants_connection:
        conns = [c for c in (req.get("connections") or []) if isinstance(c, dict)]
        if conns:
            c0 = conns[0]
            src_node = _match_network_node(nodes, str(c0.get("from_type") or ""))
            dst_node = _match_network_node(nodes, str(c0.get("to_type") or ""))
            to_idx = int(c0.get("to_input", 0) or 0)
            target_node = dst_node or src_node
            if target_node is not None:
                if not target_node.get("in_canvas", True):
                    return GuiLocateOutcome(
                        state="expand_parent",
                        rect=canvas_rect,
                        matched_text=f"{target_node.get('name')} (画布外)",
                        confidence=1.0,
                        elapsed_ms=round((time.perf_counter() - t0) * 1000, 1),
                        method="gui_native_pane",
                        relay_stage="expand_parent",
                        relay_hint="待连线节点当前在画布外，请在节点图按 H 居中显示后再按 Alt+R",
                        shortcut_fallback="H",
                    )
                # Prefer target input port dot if dst exists, else source output port dot
                port_rect = None
                label = ""
                if dst_node is not None:
                    in_ports = dst_node.get("input_port_rects_physical") or []
                    if in_ports:
                        port_rect = in_ports[min(to_idx, len(in_ports) - 1)]
                        src_label = src_node.get("name") if src_node is not None else str(c0.get("from_type") or "上游")
                        label = f"把 {src_label} 底部连到 {dst_node.get('name')} 顶部输入口"
                elif src_node is not None:
                    out_ports = src_node.get("output_port_rects_physical") or []
                    if out_ports:
                        port_rect = out_ports[0]
                        label = f"从 {src_node.get('name')} 底部输出口拉线"
                if isinstance(port_rect, (list, tuple)) and len(port_rect) == 4:
                    return GuiLocateOutcome(
                        state="target_locked",
                        rect=tuple(int(v) for v in port_rect),
                        matched_text=label,
                        confidence=1.0,
                        elapsed_ms=round((time.perf_counter() - t0) * 1000, 1),
                        method="gui_native_pane",
                        target_id="houdini.node.port",
                    )

    # 3. Direct movable node highlight (e.g. double-click sphere_object1, select color1)
    if is_network_panel and nodes:
        node = _match_network_node(nodes, target_raw)
        if node is None:
            for nt in (req.get("node_types") or []):
                node = _match_network_node(nodes, str(nt))
                if node is not None:
                    break
        if node is not None:
            if not node.get("in_canvas", True):
                return GuiLocateOutcome(
                    state="expand_parent",
                    rect=canvas_rect,
                    matched_text=f"{node.get('name')} (画布外)",
                    confidence=1.0,
                    elapsed_ms=round((time.perf_counter() - t0) * 1000, 1),
                    method="gui_native_pane",
                    relay_stage="expand_parent",
                    relay_hint=f"节点「{node.get('name')}」已移出可见画布，请在节点图按 H 归位后重试",
                    shortcut_fallback="H",
                )
            nrect = node.get("rect_physical")
            if isinstance(nrect, (list, tuple)) and len(nrect) == 4:
                return GuiLocateOutcome(
                    state="target_locked",
                    rect=tuple(int(v) for v in nrect),
                    matched_text=str(node.get("name") or target_raw),
                    confidence=1.0,
                    elapsed_ms=round((time.perf_counter() - t0) * 1000, 1),
                    method="gui_native_pane",
                    target_id=f"houdini.node.{node.get('name')}",
                )

    return None
