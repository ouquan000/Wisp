"""Automatic software / domain detection and on-the-fly profile cartridge generation.

When profile_id == "auto", samples 1-2 lightweight preview frames from the video,
asks a fast vision model (glm-5.3-flash, ~2s) to match an existing profile in profiles/*.json
or synthesize a brand-new domain cartridge automatically.
"""

from __future__ import annotations

import base64
import json
import re
import subprocess
import sys
from io import BytesIO
from pathlib import Path
from typing import Any

import httpx
from PIL import Image

from core.json_parse import JsonParseError, extract_json_object
from core.model_settings import build_auth_headers, get_runtime_settings, redact_secret
from core.profiles import list_profiles, load_profile, sanitize_profile_id, save_profile


class ProfileAutoDetectError(RuntimeError):
    """Raised when automatic software/domain detection fails instead of silently falling back to AE."""

_HEX_COLOR_RE = re.compile(r"^#[0-9A-Fa-f]{6}$")
_PALETTE = (
    "#63B3ED",
    "#68D391",
    "#F687B3",
    "#FBD38D",
    "#9F7AEA",
    "#4FD1C5",
    "#F56565",
)


def _sample_preview_b64(video_path: Path, duration_sec: float, ffmpeg_exe: str) -> list[str]:
    """Grab 1-2 lightweight JPEG preview frames (~640px wide) at ~25% and ~55% of the video."""
    dur = max(4.0, float(duration_sec or 0.0))
    stamps = [min(dur - 1.0, max(2.0, dur * 0.25)), min(dur - 1.0, max(4.0, dur * 0.55))]
    if dur < 15.0:
        stamps = [stamps[0]]

    out: list[str] = []
    creationflags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    for ts in stamps:
        cmd = [
            ffmpeg_exe,
            "-hide_banner",
            "-loglevel",
            "error",
            "-ss",
            f"{ts:.2f}",
            "-i",
            str(video_path),
            "-frames:v",
            "1",
            "-vf",
            "scale='min(720,iw)':-2",
            "-f",
            "image2pipe",
            "-vcodec",
            "mjpeg",
            "-q:v",
            "5",
            "pipe:1",
        ]
        try:
            res = subprocess.run(cmd, capture_output=True, timeout=20, creationflags=creationflags)
            if res.returncode == 0 and len(res.stdout) > 2000:
                # Re-encode cleanly to guarantee valid JPEG bytes
                with Image.open(BytesIO(res.stdout)) as im:
                    buf = BytesIO()
                    im.convert("RGB").save(buf, format="JPEG", quality=80)
                    out.append(base64.b64encode(buf.getvalue()).decode("ascii"))
        except Exception:
            continue
    return out


def _clamp_box(raw_box: Any, default: list[float]) -> list[float]:
    if not isinstance(raw_box, list) or len(raw_box) != 4:
        return default
    try:
        vals = [max(0.0, min(1.0, float(v))) for v in raw_box]
        if vals[2] - vals[0] < 0.15 or vals[3] - vals[1] < 0.10:
            return default
        return [round(v, 2) for v in vals]
    except Exception:
        return default


def _normalize_new_profile(raw: dict[str, Any], existing_count: int) -> dict[str, Any]:
    pid = sanitize_profile_id(str(raw.get("id") or raw.get("name") or "custom"))
    if pid in ("auto", "default", "custom"):
        pid = f"domain-{existing_count + 1}"

    name = str(raw.get("name") or pid.upper()).strip()[:28]
    accent = str(raw.get("accent") or "").strip()
    if not _HEX_COLOR_RE.match(accent):
        accent = _PALETTE[existing_count % len(_PALETTE)]

    qs_raw = raw.get("quick_search") if isinstance(raw.get("quick_search"), dict) else {}
    panels_raw = raw.get("panels") if isinstance(raw.get("panels"), dict) else {}
    panels = {
        str(k).strip()[:32]: str(v).strip()[:40]
        for k, v in panels_raw.items()
        if str(k).strip() and str(v).strip()
    } or {"workspace": "主工作区", "inspector": "属性/参数面板"}

    ocr_raw = raw.get("ocr_regions") if isinstance(raw.get("ocr_regions"), dict) else {}
    notes_raw = raw.get("planner_notes") if isinstance(raw.get("planner_notes"), list) else []
    notes = [str(n).strip() for n in notes_raw if str(n).strip()][:5]
    if not notes:
        notes = [
            f"按 {name} 的真实界面与操作逻辑拆解清晰步骤。",
            "重点在 params 中记录截图和字幕里出现的具体参数、选项或公式数值。",
        ]

    kws = raw.get("window_title_keywords")
    if not isinstance(kws, list) or not kws:
        kws = [name]

    return {
        "id": pid,
        "name": name,
        "version": str(raw.get("version") or "自动识别").strip()[:28],
        "language": str(raw.get("language") or "zh-CN / en-US").strip()[:20],
        "accent": accent,
        "auto_generated": True,
        "window_title_keywords": [str(k).strip() for k in kws if str(k).strip()][:5],
        "executable": "",
        "quick_search": {
            "tool": str(qs_raw.get("tool") or "Command Search").strip()[:32],
            "hotkey": str(qs_raw.get("hotkey") or "").strip()[:24],
            "confirm_key": str(qs_raw.get("confirm_key") or "enter").strip()[:16],
            "hint": str(qs_raw.get("hint") or "在软件内搜索目标命令或功能").strip()[:80],
        },
        "panels": panels,
        "ocr_regions": {
            "param_panel": _clamp_box(ocr_raw.get("param_panel"), [0.0, 0.05, 0.42, 0.80]),
            "subtitle_bar": _clamp_box(ocr_raw.get("subtitle_bar"), [0.10, 0.80, 0.90, 0.96]),
            "enhance_dark_blue": bool(ocr_raw.get("enhance_dark_blue", False)),
        },
        "planner_notes": notes,
    }


def _extract_json(raw_text: str) -> dict[str, Any]:
    return extract_json_object(raw_text)


def _validate_profile_decision(parsed: dict[str, Any], existing_ids: set[str]) -> tuple[str, str]:
    """Validate auto-profile JSON strictly without inventing missing fields."""
    raw_mode = parsed.get("mode")
    if not isinstance(raw_mode, str) or raw_mode.strip().lower() not in ("existing", "create"):
        raise JsonParseError(
            f"缺少或无效的 mode 字段（期望 'existing' 或 'create'，实际为 {raw_mode!r}）"
        )
    mode = raw_mode.strip().lower()
    if mode == "existing":
        raw_pid = parsed.get("profile_id")
        if not isinstance(raw_pid, str) or not raw_pid.strip():
            raise JsonParseError("mode='existing' 时缺少必需字符串字段 profile_id")
        pid = raw_pid.strip().lower()
        if pid not in existing_ids:
            raise JsonParseError(f"profile_id={pid!r} 不在已有卡带列表中")
        return mode, pid

    raw_prof = parsed.get("profile")
    if not isinstance(raw_prof, dict) or not raw_prof:
        raise JsonParseError("mode='create' 时缺少必需字段 profile 对象")
    raw_name = raw_prof.get("name")
    raw_id = raw_prof.get("id")
    if raw_name is not None and not isinstance(raw_name, str):
        raise JsonParseError("mode='create' 时 profile.name 必须为字符串")
    if raw_id is not None and not isinstance(raw_id, str):
        raise JsonParseError("mode='create' 时 profile.id 必须为字符串")
    clean_name = (raw_name or "").strip()
    clean_id = (raw_id or "").strip()
    if not clean_name and not clean_id:
        raise JsonParseError("mode='create' 时 profile 缺少有效的 id 或 name 字段")
    if not clean_name:
        sanitized = sanitize_profile_id(clean_id)
        if sanitized in ("auto", "default", "custom"):
            raise JsonParseError(f"mode='create' 时 profile.id={clean_id!r} 为保留词且缺少有效 name，拒绝凭空生成卡带")
    return mode, clean_id or clean_name


def detect_or_create_profile(
    title: str,
    description: str,
    tags: list[str],
    video_path: Path,
    duration_sec: float,
    ffmpeg_exe: str,
) -> tuple[dict[str, Any], bool, str]:
    """Identify the best matching profile or auto-generate a new cartridge for an unseen domain.

    Returns (profile_dict, created_new, reason_text).
    """
    existing = list_profiles()
    existing_ids = {str(p.get("id", "")).lower() for p in existing}
    existing_summary = "\n".join(
        f"- id=`{p.get('id')}` | 名称={p.get('name')} ({p.get('version', '')})"
        for p in existing
    )

    previews = _sample_preview_b64(video_path, duration_sec, ffmpeg_exe)

    sys_prompt = """你是 Wisp 教学备课工具的“软件与领域路由专家”。
任务：根据视频标题、简介、标签和 1~2 张画面截图，判断这期教程属于哪个软件/专业领域。

规则：
1. 如果明显属于【已有卡带列表】中的某一个，请直接复用它，输出：
   {"mode": "existing", "profile_id": "<已有id>", "reason": "一句话说明匹配原因"}
2. 如果属于一个全新的软件或教学领域（例如 Cinema 4D、Photoshop、Premiere、DaVinci Resolve、剪映、Unity、Unreal Engine、Figma、Procreate、Live2D、TouchDesigner、编程框架、甚至绘画/音乐/摄影/手工等），请自动为其生成一张高质量的新卡带配置，输出：
   {
     "mode": "create",
     "reason": "一句话说明为什么新建这张卡带",
     "profile": {
       "id": "简短英文小写id，如 c4d / photoshop / unity / unreal / davinci / jianying / figma / drawing",
       "name": "简洁中文或常用名（不超过12字，如 Cinema 4D / Photoshop / 剪映 / Unity）",
       "version": "常见版本或领域副标题（如 2024+ / 实时渲染 / 剪辑）",
       "language": "zh-CN 或 en-US 或 zh-CN / en-US",
       "accent": "辨识度高的深色背景高亮色，如 #63B3ED",
       "window_title_keywords": ["软件窗口标题关键词"],
       "quick_search": {
         "tool": "该软件的快捷搜索工具名（没有则写菜单搜索）",
         "hotkey": "常用搜索快捷键（如 Shift+C / Ctrl+K，无则留空）",
         "confirm_key": "enter",
         "hint": "一句大白话使用提示"
       },
       "panels": {
         "panel_a": "该软件核心面板1名称",
         "panel_b": "该软件核心面板2名称",
         "panel_c": "该软件核心面板3名称"
       },
       "ocr_regions": {
         "param_panel": [x1, y1, x2, y2],
         "subtitle_bar": [0.10, 0.80, 0.90, 0.96],
         "enhance_dark_blue": false
       },
       "planner_notes": [
         "针对该软件/领域的拆解规范1（如快捷键、常用节点/菜单）",
         "针对该软件/领域的拆解规范2（重点记录哪些参数/数值/操作）",
         "针对该软件/领域的拆解规范3（哪些适合归为 hint 画面参考）"
       ]
     }
   }
3. 关于 `ocr_regions.param_panel`：根据你看到的截图，准确估计该软件最关键的参数/属性/代码区在画面的归一化坐标 `[x1, y1, x2, y2]`（范围 0.0~1.0，例如参数面板在右侧就写 `[0.65, 0.05, 1.0, 0.90]`，在左侧就写 `[0.0, 0.05, 0.38, 0.78]`，若非软件界面教程则写 `[0.05, 0.05, 0.95, 0.82]`）。
4. 只输出纯 JSON，不要附加解释文字。"""

    meta_text = (
        f"【已有卡带列表】\n{existing_summary}\n\n"
        f"【待识别视频信息】\n"
        f"- 标题：{title}\n"
        f"- 标签：{', '.join(tags[:12]) if tags else '无'}\n"
        f"- 简介：{(description or '')[:350]}\n\n"
        "请结合下方截图判断：复用已有卡带，还是自动创建一张新卡带？"
    )
    user_content: list[dict[str, Any]] = [{"type": "text", "text": meta_text}]
    for idx, b64 in enumerate(previews, start=1):
        user_content.append({"type": "text", "text": f"预览截图 {idx}："})
        user_content.append(
            {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}}
        )

    runtime = get_runtime_settings()
    primary_model = runtime.auto_profile_model
    if runtime.strict_channel_lock or runtime.planner_model == primary_model:
        candidate_models: tuple[str, ...] = (primary_model,)
    else:
        candidate_models = (primary_model, runtime.planner_model)
    headers = build_auth_headers(runtime.api_key)
    base_url = runtime.base_url.rstrip("/")

    last_err_reason = "未配置可用的自动识别模型"
    for model in candidate_models:
        base_messages: list[dict[str, Any]] = [
            {"role": "system", "content": sys_prompt},
            {"role": "user", "content": user_content},
        ]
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
                            f"你刚才的返回未能通过格式校验（原因：{last_err_reason}）。"
                            "请严格只输出一个纯 JSON 对象，必须包含有效 `mode`（'existing' 或 'create'）及对应必填字段，不要附加解释文字。"
                        ),
                    },
                ]
            try:
                with httpx.Client(trust_env=False, timeout=35.0) as client:
                    r = client.post(
                        f"{base_url}/chat/completions",
                        headers=headers,
                        json={
                            "model": model,
                            "messages": messages,
                            "temperature": 0.1,
                        },
                    )
            except Exception as exc:
                last_err_reason = f"请求异常：{redact_secret(str(exc), runtime.api_key)}"
                break  # Never retry network/transport errors

            if r.status_code in (401, 403):
                last_err_reason = f"模型服务鉴权失败（HTTP {r.status_code}），请前往「模型连接设置」检查 API Key"
                break  # Never retry auth failures
            if r.status_code != 200:
                safe_body = redact_secret(r.text[:200], runtime.api_key)
                last_err_reason = f"模型接口返回 HTTP {r.status_code}" + (f"：{safe_body}" if safe_body else "")
                break  # Never retry non-200 responses

            try:
                body = r.json()
                content = body["choices"][0]["message"]["content"]
            except Exception as exc:
                last_err_reason = f"响应结构异常：{redact_secret(str(exc), runtime.api_key)}"
                continue

            try:
                parsed = _extract_json(content)
                mode, _key = _validate_profile_decision(parsed, existing_ids)
            except JsonParseError as parse_exc:
                last_err_reason = str(parse_exc)
                continue  # Allow at most 1 controlled retry on HTTP 200 parse/schema failure

            reason = str(parsed.get("reason", "")).strip()
            if mode == "existing":
                pid = str(parsed.get("profile_id", "")).strip().lower()
                return load_profile(pid), False, reason or f"自动匹配已有卡带：{pid}"

            new_prof = _normalize_new_profile(parsed["profile"], len(existing))
            # If sanitized id happens to already exist, reuse existing instead of overwriting
            if new_prof["id"] in existing_ids:
                return load_profile(new_prof["id"]), False, reason or f"自动匹配已有卡带：{new_prof['id']}"
            save_profile(new_prof)
            return new_prof, True, reason or f"已自动创建新领域卡带：{new_prof['name']}"

    safe_reason = redact_secret(last_err_reason, runtime.api_key)
    raise ProfileAutoDetectError(
        f"自动识别软件/领域失败（{safe_reason}）。已停止静默回退默认卡带，请检查「模型连接设置」或在导入时手动指定目标软件卡带后重试。"
    )
