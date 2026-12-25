"""Temporary Houdini startup hook to launch Wisp's local read-only bridge.

Loaded automatically by Houdini only when Wisp launches a blank practice session
with a subprocess-scoped `HOUDINI_PATH`. Never touches user configuration,
environment variables, scene nodes, or project files, and never raises unhandled
exceptions that could disrupt Houdini startup.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

_DEFAULT_PORT = 18765


def _resolve_repo_root() -> Path | None:
    env_root = os.environ.get("WISP_REPO_ROOT", "").strip()
    if env_root:
        candidate = Path(env_root)
        if (candidate / "bridges" / "houdini" / "hou_readonly_bridge.py").is_file():
            return candidate

    try:
        script_path = Path(__file__).resolve()
    except Exception:
        return None

    # Expected layout: <repo>/bridges/houdini/autoload/scripts/123.py
    for parent in script_path.parents:
        if (parent / "bridges" / "houdini" / "hou_readonly_bridge.py").is_file():
            return parent
    return None


def _resolve_port() -> int:
    raw = os.environ.get("WISP_HOUDINI_BRIDGE_PORT", "").strip()
    if not raw:
        return _DEFAULT_PORT
    try:
        parsed = int(raw)
        if 0 <= parsed <= 65535:
            return parsed
    except ValueError:
        pass
    return _DEFAULT_PORT


def _bootstrap_wisp_readonly_bridge() -> None:
    repo_root = _resolve_repo_root()
    if repo_root is None:
        sys.stderr.write("[Wisp] Houdini read-only bridge skipped: repository root not found.\n")
        return

    repo_str = str(repo_root)
    if repo_str not in sys.path:
        sys.path.insert(0, repo_str)

    port = _resolve_port()
    try:
        from bridges.houdini.hou_readonly_bridge import start_readonly_bridge

        start_readonly_bridge(host="127.0.0.1", port=port)
    except OSError as exc:
        sys.stderr.write(
            f"[Wisp] Houdini read-only bridge could not bind 127.0.0.1:{port} ({exc.strerror or type(exc).__name__}).\n"
        )
    except Exception as exc:  # noqa: BLE001
        sys.stderr.write(
            f"[Wisp] Houdini read-only bridge failed to start ({type(exc).__name__}).\n"
        )


try:
    _bootstrap_wisp_readonly_bridge()
except Exception as _exc:  # noqa: BLE001
    try:
        sys.stderr.write(
            f"[Wisp] Houdini 123.py autoload hook suppressed error ({type(_exc).__name__}).\n"
        )
    except Exception:
        pass
