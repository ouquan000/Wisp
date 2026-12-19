"""Bilibili / local video ingestion: download, subtitle extraction, and smart keyframe sampling."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from config import (
    FRAME_JPEG_QUALITY,
    MAX_KEYFRAMES_FOR_LLM,
    MAX_VIDEO_HEIGHT,
    PREFERRED_BROWSER,
    ROOT_DIR,
    WORK_DIR,
)
from core.guide_store import guide_dir, sanitize_guide_id
from core.models import format_timestamp

ProgressCallback = Callable[[str, int, str], None]

BVID_RE = re.compile(r"(BV[0-9A-Za-z]{10})")
URL_RE = re.compile(r"https?://[^\s<>\"']+")
PTS_TIME_RE = re.compile(r"pts_time:([0-9]+(?:\.[0-9]+)?)")
SRT_TS_RE = re.compile(r"(\d{1,2}):(\d{2}):(\d{2})[,.](\d{3})")
VTT_TS_RE = re.compile(r"(?:(\d{1,2}):)?(\d{2}):(\d{2})\.(\d{3})")


@dataclass
class ExtractedFrame:
    timestamp_sec: float
    timestamp_label: str
    rel_path: str
    abs_path: Path


@dataclass
class IngestResult:
    guide_id: str
    source_url: str
    title: str
    uploader: str
    duration_sec: float
    subtitle_source: str
    subtitles_text: str
    frames: list[ExtractedFrame] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    guide_folder: Path = field(default_factory=Path)


def _yt_dlp_exe() -> str:
    venv_exe = Path(sys.executable).parent / "yt-dlp.exe"
    if venv_exe.exists():
        return str(venv_exe)
    found = shutil.which("yt-dlp")
    if found:
        return found
    raise FileNotFoundError("未找到 yt-dlp，请确认虚拟环境完整。")


def _ffmpeg_exe() -> str:
    found = shutil.which("ffmpeg")
    if found:
        return found
    raise FileNotFoundError("未找到 ffmpeg，请确认已加入系统 PATH。")


def _ffprobe_exe() -> str:
    found = shutil.which("ffprobe")
    if found:
        return found
    ffmpeg_path = Path(_ffmpeg_exe())
    sibling = ffmpeg_path.with_name("ffprobe.exe")
    if sibling.exists():
        return str(sibling)
    return "ffprobe"


def normalize_source_input(raw_input: str) -> tuple[str, bool]:
    """Normalize user input (B站分享文案 / BV号 / URL / 本地视频路径).

    Returns (normalized_target, is_local_file).
    """
    text = raw_input.strip().strip('"').strip("'")
    if not text:
        raise ValueError("请输入 B 站视频链接、BV 号或本地视频路径。")

    local_path = Path(text)
    if local_path.exists() and local_path.is_file():
        return str(local_path.resolve()), True

    url_match = URL_RE.search(text)
    if url_match:
        return url_match.group(0), False

    bv_match = BVID_RE.search(text)
    if bv_match:
        return f"https://www.bilibili.com/video/{bv_match.group(1)}", False

    raise ValueError("无法识别链接，请粘贴包含 BV 号、b23.tv 或完整网址的内容。")


def _run_subprocess(cmd: list[str], cwd: Path | None = None, timeout: int = 300) -> subprocess.CompletedProcess[str]:
    creationflags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    return subprocess.run(
        cmd,
        cwd=str(cwd) if cwd else None,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        creationflags=creationflags,
    )


def _probe_duration(video_path: Path) -> float:
    cmd = [
        _ffprobe_exe(),
        "-v",
        "error",
        "-show_entries",
        "format=duration",
        "-of",
        "default=noprint_wrappers=1:nokey=1",
        str(video_path),
    ]
    res = _run_subprocess(cmd, timeout=30)
    if res.returncode == 0:
        try:
            return max(0.0, float(res.stdout.strip()))
        except ValueError:
            pass
    return 0.0


def _ts_to_seconds(h: str | None, m: str, s: str, ms: str) -> float:
    return int(h or 0) * 3600 + int(m) * 60 + int(s) + int(ms) / 1000.0


def _parse_subtitle_file(path: Path) -> str:
    """Parse .srt / .vtt / .json / .json3 subtitle files into clean [MM:SS] lines."""
    raw = path.read_text(encoding="utf-8", errors="replace").strip()
    if not raw:
        return ""

    suffix = path.suffix.lower()
    entries: list[tuple[float, str]] = []

    if suffix in (".json", ".json3"):
        try:
            data = json.loads(raw)
            if isinstance(data, dict) and isinstance(data.get("body"), list):
                for item in data["body"]:
                    sec = float(item.get("from", 0.0) or 0.0)
                    content = str(item.get("content", "")).strip()
                    if content:
                        entries.append((sec, content))
            elif isinstance(data, dict) and isinstance(data.get("events"), list):
                for ev in data["events"]:
                    sec = float(ev.get("tStartMs", 0.0) or 0.0) / 1000.0
                    segs = ev.get("segs") or []
                    content = "".join(str(s.get("utf8", "")) for s in segs).strip()
                    if content:
                        entries.append((sec, content))
        except Exception:
            return ""
    else:
        # SRT / VTT
        blocks = re.split(r"\r?\n\r?\n+", raw)
        for block in blocks:
            lines = [ln.strip() for ln in block.splitlines() if ln.strip()]
            if not lines:
                continue
            ts_sec: float | None = None
            text_lines: list[str] = []
            for ln in lines:
                if "-->" in ln:
                    m_srt = SRT_TS_RE.search(ln)
                    m_vtt = VTT_TS_RE.search(ln)
                    if m_srt:
                        ts_sec = _ts_to_seconds(*m_srt.groups())
                    elif m_vtt:
                        ts_sec = _ts_to_seconds(*m_vtt.groups())
                    continue
                if ln.startswith("WEBVTT") or ln.startswith("Kind:") or ln.startswith("Language:"):
                    continue
                if ts_sec is None and ln.isdigit():
                    continue
                cleaned = re.sub(r"<[^>]+>", "", ln).strip()
                if cleaned:
                    text_lines.append(cleaned)
            if ts_sec is not None and text_lines:
                entries.append((ts_sec, " ".join(text_lines)))

    # Deduplicate consecutive identical subtitle lines
    deduped: list[str] = []
    last_text = ""
    for sec, text in entries:
        compact = re.sub(r"\s+", " ", text).strip()
        if not compact or compact == last_text:
            continue
        last_text = compact
        deduped.append(f"[{format_timestamp(sec)}] {compact}")

    return "\n".join(deduped)


def _pick_best_subtitle(download_dir: Path) -> tuple[str, str]:
    """Find best subtitle file (prefer Chinese CC/AI subtitles, ignore danmaku xml)."""
    candidates = [
        p
        for p in download_dir.iterdir()
        if p.is_file()
        and p.suffix.lower() in (".srt", ".vtt", ".json", ".json3")
        and not p.name.endswith(".info.json")
        and "danmaku" not in p.name.lower()
    ]
    if not candidates:
        return "none", ""

    def score(p: Path) -> tuple[int, int]:
        name = p.name.lower()
        lang_score = 0
        if "zh" in name or "cn" in name:
            lang_score += 30
        if "ai-zh" in name:
            lang_score += 20
        if "en" in name:
            lang_score += 10
        fmt_score = {".srt": 4, ".vtt": 3, ".json": 2, ".json3": 2}.get(p.suffix.lower(), 1)
        return (lang_score, fmt_score)

    candidates.sort(key=score, reverse=True)
    for cand in candidates:
        parsed = _parse_subtitle_file(cand)
        if parsed:
            source_label = "B站AI字幕" if "ai" in cand.name.lower() else f"视频字幕 ({cand.name})"
            return source_label, parsed
    return "none", ""


def _extract_keyframes(
    video_path: Path,
    duration_sec: float,
    frames_dir: Path,
    max_frames: int = MAX_KEYFRAMES_FOR_LLM,
) -> list[ExtractedFrame]:
    """Extract scene-change + steady-interval keyframes in a single fast ffmpeg pass."""
    frames_dir.mkdir(parents=True, exist_ok=True)
    # Remove stale frames if re-importing the same video
    for old in frames_dir.glob("frame_*.jpg"):
        old.unlink(missing_ok=True)

    # Tune intervals for 1~5 min creative tutorials
    dur = max(10.0, duration_sec)
    target_uniform = min(max_frames - 4, max(10, int(dur // 8)))
    max_gap = max(4.0, min(14.0, dur / max(1, target_uniform)))
    min_gap = max(2.0, max_gap * 0.35)

    temp_pattern = frames_dir / "raw_%04d.jpg"
    vf = (
        f"select='eq(n,0)+gte(t-prev_selected_t,{max_gap:.2f})"
        f"+gt(scene,0.22)*gte(t-prev_selected_t,{min_gap:.2f})',"
        f"scale='min(1280,iw)':-2,showinfo"
    )
    qscale = max(2, min(10, int(round((100 - FRAME_JPEG_QUALITY) / 4))))
    cmd = [
        _ffmpeg_exe(),
        "-hide_banner",
        "-y",
        "-i",
        str(video_path),
        "-vf",
        vf,
        "-vsync",
        "vfr",
        "-q:v",
        str(qscale),
        str(temp_pattern),
    ]
    res = _run_subprocess(cmd, timeout=240)
    raw_files = sorted(frames_dir.glob("raw_*.jpg"))
    pts_list = [float(m.group(1)) for m in PTS_TIME_RE.finditer(res.stderr or "")]

    if not raw_files:
        # Fallback: simple uniform fps sampling
        step = max(3.0, dur / min(18, max_frames))
        cmd_fb = [
            _ffmpeg_exe(),
            "-hide_banner",
            "-y",
            "-i",
            str(video_path),
            "-vf",
            f"fps=1/{step:.2f},scale='min(1280,iw)':-2,showinfo",
            "-q:v",
            str(qscale),
            str(temp_pattern),
        ]
        res_fb = _run_subprocess(cmd_fb, timeout=240)
        raw_files = sorted(frames_dir.glob("raw_*.jpg"))
        pts_list = [float(m.group(1)) for m in PTS_TIME_RE.finditer(res_fb.stderr or "")]

    if not raw_files:
        raise RuntimeError(f"FFmpeg 抽帧失败：{res.stderr[-300:]}")

    # Pair files with timestamps
    paired: list[tuple[float, Path]] = []
    for idx, fp in enumerate(raw_files):
        if idx < len(pts_list):
            ts = pts_list[idx]
        else:
            ts = (idx / max(1, len(raw_files) - 1)) * duration_sec if len(raw_files) > 1 else 0.0
        paired.append((ts, fp))

    # Downsample evenly if too many frames for LLM
    if len(paired) > max_frames:
        keep_indices = {
            round(i * (len(paired) - 1) / (max_frames - 1)) for i in range(max_frames)
        }
        selected: list[tuple[float, Path]] = []
        for idx, item in enumerate(paired):
            if idx in keep_indices:
                selected.append(item)
            else:
                item[1].unlink(missing_ok=True)
        paired = selected

    extracted: list[ExtractedFrame] = []
    for idx, (ts, raw_fp) in enumerate(paired, start=1):
        label = format_timestamp(ts)
        safe_ts = label.replace(":", "m") + "s"
        final_name = f"frame_{idx:03d}_{safe_ts}.jpg"
        final_path = frames_dir / final_name
        raw_fp.replace(final_path)
        extracted.append(
            ExtractedFrame(
                timestamp_sec=round(ts, 2),
                timestamp_label=label,
                rel_path=f"frames/{final_name}",
                abs_path=final_path,
            )
        )
    return extracted


def _download_with_ytdlp(
    url: str,
    download_dir: Path,
    browser: str,
    use_cookies: bool,
) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    """Run yt-dlp to download <=720p video + subtitles + info.json with cookie fallback."""
    warnings: list[str] = []
    base_cmd = [
        _yt_dlp_exe(),
        "--no-playlist",
        "--write-info-json",
        "--write-subs",
        "--write-auto-subs",
        "--sub-langs",
        "zh.*,ai-zh,en.*,all,-danmaku",
        "-f",
        f"bv*[height<={MAX_VIDEO_HEIGHT}]+ba/b[height<={MAX_VIDEO_HEIGHT}]/b",
        "--merge-output-format",
        "mp4",
        "-o",
        str(download_dir / "video.%(ext)s"),
    ]

    cookie_file = ROOT_DIR / "cookies.txt"
    if use_cookies and cookie_file.exists():
        res = _run_subprocess(base_cmd + ["--cookies", str(cookie_file), url], timeout=360)
        if res.returncode == 0:
            return res, warnings
        warnings.append("本地 cookies.txt 读取异常，已自动尝试其他方式。")

    if use_cookies and browser:
        res = _run_subprocess(
            base_cmd + ["--cookies-from-browser", browser, url],
            timeout=360,
        )
        if res.returncode == 0:
            return res, warnings
        err_tail = (res.stderr or res.stdout or "").strip()
        if "could not copy" in err_tail.lower() or "dpapi" in err_tail.lower() or "cookie" in err_tail.lower():
            warnings.append(
                f"未能直接借用 {browser.title()} 登录态（浏览器正在占用或加密保护），已自动切换免登录模式继续抓取。"
            )
        else:
            warnings.append(
                f"带 {browser.title()} 登录态抓取失败，已自动切换免登录模式重试。"
            )

    res_plain = _run_subprocess(base_cmd + [url], timeout=360)
    return res_plain, warnings


def ingest_video(
    raw_source: str,
    browser: str = PREFERRED_BROWSER,
    use_cookies: bool = True,
    progress_cb: ProgressCallback | None = None,
) -> IngestResult:
    """Download Bilibili video (or load local file), grab subtitles, and extract keyframes."""

    def report(stage: str, pct: int, msg: str) -> None:
        if progress_cb:
            progress_cb(stage, pct, msg)

    source, is_local = normalize_source_input(raw_source)
    warnings: list[str] = []

    if is_local:
        video_path = Path(source)
        guide_id = sanitize_guide_id(video_path.stem)
        title = video_path.stem
        uploader = "本地视频"
        duration_sec = _probe_duration(video_path)
        subtitle_source = "none"
        subtitles_text = ""
        report("download", 30, f"已载入本地视频：{video_path.name}")
    else:
        bv_match = BVID_RE.search(source)
        temp_key = bv_match.group(1) if bv_match else "dl_tmp"
        dl_dir = WORK_DIR / "downloads" / sanitize_guide_id(temp_key)
        if dl_dir.exists():
            shutil.rmtree(dl_dir, ignore_errors=True)
        dl_dir.mkdir(parents=True, exist_ok=True)

        report("download", 12, "正在通过 yt-dlp 拉取视频与字幕...")
        res, dl_warnings = _download_with_ytdlp(source, dl_dir, browser=browser, use_cookies=use_cookies)
        warnings.extend(dl_warnings)

        if res.returncode != 0:
            err_msg = (res.stderr or res.stdout or "未知下载错误").strip()
            raise RuntimeError(f"视频下载失败：\n{err_msg[-500:]}")

        info_files = list(dl_dir.glob("*.info.json"))
        info: dict = {}
        if info_files:
            try:
                info = json.loads(info_files[0].read_text(encoding="utf-8"))
            except Exception:
                info = {}

        raw_id = str(info.get("id") or (bv_match.group(1) if bv_match else "bili_video"))
        # Strip _p1 suffix if clean BV id exists
        bv_in_info = BVID_RE.search(raw_id) or BVID_RE.search(str(info.get("webpage_url", "")))
        guide_id = sanitize_guide_id(bv_in_info.group(1) if bv_in_info else raw_id)
        title = str(info.get("title") or guide_id).strip()
        uploader = str(info.get("uploader") or info.get("channel") or "").strip()
        source = str(info.get("webpage_url") or source).strip()

        video_candidates = [
            p
            for p in dl_dir.iterdir()
            if p.is_file() and p.suffix.lower() in (".mp4", ".mkv", ".webm", ".flv")
        ]
        if not video_candidates:
            raise RuntimeError("视频下载完成，但未找到视频文件。")
        video_path = max(video_candidates, key=lambda p: p.stat().st_size)

        duration_sec = float(info.get("duration") or 0.0) or _probe_duration(video_path)
        subtitle_source, subtitles_text = _pick_best_subtitle(dl_dir)
        if not subtitles_text:
            warnings.append("未抓到官方或 AI 字幕，大肥鱼将纯靠视频关键帧画面拆解步骤，建议重点核对标黄步骤。")
        report("download", 38, f"视频已就绪（{format_timestamp(duration_sec)}），字幕：{subtitle_source}")

    gdir = guide_dir(guide_id)
    gdir.mkdir(parents=True, exist_ok=True)
    frames_dir = gdir / "frames"

    # Persist raw subtitles for transparency & debugging
    sub_file = gdir / "subtitles.txt"
    sub_file.write_text(
        subtitles_text or "(本视频未提取到字幕，仅使用关键帧画面拆解)",
        encoding="utf-8",
    )

    report("keyframes", 52, "正在用 FFmpeg 智能抽取操作关键帧...")
    frames = _extract_keyframes(video_path, duration_sec, frames_dir)
    report("keyframes", 66, f"已抽取 {len(frames)} 张高清关键帧，准备交给大肥鱼备课...")

    return IngestResult(
        guide_id=guide_id,
        source_url=source if not is_local else str(video_path),
        title=title,
        uploader=uploader,
        duration_sec=duration_sec,
        subtitle_source=subtitle_source,
        subtitles_text=subtitles_text,
        frames=frames,
        warnings=warnings,
        guide_folder=gdir,
    )
