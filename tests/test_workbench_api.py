"""Unit tests for Wisp Workbench HTTP API and frontend contract."""

from __future__ import annotations

import io
import json
import re
import shutil
import subprocess
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

import app as app_mod  # noqa: E402


def _wsgi_request(
    wsgi_app,
    method: str,
    path: str,
    body: dict | None = None,
    query: str = "",
) -> tuple[int, dict, str]:
    raw_body = json.dumps(body).encode("utf-8") if body is not None else b""
    environ = {
        "REQUEST_METHOD": method.upper(),
        "PATH_INFO": path,
        "QUERY_STRING": query,
        "SERVER_NAME": "127.0.0.1",
        "SERVER_PORT": "8000",
        "SERVER_PROTOCOL": "HTTP/1.1",
        "wsgi.version": (1, 0),
        "wsgi.url_scheme": "http",
        "wsgi.input": io.BytesIO(raw_body),
        "wsgi.errors": io.StringIO(),
        "wsgi.multithread": False,
        "wsgi.multiprocess": False,
        "wsgi.run_once": False,
        "CONTENT_LENGTH": str(len(raw_body)),
    }
    if body is not None:
        environ["CONTENT_TYPE"] = "application/json"

    captured: dict[str, object] = {}

    def start_response(status: str, headers: list[tuple[str, str]], exc_info=None):
        captured["status"] = int(status.split(" ", 1)[0])
        captured["headers"] = dict(headers)

    chunks = list(wsgi_app(environ, start_response))
    text = b"".join(chunks).decode("utf-8", errors="replace")
    try:
        parsed = json.loads(text) if text else {}
    except Exception:
        parsed = {}
    return int(captured["status"]), parsed, text


def _make_fake_model_settings(state: dict | None = None):
    mod = types.SimpleNamespace()
    store = {
        "base_url": "http://127.0.0.1:3425/v1",
        "has_key": False,
        "storage_mode": "none",
        "planner_model": "wb-panel/cn:deepseek-v4.1-flash",
        "reviewer_model": "wb-panel/cn:kimi-k3.1-pro",
        "advisor_model": "wb-panel/cn:glm-5.3-flash",
        "auto_profile_model": "wb-panel/cn:glm-5.3-flash",
        "strict_channel_lock": True,
        "saved_keys": {},
        "test_result": {
            "ok": True,
            "status": "ready",
            "http_status": 200,
            "models": [
                "wb-panel/cn:deepseek-v4.1-flash",
                "wb-panel/cn:kimi-k3.1-pro",
                "wb-panel/cn:glm-5.3-flash",
            ],
            "model_count": 3,
            "base_url": "http://127.0.0.1:3425/v1",
            "has_key": False,
            "storage_mode": "none",
            "message": "网关已就绪",
        },
        "last_test_call": None,
        "last_clear_url": None,
    }
    if state:
        store.update(state)

    def get_public_settings():
        return {
            "base_url": store["base_url"],
            "has_key": store["has_key"],
            "storage_mode": store["storage_mode"],
            "planner_model": store["planner_model"],
            "reviewer_model": store["reviewer_model"],
            "advisor_model": store["advisor_model"],
            "auto_profile_model": store["auto_profile_model"],
            "strict_channel_lock": store["strict_channel_lock"],
        }

    def save_settings(payload: dict):
        if payload.get("force_error"):
            raise ValueError(f"保存失败：非法 key={payload.get('api_key', '')}")
        base_url = str(payload.get("base_url") or store["base_url"]).strip()
        store["base_url"] = base_url
        for field in (
            "planner_model",
            "reviewer_model",
            "advisor_model",
            "auto_profile_model",
        ):
            if field in payload and payload[field] is not None:
                store[field] = str(payload[field]).strip()
        if "strict_channel_lock" in payload:
            store["strict_channel_lock"] = bool(payload["strict_channel_lock"])
        if payload.get("clear_key"):
            store["saved_keys"].pop(base_url, None)
            store["has_key"] = False
            store["storage_mode"] = "none"
        elif payload.get("api_key"):
            store["saved_keys"][base_url] = payload["api_key"]
            store["has_key"] = True
            store["storage_mode"] = "keyring"
        pub = get_public_settings()
        if payload.get("simulate_leak"):
            pub["api_key"] = payload.get("api_key")
            pub["note"] = f"Bearer {payload.get('api_key')}"
        return pub

    def clear_api_key(base_url: str | None = None):
        store["last_clear_url"] = base_url
        target = base_url or store["base_url"]
        store["saved_keys"].pop(target, None)
        if target == store["base_url"]:
            store["has_key"] = False
            store["storage_mode"] = "none"
        return get_public_settings()

    def test_connection(base_url=None, api_key=None, model=None, timeout=4.0):
        store["last_test_call"] = {
            "base_url": base_url,
            "api_key": api_key,
            "model": model,
            "timeout": timeout,
        }
        if store.get("test_exception"):
            raise RuntimeError(f"连接错误 Bearer {api_key or ''}")
        res = dict(store["test_result"])
        if base_url:
            res["base_url"] = base_url
        if store.get("test_simulate_leak") and api_key:
            res["api_key"] = api_key
            res["message"] = f"鉴权失败: {api_key}"
        return res

    mod.get_public_settings = get_public_settings
    mod.save_settings = save_settings
    mod.clear_api_key = clear_api_key
    mod.test_connection = test_connection
    mod._store = store
    return mod


def _make_fake_houdini_playground(status_payload: dict | None = None, launch_payload: dict | None = None):
    mod = types.SimpleNamespace()
    default_status = {
        "status": "idle",
        "bridge_connected": False,
        "bridge_version": "",
        "houdini_found": True,
        "existing_processes": 0,
        "managed_pid": None,
        "port": 18811,
        "can_launch": True,
        "message": "可一键启动空白 Houdini 练习场",
        "shell_snippet": "import wisp_bridge; wisp_bridge.start(18811)",
    }
    if status_payload:
        default_status.update(status_payload)

    default_launch = {
        "ok": True,
        "launched": True,
        "status": "starting",
        "message": "正在启动空白 Houdini 并挂载只读桥...",
        "pid": 43210,
        "port": 18811,
    }
    if launch_payload:
        default_launch.update(launch_payload)

    mod.get_houdini_playground_status = lambda: dict(default_status)
    mod.launch_houdini_playground = lambda: dict(default_launch)
    return mod


class TestWorkbenchApi(unittest.TestCase):
    def setUp(self) -> None:
        self.wsgi = app_mod.build_http_app()

    def test_model_settings_full_flow_and_no_plaintext_key_leak(self) -> None:
        fake_ms = _make_fake_model_settings()
        secret_key = "sk-super-secret-wisp-9988776655"

        with patch.object(app_mod, "_get_model_settings_module", return_value=fake_ms):
            # 1. GET /api/model-settings
            code, data, raw = _wsgi_request(self.wsgi, "GET", "/api/model-settings")
            self.assertEqual(code, 200)
            self.assertEqual(data["base_url"], "http://127.0.0.1:3425/v1")
            self.assertFalse(data["has_key"])
            self.assertTrue(data["strict_channel_lock"])
            self.assertNotIn("api_key", data)

            # 2. POST /api/model-settings with simulated backend leak -> must be sanitized
            code, data, raw = _wsgi_request(
                self.wsgi,
                "POST",
                "/api/model-settings",
                {
                    "base_url": "http://127.0.0.1:8789/v1",
                    "api_key": secret_key,
                    "planner_model": "wb-panel/cn:deepseek-v4.1-flash",
                    "reviewer_model": "wb-panel/cn:kimi-k3.1-pro",
                    "advisor_model": "wb-panel/cn:glm-5.3-flash",
                    "strict_channel_lock": True,
                    "simulate_leak": True,
                },
            )
            self.assertEqual(code, 200)
            self.assertEqual(data["base_url"], "http://127.0.0.1:8789/v1")
            self.assertTrue(data["has_key"])
            self.assertEqual(data["storage_mode"], "keyring")
            self.assertNotIn("api_key", data)
            self.assertNotIn(secret_key, raw)

            # 3. POST /api/model-settings error branch -> 400 and secret redacted
            code, err_data, err_raw = _wsgi_request(
                self.wsgi,
                "POST",
                "/api/model-settings",
                {
                    "base_url": "http://127.0.0.1:8789/v1",
                    "api_key": secret_key,
                    "force_error": True,
                },
            )
            self.assertEqual(code, 400)
            self.assertIn("error", err_data)
            self.assertNotIn(secret_key, err_raw)
            self.assertIn("[REDACTED]", err_data["error"])

            # 4. POST /api/model-settings/clear-key
            code, cleared, _ = _wsgi_request(
                self.wsgi,
                "POST",
                "/api/model-settings/clear-key",
                {"base_url": "http://127.0.0.1:8789/v1"},
            )
            self.assertEqual(code, 200)
            self.assertFalse(cleared["has_key"])
            self.assertEqual(cleared["storage_mode"], "none")
            self.assertEqual(fake_ms._store["last_clear_url"], "http://127.0.0.1:8789/v1")

    def test_model_connection_test_statuses_and_redaction(self) -> None:
        secret_key = "sk-test-token-1234567890"
        for status, http_status, ok in (
            ("ready", 200, True),
            ("auth_required", 401, False),
            ("offline", None, False),
            ("error", 502, False),
        ):
            fake_ms = _make_fake_model_settings(
                {
                    "test_result": {
                        "ok": ok,
                        "status": status,
                        "http_status": http_status,
                        "models": ["m1", "m2"] if ok else [],
                        "model_count": 2 if ok else 0,
                        "base_url": "http://127.0.0.1:8789/v1",
                        "has_key": ok,
                        "storage_mode": "keyring" if ok else "none",
                        "message": f"status={status}",
                    },
                    "test_simulate_leak": True,
                }
            )
            with patch.object(app_mod, "_get_model_settings_module", return_value=fake_ms):
                code, data, raw = _wsgi_request(
                    self.wsgi,
                    "POST",
                    "/api/model-settings/test",
                    {
                        "base_url": "http://127.0.0.1:8789/v1",
                        "api_key": secret_key,
                        "model": "m1",
                    },
                )
                self.assertEqual(code, 200)
                self.assertEqual(data["status"], status)
                self.assertEqual(data["ok"], ok)
                self.assertNotIn("api_key", data)
                self.assertNotIn(secret_key, raw)

        # Exception path must return structured JSON without 500 or plaintext key
        fake_err_ms = _make_fake_model_settings({"test_exception": True})
        with patch.object(app_mod, "_get_model_settings_module", return_value=fake_err_ms):
            code, data, raw = _wsgi_request(
                self.wsgi,
                "POST",
                "/api/model-settings/test",
                {"base_url": "http://127.0.0.1:8789/v1", "api_key": secret_key},
            )
            self.assertEqual(code, 200)
            self.assertFalse(data["ok"])
            self.assertEqual(data["status"], "error")
            self.assertNotIn(secret_key, raw)

    def test_houdini_status_and_launch_contracts(self) -> None:
        scenarios = [
            (
                "idle",
                {"status": "idle", "bridge_connected": False, "houdini_found": True, "can_launch": True},
                {"ok": True, "launched": True, "status": "starting", "pid": 1122, "port": 18811, "message": "启动中"},
            ),
            (
                "connected",
                {
                    "status": "connected",
                    "bridge_connected": True,
                    "bridge_version": "22.0.1",
                    "houdini_found": True,
                    "can_launch": False,
                },
                {"ok": True, "launched": False, "status": "connected", "message": "已连接"},
            ),
            (
                "existing_unbridged",
                {
                    "status": "existing_unbridged",
                    "bridge_connected": False,
                    "houdini_found": True,
                    "existing_processes": [{"pid": 9001, "name": "houdinifx.exe"}],
                    "can_launch": False,
                    "shell_snippet": "import wisp_bridge; wisp_bridge.start(18811)",
                },
                {"ok": False, "launched": False, "status": "existing_unbridged", "message": "检测到已有窗口"},
            ),
            (
                "not_installed",
                {
                    "status": "not_installed",
                    "bridge_connected": False,
                    "houdini_found": False,
                    "can_launch": False,
                },
                {"ok": False, "launched": False, "status": "not_installed", "message": "未安装 Houdini"},
            ),
        ]

        for expected_status, status_cfg, launch_cfg in scenarios:
            fake_pg = _make_fake_houdini_playground(status_cfg, launch_cfg)
            with patch.object(app_mod, "_get_houdini_playground_module", return_value=fake_pg):
                code, st, _ = _wsgi_request(self.wsgi, "GET", "/api/houdini/status")
                self.assertEqual(code, 200)
                self.assertEqual(st["status"], expected_status)
                for key in (
                    "status",
                    "bridge_connected",
                    "bridge_version",
                    "houdini_found",
                    "existing_processes",
                    "managed_pid",
                    "port",
                    "can_launch",
                    "message",
                    "shell_snippet",
                ):
                    self.assertIn(key, st)

                code, launched, _ = _wsgi_request(self.wsgi, "POST", "/api/houdini/launch-playground", {})
                self.assertEqual(code, 200)
                self.assertEqual(launched["ok"], launch_cfg["ok"])
                self.assertEqual(launched["launched"], launch_cfg["launched"])
                self.assertEqual(launched["status"], launch_cfg["status"])

        # Launch unexpected exception must still return JSON (not 500 traceback)
        broken_pg = types.SimpleNamespace(
            get_houdini_playground_status=lambda: (_ for _ in ()).throw(RuntimeError("boom")),
            launch_houdini_playground=lambda: (_ for _ in ()).throw(RuntimeError("launch boom")),
        )
        with patch.object(app_mod, "_get_houdini_playground_module", return_value=broken_pg):
            code, res, _ = _wsgi_request(self.wsgi, "POST", "/api/houdini/launch-playground", {})
            self.assertEqual(code, 200)
            self.assertFalse(res["ok"])
            self.assertFalse(res["launched"])
            self.assertEqual(res["status"], "error")

    def test_health_aggregates_model_and_houdini(self) -> None:
        fake_ms = _make_fake_model_settings(
            {
                "base_url": "http://127.0.0.1:8789/v1",
                "has_key": False,
                "storage_mode": "none",
                "strict_channel_lock": True,
                "test_result": {
                    "ok": False,
                    "status": "auth_required",
                    "http_status": 401,
                    "models": [],
                    "model_count": 0,
                    "base_url": "http://127.0.0.1:8789/v1",
                    "has_key": False,
                    "storage_mode": "none",
                    "message": "需要授权 Key",
                },
            }
        )
        fake_pg = _make_fake_houdini_playground(
            {
                "status": "connected",
                "bridge_connected": True,
                "bridge_version": "22.0",
            }
        )

        with (
            patch.object(app_mod, "_get_model_settings_module", return_value=fake_ms),
            patch.object(app_mod, "_get_houdini_playground_module", return_value=fake_pg),
        ):
            code, health, _ = _wsgi_request(self.wsgi, "GET", "/api/health")
            self.assertEqual(code, 200)
            self.assertTrue(health["ok"])
            self.assertFalse(health["magpie_online"])
            self.assertEqual(health["gateway_status"], "auth_required")
            self.assertEqual(health["gateway_message"], "需要授权 Key")
            self.assertEqual(health["base_url"], "http://127.0.0.1:8789/v1")
            self.assertFalse(health["has_key"])
            self.assertEqual(health["storage_mode"], "none")
            self.assertTrue(health["strict_channel_lock"])
            self.assertEqual(health["default_model"], "wb-panel/cn:deepseek-v4.1-flash")
            self.assertEqual(health["houdini"]["status"], "connected")
            self.assertEqual(health["houdini"]["bridge_version"], "22.0")
            self.assertEqual(fake_ms._store["last_test_call"]["timeout"], 2.5)

    def test_frontend_dom_ids_api_contract_and_js_syntax(self) -> None:
        html = (ROOT_DIR / "ui" / "index.html").read_text(encoding="utf-8")
        api_js = (ROOT_DIR / "ui" / "api.js").read_text(encoding="utf-8")
        app_js = (ROOT_DIR / "ui" / "app.js").read_text(encoding="utf-8")

        # Version bump and link hint
        self.assertIn("v0.3.0", html)
        self.assertIn("YouTube", html)

        # Never persist secrets in browser storage
        self.assertNotIn("localStorage", app_js)
        self.assertNotIn("sessionStorage", app_js)
        self.assertNotIn("localStorage", api_js)

        # Every $("id") reference in app.js must exist in index.html
        html_ids = set(re.findall(r'\bid="([^"]+)"', html))
        app_id_refs = set(re.findall(r'\$\("([^"]+)"\)', app_js))
        missing_ids = sorted(app_id_refs - html_ids)
        self.assertEqual(missing_ids, [], f"Missing DOM IDs in index.html: {missing_ids}")

        # Required new DOM IDs exist
        for required_id in (
            "gateway-status",
            "model-settings-modal",
            "ms-base-url",
            "ms-api-key",
            "btn-ms-clear-key",
            "ms-storage-badge",
            "ms-key-hint",
            "btn-ms-test",
            "ms-test-result",
            "ms-planner-model",
            "ms-reviewer-model",
            "ms-advisor-model",
            "ms-strict-lock",
            "btn-ms-save",
            "btn-ms-cancel",
            "houdini-card",
            "houdini-status-dot",
            "houdini-status-text",
            "btn-houdini-playground",
            "houdini-unbridged-box",
            "btn-copy-houdini-snippet",
        ):
            self.assertIn(required_id, html_ids, f"Required DOM ID missing: {required_id}")

        # Every window.wispApi.<fn> used in app.js must be defined in api.js
        api_methods = set(re.findall(r"^\s{4}([A-Za-z0-9_]+)\s*:", api_js, flags=re.MULTILINE))
        app_api_calls = set(re.findall(r"window\.wispApi\.([A-Za-z0-9_]+)", app_js))
        missing_methods = sorted(app_api_calls - api_methods)
        self.assertEqual(missing_methods, [], f"Missing wispApi methods in api.js: {missing_methods}")

        for required_api in (
            "getModelSettings",
            "saveModelSettings",
            "clearModelKey",
            "testModelConnection",
            "getHoudiniStatus",
            "launchHoudiniPlayground",
        ):
            self.assertIn(required_api, api_methods)

        # Verify JS syntax with node --check when available
        node_bin = shutil.which("node")
        if node_bin:
            for js_file in (ROOT_DIR / "ui" / "api.js", ROOT_DIR / "ui" / "app.js"):
                proc = subprocess.run(
                    [node_bin, "--check", str(js_file)],
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(
                    proc.returncode,
                    0,
                    f"node --check failed for {js_file.name}: {proc.stderr}",
                )

    def test_single_instance_window_filter_ignores_shell_tab_proxy(self) -> None:
        title = "Wisp · 教程备课工作台"
        # Windows 11 Explorer/Edge Alt+Tab proxy window must never block Wisp launch
        self.assertFalse(
            app_mod._is_wisp_window_candidate(
                title=title,
                window_title=title,
                class_name="Windows.Internal.Shell.TabProxyWindow",
                pid=34540,
                current_pid=99999,
                process_name="explorer.exe",
                own_process_only=False,
            )
        )
        # Browser window with the same page title must also be ignored
        self.assertFalse(
            app_mod._is_wisp_window_candidate(
                title=title,
                window_title=title,
                class_name="Chrome_WidgetWin_1",
                pid=22222,
                current_pid=99999,
                process_name="msedge.exe",
                own_process_only=False,
            )
        )
        # Real existing Wisp pythonw instance should be focused
        self.assertTrue(
            app_mod._is_wisp_window_candidate(
                title=title,
                window_title=title,
                class_name="WindowsForms10.Window.8.app.0.141b42a_r8_ad1",
                pid=12345,
                current_pid=99999,
                process_name="pythonw.exe",
                own_process_only=False,
            )
        )
        # Chrome styling should strictly target our own process HWND
        self.assertTrue(
            app_mod._is_wisp_window_candidate(
                title=title,
                window_title=title,
                class_name="WindowsForms10.Window.8.app.0.141b42a_r8_ad1",
                pid=99999,
                current_pid=99999,
                process_name="",
                own_process_only=True,
            )
        )
        self.assertFalse(
            app_mod._is_wisp_window_candidate(
                title=title,
                window_title=title,
                class_name="WindowsForms10.Window.8.app.0.141b42a_r8_ad1",
                pid=12345,
                current_pid=99999,
                process_name="pythonw.exe",
                own_process_only=True,
            )
        )


if __name__ == "__main__":
    unittest.main()
