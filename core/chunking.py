"""Adaptive tutorial chunking, subtitle window slicing, and post-merge auditing.

Splits long or dense tutorials into bounded, boundary-aware chunks for multimodal
planning while preserving zero-regression single-chunk behavior for short tutorials.
"""

from __future__ import annotations

import bisect
import copy
from dataclasses import dataclass, field
from difflib import SequenceMatcher
import math
import re
from statistics import median
from typing import Any

import config
from core.ingest import ExtractedFrame
from core.models import GuideStep, format_timestamp


def _normalize_node_type(raw: str) -> str:
    """Normalize Houdini versioned node types (e.g., 'polybevel::2.0' -> 'polybevel')."""
    text = str(raw or "").strip().lower()
    if "::" in text:
        text = text.split("::", 1)[0].strip()
    return text

_SUB_LINE_TS_RE = re.compile(r"^\[(?:(\d{1,2}):)?(\d{1,2}):(\d{2})(?:\.(\d+))?\]")

_DEFAULT_PAD_BEFORE_SEC = 10.0
_DEFAULT_PAD_AFTER_SEC = 12.0
_OOB_TOLERANCE_SEC = 3.0
_TIME_GAP_THRESHOLD_SEC = 60.0
_SUB_PAUSE_MIN_SEC = 2.0


@dataclass
class ChunkPlan:
    index: int
    core_start_sec: float
    core_end_sec: float
    window_start_sec: float
    window_end_sec: float
    core_frames: list[ExtractedFrame] = field(default_factory=list)
    context_before_frames: list[ExtractedFrame] = field(default_factory=list)
    context_after_frames: list[ExtractedFrame] = field(default_factory=list)
    frames: list[ExtractedFrame] = field(default_factory=list)
    subtitle_slice: str = ""
    core_subtitle_chars: int = 0
    core_ocr_chars: int = 0
    estimated_output_tokens: int = 0
    density_score: float = 0.0
    cut_reason: str = ""


def parse_subtitle_lines(subtitles_text: str) -> list[tuple[float, str]]:
    """Parse `[MM:SS]` or `[HH:MM:SS]` timestamped subtitle lines into sorted `(sec, line)` tuples."""
    if not subtitles_text or not subtitles_text.strip():
        return []

    parsed: list[tuple[float, str]] = []
    for raw_line in subtitles_text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        match = _SUB_LINE_TS_RE.match(line)
        if not match:
            continue
        hours = int(match.group(1) or 0)
        minutes = int(match.group(2))
        seconds = int(match.group(3))
        frac_str = match.group(4)
        frac = float(f"0.{frac_str}") if frac_str else 0.0
        ts_sec = round(hours * 3600 + minutes * 60 + seconds + frac, 3)
        parsed.append((ts_sec, line))

    parsed.sort(key=lambda item: item[0])
    return parsed


def _slice_untimestamped_text(
    text: str,
    start_sec: float,
    end_sec: float,
    total_duration_sec: float,
) -> str:
    """Slice plain untimestamped subtitles proportionally so multi-chunk prompts never repeat the full text."""
    cleaned = text.strip()
    if not cleaned or total_duration_sec <= 0.0:
        return ""

    ratio_start = max(0.0, min(1.0, start_sec / total_duration_sec))
    ratio_end = max(ratio_start, min(1.0, end_sec / total_duration_sec))
    if ratio_end <= ratio_start:
        return ""

    lines = [ln.strip() for ln in cleaned.splitlines() if ln.strip()]
    if len(lines) >= 2:
        total_lines = len(lines)
        li0 = int(math.floor(ratio_start * total_lines))
        li1 = int(math.floor(ratio_end * total_lines))
        if ratio_end >= 1.0 - 1e-9:
            li1 = total_lines
        if li1 <= li0:
            return ""
        return "\n".join(lines[li0:li1])

    total_chars = len(cleaned)
    ci0 = int(math.floor(ratio_start * total_chars))
    ci1 = int(math.floor(ratio_end * total_chars))
    if ratio_end >= 1.0 - 1e-9:
        ci1 = total_chars
    if ci1 <= ci0:
        return ""
    return cleaned[ci0:ci1].strip()


def slice_subtitles_for_window(
    subtitles_text: str,
    start_sec: float,
    end_sec: float,
    pad_before: float = _DEFAULT_PAD_BEFORE_SEC,
    pad_after: float = _DEFAULT_PAD_AFTER_SEC,
    *,
    total_duration_sec: float | None = None,
    is_single_chunk: bool = False,
    inclusive_end: bool = True,
    mark_sections: bool = True,
) -> str:
    """Slice subtitles for `[start_sec - pad_before, end_sec + pad_after]`.

    Never duplicates an entire untimestamped transcript across multiple chunks:
    - If input has no timestamped lines: returns verbatim only when `is_single_chunk=True`;
      otherwise slices proportionally when `total_duration_sec` is known, or returns `""`.
    - If input has timestamped lines: keeps only lines in the padded window and clearly
      separates `[核心区间]` from before/after context lines in multi-chunk mode.
    """
    if not subtitles_text or not subtitles_text.strip():
        return ""

    parsed = parse_subtitle_lines(subtitles_text)
    if not parsed:
        if is_single_chunk:
            return subtitles_text.strip()
        if total_duration_sec is not None and total_duration_sec > 0.0:
            sliced = _slice_untimestamped_text(subtitles_text, start_sec, end_sec, total_duration_sec)
            if not sliced:
                return ""
            if mark_sections:
                return (
                    f"[核心区间 {format_timestamp(start_sec)}~{format_timestamp(end_sec)}（按时长比例切分）]\n"
                    f"{sliced}"
                )
            return sliced
        return ""

    if is_single_chunk:
        return "\n".join(line for _, line in parsed)

    eff_pad_before = max(0.0, float(pad_before))
    eff_pad_after = max(0.0, float(pad_after))
    lo = max(0.0, start_sec - eff_pad_before)
    hi = end_sec + eff_pad_after

    before_lines: list[str] = []
    core_lines: list[str] = []
    after_lines: list[str] = []

    for ts, line in parsed:
        if ts < lo or ts > hi:
            continue
        if ts < start_sec:
            before_lines.append(line)
        elif (ts <= end_sec) if inclusive_end else (ts < end_sec):
            core_lines.append(line)
        else:
            after_lines.append(line)

    if not before_lines and not core_lines and not after_lines:
        return ""

    if not mark_sections:
        return "\n".join(before_lines + core_lines + after_lines)

    sections: list[str] = []
    if before_lines:
        sections.append(
            "[前文参考字幕（仅作上下文，勿重复输出步骤）]\n" + "\n".join(before_lines)
        )
    if core_lines:
        sections.append(
            f"[核心区间 {format_timestamp(start_sec)}~{format_timestamp(end_sec)}（仅输出本区间步骤）]\n"
            + "\n".join(core_lines)
        )
    if after_lines:
        sections.append(
            "[后文参考字幕（仅作上下文，勿重复输出步骤）]\n" + "\n".join(after_lines)
        )
    return "\n\n".join(sections)


def _estimate_output_tokens(frame_count: int, sub_chars: int, ocr_chars: int) -> int:
    return int(round(frame_count * 240.0 + sub_chars * 0.25 + ocr_chars * 0.20))


def _compute_density_score(
    span_sec: float,
    frame_count: int,
    sub_chars: int,
    ocr_chars: int,
    est_tokens: int,
    *,
    max_sec: float,
    max_frames: int,
    max_sub_chars: int,
    max_ocr_chars: int,
    max_est_output_tokens: int,
) -> float:
    ratios = (
        span_sec / max(1.0, max_sec),
        frame_count / max(1, max_frames),
        sub_chars / max(1, max_sub_chars),
        ocr_chars / max(1, max_ocr_chars),
        est_tokens / max(1, max_est_output_tokens),
    )
    return round(max(ratios), 3)


def _dedupe_frames_preserve_order(frames: list[ExtractedFrame]) -> list[ExtractedFrame]:
    seen: set[tuple[str, float]] = set()
    result: list[ExtractedFrame] = []
    for frame in frames:
        key = (frame.rel_path, float(frame.timestamp_sec))
        if key in seen:
            continue
        seen.add(key)
        result.append(frame)
    return result


def _measure_interval(
    start_sec: float,
    end_sec: float,
    *,
    is_first: bool,
    is_last: bool,
    frame_ts: list[float],
    frame_ocr_prefix: list[int],
    sub_ts: list[float],
    sub_char_prefix: list[int],
    untimestamped_sub_chars: int,
    total_duration: float,
) -> tuple[int, int, int, int]:
    """Return `(frame_count, sub_chars, ocr_chars, est_tokens)` for an interval in O(log N)."""
    f_lo = 0 if is_first else bisect.bisect_left(frame_ts, start_sec)
    f_hi = len(frame_ts) if is_last else bisect.bisect_left(frame_ts, end_sec)
    frame_count = max(0, f_hi - f_lo)
    ocr_chars = max(0, frame_ocr_prefix[f_hi] - frame_ocr_prefix[f_lo])

    if sub_ts:
        s_lo = 0 if is_first else bisect.bisect_left(sub_ts, start_sec)
        s_hi = len(sub_ts) if is_last else bisect.bisect_left(sub_ts, end_sec)
        sub_chars = max(0, sub_char_prefix[s_hi] - sub_char_prefix[s_lo])
    elif untimestamped_sub_chars > 0 and total_duration > 0.0:
        span = max(0.0, end_sec - start_sec)
        sub_chars = int(round(untimestamped_sub_chars * min(1.0, span / total_duration)))
    else:
        sub_chars = untimestamped_sub_chars if (is_first and is_last) else 0

    est_tokens = _estimate_output_tokens(frame_count, sub_chars, ocr_chars)
    return frame_count, sub_chars, ocr_chars, est_tokens


def _find_budget_limit(
    cursor: float,
    is_first: bool,
    time_limit: float,
    min_allowed: float,
    *,
    frame_ts: list[float],
    frame_ocr_lens: list[int],
    sub_ts: list[float],
    sub_char_lens: list[int],
    untimestamped_sub_chars: int,
    total_duration: float,
    max_frames: int,
    max_sub_chars: int,
    max_ocr_chars: int,
    max_est_output_tokens: int,
) -> tuple[float, str, bool]:
    """Find the earliest budget-enforced end timestamp in `(cursor, time_limit]`.

    Returns `(hard_end_sec, trigger_reason, frame_limit_triggered)`.
    """
    hard_end = time_limit
    trigger_reason = "max_duration"
    frame_triggered = False

    f_start = 0 if is_first else bisect.bisect_left(frame_ts, cursor)
    f_end = bisect.bisect_right(frame_ts, time_limit)

    # 1. Hard frame count limit (allowed to override min_sec on extreme bursts)
    if f_end - f_start > max_frames:
        overflow_idx = f_start + max_frames
        overflow_ts = frame_ts[overflow_idx]
        last_ok_ts = frame_ts[overflow_idx - 1]
        if overflow_ts <= cursor or overflow_ts == last_ok_ts:
            # Advance past tied timestamps so we never stall or create 0-length chunks
            next_idx = bisect.bisect_right(frame_ts, overflow_ts)
            if next_idx < f_end:
                overflow_ts = frame_ts[next_idx]
            else:
                overflow_ts = min(time_limit, max(cursor + 1.0, overflow_ts + 0.5))
        if overflow_ts < hard_end:
            hard_end = overflow_ts
            trigger_reason = "density_max_frames"
            frame_triggered = True

    # 2. OCR char limit (respects min_sec protection)
    ocr_acc = 0
    for idx in range(f_start, f_end):
        ocr_acc += frame_ocr_lens[idx]
        if ocr_acc > max_ocr_chars:
            cand = min(time_limit, max(min_allowed, frame_ts[idx]))
            if cand < hard_end:
                hard_end = cand
                trigger_reason = "density_ocr_chars"
                frame_triggered = False
            break

    # 3. Subtitle char limit (respects min_sec protection)
    if sub_ts:
        s_start = 0 if is_first else bisect.bisect_left(sub_ts, cursor)
        s_end = bisect.bisect_right(sub_ts, time_limit)
        sub_acc = 0
        for idx in range(s_start, s_end):
            sub_acc += sub_char_lens[idx]
            if sub_acc > max_sub_chars:
                cand = min(time_limit, max(min_allowed, sub_ts[idx]))
                if cand < hard_end:
                    hard_end = cand
                    trigger_reason = "density_sub_chars"
                    frame_triggered = False
                break
    elif untimestamped_sub_chars > max_sub_chars and total_duration > 0.0:
        max_span = total_duration * (max_sub_chars / float(untimestamped_sub_chars))
        cand = min(time_limit, max(min_allowed, cursor + max_span))
        if cand < hard_end:
            hard_end = cand
            trigger_reason = "density_sub_chars"
            frame_triggered = False

    # 4. Combined estimated output token limit (respects min_sec protection)
    events: list[tuple[float, int, int, int]] = []
    for idx in range(f_start, f_end):
        events.append((frame_ts[idx], 1, 0, frame_ocr_lens[idx]))
    if sub_ts:
        s_start = 0 if is_first else bisect.bisect_left(sub_ts, cursor)
        s_end = bisect.bisect_right(sub_ts, time_limit)
        for idx in range(s_start, s_end):
            events.append((sub_ts[idx], 0, sub_char_lens[idx], 0))
    events.sort(key=lambda item: item[0])

    ev_frames = 0
    ev_subs = 0
    ev_ocr = 0
    untimed_rate = (
        (untimestamped_sub_chars / total_duration)
        if (not sub_ts and untimestamped_sub_chars > 0 and total_duration > 0.0)
        else 0.0
    )
    for ev_ts, df, ds, do in events:
        ev_frames += df
        ev_subs += ds
        ev_ocr += do
        eff_subs = ev_subs + (int(round(untimed_rate * max(0.0, ev_ts - cursor))) if untimed_rate > 0 else 0)
        if _estimate_output_tokens(ev_frames, eff_subs, ev_ocr) > max_est_output_tokens:
            cand = min(time_limit, max(min_allowed, ev_ts))
            if cand < hard_end:
                hard_end = cand
                trigger_reason = "density_est_output_tokens"
                frame_triggered = False
            break

    # Also check untimestamped subtitle token cap when there are few/no discrete events
    if untimed_rate > 0.0:
        span_tok_rate = untimed_rate * 0.25
        if span_tok_rate > 0.0:
            max_span = max_est_output_tokens / span_tok_rate
            cand = min(time_limit, max(min_allowed, cursor + max_span))
            if cand < hard_end:
                hard_end = cand
                trigger_reason = "density_est_output_tokens"
                frame_triggered = False

    return hard_end, trigger_reason, frame_triggered


def _score_cut_candidate(
    cut_ts: float,
    *,
    preferred_end: float,
    win_lo: float,
    win_hi: float,
    sub_ts: list[float],
    frame_ts: list[float],
    median_frame_gap: float,
) -> tuple[float, str]:
    """Score a candidate boundary timestamp; higher means a cleaner operation boundary."""
    half_width = max(15.0, (win_hi - win_lo) / 2.0)
    prox_score = max(0.0, 1.0 - abs(cut_ts - preferred_end) / (half_width * 1.5))

    sub_bonus = 0.0
    best_signal = ""
    if len(sub_ts) >= 2:
        idx = bisect.bisect_right(sub_ts, cut_ts)
        if 0 < idx < len(sub_ts):
            gap = sub_ts[idx] - sub_ts[idx - 1]
            if gap >= _SUB_PAUSE_MIN_SEC:
                sub_bonus = 1.2 + min(1.3, (gap - _SUB_PAUSE_MIN_SEC) * 0.25)
                best_signal = "subtitle_pause"
            elif gap < 1.0:
                sub_bonus = -0.4

    frame_bonus = 0.0
    if frame_ts:
        idx = bisect.bisect_right(frame_ts, cut_ts)
        if 0 < idx < len(frame_ts):
            left_ts = frame_ts[idx - 1]
            right_ts = frame_ts[idx]
            fgap = right_ts - left_ts
            clearance = min(cut_ts - left_ts, right_ts - cut_ts)
            if clearance < 0.4 and fgap >= 1.0:
                frame_bonus = -0.3
            else:
                ratio = fgap / max(4.0, median_frame_gap)
                if ratio >= 1.2 or fgap >= 15.0:
                    frame_bonus = min(1.8, 0.5 + 0.5 * min(2.6, ratio))
                    if frame_bonus > sub_bonus:
                        best_signal = "frame_gap"
                else:
                    frame_bonus = 0.15
        else:
            nearest_dist = min(abs(cut_ts - frame_ts[0]), abs(cut_ts - frame_ts[-1]))
            if nearest_dist < 0.4:
                frame_bonus = -0.2

    total_score = prox_score + sub_bonus + frame_bonus
    return total_score, best_signal


def _choose_best_cut(
    cursor: float,
    is_first: bool,
    hard_end: float,
    trigger_reason: str,
    frame_triggered: bool,
    *,
    total_duration: float,
    target_sec: float,
    max_sec: float,
    min_sec: float,
    max_frames: int,
    sub_ts: list[float],
    frame_ts: list[float],
    median_frame_gap: float,
) -> tuple[float, str]:
    """Select the highest-scoring operation boundary inside the feasible cut window."""
    max_allowed_ts = min(total_duration, math.floor((cursor + max_sec) * 1000.0) / 1000.0)
    clamped_hard = min(hard_end, max_allowed_ts)

    rem_sec = total_duration - cursor
    if clamped_hard >= cursor + target_sec:
        # Time-driven split: aim near target_sec (or balance if remaining <= ~2 * target_sec)
        if rem_sec <= target_sec * 2.15 and rem_sec > max(target_sec * 1.35, min_sec * 2.0):
            preferred_end = min(clamped_hard, max(cursor + min_sec, cursor + rem_sec / 2.0))
        else:
            preferred_end = min(clamped_hard, cursor + target_sec)
        win_lo = max(cursor + min_sec, preferred_end - min(75.0, target_sec * 0.25))
        win_hi = min(clamped_hard, preferred_end + min(90.0, target_sec * 0.30))
        # Avoid leaving an orphan tail shorter than min_sec when possible
        if total_duration - win_hi < min_sec and (total_duration - min_sec) > win_lo:
            win_hi = min(win_hi, total_duration - min_sec)
        base_reason = "target_duration"
    else:
        # Density-driven split: cut at or slightly before hard_end at the best boundary
        span = max(0.0, clamped_hard - cursor)
        if frame_triggered and clamped_hard < cursor + min_sec:
            search_floor = max(cursor + 0.5, cursor + span * 0.5)
        else:
            search_floor = min(clamped_hard, cursor + min_sec)
        win_lo = max(search_floor, clamped_hard - min(60.0, span * 0.35))
        win_hi = clamped_hard
        preferred_end = clamped_hard
        base_reason = trigger_reason

    if win_lo > win_hi:
        win_lo = win_hi

    # Gather candidate cut points inside [win_lo, win_hi]
    candidates: list[float] = [preferred_end, win_hi]

    if len(sub_ts) >= 2:
        s_lo = max(0, bisect.bisect_left(sub_ts, win_lo) - 1)
        s_hi = min(len(sub_ts) - 1, bisect.bisect_right(sub_ts, win_hi))
        for idx in range(s_lo, s_hi):
            gap = sub_ts[idx + 1] - sub_ts[idx]
            if gap >= _SUB_PAUSE_MIN_SEC:
                mid = (sub_ts[idx] + sub_ts[idx + 1]) / 2.0
                if win_lo <= mid <= win_hi:
                    candidates.append(mid)

    if len(frame_ts) >= 2:
        f_lo = max(0, bisect.bisect_left(frame_ts, win_lo) - 1)
        f_hi = min(len(frame_ts) - 1, bisect.bisect_right(frame_ts, win_hi))
        for idx in range(f_lo, f_hi):
            fgap = frame_ts[idx + 1] - frame_ts[idx]
            if fgap > 0.0:
                mid = (frame_ts[idx] + frame_ts[idx + 1]) / 2.0
                if win_lo <= mid <= win_hi:
                    candidates.append(mid)

    # Deduplicate rounded candidates and enforce strict hard bounds
    f_start = 0 if is_first else bisect.bisect_left(frame_ts, cursor)
    valid_candidates: list[float] = []
    seen_rounded: set[float] = set()
    for raw_t in candidates:
        t = round(max(win_lo, min(win_hi, raw_t)), 3)
        if t <= cursor or t >= total_duration:
            continue
        if t - cursor > max_sec + 1e-6:
            t = max_allowed_ts
        if t in seen_rounded:
            continue
        seen_rounded.add(t)
        valid_candidates.append(t)

    if not valid_candidates:
        fallback = round(min(max_allowed_ts, max(cursor + 0.5, clamped_hard)), 3)
        if fallback >= total_duration:
            fallback = round((cursor + total_duration) / 2.0, 3)
        return fallback, base_reason

    # If frame_triggered, prefer candidates that strictly keep frame_count <= max_frames
    if frame_triggered:
        frame_safe = [
            t for t in valid_candidates if (bisect.bisect_left(frame_ts, t) - f_start) <= max_frames
        ]
        if frame_safe:
            valid_candidates = frame_safe

    best_ts = valid_candidates[0]
    best_score = -1e9
    best_signal = ""
    for cand_t in valid_candidates:
        score, signal = _score_cut_candidate(
            cand_t,
            preferred_end=preferred_end,
            win_lo=win_lo,
            win_hi=win_hi,
            sub_ts=sub_ts,
            frame_ts=frame_ts,
            median_frame_gap=median_frame_gap,
        )
        if score > best_score + 1e-9 or (
            abs(score - best_score) <= 1e-9 and abs(cand_t - preferred_end) < abs(best_ts - preferred_end)
        ):
            best_score = score
            best_ts = cand_t
            best_signal = signal

    reason = f"{base_reason}+{best_signal}" if best_signal else base_reason
    return best_ts, reason


def plan_adaptive_chunks(
    frames: list[ExtractedFrame],
    subtitles_text: str,
    frame_ocr: dict[str, str] | None,
    duration_sec: float,
    target_sec: float | None = None,
    max_sec: float | None = None,
    min_sec: float | None = None,
    max_frames: int | None = None,
    max_sub_chars: int | None = None,
    max_ocr_chars: int | None = None,
    max_est_output_tokens: int | None = None,
) -> list[ChunkPlan]:
    """Plan seamless, boundary-aware chunks based on duration, frame, subtitle, OCR, and output budgets."""
    eff_max_sec = max(1.0, float(config.PLANNER_CHUNK_MAX_SEC if max_sec is None else max_sec))
    eff_target_sec = max(1.0, min(float(config.PLANNER_CHUNK_TARGET_SEC if target_sec is None else target_sec), eff_max_sec))
    eff_min_sec = max(1.0, min(float(config.PLANNER_CHUNK_MIN_SEC if min_sec is None else min_sec), eff_target_sec))
    eff_max_frames = max(1, int(config.PLANNER_CHUNK_MAX_FRAMES if max_frames is None else max_frames))
    eff_max_sub_chars = max(1, int(config.PLANNER_CHUNK_MAX_SUB_CHARS if max_sub_chars is None else max_sub_chars))
    eff_max_ocr_chars = max(1, int(config.PLANNER_CHUNK_MAX_OCR_CHARS if max_ocr_chars is None else max_ocr_chars))
    eff_max_est_tokens = max(
        1,
        int(config.PLANNER_CHUNK_MAX_EST_OUTPUT_TOKENS if max_est_output_tokens is None else max_est_output_tokens),
    )

    sorted_frames = sorted(frames or [], key=lambda f: float(f.timestamp_sec))
    last_frame_ts = float(sorted_frames[-1].timestamp_sec) if sorted_frames else 0.0
    total_duration = round(max(0.0, float(duration_sec or 0.0), last_frame_ts), 3)

    ocr_map = frame_ocr or {}
    frame_ts = [float(f.timestamp_sec) for f in sorted_frames]
    frame_ocr_lens = [len((ocr_map.get(f.rel_path) or "").strip()) for f in sorted_frames]
    frame_ocr_prefix = [0]
    for length in frame_ocr_lens:
        frame_ocr_prefix.append(frame_ocr_prefix[-1] + length)

    parsed_subs = parse_subtitle_lines(subtitles_text or "")
    sub_ts = [ts for ts, _ in parsed_subs]
    sub_char_lens = [len(line) for _, line in parsed_subs]
    sub_char_prefix = [0]
    for length in sub_char_lens:
        sub_char_prefix.append(sub_char_prefix[-1] + length)

    untimestamped_sub_chars = len((subtitles_text or "").strip()) if not parsed_subs else 0

    total_frames = len(sorted_frames)
    total_ocr_chars = frame_ocr_prefix[-1]
    total_sub_chars = sub_char_prefix[-1] if parsed_subs else untimestamped_sub_chars
    total_est_tokens = _estimate_output_tokens(total_frames, total_sub_chars, total_ocr_chars)

    # Fast path for short, lightweight tutorials (zero regression)
    if (
        total_duration <= eff_max_sec + 1e-6
        and total_frames <= eff_max_frames
        and total_sub_chars <= eff_max_sub_chars
        and total_ocr_chars <= eff_max_ocr_chars
        and total_est_tokens <= eff_max_est_tokens
    ):
        single_sub_slice = slice_subtitles_for_window(
            subtitles_text or "",
            0.0,
            total_duration,
            pad_before=0.0,
            pad_after=0.0,
            total_duration_sec=total_duration,
            is_single_chunk=True,
            inclusive_end=True,
            mark_sections=False,
        )
        density = _compute_density_score(
            total_duration,
            total_frames,
            total_sub_chars,
            total_ocr_chars,
            total_est_tokens,
            max_sec=eff_max_sec,
            max_frames=eff_max_frames,
            max_sub_chars=eff_max_sub_chars,
            max_ocr_chars=eff_max_ocr_chars,
            max_est_output_tokens=eff_max_est_tokens,
        )
        return [
            ChunkPlan(
                index=1,
                core_start_sec=0.0,
                core_end_sec=total_duration,
                window_start_sec=0.0,
                window_end_sec=total_duration,
                core_frames=list(sorted_frames),
                context_before_frames=[],
                context_after_frames=[],
                frames=list(sorted_frames),
                subtitle_slice=single_sub_slice,
                core_subtitle_chars=total_sub_chars,
                core_ocr_chars=total_ocr_chars,
                estimated_output_tokens=total_est_tokens,
                density_score=density,
                cut_reason="single_chunk_fast_path",
            )
        ]

    frame_gaps = [
        frame_ts[i + 1] - frame_ts[i]
        for i in range(len(frame_ts) - 1)
        if frame_ts[i + 1] > frame_ts[i]
    ]
    median_frame_gap = float(median(frame_gaps)) if frame_gaps else 12.0

    # Build contiguous seamless intervals covering [0.0, total_duration]
    intervals: list[tuple[float, float, str]] = []
    cursor = 0.0
    max_iters = max(4, int(math.ceil(total_duration / max(1.0, eff_min_sec))) + total_frames + 10)

    for _ in range(max_iters):
        is_first = len(intervals) == 0
        rem_sec = total_duration - cursor
        if rem_sec <= 1e-6:
            break

        rem_frames, rem_subs, rem_ocr, rem_toks = _measure_interval(
            cursor,
            total_duration,
            is_first=is_first,
            is_last=True,
            frame_ts=frame_ts,
            frame_ocr_prefix=frame_ocr_prefix,
            sub_ts=sub_ts,
            sub_char_prefix=sub_char_prefix,
            untimestamped_sub_chars=untimestamped_sub_chars,
            total_duration=total_duration,
        )
        fits_all_budgets = (
            rem_sec <= eff_max_sec + 1e-6
            and rem_frames <= eff_max_frames
            and rem_subs <= eff_max_sub_chars
            and rem_ocr <= eff_max_ocr_chars
            and rem_toks <= eff_max_est_tokens
        )
        # Keep remaining tail whole if it fits all budgets AND is reasonably close to target_sec
        if fits_all_budgets and (not is_first and rem_sec <= min(eff_max_sec, eff_target_sec * 1.45) + 1e-6):
            intervals.append((cursor, total_duration, "final_remainder"))
            cursor = total_duration
            break

        time_limit = min(total_duration, math.floor((cursor + eff_max_sec) * 1000.0) / 1000.0)
        min_allowed = min(time_limit, cursor + eff_min_sec)
        hard_end, trigger_reason, frame_triggered = _find_budget_limit(
            cursor,
            is_first,
            time_limit,
            min_allowed,
            frame_ts=frame_ts,
            frame_ocr_lens=frame_ocr_lens,
            sub_ts=sub_ts,
            sub_char_lens=sub_char_lens,
            untimestamped_sub_chars=untimestamped_sub_chars,
            total_duration=total_duration,
            max_frames=eff_max_frames,
            max_sub_chars=eff_max_sub_chars,
            max_ocr_chars=eff_max_ocr_chars,
            max_est_output_tokens=eff_max_est_tokens,
        )

        # If even the tightest allowed end reaches total_duration (e.g. final sliver <= min_sec
        # or a budget-safe tail close to target_sec), emit the final chunk.
        if (
            hard_end >= total_duration - 1e-6
            and rem_sec <= eff_max_sec + 1e-6
            and (
                min_allowed >= total_duration - 1e-6
                or rem_sec <= min(eff_max_sec, eff_target_sec * 1.45) + 1e-6
            )
        ):
            intervals.append((cursor, total_duration, "final_remainder"))
            cursor = total_duration
            break

        cut_ts, reason = _choose_best_cut(
            cursor,
            is_first,
            hard_end,
            trigger_reason,
            frame_triggered,
            total_duration=total_duration,
            target_sec=eff_target_sec,
            max_sec=eff_max_sec,
            min_sec=eff_min_sec,
            max_frames=eff_max_frames,
            sub_ts=sub_ts,
            frame_ts=frame_ts,
            median_frame_gap=median_frame_gap,
        )
        # Strict monotonicity and max_sec safeguard
        cut_ts = min(cut_ts, time_limit)
        if cut_ts <= cursor + 1e-6 or cut_ts >= total_duration - 1e-6:
            if rem_sec <= eff_max_sec + 1e-6:
                intervals.append((cursor, total_duration, "final_remainder"))
                cursor = total_duration
                break
            cut_ts = time_limit
            reason = "max_duration"

        intervals.append((cursor, cut_ts, reason))
        cursor = cut_ts

    if not intervals:
        intervals.append((0.0, total_duration, "single_chunk_fallback"))
    elif intervals[-1][1] < total_duration:
        # Ensure complete coverage up to total_duration respecting max_sec
        while intervals[-1][1] < total_duration - 1e-6:
            prev_end = intervals[-1][1]
            next_end = min(total_duration, round(prev_end + eff_max_sec, 3))
            intervals.append((prev_end, next_end, "max_duration_tail"))

    # Assign frames strictly once per chunk: [core_start, core_end) for non-last, [core_start, core_end] for last
    total_chunks = len(intervals)
    per_chunk_core_frames: list[list[ExtractedFrame]] = [[] for _ in range(total_chunks)]
    for frame in sorted_frames:
        fts = float(frame.timestamp_sec)
        assigned = total_chunks - 1
        for idx, (c_start, c_end, _) in enumerate(intervals):
            if idx == 0 and total_chunks == 1:
                assigned = 0
                break
            if idx == 0:
                if fts < c_end:
                    assigned = 0
                    break
            elif idx == total_chunks - 1:
                assigned = idx
                break
            else:
                if c_start <= fts < c_end:
                    assigned = idx
                    break
        per_chunk_core_frames[assigned].append(frame)

    plans: list[ChunkPlan] = []
    for idx, (c_start, c_end, reason) in enumerate(intervals):
        is_first = idx == 0
        is_last = idx == total_chunks - 1
        core_frames = per_chunk_core_frames[idx]

        ctx_before: list[ExtractedFrame] = []
        if not is_first:
            for prev_idx in range(idx - 1, -1, -1):
                if per_chunk_core_frames[prev_idx]:
                    ctx_before = [per_chunk_core_frames[prev_idx][-1]]
                    break

        ctx_after: list[ExtractedFrame] = []
        if not is_last:
            for next_idx in range(idx + 1, total_chunks):
                if per_chunk_core_frames[next_idx]:
                    ctx_after = [per_chunk_core_frames[next_idx][0]]
                    break

        combined_frames = _dedupe_frames_preserve_order(ctx_before + core_frames + ctx_after)

        win_start = 0.0 if is_first else round(max(0.0, c_start - _DEFAULT_PAD_BEFORE_SEC), 3)
        win_end = total_duration if is_last else round(min(total_duration, c_end + _DEFAULT_PAD_AFTER_SEC), 3)

        sub_slice = slice_subtitles_for_window(
            subtitles_text or "",
            c_start,
            c_end,
            pad_before=0.0 if is_first else _DEFAULT_PAD_BEFORE_SEC,
            pad_after=0.0 if is_last else _DEFAULT_PAD_AFTER_SEC,
            total_duration_sec=total_duration,
            is_single_chunk=(total_chunks == 1),
            inclusive_end=is_last,
            mark_sections=(total_chunks > 1),
        )

        f_count, sub_chars, ocr_chars, est_tokens = _measure_interval(
            c_start,
            c_end,
            is_first=is_first,
            is_last=is_last,
            frame_ts=frame_ts,
            frame_ocr_prefix=frame_ocr_prefix,
            sub_ts=sub_ts,
            sub_char_prefix=sub_char_prefix,
            untimestamped_sub_chars=untimestamped_sub_chars,
            total_duration=total_duration,
        )
        density = _compute_density_score(
            max(0.0, c_end - c_start),
            f_count,
            sub_chars,
            ocr_chars,
            est_tokens,
            max_sec=eff_max_sec,
            max_frames=eff_max_frames,
            max_sub_chars=eff_max_sub_chars,
            max_ocr_chars=eff_max_ocr_chars,
            max_est_output_tokens=eff_max_est_tokens,
        )

        plans.append(
            ChunkPlan(
                index=idx + 1,
                core_start_sec=c_start,
                core_end_sec=c_end,
                window_start_sec=win_start,
                window_end_sec=win_end,
                core_frames=core_frames,
                context_before_frames=ctx_before,
                context_after_frames=ctx_after,
                frames=combined_frames,
                subtitle_slice=sub_slice,
                core_subtitle_chars=sub_chars,
                core_ocr_chars=ocr_chars,
                estimated_output_tokens=est_tokens,
                density_score=density,
                cut_reason=reason,
            )
        )

    return plans


def _in_chunk_core(
    plan: ChunkPlan,
    ts_sec: float,
    *,
    is_first: bool,
    is_last: bool,
) -> bool:
    if is_first and is_last:
        return True
    if is_first:
        return ts_sec < plan.core_end_sec
    if is_last:
        return ts_sec >= plan.core_start_sec
    return plan.core_start_sec <= ts_sec < plan.core_end_sec


def _nearest_frame(frames: list[ExtractedFrame], ts_sec: float) -> ExtractedFrame | None:
    if not frames:
        return None
    return min(frames, key=lambda f: abs(float(f.timestamp_sec) - ts_sec))


def _step_richness(step: GuideStep) -> tuple[int, int, int, int, int]:
    return (
        len(step.params),
        1 if step.expected_state else 0,
        len(step.ui_path),
        (1 if step.goal else 0) + (1 if (step.principle or step.reason) else 0),
        len(step.instruction),
    )


def _merge_duplicate_step(winner: GuideStep, loser: GuideStep) -> GuideStep:
    """Keep the richer step while backfilling any missing structured details from the duplicate."""
    if loser.params:
        existing_names = {p.name.strip().lower() for p in winner.params if p.name.strip()}
        for param in loser.params:
            key = param.name.strip().lower()
            if key and key not in existing_names:
                winner.params.append(copy.deepcopy(param))
                existing_names.add(key)

    if not winner.ui_path and loser.ui_path:
        winner.ui_path = list(loser.ui_path)
    if not winner.goal and loser.goal:
        winner.goal = loser.goal
    if not winner.principle and loser.principle:
        winner.principle = loser.principle
    if not winner.reason and loser.reason:
        winner.reason = loser.reason
    if not winner.expected_state and loser.expected_state:
        winner.expected_state = copy.deepcopy(loser.expected_state)
    if not winner.panel and loser.panel:
        winner.panel = loser.panel
    if not winner.target and loser.target:
        winner.target = loser.target
    if not winner.frame_file and loser.frame_file:
        winner.frame_file = loser.frame_file
    if not winner.review_note and loser.review_note and winner.needs_review:
        winner.review_note = loser.review_note
    return winner


def _are_duplicate_steps(prev: GuideStep, curr: GuideStep) -> bool:
    time_diff = abs(float(curr.timestamp_sec) - float(prev.timestamp_sec))
    close_in_time = time_diff <= 6.0
    near_same_frame = (
        bool(curr.frame_file and prev.frame_file and curr.frame_file == prev.frame_file)
        and time_diff <= 15.0
    )
    if not (close_in_time or near_same_frame):
        return False

    same_target = bool(
        curr.target
        and prev.target
        and curr.target.strip().lower() == prev.target.strip().lower()
    )
    title_sim = SequenceMatcher(None, prev.title.strip().lower(), curr.title.strip().lower()).ratio()
    instr_sim = SequenceMatcher(
        None,
        prev.instruction.strip().lower(),
        curr.instruction.strip().lower(),
    ).ratio()
    return same_target or title_sim >= 0.55 or instr_sim >= 0.55


def merge_and_audit_chunks(
    chunk_plans: list[ChunkPlan],
    chunk_steps_map: dict[int, list[GuideStep]],
    all_frames: list[ExtractedFrame],
    duration_sec: float,
) -> tuple[list[GuideStep], dict[str, Any]]:
    """Merge out-of-order chunk outputs with ownership filtering, deduplication, and health audit."""
    ordered_plans = sorted(chunk_plans or [], key=lambda c: c.index)
    total_chunks = len(ordered_plans)
    plan_by_index = {p.index: p for p in ordered_plans}
    first_idx = ordered_plans[0].index if ordered_plans else 1
    last_idx = ordered_plans[-1].index if ordered_plans else 1

    frame_by_path = {f.rel_path: f for f in (all_frames or [])}

    # 1. Unique ownership filtering (multi-chunk only)
    out_of_bounds_dropped = 0
    kept_records: list[tuple[float, int, int, GuideStep]] = []

    ordered_keys: list[int] = [p.index for p in ordered_plans]
    for extra_key in sorted(chunk_steps_map.keys()):
        if extra_key not in plan_by_index:
            ordered_keys.append(extra_key)

    for c_idx in ordered_keys:
        raw_steps = chunk_steps_map.get(c_idx) or []
        plan = plan_by_index.get(c_idx)
        is_first = c_idx == first_idx
        is_last = c_idx == last_idx

        for orig_idx, raw_step in enumerate(raw_steps):
            step = copy.deepcopy(raw_step)
            ts = float(step.timestamp_sec)

            if total_chunks > 1 and plan is not None:
                if not _in_chunk_core(plan, ts, is_first=is_first, is_last=is_last):
                    if not is_first and ts < plan.core_start_sec:
                        excess = plan.core_start_sec - ts
                    elif not is_last and ts >= plan.core_end_sec:
                        excess = ts - plan.core_end_sec
                    else:
                        excess = 0.0

                    belongs_to_other = any(
                        other.index != c_idx
                        and _in_chunk_core(
                            other,
                            ts,
                            is_first=(other.index == first_idx),
                            is_last=(other.index == last_idx),
                        )
                        for other in ordered_plans
                    )
                    if excess > _OOB_TOLERANCE_SEC and belongs_to_other:
                        out_of_bounds_dropped += 1
                        continue

            # Align frame_file with all_frames if missing or badly mismatched
            if all_frames:
                matched = frame_by_path.get(step.frame_file)
                if matched is None:
                    near = _nearest_frame(all_frames, ts)
                    if near is not None:
                        step.frame_file = near.rel_path
                elif abs(float(matched.timestamp_sec) - ts) > 22.0:
                    near = _nearest_frame(all_frames, ts)
                    if near is not None and abs(float(near.timestamp_sec) - ts) < 12.0:
                        step.frame_file = near.rel_path

            step.timestamp_label = format_timestamp(ts)
            kept_records.append((ts, c_idx, orig_idx, step))

    # 2. Strict chronological sort + similar-duplicate deduplication
    kept_records.sort(key=lambda rec: (rec[0], rec[1], rec[2]))

    merged_records: list[tuple[int, GuideStep]] = []
    duplicates_removed = 0
    for _, c_idx, _, step in kept_records:
        if merged_records:
            prev_c_idx, prev_step = merged_records[-1]
            if _are_duplicate_steps(prev_step, step):
                duplicates_removed += 1
                if _step_richness(step) > _step_richness(prev_step):
                    merged_records[-1] = (c_idx, _merge_duplicate_step(step, prev_step))
                else:
                    merged_records[-1] = (prev_c_idx, _merge_duplicate_step(prev_step, step))
                continue
        merged_records.append((c_idx, step))

    merged_steps: list[GuideStep] = []
    chunk_step_counts: dict[int, int] = {p.index: 0 for p in ordered_plans}
    for new_idx, (c_idx, step) in enumerate(merged_records, start=1):
        step.index = new_idx
        merged_steps.append(step)
        chunk_step_counts[c_idx] = chunk_step_counts.get(c_idx, 0) + 1

    empty_chunks = [p.index for p in ordered_plans if chunk_step_counts.get(p.index, 0) == 0]

    # 3. Time gap audit (>= 60s)
    effective_duration = max(
        0.0,
        float(duration_sec or 0.0),
        float(ordered_plans[-1].core_end_sec) if ordered_plans else 0.0,
        float(merged_steps[-1].timestamp_sec) if merged_steps else 0.0,
    )
    time_gaps: list[dict[str, float]] = []
    if not merged_steps:
        if effective_duration >= _TIME_GAP_THRESHOLD_SEC:
            time_gaps.append(
                {
                    "from_sec": 0.0,
                    "to_sec": round(effective_duration, 2),
                    "gap_sec": round(effective_duration, 2),
                }
            )
    else:
        first_ts = float(merged_steps[0].timestamp_sec)
        if first_ts >= _TIME_GAP_THRESHOLD_SEC:
            time_gaps.append(
                {
                    "from_sec": 0.0,
                    "to_sec": round(first_ts, 2),
                    "gap_sec": round(first_ts, 2),
                }
            )
        for idx in range(len(merged_steps) - 1):
            t0 = float(merged_steps[idx].timestamp_sec)
            t1 = float(merged_steps[idx + 1].timestamp_sec)
            gap = t1 - t0
            if gap >= _TIME_GAP_THRESHOLD_SEC:
                time_gaps.append(
                    {
                        "from_sec": round(t0, 2),
                        "to_sec": round(t1, 2),
                        "gap_sec": round(gap, 2),
                    }
                )
        last_ts = float(merged_steps[-1].timestamp_sec)
        tail_gap = effective_duration - last_ts
        if tail_gap >= _TIME_GAP_THRESHOLD_SEC:
            time_gaps.append(
                {
                    "from_sec": round(last_ts, 2),
                    "to_sec": round(effective_duration, 2),
                    "gap_sec": round(tail_gap, 2),
                }
            )

    # 4. Cross-chunk upstream dependency audit on expected_state.required.connections
    defined_node_first_chunk: dict[str, int] = {}
    cross_chunk_dependencies: list[dict[str, Any]] = []
    unresolved_dependency_count = 0

    for c_idx, step in merged_records:
        expected = step.expected_state if isinstance(step.expected_state, dict) else {}
        required = expected.get("required") if isinstance(expected.get("required"), dict) else {}
        if not required:
            continue

        raw_node_types = required.get("node_types") or []
        curr_node_types: set[str] = {
            _normalize_node_type(nt)
            for nt in raw_node_types
            if isinstance(nt, str) and nt.strip()
        }

        raw_connections = required.get("connections") or []
        conn_to_types: set[str] = set()
        for conn in raw_connections:
            if not isinstance(conn, dict):
                continue
            from_type = str(conn.get("from_type") or "").strip()
            to_type = str(conn.get("to_type") or "").strip()
            if to_type:
                conn_to_types.add(_normalize_node_type(to_type))
            if not from_type:
                continue

            from_norm = _normalize_node_type(from_type)
            prev_def_chunk = defined_node_first_chunk.get(from_norm)
            if prev_def_chunk is not None:
                if prev_def_chunk < c_idx:
                    cross_chunk_dependencies.append(
                        {
                            "chunk_index": c_idx,
                            "step_index": step.index,
                            "from_type": from_type,
                            "to_type": to_type,
                            "defined_in_chunk": prev_def_chunk,
                            "status": "resolved_cross_chunk",
                        }
                    )
            elif from_norm not in curr_node_types:
                cross_chunk_dependencies.append(
                    {
                        "chunk_index": c_idx,
                        "step_index": step.index,
                        "from_type": from_type,
                        "to_type": to_type,
                        "defined_in_chunk": None,
                        "status": "unresolved_upstream",
                    }
                )
                unresolved_dependency_count += 1

        # Register node types introduced in this step for downstream steps
        display_node = required.get("display_node_type")
        introduced = set(curr_node_types) | conn_to_types
        if isinstance(display_node, str) and display_node.strip():
            introduced.add(_normalize_node_type(display_node))
        for nt_norm in introduced:
            defined_node_first_chunk.setdefault(nt_norm, c_idx)

    merge_audit: dict[str, Any] = {
        "total_chunks": total_chunks,
        "duplicates_removed": duplicates_removed,
        "out_of_bounds_dropped": out_of_bounds_dropped,
        "time_gaps": time_gaps,
        "cross_chunk_dependencies": cross_chunk_dependencies,
        "unresolved_dependency_count": unresolved_dependency_count,
        "empty_chunks": empty_chunks,
        "chunk_step_counts": chunk_step_counts,
    }
    return merged_steps, merge_audit
