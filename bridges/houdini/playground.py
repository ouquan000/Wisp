"""Zero-config Houdini practice playground launcher and read-only bridge status.

Design & safety invariants:
- Pure Python standard library (zero third-party dependencies).
- Never mutates global `os.environ`, system/user environment variables, Houdini
  user preferences, plugin folders, startup items, or shortcuts.
- Never hardcodes user-specific drive letters or paths.
- Never kills, terminates, or attaches debuggers to existing Houdini processes.
- Injects `HOUDINI_PATH` strictly inside the launched subprocess environment so
  closing the practice window leaves the host system completely untouched.
"""

from __future__ import annotations

import ctypes
import http.client
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Mapping

from .hou_readonly_bridge import (
    DEFAULT_BRIDGE_HOST,
    DEFAULT_BRIDGE_PORT,
    HOUDINI_SHELL_SNIPPET,
    get_bridge_port,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
AUTOLOAD_DIR = Path(__file__).resolve().parent / "autoload"
STARTING_TIMEOUT_SECONDS = 75.0

_WIN_GUI_EXE_PRIORITY = (
    "houdini.exe",
    "houdinifx.exe",
    "hindie.exe",
    "happrentice.exe",
)
_POSIX_GUI_EXE_PRIORITY = (
    "houdini",
    "houdinifx",
    "hindie",
    "happrentice",
)
_ALL_GUI_EXE_NAMES = frozenset(
    {
        "houdini.exe",
        "houdinifx.exe",
        "houdinicore.exe",
        "hindie.exe",
        "happrentice.exe",
        "houdini",
        "houdinifx",
        "houdinicore",
        "hindie",
        "happrentice",
    }
)
_RUNNING_PROCESS_NAMES = _ALL_GUI_EXE_NAMES

_VERSION_RE = re.compile(r"(\d+)\.(\d+)(?:\.(\d+))?")

# Thread-safe managed launch state
_launch_lock = threading.RLock()
_managed_pid: int | None = None
_managed_started_at: float = 0.0
_managed_port: int | None = None
_managed_pre_pids_empty: bool = False


def _reset_managed_state() -> None:
    """Clear managed process tracking (used internally and in unit tests)."""
    global _managed_pid, _managed_started_at, _managed_port, _managed_pre_pids_empty
    with _launch_lock:
        _managed_pid = None
        _managed_started_at = 0.0
        _managed_port = None
        _managed_pre_pids_empty = False


def _build_shell_snippet(port: int) -> str:
    snippet = HOUDINI_SHELL_SNIPPET.replace("<PATH_TO_WISP>", str(REPO_ROOT))
    if port == DEFAULT_BRIDGE_PORT:
        return snippet
    return snippet.replace(
        "start_readonly_bridge()",
        f"start_readonly_bridge(port={port})",
    )


def _exe_rank(path: Path) -> tuple[tuple[int, int, int], int, str]:
    """Sort key preferring higher Houdini version and primary GUI executable."""
    text = str(path)
    matches = _VERSION_RE.findall(text)
    version_tuple = (0, 0, 0)
    if matches:
        last = matches[-1]
        version_tuple = (int(last[0]), int(last[1]), int(last[2] or 0))

    name_lower = path.name.lower()
    priority_list = _WIN_GUI_EXE_PRIORITY if os.name == "nt" else _POSIX_GUI_EXE_PRIORITY
    if name_lower in priority_list:
        exe_score = len(priority_list) - priority_list.index(name_lower)
    else:
        exe_score = 0
    return (version_tuple, exe_score, name_lower)


def _is_valid_houdini_gui_exe(path: Path) -> bool:
    try:
        return path.is_file() and path.name.lower() in _ALL_GUI_EXE_NAMES
    except OSError:
        return False


def _collect_windows_shortcut_files() -> list[Path]:
    """Collect candidate Houdini `.lnk` files from Desktop and Start Menu (read-only)."""
    if sys.platform != "win32":
        return []

    search_roots: list[tuple[Path, bool]] = []
    public_dir = os.environ.get("PUBLIC", "").strip()
    if public_dir:
        search_roots.append((Path(public_dir) / "Desktop", False))

    try:
        user_desktop = Path.home() / "Desktop"
        search_roots.append((user_desktop, False))
    except Exception:
        pass

    program_data = os.environ.get("ProgramData", "").strip()
    if program_data:
        search_roots.append(
            (
                Path(program_data)
                / "Microsoft"
                / "Windows"
                / "Start Menu"
                / "Programs"
                / "Side Effects Software",
                True,
            )
        )

    appdata = os.environ.get("APPDATA", "").strip()
    if appdata:
        search_roots.append(
            (
                Path(appdata)
                / "Microsoft"
                / "Windows"
                / "Start Menu"
                / "Programs"
                / "Side Effects Software",
                True,
            )
        )

    candidates: list[Path] = []
    seen: set[str] = set()
    for root, recursive in search_roots:
        try:
            if not root.is_dir():
                continue
            iterator = root.rglob("*.lnk") if recursive else root.glob("*.lnk")
            for lnk in iterator:
                if "houdini" not in lnk.name.lower():
                    continue
                key = str(lnk).lower()
                if key not in seen:
                    seen.add(key)
                    candidates.append(lnk)
                    if len(candidates) >= 40:
                        return candidates
        except OSError:
            continue
    return candidates


def _resolve_windows_shortcut_targets(lnk_paths: list[Path]) -> list[Path]:
    """Read-only resolution of Windows `.lnk` target paths via WScript.Shell."""
    if sys.platform != "win32" or not lnk_paths:
        return []

    ps_script = (
        "[Console]::InputEncoding = [System.Text.Encoding]::UTF8; "
        "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
        "$ws = New-Object -ComObject WScript.Shell; "
        "$input | ForEach-Object { "
        "  $p = $_.Trim(); "
        "  if ($p -and (Test-Path -LiteralPath $p)) { "
        "    try { "
        "      $t = $ws.CreateShortcut($p).TargetPath; "
        "      if ($t) { Write-Output $t } "
        "    } catch {} "
        "  } "
        "}"
    )

    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", ps_script],
            input="\n".join(str(p) for p in lnk_paths),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5.0,
            creationflags=creationflags,
            check=False,
        )
    except Exception:
        return []

    targets: list[Path] = []
    seen: set[str] = set()
    for line in (proc.stdout or "").splitlines():
        raw = line.strip()
        if not raw:
            continue
        key = raw.lower()
        if key in seen:
            continue
        seen.add(key)
        targets.append(Path(raw))
    return targets


def find_houdini_executable() -> Path | None:
    """Locate a local Houdini GUI executable across machines without hardcoded paths.

    Discovery order:
    1. `WISP_HOUDINI_EXE` environment variable (if pointing to a valid file)
    2. `HFS` environment variable (`<HFS>/bin/houdini*`)
    3. `shutil.which` for `houdini` / `houdinifx` / `hindie` / `happrentice`
    4. Windows read-only `.lnk` inspection on Public/User Desktop & Side Effects Start Menu
    5. `%ProgramFiles%\\Side Effects Software\\Houdini*\\bin\\houdini*.exe`
    """
    exe_names = _WIN_GUI_EXE_PRIORITY if os.name == "nt" else _POSIX_GUI_EXE_PRIORITY

    # 1. Explicit override via WISP_HOUDINI_EXE
    env_exe = os.environ.get("WISP_HOUDINI_EXE", "").strip()
    if env_exe:
        cand = Path(env_exe)
        try:
            if cand.is_file():
                return cand
        except OSError:
            pass

    # 2. HFS environment variable
    hfs = os.environ.get("HFS", "").strip()
    if hfs:
        bin_dir = Path(hfs) / "bin"
        for name in exe_names:
            cand = bin_dir / name
            try:
                if cand.is_file():
                    return cand
            except OSError:
                continue

    # 3. PATH lookup via shutil.which
    for name in ("houdini", "houdinifx", "hindie", "happrentice"):
        found = shutil.which(name)
        if found:
            cand = Path(found)
            try:
                if cand.is_file():
                    return cand
            except OSError:
                continue

    # 4. Windows Desktop & Start Menu `.lnk` shortcuts (read-only)
    if sys.platform == "win32":
        lnk_files = _collect_windows_shortcut_files()
        if lnk_files:
            resolved_targets = [
                p for p in _resolve_windows_shortcut_targets(lnk_files) if _is_valid_houdini_gui_exe(p)
            ]
            if resolved_targets:
                resolved_targets.sort(key=_exe_rank, reverse=True)
                return resolved_targets[0]

    # 5. Standard %ProgramFiles%\Side Effects Software\Houdini*\bin\houdini*.exe
    if sys.platform == "win32":
        program_files = os.environ.get("ProgramFiles", "").strip()
        if program_files:
            sidefx_dir = Path(program_files) / "Side Effects Software"
            try:
                if sidefx_dir.is_dir():
                    found_exes: list[Path] = []
                    for candidate in sidefx_dir.glob("Houdini*/bin/houdini*.exe"):
                        if _is_valid_houdini_gui_exe(candidate):
                            found_exes.append(candidate)
                    for pattern in ("Houdini*/bin/hindie.exe", "Houdini*/bin/happrentice.exe"):
                        for candidate in sidefx_dir.glob(pattern):
                            if _is_valid_houdini_gui_exe(candidate):
                                found_exes.append(candidate)
                    if found_exes:
                        found_exes.sort(key=_exe_rank, reverse=True)
                        return found_exes[0]
            except OSError:
                pass

    return None


def build_houdini_launch_env(
    base_env: Mapping[str, str] | None = None,
    port: int | None = None,
    repo_root: str | os.PathLike[str] | None = None,
) -> dict[str, str]:
    """Build a subprocess-only environment with temporary `HOUDINI_PATH` autoload injection.

    Never mutates `os.environ` or `base_env`.
    """
    source = os.environ if base_env is None else base_env
    env: dict[str, str] = {str(k): str(v) for k, v in source.items()}

    resolved_root = Path(repo_root).resolve() if repo_root is not None else REPO_ROOT
    autoload_dir = resolved_root / "bridges" / "houdini" / "autoload"
    autoload_str = str(autoload_dir)

    sep = ";" if os.name == "nt" else ":"

    existing_val = ""
    for key in list(env.keys()):
        if key.upper() == "HOUDINI_PATH":
            existing_val = env.pop(key).strip()
            break

    if existing_val:
        parts = [p.strip() for p in existing_val.split(sep) if p.strip()]
        normalized_autoload = os.path.normcase(os.path.normpath(autoload_str))
        already_present = any(
            os.path.normcase(os.path.normpath(p)) == normalized_autoload for p in parts
        )
        env["HOUDINI_PATH"] = existing_val if already_present else f"{autoload_str}{sep}{existing_val}"
    else:
        env["HOUDINI_PATH"] = f"{autoload_str}{sep}&"

    resolved_port = get_bridge_port(port)
    env["WISP_REPO_ROOT"] = str(resolved_root)
    env["WISP_HOUDINI_BRIDGE_PORT"] = str(resolved_port)
    return env


def _probe_bridge_health(port: int, timeout: float = 1.2) -> dict[str, Any] | None:
    """Directly query loopback `/health`, bypassing any system HTTP proxy."""
    conn: http.client.HTTPConnection | None = None
    try:
        conn = http.client.HTTPConnection(DEFAULT_BRIDGE_HOST, int(port), timeout=max(0.1, float(timeout)))
        conn.request("GET", "/health", headers={"Accept": "application/json"})
        resp = conn.getresponse()
        raw = resp.read()
        if resp.status != 200:
            return None
        parsed = json.loads(raw.decode("utf-8"))
        if isinstance(parsed, dict) and parsed.get("ok") is True:
            return parsed
        return None
    except Exception:
        return None
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def _list_running_houdini_pids_win32_toolhelp() -> list[int] | None:
    """Fast, read-only Windows process enumeration via CreateToolhelp32Snapshot."""
    if sys.platform != "win32":
        return None

    TH32CS_SNAPPROCESS = 0x00000002
    INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
    MAX_PATH = 260

    class PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", ctypes.c_uint32),
            ("cntUsage", ctypes.c_uint32),
            ("th32ProcessID", ctypes.c_uint32),
            ("th32DefaultHeapID", ctypes.c_size_t),
            ("th32ModuleID", ctypes.c_uint32),
            ("cntThreads", ctypes.c_uint32),
            ("th32ParentProcessID", ctypes.c_uint32),
            ("pcPriClassBase", ctypes.c_long),
            ("dwFlags", ctypes.c_uint32),
            ("szExeFile", ctypes.c_wchar * MAX_PATH),
        ]

    kernel32 = ctypes.windll.kernel32
    kernel32.CreateToolhelp32Snapshot.argtypes = [ctypes.c_uint32, ctypes.c_uint32]
    kernel32.CreateToolhelp32Snapshot.restype = ctypes.c_void_p
    kernel32.Process32FirstW.argtypes = [ctypes.c_void_p, ctypes.POINTER(PROCESSENTRY32W)]
    kernel32.Process32FirstW.restype = ctypes.c_int
    kernel32.Process32NextW.argtypes = [ctypes.c_void_p, ctypes.POINTER(PROCESSENTRY32W)]
    kernel32.Process32NextW.restype = ctypes.c_int
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel32.CloseHandle.restype = ctypes.c_int

    snapshot = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if not snapshot or snapshot == INVALID_HANDLE_VALUE:
        return None

    pids: set[int] = set()
    try:
        entry = PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        ok = kernel32.Process32FirstW(snapshot, ctypes.byref(entry))
        while ok:
            exe_name = str(entry.szExeFile).strip().lower()
            if exe_name in _RUNNING_PROCESS_NAMES:
                pids.add(int(entry.th32ProcessID))
            ok = kernel32.Process32NextW(snapshot, ctypes.byref(entry))
    finally:
        kernel32.CloseHandle(snapshot)
    return sorted(pids)


def _list_running_houdini_pids() -> list[int]:
    """Return running Houdini GUI process PIDs strictly read-only."""
    if sys.platform == "win32":
        try:
            toolhelp_pids = _list_running_houdini_pids_win32_toolhelp()
            if toolhelp_pids is not None:
                return toolhelp_pids
        except Exception:
            pass

        # Fallback: read-only tasklist CSV
        try:
            proc = subprocess.run(
                ["tasklist", "/FO", "CSV", "/NH"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=3.0,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                check=False,
            )
            pids: set[int] = set()
            for line in (proc.stdout or "").splitlines():
                line = line.strip()
                if not line.startswith('"'):
                    continue
                parts = [p.strip('"') for p in line.split('","')]
                if len(parts) >= 2 and parts[0].strip().lower() in _RUNNING_PROCESS_NAMES:
                    try:
                        pids.add(int(parts[1]))
                    except ValueError:
                        continue
            return sorted(pids)
        except Exception:
            return []

    # POSIX read-only process check
    try:
        proc = subprocess.run(
            ["ps", "-eo", "pid=,comm="],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=2.0,
            check=False,
        )
        pids = set()
        for line in (proc.stdout or "").splitlines():
            parts = line.strip().split(None, 1)
            if len(parts) == 2 and parts[1].strip().lower() in _RUNNING_PROCESS_NAMES:
                try:
                    pids.add(int(parts[0]))
                except ValueError:
                    continue
        return sorted(pids)
    except Exception:
        return []


def _compute_status_locked(resolved_port: int) -> tuple[dict[str, Any], Path | None]:
    """Compute playground status while holding `_launch_lock`."""
    global _managed_pid, _managed_started_at, _managed_port, _managed_pre_pids_empty

    health = _probe_bridge_health(resolved_port)
    running_pids = _list_running_houdini_pids()
    exe = find_houdini_executable()
    houdini_found = exe is not None
    exe_name = exe.name if exe is not None else ""
    snippet = _build_shell_snippet(resolved_port)

    # 1. Connected
    if health is not None:
        version = str(health.get("version") or "")
        version_label = f" {version}" if version else ""
        return (
            {
                "status": "connected",
                "bridge_connected": True,
                "bridge_version": version,
                "houdini_found": houdini_found,
                "executable_name": exe_name,
                "existing_processes": len(running_pids),
                "managed_pid": _managed_pid,
                "port": resolved_port,
                "can_launch": False,
                "message": f"Houdini{version_label} 只读桥已连接就绪。",
                "shell_snippet": snippet,
            },
            exe,
        )

    # 2. Starting (managed process still alive and within startup window)
    if _managed_pid is not None:
        elapsed = time.monotonic() - _managed_started_at
        managed_alive = (_managed_pid in running_pids) or (bool(running_pids) and _managed_pre_pids_empty)
        if managed_alive and elapsed < STARTING_TIMEOUT_SECONDS:
            return (
                {
                    "status": "starting",
                    "bridge_connected": False,
                    "bridge_version": "",
                    "houdini_found": houdini_found,
                    "executable_name": exe_name,
                    "existing_processes": len(running_pids),
                    "managed_pid": _managed_pid,
                    "port": resolved_port,
                    "can_launch": False,
                    "message": "Houdini 练习场正在启动并加载只读桥，请稍候...",
                    "shell_snippet": snippet,
                },
                exe,
            )
        # Process exited or timed out; clear stale managed state
        _managed_pid = None
        _managed_started_at = 0.0
        _managed_port = None
        _managed_pre_pids_empty = False

    # 3. Existing unbridged Houdini process(es)
    if running_pids:
        return (
            {
                "status": "existing_unbridged",
                "bridge_connected": False,
                "bridge_version": "",
                "houdini_found": houdini_found,
                "executable_name": exe_name,
                "existing_processes": len(running_pids),
                "managed_pid": None,
                "port": resolved_port,
                "can_launch": False,
                "message": (
                    "检测到本机已有正在运行的 Houdini 实例，但尚未连接 Wisp 只读桥。"
                    "为保护你的现有工程，Wisp 不会强行接管；请先保存并关闭已有窗口后再点此一键启动，"
                    "或在旧窗口的 Python Shell 中运行只读桥代码。"
                ),
                "shell_snippet": snippet,
            },
            exe,
        )

    # 4. Not installed / not found
    if not houdini_found:
        return (
            {
                "status": "not_installed",
                "bridge_connected": False,
                "bridge_version": "",
                "houdini_found": False,
                "executable_name": "",
                "existing_processes": 0,
                "managed_pid": None,
                "port": resolved_port,
                "can_launch": False,
                "message": "未在本机检测到 Houdini 可执行程序，请确认已安装 Houdini 或设置 WISP_HOUDINI_EXE 环境变量。",
                "shell_snippet": snippet,
            },
            None,
        )

    # 5. Idle & ready to launch
    return (
        {
            "status": "idle",
            "bridge_connected": False,
            "bridge_version": "",
            "houdini_found": True,
            "executable_name": exe_name,
            "existing_processes": 0,
            "managed_pid": None,
            "port": resolved_port,
            "can_launch": True,
            "message": "已检测到本机 Houdini，可一键启动空白练习场并自动挂载只读桥。",
            "shell_snippet": snippet,
        },
        exe,
    )


def get_houdini_playground_status(port: int | None = None) -> dict[str, Any]:
    """Return current Houdini practice playground and read-only bridge status."""
    resolved_port = get_bridge_port(port)
    with _launch_lock:
        status_dict, _ = _compute_status_locked(resolved_port)
        return status_dict


def launch_houdini_playground(port: int | None = None) -> dict[str, Any]:
    """Launch a clean blank Houdini GUI session with temporary read-only bridge autoload.

    Thread-safe against rapid double clicks and strictly refuses to hijack or
    duplicate an existing unbridged Houdini instance.
    """
    global _managed_pid, _managed_started_at, _managed_port, _managed_pre_pids_empty

    resolved_port = get_bridge_port(port)
    with _launch_lock:
        st, exe = _compute_status_locked(resolved_port)
        cur_status = st["status"]

        if cur_status == "connected":
            return {
                **st,
                "ok": True,
                "launched": False,
                "pid": st.get("managed_pid"),
                "message": "Houdini 练习场只读桥已连接就绪，无需重复启动。",
            }

        if cur_status == "starting":
            return {
                **st,
                "ok": True,
                "launched": False,
                "pid": st.get("managed_pid"),
                "message": "Houdini 练习场正在启动并加载只读桥，请稍候...",
            }

        if cur_status == "existing_unbridged":
            return {
                **st,
                "ok": False,
                "launched": False,
                "pid": None,
                "message": (
                    "检测到本机已有正在运行的 Houdini 实例，但尚未连接 Wisp 只读桥。"
                    "为保护你的现有工程，Wisp 不会强行接管；请先保存并关闭已有窗口后再点此一键启动，"
                    "或在旧窗口的 Python Shell 中运行只读桥代码。"
                ),
            }

        if cur_status == "not_installed" or exe is None:
            return {
                **st,
                "ok": False,
                "launched": False,
                "pid": None,
                "message": "未在本机检测到 Houdini 可执行程序，请确认已安装 Houdini 或设置 WISP_HOUDINI_EXE 环境变量。",
            }

        # Launch a blank Houdini GUI session with subprocess-only HOUDINI_PATH
        launch_env = build_houdini_launch_env(port=resolved_port)
        creationflags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) if sys.platform == "win32" else 0
        popen_kwargs: dict[str, Any] = {
            "env": launch_env,
        }
        if sys.platform == "win32":
            popen_kwargs["creationflags"] = creationflags
        else:
            popen_kwargs["start_new_session"] = True

        try:
            proc = subprocess.Popen([str(exe)], **popen_kwargs)
        except Exception as exc:  # noqa: BLE001
            return {
                **st,
                "ok": False,
                "launched": False,
                "pid": None,
                "message": f"启动 Houdini 练习场失败（{type(exc).__name__}）。",
            }

        _managed_pid = int(proc.pid)
        _managed_started_at = time.monotonic()
        _managed_port = resolved_port
        _managed_pre_pids_empty = st.get("existing_processes", 0) == 0

        return {
            "ok": True,
            "launched": True,
            "status": "starting",
            "pid": int(proc.pid),
            "port": resolved_port,
            "bridge_connected": False,
            "bridge_version": "",
            "houdini_found": True,
            "executable_name": exe.name,
            "existing_processes": 1,
            "managed_pid": int(proc.pid),
            "can_launch": False,
            "shell_snippet": st["shell_snippet"],
            "message": "已启动空白 Houdini 练习场并临时挂载只读桥，等待连接就绪...",
        }
