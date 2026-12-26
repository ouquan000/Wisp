"""Wisp Desktop Workbench (pywebview + lightweight local Bottle server)."""

from __future__ import annotations

import ctypes
import importlib
import os
import re
import socket
from socketserver import ThreadingMixIn
import subprocess
import sys
import threading
import uuid
import webbrowser
from pathlib import Path
from typing import Any
from wsgiref.simple_server import WSGIRequestHandler, WSGIServer, make_server

import bottle
import webview

from config import (
    DEFAULT_MODEL,
    GUIDES_DIR,
    MAGPIE_BASE_URL,
    PREFERRED_BROWSER,
    UI_DIR,
)
from core.guide_store import (
    delete_guide,
    delete_step,
    guide_dir,
    list_guide_frames,
    list_guides,
    load_guide,
    update_step,
)
from core.ingest import ingest_video
from core.planner import plan_guide
from core.profiles import list_profiles
from core.reviewer import review_and_enrich_guide

JOBS: dict[str, dict[str, Any]] = {}
JOBS_LOCK = threading.Lock()

_SENSITIVE_KEY_NAMES = frozenset(
    {"api_key", "apikey", "secret", "secret_key", "access_token", "authorization"}
)
_BEARER_RE = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{4,}")
_SK_TOKEN_RE = re.compile(r"(?i)(?:\bsk-[A-Za-z0-9._-]{6,}|\bwb2api-[A-Za-z0-9._-]{4,})")


def _get_model_settings_module():
    return importlib.import_module("core.model_settings")


def _get_houdini_playground_module():
    return importlib.import_module("bridges.houdini.playground")


def _read_json_payload() -> dict[str, Any]:
    try:
        data = bottle.request.json
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _sanitize_text(text: Any, *secrets: str | None) -> str:
    msg = str(text or "")
    for secret in secrets:
        s = (secret or "").strip()
        if s and s in msg:
            msg = msg.replace(s, "[REDACTED]")
    msg = _BEARER_RE.sub("Bearer [REDACTED]", msg)
    msg = _SK_TOKEN_RE.sub("[REDACTED]", msg)
    return msg


def _sanitize_response(obj: Any, *secrets: str | None) -> Any:
    if isinstance(obj, dict):
        cleaned: dict[str, Any] = {}
        for k, v in obj.items():
            if str(k).lower() in _SENSITIVE_KEY_NAMES:
                continue
            cleaned[k] = _sanitize_response(v, *secrets)
        return cleaned
    if isinstance(obj, list):
        return [_sanitize_response(item, *secrets) for item in obj]
    if isinstance(obj, str):
        return _sanitize_text(obj, *secrets)
    return obj


def _safe_houdini_status() -> dict[str, Any]:
    try:
        mod = _get_houdini_playground_module()
        data = mod.get_houdini_playground_status()
        if isinstance(data, dict):
            return _sanitize_response(data)
    except Exception as exc:
        return {
            "status": "idle",
            "bridge_connected": False,
            "bridge_version": None,
            "houdini_found": False,
            "existing_processes": 0,
            "managed_pid": None,
            "port": None,
            "can_launch": False,
            "message": f"无法获取 Houdini 练习场状态：{_sanitize_text(exc)}",
            "shell_snippet": "",
        }
    return {
        "status": "idle",
        "bridge_connected": False,
        "bridge_version": None,
        "houdini_found": False,
        "existing_processes": [],
        "managed_pid": None,
        "port": None,
        "can_launch": False,
        "message": "尚未检测 Houdini 状态",
        "shell_snippet": "",
    }


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _set_job(job_id: str, **updates: Any) -> None:
    with JOBS_LOCK:
        job = JOBS.setdefault(job_id, {})
        job.update(updates)


def _run_import_job(job_id: str, source: str, profile_id: str, use_cookies: bool) -> None:
    def on_progress(stage: str, pct: int, message: str) -> None:
        _set_job(job_id, status="running", stage=stage, pct=pct, message=message)

    try:
        ingest = ingest_video(
            raw_source=source,
            browser=PREFERRED_BROWSER,
            use_cookies=use_cookies,
            profile_id=profile_id,
            progress_cb=on_progress,
        )
        guide = plan_guide(ingest, profile_id=profile_id, progress_cb=on_progress)
        score = guide.audit.get("score") if isinstance(guide.audit, dict) else None
        score_txt = f" · 质检 {score} 分" if score is not None else ""
        extra = f"（已自动新建 {guide.profile_id} 卡带！）" if ingest.profile_auto_created else ""
        _set_job(
            job_id,
            status="done",
            stage="done",
            pct=100,
            message=f"备课完成！共拆出 {len(guide.steps)} 步{score_txt}{extra}",
            guide_id=guide.id,
            profile_created=ingest.profile_auto_created,
            resolved_profile_id=ingest.resolved_profile_id,
        )
    except Exception as exc:
        _set_job(
            job_id,
            status="error",
            stage="error",
            pct=0,
            error=str(exc),
        )


def _run_review_job(job_id: str, guide_id: str) -> None:
    def on_progress(stage: str, pct: int, message: str) -> None:
        _set_job(job_id, status="running", stage=stage, pct=pct, message=message)

    try:
        guide = load_guide(guide_id)
        on_progress("reviewing", 25, "正在检查标黄步骤与时间空档...")
        reviewed = review_and_enrich_guide(guide, progress_cb=on_progress)
        a = reviewed.audit or {}
        score = a.get("score")
        score_txt = f"{score}/100 分" if score is not None else "完成"
        _set_job(
            job_id,
            status="done",
            stage="done",
            pct=100,
            message=(
                f"双模型复检完成（{score_txt}）：补参数 {a.get('patched_count', 0)} 处 · "
                f"补漏 {a.get('added_count', 0)} 步 · 去重 {a.get('removed_count', 0)} 步"
            ),
            guide_id=reviewed.id,
        )
    except Exception as exc:
        _set_job(
            job_id,
            status="error",
            stage="error",
            pct=0,
            error=str(exc),
        )


def build_http_app() -> bottle.Bottle:
    app = bottle.Bottle()

    @app.get("/")
    def index():
        return bottle.static_file("index.html", root=str(UI_DIR))

    @app.get("/<filename:re:(tokens\\.css|styles\\.css|api\\.js|app\\.js)>")
    def static_assets(filename: str):
        return bottle.static_file(filename, root=str(UI_DIR))

    @app.get("/guide-files/<guide_id>/<filepath:path>")
    def guide_files(guide_id: str, filepath: str):
        root = guide_dir(guide_id)
        return bottle.static_file(filepath, root=str(root))

    @app.get("/api/health")
    def api_health():
        pub: dict[str, Any] = {}
        conn: dict[str, Any] = {}
        try:
            ms = _get_model_settings_module()
            pub = ms.get_public_settings() or {}
            conn = ms.test_connection(timeout=2.5) or {}
        except Exception as exc:
            conn = {
                "ok": False,
                "status": "error",
                "model_count": 0,
                "message": _sanitize_text(exc),
            }

        gateway_status = str(conn.get("status") or "offline")
        magpie_online = gateway_status == "ready"
        model_count = int(conn.get("model_count") or 0)
        base_url = str(pub.get("base_url") or conn.get("base_url") or MAGPIE_BASE_URL)
        has_key = bool(pub.get("has_key", conn.get("has_key", False)))
        storage_mode = str(pub.get("storage_mode") or conn.get("storage_mode") or "none")
        strict_channel_lock = bool(pub.get("strict_channel_lock", True))
        default_model = str(pub.get("planner_model") or DEFAULT_MODEL)
        houdini_status = _safe_houdini_status()

        return _sanitize_response(
            {
                "ok": True,
                "magpie_online": magpie_online,
                "model_count": model_count,
                "default_model": default_model,
                "gateway_status": gateway_status,
                "gateway_message": str(conn.get("message") or ""),
                "base_url": base_url,
                "has_key": has_key,
                "storage_mode": storage_mode,
                "strict_channel_lock": strict_channel_lock,
                "houdini": houdini_status,
            }
        )

    @app.get("/api/model-settings")
    def api_get_model_settings():
        try:
            ms = _get_model_settings_module()
            return _sanitize_response(ms.get_public_settings() or {})
        except Exception as exc:
            bottle.response.status = 400
            return {"error": _sanitize_text(exc)}

    @app.post("/api/model-settings")
    def api_save_model_settings():
        payload = _read_json_payload()
        raw_key = payload.get("api_key") if isinstance(payload.get("api_key"), str) else None
        try:
            ms = _get_model_settings_module()
            saved = ms.save_settings(payload)
            return _sanitize_response(saved or {}, raw_key)
        except Exception as exc:
            bottle.response.status = 400
            return {"error": _sanitize_text(exc, raw_key)}

    @app.post("/api/model-settings/clear-key")
    def api_clear_model_key():
        payload = _read_json_payload()
        base_url = payload.get("base_url")
        if base_url is not None:
            base_url = str(base_url).strip() or None
        try:
            ms = _get_model_settings_module()
            result = ms.clear_api_key(base_url)
            return _sanitize_response(result or {})
        except Exception as exc:
            bottle.response.status = 400
            return {"error": _sanitize_text(exc)}

    @app.post("/api/model-settings/test")
    def api_test_model_connection():
        payload = _read_json_payload()
        base_url = payload.get("base_url")
        api_key = payload.get("api_key") if isinstance(payload.get("api_key"), str) else None
        model = payload.get("model")
        try:
            timeout = float(payload.get("timeout", 4.0) or 4.0)
        except Exception:
            timeout = 4.0
        try:
            ms = _get_model_settings_module()
            result = ms.test_connection(
                base_url=base_url,
                api_key=api_key,
                model=model,
                timeout=timeout,
            )
            return _sanitize_response(result or {}, api_key)
        except Exception as exc:
            return _sanitize_response(
                {
                    "ok": False,
                    "status": "error",
                    "http_status": None,
                    "models": [],
                    "model_count": 0,
                    "base_url": str(base_url or ""),
                    "has_key": False,
                    "storage_mode": "none",
                    "message": _sanitize_text(exc, api_key),
                },
                api_key,
            )

    @app.get("/api/houdini/status")
    def api_houdini_status():
        return _safe_houdini_status()

    @app.post("/api/houdini/launch-playground")
    def api_launch_houdini_playground():
        try:
            pg = _get_houdini_playground_module()
            result = pg.launch_houdini_playground()
            if isinstance(result, dict):
                return _sanitize_response(result)
            return {
                "ok": False,
                "launched": False,
                "status": "error",
                "message": "练习场启动接口返回格式异常",
            }
        except Exception as exc:
            return {
                "ok": False,
                "launched": False,
                "status": "error",
                "message": f"启动 Houdini 练习场失败：{_sanitize_text(exc)}",
            }

    @app.get("/api/profiles")
    def api_profiles():
        return {"profiles": list_profiles()}

    @app.get("/api/guides")
    def api_guides():
        return {"guides": list_guides()}

    @app.get("/api/guides/<guide_id>")
    def api_get_guide(guide_id: str):
        try:
            return load_guide(guide_id).to_dict()
        except FileNotFoundError as exc:
            bottle.response.status = 404
            return {"error": str(exc)}

    @app.delete("/api/guides/<guide_id>")
    def api_delete_guide(guide_id: str):
        deleted = delete_guide(guide_id)
        if not deleted:
            bottle.response.status = 404
            return {"error": "攻略不存在"}
        return {"deleted": True}

    @app.route("/api/guides/<guide_id>/steps/<step_index:int>", method="PATCH")
    def api_update_step(guide_id: str, step_index: int):
        payload = bottle.request.json or {}
        try:
            updated = update_step(guide_id, step_index, payload)
            return updated.to_dict()
        except (FileNotFoundError, KeyError) as exc:
            bottle.response.status = 404
            return {"error": str(exc)}

    @app.delete("/api/guides/<guide_id>/steps/<step_index:int>")
    def api_delete_step(guide_id: str, step_index: int):
        try:
            updated = delete_step(guide_id, step_index)
            return updated.to_dict()
        except (FileNotFoundError, KeyError) as exc:
            bottle.response.status = 404
            return {"error": str(exc)}

    @app.get("/api/guides/<guide_id>/frames")
    def api_guide_frames(guide_id: str):
        return {"frames": list_guide_frames(guide_id)}

    @app.post("/api/guides/<guide_id>/launch-wisp")
    def api_launch_wisp(guide_id: str):
        payload = bottle.request.json or {}
        try:
            start_step = max(1, int(payload.get("step", 1) or 1))
        except Exception:
            start_step = 1
        try:
            load_guide(guide_id)
        except FileNotFoundError as exc:
            bottle.response.status = 404
            return {"error": str(exc)}

        # Launch overlay in a clean detached pythonw process so it never blocks the workbench
        py_exe = Path(sys.executable)
        if sys.platform == "win32":
            pyw = py_exe.with_name("pythonw.exe")
            launcher = str(pyw if pyw.exists() else py_exe)
            creationflags = subprocess.CREATE_NO_WINDOW
        else:
            launcher = str(py_exe)
            creationflags = 0

        root_dir = Path(__file__).resolve().parent
        subprocess.Popen(
            [launcher, "-m", "overlay.runner", guide_id, "--step", str(start_step)],
            cwd=str(root_dir),
            creationflags=creationflags,
        )
        return {"launched": True, "guide_id": guide_id, "step": start_step}

    @app.post("/api/guides/<guide_id>/review")
    def api_review_guide(guide_id: str):
        try:
            load_guide(guide_id)
        except FileNotFoundError as exc:
            bottle.response.status = 404
            return {"error": str(exc)}
        job_id = uuid.uuid4().hex[:12]
        _set_job(job_id, status="running", stage="reviewing", pct=10, message="正在唤醒二号质检官...")
        t = threading.Thread(target=_run_review_job, args=(job_id, guide_id), daemon=True)
        t.start()
        return {"job_id": job_id}

    @app.post("/api/import")
    def api_import():
        payload = bottle.request.json or {}
        source = str(payload.get("source", "")).strip()
        if not source:
            bottle.response.status = 400
            return {"error": "请输入 B 站 / YouTube 链接、BV 号或本地视频路径。"}
        profile_id = str(payload.get("profile_id", "auto")).strip() or "auto"
        use_cookies = bool(payload.get("use_cookies", True))

        job_id = uuid.uuid4().hex[:12]
        _set_job(job_id, status="running", stage="queued", pct=4, message="任务已创建...")
        t = threading.Thread(
            target=_run_import_job,
            args=(job_id, source, profile_id, use_cookies),
            daemon=True,
        )
        t.start()
        return {"job_id": job_id}

    @app.get("/api/jobs/<job_id>")
    def api_job_status(job_id: str):
        with JOBS_LOCK:
            job = JOBS.get(job_id)
        if not job:
            bottle.response.status = 404
            return {"error": "任务不存在"}
        return job

    @app.post("/api/open-folder")
    def api_open_folder():
        gid = (bottle.request.query.get("guide_id") or "").strip()
        target = guide_dir(gid) if gid else GUIDES_DIR
        target.mkdir(parents=True, exist_ok=True)
        if sys.platform == "win32":
            os.startfile(str(target))
        return {"opened": str(target)}

    @app.post("/api/open-url")
    def api_open_url():
        payload = bottle.request.json or {}
        url = str(payload.get("url", "")).strip()
        if url.startswith(("http://", "https://")):
            webbrowser.open(url)
            return {"opened": url}
        if url and Path(url).exists() and sys.platform == "win32":
            os.startfile(url)
            return {"opened": url}
        bottle.response.status = 400
        return {"error": "无效的链接或文件路径"}

    return app


class NativeBridge:
    """Minimal native OS actions exposed to pywebview."""

    def __init__(self) -> None:
        self._window: webview.Window | None = None

    def attach(self, window: webview.Window) -> None:
        self._window = window

    def pick_video_file(self) -> str | None:
        if not self._window:
            return None
        result = self._window.create_file_dialog(
            webview.FileDialog.OPEN,
            allow_multiple=False,
            file_types=("视频文件 (*.mp4;*.mkv;*.mov;*.webm;*.flv)", "所有文件 (*.*)"),
        )
        if result and len(result) > 0:
            return str(result[0])
        return None


def _ensure_stdio() -> None:
    """Prevent crashes when launched via pythonw.exe without a console."""
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")


_IGNORED_WINDOW_CLASS_PREFIXES = (
    "windows.internal.shell.",
    "chrome_widgetwin_",
    "mozillawindowclass",
    "applicationframewindow",
)


def _get_process_image_name(pid: int) -> str:
    """Return lowercase executable basename for a Windows PID, or empty string."""
    if sys.platform != "win32" or pid <= 0:
        return ""
    try:
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.QueryFullProcessImageNameW.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            wintypes.LPWSTR,
            ctypes.POINTER(wintypes.DWORD),
        ]
        kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL

        # PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        handle = kernel32.OpenProcess(0x1000, False, pid)
        if not handle:
            return ""
        try:
            size = wintypes.DWORD(1024)
            buf = ctypes.create_unicode_buffer(size.value)
            if not kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
                return ""
            return Path(buf.value).name.lower()
        finally:
            kernel32.CloseHandle(handle)
    except Exception:
        return ""


def _is_wisp_window_candidate(
    *,
    title: str,
    window_title: str,
    class_name: str,
    pid: int,
    current_pid: int,
    process_name: str,
    own_process_only: bool,
) -> bool:
    """Validate that a matched HWND actually belongs to Wisp instead of shell/browser proxies."""
    if title != window_title:
        return False
    cls_lower = (class_name or "").strip().lower()
    if any(cls_lower.startswith(prefix) for prefix in _IGNORED_WINDOW_CLASS_PREFIXES):
        return False
    if pid <= 0:
        return False
    if own_process_only:
        return pid == current_pid
    if pid == current_pid:
        return False
    exe_lower = (process_name or "").strip().lower()
    allowed_exes = {"python.exe", "pythonw.exe", Path(sys.executable).name.lower()}
    return exe_lower in allowed_exes


def _find_wisp_window(window_title: str, *, own_process_only: bool = False) -> int:
    """Find a real Wisp desktop window HWND, ignoring browser/shell tab proxy windows."""
    if sys.platform != "win32":
        return 0
    try:
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        current_pid = os.getpid()
        found_hwnd = 0

        @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        def _enum_cb(hwnd: int, _lparam: int) -> bool:
            nonlocal found_hwnd
            length = user32.GetWindowTextLengthW(hwnd)
            if length <= 0:
                return True
            title_buf = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, title_buf, length + 1)
            if title_buf.value != window_title:
                return True

            cls_buf = ctypes.create_unicode_buffer(256)
            user32.GetClassNameW(hwnd, cls_buf, 256)
            pid = wintypes.DWORD(0)
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            proc_name = "" if own_process_only else _get_process_image_name(int(pid.value))
            if _is_wisp_window_candidate(
                title=title_buf.value,
                window_title=window_title,
                class_name=cls_buf.value,
                pid=int(pid.value),
                current_pid=current_pid,
                process_name=proc_name,
                own_process_only=own_process_only,
            ):
                found_hwnd = int(hwnd)
                return False
            return True

        user32.EnumWindows(_enum_cb, 0)
        return found_hwnd
    except Exception:
        return 0


def _focus_existing_window(window_title: str) -> bool:
    """If Wisp is already running, restore and bring its window to front."""
    if sys.platform != "win32":
        return False
    try:
        user32 = ctypes.windll.user32
        hwnd = _find_wisp_window(window_title, own_process_only=False)
        if not hwnd:
            return False
        user32.ShowWindow(hwnd, 9)  # SW_RESTORE
        user32.ShowWindow(hwnd, 5)  # SW_SHOW
        user32.SetForegroundWindow(hwnd)
        return True
    except Exception:
        return False


def _apply_windows_chrome(window_title: str) -> None:
    """Apply dark title bar, Wisp window icon, and ensure visibility on Windows 11."""
    if sys.platform != "win32":
        return
    try:
        user32 = ctypes.windll.user32
        dwmapi = ctypes.windll.dwmapi
        hwnd = _find_wisp_window(window_title, own_process_only=True)
        if not hwnd:
            return
        if not user32.IsWindowVisible(hwnd):
            user32.ShowWindow(hwnd, 5)  # SW_SHOW
        value = ctypes.c_int(1)
        # DWMWA_USE_IMMERSIVE_DARK_MODE = 20
        dwmapi.DwmSetWindowAttribute(hwnd, 20, ctypes.byref(value), ctypes.sizeof(value))

        ico_path = Path(__file__).resolve().parent / "assets" / "wisp.ico"
        if ico_path.exists():
            # IMAGE_ICON = 1, LR_LOADFROMFILE = 0x10
            hicon_big = user32.LoadImageW(None, str(ico_path), 1, 32, 32, 0x10)
            hicon_sm = user32.LoadImageW(None, str(ico_path), 1, 16, 16, 0x10)
            if hicon_big:
                user32.SendMessageW(hwnd, 0x0080, 1, hicon_big)  # WM_SETICON ICON_BIG
            if hicon_sm:
                user32.SendMessageW(hwnd, 0x0080, 0, hicon_sm)  # WM_SETICON ICON_SMALL
    except Exception:
        pass


class _QuietWSGIHandler(WSGIRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return


class _ThreadingWSGIServer(ThreadingMixIn, WSGIServer):
    daemon_threads = True


def _serve_http(http_app: bottle.Bottle, host: str, port: int) -> None:
    httpd = make_server(
        host,
        port,
        http_app,
        server_class=_ThreadingWSGIServer,
        handler_class=_QuietWSGIHandler,
    )
    httpd.serve_forever()


def main() -> None:
    _ensure_stdio()
    title = "Wisp · 教程备课工作台"
    if _focus_existing_window(title):
        return
    GUIDES_DIR.mkdir(parents=True, exist_ok=True)
    port = _find_free_port()
    http_app = build_http_app()

    server_thread = threading.Thread(
        target=_serve_http,
        args=(http_app, "127.0.0.1", port),
        daemon=True,
    )
    server_thread.start()

    bridge = NativeBridge()
    window = webview.create_window(
        title=title,
        url=f"http://127.0.0.1:{port}/",
        js_api=bridge,
        width=1260,
        height=820,
        min_size=(920, 620),
        background_color="#121418",
    )
    bridge.attach(window)

    def on_shown() -> None:
        _apply_windows_chrome(title)

    window.events.shown += on_shown
    webview.start(debug=False)


if __name__ == "__main__":
    main()
