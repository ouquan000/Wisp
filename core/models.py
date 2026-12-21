"""Cross-software tutorial guide data models and Markdown renderer."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any

VALID_ACTION_TYPES = ("hotkey", "quick_search", "ocr_text", "icon", "hint")

ACTION_LABELS = {
    "hotkey": "快捷键",
    "quick_search": "快捷搜索",
    "ocr_text": "界面/参数",
    "icon": "图标按钮",
    "hint": "画面参考",
}


def format_timestamp(seconds: float) -> str:
    total = max(0, int(round(seconds)))
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    if h > 0:
        return f"{h:02d}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


@dataclass
class StepParam:
    name: str
    value: str
    note: str = ""

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "StepParam":
        return cls(
            name=str(data.get("name", "")).strip(),
            value=str(data.get("value", "")).strip(),
            note=str(data.get("note", "")).strip(),
        )


@dataclass
class GuideStep:
    index: int
    title: str
    timestamp_sec: float = 0.0
    timestamp_label: str = "00:00"
    action_type: str = "hint"
    target: str = ""
    panel: str = ""
    params: list[StepParam] = field(default_factory=list)
    instruction: str = ""
    reason: str = ""
    frame_file: str = ""
    needs_review: bool = False
    review_note: str = ""
    verified: bool = False

    def __post_init__(self) -> None:
        if self.action_type not in VALID_ACTION_TYPES:
            self.action_type = "hint"
        if not self.timestamp_label:
            self.timestamp_label = format_timestamp(self.timestamp_sec)

    @classmethod
    def from_dict(cls, data: dict[str, Any], default_index: int = 1) -> "GuideStep":
        ts = float(data.get("timestamp_sec", 0.0) or 0.0)
        raw_params = data.get("params") or []
        params = [
            StepParam.from_dict(p)
            for p in raw_params
            if isinstance(p, dict) and (p.get("name") or p.get("value"))
        ]
        action_type = str(data.get("action_type", "hint")).strip().lower()
        if action_type not in VALID_ACTION_TYPES:
            action_type = "hint"
        return cls(
            index=int(data.get("index", default_index) or default_index),
            title=str(data.get("title", f"步骤 {default_index}")).strip(),
            timestamp_sec=ts,
            timestamp_label=str(data.get("timestamp_label") or format_timestamp(ts)).strip(),
            action_type=action_type,
            target=str(data.get("target", "")).strip(),
            panel=str(data.get("panel", "")).strip(),
            params=params,
            instruction=str(data.get("instruction", "")).strip(),
            reason=str(data.get("reason", "")).strip(),
            frame_file=str(data.get("frame_file", "")).strip().replace("\\", "/"),
            needs_review=bool(data.get("needs_review", False)),
            review_note=str(data.get("review_note", "")).strip(),
            verified=bool(data.get("verified", False)),
        )


@dataclass
class Guide:
    id: str
    profile_id: str
    software_name: str
    title: str
    source_url: str = ""
    uploader: str = ""
    duration_sec: float = 0.0
    created_at: str = field(default_factory=lambda: datetime.now().isoformat(timespec="seconds"))
    model_used: str = ""
    subtitle_source: str = "none"
    summary: str = ""
    prerequisites: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    steps: list[GuideStep] = field(default_factory=list)
    audit: dict[str, Any] = field(default_factory=dict)
    schema_version: str = "1.1"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Guide":
        raw_steps = data.get("steps") or []
        steps = [
            GuideStep.from_dict(s, default_index=i + 1)
            for i, s in enumerate(raw_steps)
            if isinstance(s, dict)
        ]
        return cls(
            schema_version=str(data.get("schema_version", "1.0")),
            id=str(data.get("id", "")).strip(),
            profile_id=str(data.get("profile_id", "ae")).strip(),
            software_name=str(data.get("software_name", "Adobe After Effects")).strip(),
            title=str(data.get("title", "未命名教程")).strip(),
            source_url=str(data.get("source_url", "")).strip(),
            uploader=str(data.get("uploader", "")).strip(),
            duration_sec=float(data.get("duration_sec", 0.0) or 0.0),
            created_at=str(data.get("created_at", "")).strip()
            or datetime.now().isoformat(timespec="seconds"),
            model_used=str(data.get("model_used", "")).strip(),
            subtitle_source=str(data.get("subtitle_source", "none")).strip(),
            summary=str(data.get("summary", "")).strip(),
            prerequisites=[str(x).strip() for x in (data.get("prerequisites") or []) if str(x).strip()],
            warnings=[str(x).strip() for x in (data.get("warnings") or []) if str(x).strip()],
            steps=steps,
            audit=dict(data.get("audit") or {}) if isinstance(data.get("audit"), dict) else {},
        )

    def render_markdown(self) -> str:
        """Render an inspectable, Obsidian-friendly Markdown notebook."""
        lines: list[str] = [f"# {self.title}", ""]
        meta_parts = [
            f"- **目标软件**：{self.software_name} (`{self.profile_id}`)",
            f"- **UP 主**：{self.uploader or '未知'}",
            f"- **时长**：{format_timestamp(self.duration_sec)}",
            f"- **字幕来源**：{self.subtitle_source}",
            f"- **备课模型**：`{self.model_used or 'unknown'}`",
        ]
        if self.source_url:
            meta_parts.append(f"- **原视频**：{self.source_url}")
        lines.extend(meta_parts)
        lines.append("")

        if self.summary:
            lines.extend(["> " + self.summary, ""])

        if self.audit:
            score = self.audit.get("score")
            reviewer = self.audit.get("reviewer_model", "")
            note = self.audit.get("coverage_note", "")
            patched = int(self.audit.get("patched_count", 0) or 0)
            added = int(self.audit.get("added_count", 0) or 0)
            removed = int(self.audit.get("removed_count", 0) or 0)
            lines.append("## 自动质检报告")
            stat_bits = []
            if score is not None:
                stat_bits.append(f"**健康分**：{score}/100")
            if reviewer:
                stat_bits.append(f"**审稿模型**：`{reviewer}`")
            stat_bits.append(f"**自动修补**：补参数 {patched} 处 · 补漏步 {added} 步 · 去重 {removed} 步")
            lines.append("- " + " · ".join(stat_bits))
            if note:
                lines.append(f"- **覆盖评估**：{note}")
            for issue in self.audit.get("remaining_issues") or []:
                lines.append(f"- ⚠️ {issue}")
            lines.append("")

        if self.warnings:
            lines.append("## 备课提醒")
            for w in self.warnings:
                lines.append(f"- ⚠️ {w}")
            lines.append("")

        if self.prerequisites:
            lines.append("## 开始前准备")
            for p in self.prerequisites:
                lines.append(f"- [ ] {p}")
            lines.append("")

        lines.append(f"## 操作步骤（共 {len(self.steps)} 步）")
        lines.append("")
        for step in self.steps:
            status = " ✅" if step.verified else (" ⚠️ 待核对" if step.needs_review else "")
            action_cn = ACTION_LABELS.get(step.action_type, step.action_type)
            lines.append(f"### {step.index}. {step.title} `[{step.timestamp_label}]`{status}")
            lines.append("")
            badges = [f"**动作**：{action_cn}"]
            if step.target:
                badges.append(f"**目标/按键**：`{step.target}`")
            if step.panel:
                badges.append(f"**面板**：{step.panel}")
            lines.append(" · ".join(badges))
            lines.append("")
            if step.instruction:
                lines.append(step.instruction)
                lines.append("")
            if step.params:
                lines.append("| 参数 | 数值 | 备注 |")
                lines.append("| --- | --- | --- |")
                for p in step.params:
                    lines.append(f"| {p.name} | `{p.value}` | {p.note} |")
                lines.append("")
            if step.reason:
                lines.append(f"*原理/作用：{step.reason}*")
                lines.append("")
            if step.needs_review and step.review_note:
                lines.append(f"> ⚠️ **待核对**：{step.review_note}")
                lines.append("")
            if step.frame_file:
                lines.append(f"![步骤 {step.index} 截图]({step.frame_file})")
                lines.append("")

        return "\n".join(lines).strip() + "\n"
