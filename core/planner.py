"""DeepSeek multimodal tutorial planner via local magpie gateway.

Upgrades in v0.1.1:
- Bypass system proxy (`trust_env=False`) for local 127.0.0.1 magpie gateway.
- Non-overlapping top label strips on 2x2 contact sheets.
- Crisp 1:1 parameter panel detail sheets + local RapidOCR transcripts ("reading glasses").
- Automatic time-chunked planning for long tutorials (>16 frames) to avoid timeouts & skipped steps.
- Strict post-validation for Step 2 overlay compatibility (`ocr_text` targets & frame/timestamp sync).
"""

from __future__ import annotations

import base64
from concurrent.futures import ThreadPoolExecutor, as_completed
from difflib import SequenceMatcher
import json
import math
import re
import shutil
import threading
import time
from io import BytesIO
from pathlib import Path
from typing import Any

import httpx
from PIL import Image, ImageDraw, ImageFont

import config
from core.chunk_cache import (
    CHUNK_CACHE_FORMAT_VERSION,
    build_source_fingerprint,
    chunk_cache_dir,
    chunk_cache_file,
    compute_chunk_cache_key,
    load_valid_chunk_cache,
    sanitize_namespace,
    save_chunk_cache,
)
from core.chunking import (
    ChunkPlan,
    merge_and_audit_chunks,
    plan_adaptive_chunks,
)
from core.frame_ocr import get_ocr_regions
from core.guide_store import save_guide
from core.ingest import ExtractedFrame, IngestResult, ProgressCallback
from core.json_parse import JsonParseError, extract_json_object
from core.model_settings import build_auth_headers, get_runtime_settings, redact_secret
from core.models import Guide, GuideStep, format_timestamp
from core.profiles import load_profile

_SUB_LINE_TS_RE = re.compile(r"^\[(?:(\d{1,2}):)?(\d{2}):(\d{2})\]")
_INVALID_OCR_TARGET_RE = re.compile(r"[/\\、，,]|参数$|素材$")
_REVIEW_LOG_LEAK_RE = re.compile(
    r"(?:(?:[（(][^）)]*(?:补拍|特写|数值校正|校正|核对|画面中可直接看到|从补拍帧读取)[^）)]*[）)])"
    r"|(?:数值校正\s*[：:][^。\n]*[。]?)"
    r"|(?:补拍特写(?:确认)?\s*[：:][^。\n]*[。]?)"
    r"|(?:(?:\d{1,2}:\d{2}(?:/\d{1,2}:\d{2})*\s*)?(?:的)?画面中可直接看到[^。\n]*[。]?)"
    r"|(?:从补拍帧(?:读取|确认)[^。\n]*[。]?))",
    re.IGNORECASE,
)
_TERM_NORMALIZATIONS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"显示旗标（Display Flag）|显示旗标|Display Flag（蓝灯）"), "蓝灯（Display Flag）"),
    (re.compile(r"\bPARAMETERS\b"), "参数面板（Parameters）"),
    (re.compile(r"(?<![（(])Network View(?![）)])"), "节点图面板（Network View）"),
)
_NODE_INSTANCE_SUFFIX_RE = re.compile(r"^([a-zA-Z_]+?)(?:_object)?\d+$")
_NODE_INSTANCE_REWRITES: dict[str, str] = {
    "sphere_object": "geo",
    "box_object": "geo",
    "torus_object": "geo",
    "grid_object": "geo",
    "tube_object": "geo",
    "geo": "geo",
    "geometry": "geo",
    "transform": "xform",
    "xform": "xform",
    "sphere": "sphere",
    "color": "color",
    "box": "box",
    "merge": "merge",
    "null": "null",
    "polybevel": "polybevel",
    "scatter": "scatter",
}
_SUMMARY_LEAD_PREFIX_RE = re.compile(
    r"^(?:本段|这一段|该段|第\s*\d+\s*(?:/\s*\d+\s*)?段)"
    r"(?:\s*[（(]\s*(?:第\s*)?\d+\s*/\s*\d+\s*段?\s*[）)])?\s*[：:，,、]?\s*"
)
_SUMMARY_INLINE_CHUNK_RE = re.compile(
    r"(?:本段|第)\s*[（(]\s*(?:第\s*)?\d+\s*/\s*\d+\s*段?\s*[）)]"
    r"|第\s*\d+\s*/\s*\d+\s*段"
)
_SUMMARY_DUP_PUNCT_RE = re.compile(r"[。；;]{2,}")
_SUMMARY_NORM_STRIP_RE = re.compile(r"[\s，,。；;：:、！？!?（）()\[\]「」『』“”\"'·—\-]+")


def _clean_summary_segment(raw: str) -> str:
    """Strip chunking prefixes and redundant punctuation from a single segment summary."""
    text = re.sub(r"\s+", " ", str(raw or "")).strip()
    if not text:
        return ""
    text = _SUMMARY_LEAD_PREFIX_RE.sub("", text).strip()
    text = _SUMMARY_INLINE_CHUNK_RE.sub("", text)
    text = re.sub(r"([。！？!?])\s*(?:本段|这一段|该段)\s*[：:，,、]?\s*", r"\1", text)
    text = re.sub(r"[。]\s*[；;]+|[；;]+\s*[。]", "。", text)
    text = _SUMMARY_DUP_PUNCT_RE.sub(lambda m: "。" if "。" in m.group(0) else "；", text)
    text = re.sub(r"^[\s，,；;：:。、]+|[\s，,；;：:。、]+$", "", text)
    return text.strip()


def _compose_final_summary(summaries: list[str]) -> str:
    """Deduplicate multi-chunk summaries and stitch head/mid/tail cleanly without double punctuation."""
    unique: list[str] = []
    norm_seen: list[str] = []

    for raw in summaries:
        cleaned = _clean_summary_segment(raw)
        if not cleaned:
            continue
        norm = _SUMMARY_NORM_STRIP_RE.sub("", cleaned).lower()
        if not norm:
            continue

        is_dup = False
        for idx, prev_norm in enumerate(norm_seen):
            if norm == prev_norm:
                is_dup = True
                break
            if len(norm) >= 12 and len(prev_norm) >= 12:
                if norm in prev_norm:
                    is_dup = True
                    break
                if prev_norm in norm:
                    unique[idx] = cleaned
                    norm_seen[idx] = norm
                    is_dup = True
                    break
            if SequenceMatcher(None, norm, prev_norm).ratio() >= 0.72:
                if len(cleaned) > len(unique[idx]):
                    unique[idx] = cleaned
                    norm_seen[idx] = norm
                is_dup = True
                break
        if not is_dup:
            unique.append(cleaned)
            norm_seen.append(norm)

    if not unique:
        return ""
    if len(unique) == 1:
        single = unique[0]
        return single if single[-1] in "。！？.!?" else f"{single}。"

    if len(unique) <= 3:
        picked = unique
    else:
        mid_idx = len(unique) // 2
        picked = [unique[0], unique[mid_idx], unique[-1]]

    sep = "。" if any("。" in seg for seg in picked) else "；"
    joined = sep.join(picked)
    joined = re.sub(r"[。]\s*[；;]+|[；;]+\s*[。]", "。", joined)
    joined = _SUMMARY_DUP_PUNCT_RE.sub(lambda m: "。" if "。" in m.group(0) else "；", joined)
    joined = joined.rstrip("；;，,：:")
    if joined and joined[-1] not in "。！？.!?":
        joined += "。"
    return joined


def _load_badge_font(size: int = 16) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    for path in (
        r"C:\Windows\Fonts\consola.ttf",
        r"C:\Windows\Fonts\msyh.ttc",
        r"C:\Windows\Fonts\arial.ttf",
    ):
        if Path(path).exists():
            return ImageFont.truetype(path, size)
    return ImageFont.load_default()


def _effective_jpeg_quality(delta: int = 0) -> int:
    base = int(getattr(config, "FRAME_JPEG_QUALITY", 86))
    return max(50, min(95, base + delta))


def _build_contact_sheets(
    frames: list[ExtractedFrame],
    per_sheet: int = 4,
) -> list[tuple[str, list[ExtractedFrame]]]:
    """Stitch up to 4 frames into a crisp 2x2 contact sheet with header strips (never covering UI)."""
    if len(frames) <= 3:
        sheets: list[tuple[str, list[ExtractedFrame]]] = []
        single_q = _effective_jpeg_quality(-1)
        for frame in frames:
            with Image.open(frame.abs_path) as img:
                rgb = img.convert("RGB")
                if rgb.width > 1200:
                    ratio = 1200 / float(rgb.width)
                    rgb = rgb.resize((1200, int(rgb.height * ratio)), Image.Resampling.LANCZOS)
                buf = BytesIO()
                rgb.save(buf, format="JPEG", quality=single_q)
                sheets.append((base64.b64encode(buf.getvalue()).decode("ascii"), [frame]))
        return sheets

    tile_w, tile_h = config.CONTACT_SHEET_TILE_SIZE
    grid_q = _effective_jpeg_quality(-3)
    header_h = 26
    font = _load_badge_font(16)
    sheets = []
    for start in range(0, len(frames), per_sheet):
        chunk = frames[start : start + per_sheet]
        cols = 2
        rows = 2 if len(chunk) > 2 else 1
        cell_h = tile_h + header_h
        canvas = Image.new("RGB", (cols * tile_w, rows * cell_h), (14, 16, 20))
        draw = ImageDraw.Draw(canvas)
        for idx, frame in enumerate(chunk):
            r, c = divmod(idx, cols)
            ox, oy = c * tile_w, r * cell_h
            # Dedicated top strip so software menu bars are never covered
            draw.rectangle([ox, oy, ox + tile_w, oy + header_h], fill=(12, 14, 19))
            badge = f"{frame.rel_path}  [{frame.timestamp_label}]"
            draw.text((ox + 10, oy + 5), badge, fill=(79, 209, 197), font=font)
            with Image.open(frame.abs_path) as img:
                tile = img.convert("RGB").resize((tile_w, tile_h), Image.Resampling.LANCZOS)
                canvas.paste(tile, (ox, oy + header_h))
        buf = BytesIO()
        canvas.save(buf, format="JPEG", quality=grid_q)
        sheets.append((base64.b64encode(buf.getvalue()).decode("ascii"), chunk))
    return sheets


def _build_panel_detail_sheets(
    frames: list[ExtractedFrame],
    profile: dict[str, Any],
    per_sheet: int = 4,
) -> list[tuple[str, list[ExtractedFrame]]]:
    """Crop each frame's parameter panel at ~1:1 native clarity so small parameter values stay legible."""
    regions = get_ocr_regions(profile)
    px1, py1, px2, py2 = regions["param_panel"]
    tile_w, tile_h = config.PANEL_CROP_TILE_SIZE
    panel_q = _effective_jpeg_quality(0)
    header_h = 24
    font = _load_badge_font(15)

    sheets: list[tuple[str, list[ExtractedFrame]]] = []
    for start in range(0, len(frames), per_sheet):
        chunk = frames[start : start + per_sheet]
        cols = min(len(chunk), 4)
        cell_h = tile_h + header_h
        canvas = Image.new("RGB", (cols * tile_w, cell_h), (16, 18, 22))
        draw = ImageDraw.Draw(canvas)
        for idx, frame in enumerate(chunk):
            ox = idx * tile_w
            draw.rectangle([ox, 0, ox + tile_w, header_h], fill=(12, 14, 19))
            badge = f"参数特写 {frame.rel_path.split('/')[-1]} [{frame.timestamp_label}]"
            draw.text((ox + 8, 4), badge, fill=(246, 173, 85), font=font)
            with Image.open(frame.abs_path) as img:
                rgb = img.convert("RGB")
                iw, ih = rgb.size
                crop_box = (
                    int(round(px1 * iw)),
                    int(round(py1 * ih)),
                    max(1, int(round(px2 * iw))),
                    max(1, int(round(py2 * ih))),
                )
                panel = rgb.crop(crop_box)
                # Preserve aspect ratio inside tile without shrinking below crisp readability
                panel.thumbnail((tile_w, tile_h), Image.Resampling.LANCZOS)
                canvas.paste(panel, (ox, header_h))
        buf = BytesIO()
        canvas.save(buf, format="JPEG", quality=panel_q)
        sheets.append((base64.b64encode(buf.getvalue()).decode("ascii"), chunk))
    return sheets


def _slice_subtitles_for_window(subtitles_text: str, start_sec: float, end_sec: float) -> str:
    """Slice [MM:SS] subtitle lines relevant to a time window (with small padding)."""
    if not subtitles_text.strip():
        return ""
    lo = max(0.0, start_sec - 10.0)
    hi = end_sec + 12.0
    kept: list[str] = []
    for line in subtitles_text.splitlines():
        m = _SUB_LINE_TS_RE.match(line.strip())
        if not m:
            continue
        h = int(m.group(1) or 0)
        mi = int(m.group(2))
        s = int(m.group(3))
        ts = h * 3600 + mi * 60 + s
        if lo <= ts <= hi:
            kept.append(line)
    return "\n".join(kept)


def _build_system_prompt(profile: dict[str, Any], chunk_note: str = "") -> str:
    sw_name = f"{profile.get('name', '')} {profile.get('version', '')}".strip()
    qs = profile.get("quick_search") or {}
    panels = profile.get("panels") or {}
    notes = profile.get("planner_notes") or []

    panel_lines = "\n".join(f"  - {k}: {v}" for k, v in panels.items()) or "  - 依据画面标注面板名称"
    note_lines = "\n".join(f"  - {n}" for n in notes) or "  - 按通用软件步骤拆解"
    extra_chunk = f"\n补充要求：{chunk_note}\n" if chunk_note else ""

    return f"""你是 Wisp 的专业创意软件教学备课助手。你的任务是根据教学视频字幕、带时间戳的完整关键帧、高清参数面板特写图、以及本地 OCR 实拍面板文字，拆解出一份**精确、具体、可供后续悬浮引导层直接执行**的结构化教程剧本（JSON 格式）。

当前目标软件卡带：
- 软件：{sw_name}（界面语言：{profile.get('language', 'zh-CN')}）
- 快捷搜索工具：{qs.get('tool', 'Search')}（快捷键 `{qs.get('hotkey', '')}`，{qs.get('hint', '')}）
- 常见面板：
{panel_lines}
- 专属拆解规范：
{note_lines}
{extra_chunk}
严格遵守以下原则（防瞎编与悬浮引导兼容铁律）：
1. **画面+特写+面板OCR 优先于字幕**：字幕可能有同音错别字。参数名、具体数值、快捷键和界面文字，必须优先以高清参数面板特写图与本地 OCR 清单中真实可见的内容为准。
2. **能看清的数字必须写进 `params`**：只要在参数特写图、完整帧或面板 OCR 清单里看到了具体参数数值（例如 `尺寸 XYZ = 500`、`X中的粒子 = 99`、`X旋转 = 0x-90.0°`、`发光半径 = 45`），务必逐条填进该步的 `params` 数组，**严禁偷懒留空**！
3. **看不清就不许蒙**：如果关键参数被鼠标/弹窗遮挡或确实模糊看不清，必须设置 `"needs_review": true`，并在 `"review_note"` 中写清具体是哪一项没看清。
4. **只留真实可操作主干步骤（严禁水步与误把演示当必做）**：
   - 跳过开场寒暄、点赞投币和重复废话；连续纯口头界面区域介绍不要拆成多条无实操产出的 `hint` 水步。
   - **区分“顺口演示后撤销/恢复”与“最终必做操作”**：如果老师只是演示拖动某个滑块或切到别的面板看一下，随后又撤回/复原（例如拖小 Uniform Scale 后又改回 1），**不要把它单独写成必做步骤**，以免用户照做后与后续步骤状态冲突。
   - **统一小白友好的中文术语表**：同一概念全篇用统一称呼，英文界面词首次出现带中文人话解释——固定使用「蓝灯（Display Flag）」「节点图面板（Network View）」「参数面板（Parameters）」「顶部工具架（Shelf）」，严禁混用“显示旗标/蓝灯/Display Flag”多套称呼。
   - **严禁输出后台审稿/补拍口吻**（禁止出现“数值校正”“补拍特写”“画面中可直接看到”等字样）。
5. **跨软件通用动作类型（`action_type` 只能取以下 5 个值之一，且 `target` 必须合规）**：
   - `"hotkey"`：纯快捷键操作（`target` 填按键组合，如 `Ctrl+Y`、`Ctrl+D`、`Shift+A`）
   - `"quick_search"`：通过快捷搜索添加效果/命令/节点（`target` 填要搜索的精确名称，如 `高斯模糊`、`Form`、`Particular`、`Noise Texture`）
   - `"ocr_text"`：点击界面上真实可见的文字菜单或单个参数名。**严格要求**：`target` 必须是软件界面上**真实存在的单个精确短词**（如 `基本形状`、`X中的粒子`、`位置`、`新建摄像机`），**严禁**用斜杠拼接多个词（如禁止 `"大小/透明度/旋转"`），**严禁**写总结句（如禁止 `"导入五角星素材"`、`"旋转参数"`）。若一步同时改多个参数，选最核心的第一个真实参数名做 `target`，其余全部写进 `params`。
   - `"icon"`：点击固定无文字小图标（`target` 填图标含义，如 `3D图层开关`、`关键帧秒表`）
   - `"hint"`：导入素材、3D 视口选点、曲线拖拽、节点连线、自由审美调整等不适合靠单次按钮定位的步骤
6. **截图路径与时间必须严格一致**：每步的 `"frame_file"` 必须原样取自输入中提供的真实路径，且 `"timestamp_sec"` 必须与该帧实际时间接近，严禁张冠李戴。
7. **结构化助教字段（可选，有证据才填，绝不硬编）**：
   - `"goal"`：一句话说清本步要达成的操作目标。
   - `"ui_path"`：有序分级界面路径数组（如 `["Offsetting", "Collisions and Limits", "Detect Collisions"]`），没有明确折叠层级时留空数组 `[]`。
   - `"principle"`：通俗解释本步原理及对画面/几何的影响（可替代或补充 `reason`）。
   - `"expected_state"`：用于本地只读核验的结构化预期，**必须严格区分 `required`（必要条件）与 `adjustable`（可自由调节项）**；
     - `node_types`、`connections`、`display_node_type`、`params[].node_type` **必须填写节点真实类型名**（如 `geo`、`sphere`、`color`、`xform`），**严禁把带数字后缀的实例名**（如 `sphere_object1`、`sphere1`、`color1`、`transform1`）填进 `node_type`！
     - 双击进入容器节点（如进入 `sphere_object1` 内部）时，请在 `required` 中填写 `"network_path_contains": "sphere_object"` 以校验层级切换；
     - 若画面与字幕缺少确切证据（例如纯视角观察或看不清参数名），**必须留空字典 `{{}}`**，严禁留下全空数组的伪核验壳！
8. **只输出纯 JSON 对象**，不要包含任何 Markdown 解释文字。

JSON 结构模板：
{{
  "summary": "用 1~2 句大白话概括这期教程最终做出什么效果、核心思路是什么",
  "prerequisites": ["开始前要准备好的素材、工程或插件（没有可为空数组）"],
  "warnings": ["整篇教程的注意事项或易错点（没有可为空数组）"],
  "steps": [
    {{
      "index": 1,
      "title": "简短动作标题（6~14字）",
      "timestamp_sec": 12.0,
      "action_type": "quick_search",
      "target": "高斯模糊",
      "panel": "效果控件",
      "goal": "本步要达成的操作目标（可选）",
      "ui_path": ["父级折叠页", "子级参数名"],
      "params": [
        {{"name": "模糊度", "value": "28.5", "note": "可按画面大小微调"}}
      ],
      "instruction": "清晰、口语化的一两句操作指导，让人一看就会做。",
      "reason": "一句话解释为什么要做这一步（可选）",
      "principle": "通俗原理解释（可选，留空可回退 reason）",
      "expected_state": {{
        "context": "可选节点上下文说明",
        "required": {{
          "node_types": ["节点类型名（有确切证据再填）"],
          "connections": [{{"from_type": "上游节点", "from_output": 0, "to_type": "下游节点", "to_input": 0}}],
          "display_node_type": "",
          "params": [{{"node_type": "节点类型", "parm": "参数内部名", "expected": true, "op": "truthy", "label": "显示名"}}]
        }},
        "adjustable": [
          {{"node_type": "节点类型", "parm": "可自由调节参数名", "reference": 0.05, "min": 0.01, "max": 0.2, "label": "显示名", "note": "按模型尺寸自由调整"}}
        ],
        "alternatives": [],
        "check_target_parm": {{}}
      }},
      "frame_file": "frames/frame_003_00m12s.jpg",
      "needs_review": false,
      "review_note": ""
    }}
  ]
}}"""


def _extract_json_object(raw_text: str) -> dict[str, Any]:
    return extract_json_object(raw_text)


def _validate_planner_payload(parsed: dict[str, Any]) -> dict[str, Any]:
    """Validate planner JSON strictly so missing keys or bad types never become empty placeholder steps."""
    if not isinstance(parsed, dict):
        raise JsonParseError("备课返回顶层不是 JSON 对象")
    raw_steps = parsed.get("steps")
    if not isinstance(raw_steps, list) or not raw_steps:
        raise JsonParseError("备课返回缺少非空 steps 数组")

    valid_steps: list[dict[str, Any]] = []
    invalid_reasons: list[str] = []
    for i, item in enumerate(raw_steps, start=1):
        if not isinstance(item, dict):
            invalid_reasons.append(f"第 {i} 项不是对象")
            continue
        title = item.get("title").strip() if isinstance(item.get("title"), str) else ""
        instruction = item.get("instruction").strip() if isinstance(item.get("instruction"), str) else ""
        missing: list[str] = []
        if not title:
            missing.append("title")
        if not instruction:
            missing.append("instruction")
        if missing:
            invalid_reasons.append(f"第 {i} 步缺少必需字段 {'/'.join(missing)}")
            continue
        if "timestamp_sec" in item and item["timestamp_sec"] not in (None, ""):
            if isinstance(item["timestamp_sec"], bool):
                invalid_reasons.append(f"第 {i} 步 timestamp_sec 非数字")
                continue
            try:
                ts_val = float(item["timestamp_sec"])
            except Exception:
                invalid_reasons.append(f"第 {i} 步 timestamp_sec 非数字")
                continue
            if not math.isfinite(ts_val):
                invalid_reasons.append(f"第 {i} 步 timestamp_sec 非有限数字")
                continue
        if "index" in item and item["index"] not in (None, ""):
            if isinstance(item["index"], bool):
                invalid_reasons.append(f"第 {i} 步 index 非整数")
                continue
            try:
                int(item["index"])
            except Exception:
                invalid_reasons.append(f"第 {i} 步 index 非整数")
                continue
        if "params" in item and item["params"] is not None and not isinstance(item["params"], list):
            invalid_reasons.append(f"第 {i} 步 params 必须为数组")
            continue
        valid_steps.append(item)

    if invalid_reasons:
        detail = "；".join(invalid_reasons[:3])
        raise JsonParseError(f"备课返回存在缺字段或非法类型步骤（{detail}）")

    cleaned_payload = dict(parsed)
    cleaned_payload["steps"] = valid_steps
    return cleaned_payload


def _nearest_frame(frames: list[ExtractedFrame], ts_sec: float) -> ExtractedFrame | None:
    if not frames:
        return None
    return min(frames, key=lambda f: abs(f.timestamp_sec - ts_sec))


def _call_vision_model_with_meta(
    model: str,
    system_prompt: str,
    user_content: list[dict[str, Any]],
    *,
    base_url: str | None = None,
    api_key: str | None = None,
    timeout_sec: float | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Call vision model with configurable timeout and return (validated_payload, telemetry_meta)."""
    runtime = get_runtime_settings() if (base_url is None or api_key is None) else None
    eff_base_url = (base_url if base_url is not None else runtime.base_url).rstrip("/")
    eff_api_key = api_key if api_key is not None else runtime.api_key
    read_timeout = float(timeout_sec if timeout_sec is not None else config.PLANNER_HTTP_TIMEOUT)

    base_messages: list[dict[str, Any]] = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_content},
    ]
    timeout = httpx.Timeout(read_timeout, connect=min(15.0, read_timeout))
    last_parse_err = ""
    t_total_start = time.perf_counter()

    # Controlled retry: at most 1 retry ONLY when HTTP 200 fails JSON/schema validation
    for attempt in range(2):
        if attempt == 0:
            messages = base_messages
        else:
            messages = [
                *base_messages,
                {
                    "role": "user",
                    "content": (
                        f"你刚才的返回未能通过结构校验（原因：{last_parse_err}）。"
                        "请严格只输出一个纯 JSON 对象，顶层必须包含非空 `steps` 数组，且每一步都必须包含非空 `title` 与 `instruction`，不要凭空省略或加解释文字。"
                    ),
                },
            ]

        payload = {
            "model": model,
            "messages": messages,
            "temperature": 0.1,
        }
        # trust_env=False avoids system HTTP_PROXY hijacking local 127.0.0.1 gateway
        try:
            with httpx.Client(trust_env=False, timeout=timeout) as client:
                resp = client.post(
                    f"{eff_base_url}/chat/completions",
                    headers=build_auth_headers(eff_api_key),
                    json=payload,
                )
        except Exception as exc:
            raise RuntimeError(f"模型接口请求失败：{redact_secret(str(exc), eff_api_key)}") from exc

        if resp.status_code in (401, 403):
            raise RuntimeError(
                f"模型服务鉴权失败（HTTP {resp.status_code}）：当前地址需要有效授权，请前往「模型连接设置」填写 API Key。"
            )
        if resp.status_code != 200:
            safe_body = redact_secret(resp.text[:300], eff_api_key)
            raise RuntimeError(f"模型接口返回 HTTP {resp.status_code}：{safe_body}")

        try:
            data = resp.json()
            content = data["choices"][0]["message"]["content"]
            usage = data.get("usage") if isinstance(data, dict) else None
        except Exception as exc:
            last_parse_err = f"响应信封解析失败：{redact_secret(str(exc), eff_api_key)}"
            if attempt == 0:
                continue
            raise RuntimeError(f"备课模型返回格式无效（重试后仍失败）：{last_parse_err}") from exc

        try:
            parsed = _extract_json_object(content if isinstance(content, str) else "")
            validated = _validate_planner_payload(parsed)
            meta = {
                "elapsed_sec": round(time.perf_counter() - t_total_start, 2),
                "attempts": attempt + 1,
                "usage": usage if isinstance(usage, dict) else None,
            }
            return validated, meta
        except JsonParseError as parse_exc:
            last_parse_err = str(parse_exc)
            if attempt == 0:
                continue
            raise RuntimeError(f"备课模型返回格式无效（重试后仍失败）：{last_parse_err}") from parse_exc

    raise RuntimeError(f"备课模型返回格式无效：{last_parse_err}")


def _call_vision_model(
    model: str,
    system_prompt: str,
    user_content: list[dict[str, Any]],
    *,
    base_url: str | None = None,
    api_key: str | None = None,
    timeout_sec: float | None = None,
) -> dict[str, Any]:
    validated, _meta = _call_vision_model_with_meta(
        model,
        system_prompt,
        user_content,
        base_url=base_url,
        api_key=api_key,
        timeout_sec=timeout_sec,
    )
    return validated


def _build_chunk_ocr_section(ingest: IngestResult, frames: list[ExtractedFrame]) -> str:
    ocr_blocks: list[str] = []
    for f in frames:
        txt = (ingest.frame_ocr or {}).get(f.rel_path, "").strip()
        if txt:
            ocr_blocks.append(f"[{f.rel_path} @ {f.timestamp_label}]\n{txt}")
    ocr_section = "\n\n".join(ocr_blocks)
    if len(ocr_section) > 12000:
        ocr_section = ocr_section[:12000] + "\n...(OCR文本过长已截断)"
    return ocr_section


def _build_user_content_for_frames(
    ingest: IngestResult,
    frames: list[ExtractedFrame],
    profile: dict[str, Any],
    subtitles_slice: str,
    part_label: str = "",
    *,
    core_range_label: str = "",
    context_before_paths: list[str] | None = None,
    context_after_paths: list[str] | None = None,
) -> list[dict[str, Any]]:
    sheets = _build_contact_sheets(frames) if frames else []
    panel_sheets = _build_panel_detail_sheets(frames, profile) if frames else []

    sub_preview = subtitles_slice.strip()
    if len(sub_preview) > 18000:
        sub_preview = sub_preview[:18000] + "\n...(字幕过长已截断)"

    ocr_section = _build_chunk_ocr_section(ingest, frames)
    frame_range_txt = (
        f"{frames[0].timestamp_label} ~ {frames[-1].timestamp_label}（共 {len(frames)} 帧）"
        if frames
        else (core_range_label or "无关键帧")
    )
    ctx_notes: list[str] = []
    if core_range_label:
        ctx_notes.append(f"本段唯一归属时间区间：{core_range_label}（仅输出落在此核心区间内的步骤）")
    if context_before_paths:
        ctx_notes.append(f"前文参考帧（仅供参考，勿重复输出）：{', '.join(context_before_paths)}")
    if context_after_paths:
        ctx_notes.append(f"后文参考帧（仅供参考，勿抢先输出）：{', '.join(context_after_paths)}")
    ctx_block = ("\n" + "\n".join(ctx_notes)) if ctx_notes else ""

    header = (
        f"视频标题：{ingest.title}{f'（{part_label}）' if part_label else ''}\n"
        f"UP 主：{ingest.uploader or '未知'}\n"
        f"总时长：{format_timestamp(ingest.duration_sec)}（{ingest.duration_sec:.1f}秒）\n"
        f"本段帧时间范围：{frame_range_txt}{ctx_block}\n"
        f"字幕来源：{ingest.subtitle_source}\n\n"
        f"【字幕文本】\n{sub_preview or '（无字幕，请结合下方关键帧画面、高清参数特写图与本地OCR面板文字拆解）'}\n\n"
        f"【本地 OCR 抄录的各帧参数面板文字（辅助核对参数名与数值，如有识别笔误以特写图为准）】\n"
        f"{ocr_section or '（本段未检出面板文字）'}\n\n"
        "【视觉输入说明】下方先提供完整画面 2x2 拼图（看全局步骤、弹窗与时间轴），再提供 1:1 高清参数面板特写拼图（专门用来看清参数名和数字）。\n"
        "请严格输出 JSON（每步 frame_file 必须填写对应的 frames/frame_xxx.jpg 路径，能看清的参数全部填入 params）："
    )

    user_content: list[dict[str, Any]] = [{"type": "text", "text": header}]
    slot_names = ("左上", "右上", "左下", "右下")
    for s_idx, (b64, chunk) in enumerate(sheets, start=1):
        if len(chunk) == 1:
            f0 = chunk[0]
            caption = f"完整截图 {s_idx}: {f0.rel_path} | 时间: {f0.timestamp_label} ({f0.timestamp_sec}s)"
        else:
            desc = "；".join(
                f"{slot_names[i]}={f.rel_path}({f.timestamp_label})"
                for i, f in enumerate(chunk)
            )
            caption = f"完整画面 2x2 拼图 {s_idx}（{desc}）"
        user_content.append({"type": "text", "text": caption})
        user_content.append(
            {
                "type": "image_url",
                "image_url": {"url": f"data:image/jpeg;base64,{b64}"},
            }
        )

    for p_idx, (b64, chunk) in enumerate(panel_sheets, start=1):
        desc = " | ".join(f"第{i + 1}栏={f.rel_path}({f.timestamp_label})" for i, f in enumerate(chunk))
        caption = f"高清参数面板特写图 {p_idx}（从左到右：{desc}）"
        user_content.append({"type": "text", "text": caption})
        user_content.append(
            {
                "type": "image_url",
                "image_url": {"url": f"data:image/jpeg;base64,{b64}"},
            }
        )

    return user_content


def _clean_user_text(text: str) -> str:
    """Strip leaked reviewer audit notes and normalize beginner-friendly terminology."""
    raw = str(text or "").strip()
    if not raw:
        return ""
    cleaned = _REVIEW_LOG_LEAK_RE.sub("", raw)
    for pat, repl in _TERM_NORMALIZATIONS:
        cleaned = pat.sub(repl, cleaned)
    # Collapse duplicate parenthetical wrappers like 蓝灯（Display Flag）（Display Flag）
    cleaned = re.sub(r"（Display Flag）\s*（Display Flag）", "（Display Flag）", cleaned)
    cleaned = re.sub(r"（Network View）\s*（Network View）", "（Network View）", cleaned)
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip(" ；;，,")
    return cleaned


def _normalize_expected_node_type(raw_type: Any) -> str:
    """Correct accidental node instance names (e.g. 'sphere_object1', 'color1') into real node types."""
    s = str(raw_type or "").strip()
    if not s:
        return ""
    low = s.lower()
    if low in _NODE_INSTANCE_REWRITES:
        return _NODE_INSTANCE_REWRITES[low]
    m = _NODE_INSTANCE_SUFFIX_RE.match(low)
    if m:
        stem = m.group(1).strip("_")
        if f"{stem}_object" in _NODE_INSTANCE_REWRITES and "_object" in low:
            return _NODE_INSTANCE_REWRITES[f"{stem}_object"]
        if stem in _NODE_INSTANCE_REWRITES:
            return _NODE_INSTANCE_REWRITES[stem]
    return s


def _sanitize_expected_state(expected: dict[str, Any]) -> dict[str, Any]:
    """Deterministically clean expected_state: fix instance-name node_types and drop empty required shells."""
    if not isinstance(expected, dict) or not expected:
        return {}
    out = dict(expected)
    req = out.get("required")
    if isinstance(req, dict):
        req_clean = dict(req)
        if isinstance(req_clean.get("node_types"), list):
            req_clean["node_types"] = [
                nt for nt in (_normalize_expected_node_type(x) for x in req_clean["node_types"]) if nt
            ]
        if req_clean.get("display_node_type"):
            req_clean["display_node_type"] = _normalize_expected_node_type(req_clean["display_node_type"])
        if isinstance(req_clean.get("connections"), list):
            new_conns = []
            for c in req_clean["connections"]:
                if not isinstance(c, dict):
                    continue
                c2 = dict(c)
                if c2.get("from_type"):
                    c2["from_type"] = _normalize_expected_node_type(c2["from_type"])
                if c2.get("to_type"):
                    c2["to_type"] = _normalize_expected_node_type(c2["to_type"])
                new_conns.append(c2)
            req_clean["connections"] = new_conns
        if isinstance(req_clean.get("params"), list):
            new_params = []
            for p in req_clean["params"]:
                if not isinstance(p, dict):
                    continue
                p2 = dict(p)
                if p2.get("node_type"):
                    p2["node_type"] = _normalize_expected_node_type(p2["node_type"])
                new_params.append(p2)
            req_clean["params"] = new_params
        out["required"] = req_clean

    adj = out.get("adjustable")
    if isinstance(adj, list):
        new_adj = []
        for a in adj:
            if not isinstance(a, dict):
                continue
            a2 = dict(a)
            if a2.get("node_type"):
                a2["node_type"] = _normalize_expected_node_type(a2["node_type"])
            new_adj.append(a2)
        out["adjustable"] = new_adj

    ctp = out.get("check_target_parm")
    if isinstance(ctp, dict) and ctp.get("node_type"):
        ctp2 = dict(ctp)
        ctp2["node_type"] = _normalize_expected_node_type(ctp2["node_type"])
        out["check_target_parm"] = ctp2

    # Drop completely empty placeholder shells that carry zero verifiable assertions
    req_d = out.get("required") if isinstance(out.get("required"), dict) else {}
    has_req = bool(
        req_d.get("node_types")
        or req_d.get("connections")
        or req_d.get("display_node_type")
        or req_d.get("params")
        or req_d.get("network_path")
        or req_d.get("network_path_contains")
        or req_d.get("pwd_contains")
    )
    has_adj = isinstance(out.get("adjustable"), list) and len(out["adjustable"]) > 0
    if not has_req and not has_adj:
        return {}
    return out


def _sanitize_steps(
    steps: list[GuideStep],
    frames: list[ExtractedFrame],
    *,
    dedupe: bool = True,
) -> list[GuideStep]:
    """Validate and clean model output so Step 2 overlay (OCR/hotkey/quick_search) works reliably."""
    frame_by_path = {f.rel_path: f for f in frames}
    cleaned: list[GuideStep] = []

    for step in steps:
        # 0. Clean leaked reviewer audit logs, unify terms, and sanitize expected_state node_types
        step.title = _clean_user_text(step.title) or step.title
        step.instruction = _clean_user_text(step.instruction) or step.instruction
        if step.goal:
            step.goal = _clean_user_text(step.goal)
        if step.principle:
            step.principle = _clean_user_text(step.principle)
        if step.reason:
            step.reason = _clean_user_text(step.reason)
        for p in step.params or []:
            if p.note:
                p.note = _clean_user_text(p.note)
            if p.value:
                p.value = _REVIEW_LOG_LEAK_RE.sub("", p.value).strip()
        step.expected_state = _sanitize_expected_state(step.expected_state)

        # 1. Align frame_file and timestamp_sec
        matched = frame_by_path.get(step.frame_file)
        if matched is None:
            near = _nearest_frame(frames, step.timestamp_sec)
            if near is not None:
                step.frame_file = near.rel_path
        else:
            # If the chosen frame is way off from timestamp_sec (>22s) and a much closer frame exists, align it
            if abs(matched.timestamp_sec - step.timestamp_sec) > 22.0:
                near = _nearest_frame(frames, step.timestamp_sec)
                if near is not None and abs(near.timestamp_sec - step.timestamp_sec) < 12.0:
                    step.frame_file = near.rel_path

        step.timestamp_label = format_timestamp(step.timestamp_sec)
        # Preserve hierarchical ui_path (clean whitespace without dropping entries)
        if step.ui_path:
            step.ui_path = [str(seg).strip() for seg in step.ui_path if str(seg).strip()]

        # 2. Enforce clean single UI label for ocr_text targets (Step 2 compatibility)
        if step.action_type == "ocr_text":
            tgt = step.target.strip()
            if not tgt:
                step.action_type = "hint"
            elif _INVALID_OCR_TARGET_RE.search(tgt) or len(tgt) > 16:
                # If model wrote "A/B/C" or a descriptive sentence, prefer leaf of ui_path or first param name
                leaf = step.ui_path[-1] if step.ui_path else ""
                first_param = next(
                    (p.name.strip() for p in step.params if p.name.strip() and len(p.name.strip()) <= 14),
                    "",
                )
                if leaf and len(leaf) <= 24 and not _INVALID_OCR_TARGET_RE.search(leaf):
                    step.target = leaf
                elif first_param and not _INVALID_OCR_TARGET_RE.search(first_param):
                    step.target = first_param
                else:
                    step.action_type = "hint"

        cleaned.append(step)

    if not dedupe:
        for i, step in enumerate(cleaned, start=1):
            step.index = i
        return cleaned

    # Sort by timestamp and deduplicate overlap-boundary duplicates
    cleaned.sort(key=lambda s: (s.timestamp_sec, s.index))
    deduped: list[GuideStep] = []
    for step in cleaned:
        if deduped:
            prev = deduped[-1]
            same_time = abs(step.timestamp_sec - prev.timestamp_sec) <= 6.0
            same_frame = bool(step.frame_file and prev.frame_file and step.frame_file == prev.frame_file)
            same_target = bool(step.target and prev.target and step.target.lower() == prev.target.lower())
            title_sim = SequenceMatcher(None, step.title, prev.title).ratio()
            instr_sim = SequenceMatcher(None, step.instruction, prev.instruction).ratio()
            if (same_time or same_frame) and (same_target or title_sim >= 0.55 or instr_sim >= 0.55):
                # Keep the richer version while preserving ui_path / goal / principle / expected_state
                if len(step.params) > len(prev.params) or (
                    len(step.params) == len(prev.params) and len(step.instruction) > len(prev.instruction)
                ):
                    if not step.ui_path and prev.ui_path:
                        step.ui_path = list(prev.ui_path)
                    if not step.goal and prev.goal:
                        step.goal = prev.goal
                    if not step.principle and prev.principle:
                        step.principle = prev.principle
                    if not step.expected_state and prev.expected_state:
                        step.expected_state = dict(prev.expected_state)
                    deduped[-1] = step
                else:
                    if not prev.ui_path and step.ui_path:
                        prev.ui_path = list(step.ui_path)
                    if not prev.goal and step.goal:
                        prev.goal = step.goal
                    if not prev.principle and step.principle:
                        prev.principle = step.principle
                    if not prev.expected_state and step.expected_state:
                        prev.expected_state = dict(step.expected_state)
                continue
        deduped.append(step)

    for i, step in enumerate(deduped, start=1):
        step.index = i
    return deduped


def _build_chunk_text_captions(
    ingest: IngestResult,
    frames: list[ExtractedFrame],
    subtitles_slice: str,
    part_label: str = "",
    *,
    core_range_label: str = "",
    context_before_paths: list[str] | None = None,
    context_after_paths: list[str] | None = None,
) -> tuple[str, list[str], list[str]]:
    """Build deterministic text header & image captions without opening or encoding images."""
    sub_preview = subtitles_slice.strip()
    if len(sub_preview) > 18000:
        sub_preview = sub_preview[:18000] + "\n...(字幕过长已截断)"

    ocr_section = _build_chunk_ocr_section(ingest, frames)
    frame_range_txt = (
        f"{frames[0].timestamp_label} ~ {frames[-1].timestamp_label}（共 {len(frames)} 帧）"
        if frames
        else (core_range_label or "无关键帧")
    )
    ctx_notes: list[str] = []
    if core_range_label:
        ctx_notes.append(f"本段唯一归属时间区间：{core_range_label}（仅输出落在此核心区间内的步骤）")
    if context_before_paths:
        ctx_notes.append(f"前文参考帧（仅供参考，勿重复输出）：{', '.join(context_before_paths)}")
    if context_after_paths:
        ctx_notes.append(f"后文参考帧（仅供参考，勿抢先输出）：{', '.join(context_after_paths)}")
    ctx_block = ("\n" + "\n".join(ctx_notes)) if ctx_notes else ""

    header = (
        f"视频标题：{ingest.title}{f'（{part_label}）' if part_label else ''}\n"
        f"UP 主：{ingest.uploader or '未知'}\n"
        f"总时长：{format_timestamp(ingest.duration_sec)}（{ingest.duration_sec:.1f}秒）\n"
        f"本段帧时间范围：{frame_range_txt}{ctx_block}\n"
        f"字幕来源：{ingest.subtitle_source}\n\n"
        f"【字幕文本】\n{sub_preview or '（无字幕，请结合下方关键帧画面、高清参数特写图与本地OCR面板文字拆解）'}\n\n"
        f"【本地 OCR 抄录的各帧参数面板文字（辅助核对参数名与数值，如有识别笔误以特写图为准）】\n"
        f"{ocr_section or '（本段未检出面板文字）'}\n\n"
        "【视觉输入说明】下方先提供完整画面 2x2 拼图（看全局步骤、弹窗与时间轴），再提供 1:1 高清参数面板特写拼图（专门用来看清参数名和数字）。\n"
        "请严格输出 JSON（每步 frame_file 必须填写对应的 frames/frame_xxx.jpg 路径，能看清的参数全部填入 params）："
    )

    slot_names = ("左上", "右上", "左下", "右下")
    contact_captions: list[str] = []
    if frames:
        if len(frames) <= 3:
            for s_idx, f0 in enumerate(frames, start=1):
                contact_captions.append(
                    f"完整截图 {s_idx}: {f0.rel_path} | 时间: {f0.timestamp_label} ({f0.timestamp_sec}s)"
                )
        else:
            for s_idx, start in enumerate(range(0, len(frames), 4), start=1):
                chunk = frames[start : start + 4]
                if len(chunk) == 1:
                    f0 = chunk[0]
                    contact_captions.append(
                        f"完整截图 {s_idx}: {f0.rel_path} | 时间: {f0.timestamp_label} ({f0.timestamp_sec}s)"
                    )
                else:
                    desc = "；".join(
                        f"{slot_names[i]}={f.rel_path}({f.timestamp_label})"
                        for i, f in enumerate(chunk)
                    )
                    contact_captions.append(f"完整画面 2x2 拼图 {s_idx}（{desc}）")

    panel_captions: list[str] = []
    if frames:
        for p_idx, start in enumerate(range(0, len(frames), 4), start=1):
            chunk = frames[start : start + 4]
            desc = " | ".join(f"第{i + 1}栏={f.rel_path}({f.timestamp_label})" for i, f in enumerate(chunk))
            panel_captions.append(f"高清参数面板特写图 {p_idx}（从左到右：{desc}）")

    return header, contact_captions, panel_captions


def _prepare_chunk_inputs(
    ingest: IngestResult,
    chunk: ChunkPlan,
    total_chunks: int,
    profile: dict[str, Any],
    *,
    source_fingerprint: str,
    model: str,
    temperature: float = 0.1,
    reasoning_effort: str | None = None,
) -> dict[str, Any]:
    """Build deterministic prompt and 6-dimensional cache key WITHOUT encoding images upfront."""
    core_range_label = f"{format_timestamp(chunk.core_start_sec)} ~ {format_timestamp(chunk.core_end_sec)}"
    ctx_before_paths = [f.rel_path for f in chunk.context_before_frames]
    ctx_after_paths = [f.rel_path for f in chunk.context_after_frames]

    chunk_note = ""
    if total_chunks > 1:
        ctx_hint_parts: list[str] = []
        if ctx_before_paths:
            ctx_hint_parts.append("前文参考帧与参考字幕仅作上下文理解，切勿重复输出上一段已完成的操作")
        if ctx_after_paths:
            ctx_hint_parts.append("后文参考帧与参考字幕仅作衔接参考，切勿提前输出下一段操作")
        ctx_hint = f"（{'；'.join(ctx_hint_parts)}。）" if ctx_hint_parts else ""
        chunk_note = (
            f"当前正在拆解整期教程的第 {chunk.index}/{total_chunks} 段，"
            f"唯一归属时间区间为 {core_range_label}。"
            f"请只输出归属本核心区间内的操作步骤，不要编造或重复其他时段内容。{ctx_hint}"
        )

    system_prompt = _build_system_prompt(profile, chunk_note=chunk_note)
    part_label = f"第 {chunk.index}/{total_chunks} 段" if total_chunks > 1 else ""
    header, contact_caps, panel_caps = _build_chunk_text_captions(
        ingest=ingest,
        frames=chunk.frames,
        subtitles_slice=chunk.subtitle_slice,
        part_label=part_label,
        core_range_label=core_range_label if total_chunks > 1 else "",
        context_before_paths=ctx_before_paths if total_chunks > 1 else None,
        context_after_paths=ctx_after_paths if total_chunks > 1 else None,
    )
    user_text_concat = "\n".join([header, *contact_caps, *panel_caps])
    ocr_section = _build_chunk_ocr_section(ingest, chunk.frames)
    regions = get_ocr_regions(profile)
    preprocess_params = {
        "contact_sheet_tile_size": list(config.CONTACT_SHEET_TILE_SIZE),
        "panel_crop_tile_size": list(config.PANEL_CROP_TILE_SIZE),
        "frame_jpeg_quality": int(config.FRAME_JPEG_QUALITY),
        "param_panel_region": list(regions.get("param_panel") or []),
    }

    cache_key = compute_chunk_cache_key(
        source_fingerprint=source_fingerprint,
        chunk_index=chunk.index,
        core_start_sec=chunk.core_start_sec,
        core_end_sec=chunk.core_end_sec,
        window_start_sec=chunk.window_start_sec,
        window_end_sec=chunk.window_end_sec,
        frames=chunk.frames,
        subtitle_slice=chunk.subtitle_slice,
        ocr_slice=ocr_section,
        profile_id=str(profile.get("id", "")),
        preprocess_params=preprocess_params,
        model=model,
        temperature=temperature,
        reasoning_effort=reasoning_effort,
        system_prompt=system_prompt,
        user_text=user_text_concat,
        format_version=CHUNK_CACHE_FORMAT_VERSION,
    )
    return {
        "chunk": chunk,
        "system_prompt": system_prompt,
        "part_label": part_label,
        "core_range_label": core_range_label if total_chunks > 1 else "",
        "ctx_before_paths": ctx_before_paths if total_chunks > 1 else None,
        "ctx_after_paths": ctx_after_paths if total_chunks > 1 else None,
        "cache_key": cache_key,
        "range_info": {
            "core_start_sec": round(chunk.core_start_sec, 3),
            "core_end_sec": round(chunk.core_end_sec, 3),
            "window_start_sec": round(chunk.window_start_sec, 3),
            "window_end_sec": round(chunk.window_end_sec, 3),
            "core_frame_count": len(chunk.core_frames),
            "total_frame_count": len(chunk.frames),
            "cut_reason": chunk.cut_reason,
        },
    }


def _execute_chunk_plans(
    ingest: IngestResult,
    chunk_plans: list[ChunkPlan],
    profile: dict[str, Any],
    *,
    active_model: str,
    base_url: str,
    api_key: str,
    timeout_sec: float | None = None,
    max_concurrency: int | None = None,
    use_cache: bool = True,
    cache_namespace: str = "",
    selected_indices: set[int] | None = None,
    progress_cb: ProgressCallback | None = None,
) -> tuple[dict[int, dict[str, Any]], dict[str, Any]]:
    """Run (or resume from atomic cache) selected chunks using ONE fixed primary model."""

    def report(stage: str, pct: int, msg: str) -> None:
        if progress_cb:
            progress_cb(stage, pct, msg)

    total_chunks = len(chunk_plans)
    target_plans = [
        cp for cp in chunk_plans if (selected_indices is None or cp.index in selected_indices)
    ]
    if not target_plans:
        raise ValueError("未选择任何有效分段")

    source_fp = build_source_fingerprint(ingest.guide_id, ingest.subtitles_text, ingest.frames)
    ns = sanitize_namespace(cache_namespace or active_model)
    cdir = chunk_cache_dir(ingest.guide_id)

    results: dict[int, dict[str, Any]] = {}
    pending: list[dict[str, Any]] = []
    cache_stats: dict[str, Any] = {
        "model": active_model,
        "namespace": ns,
        "cache_dir": str(cdir),
        "total_target_chunks": len(target_plans),
        "cache_hits": [],
        "cache_misses": {},
        "executed_chunks": [],
        "failed_chunks": {},
    }

    for cp in target_plans:
        prep = _prepare_chunk_inputs(
            ingest,
            cp,
            total_chunks,
            profile,
            source_fingerprint=source_fp,
            model=active_model,
        )
        cpath = chunk_cache_file(cdir, cp.index, namespace=ns)
        prep["cache_path"] = cpath

        if use_cache:
            lookup = load_valid_chunk_cache(
                cpath,
                expected_cache_key=prep["cache_key"],
                expected_chunk_index=cp.index,
                payload_validator=_validate_planner_payload,
            )
            if lookup.hit and lookup.entry is not None:
                results[cp.index] = {
                    "payload": lookup.entry["payload"],
                    "model_used": str(lookup.entry.get("model_used") or active_model),
                    "usage": lookup.entry.get("usage"),
                    "elapsed_sec": lookup.entry.get("elapsed_sec"),
                    "from_cache": True,
                    "cache_key": prep["cache_key"],
                }
                cache_stats["cache_hits"].append(cp.index)
                continue
            cache_stats["cache_misses"][cp.index] = lookup.reason
        else:
            cache_stats["cache_misses"][cp.index] = "cache_disabled"

        pending.append(prep)

    if cache_stats["cache_hits"]:
        report(
            "planning",
            74,
            f"续跑命中 {len(cache_stats['cache_hits'])}/{len(target_plans)} 段本地有效缓存，仅补跑缺失/失效的 {len(pending)} 段...",
        )

    if not pending:
        return results, cache_stats

    done_count = len(results)
    done_lock = threading.Lock()
    workers = max(
        1,
        min(
            int(max_concurrency if max_concurrency is not None else config.PLANNER_MAX_CONCURRENCY),
            3,
            len(pending),
        ),
    )

    def _run_one(prep: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        cp: ChunkPlan = prep["chunk"]
        if len(pending) == 1 and total_chunks == 1:
            report("planning", 78, f"等待主模型（{active_model.split(':')[-1]}）看图写攻略...")
        # Encode images lazily ONLY for chunks that missed cache
        user_content = _build_user_content_for_frames(
            ingest=ingest,
            frames=cp.frames,
            profile=profile,
            subtitles_slice=cp.subtitle_slice,
            part_label=prep["part_label"],
            core_range_label=prep["core_range_label"],
            context_before_paths=prep["ctx_before_paths"],
            context_after_paths=prep["ctx_after_paths"],
        )
        payload, meta = _call_vision_model_with_meta(
            active_model,
            prep["system_prompt"],
            user_content,
            base_url=base_url,
            api_key=api_key,
            timeout_sec=timeout_sec,
        )
        # Strict validation already succeeded inside _call_vision_model_with_meta; atomically cache immediately
        if use_cache:
            save_chunk_cache(
                prep["cache_path"],
                cache_key=prep["cache_key"],
                chunk_index=cp.index,
                model_used=active_model,
                payload=payload,
                range_info=prep["range_info"],
                usage=meta.get("usage"),
                elapsed_sec=meta.get("elapsed_sec"),
            )
        return cp.index, {
            "payload": payload,
            "model_used": active_model,
            "usage": meta.get("usage"),
            "elapsed_sec": meta.get("elapsed_sec"),
            "attempts": meta.get("attempts", 1),
            "from_cache": False,
            "cache_key": prep["cache_key"],
        }

    errors: list[tuple[int, Exception]] = []
    if workers == 1:
        for prep in pending:
            cp_idx = prep["chunk"].index
            try:
                idx, rec = _run_one(prep)
                results[idx] = rec
                cache_stats["executed_chunks"].append(idx)
                done_count += 1
                pct = 75 + int(round((done_count / len(target_plans)) * 13))
                report("planning", pct, f"已完成 {done_count}/{len(target_plans)} 段拆解...")
            except Exception as exc:
                safe_exc = redact_secret(str(exc), api_key)
                cache_stats["failed_chunks"][cp_idx] = safe_exc
                errors.append((cp_idx, exc))
                break  # Fail fast without burning extra quota
    else:
        report("planning", 75, f"并发请求主模型（{active_model.split(':')[-1]}，并发 {workers}）补齐 {len(pending)} 段...")
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futs = {pool.submit(_run_one, prep): prep["chunk"].index for prep in pending}
            for fut in as_completed(futs):
                cp_idx = futs[fut]
                try:
                    idx, rec = fut.result()
                    with done_lock:
                        results[idx] = rec
                        cache_stats["executed_chunks"].append(idx)
                        done_count += 1
                        pct = 75 + int(round((done_count / len(target_plans)) * 13))
                    report("planning", pct, f"已完成 {done_count}/{len(target_plans)} 段拆解...")
                except Exception as exc:
                    safe_exc = redact_secret(str(exc), api_key)
                    with done_lock:
                        cache_stats["failed_chunks"][cp_idx] = safe_exc
                        errors.append((cp_idx, exc))
                    # Cancel not-yet-started futures immediately on auth failure (401/403)
                    if "鉴权失败" in safe_exc or "HTTP 401" in safe_exc or "HTTP 403" in safe_exc:
                        for pending_fut in futs:
                            pending_fut.cancel()

    if errors:
        errors.sort(key=lambda x: x[0])
        first_idx, first_exc = errors[0]
        safe_err = redact_secret(str(first_exc), api_key)
        saved_cnt = len(results)
        hint = (
            f"（已完成并本地缓存 {saved_cnt}/{len(target_plans)} 段，下次续跑将自动复用有效缓存，不会发布残缺笔记）"
            if use_cache and saved_cnt > 0
            else ""
        )
        raise RuntimeError(f"第 {first_idx}/{total_chunks} 段视觉模型备课失败：{safe_err}{hint}")

    return results, cache_stats


def plan_chunks_subset(
    ingest: IngestResult,
    chunk_indices: set[int] | list[int],
    *,
    profile_id: str | None = None,
    model_override: str | None = None,
    timeout_sec: float | None = None,
    max_concurrency: int | None = None,
    use_cache: bool = True,
    cache_namespace: str = "",
    progress_cb: ProgressCallback | None = None,
) -> dict[str, Any]:
    """Plan only selected formal chunks (caching each validated chunk atomically for later reuse)."""
    effective_pid = (
        ingest.resolved_profile_id
        if (not profile_id or profile_id.strip().lower() == "auto")
        else profile_id
    )
    profile = load_profile(effective_pid)
    chunk_plans = plan_adaptive_chunks(
        ingest.frames,
        ingest.subtitles_text,
        ingest.frame_ocr,
        ingest.duration_sec,
    )
    runtime = get_runtime_settings()
    active_model = str(model_override or runtime.planner_model).strip()
    results, cache_stats = _execute_chunk_plans(
        ingest,
        chunk_plans,
        profile,
        active_model=active_model,
        base_url=runtime.base_url,
        api_key=runtime.api_key,
        timeout_sec=timeout_sec,
        max_concurrency=max_concurrency,
        use_cache=use_cache,
        cache_namespace=cache_namespace,
        selected_indices={int(i) for i in chunk_indices},
        progress_cb=progress_cb,
    )
    return {
        "profile_id": str(profile.get("id", effective_pid)),
        "model_used": active_model,
        "chunk_plans": chunk_plans,
        "results": results,
        "cache_stats": cache_stats,
    }


def plan_guide(
    ingest: IngestResult,
    profile_id: str | None = None,
    progress_cb: ProgressCallback | None = None,
    enable_review: bool = True,
    *,
    model_override: str | None = None,
    reviewer_model_override: str | None = None,
    review_sample_count: int = 0,
    timeout_sec: float | None = None,
    max_concurrency: int | None = None,
    use_cache: bool = True,
    cache_namespace: str = "",
    run_report_out: dict[str, Any] | None = None,
) -> Guide:
    """Turn subtitles + keyframes + panel OCR into a validated Guide with adaptive chunking & atomic resume cache."""

    def report(stage: str, pct: int, msg: str) -> None:
        if progress_cb:
            progress_cb(stage, pct, msg)

    effective_pid = (
        ingest.resolved_profile_id
        if (not profile_id or profile_id.strip().lower() == "auto")
        else profile_id
    )
    profile = load_profile(effective_pid)
    sw_name = f"{profile.get('name', 'Software')} {profile.get('version', '')}".strip()

    chunk_plans = plan_adaptive_chunks(
        ingest.frames,
        ingest.subtitles_text,
        ingest.frame_ocr,
        ingest.duration_sec,
    )
    total_chunks = len(chunk_plans)
    if total_chunks == 1:
        report(
            "planning",
            72,
            f"已准备好 {len(ingest.frames)} 帧拼图与参数面板特写，准备发送给主模型...",
        )
    else:
        report(
            "planning",
            72,
            f"视频共 {len(ingest.frames)} 帧（{format_timestamp(ingest.duration_sec)}），自适应切分为 {total_chunks} 段（目标约 5 分钟/段）...",
        )

    runtime = get_runtime_settings()
    active_model = str(model_override or runtime.planner_model).strip()

    chunk_results, cache_stats = _execute_chunk_plans(
        ingest,
        chunk_plans,
        profile,
        active_model=active_model,
        base_url=runtime.base_url,
        api_key=runtime.api_key,
        timeout_sec=timeout_sec,
        max_concurrency=max_concurrency,
        use_cache=use_cache,
        cache_namespace=cache_namespace,
        selected_indices=None,
        progress_cb=progress_cb,
    )

    summaries: list[str] = []
    prereqs: list[str] = []
    model_warnings: list[str] = []
    chunk_steps_map: dict[int, list[GuideStep]] = {}

    for cp in chunk_plans:
        rec = chunk_results[cp.index]
        parsed = rec["payload"]
        s_txt = str(parsed.get("summary", "")).strip()
        if s_txt and s_txt not in summaries:
            summaries.append(s_txt)
        for p in parsed.get("prerequisites") or []:
            ps = str(p).strip()
            if ps and ps not in prereqs:
                prereqs.append(ps)
        for w in parsed.get("warnings") or []:
            ws = str(w).strip()
            if ws and ws not in model_warnings:
                model_warnings.append(ws)

        c_steps: list[GuideStep] = []
        for raw in parsed.get("steps") or []:
            if not isinstance(raw, dict):
                continue
            c_steps.append(GuideStep.from_dict(raw, default_index=len(c_steps) + 1))
        chunk_steps_map[cp.index] = c_steps

    merged_steps, merge_audit = merge_and_audit_chunks(
        chunk_plans,
        chunk_steps_map,
        ingest.frames,
        ingest.duration_sec,
    )
    # Keep merge_audit 100% consistent with final guide.steps (dedupe already performed in merge_and_audit_chunks)
    steps = _sanitize_steps(merged_steps, ingest.frames, dedupe=False)
    if not steps:
        raise RuntimeError("模型未能从视频中拆出有效操作步骤，请换一条清晰的操作类教程重试。")

    combined_warnings = list(ingest.warnings)
    for w in model_warnings:
        if w not in combined_warnings:
            combined_warnings.append(w)
    if merge_audit.get("empty_chunks"):
        w_empty = f"合并检查提示：第 {', '.join(str(i) for i in merge_audit['empty_chunks'])} 段归属步骤为空，建议复核是否存在漏步。"
        if w_empty not in combined_warnings:
            combined_warnings.append(w_empty)
    if int(merge_audit.get("unresolved_dependency_count") or 0) > 0:
        w_dep = f"合并检查提示：检测到 {merge_audit['unresolved_dependency_count']} 处跨段上游节点依赖未在更早步骤显式出现，建议复核连线衔接。"
        if w_dep not in combined_warnings:
            combined_warnings.append(w_dep)

    final_summary = _compose_final_summary(summaries)

    guide = Guide(
        id=ingest.guide_id,
        profile_id=str(profile.get("id", "ae")),
        software_name=sw_name,
        title=ingest.title,
        source_url=ingest.source_url,
        uploader=ingest.uploader,
        duration_sec=ingest.duration_sec,
        model_used=active_model,
        subtitle_source=ingest.subtitle_source,
        summary=final_summary,
        prerequisites=prereqs,
        warnings=combined_warnings,
        steps=steps,
    )

    if run_report_out is not None:
        run_report_out.clear()
        run_report_out.update(
            {
                "model_used": active_model,
                "total_chunks": total_chunks,
                "chunk_plans": [
                    {
                        "index": cp.index,
                        "core_start_sec": cp.core_start_sec,
                        "core_end_sec": cp.core_end_sec,
                        "core_frames": len(cp.core_frames),
                        "total_frames": len(cp.frames),
                        "core_subtitle_chars": cp.core_subtitle_chars,
                        "core_ocr_chars": cp.core_ocr_chars,
                        "estimated_output_tokens": cp.estimated_output_tokens,
                        "cut_reason": cp.cut_reason,
                    }
                    for cp in chunk_plans
                ],
                "cache_stats": cache_stats,
                "chunk_telemetry": {
                    idx: {
                        "from_cache": rec.get("from_cache"),
                        "elapsed_sec": rec.get("elapsed_sec"),
                        "usage": rec.get("usage"),
                        "attempts": rec.get("attempts", 1),
                    }
                    for idx, rec in sorted(chunk_results.items())
                },
                "merge_audit": merge_audit,
            }
        )

    report("saving", 88, "全部片段校验通过并合并完成，正在写入本地帧与草稿...")
    if ingest.staging_frames_dir and ingest.staging_frames_dir.exists():
        final_frames_dir = ingest.guide_folder / "frames"
        if final_frames_dir.exists():
            shutil.rmtree(final_frames_dir, ignore_errors=True)
        ingest.staging_frames_dir.replace(final_frames_dir)
    save_guide(guide)

    if enable_review:
        from core.reviewer import review_and_enrich_guide

        guide = review_and_enrich_guide(
            guide,
            video_path=ingest.video_path,
            subtitles_text=ingest.subtitles_text,
            progress_cb=progress_cb,
            reviewer_model_override=reviewer_model_override,
            sample_extra_count=review_sample_count,
            timeout_sec=timeout_sec,
        )

    score_txt = f" · 质检 {guide.audit['score']} 分" if guide.audit.get("score") is not None else ""
    report("done", 100, f"备课完成！共拆出 {len(guide.steps)} 步{score_txt}")
    return guide
