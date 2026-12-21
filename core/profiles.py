"""Software / domain profile cartridge loader & saver."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from config import PROFILES_DIR

_PRIORITY_ORDER = ("ae", "blender", "houdini", "shader")


def sanitize_profile_id(raw_id: str) -> str:
    cleaned = re.sub(r"[^a-z0-9_\-]", "-", raw_id.strip().lower())
    cleaned = re.sub(r"-{2,}", "-", cleaned).strip("-_")
    return cleaned[:32] or "custom"


def list_profiles() -> list[dict[str, Any]]:
    profiles: list[dict[str, Any]] = []
    if not PROFILES_DIR.exists():
        return profiles
    for path in sorted(PROFILES_DIR.glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("id"):
                profiles.append(data)
        except Exception:
            continue

    def _sort_key(p: dict[str, Any]) -> tuple[int, str]:
        pid = str(p.get("id", ""))
        if pid in _PRIORITY_ORDER:
            return (_PRIORITY_ORDER.index(pid), pid)
        return (len(_PRIORITY_ORDER), pid)

    profiles.sort(key=_sort_key)
    return profiles


def load_profile(profile_id: str | None = None) -> dict[str, Any]:
    pid = (profile_id or "ae").strip().lower()
    if pid == "auto":
        pid = "ae"
    path: Path = PROFILES_DIR / f"{pid}.json"
    if not path.exists():
        available = list_profiles()
        if available:
            return available[0]
        raise FileNotFoundError(f"未找到软件卡带: {path}")
    return json.loads(path.read_text(encoding="utf-8"))


def save_profile(profile: dict[str, Any]) -> Path:
    """Persist a validated profile cartridge into profiles/<id>.json."""
    pid = sanitize_profile_id(str(profile.get("id", "custom")))
    profile["id"] = pid
    PROFILES_DIR.mkdir(parents=True, exist_ok=True)
    path = PROFILES_DIR / f"{pid}.json"
    path.write_text(json.dumps(profile, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path
