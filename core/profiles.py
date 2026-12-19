"""Software profile cartridge loader (AE / Blender / Houdini)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from config import DEFAULT_PROFILE, PROFILES_DIR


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
    # Put default profile first
    profiles.sort(key=lambda p: (0 if p.get("id") == DEFAULT_PROFILE else 1, p.get("id", "")))
    return profiles


def load_profile(profile_id: str | None = None) -> dict[str, Any]:
    pid = (profile_id or DEFAULT_PROFILE).strip().lower()
    path: Path = PROFILES_DIR / f"{pid}.json"
    if not path.exists():
        available = list_profiles()
        if available:
            return available[0]
        raise FileNotFoundError(f"未找到软件卡带: {path}")
    return json.loads(path.read_text(encoding="utf-8"))
