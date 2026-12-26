"""Unit tests for core.model_settings and unified AI client wiring."""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import socket
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

from PIL import Image

import config
import core.guide_store as guide_store
from core.ingest import ExtractedFrame, IngestResult
import core.model_settings as ms
from core.models import Guide, GuideStep
import core.planner as planner
import core.profile_auto as profile_auto
import core.reviewer as reviewer
from core.step_checker import check_step
from core.tutor_advisor import explain_check_result


def _find_unused_local_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class _MockGatewayServer:
    """Lightweight local OpenAI-compatible HTTP mock server for deterministic tests."""

    def __init__(self) -> None:
        self.expected_key: str = ""
        self.mode: str = "ready"  # ready | auth_required | error_500 | chat_ok | chat_500 | chat_401
        self.models: list[str] = ["wb-panel/cn:deepseek-v4.1-flash", "wb-panel/cn:kimi-k3.1-pro"]
        self.chat_response_content: str = "{}"
        self.received_requests: list[dict] = []
        self._lock = threading.Lock()

        parent = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args) -> None:  # noqa: A002
                return

            def _record(self, body_json: dict | None = None) -> None:
                with parent._lock:
                    parent.received_requests.append(
                        {
                            "method": self.command,
                            "path": self.path,
                            "authorization": self.headers.get("Authorization"),
                            "body": body_json,
                        }
                    )

            def _send_json(self, code: int, payload: dict) -> None:
                raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self) -> None:  # noqa: N802
                self._record()
                auth = self.headers.get("Authorization") or ""
                if parent.mode == "error_500":
                    leaked_detail = (
                        f"internal failure echoing header {auth} and sk-fakeleak987654321 "
                        f"and wb2api-fakeleak0001"
                    )
                    self._send_json(500, {"error": leaked_detail})
                    return

                if parent.expected_key:
                    if auth != f"Bearer {parent.expected_key}":
                        self._send_json(401, {"error": "unauthorized"})
                        return
                elif parent.mode == "auth_required":
                    self._send_json(401, {"error": "auth required"})
                    return

                self._send_json(
                    200,
                    {"object": "list", "data": [{"id": m} for m in parent.models]},
                )

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(length) if length > 0 else b"{}"
                try:
                    body = json.loads(raw.decode("utf-8"))
                except Exception:
                    body = {}
                self._record(body)

                auth = self.headers.get("Authorization") or ""
                if parent.mode == "chat_401" or (
                    parent.expected_key and auth != f"Bearer {parent.expected_key}"
                ):
                    self._send_json(401, {"error": "invalid api key"})
                    return

                if parent.mode == "chat_500":
                    self._send_json(
                        500,
                        {"error": f"upstream crash with {auth} and wb2api-crashleak7777"},
                    )
                    return

                self._send_json(
                    200,
                    {
                        "id": "chatcmpl-test",
                        "choices": [
                            {
                                "index": 0,
                                "message": {"role": "assistant", "content": parent.chat_response_content},
                            }
                        ],
                    },
                )

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._server.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}/v1"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2.0)


class TestModelSettingsAndWiring(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_work = Path(self._tmp.name)
        self._work_patch = patch.object(config, "WORK_DIR", self.tmp_work)
        self._work_patch.start()
        self._cleanup_urls: set[str] = set()
        ms._SESSION_KEYS.clear()

    def tearDown(self) -> None:
        for url in list(self._cleanup_urls):
            try:
                ms.clear_api_key(url)
            except Exception:
                pass
        ms._SESSION_KEYS.clear()
        self._work_patch.stop()
        self._tmp.cleanup()

    def _track_url(self, url: str) -> str:
        norm = ms.normalize_base_url(url)
        self._cleanup_urls.add(norm)
        return norm

    # ------------------------------------------------------------------
    # Test 1: Windows Credential Manager real write/read/delete roundtrip
    # ------------------------------------------------------------------
    @unittest.skipUnless(sys.platform == "win32", "Windows Credential Manager test requires Windows")
    def test_1_windows_credential_manager_roundtrip_and_no_plaintext_disk(self) -> None:
        url = self._track_url("http://127.0.0.1:19991/v1/")
        secret = "wb2api-unit-test-vault-secret-19991"

        # Clean start
        ms.clear_api_key(url)
        self.assertEqual(ms.get_api_key_for_url(url), "")

        pub = ms.save_settings(
            {
                "base_url": "  http://127.0.0.1:19991/v1/  ",
                "api_key": secret,
                "planner_model": "wb-panel/cn:deepseek-v4.1-flash",
                "reviewer_model": "wb-panel/cn:kimi-k3.1-pro",
                "advisor_model": "wb-panel/cn:deepseek-v4.1-flash",
                "auto_profile_model": "wb-panel/cn:glm-5.3-flash",
                "strict_channel_lock": True,
            }
        )

        # Public settings never expose api_key
        self.assertNotIn("api_key", pub)
        self.assertNotIn(secret, json.dumps(pub, ensure_ascii=False))
        self.assertEqual(pub["base_url"], "http://127.0.0.1:19991/v1")
        self.assertTrue(pub["has_key"])
        self.assertEqual(pub["storage_mode"], ms.STORAGE_MODE_WINCRED)

        # Runtime settings retrieve the real key from Windows Credential Manager, repr never leaks it
        rt = ms.get_runtime_settings()
        self.assertEqual(rt.api_key, secret)
        self.assertTrue(rt.has_key)
        self.assertEqual(rt.storage_mode, ms.STORAGE_MODE_WINCRED)
        self.assertNotIn(secret, repr(rt))
        self.assertEqual(ms.get_api_key_for_url("http://127.0.0.1:19991/v1/"), secret)
        # Must NOT have fallen back to process memory
        self.assertNotIn(url, ms._SESSION_KEYS)

        # Verify model_settings.json on disk contains ZERO secrets
        disk_path = self.tmp_work / "model_settings.json"
        self.assertTrue(disk_path.exists())
        disk_raw = disk_path.read_text(encoding="utf-8")
        self.assertNotIn(secret, disk_raw)
        disk_obj = json.loads(disk_raw)
        for forbidden in ("api_key", "token", "secret", "password"):
            self.assertNotIn(forbidden, disk_obj)

        # Delete via clear_api_key and verify complete removal from WinCred
        pub_after = ms.clear_api_key(url)
        self.assertFalse(pub_after["has_key"])
        self.assertEqual(ms.get_api_key_for_url(url), "")
        self.assertIsNone(ms._win_cred_read(ms.credential_target_name(url)))

    # ------------------------------------------------------------------
    # Test 2: Base URL switch strict isolation (no credential leak across URLs)
    # ------------------------------------------------------------------
    def test_2_switch_base_url_never_leaks_previous_credential(self) -> None:
        server_b = _MockGatewayServer()
        try:
            url_a = self._track_url("http://127.0.0.1:19992/v1")
            url_b = self._track_url(server_b.base_url)
            secret_a = "wb2api-unit-test-url-a-secret-aaaa"
            server_b.mode = "auth_required"

            # Save key for URL A
            pub_a = ms.save_settings({"base_url": url_a, "api_key": secret_a})
            self.assertTrue(pub_a["has_key"])
            self.assertEqual(ms.get_api_key_for_url(url_a), secret_a)

            # While URL A is still active, test_connection(url_b) must NOT borrow URL A's key
            probe_before_switch = ms.test_connection(base_url=url_b)
            self.assertEqual(probe_before_switch["status"], "auth_required")
            self.assertFalse(probe_before_switch["has_key"])
            self.assertEqual(len(server_b.received_requests), 1)
            self.assertIsNone(server_b.received_requests[0]["authorization"])

            # Switch saved base_url to URL B without passing api_key
            pub_b = ms.save_settings({"base_url": url_b})
            self.assertEqual(pub_b["base_url"], url_b)
            self.assertFalse(pub_b["has_key"])
            self.assertEqual(ms.get_runtime_settings().api_key, "")
            self.assertEqual(ms.get_api_key_for_url(url_b), "")
            # URL A still keeps its own isolated key
            self.assertEqual(ms.get_api_key_for_url(url_a), secret_a)

            # Test connection to URL B again -> still sends NO Authorization header
            probe_after_switch = ms.test_connection(base_url=url_b)
            self.assertEqual(probe_after_switch["status"], "auth_required")
            self.assertFalse(probe_after_switch["has_key"])
            self.assertIsNone(server_b.received_requests[-1]["authorization"])
        finally:
            server_b.close()

    # ------------------------------------------------------------------
    # Test 3: Fallback to session_only when Windows Credential Manager is unavailable
    # ------------------------------------------------------------------
    def test_3_unavailable_wincred_falls_back_to_session_only_without_disk_secret(self) -> None:
        url = self._track_url("http://127.0.0.1:19994/v1")
        secret = "wb2api-unit-test-session-only-9999"

        with patch.object(ms, "_win_cred_write", side_effect=OSError("vault locked")), patch.object(
            ms, "_win_cred_read", side_effect=OSError("vault locked")
        ):
            pub = ms.save_settings({"base_url": url, "api_key": secret})
            self.assertTrue(pub["has_key"])
            self.assertEqual(pub["storage_mode"], ms.STORAGE_MODE_SESSION)
            self.assertNotIn("api_key", pub)

            rt = ms.get_runtime_settings()
            self.assertEqual(rt.api_key, secret)
            self.assertEqual(rt.storage_mode, ms.STORAGE_MODE_SESSION)
            self.assertNotIn(secret, repr(rt))

            # Ensure ZERO secret bytes were written anywhere under tmp_work
            disk_path = self.tmp_work / "model_settings.json"
            self.assertTrue(disk_path.exists())
            disk_raw = disk_path.read_text(encoding="utf-8")
            self.assertNotIn(secret, disk_raw)
            self.assertNotIn("api_key", json.loads(disk_raw))

    # ------------------------------------------------------------------
    # Test 4: Local mock HTTP server verifying offline / 401 / 200 / 500 + redaction
    # ------------------------------------------------------------------
    def test_4_test_connection_four_states_and_error_redaction(self) -> None:
        # 4a. offline
        unused_port = _find_unused_local_port()
        res_off = ms.test_connection(base_url=f"http://127.0.0.1:{unused_port}/v1", timeout=1.0)
        self.assertFalse(res_off["ok"])
        self.assertEqual(res_off["status"], "offline")
        self.assertIsNone(res_off["http_status"])
        self.assertEqual(res_off["models"], [])
        self.assertEqual(res_off["model_count"], 0)

        server = _MockGatewayServer()
        try:
            url = self._track_url(server.base_url)
            valid_key = "wb2api-unit-test-mock-key-4444"
            server.expected_key = valid_key
            server.models = [
                "wb-panel/cn:kimi-k3.1-pro",
                "wb-panel/cn:deepseek-v4.1-flash",
                "wb-panel/cn:deepseek-v4.1-flash",
            ]

            # 4b. 401 auth_required (without key)
            res_401 = ms.test_connection(base_url=url, timeout=2.0)
            self.assertFalse(res_401["ok"])
            self.assertEqual(res_401["status"], "auth_required")
            self.assertEqual(res_401["http_status"], 401)
            self.assertFalse(res_401["has_key"])

            # 4c. 200 ready (with valid key, sorted deduped model list + model_available)
            ms.save_settings({"base_url": url, "api_key": valid_key})
            res_200 = ms.test_connection(
                base_url=url,
                model="wb-panel/cn:deepseek-v4.1-flash",
                timeout=2.0,
            )
            self.assertTrue(res_200["ok"])
            self.assertEqual(res_200["status"], "ready")
            self.assertEqual(res_200["http_status"], 200)
            self.assertTrue(res_200["has_key"])
            self.assertEqual(
                res_200["models"],
                ["wb-panel/cn:deepseek-v4.1-flash", "wb-panel/cn:kimi-k3.1-pro"],
            )
            self.assertEqual(res_200["model_count"], 2)
            self.assertTrue(res_200["model_available"])

            res_200_missing = ms.test_connection(
                base_url=url,
                model="nonexistent/model",
                timeout=2.0,
            )
            self.assertFalse(res_200_missing["model_available"])

            # 4d. 500 error echoing secrets -> must redact every secret pattern
            server.mode = "error_500"
            res_500 = ms.test_connection(base_url=url, timeout=2.0)
            self.assertFalse(res_500["ok"])
            self.assertEqual(res_500["status"], "error")
            self.assertEqual(res_500["http_status"], 500)
            self.assertNotIn(valid_key, res_500["message"])
            self.assertNotIn("sk-fakeleak987654321", res_500["message"])
            self.assertNotIn("wb2api-fakeleak0001", res_500["message"])
            self.assertIn("[REDACTED]", res_500["message"])
        finally:
            server.close()

    # ------------------------------------------------------------------
    # Test 5: End-to-end planner / reviewer / tutor_advisor / profile_auto
    #         unified settings + strict_channel_lock + 401 graceful fallback
    # ------------------------------------------------------------------
    def test_5_ai_modules_use_model_settings_and_strict_channel_lock(self) -> None:
        server = _MockGatewayServer()
        try:
            url = self._track_url(server.base_url)
            api_key = "wb2api-unit-test-e2e-key-5555"
            server.expected_key = api_key

            ms.save_settings(
                {
                    "base_url": url,
                    "api_key": api_key,
                    "planner_model": "wb-panel/cn:custom-planner",
                    "reviewer_model": "wb-panel/cn:custom-reviewer",
                    "advisor_model": "wb-panel/cn:custom-advisor",
                    "auto_profile_model": "wb-panel/cn:custom-auto",
                    "strict_channel_lock": True,
                }
            )

            # Prepare a tiny dummy frame image in temp dir
            guide_folder = self.tmp_work / "guides_test" / "g001"
            frames_dir = guide_folder / "frames"
            frames_dir.mkdir(parents=True, exist_ok=True)
            img_path = frames_dir / "frame_001_00m05s.jpg"
            Image.new("RGB", (320, 180), (20, 30, 40)).save(img_path, format="JPEG")
            frame = ExtractedFrame(
                timestamp_sec=5.0,
                timestamp_label="00:05",
                rel_path="frames/frame_001_00m05s.jpg",
                abs_path=img_path,
            )
            ingest_obj = IngestResult(
                guide_id="g001",
                guide_folder=guide_folder,
                title="测试短教程",
                source_url="https://example.com/v",
                uploader="tester",
                duration_sec=30.0,
                subtitle_source="none",
                subtitles_text="[00:05] 新建纯色层",
                frames=[frame],
                resolved_profile_id="ae",
            )

            # --- 5a. planner strict_channel_lock: 500 error MUST NOT fallback to secondary model & redacts secret ---
            server.mode = "chat_500"
            server.received_requests.clear()
            with patch.object(guide_store, "GUIDES_DIR", self.tmp_work / "guides_test"):
                with self.assertRaises(RuntimeError) as ctx:
                    planner.plan_guide(ingest_obj, profile_id="ae", enable_review=False)
            self.assertEqual(len(server.received_requests), 1)
            self.assertEqual(server.received_requests[0]["body"]["model"], "wb-panel/cn:custom-planner")
            self.assertEqual(server.received_requests[0]["authorization"], f"Bearer {api_key}")
            err_msg = str(ctx.exception)
            self.assertNotIn(api_key, err_msg)
            self.assertNotIn("wb2api-crashleak7777", err_msg)

            # --- 5b. planner 401 returns clear Chinese auth guidance and does NOT fallback ---
            server.mode = "chat_401"
            server.received_requests.clear()
            with patch.object(guide_store, "GUIDES_DIR", self.tmp_work / "guides_test"):
                with self.assertRaises(RuntimeError) as ctx401:
                    planner.plan_guide(ingest_obj, profile_id="ae", enable_review=False)
            self.assertEqual(len(server.received_requests), 1)
            self.assertIn("鉴权失败", str(ctx401.exception))
            self.assertIn("模型连接设置", str(ctx401.exception))

            # --- 5c. planner 200 succeeds using configured planner_model ---
            server.mode = "chat_ok"
            server.received_requests.clear()
            server.chat_response_content = json.dumps(
                {
                    "summary": "测试总结",
                    "prerequisites": [],
                    "warnings": [],
                    "steps": [
                        {
                            "index": 1,
                            "title": "新建纯色层",
                            "timestamp_sec": 5.0,
                            "action_type": "hotkey",
                            "target": "Ctrl+Y",
                            "panel": "时间轴",
                            "params": [],
                            "instruction": "按 Ctrl+Y 新建纯色层。",
                            "frame_file": "frames/frame_001_00m05s.jpg",
                        }
                    ],
                },
                ensure_ascii=False,
            )
            with patch.object(guide_store, "GUIDES_DIR", self.tmp_work / "guides_test"):
                planned_guide = planner.plan_guide(ingest_obj, profile_id="ae", enable_review=False)
            self.assertEqual(planned_guide.model_used, "wb-panel/cn:custom-planner")
            self.assertEqual(len(server.received_requests), 1)

            # --- 5d. reviewer strict_channel_lock: 500 error MUST NOT fallback & redacts coverage_note ---
            server.mode = "chat_500"
            server.received_requests.clear()
            with patch.object(guide_store, "GUIDES_DIR", self.tmp_work / "guides_test"):
                reviewed = reviewer.review_and_enrich_guide(planned_guide)
            self.assertEqual(len(server.received_requests), 1)
            self.assertEqual(server.received_requests[0]["body"]["model"], "wb-panel/cn:custom-reviewer")
            self.assertEqual(server.received_requests[0]["authorization"], f"Bearer {api_key}")
            cov_note = str(reviewed.audit.get("coverage_note") or "")
            self.assertNotIn(api_key, cov_note)
            self.assertNotIn("wb2api-crashleak7777", cov_note)

            # --- 5e. tutor_advisor: 401 degrades gracefully to local_fallback; 200 uses advisor_model ---
            step = GuideStep(
                index=1,
                title="添加 PolyBevel",
                expected_state={"required": {"node_types": ["polybevel"]}},
            )
            check_res = check_step(
                step,
                None,
                {"ok": True, "nodes": [{"name": "box1", "type": "box", "params": {}}]},
            )
            server.mode = "chat_401"
            server.received_requests.clear()
            fb_401 = explain_check_result(step, check_res, use_ai=True, timeout_sec=3.0)
            self.assertEqual(fb_401.source, "local_fallback")
            self.assertEqual(fb_401.used_model, "")
            self.assertNotIn(api_key, json.dumps(fb_401.to_dict(), ensure_ascii=False))
            self.assertEqual(len(server.received_requests), 1)
            self.assertEqual(server.received_requests[0]["body"]["model"], "wb-panel/cn:custom-advisor")

            server.mode = "chat_ok"
            server.received_requests.clear()
            server.chat_response_content = json.dumps(
                {
                    "summary": "尚未添加倒角节点。",
                    "impact": "边缘会保持锐利。",
                    "suggestion": "按 Tab 搜索 PolyBevel 放置。",
                },
                ensure_ascii=False,
            )
            fb_200 = explain_check_result(step, check_res, use_ai=True, timeout_sec=3.0)
            self.assertEqual(fb_200.source, "ai")
            self.assertEqual(fb_200.used_model, "wb-panel/cn:custom-advisor")
            self.assertEqual(server.received_requests[0]["authorization"], f"Bearer {api_key}")

            # --- 5f. profile_auto obeys strict_channel_lock, uses auto_profile_model, and never silently falls back to ae ---
            server.mode = "chat_500"
            server.received_requests.clear()
            with patch.object(profile_auto, "_sample_preview_b64", return_value=[]):
                with self.assertRaises(profile_auto.ProfileAutoDetectError) as ctx_auto:
                    profile_auto.detect_or_create_profile(
                        title="AE 粒子教程",
                        description="",
                        tags=[],
                        video_path=img_path,
                        duration_sec=30.0,
                        ffmpeg_exe="ffmpeg",
                    )
            self.assertEqual(len(server.received_requests), 1)
            self.assertEqual(server.received_requests[0]["body"]["model"], "wb-panel/cn:custom-auto")
            self.assertEqual(server.received_requests[0]["authorization"], f"Bearer {api_key}")
            self.assertNotIn(api_key, str(ctx_auto.exception))
            self.assertNotIn("wb2api-crashleak7777", str(ctx_auto.exception))
        finally:
            server.close()


if __name__ == "__main__":
    unittest.main()
