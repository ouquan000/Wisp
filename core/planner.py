"""DeepSeek multimodal tutorial planner via local magpie gateway."""

from __future__ import annotations

import base64
import json
import re
from io import BytesIO
from pathlib import Path
from typing import Any

import httpx
from PIL import Image

from config import (
    DEFAULT_MODEL,
    FALLBACK_VISION_MODEL,
    MAGPIE_API_KEY,
    MAGPIE_BASE_URL,
)
from core.guide_store import save_guide
from core.ingest import ExtractedFrame, IngestResult, ProgressCallback
from core.models import Guide, GuideStep, format_timestamp
from core.profiles import load_profile


def _encode_frame_for_llm(img_path: Path, max_width: int = 1024) -> str:
    """Resize softly for token efficiency while keeping UI text crisp."""
    with Image.open(img_path) as img:
        rgb = img.convert("RGB")
        if rgb.width > max_width:
            ratio = max_width / float(rgb.width)
            rgb = rgb.resize((max_width, int(rgb.height * ratio)), Image.Resampling.LANCZOS)
        buf = BytesIO()
        rgb.save(buf, format="JPEG", quality=82)
        return base64.b64encode(buf.getvalue()).decode("ascii")


def _build_system_prompt(profile: dict[str, Any]) -> str:
    sw_name = f"{profile.get('name', '')} {profile.get('version', '')}".strip()
    qs = profile.get("quick_search") or {}
    panels = profile.get("panels") or {}
    notes = profile.get("planner_notes") or []

    panel_lines = "\n".join(f"  - {k}: {v}" for k, v in panels.items()) or "  - 依据画面标注面板名称"
    note_lines = "\n".join(f"  - {n}" for n in notes) or "  - 按通用软件步骤拆解"

    return f"""你是 Wisp 的专业创意软件教学备课助手。你的任务是根据用户提供的教学视频字幕与带时间戳的关键帧截图，拆解出一份**清晰、准确、可供人类核对**的结构化实操教程笔记（JSON 格式）。

当前目标软件卡带：
- 软件：{sw_name}（界面语言：{profile.get('language', 'zh-CN')}）
- 快捷搜索工具：{qs.get('tool', 'Search')}（快捷键 `{qs.get('hotkey', '')}`，{qs.get('hint', '')}）
- 常见面板：
{panel_lines}
- 专属拆解规范：
{note_lines}

严格遵守以下原则（防瞎编铁律）：
1. **画面优先于字幕**：B 站 AI 字幕常有同音错别字（如把效果名、参数名听错）。一切参数名、具体数值、快捷键和界面文字，必须以截图中真实可见的内容为准。
2. **看不清就不许蒙**：如果关键参数被遮挡、画面模糊看不清具体数字、或者字幕说的内容在截图里没出现，必须在这一步设置 `"needs_review": true`，并在 `"review_note"` 中用大白话写清楚“哪一项数值/操作没看清，请核对原视频”。
3. **只留干货步骤**：跳过开场寒暄、点赞投币和重复废话，按逻辑合并成 4~18 个连贯可照做的实操步骤。
4. **跨软件通用动作类型（`action_type` 只能取以下 5 个值之一）**：
   - `"hotkey"`：纯快捷键操作（`target` 填按键组合，如 `Ctrl+Y`、`Shift+A`）
   - `"quick_search"`：通过快捷搜索添加效果/命令/节点（`target` 填要搜索的精确名称，如 `高斯模糊`、`Noise Texture`、`scatter`）
   - `"ocr_text"`：点击界面文字菜单或调整明确的参数项（`target` 填界面上出现的准确文字，如 `模糊度`、`效果 > 发光`）
   - `"icon"`：点击固定无文字小图标（`target` 填图标含义，如 `关键帧秒表`、`3D图层开关`）
   - `"hint"`：3D 视口选点、曲线拖拽、节点连线、自由审美调整等适合对照原图操作的步骤
5. **截图路径必须真实**：每步的 `"frame_file"` 必须原样从输入提供的截图路径中选择最匹配的一张，严禁编造不存在的文件名。
6. **只输出纯 JSON 对象**，不要包含任何 Markdown 说明文字。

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
      "params": [
        {{"name": "模糊度", "value": "28.5", "note": "可按画面大小微调"}}
      ],
      "instruction": "清晰、口语化的一两句操作指导，让人一看就会做。",
      "reason": "一句话解释为什么要做这一步（可选）",
      "frame_file": "frames/frame_003_00m12s.jpg",
      "needs_review": false,
      "review_note": ""
    }}
  ]
}}"""


def _extract_json_object(raw_text: str) -> dict[str, Any]:
    text = raw_text.strip()
    fence_match = re.search(r"```(?:json)?\s*(\{.*\})\s*```", text, re.DOTALL)
    if fence_match:
        text = fence_match.group(1).strip()
    else:
        start = text.find("{")
        end = text.rfind("}")
        if start != -1 and end != -1 and end > start:
            text = text[start : end + 1]
    return json.loads(text)


def _nearest_frame(frames: list[ExtractedFrame], ts_sec: float) -> str:
    if not frames:
        return ""
    best = min(frames, key=lambda f: abs(f.timestamp_sec - ts_sec))
    return best.rel_path


def _call_vision_model(
    model: str,
    system_prompt: str,
    user_content: list[dict[str, Any]],
) -> dict[str, Any]:
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_content},
        ],
        "temperature": 0.1,
    }
    resp = httpx.post(
        f"{MAGPIE_BASE_URL}/chat/completions",
        headers={"Authorization": f"Bearer {MAGPIE_API_KEY}"},
        json=payload,
        timeout=240.0,
    )
    if resp.status_code != 200:
        raise RuntimeError(f"模型接口返回 HTTP {resp.status_code}：{resp.text[:300]}")
    data = resp.json()
    content = data["choices"][0]["message"]["content"]
    if not isinstance(content, str) or not content.strip():
        raise RuntimeError("模型返回内容为空。")
    return _extract_json_object(content)


def plan_guide(
    ingest: IngestResult,
    profile_id: str | None = None,
    progress_cb: ProgressCallback | None = None,
) -> Guide:
    """Ask DeepSeek via local magpie gateway to turn subtitles + keyframes into a structured Guide."""

    def report(stage: str, pct: int, msg: str) -> None:
        if progress_cb:
            progress_cb(stage, pct, msg)

    profile = load_profile(profile_id)
    sw_name = f"{profile.get('name', 'Software')} {profile.get('version', '')}".strip()
    system_prompt = _build_system_prompt(profile)

    report("planning", 72, f"正在打包 {len(ingest.frames)} 张关键帧与字幕，发送给大肥鱼...")

    sub_preview = ingest.subtitles_text.strip()
    if len(sub_preview) > 24000:
        sub_preview = sub_preview[:24000] + "\n...(字幕过长已截断)"

    intro_text = (
        f"视频标题：{ingest.title}\n"
        f"UP 主：{ingest.uploader or '未知'}\n"
        f"总时长：{format_timestamp(ingest.duration_sec)}（{ingest.duration_sec:.1f}秒）\n"
        f"字幕来源：{ingest.subtitle_source}\n\n"
        f"【字幕文本】\n{sub_preview or '（无字幕，请完全结合下方带时间戳的关键帧画面拆解步骤）'}\n\n"
        f"【关键帧列表（共 {len(ingest.frames)} 张，按时间先后排列）】\n"
        "请仔细阅读每一张截图里的界面、参数、快捷键提示或节点连线，输出严格 JSON："
    )

    user_content: list[dict[str, Any]] = [{"type": "text", "text": intro_text}]
    for frame in ingest.frames:
        b64 = _encode_frame_for_llm(frame.abs_path)
        user_content.append(
            {
                "type": "text",
                "text": f"截图文件: {frame.rel_path} | 时间: {frame.timestamp_label} ({frame.timestamp_sec}s)",
            }
        )
        user_content.append(
            {
                "type": "image_url",
                "image_url": {"url": f"data:image/jpeg;base64,{b64}"},
            }
        )

    parsed: dict[str, Any] | None = None
    model_used = DEFAULT_MODEL
    last_err: Exception | None = None

    for idx, model in enumerate((DEFAULT_MODEL, FALLBACK_VISION_MODEL)):
        try:
            label = "大肥鱼主模型" if idx == 0 else "备用视觉模型"
            report("planning", 78 + idx * 8, f"正在等待{label}（{model.split(':')[-1]}）看图写攻略...")
            parsed = _call_vision_model(model, system_prompt, user_content)
            model_used = model
            break
        except Exception as exc:
            last_err = exc
            if idx == 0:
                ingest.warnings.append(f"主力模型调用异常（{exc}），已自动切换备用视觉模型完成备课。")

    if parsed is None:
        raise RuntimeError(f"视觉模型备课失败：{last_err}")

    valid_frame_paths = {f.rel_path for f in ingest.frames}
    raw_steps = parsed.get("steps") or []
    steps: list[GuideStep] = []
    for i, raw in enumerate(raw_steps, start=1):
        if not isinstance(raw, dict):
            continue
        step = GuideStep.from_dict(raw, default_index=i)
        step.index = i
        if step.frame_file not in valid_frame_paths:
            step.frame_file = _nearest_frame(ingest.frames, step.timestamp_sec)
        steps.append(step)

    if not steps:
        raise RuntimeError("模型未能从视频中拆出有效操作步骤，请换一条清晰的操作类教程重试。")

    combined_warnings = list(ingest.warnings)
    for w in parsed.get("warnings") or []:
        w_str = str(w).strip()
        if w_str and w_str not in combined_warnings:
            combined_warnings.append(w_str)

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
        summary=str(parsed.get("summary", "")).strip(),
        prerequisites=[str(x).strip() for x in (parsed.get("prerequisites") or []) if str(x).strip()],
        warnings=combined_warnings,
        steps=steps,
    )

    report("saving", 94, "正在保存 guide.json 与图文笔记 guide.md...")
    save_guide(guide)
    report("done", 100, f"备课完成！共拆出 {len(guide.steps)} 个步骤。")
    return guide
