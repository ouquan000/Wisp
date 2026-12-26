"""Offline regression tests for 011 B1: preventing silent AI parse degradation.

Covers:
1. Bounded JSON extraction tolerance (fenced JSON + trailing commas outside strings; never invents content).
2. profile_auto: never silently falls back to 'ae' on HTTP/parse/schema failure; explicit error reason.
3. planner: rejects missing 'steps' or incomplete step dicts (missing title/instruction) instead of saving "步骤 1".
4. reviewer: never defaults score=90 on missing/invalid score or malformed JSON; records explicit failure reason.
5. tutor_advisor: never marks partial-field responses (e.g. summary-only) as source='ai'; records fallback_reason.
6. Controlled retry: at most 1 retry ONLY on HTTP 200 parse/schema failure; NEVER retries HTTP 401/403/5xx/network errors.
"""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from unittest.mock import patch

from PIL import Image

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

import config
import core.guide_store as guide_store
import core.model_settings as ms
import core.planner as planner
import core.profile_auto as profile_auto
import core.reviewer as reviewer
from core.ingest import ExtractedFrame, IngestResult
from core.models import Guide, GuideStep
from core.step_checker import check_step
from core.tutor_advisor import explain_check_result


class _SequenceGatewayServer:
    """Local mock OpenAI-compatible gateway returning a scripted sequence of responses."""

    def __init__(self) -> None:
        self.responses: list[tuple[int, Any]] = []
        self.requests: list[dict[str, Any]] = []
        self._lock = threading.Lock()
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args: Any) -> None:
                return

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0") or 0)
                raw = self.rfile.read(length) if length > 0 else b""
                try:
                    body = json.loads(raw.decode("utf-8")) if raw else {}
                except Exception:
                    body = {}

                with parent._lock:
                    parent.requests.append(
                        {
                            "path": self.path,
                            "body": body,
                        }
                    )
                    if parent.responses:
                        status, payload = parent.responses.pop(0)
                    else:
                        status, payload = 500, {"error": "no scripted response left"}

                if isinstance(payload, str):
                    wire = json.dumps(
                        {"choices": [{"message": {"content": payload}}]},
                        ensure_ascii=False,
                    ).encode("utf-8")
                else:
                    wire = json.dumps(payload, ensure_ascii=False).encode("utf-8")

                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(wire)))
                self.end_headers()
                self.wfile.write(wire)

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}/v1"
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()

    def queue(self, *items: tuple[int, Any]) -> None:
        with self._lock:
            self.requests.clear()
            self.responses = list(items)

    def close(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()


class TestAiParseHardening(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_work = Path(self._tmp.name)
        self._work_patch = patch.object(config, "WORK_DIR", self.tmp_work)
        self._work_patch.start()
        self._tracked_urls: list[str] = []

        self.server = _SequenceGatewayServer()
        self._tracked_urls.append(self.server.base_url)
        ms.save_settings(
            {
                "base_url": self.server.base_url,
                "api_key": "wb2api-test-hardening-secret-9999",
                "planner_model": "cn:deepseek-v4.1-flash",
                "reviewer_model": "cn:kimi-k3.1-pro",
                "advisor_model": "cn:deepseek-v4.1-flash",
                "auto_profile_model": "cn:glm-5.3-flash",
                "strict_channel_lock": True,
            }
        )

        self.guides_dir = self.tmp_work / "guides"
        self.guide_folder = self.guides_dir / "g_parse_01"
        frames_dir = self.guide_folder / "frames"
        frames_dir.mkdir(parents=True, exist_ok=True)
        self.frame_path = frames_dir / "frame_001_00m05s.jpg"
        Image.new("RGB", (320, 180), (30, 35, 42)).save(self.frame_path, format="JPEG")
        self.frame = ExtractedFrame(
            timestamp_sec=5.0,
            timestamp_label="00:05",
            rel_path="frames/frame_001_00m05s.jpg",
            abs_path=self.frame_path,
        )
        self.ingest_obj = IngestResult(
            guide_id="g_parse_01",
            guide_folder=self.guide_folder,
            title="Houdini 节点练习",
            source_url="https://example.com/houdini",
            uploader="tester",
            duration_sec=30.0,
            subtitle_source="none",
            subtitles_text="[00:05] 按 Tab 添加 Box 节点",
            frames=[self.frame],
            resolved_profile_id="houdini",
        )

    def tearDown(self) -> None:
        self.server.close()
        for url in self._tracked_urls:
            try:
                ms.clear_api_key(url)
            except Exception:
                pass
        self._work_patch.stop()
        self._tmp.cleanup()

    # ------------------------------------------------------------------
    # 1. Shared bounded JSON parser tolerance (fenced JSON + trailing commas)
    # ------------------------------------------------------------------
    def test_1_json_parser_fenced_and_trailing_commas_safe(self) -> None:
        from core.json_parse import JsonParseError, extract_json_object

        # Fenced JSON + trailing commas in object & array + literal ",}" inside string value
        raw = (
            "下面是结果：\n"
            "```json\n"
            "{\n"
            '  "summary": "保留字面量 ,} 和 ,] 不要破坏",\n'
            '  "items": [1, 2,],\n'
            "}\n"
            "```\n"
        )
        parsed = extract_json_object(raw)
        self.assertEqual(parsed["summary"], "保留字面量 ,} 和 ,] 不要破坏")
        self.assertEqual(parsed["items"], [1, 2])

        # Escaped quotes/backslashes inside strings + nested trailing commas
        escaped_raw = (
            '{\n'
            '  "a": "x\\",}",\n'
            '  "b": "y\\\\",\n'
            '  "nested": {"k": [1, {"m": 2,},],},\n'
            '}'
        )
        parsed_esc = extract_json_object(escaped_raw)
        self.assertEqual(parsed_esc["a"], 'x",}')
        self.assertEqual(parsed_esc["b"], "y\\")
        self.assertEqual(parsed_esc["nested"], {"k": [1, {"m": 2}]})

        # Non-JSON language fence appearing BEFORE ```json must NOT hijack parsing
        multi_fence = (
            "示例 Python 代码：\n"
            "```python\n"
            'd = {"wrong": 1}\n'
            "```\n"
            "真正的输出：\n"
            "```json\n"
            '{"mode": "existing", "profile_id": "houdini",}\n'
            "```\n"
        )
        self.assertEqual(extract_json_object(multi_fence), {"mode": "existing", "profile_id": "houdini"})

        # Truncated / non-object / empty / double-comma / NaN / Infinity must fail explicitly
        for bad in (
            "",
            "   ",
            "没有 JSON 内容",
            "[1, 2, 3]",
            '{"summary": "truncated',
            '{"a": 1,,}',
            '{"score": NaN}',
            '{"score": Infinity}',
        ):
            with self.assertRaises(JsonParseError):
                extract_json_object(bad)

    # ------------------------------------------------------------------
    # 2. profile_auto: never silently fallback to 'ae'
    # ------------------------------------------------------------------
    def test_2a_profile_auto_rejects_missing_mode_and_retries_once(self) -> None:
        self.server.queue(
            (200, '{"software": "houdini"}'),
            (200, '{"software": "still_missing_mode"}'),
        )
        with patch.object(profile_auto, "_sample_preview_b64", return_value=[]):
            with self.assertRaises(RuntimeError) as ctx:
                profile_auto.detect_or_create_profile(
                    title="Houdini 教程",
                    description="SOP nodes",
                    tags=["houdini"],
                    video_path=self.frame_path,
                    duration_sec=30.0,
                    ffmpeg_exe="ffmpeg",
                )
        self.assertEqual(len(self.server.requests), 2)
        self.assertIn("mode", str(ctx.exception))

    def test_2b_profile_auto_recovers_on_single_retry_with_fenced_trailing_comma(self) -> None:
        self.server.queue(
            (200, "这里不是 JSON"),
            (200, '```json\n{"mode": "existing", "profile_id": "houdini", "reason": "识别为 Houdini",}\n```'),
        )
        with patch.object(profile_auto, "_sample_preview_b64", return_value=[]):
            prof, created, reason = profile_auto.detect_or_create_profile(
                title="Houdini 教程",
                description="",
                tags=[],
                video_path=self.frame_path,
                duration_sec=30.0,
                ffmpeg_exe="ffmpeg",
            )
        self.assertEqual(len(self.server.requests), 2)
        self.assertFalse(created)
        self.assertEqual(prof["id"], "houdini")
        self.assertIn("Houdini", reason)

    def test_2c_profile_auto_http_500_no_retry_and_no_silent_ae(self) -> None:
        self.server.queue((500, {"error": "gateway crash wb2api-test-hardening-secret-9999"}))
        with patch.object(profile_auto, "_sample_preview_b64", return_value=[]):
            with self.assertRaises(RuntimeError) as ctx:
                profile_auto.detect_or_create_profile(
                    title="Houdini 教程",
                    description="",
                    tags=[],
                    video_path=self.frame_path,
                    duration_sec=30.0,
                    ffmpeg_exe="ffmpeg",
                )
        self.assertEqual(len(self.server.requests), 1)
        self.assertNotIn("wb2api-test-hardening-secret-9999", str(ctx.exception))
        self.assertIn("500", str(ctx.exception))

    def test_2d_profile_auto_rejects_reserved_or_non_string_create_and_unknown_existing(self) -> None:
        # Unknown existing profile_id -> retried once, then ProfileAutoDetectError
        self.server.queue(
            (200, '{"mode": "existing", "profile_id": "no_such_software"}'),
            (200, '{"mode": "create", "profile": {"id": "auto"}}'),
        )
        with patch.object(profile_auto, "_sample_preview_b64", return_value=[]):
            with self.assertRaises(profile_auto.ProfileAutoDetectError):
                profile_auto.detect_or_create_profile(
                    title="未知软件",
                    description="",
                    tags=[],
                    video_path=self.frame_path,
                    duration_sec=30.0,
                    ffmpeg_exe="ffmpeg",
                )
        self.assertEqual(len(self.server.requests), 2)

        # HTTP 401 never retries
        self.server.queue((401, {"error": "unauthorized"}))
        with patch.object(profile_auto, "_sample_preview_b64", return_value=[]):
            with self.assertRaises(profile_auto.ProfileAutoDetectError) as ctx401:
                profile_auto.detect_or_create_profile(
                    title="Houdini",
                    description="",
                    tags=[],
                    video_path=self.frame_path,
                    duration_sec=30.0,
                    ffmpeg_exe="ffmpeg",
                )
        self.assertEqual(len(self.server.requests), 1)
        self.assertIn("401", str(ctx401.exception))

    # ------------------------------------------------------------------
    # 3. planner: reject missing fields / empty placeholder steps
    # ------------------------------------------------------------------
    def test_3a_planner_rejects_empty_placeholder_steps_and_retries_once(self) -> None:
        # Both attempts return dicts missing title & instruction (previously fell back to "步骤 1")
        bad_payload = json.dumps({"summary": "概述", "steps": [{"foo": "bar"}]}, ensure_ascii=False)
        self.server.queue((200, bad_payload), (200, bad_payload))
        with patch.object(guide_store, "GUIDES_DIR", self.guides_dir):
            with self.assertRaises(RuntimeError) as ctx:
                planner.plan_guide(self.ingest_obj, profile_id="houdini", enable_review=False)
        self.assertEqual(len(self.server.requests), 2)
        self.assertIn("title", str(ctx.exception))
        self.assertFalse((self.guide_folder / "guide.json").exists())

    def test_3b_planner_recovers_on_retry_with_fenced_trailing_comma(self) -> None:
        self.server.queue(
            (200, '{"task": "wrong schema without steps"}'),
            (
                200,
                "```json\n"
                "{\n"
                '  "summary": "Houdini 基础",\n'
                '  "steps": [\n'
                "    {\n"
                '      "index": 1,\n'
                '      "title": "添加 Box 节点",\n'
                '      "timestamp_sec": 5.0,\n'
                '      "action_type": "quick_search",\n'
                '      "target": "box",\n'
                '      "instruction": "按 Tab 输入 box 并回车放置。",\n'
                '      "frame_file": "frames/frame_001_00m05s.jpg",\n'
                "    },\n"
                "  ],\n"
                "}\n"
                "```",
            ),
        )
        with patch.object(guide_store, "GUIDES_DIR", self.guides_dir):
            guide = planner.plan_guide(self.ingest_obj, profile_id="houdini", enable_review=False)
        self.assertEqual(len(self.server.requests), 2)
        self.assertEqual(len(guide.steps), 1)
        self.assertEqual(guide.steps[0].title, "添加 Box 节点")

    def test_3c_planner_http_401_never_retries(self) -> None:
        self.server.queue((401, {"error": "unauthorized"}))
        with patch.object(guide_store, "GUIDES_DIR", self.guides_dir):
            with self.assertRaises(RuntimeError):
                planner.plan_guide(self.ingest_obj, profile_id="houdini", enable_review=False)
        self.assertEqual(len(self.server.requests), 1)

    def test_3d_planner_rejects_partial_missing_steps_and_bad_types(self) -> None:
        # 1 out of 3 steps missing instruction (<50%) must NOT be silently dropped -> triggers 1 retry
        partial_bad = json.dumps(
            {
                "summary": "测试",
                "steps": [
                    {"title": "步骤A", "instruction": "说明A", "timestamp_sec": 1.0},
                    {"title": "步骤B", "instruction": "说明B", "timestamp_sec": 2.0},
                    {"title": "步骤C缺说明", "timestamp_sec": 3.0},
                ],
            },
            ensure_ascii=False,
        )
        # Second attempt has bad index/params type -> still fails explicitly
        bad_types = json.dumps(
            {
                "summary": "测试",
                "steps": [
                    {"index": "step1", "title": "步骤A", "instruction": "说明A", "params": 123},
                ],
            },
            ensure_ascii=False,
        )
        self.server.queue((200, partial_bad), (200, bad_types))
        with patch.object(guide_store, "GUIDES_DIR", self.guides_dir):
            with self.assertRaises(RuntimeError):
                planner.plan_guide(self.ingest_obj, profile_id="houdini", enable_review=False)
        self.assertEqual(len(self.server.requests), 2)

    # ------------------------------------------------------------------
    # 4. reviewer: never default to score=90 on missing/invalid score
    # ------------------------------------------------------------------
    def _make_sample_guide(self) -> Guide:
        return Guide(
            id="g_parse_01",
            profile_id="houdini",
            software_name="SideFX Houdini",
            title="Houdini 节点练习",
            duration_sec=30.0,
            steps=[
                GuideStep(
                    index=1,
                    title="添加 Box 节点",
                    timestamp_sec=5.0,
                    action_type="quick_search",
                    target="box",
                    instruction="按 Tab 搜索 box。",
                    frame_file="frames/frame_001_00m05s.jpg",
                )
            ],
        )

    def test_4a_reviewer_missing_score_never_defaults_to_90(self) -> None:
        # Both attempts return valid JSON but lack required 'score' / 'coverage_note'
        self.server.queue(
            (200, '{"patches": [], "remove_indices": []}'),
            (200, '{"score": "not_a_number", "coverage_note": "ok"}'),
        )
        guide = self._make_sample_guide()
        with patch.object(guide_store, "GUIDES_DIR", self.guides_dir):
            reviewed = reviewer.review_and_enrich_guide(guide)
        self.assertEqual(len(self.server.requests), 2)
        self.assertIsNone(reviewed.audit.get("score"))
        self.assertEqual(reviewed.audit.get("status"), "failed")
        self.assertTrue(str(reviewed.audit.get("error_reason") or "").strip())
        self.assertIn("score", str(reviewed.audit.get("error_reason")))

    def test_4b_reviewer_recovers_on_retry_with_trailing_comma(self) -> None:
        self.server.queue(
            (200, '{"oops": true}'),
            (
                200,
                "```json\n"
                "{\n"
                '  "score": 84,\n'
                '  "coverage_note": "覆盖完整，无遗漏。",\n'
                '  "remove_indices": [],\n'
                '  "patches": [],\n'
                '  "add_steps": [],\n'
                '  "remaining_issues": [],\n'
                "}\n"
                "```",
            ),
        )
        guide = self._make_sample_guide()
        with patch.object(guide_store, "GUIDES_DIR", self.guides_dir):
            reviewed = reviewer.review_and_enrich_guide(guide)
        self.assertEqual(len(self.server.requests), 2)
        self.assertEqual(reviewed.audit.get("score"), 84)
        self.assertEqual(reviewed.audit.get("status"), "ok")

    def test_4c_reviewer_http_500_never_retries(self) -> None:
        self.server.queue((500, {"error": "upstream down"}))
        guide = self._make_sample_guide()
        orig_titles = [s.title for s in guide.steps]
        with patch.object(guide_store, "GUIDES_DIR", self.guides_dir):
            reviewed = reviewer.review_and_enrich_guide(guide)
        self.assertEqual(len(self.server.requests), 1)
        self.assertIsNone(reviewed.audit.get("score"))
        self.assertEqual(reviewed.audit.get("status"), "failed")
        self.assertEqual([s.title for s in reviewed.steps], orig_titles)

    def test_4d_reviewer_rejects_bool_score_and_malformed_add_steps_without_corrupting_steps(self) -> None:
        # Attempt 1: bool score; Attempt 2: bad add_steps timestamp -> fails gracefully without crashing or mutating steps
        self.server.queue(
            (200, '{"score": true, "coverage_note": "ok"}'),
            (
                200,
                json.dumps(
                    {
                        "score": 88,
                        "coverage_note": "ok",
                        "patches": [{"index": 1, "instruction_append": "不应被原地污染"}],
                        "add_steps": [{"title": "补步", "instruction": "说明", "timestamp_sec": "01:20"}],
                    },
                    ensure_ascii=False,
                ),
            ),
        )
        guide = self._make_sample_guide()
        orig_instruction = guide.steps[0].instruction
        with patch.object(guide_store, "GUIDES_DIR", self.guides_dir):
            reviewed = reviewer.review_and_enrich_guide(guide)
        self.assertEqual(len(self.server.requests), 2)
        self.assertIsNone(reviewed.audit.get("score"))
        self.assertEqual(reviewed.audit.get("status"), "failed")
        self.assertEqual(reviewed.steps[0].instruction, orig_instruction)

    # ------------------------------------------------------------------
    # 5. tutor_advisor: never accept single-field partial JSON as source='ai'
    # ------------------------------------------------------------------
    def _make_check_pair(self):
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
        return step, check_res

    def test_5a_tutor_advisor_rejects_single_field_and_retries_once(self) -> None:
        step, check_res = self._make_check_pair()
        self.server.queue(
            (200, '{"summary": "只有 summary 一个字段"}'),
            (200, '{"summary": "还是缺字段", "impact": "缺 suggestion"}'),
        )
        fb = explain_check_result(step, check_res, use_ai=True, timeout_sec=3.0)
        self.assertEqual(len(self.server.requests), 2)
        self.assertEqual(fb.source, "local_fallback")
        self.assertEqual(fb.used_model, "")
        self.assertIn("suggestion", fb.fallback_reason)

    def test_5b_tutor_advisor_recovers_on_retry_with_fenced_trailing_comma(self) -> None:
        step, check_res = self._make_check_pair()
        self.server.queue(
            (200, '{"summary": "缺两个字段"}'),
            (
                200,
                "```json\n"
                "{\n"
                '  "summary": "尚未添加倒角节点。",\n'
                '  "impact": "边缘仍保持锐利。",\n'
                '  "suggestion": "按 Tab 搜索 PolyBevel 并连接。",\n'
                "}\n"
                "```",
            ),
        )
        fb = explain_check_result(step, check_res, use_ai=True, timeout_sec=3.0)
        self.assertEqual(len(self.server.requests), 2)
        self.assertEqual(fb.source, "ai")
        self.assertEqual(fb.used_model, "cn:deepseek-v4.1-flash")
        self.assertEqual(fb.fallback_reason, "")

    def test_5c_tutor_advisor_http_401_and_500_never_retry(self) -> None:
        step, check_res = self._make_check_pair()
        self.server.queue((401, {"error": "unauthorized"}))
        fb = explain_check_result(step, check_res, use_ai=True, timeout_sec=3.0)
        self.assertEqual(len(self.server.requests), 1)
        self.assertEqual(fb.source, "local_fallback")
        self.assertIn("401", fb.fallback_reason)

        self.server.queue((500, {"error": "server crash wb2api-test-hardening-secret-9999"}))
        fb500 = explain_check_result(step, check_res, use_ai=True, timeout_sec=3.0)
        self.assertEqual(len(self.server.requests), 1)
        self.assertEqual(fb500.source, "local_fallback")
        self.assertIn("500", fb500.fallback_reason)
        self.assertNotIn("wb2api-test-hardening-secret-9999", fb500.fallback_reason)


if __name__ == "__main__":
    unittest.main()
