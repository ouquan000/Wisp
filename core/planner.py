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
from io import BytesIO
from pathlib import Path
from typing import Any

import httpx
from PIL import Image, ImageDraw, ImageFont

from config import (
    CONTACT_SHEET_TILE_SIZE,
    FALLBACK_VISION_MODEL,
    PANEL_CROP_TILE_SIZE,
    PLANNER_CHUNK_FRAMES,
    PLANNER_CHUNK_OVERLAP,
    PLANNER_HTTP_TIMEOUT,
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


def _load_badge_font(size: int = 16) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    for path in (
        r"C:\Windows\Fonts\consola.ttf",
        r"C:\Windows\Fonts\msyh.ttc",
        r"C:\Windows\Fonts\arial.ttf",
    ):
        if Path(path).exists():
            return ImageFont.truetype(path, size)
    return ImageFont.load_default()


def _build_contact_sheets(
    frames: list[ExtractedFrame],
    per_sheet: int = 4,
) -> list[tuple[str, list[ExtractedFrame]]]:
    """Stitch up to 4 frames into a crisp 2x2 contact sheet with header strips (never covering UI)."""
    if len(frames) <= 3:
        sheets: list[tuple[str, list[ExtractedFrame]]] = []
        for frame in frames:
            with Image.open(frame.abs_path) as img:
                rgb = img.convert("RGB")
                if rgb.width > 1200:
                    ratio = 1200 / float(rgb.width)
                    rgb = rgb.resize((1200, int(rgb.height * ratio)), Image.Resampling.LANCZOS)
                buf = BytesIO()
                rgb.save(buf, format="JPEG", quality=85)
                sheets.append((base64.b64encode(buf.getvalue()).decode("ascii"), [frame]))
        return sheets

    tile_w, tile_h = CONTACT_SHEET_TILE_SIZE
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
        canvas.save(buf, format="JPEG", quality=83)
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
    tile_w, tile_h = PANEL_CROP_TILE_SIZE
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
        canvas.save(buf, format="JPEG", quality=86)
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
4. **只留干货步骤**：跳过开场寒暄、点赞投币和重复废话，按操作逻辑拆成连贯可照做的实操步骤。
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
   - `"expected_state"`：用于本地只读核验的结构化预期，**必须严格区分 `required`（必要条件）与 `adjustable`（可自由调节项）**；若画面与字幕缺少确切证据（例如看不清节点类型、端口或参数名），**必须留空字典 `{{}}`**，严禁猜测硬编！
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


def _call_vision_model(
    model: str,
    system_prompt: str,
    user_content: list[dict[str, Any]],
    *,
    base_url: str | None = None,
    api_key: str | None = None,
) -> dict[str, Any]:
    runtime = get_runtime_settings() if (base_url is None or api_key is None) else None
    eff_base_url = (base_url if base_url is not None else runtime.base_url).rstrip("/")
    eff_api_key = api_key if api_key is not None else runtime.api_key

    base_messages: list[dict[str, Any]] = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_content},
    ]
    timeout = httpx.Timeout(PLANNER_HTTP_TIMEOUT, connect=10.0)
    last_parse_err = ""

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
        except Exception as exc:
            last_parse_err = f"响应信封解析失败：{redact_secret(str(exc), eff_api_key)}"
            if attempt == 0:
                continue
            raise RuntimeError(f"备课模型返回格式无效（重试后仍失败）：{last_parse_err}") from exc

        try:
            parsed = _extract_json_object(content if isinstance(content, str) else "")
            return _validate_planner_payload(parsed)
        except JsonParseError as parse_exc:
            last_parse_err = str(parse_exc)
            if attempt == 0:
                continue
            raise RuntimeError(f"备课模型返回格式无效（重试后仍失败）：{last_parse_err}") from parse_exc

    raise RuntimeError(f"备课模型返回格式无效：{last_parse_err}")


def _build_user_content_for_frames(
    ingest: IngestResult,
    frames: list[ExtractedFrame],
    profile: dict[str, Any],
    subtitles_slice: str,
    part_label: str = "",
) -> list[dict[str, Any]]:
    sheets = _build_contact_sheets(frames)
    panel_sheets = _build_panel_detail_sheets(frames, profile)

    sub_preview = subtitles_slice.strip()
    if len(sub_preview) > 18000:
        sub_preview = sub_preview[:18000] + "\n...(字幕过长已截断)"

    # Assemble local RapidOCR parameter panel transcripts for these frames
    ocr_blocks: list[str] = []
    for f in frames:
        txt = (ingest.frame_ocr or {}).get(f.rel_path, "").strip()
        if txt:
            ocr_blocks.append(f"[{f.rel_path} @ {f.timestamp_label}]\n{txt}")
    ocr_section = "\n\n".join(ocr_blocks)
    if len(ocr_section) > 12000:
        ocr_section = ocr_section[:12000] + "\n...(OCR文本过长已截断)"

    header = (
        f"视频标题：{ingest.title}{f'（{part_label}）' if part_label else ''}\n"
        f"UP 主：{ingest.uploader or '未知'}\n"
        f"总时长：{format_timestamp(ingest.duration_sec)}（{ingest.duration_sec:.1f}秒）\n"
        f"本段帧时间范围：{frames[0].timestamp_label} ~ {frames[-1].timestamp_label}（共 {len(frames)} 帧）\n"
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


def _split_frame_chunks(frames: list[ExtractedFrame]) -> list[list[ExtractedFrame]]:
    """Split long tutorials (>16 frames) into overlapping windows so vision API stays fast & complete."""
    if len(frames) <= PLANNER_CHUNK_FRAMES + 4:
        return [frames]
    chunks: list[list[ExtractedFrame]] = []
    step = max(4, PLANNER_CHUNK_FRAMES - PLANNER_CHUNK_OVERLAP)
    idx = 0
    while idx < len(frames):
        chunk = frames[idx : idx + PLANNER_CHUNK_FRAMES]
        chunks.append(chunk)
        if idx + PLANNER_CHUNK_FRAMES >= len(frames):
            break
        idx += step
    return chunks


def _sanitize_steps(steps: list[GuideStep], frames: list[ExtractedFrame]) -> list[GuideStep]:
    """Validate and clean model output so Step 2 overlay (OCR/hotkey/quick_search) works reliably."""
    frame_by_path = {f.rel_path: f for f in frames}
    cleaned: list[GuideStep] = []

    for step in steps:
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


def plan_guide(
    ingest: IngestResult,
    profile_id: str | None = None,
    progress_cb: ProgressCallback | None = None,
    enable_review: bool = True,
) -> Guide:
    """Ask DeepSeek via local magpie gateway to turn subtitles + keyframes + panel OCR into a Guide."""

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

    chunks = _split_frame_chunks(ingest.frames)
    total_chunks = len(chunks)
    if total_chunks == 1:
        report(
            "planning",
            72,
            f"已准备好 {len(ingest.frames)} 帧拼图与参数面板特写，发送给大肥鱼...",
        )
    else:
        report(
            "planning",
            72,
            f"视频较长（{len(ingest.frames)} 帧），自动拆分为 {total_chunks} 段防超时并发备课...",
        )

    runtime = get_runtime_settings()
    primary_model = runtime.planner_model
    if runtime.strict_channel_lock or FALLBACK_VISION_MODEL == primary_model:
        candidate_models: tuple[str, ...] = (primary_model,)
    else:
        candidate_models = (primary_model, FALLBACK_VISION_MODEL)

    all_raw_steps: list[GuideStep] = []
    summaries: list[str] = []
    prereqs: list[str] = []
    model_warnings: list[str] = []
    model_used = primary_model
    warn_lock = threading.Lock()
    done_chunks = [0]

    def _plan_one_chunk(c_idx: int, frame_chunk: list[ExtractedFrame]) -> tuple[int, dict[str, Any], str]:
        chunk_note = ""
        if total_chunks > 1:
            overlap_hint = "（前 1~2 帧仅作承上启下的上下文参考，若操作已在上一段完成请勿重复输出。）" if c_idx > 1 else ""
            chunk_note = (
                f"当前正在拆解整期教程的第 {c_idx}/{total_chunks} 段"
                f"（时间范围 {frame_chunk[0].timestamp_label}~{frame_chunk[-1].timestamp_label}），"
                f"只需输出本时间段内的操作步骤，不要编造其他时段的内容。{overlap_hint}"
            )
        system_prompt = _build_system_prompt(profile, chunk_note=chunk_note)

        if total_chunks == 1:
            sub_slice = ingest.subtitles_text
        else:
            sub_slice = _slice_subtitles_for_window(
                ingest.subtitles_text,
                frame_chunk[0].timestamp_sec,
                frame_chunk[-1].timestamp_sec,
            )

        part_label = f"第 {c_idx}/{total_chunks} 段" if total_chunks > 1 else ""
        user_content = _build_user_content_for_frames(
            ingest=ingest,
            frames=frame_chunk,
            profile=profile,
            subtitles_slice=sub_slice,
            part_label=part_label,
        )

        last_err: Exception | None = None
        for m_idx, model in enumerate(candidate_models):
            try:
                if total_chunks == 1:
                    label = "大肥鱼主模型" if m_idx == 0 else "备用视觉模型"
                    report("planning", 78 + m_idx * 8, f"等待{label}（{model.split(':')[-1]}）看图写攻略...")
                parsed_obj = _call_vision_model(
                    model,
                    system_prompt,
                    user_content,
                    base_url=runtime.base_url,
                    api_key=runtime.api_key,
                )
                return c_idx, parsed_obj, model
            except Exception as exc:
                last_err = exc
                if m_idx == 0 and len(candidate_models) > 1:
                    safe_exc = redact_secret(str(exc), runtime.api_key)
                    warn_msg = f"主力模型调用异常（{safe_exc}），已自动切换备用视觉模型完成备课。"
                    with warn_lock:
                        if warn_msg not in ingest.warnings:
                            ingest.warnings.append(warn_msg)
        safe_last = redact_secret(str(last_err), runtime.api_key)
        raise RuntimeError(f"第 {c_idx}/{total_chunks} 段视觉模型备课失败：{safe_last}")

    chunk_results: dict[int, tuple[dict[str, Any], str]] = {}
    if total_chunks == 1:
        _, parsed_one, used_one = _plan_one_chunk(1, chunks[0])
        chunk_results[1] = (parsed_one, used_one)
    else:
        report("planning", 75, f"同时并发请求大肥鱼拆解全部 {total_chunks} 段（提速 3 倍）...")
        with ThreadPoolExecutor(max_workers=min(3, total_chunks)) as pool:
            futs = {pool.submit(_plan_one_chunk, idx, ch): idx for idx, ch in enumerate(chunks, start=1)}
            for fut in as_completed(futs):
                c_idx, parsed_obj, used_m = fut.result()
                chunk_results[c_idx] = (parsed_obj, used_m)
                done_chunks[0] += 1
                pct = 75 + int(round((done_chunks[0] / total_chunks) * 18))
                report("planning", pct, f"已完成 {done_chunks[0]}/{total_chunks} 段拆解...")

    for c_idx in range(1, total_chunks + 1):
        parsed, used_m = chunk_results[c_idx]
        model_used = used_m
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

        for raw in parsed.get("steps") or []:
            if not isinstance(raw, dict):
                continue
            all_raw_steps.append(GuideStep.from_dict(raw, default_index=len(all_raw_steps) + 1))

    steps = _sanitize_steps(all_raw_steps, ingest.frames)
    if not steps:
        raise RuntimeError("模型未能从视频中拆出有效操作步骤，请换一条清晰的操作类教程重试。")

    combined_warnings = list(ingest.warnings)
    for w in model_warnings:
        if w not in combined_warnings:
            combined_warnings.append(w)

    final_summary = summaries[0] if len(summaries) == 1 else "；".join(summaries[:2])

    guide = Guide(
        id=ingest.guide_id,
        profile_id=str(profile.get("id", "ae")),
        software_name=sw_name,
        title=ingest.title,
        source_url=ingest.source_url,
        uploader=ingest.uploader,
        duration_sec=ingest.duration_sec,
        model_used=model_used,
        subtitle_source=ingest.subtitle_source,
        summary=final_summary,
        prerequisites=prereqs,
        warnings=combined_warnings,
        steps=steps,
    )

    report("saving", 88, "初稿已生成，正在写入本地帧与草稿...")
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
        )

    score_txt = f" · 质检 {guide.audit['score']} 分" if guide.audit.get("score") is not None else ""
    report("done", 100, f"备课完成！共拆出 {len(guide.steps)} 步{score_txt}")
    return guide
