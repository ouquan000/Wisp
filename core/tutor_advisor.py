"""On-demand AI diff explainer with automatic offline local fallback.

Sends ONLY the strictly sanitized `StepCheckResult.minimal_diff_payload` to the user's
configured local gateway (`config.MAGPIE_BASE_URL`), never full snapshots, scenes, code,
private paths, or keys. Any network/parse failure degrades gracefully to local explanation.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
import json
from typing import Any

import httpx

from core.json_parse import JsonParseError, extract_json_object
from core.model_settings import build_auth_headers, get_runtime_settings, redact_secret
from core.models import GuideStep
from core.step_checker import StepCheckResult

_TUTOR_SYSTEM_PROMPT = """你是 Wisp 的私人创意软件助教（面向零基础学习者，当前主要用于 Houdini）。
你会收到一份已经由本地检查器脱敏提取的「步骤最小差异报告（JSON）」。
请用简洁直白、零废话的大白话中文反馈，严格遵守以下规则：
1. **禁止叠甲和客套夸奖**：不要先花一整段夸奖“你已经成功创建了xxx，做得真棒”，直奔主题！
2. **错误反馈优先一句话直给“当前值 → 目标值”**：如果有 `missing_param` / `wrong_connection` / `disconnected` / `warning_or_error`，`summary` 第一句必须直接点出差异（例如 `Scale Y：当前 0.4 → 目标 0.3` 或 `color1 输入口 0 未连线，需从 sphere1 连入`）。
3. **合理自由调节绝不判错**：如果状态是 `reasonable_deviation`，明确说明“不算错”，只简短说明画面区别与可选微调方向。
4. 严禁虚构不存在的参数、路径或代码；总字数控制在 60~120 字内。
5. 只输出纯 JSON 对象，不要 Markdown 解释文字，字段固定为：
{
  "summary": "一句话直给当前值与目标值的差异（或已对齐结论）",
  "impact": "一句大白话说明对画面或节点计算的影响",
  "suggestion": "一句可直接照做的修正动作"
}"""


@dataclass
class TutorFeedback:
    status: str
    headline: str
    summary: str
    impact: str
    suggestion: str
    source: str  # "ai" | "local_fallback"
    used_model: str
    check_result: StepCheckResult
    fallback_reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["check_result"] = self.check_result.to_dict()
        return data


def _extract_json(raw: str) -> dict[str, Any]:
    return extract_json_object(raw)


def _validate_tutor_fields(parsed: dict[str, Any]) -> tuple[str, str, str]:
    """Require all three fields (summary, impact, suggestion) to be non-empty strings."""
    fields: dict[str, str] = {}
    missing: list[str] = []
    for key in ("summary", "impact", "suggestion"):
        val = parsed.get(key)
        if isinstance(val, str) and val.strip():
            fields[key] = val.strip()
        else:
            missing.append(key)
    if missing:
        raise JsonParseError(f"助教响应缺少必需非空字段：{', '.join(missing)}")
    return fields["summary"], fields["impact"], fields["suggestion"]


def _build_local_fallback(step: GuideStep, check_result: StepCheckResult) -> TutorFeedback:
    """Build complete, friendly local feedback when AI is disabled, skipped, or unreachable."""
    status = check_result.status
    passed = check_result.passed_items
    issues = check_result.issues
    principle = (step.principle or step.reason or "").strip()

    passed_part = f"已达成：{'；'.join(passed[:3])}。" if passed else ""
    concise_diffs = [
        str(i.get("concise_diff") or i.get("message") or "").strip()
        for i in issues
        if isinstance(i, dict) and str(i.get("concise_diff") or i.get("message") or "").strip()
    ]
    issue_part = "；".join(concise_diffs[:2])
    issue_categories = {str(i.get("category") or "").strip() for i in issues if isinstance(i, dict)}
    bridge_issue = next(
        (i for i in issues if isinstance(i, dict) and i.get("category") == "bridge_unavailable"),
        None,
    )

    if status == "matched":
        summary = passed_part or "本步必要条件已全部对齐。"
        impact = principle or "当前节点连接与核心参数已就位，可直接承接下一步。"
        suggestion = "可以进入下一步继续操作。"
    elif status == "reasonable_deviation":
        summary = f"必要条件已通过，存在合理微调（不算错）：{issue_part}".strip()
        impact = principle or "核心结构正确，数值或替代方案差异只影响风格手感，不破坏后续流程。"
        suggestion = "若当前画面满意可直接下一步；想贴近教程再按参考值微调。"
    elif "empty_scene" in issue_categories:
        summary = "当前场景为空，尚未创建本步所需节点。"
        impact = principle or "节点尚未建立，画面暂无对应几何或效果。"
        suggestion = "请先按步骤提示创建对应节点，再点「检查这一步」。"
    elif status == "wrong_connection":
        summary = issue_part or "连线接错了源节点或输入口。"
        impact = "接错端口会让下游节点收到错误数据，导致造型异常。"
        suggestion = "请改接到提示的正确输入口后再点「检查这一步」。"
    elif status == "disconnected":
        summary = issue_part or "上下游节点尚未连线。"
        impact = "输入口悬空时下游节点拿不到上游几何，视口不会显示预期变化。"
        suggestion = "请把缺失节点连到对应输入口后再点「检查这一步」。"
    elif status == "missing_param":
        summary = issue_part or "存在未对齐的必要参数或蓝灯。"
        impact = principle or "该必要项未对齐时，当前步骤的核心效果不会在视口生效。"
        suggestion = "请按上面标出的目标值改好（或切对蓝灯），再点「检查这一步」。"
    elif status == "warning_or_error":
        summary = issue_part or "节点出现报错或警告。"
        impact = "节点报错会导致计算中断，下游节点无法正常显示。"
        suggestion = "请先检查节点上游连线与参数类型，消除红/黄叹号后再点检查。"
    else:
        if "no_expected_state" in issue_categories:
            summary = issue_part or "当前步骤没有可自动核验的结构化预期，仅作操作参考。"
            impact = "这一步属于视角观察、工具切换或自由练习环节，不涉及必须固定的节点结构。"
            suggestion = "请对照视频截图与步骤说明自行确认画面效果，确认无误后直接进入下一步即可。"
        elif bridge_issue is not None:
            error_kind = str(bridge_issue.get("error_kind") or "not_connected").strip().lower()
            if error_kind == "read_failed":
                summary = issue_part or "Houdini 只读桥已连接，但读取当前场景状态时失败。"
                impact = "本次场景采样返回异常，本地检查器无法拿到完整节点快照，因此不会强行判错。"
                suggestion = "请检查 Houdini 是否正处于模态弹窗或卡顿状态，稍候重试「检查这一步」，或对照视频截图自行核对。"
            else:
                summary = issue_part or "尚未连接到 Houdini 只读桥，暂无法读取当前场景状态。"
                impact = "未连接只读桥时本地检查器无法读取节点图，因此不会强行判错。"
                suggestion = "请先通过练习场一键启动 Houdini 或在 Python Shell 中挂载只读桥，再点击「检查这一步」。"
        elif "inconclusive_param" in issue_categories:
            summary = issue_part or "缺少步骤前基准快照，暂无法自动确认该参数是否已调整。"
            impact = "本地检查器在缺少前后对比基准时不会强行判错。"
            suggestion = "请对照参数面板确认该项已按教程完成修改，然后继续下一步。"
        else:
            summary = issue_part or "当前证据不足，暂无法自动判断本步结果。"
            impact = "本地检查器在证据不足时不会强行判错。"
            suggestion = "请对照视频截图与文字说明自行核对后继续。"

    return TutorFeedback(
        status=status,
        headline=check_result.headline,
        summary=summary,
        impact=impact,
        suggestion=suggestion,
        source="local_fallback",
        used_model="",
        check_result=check_result,
    )


def explain_check_result(
    step: GuideStep,
    check_result: StepCheckResult,
    use_ai: bool = True,
    timeout_sec: float = 12.0,
    model: str | None = None,
) -> TutorFeedback:
    """Explain a StepCheckResult using user-configured AI on demand, degrading cleanly offline."""
    fallback = _build_local_fallback(step, check_result)

    if not use_ai:
        fallback.fallback_reason = "已关闭 AI 助教解释"
        return fallback
    if check_result.status == "inconclusive":
        fallback.fallback_reason = "当前检查结果为证据不足，跳过 AI 调用"
        return fallback

    runtime = get_runtime_settings()
    target_model = (model or runtime.advisor_model).strip()
    base_url = runtime.base_url.rstrip("/")
    api_key = runtime.api_key
    if not target_model or not base_url:
        fallback.fallback_reason = "未配置有效的模型地址或助教模型"
        return fallback

    # Strictly send ONLY the sanitized minimal_diff_payload
    minimal_json = json.dumps(check_result.minimal_diff_payload, ensure_ascii=False)
    base_messages = [
        {"role": "system", "content": _TUTOR_SYSTEM_PROMPT},
        {"role": "user", "content": f"请根据以下脱敏差异报告给出助教反馈（只返回 JSON）：\n{minimal_json}"},
    ]

    last_reason = ""
    timeout = httpx.Timeout(timeout_sec, connect=min(5.0, float(timeout_sec)))

    # Controlled retry: at most 1 extra attempt ONLY on HTTP 200 parse/schema failure
    for attempt in range(2):
        if attempt == 0:
            messages = base_messages
        else:
            messages = [
                *base_messages,
                {
                    "role": "user",
                    "content": (
                        f"你刚才的返回未能通过格式校验（原因：{last_reason}）。"
                        "请严格只输出一个纯 JSON 对象，必须同时包含非空的 `summary`、`impact`、`suggestion` 三个字段。"
                    ),
                },
            ]

        payload = {
            "model": target_model,
            "messages": messages,
            "temperature": 0.2,
        }
        try:
            with httpx.Client(trust_env=False, timeout=timeout) as client:
                resp = client.post(
                    f"{base_url}/chat/completions",
                    headers=build_auth_headers(api_key),
                    json=payload,
                )
        except Exception as exc:
            fallback.fallback_reason = f"助教接口请求失败：{redact_secret(str(exc), api_key)}"
            return fallback

        if resp.status_code in (401, 403):
            fallback.fallback_reason = f"助教接口鉴权失败（HTTP {resp.status_code}）"
            return fallback
        if resp.status_code != 200:
            fallback.fallback_reason = f"助教接口返回 HTTP {resp.status_code}"
            return fallback

        try:
            body = resp.json()
            content = body["choices"][0]["message"]["content"]
        except Exception as exc:
            last_reason = f"响应信封异常：{redact_secret(str(exc), api_key)}"
            continue

        try:
            parsed = _extract_json(content if isinstance(content, str) else "")
            summary, impact, suggestion = _validate_tutor_fields(parsed)
        except JsonParseError as parse_exc:
            last_reason = str(parse_exc)
            continue

        return TutorFeedback(
            status=check_result.status,
            headline=check_result.headline,
            summary=summary,
            impact=impact,
            suggestion=suggestion,
            source="ai",
            used_model=target_model,
            check_result=check_result,
            fallback_reason="",
        )

    fallback.fallback_reason = f"AI 响应格式校验失败（重试后仍失败）：{redact_secret(last_reason, api_key)}"
    return fallback
