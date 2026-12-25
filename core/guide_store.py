"""Local transparent folder storage for Wisp guides."""

from __future__ import annotations

import json
import re
import shutil
from pathlib import Path
from typing import Any

from config import GUIDES_DIR
from core.models import Guide, GuideStep


def sanitize_guide_id(raw_id: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_\-]", "_", raw_id.strip())
    return cleaned[:64] or "guide"


def guide_dir(guide_id: str) -> Path:
    return GUIDES_DIR / sanitize_guide_id(guide_id)


def save_guide(guide: Guide) -> Path:
    """Persist guide.json and synchronized guide.md into guides/<id>/."""
    gdir = guide_dir(guide.id)
    gdir.mkdir(parents=True, exist_ok=True)
    json_path = gdir / "guide.json"
    md_path = gdir / "guide.md"
    json_path.write_text(
        json.dumps(guide.to_dict(), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    md_path.write_text(guide.render_markdown(), encoding="utf-8")
    return gdir


def load_guide(guide_id: str) -> Guide:
    gdir = guide_dir(guide_id)
    json_path = gdir / "guide.json"
    if not json_path.exists():
        raise FileNotFoundError(f"攻略不存在: {guide_id}")
    data = json.loads(json_path.read_text(encoding="utf-8"))
    return Guide.from_dict(data)


def list_guides() -> list[dict[str, Any]]:
    """Return lightweight bookshelf metadata for all local guides (newest first)."""
    if not GUIDES_DIR.exists():
        return []
    items: list[dict[str, Any]] = []
    for path in GUIDES_DIR.glob("*/guide.json"):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            guide = Guide.from_dict(data)
            review_count = sum(1 for s in guide.steps if s.needs_review and not s.verified)
            verified_count = sum(1 for s in guide.steps if s.verified)
            cover = next((s.frame_file for s in guide.steps if s.frame_file), "")
            items.append(
                {
                    "id": guide.id,
                    "title": guide.title,
                    "profile_id": guide.profile_id,
                    "software_name": guide.software_name,
                    "uploader": guide.uploader,
                    "duration_sec": guide.duration_sec,
                    "created_at": guide.created_at,
                    "step_count": len(guide.steps),
                    "review_count": review_count,
                    "verified_count": verified_count,
                    "cover_frame": cover,
                    "subtitle_source": guide.subtitle_source,
                    "audit_score": guide.audit.get("score") if isinstance(guide.audit, dict) else None,
                    "folder": str(path.parent),
                }
            )
        except Exception:
            continue
    items.sort(key=lambda x: x.get("created_at", ""), reverse=True)
    return items


def update_step(guide_id: str, step_index: int, patch: dict[str, Any]) -> Guide:
    """Apply user audit edits to a single step and re-sync guide.json + guide.md."""
    guide = load_guide(guide_id)
    for idx, step in enumerate(guide.steps):
        if step.index == step_index:
            merged = step.__dict__.copy()
            merged["params"] = [p.__dict__ for p in step.params]
            for key in (
                "title",
                "action_type",
                "target",
                "panel",
                "instruction",
                "reason",
                "goal",
                "ui_path",
                "expected_state",
                "principle",
                "params",
                "frame_file",
                "timestamp_sec",
                "needs_review",
                "review_note",
                "verified",
            ):
                if key in patch:
                    merged[key] = patch[key]
            if "principle" in patch and "reason" not in patch:
                merged["reason"] = patch["principle"]
            elif "reason" in patch and "principle" not in patch:
                merged["principle"] = patch["reason"]
            guide.steps[idx] = GuideStep.from_dict(merged, default_index=step.index)
            save_guide(guide)
            return guide
    raise KeyError(f"未找到步骤 {step_index}")


def delete_step(guide_id: str, step_index: int) -> Guide:
    """Remove a step from a guide, renumber remaining steps, and re-sync JSON + Markdown."""
    guide = load_guide(guide_id)
    remaining = [s for s in guide.steps if s.index != step_index]
    if len(remaining) == len(guide.steps):
        raise KeyError(f"未找到步骤 {step_index}")
    for i, step in enumerate(remaining, start=1):
        step.index = i
    guide.steps = remaining
    save_guide(guide)
    return guide


def list_guide_frames(guide_id: str) -> list[str]:
    """Return sorted relative paths of all extracted + QA resampled frames."""
    frames_dir = guide_dir(guide_id) / "frames"
    if not frames_dir.exists():
        return []
    files = sorted(frames_dir.glob("frame_*.jpg")) + sorted(frames_dir.glob("fix_*.jpg"))
    return [f"frames/{p.name}" for p in files]


def delete_guide(guide_id: str) -> bool:
    gdir = guide_dir(guide_id)
    if not gdir.exists():
        return False
    shutil.rmtree(gdir)
    return True
