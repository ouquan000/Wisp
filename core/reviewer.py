"""Cross-model QA reviewer & targeted frame-patching engine (v0.2).

Uses a second, different-family vision model (kimi-k3.1-pro, fallback glm-5.3-flash)
to automatically audit a planned Guide against full subtitles + freshly resampled
high-res frames around flagged steps & time gaps:
  1. Fills in previously occluded/blurry parameter values and clears false needs_review flags.
  2. Recovers genuinely missed steps found in subtitles / gap frames.
  3. Removes duplicate boundary steps left over from chunked planning.
  4. Writes a transparent `guide.audit` health score & summary so users don't have to guess.
"""

from __future__ import annotations

import json
import math
import random
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable

import httpx

import config
from config import REVIEWER_FALLBACK_MODEL
from core.frame_ocr import extract_panel_text
from core.guide_store import guide_dir, load_guide, save_guide
from core.ingest import ExtractedFrame, _ffmpeg_exe, _find_cached_video
from core.json_parse import JsonParseError, extract_json_object
from core.model_settings import build_auth_headers, get_runtime_settings, redact_secret
from core.models import Guide, GuideStep, StepParam, format_timestamp
from core.planner import (
    _build_contact_sheets,
    _build_panel_detail_sheets,
    _sanitize_steps,
)
from core.profiles import load_profile

ProgressCallback = Callable[[str, int, str], None]

_BLURRY_HINT_RE = re.compile(r"未看清|看不清|模糊|待核对|遮挡|未知")


def _locate_video_for_guide(guide: Guide, explicit_video_path: Path | None = None) -> Path | None:
    if explicit_video_path and explicit_video_path.exists():
        return explicit_video_path
    # Check local source path
    if guide.source_url and not guide.source_url.startswith(("http://", "https://")):
        p = Path(guide.source_url)
        if p.exists() and p.is_file():
            return p
    # Check cached download dir
    dl_dir = Path(config.WORK_DIR) / "downloads" / guide.id
    return _find_cached_video(dl_dir)


def _grab_targeted_frames(
    video_path: Path,
    timestamps: list[float],
    frames_dir: Path,
    duration_sec: float,
) -> list[ExtractedFrame]:
    """Fast-seek with FFmpeg to capture crisp extra frames at exact timestamps."""
    if not timestamps:
        return []
    frames_dir.mkdir(parents=True, exist_ok=True)
    ffmpeg = _ffmpeg_exe()
    qscale = max(2, min(8, int(round((100 - int(config.FRAME_JPEG_QUALITY)) / 4))))
    creationflags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0

    # Deduplicate timestamps within 1.5s of each other
    clean_ts: list[float] = []
    max_t = max(1.0, float(duration_sec or 0.0) - 0.8) if duration_sec else 99999.0
    for t in sorted(timestamps):
        t_clamped = max(0.5, min(max_t, float(t)))
        if not clean_ts or abs(t_clamped - clean_ts[-1]) >= 1.5:
            clean_ts.append(t_clamped)

    # Cap total resampled frames to keep QA fast (~12 frames max -> 3 sheets)
    clean_ts = clean_ts[:12]

    captured: list[ExtractedFrame] = []
    for idx, ts in enumerate(clean_ts, start=1):
        label = format_timestamp(ts)
        safe_ts = label.replace(":", "m") + "s"
        fname = f"fix_{idx:02d}_{safe_ts}.jpg"
        out_path = frames_dir / fname
        cmd = [
            ffmpeg,
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-ss",
            f"{ts:.2f}",
            "-i",
            str(video_path),
            "-frames:v",
            "1",
            "-vf",
            "scale='min(1280,iw)':-2",
            "-q:v",
            str(qscale),
            str(out_path),
        ]
        try:
            res = subprocess.run(cmd, capture_output=True, timeout=25, creationflags=creationflags)
            if res.returncode == 0 and out_path.exists() and out_path.stat().st_size > 4000:
                captured.append(
                    ExtractedFrame(
                        timestamp_sec=round(ts, 2),
                        timestamp_label=label,
                        rel_path=f"frames/{fname}",
                        abs_path=out_path,
                    )
                )
        except Exception:
            continue
    return captured


def _find_audit_targets(guide: Guide) -> tuple[list[GuideStep], list[tuple[float, float]]]:
    """Identify steps needing review/value fill and large time gaps (>42s)."""
    flagged: list[GuideStep] = []
    for s in guide.steps:
        has_blurry_param = any(_BLURRY_HINT_RE.search(p.value or "") for p in s.params)
        if s.needs_review or has_blurry_param:
            flagged.append(s)

    gaps: list[tuple[float, float]] = []
    ordered = sorted(guide.steps, key=lambda x: x.timestamp_sec)
    for i in range(1, len(ordered)):
        t1 = ordered[i - 1].timestamp_sec
        t2 = ordered[i].timestamp_sec
        if t2 - t1 >= 42.0:
            gaps.append((t1, t2))
    if ordered and guide.duration_sec > 0 and (guide.duration_sec - ordered[-1].timestamp_sec) >= 42.0:
        gaps.append((ordered[-1].timestamp_sec, guide.duration_sec - 6.0))

    return flagged, gaps


def _build_draft_digest(guide: Guide) -> str:
    lines: list[str] = []
    for s in guide.steps:
        p_str = ", ".join(f"{p.name}={p.value}" for p in s.params[:8]) if s.params else "无参数"
        flag = f" [待核对: {s.review_note}]" if s.needs_review else ""
        lines.append(
            f"#{s.index:02d} [{s.timestamp_label}] ({s.action_type}:{s.target}) "
            f"{s.title} | 面板:{s.panel} | 参数:{p_str} | 图:{s.frame_file}{flag}\n"
            f"    说明: {s.instruction}"
        )
    return "\n".join(lines)


def _validate_reviewer_payload(parsed: dict[str, Any]) -> tuple[dict[str, Any], int, str]:
    """Validate reviewer JSON strictly; never default missing/invalid score to 90."""
    if not isinstance(parsed, dict):
        raise JsonParseError("质检返回顶层不是 JSON 对象")

    if "score" not in parsed or parsed["score"] is None or isinstance(parsed["score"], bool):
        raise JsonParseError("质检返回缺少必需数值字段 score")
    try:
        raw_score = float(parsed["score"])
    except Exception as exc:
        raise JsonParseError(f"质检返回 score 不是有效数字（{parsed.get('score')!r}）") from exc
    if not math.isfinite(raw_score) or raw_score < 0.0 or raw_score > 100.0:
        raise JsonParseError(f"质检返回 score 超出 0~100 有效范围（{parsed.get('score')!r}）")
    score = int(round(raw_score))

    raw_note = parsed.get("coverage_note")
    coverage_note = raw_note.strip() if isinstance(raw_note, str) else ""
    if not coverage_note:
        raise JsonParseError("质检返回缺少必需非空文本字段 coverage_note")

    for list_key in ("patches", "remove_indices", "add_steps", "remaining_issues"):
        if list_key in parsed and parsed[list_key] is not None and not isinstance(parsed[list_key], list):
            raise JsonParseError(f"质检返回字段 {list_key} 必须为数组")

    for i, raw_add in enumerate(parsed.get("add_steps") or [], start=1):
        if not isinstance(raw_add, dict):
            raise JsonParseError(f"质检返回 add_steps 第 {i} 项不是对象")
        raw_title = raw_add.get("title")
        raw_instr = raw_add.get("instruction")
        if not isinstance(raw_title, str) or not raw_title.strip() or not isinstance(raw_instr, str) or not raw_instr.strip():
            raise JsonParseError(f"质检返回 add_steps 第 {i} 项缺少必需非空 title 或 instruction")
        if "timestamp_sec" in raw_add and raw_add["timestamp_sec"] not in (None, ""):
            if isinstance(raw_add["timestamp_sec"], bool):
                raise JsonParseError(f"质检返回 add_steps 第 {i} 项 timestamp_sec 非数字")
            try:
                ts_val = float(raw_add["timestamp_sec"])
            except Exception as exc:
                raise JsonParseError(f"质检返回 add_steps 第 {i} 项 timestamp_sec 非数字") from exc
            if not math.isfinite(ts_val):
                raise JsonParseError(f"质检返回 add_steps 第 {i} 项 timestamp_sec 非有限数字")
        if "index" in raw_add and raw_add["index"] not in (None, ""):
            if isinstance(raw_add["index"], bool):
                raise JsonParseError(f"质检返回 add_steps 第 {i} 项 index 非整数")
            try:
                int(raw_add["index"])
            except Exception as exc:
                raise JsonParseError(f"质检返回 add_steps 第 {i} 项 index 非整数") from exc
        if "params" in raw_add and raw_add["params"] is not None and not isinstance(raw_add["params"], list):
            raise JsonParseError(f"质检返回 add_steps 第 {i} 项 params 必须为数组")

    return parsed, score, coverage_note


def _call_reviewer_model(
    model: str,
    system_prompt: str,
    user_content: list[dict[str, Any]],
    *,
    base_url: str | None = None,
    api_key: str | None = None,
    timeout_sec: float | None = None,
) -> tuple[dict[str, Any], int, str]:
    runtime = get_runtime_settings() if (base_url is None or api_key is None) else None
    eff_base_url = (base_url if base_url is not None else runtime.base_url).rstrip("/")
    eff_api_key = api_key if api_key is not None else runtime.api_key
    read_timeout = float(timeout_sec if timeout_sec is not None else max(180.0, float(config.PLANNER_HTTP_TIMEOUT)))

    base_messages: list[dict[str, Any]] = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_content},
    ]
    timeout = httpx.Timeout(read_timeout, connect=min(15.0, read_timeout))
    last_parse_err = ""

    # Controlled retry: at most 1 extra attempt ONLY when HTTP 200 fails JSON/schema validation
    for attempt in range(2):
        if attempt == 0:
            messages = base_messages
        else:
            messages = [
                *base_messages,
                {
                    "role": "user",
                    "content": (
                        f"你刚才的返回未能通过质检 JSON 校验（原因：{last_parse_err}）。"
                        "请严格只输出一个纯 JSON 对象，必须包含 0~100 的数值 `score` 与非空 `coverage_note`，不要附加解释文字。"
                    ),
                },
            ]

        payload = {
            "model": model,
            "messages": messages,
            "temperature": 0.1,
        }
        try:
            with httpx.Client(trust_env=False, timeout=timeout) as client:
                resp = client.post(
                    f"{eff_base_url}/chat/completions",
                    headers=build_auth_headers(eff_api_key),
                    json=payload,
                )
        except Exception as exc:
            raise RuntimeError(f"质检模型请求失败：{redact_secret(str(exc), eff_api_key)}") from exc

        if resp.status_code in (401, 403):
            raise RuntimeError(
                f"质检模型鉴权失败（HTTP {resp.status_code}），请前往「模型连接设置」检查授权 API Key。"
            )
        if resp.status_code != 200:
            safe_body = redact_secret(resp.text[:240], eff_api_key)
            raise RuntimeError(f"质检模型 HTTP {resp.status_code}：{safe_body}")

        try:
            content = resp.json()["choices"][0]["message"]["content"]
        except Exception as exc:
            last_parse_err = f"响应信封解析失败：{redact_secret(str(exc), eff_api_key)}"
            if attempt == 0:
                continue
            raise RuntimeError(f"质检模型返回格式无效（重试后仍失败）：{last_parse_err}") from exc

        try:
            parsed = extract_json_object(content if isinstance(content, str) else "")
            return _validate_reviewer_payload(parsed)
        except JsonParseError as parse_exc:
            last_parse_err = str(parse_exc)
            if attempt == 0:
                continue
            raise RuntimeError(f"质检模型返回格式无效（重试后仍失败）：{last_parse_err}") from parse_exc

    raise RuntimeError(f"质检模型返回格式无效：{last_parse_err}")


def _load_all_guide_frames(gdir: Path) -> list[ExtractedFrame]:
    fdir = gdir / "frames"
    if not fdir.exists():
        return []
    out: list[ExtractedFrame] = []
    for p in sorted(fdir.glob("*.jpg")):
        m = re.search(r"_(\d+)m(\d+)s\.jpg$", p.name)
        ts = float(int(m.group(1)) * 60 + int(m.group(2))) if m else 0.0
        out.append(
            ExtractedFrame(
                timestamp_sec=ts,
                timestamp_label=format_timestamp(ts),
                rel_path=f"frames/{p.name}",
                abs_path=p,
            )
        )
    return out


def review_and_enrich_guide(
    guide: Guide,
    video_path: Path | None = None,
    subtitles_text: str = "",
    progress_cb: ProgressCallback | None = None,
    *,
    reviewer_model_override: str | None = None,
    sample_extra_count: int = 0,
    sample_seed: int = 42,
    timeout_sec: float | None = None,
) -> Guide:
    """Run cross-model QA + targeted/random-sampled frame resampling without auto-upgrading to Pro."""

    def report(stage: str, pct: int, msg: str) -> None:
        if progress_cb:
            progress_cb(stage, pct, msg)

    gdir = guide_dir(guide.id)
    profile = load_profile(guide.profile_id)
    if not subtitles_text:
        sub_path = gdir / "subtitles.txt"
        if sub_path.exists():
            raw_sub = sub_path.read_text(encoding="utf-8", errors="replace").strip()
            if not raw_sub.startswith("(本视频未提取到字幕"):
                subtitles_text = raw_sub

    flagged, gaps = _find_audit_targets(guide)
    flagged_indices = {s.index for s in flagged}
    sampled_steps: list[GuideStep] = []
    if sample_extra_count > 0:
        unflagged = [s for s in guide.steps if s.index not in flagged_indices]
        if unflagged:
            rng = random.Random(f"{guide.id}:{sample_seed}")
            k = min(int(sample_extra_count), len(unflagged))
            sampled_steps = sorted(rng.sample(unflagged, k), key=lambda x: x.index)

    resolved_video = _locate_video_for_guide(guide, video_path)

    # 1. Targeted frame resampling around flagged steps, large time gaps, and optional random spot-check samples
    extra_frames: list[ExtractedFrame] = []
    if resolved_video is not None and (flagged or gaps or sampled_steps):
        report(
            "reviewing",
            89,
            f"质检官发现 {len(flagged)} 处待核对、{len(gaps)} 处时间空档及 {len(sampled_steps)} 处抽样复核点，正在补拍高清帧...",
        )
        wanted_ts: list[float] = []
        # Reserve explicit budget for random spot-check samples so flagged/gaps never crowd them out of the 12-frame cap
        flagged_quota = 3 if sampled_steps else 4
        gaps_quota = 2 if sampled_steps else 3
        for s in flagged[:flagged_quota]:
            wanted_ts.append(max(1.0, s.timestamp_sec - 2.2))
            wanted_ts.append(s.timestamp_sec + 2.2)
        for t1, t2 in gaps[:gaps_quota]:
            wanted_ts.append((t1 + t2) / 2.0)
        for s in sampled_steps[:4]:
            wanted_ts.append(max(0.5, s.timestamp_sec))
        extra_frames = _grab_targeted_frames(
            resolved_video,
            wanted_ts,
            gdir / "frames",
            guide.duration_sec,
        )

    # Run fast local panel OCR on newly captured fix frames
    extra_ocr_lines: list[str] = []
    for f in extra_frames:
        try:
            txt = extract_panel_text(f.abs_path, profile=profile)
            if txt:
                extra_ocr_lines.append(f"[{f.rel_path} @ {f.timestamp_label}]\n{txt}")
        except Exception:
            continue

    sys_prompt = """你是 Wisp 的“独立二号质检官”。上一位 AI 已经写好了教程初稿，你的任务是**严格交叉核对**：对照完整字幕、初稿步骤、以及针对标黄/空档时间精准补拍的高清原图与参数特写图，查漏补缺、清除重复，并给出诚实的健康评分。

你必须遵守以下铁律：
1. **绝不瞎编**：只有你在补拍的高清原图、特写图、本地 OCR 或字幕中**明确看到/读到**的数值才允许回填；如果补拍帧依然没拍到，就保留原样并在 `remaining_issues` 里坦白写明。
2. **只做精准修补，不要推倒重写**：
   - `patches`：针对现有某一步（按 `index` 指定），补全缺失或标为“未看清”的参数项；如果关键疑问已解决，把 `needs_review` 改为 `false`；如果补拍帧比原图更清晰，可以把 `frame_file` 换成补拍帧路径（必须原样取自下方提供的 `frames/fix_...jpg`）。
   - `remove_indices`：只填入**明显重复**的多余步骤编号（例如分段交界处同一秒写了两条几乎一样的操作）。没有重复就填 `[]`。
   - `add_steps`：只有当完整字幕中老师明明教了**重要实操步骤或关键知识点**、而初稿完全漏掉时才补充；不要为了凑数强行加步。没有遗漏就填 `[]`。
3. **`ocr_text` 合规与正文纯净**：
   - 新增或修改步骤若 `action_type` 为 `"ocr_text"`，`target` 必须是真实存在的单个界面短词，严禁斜杠拼接。
   - **严禁把审稿口吻、补拍时间点或校验日志写入步骤正文 `instruction` 或参数 `note`**（例如禁止出现“数值校正：09:53 视口显示…”“补拍特写确认”“15:10 画面中可直接看到”等后台日志）；内部质检说明只写进顶层 `coverage_note` 或 `remaining_issues`。
   - 严禁输出 `instruction_append`。
4. **只输出纯 JSON 对象**，结构如下：
{
  "score": 92,
  "coverage_note": "用 1~2 句大白话汇报：全片覆盖是否完整、本次补齐了哪些参数/步骤、去掉了几条重复",
  "remove_indices": [],
  "patches": [
    {
      "index": 11,
      "params": [{"name": "分散", "value": "2.5", "note": "可按视觉密度微调"}],
      "needs_review": false,
      "review_note": "",
      "frame_file": "frames/fix_01_02m35s.jpg"
    }
  ],
  "add_steps": [
    {
      "title": "简短标题",
      "timestamp_sec": 250.0,
      "action_type": "hint",
      "target": "核心词",
      "panel": "所在面板",
      "params": [],
      "instruction": "清晰操作指导",
      "reason": "作用",
      "frame_file": "frames/fix_03_04m10s.jpg",
      "needs_review": false,
      "review_note": ""
    }
  ],
  "remaining_issues": ["如仍有视频本身未拍清的参数，简短列出；没有则为空数组"]
}"""

    sub_preview = subtitles_text.strip()
    if len(sub_preview) > 18000:
        sub_preview = sub_preview[:18000] + "\n...(字幕已截断)"

    gap_desc = (
        "，".join(f"{format_timestamp(a)}~{format_timestamp(b)}" for a, b in gaps)
        if gaps
        else "无明显长断层"
    )
    flagged_desc = (
        ", ".join(f"#{s.index}({s.timestamp_label})" for s in flagged)
        if flagged
        else "无待核对步骤"
    )
    sampled_desc = (
        ", ".join(f"#{s.index}({s.timestamp_label})" for s in sampled_steps)
        if sampled_steps
        else "无额外随机抽检"
    )

    intro = (
        f"教程标题：{guide.title}（软件卡带：{guide.software_name}，总时长 {format_timestamp(guide.duration_sec)}）\n"
        f"初稿步骤数：{len(guide.steps)} | 初稿标黄步骤：{flagged_desc} | 随机抽检步骤：{sampled_desc} | 较大时间间隔：{gap_desc}\n\n"
        f"【完整字幕（用来核对是否漏步）】\n{sub_preview or '（无字幕）'}\n\n"
        f"【当前初稿步骤清单】\n{_build_draft_digest(guide)}\n\n"
        f"【补拍帧本地面板 OCR 文字】\n{chr(10).join(extra_ocr_lines) if extra_ocr_lines else '（无新增补拍帧或未检出面板文字）'}\n\n"
        "请结合下方精准补拍的高清帧与参数特写图，执行交叉质检并输出严格 JSON："
    )

    user_content: list[dict[str, Any]] = [{"type": "text", "text": intro}]
    if extra_frames:
        contact_sheets = _build_contact_sheets(extra_frames)
        panel_sheets = _build_panel_detail_sheets(extra_frames, profile)
        slot_names = ("左上", "右上", "左下", "右下")
        for idx, (b64, ch) in enumerate(contact_sheets, start=1):
            if len(ch) == 1:
                cap = f"补拍完整帧 {idx}: {ch[0].rel_path} ({ch[0].timestamp_label})"
            else:
                desc = "；".join(f"{slot_names[i]}={f.rel_path}({f.timestamp_label})" for i, f in enumerate(ch))
                cap = f"补拍完整画面 2x2 图 {idx}（{desc}）"
            user_content.append({"type": "text", "text": cap})
            user_content.append({"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}})

        for idx, (b64, ch) in enumerate(panel_sheets, start=1):
            desc = " | ".join(f"第{i + 1}栏={f.rel_path}({f.timestamp_label})" for i, f in enumerate(ch))
            user_content.append({"type": "text", "text": f"补拍参数面板 1:1 特写 {idx}（{desc}）"})
            user_content.append({"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}})

    runtime = get_runtime_settings()
    override_model = str(reviewer_model_override or "").strip()
    primary_reviewer = override_model or runtime.reviewer_model
    # Never auto-upgrade to Pro or switch model when explicit override or strict_channel_lock is active
    if override_model or runtime.strict_channel_lock or REVIEWER_FALLBACK_MODEL == primary_reviewer:
        candidate_reviewers: tuple[str, ...] = (primary_reviewer,)
    else:
        candidate_reviewers = (primary_reviewer, REVIEWER_FALLBACK_MODEL)

    parsed: dict[str, Any] | None = None
    validated_score: int | None = None
    validated_coverage_note = ""
    reviewer_used = primary_reviewer
    last_err: Exception | None = None
    t_rev0 = time.perf_counter()

    for idx, model in enumerate(candidate_reviewers):
        try:
            short_m = model.split(":")[-1]
            report("reviewing", 92 + idx * 2, f"二号质检官（{short_m}）正在交叉核对字幕与补拍特写...")
            parsed, validated_score, validated_coverage_note = _call_reviewer_model(
                model,
                sys_prompt,
                user_content,
                base_url=runtime.base_url,
                api_key=runtime.api_key,
                timeout_sec=timeout_sec,
            )
            reviewer_used = model
            break
        except Exception as exc:
            last_err = exc
    rev_elapsed = round(time.perf_counter() - t_rev0, 2)

    if parsed is None or validated_score is None:
        safe_err = redact_secret(str(last_err or "未知原因"), runtime.api_key)
        guide.audit = {
            "status": "failed",
            "score": None,
            "reviewer_model": "",
            "error_reason": safe_err,
            "coverage_note": f"自动质检失败（{safe_err}），未生成默认评分，可稍后在工作台点击「一键复检」。",
            "patched_count": 0,
            "added_count": 0,
            "removed_count": 0,
            "extra_frames_count": len(extra_frames),
            "sampled_step_indices": [s.index for s in sampled_steps],
            "elapsed_sec": rev_elapsed,
            "remaining_issues": [],
        }
        save_guide(guide)
        return guide

    all_frames = _load_all_guide_frames(gdir)
    valid_paths = {f.rel_path for f in all_frames}

    # 2. Apply patches safely (merge params by name so existing good params are never lost)
    step_by_idx = {s.index: s for s in guide.steps}
    patched_count = 0
    for patch in parsed.get("patches") or []:
        if not isinstance(patch, dict):
            continue
        try:
            target_idx = int(patch.get("index", 0))
        except Exception:
            continue
        step = step_by_idx.get(target_idx)
        if step is None:
            continue

        changed = False
        new_params = patch.get("params") or []
        if isinstance(new_params, list) and new_params:
            existing_map = {p.name: p for p in step.params}
            for rp in new_params:
                if not isinstance(rp, dict):
                    continue
                sp = StepParam.from_dict(rp)
                if not sp.name or not sp.value:
                    continue
                if sp.name in existing_map:
                    old_val = existing_map[sp.name].value
                    if _BLURRY_HINT_RE.search(old_val) or not old_val:
                        existing_map[sp.name].value = sp.value
                        if sp.note:
                            existing_map[sp.name].note = sp.note
                        changed = True
                else:
                    step.params.append(sp)
                    existing_map[sp.name] = sp
                    changed = True

        if patch.get("needs_review") is False and step.needs_review:
            step.needs_review = False
            step.review_note = ""
            changed = True
        elif isinstance(patch.get("review_note"), str) and patch["review_note"].strip():
            step.review_note = patch["review_note"].strip()

        new_ff = str(patch.get("frame_file") or "").strip().replace("\\", "/")
        if new_ff and new_ff in valid_paths:
            step.frame_file = new_ff
            changed = True

        # NEVER append internal reviewer audit commentary into user-facing step.instruction
        # (direct root cause of review-log leakage in 013/014-A). Keep internal note in review_note only if flagged.
        if changed:
            patched_count += 1

    # 3. Apply duplicate removals (with safety cap <= 25% of steps and never emptying the guide)
    raw_removals = parsed.get("remove_indices") or []
    remove_set: set[int] = set()
    max_removable = min(max(0, len(guide.steps) - 1), max(1, len(guide.steps) // 4))
    for r in raw_removals:
        if isinstance(r, bool):
            continue
        try:
            ri = int(r)
            if ri in step_by_idx and len(remove_set) < max_removable:
                remove_set.add(ri)
        except Exception:
            continue

    kept_steps = [s for s in guide.steps if s.index not in remove_set]
    removed_count = len(guide.steps) - len(kept_steps)

    # 4. Append genuinely missed steps (strictly require non-empty title & instruction)
    added_count = 0
    for raw_add in (parsed.get("add_steps") or [])[:5]:
        if not isinstance(raw_add, dict):
            continue
        raw_title = str(raw_add.get("title") or "").strip() if isinstance(raw_add.get("title"), str) else ""
        raw_instr = str(raw_add.get("instruction") or "").strip() if isinstance(raw_add.get("instruction"), str) else ""
        if not raw_title or not raw_instr:
            continue
        new_step = GuideStep.from_dict(raw_add, default_index=len(kept_steps) + 1)
        kept_steps.append(new_step)
        added_count += 1

    # 5. Re-sanitize, sort chronologically, and renumber cleanly
    guide.steps = _sanitize_steps(kept_steps, all_frames)

    score = validated_score
    guide.audit = {
        "status": "ok",
        "score": score,
        "reviewer_model": reviewer_used,
        "error_reason": "",
        "coverage_note": validated_coverage_note,
        "patched_count": patched_count,
        "added_count": added_count,
        "removed_count": removed_count,
        "extra_frames_count": len(extra_frames),
        "sampled_step_indices": [s.index for s in sampled_steps],
        "elapsed_sec": rev_elapsed,
        "remaining_issues": [
            str(x).strip()
            for x in (parsed.get("remaining_issues") or [])
            if str(x).strip()
        ][:6],
    }

    report(
        "saving",
        97,
        f"质检完成（健康分 {score}/100，补参数 {patched_count} 处 · 补漏 {added_count} 步 · 去重 {removed_count} 步）",
    )
    save_guide(guide)
    return guide


def resume_review_guide(
    guide_id: str,
    *,
    video_path: Path | None = None,
    subtitles_text: str = "",
    reviewer_model_override: str | None = None,
    sample_extra_count: int = 0,
    sample_seed: int = 42,
    timeout_sec: float | None = None,
    progress_cb: ProgressCallback | None = None,
) -> Guide:
    """Independently run or resume cross-model review on an already persisted guide without re-running planner."""
    guide = load_guide(guide_id)
    return review_and_enrich_guide(
        guide,
        video_path=video_path,
        subtitles_text=subtitles_text,
        progress_cb=progress_cb,
        reviewer_model_override=reviewer_model_override,
        sample_extra_count=sample_extra_count,
        sample_seed=sample_seed,
        timeout_sec=timeout_sec,
    )
