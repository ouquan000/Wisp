"""In-practice contextual tutor Q&A engine for Wisp floating guidance.

Assembles a strictly sanitized, compact (<1.5 KB) context packet combining:
  - Current tutorial step, progress (step_idx / total), and neighbor step titles;
  - On-demand sanitized Houdini read-only snapshot (network_path, selected nodes,
    node list with display flag / key params / warnings / errors, connections);
  - Latest deterministic step check summary (when available);
  - Recent 3-5 turns of conversation history.

Routes through Wisp's own user-configured model settings (`advisor_model`) with
automatic, honest local fallback when offline or unbridged. Never sends screenshots,
local disk paths, credentials, or raw expressions/code.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
import json
from typing import Any

import httpx

from core.model_settings import build_auth_headers, get_runtime_settings, redact_secret
from core.models import Guide, GuideStep
from core.step_checker import StepCheckResult, _sanitize_text, _sanitize_value, check_step

QUICK_QUESTIONS: tuple[str, ...] = (
    "这个节点干嘛的？",
    "我哪里错了？",
    "为什么和老师不一样？",
)

_CHAT_SYSTEM_PROMPT = """你是 Wisp 悬浮跟练面板里的实时私人助教（面向创意软件新手，当前主要用于 Houdini）。
你会收到一份脱敏后的实时上下文（JSON），包含：当前步骤进度、本步操作说明与预期、用户当前软件里的真实节点/连线/蓝灯/关键参数状态（若已连桥）以及最近几轮对话。

严格遵守以下规则：
1. **直击重点、零叠甲**：绝对不要先客套夸奖“你已经成功创建了xxx”，直接回答用户问题。
2. **基于实时证据回答**：
   - 如果 `software_state.connected` 为 true，必须结合用户此刻真实的节点、连线、蓝灯和参数值回答；发现具体差异时直接给出「当前值 → 目标值」（例如 `Scale Y：当前 0.4 → 目标 0.3`）。
   - 如果 `software_state.connected` 为 false，必须坦白说明“当前未连上 Houdini 只读桥，只能按教程步骤回答”，严禁假装看到了用户的场景。
3. **通俗大白话 + 简短**：用新手听得懂的中文，控制在 50~130 字以内，不要写长篇大论，不要编造不存在的参数或路径。
4. 直接输出纯文本中文回答（不要 JSON 外壳，不要 Markdown 代码块）。"""


@dataclass
class TutorChatReply:
    answer: str
    source: str  # "ai" | "local_fallback"
    used_model: str
    bridge_connected: bool
    fallback_reason: str = ""
    context_bytes: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def sanitize_snapshot_for_chat(snapshot: dict[str, Any] | None) -> dict[str, Any]:
    """Build a strictly sanitized, compact summary of a read-only DCC snapshot."""
    if not isinstance(snapshot, dict) or not snapshot.get("ok"):
        return {
            "connected": False,
            "reason": _sanitize_text((snapshot or {}).get("error") if isinstance(snapshot, dict) else "未连接只读桥", max_len=80)
            or "未连接只读桥",
        }

    selected = []
    for n in (snapshot.get("selected_nodes") or [])[:4]:
        if isinstance(n, dict):
            selected.append(
                {
                    "name": _sanitize_text(n.get("name"), max_len=40),
                    "type": _sanitize_text(n.get("base_type") or n.get("type"), max_len=40),
                }
            )

    nodes_compact = []
    for n in (snapshot.get("nodes") or [])[:12]:
        if not isinstance(n, dict):
            continue
        raw_parms = n.get("parms") or n.get("params") or {}
        key_parms: dict[str, Any] = {}
        if isinstance(raw_parms, dict):
            for pk, pv in list(raw_parms.items())[:8]:
                if isinstance(pv, dict):
                    # Keep non-default or tuple values compact
                    if pv.get("is_default") is False or pv.get("is_tuple") is True or len(key_parms) < 4:
                        key_parms[str(pk)[:32]] = _sanitize_value(pv.get("value"))
                else:
                    key_parms[str(pk)[:32]] = _sanitize_value(pv)
        entry: dict[str, Any] = {
            "name": _sanitize_text(n.get("name"), max_len=40),
            "type": _sanitize_text(n.get("base_type") or n.get("type"), max_len=40),
            "display_flag": bool(n.get("display_flag") or n.get("is_display")),
        }
        if key_parms:
            entry["parms"] = key_parms
        errs = [_sanitize_text(e, max_len=80) for e in (n.get("errors") or [])[:2] if e]
        warns = [_sanitize_text(w, max_len=80) for w in (n.get("warnings") or [])[:2] if w]
        if errs:
            entry["errors"] = errs
        if warns:
            entry["warnings"] = warns
        nodes_compact.append(entry)

    conns_compact = []
    for c in (snapshot.get("connections") or [])[:12]:
        if isinstance(c, dict):
            fn = _sanitize_text(c.get("from_name") or c.get("from_type"), max_len=32)
            tn = _sanitize_text(c.get("to_name") or c.get("to_type"), max_len=32)
            ti = int(c.get("to_input", 0) or 0)
            if fn and tn:
                conns_compact.append(f"{fn} -> {tn}[in{ti}]")

    return {
        "connected": True,
        "network_path": _sanitize_text(snapshot.get("network_editor_pwd") or snapshot.get("network_path") or "", max_len=60),
        "selected_nodes": selected,
        "nodes": nodes_compact,
        "connections": conns_compact,
    }


def build_chat_context(
    guide: Guide,
    step_idx: int,
    snapshot: dict[str, Any] | None = None,
    last_check: StepCheckResult | None = None,
) -> dict[str, Any]:
    """Assemble sanitized tutorial + progress + software state context for Q&A."""
    total = max(1, len(guide.steps))
    clamped = max(0, min(len(guide.steps) - 1, int(step_idx)))
    step: GuideStep = guide.steps[clamped]

    prev_title = guide.steps[clamped - 1].title if clamped > 0 else ""
    next_title = guide.steps[clamped + 1].title if clamped + 1 < len(guide.steps) else ""

    step_ctx: dict[str, Any] = {
        "progress": f"{clamped + 1}/{total}",
        "title": _sanitize_text(step.title, max_len=80),
        "action_type": step.action_type,
        "target": _sanitize_text(step.target, max_len=60),
        "panel": _sanitize_text(step.panel, max_len=40),
        "goal": _sanitize_text(step.goal, max_len=120),
        "instruction": _sanitize_text(step.instruction, max_len=180),
        "principle": _sanitize_text(step.principle or step.reason, max_len=160),
        "params": [
            {"name": _sanitize_text(p.name, max_len=40), "value": _sanitize_text(p.value, max_len=60)}
            for p in (step.params or [])[:6]
        ],
    }
    if prev_title:
        step_ctx["prev_step"] = _sanitize_text(prev_title, max_len=60)
    if next_title:
        step_ctx["next_step"] = _sanitize_text(next_title, max_len=60)

    sw_state = sanitize_snapshot_for_chat(snapshot)
    ctx: dict[str, Any] = {
        "software": _sanitize_text(guide.software_name, max_len=40),
        "step": step_ctx,
        "software_state": sw_state,
    }
    if last_check is not None:
        ctx["latest_check"] = {
            "status": last_check.status,
            "headline": _sanitize_text(last_check.headline, max_len=80),
            "issues": [
                _sanitize_text(i.get("concise_diff") or i.get("message") or "", max_len=100)
                for i in (last_check.issues or [])[:4]
                if isinstance(i, dict)
            ],
        }
    return ctx


def _build_local_chat_answer(
    question: str,
    step: GuideStep,
    snapshot: dict[str, Any] | None,
    check_res: StepCheckResult | None,
) -> str:
    """Deterministic, evidence-grounded offline fallback answer (never hallucinates)."""
    q = (question or "").strip()
    connected = isinstance(snapshot, dict) and bool(snapshot.get("ok"))
    sw_ctx = sanitize_snapshot_for_chat(snapshot)

    # Compute fresh local check if connected and no check_res given
    if check_res is None and connected:
        try:
            check_res = check_step(step, None, snapshot)
        except Exception:
            check_res = None

    # Q-type 1: "哪里错了 / 为什么和老师不一样"
    if any(k in q for k in ("错", "不一样", "不同", "没变化", "为什么", "检查", "漏")):
        if not connected:
            hint = step.principle or step.goal or step.instruction
            return f"当前未连上 Houdini 只读桥，无法直接读取你的节点状态。本步要点：{hint[:90]}。连上练习场后再问我，我可以帮你对照当前参数。"
        if check_res is not None:
            if check_res.status == "matched":
                disp_nodes = [n["name"] for n in (sw_ctx.get("nodes") or []) if n.get("display_flag")]
                disp_tip = f"（当前蓝灯在 {disp_nodes[0]}）" if disp_nodes else ""
                return f"这一步的核心节点和参数已对齐，没有出错{disp_tip}。如果视口看起来不对，检查是否切对了蓝灯或按 Space+G 居中视角。"
            if check_res.status == "reasonable_deviation":
                diffs = [
                    str(i.get("concise_diff") or i.get("message") or "").strip()
                    for i in (check_res.issues or [])
                    if isinstance(i, dict)
                ]
                return f"核心结构已对，只有可自由调节参数的差异（不算错）：{'；'.join(diffs[:2])}。"
            if check_res.status in ("missing_param", "disconnected", "wrong_connection", "warning_or_error"):
                diffs = [
                    str(i.get("concise_diff") or i.get("message") or "").strip()
                    for i in (check_res.issues or [])
                    if isinstance(i, dict)
                ]
                return f"当前发现以下未对齐项：{'；'.join(diffs[:2])}。按提示调整后再检查即可。"

    # Q-type 2: "这个节点干嘛的 / 原理"
    if any(k in q for k in ("干嘛", "作用", "是什么", "原理", "什么用")):
        sel = sw_ctx.get("selected_nodes") or []
        sel_prefix = f"当前选中的 {sel[0]['name']}（{sel[0]['type']}）：" if (connected and sel) else ""
        principle = (step.principle or step.reason or step.goal or step.instruction).strip()
        if principle:
            return f"{sel_prefix}{principle[:110]}"

    # General fallback
    base = (step.instruction or step.goal or step.title).strip()
    if not connected:
        return f"当前未连上只读桥，仅根据教程第 {step.index} 步回答：{base[:100]}"
    sel = sw_ctx.get("selected_nodes") or []
    sel_txt = f"你当前选中了 {sel[0]['name']}。" if sel else f"当前所在层级为 {sw_ctx.get('network_path') or '/obj'}。"
    return f"{sel_txt}本步目标：{base[:95]}"


def ask_tutor_chat(
    question: str,
    guide: Guide,
    step_idx: int,
    *,
    snapshot: dict[str, Any] | None = None,
    last_check: StepCheckResult | None = None,
    history: list[dict[str, str]] | None = None,
    use_ai: bool = True,
    timeout_sec: float = 15.0,
    model: str | None = None,
) -> TutorChatReply:
    """Answer a free-form user question during practice using step + sanitized Houdini context."""
    clean_q = _sanitize_text(question, max_len=240)
    clamped = max(0, min(len(guide.steps) - 1, int(step_idx)))
    step = guide.steps[clamped]
    connected = isinstance(snapshot, dict) and bool(snapshot.get("ok"))

    if not clean_q:
        return TutorChatReply(
            answer="请先输入想问的问题，或点击上方的快捷问法按钮。",
            source="local_fallback",
            used_model="",
            bridge_connected=connected,
            fallback_reason="空问题",
        )

    # Refresh deterministic check when connected so both AI and fallback share accurate diff
    eff_check = last_check
    if eff_check is None and connected:
        try:
            eff_check = check_step(step, None, snapshot)
        except Exception:
            eff_check = None

    ctx = build_chat_context(guide, clamped, snapshot=snapshot, last_check=eff_check)
    ctx_json = json.dumps(ctx, ensure_ascii=False)
    fallback_answer = _build_local_chat_answer(clean_q, step, snapshot, eff_check)

    if not use_ai:
        return TutorChatReply(
            answer=fallback_answer,
            source="local_fallback",
            used_model="",
            bridge_connected=connected,
            fallback_reason="已关闭 AI 答疑",
            context_bytes=len(ctx_json.encode("utf-8")),
        )

    runtime = get_runtime_settings()
    target_model = (model or runtime.advisor_model).strip()
    base_url = runtime.base_url.rstrip("/")
    api_key = runtime.api_key
    if not target_model or not base_url:
        return TutorChatReply(
            answer=fallback_answer,
            source="local_fallback",
            used_model="",
            bridge_connected=connected,
            fallback_reason="未配置模型地址或助教模型",
            context_bytes=len(ctx_json.encode("utf-8")),
        )

    messages: list[dict[str, str]] = [
        {"role": "system", "content": _CHAT_SYSTEM_PROMPT},
        {"role": "user", "content": f"【当前脱敏跟练上下文】\n{ctx_json}"},
    ]
    # Keep last 5 turns (10 messages max) of sanitized chat history
    for turn in (history or [])[-10:]:
        if not isinstance(turn, dict):
            continue
        role = str(turn.get("role") or "").strip().lower()
        content = _sanitize_text(turn.get("content") or "", max_len=240)
        if role in ("user", "assistant") and content:
            messages.append({"role": role, "content": content})
    messages.append({"role": "user", "content": clean_q})

    timeout = httpx.Timeout(timeout_sec, connect=min(5.0, float(timeout_sec)))
    try:
        with httpx.Client(trust_env=False, timeout=timeout) as client:
            resp = client.post(
                f"{base_url}/chat/completions",
                headers=build_auth_headers(api_key),
                json={
                    "model": target_model,
                    "messages": messages,
                    "temperature": 0.25,
                },
            )
    except Exception as exc:
        return TutorChatReply(
            answer=fallback_answer,
            source="local_fallback",
            used_model="",
            bridge_connected=connected,
            fallback_reason=f"请求失败：{redact_secret(str(exc), api_key)}",
            context_bytes=len(ctx_json.encode("utf-8")),
        )

    if resp.status_code != 200:
        return TutorChatReply(
            answer=fallback_answer,
            source="local_fallback",
            used_model="",
            bridge_connected=connected,
            fallback_reason=f"HTTP {resp.status_code}",
            context_bytes=len(ctx_json.encode("utf-8")),
        )

    try:
        body = resp.json()
        raw_answer = str(body["choices"][0]["message"]["content"] or "").strip()
    except Exception as exc:
        return TutorChatReply(
            answer=fallback_answer,
            source="local_fallback",
            used_model="",
            bridge_connected=connected,
            fallback_reason=f"解析失败：{redact_secret(str(exc), api_key)}",
            context_bytes=len(ctx_json.encode("utf-8")),
        )

    if not raw_answer:
        return TutorChatReply(
            answer=fallback_answer,
            source="local_fallback",
            used_model="",
            bridge_connected=connected,
            fallback_reason="模型返回空内容",
            context_bytes=len(ctx_json.encode("utf-8")),
        )

    return TutorChatReply(
        answer=raw_answer,
        source="ai",
        used_model=target_model,
        bridge_connected=connected,
        fallback_reason="",
        context_bytes=len(ctx_json.encode("utf-8")),
    )
