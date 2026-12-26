"""Unit tests for GuideStep v2 extensions, local step_checker, tutor_advisor, and ingest YouTube fixes."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import config
import core.guide_store as guide_store
import core.ingest as ingest
from core.models import Guide, GuideStep, StepParam
import core.planner as planner
from core.step_checker import StepCheckResult, check_step, extract_focus_hints, normalize_node_type
from core.tutor_advisor import TutorFeedback, explain_check_result


def _make_bevel_step(expected_state: dict) -> GuideStep:
    return GuideStep(
        index=3,
        title="添加 PolyBevel 并开启防穿插",
        timestamp_sec=75.0,
        action_type="ocr_text",
        target="Detect Collisions",
        panel="Parameters",
        goal="在立方体边缘产生倒角并防止相交",
        ui_path=["Offsetting", "Collisions and Limits", "Detect Collisions"],
        principle="开启 Detect Collisions 可防止倒角过大时面片互相穿透。",
        expected_state=expected_state,
    )


class TestStepCheckerScenarios(unittest.TestCase):
    """Covers all 7 core verification scenarios for core.step_checker & core.tutor_advisor."""

    # ------------------------------------------------------------------
    # 1. 正确操作 (matched) + 节点版本归一化 + 全部参数操作符
    # ------------------------------------------------------------------
    def test_1_matched_with_versioned_nodes_and_all_param_ops(self) -> None:
        step = _make_bevel_step(
            {
                "context": "SOP",
                "required": {
                    "node_types": ["box", "polybevel"],
                    "connections": [
                        {"from_type": "box", "from_output": 0, "to_type": "polybevel", "to_input": 0}
                    ],
                    "display_node_type": "polybevel",
                    "params": [
                        {"node_type": "polybevel", "parm": "detectcollisions", "op": "truthy", "label": "Detect Collisions"},
                        {"node_type": "polybevel", "parm": "divisions", "expected": 2, "op": "ge", "label": "Divisions"},
                        {"node_type": "polybevel", "parm": "offset", "expected": 0.05, "op": "approx", "tolerance": 0.01, "label": "Distance"},
                        {"node_type": "polybevel", "parm": "offset", "op": "nonzero", "label": "Distance"},
                        {"node_type": "polybevel", "parm": "offset", "op": "changed", "label": "Distance"},
                        {"node_type": "polybevel", "parm": "filletshape", "expected": "round", "op": "eq", "label": "Fillet Shape"},
                        {"node_type": "polybevel", "parm": "divisions", "expected": 1, "op": "gt", "label": "Divisions"},
                        {"node_type": "polybevel", "parm": "divisions", "expected": 10, "op": "lt", "label": "Divisions"},
                        {"node_type": "polybevel", "parm": "divisions", "expected": 2, "op": "le", "label": "Divisions"},
                    ],
                },
                "adjustable": [
                    {
                        "node_type": "polybevel",
                        "parm": "offset",
                        "reference": 0.05,
                        "min": 0.01,
                        "max": 0.2,
                        "label": "Distance",
                        "note": "按模型大小微调倒角宽度",
                    }
                ],
            }
        )
        before_snap = {
            "ok": True,
            "nodes": [
                {"name": "box1", "type": "box", "is_display": True, "params": {}},
                {
                    "name": "polybevel1",
                    "type": "polybevel::3.0",
                    "is_display": False,
                    "params": {"offset": 0.0, "divisions": 1, "detectcollisions": False},
                },
            ],
        }
        after_snap = {
            "ok": True,
            "selected_nodes": [{"name": "polybevel1", "type": "polybevel::3.0"}],
            "nodes": [
                {"name": "box1", "type": "Box", "is_display": False, "params": {}},
                {
                    "name": "polybevel1",
                    "type": "polybevel::3.0",
                    "is_display": True,
                    "inputs": [{"input_index": 0, "from_name": "box1", "from_type": "box", "from_output": 0}],
                    "params": {
                        "offset": 0.052,
                        "divisions": 2,
                        "detectcollisions": True,
                        "filletshape": "Round",
                    },
                    "errors": [],
                    "warnings": [],
                },
            ],
        }

        self.assertEqual(normalize_node_type("polybevel::3.0"), "polybevel")
        self.assertEqual(normalize_node_type("Sop/Scatter::2.0"), "scatter")

        res = check_step(step, before_snap, after_snap)
        self.assertEqual(res.status, "matched")
        self.assertEqual(res.issues, [])
        self.assertGreaterEqual(len(res.passed_items), 5)
        self.assertIn("全部通过", res.local_explanation)

    # ------------------------------------------------------------------
    # 2. 错接端口 / 错接上游节点 (wrong_connection)
    # ------------------------------------------------------------------
    def test_2a_wrong_connection_wrong_input_port(self) -> None:
        step = _make_bevel_step(
            {
                "required": {
                    "node_types": ["scatter", "copytopoints"],
                    "connections": [
                        {"from_type": "scatter", "from_output": 0, "to_type": "copytopoints", "to_input": 1}
                    ],
                }
            }
        )
        after_snap = {
            "ok": True,
            "nodes": [
                {"name": "scatter1", "type": "scatter::2.0", "params": {}},
                {
                    "name": "copytopoints1",
                    "type": "copytopoints::2.0",
                    "is_display": True,
                    "inputs": [
                        # 错接到了 input 0 而不是 input 1
                        {"input_index": 0, "from_name": "scatter1", "from_type": "scatter::2.0", "from_output": 0}
                    ],
                    "params": {},
                },
            ],
        }

        res = check_step(step, None, after_snap)
        self.assertEqual(res.status, "wrong_connection")
        self.assertTrue(any(i.get("category") == "wrong_connection" for i in res.issues))
        self.assertIn("输入口 0", res.local_explanation)
        self.assertIn("输入口 1", res.local_explanation)

    def test_2b_wrong_connection_wrong_upstream_node(self) -> None:
        step = _make_bevel_step(
            {
                "required": {
                    "connections": [
                        {"from_type": "scatter", "from_output": 0, "to_type": "copytopoints", "to_input": 1}
                    ],
                }
            }
        )
        after_snap = {
            "ok": True,
            "nodes": [
                {"name": "grid1", "type": "grid", "params": {}},
                {
                    "name": "copytopoints1",
                    "type": "copytopoints::2.0",
                    "inputs": [
                        {"input_index": 1, "from_name": "grid1", "from_type": "grid", "from_output": 0}
                    ],
                    "params": {},
                },
            ],
        }

        res = check_step(step, None, after_snap)
        self.assertEqual(res.status, "wrong_connection")
        issue = next(i for i in res.issues if i.get("category") == "wrong_connection")
        self.assertEqual(issue["actual_from_type"], "grid")
        self.assertEqual(issue["expected_from_type"], "scatter")

    # ------------------------------------------------------------------
    # 3. 遗漏必要参数 / 未改变 / 蓝灯未切 (missing_param)
    # ------------------------------------------------------------------
    def test_3_missing_required_param_and_unchanged(self) -> None:
        step = _make_bevel_step(
            {
                "required": {
                    "node_types": ["polybevel"],
                    "display_node_type": "polybevel",
                    "params": [
                        {"node_type": "polybevel", "parm": "detectcollisions", "op": "truthy", "label": "Detect Collisions"},
                        {"node_type": "polybevel", "parm": "offset", "op": "changed", "label": "Distance"},
                    ],
                }
            }
        )
        before_snap = {
            "ok": True,
            "nodes": [
                {
                    "name": "polybevel1",
                    "type": "polybevel::3.0",
                    "is_display": False,
                    "params": {"detectcollisions": False, "offset": 0.0},
                }
            ],
        }
        after_snap = {
            "ok": True,
            "nodes": [
                {"name": "box1", "type": "box", "is_display": True, "params": {}},
                {
                    "name": "polybevel1",
                    "type": "polybevel::3.0",
                    "is_display": False,
                    "params": {"detectcollisions": False, "offset": 0.0},
                },
            ],
        }

        res = check_step(step, before_snap, after_snap)
        self.assertEqual(res.status, "missing_param")
        categories = {i.get("category") for i in res.issues}
        self.assertIn("missing_param", categories)
        self.assertIn("display_flag", categories)

    # ------------------------------------------------------------------
    # 4. 合理数值偏差 & 合理替代节点 (reasonable_deviation，绝不判错)
    # ------------------------------------------------------------------
    def test_4a_reasonable_deviation_adjustable_param_not_marked_error(self) -> None:
        step = _make_bevel_step(
            {
                "required": {
                    "node_types": ["polybevel"],
                    "params": [
                        {"node_type": "polybevel", "parm": "detectcollisions", "op": "truthy", "label": "Detect Collisions"}
                    ],
                },
                "adjustable": [
                    {
                        "node_type": "polybevel",
                        "parm": "offset",
                        "reference": 0.05,
                        "min": 0.01,
                        "max": 0.2,
                        "label": "Distance",
                        "note": "倒角半径可根据模型尺寸自由调节",
                    }
                ],
            }
        )
        after_snap = {
            "ok": True,
            "nodes": [
                {
                    "name": "polybevel1",
                    "type": "polybevel::3.0",
                    "is_display": True,
                    "params": {"detectcollisions": True, "offset": 0.35},
                }
            ],
        }

        res = check_step(step, None, after_snap)
        self.assertEqual(res.status, "reasonable_deviation")
        self.assertTrue(all(i.get("severity") == "info" for i in res.issues))
        dev = res.issues[0]
        self.assertEqual(dev["parm"], "offset")
        self.assertEqual(dev["reference"], 0.05)
        self.assertEqual(dev["actual"], 0.35)
        self.assertIn("自由调节", dev["note"])
        self.assertIn("不算错", res.local_explanation)

    def test_4b_reasonable_alternative_node_not_marked_error(self) -> None:
        step = _make_bevel_step(
            {
                "required": {
                    "node_types": ["box"],
                    "display_node_type": "box",
                },
                "alternatives": [
                    {"node_types": ["platonic"], "reason": "用其他基础几何体替代立方体练习同样有效"}
                ],
            }
        )
        after_snap = {
            "ok": True,
            "nodes": [
                {"name": "platonic1", "type": "platonic", "is_display": True, "params": {}},
            ],
        }

        res = check_step(step, None, after_snap)
        self.assertEqual(res.status, "reasonable_deviation")
        self.assertTrue(all(i.get("severity") == "info" for i in res.issues))
        self.assertTrue(any("合理替代" in p for p in res.passed_items))

    # ------------------------------------------------------------------
    # 5. 断连 (disconnected) + 节点报错 (warning_or_error 最高优先级)
    # ------------------------------------------------------------------
    def test_5a_disconnected_input_port(self) -> None:
        step = _make_bevel_step(
            {
                "required": {
                    "node_types": ["box", "polybevel"],
                    "connections": [
                        {"from_type": "box", "from_output": 0, "to_type": "polybevel", "to_input": 0}
                    ],
                }
            }
        )
        after_snap = {
            "ok": True,
            "nodes": [
                {"name": "box1", "type": "box", "params": {}},
                {"name": "polybevel1", "type": "polybevel::3.0", "inputs": [], "params": {}},
            ],
        }

        res = check_step(step, None, after_snap)
        self.assertEqual(res.status, "disconnected")
        self.assertTrue(any(i.get("category") == "disconnected" for i in res.issues))

    def test_5b_warning_or_error_takes_top_priority(self) -> None:
        step = _make_bevel_step(
            {
                "required": {
                    "node_types": ["polybevel"],
                    "connections": [
                        {"from_type": "box", "from_output": 0, "to_type": "polybevel", "to_input": 0}
                    ],
                }
            }
        )
        after_snap = {
            "ok": True,
            "nodes": [
                {
                    "name": "polybevel1",
                    "type": "polybevel::3.0",
                    "inputs": [],
                    "params": {},
                    "errors": ["Not enough sources specified on /obj/geo1/polybevel1."],
                    "warnings": [],
                }
            ],
        }

        res = check_step(step, None, after_snap)
        self.assertEqual(res.status, "warning_or_error")
        self.assertTrue(any(i.get("category") == "warning_or_error" for i in res.issues))

    # ------------------------------------------------------------------
    # 6. 证据不足 / 桥断开 (inconclusive)
    # ------------------------------------------------------------------
    def test_6_inconclusive_when_bridge_down_or_no_expected_state(self) -> None:
        step_with_exp = _make_bevel_step({"required": {"node_types": ["polybevel"]}})

        res_none = check_step(step_with_exp, None, None)
        self.assertEqual(res_none.status, "inconclusive")
        self.assertIn("只读桥", res_none.local_explanation)

        res_err = check_step(step_with_exp, None, {"ok": False, "error": "connection refused"})
        self.assertEqual(res_err.status, "inconclusive")

        step_no_exp = GuideStep(index=1, title="自由调整视角", action_type="hint")
        res_empty = check_step(step_no_exp, None, {"ok": True, "nodes": []})
        self.assertEqual(res_empty.status, "inconclusive")
        self.assertIn("仅作参考", res_empty.local_explanation)

    # ------------------------------------------------------------------
    # 7. 旧版 guide.json 向后兼容 + 脱敏防泄漏 + tutor_advisor 降级 + ingest/planner
    # ------------------------------------------------------------------
    def test_7a_legacy_guide_backward_compatibility_and_markdown(self) -> None:
        legacy_dict = {
            "id": "BV1Legacy001",
            "profile_id": "ae",
            "software_name": "Adobe After Effects 2025",
            "title": "旧版测试笔记",
            "steps": [
                {
                    "index": 1,
                    "title": "新建纯色层",
                    "timestamp_sec": 29.0,
                    "action_type": "hotkey",
                    "target": "Ctrl+Y",
                    "panel": "时间轴",
                    "instruction": "按 Ctrl+Y 新建纯色层",
                    "reason": "作为粒子载体",
                },
                {
                    "index": 2,
                    "title": "设置参数路径",
                    "timestamp_sec": 45.0,
                    "action_type": "ocr_text",
                    "target": "Offsetting > Collisions and Limits > Detect Collisions",
                    "panel": "Parameters",
                    "instruction": "勾选防穿插",
                },
            ],
        }
        guide = Guide.from_dict(legacy_dict)
        self.assertEqual(len(guide.steps), 2)
        s1, s2 = guide.steps
        self.assertEqual(s1.goal, "")
        self.assertEqual(s1.ui_path, [])
        self.assertEqual(s1.expected_state, {})
        self.assertEqual(s1.principle, "作为粒子载体")
        self.assertEqual(s1.resolved_ui_path(), [])  # hotkey returns []
        self.assertEqual(
            s2.resolved_ui_path(),
            ["Offsetting", "Collisions and Limits", "Detect Collisions"],
        )

        # Render markdown for legacy guide keeps clean old style (no empty goal/path/expected headers)
        md_legacy = guide.render_markdown()
        self.assertNotIn("**目标**：", md_legacy)
        self.assertNotIn("**界面路径**：", md_legacy)
        self.assertNotIn("**预期结果核验**", md_legacy)
        self.assertIn("*原理/作用：作为粒子载体*", md_legacy)

        # Also test loading an actual legacy guide on disk if present
        real_legacy = Path(__file__).resolve().parent.parent / "guides" / "BV1HsUizkEu7" / "guide.json"
        if real_legacy.exists():
            real_guide = Guide.from_dict(json.loads(real_legacy.read_text(encoding="utf-8")))
            self.assertGreater(len(real_guide.steps), 0)
            self.assertIsInstance(real_guide.steps[0].expected_state, dict)

        # Render markdown for enriched new step displays goal, ui_path, expected_state, principle
        s2.goal = "防止倒角穿插"
        s2.ui_path = ["Offsetting", "Collisions and Limits", "Detect Collisions"]
        s2.principle = "防止相邻面片折叠穿透"
        s2.expected_state = {
            "required": {"node_types": ["polybevel"]},
            "adjustable": [{"node_type": "polybevel", "parm": "offset", "reference": 0.05, "label": "Distance"}],
        }
        md_new = guide.render_markdown()
        self.assertIn("**目标**：防止倒角穿插", md_new)
        self.assertIn("**界面路径**：`Offsetting → Collisions and Limits → Detect Collisions`", md_new)
        self.assertIn("**预期结果核验**", md_new)
        self.assertIn("*原理/作用：防止相邻面片折叠穿透*", md_new)

    def test_7b_guide_store_update_step_saves_new_fields(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(guide_store, "GUIDES_DIR", Path(tmp)):
                g = Guide(
                    id="test_houdini_01",
                    profile_id="houdini",
                    software_name="SideFX Houdini",
                    title="测试",
                    steps=[GuideStep(index=1, title="步1")],
                )
                guide_store.save_guide(g)
                updated = guide_store.update_step(
                    "test_houdini_01",
                    1,
                    {
                        "goal": "添加倒角",
                        "ui_path": ["Offsetting", "Distance"],
                        "principle": "平滑边缘高光",
                        "expected_state": {"required": {"node_types": ["polybevel"]}},
                    },
                )
                reloaded = guide_store.load_guide("test_houdini_01")
                self.assertEqual(updated.steps[0].goal, "添加倒角")
                self.assertEqual(reloaded.steps[0].ui_path, ["Offsetting", "Distance"])
                self.assertEqual(reloaded.steps[0].principle, "平滑边缘高光")
                self.assertEqual(reloaded.steps[0].expected_state["required"]["node_types"], ["polybevel"])

    def test_7c_minimal_diff_payload_redacts_paths_code_and_secrets(self) -> None:
        step = _make_bevel_step(
            {
                "required": {
                    "node_types": ["attribwrangle"],
                    "params": [
                        {"node_type": "attribwrangle", "parm": "snippet", "expected": "v@N", "op": "eq", "label": "VEXpression"}
                    ],
                }
            }
        )
        secret_vex = "float scale = 1.0;\n@P.y += scale;\n// C:\\Users\\alice\\secret_project\\shot01.hip"
        after_snap = {
            "ok": True,
            "hip_file": r"E:\PrivateClient\NDA_Project\scene_v03.hip",
            "nodes": [
                {
                    "name": "attribwrangle1",
                    "path": "/obj/secret_client_rig/attribwrangle1",
                    "type": "attribwrangle",
                    "params": {
                        "snippet": secret_vex,
                        "token_debug": "sk-supersecret1234567890",
                    },
                    "errors": [
                        r"Syntax error in C:\Users\alice\secret_project\lib.vfl at /obj/secret_client_rig/attribwrangle1 Bearer secret_tok_999"
                    ],
                    "warnings": [],
                }
            ],
        }

        res = check_step(step, None, after_snap)
        payload = res.minimal_diff_payload
        self.assertEqual(
            set(payload.keys()),
            {"step_title", "goal", "principle", "status", "passed_items", "issues"},
        )
        dumped = json.dumps(payload, ensure_ascii=False)
        self.assertNotIn("PrivateClient", dumped)
        self.assertNotIn("NDA_Project", dumped)
        self.assertNotIn("C:\\Users\\alice", dumped)
        self.assertNotIn("secret_project", dumped)
        self.assertNotIn("/obj/secret_client_rig", dumped)
        self.assertNotIn("sk-supersecret", dumped)
        self.assertNotIn("secret_tok_999", dumped)
        self.assertNotIn("@P.y", dumped)
        self.assertNotIn("float scale", dumped)

    def test_7d_tutor_advisor_offline_fallback_and_inconclusive_skip(self) -> None:
        step = _make_bevel_step({"required": {"node_types": ["polybevel"]}})
        check_res = check_step(
            step,
            None,
            {"ok": True, "nodes": [{"name": "box1", "type": "box", "params": {}}]},
        )
        self.assertEqual(check_res.status, "missing_param")

        # 1. use_ai=False never sends HTTP request
        with patch("core.tutor_advisor.httpx.Client") as mock_client:
            fb_off = explain_check_result(step, check_res, use_ai=False)
            mock_client.assert_not_called()
            self.assertEqual(fb_off.source, "local_fallback")
            self.assertEqual(fb_off.used_model, "")
            self.assertEqual(fb_off.status, "missing_param")
            self.assertTrue(fb_off.summary and fb_off.suggestion)

        # 2. inconclusive never sends HTTP request even when use_ai=True
        inc_res = check_step(step, None, None)
        with patch("core.tutor_advisor.httpx.Client") as mock_client:
            fb_inc = explain_check_result(step, inc_res, use_ai=True)
            mock_client.assert_not_called()
            self.assertEqual(fb_inc.source, "local_fallback")
            self.assertEqual(fb_inc.status, "inconclusive")

        # 3. Unreachable gateway degrades gracefully to local_fallback
        with tempfile.TemporaryDirectory() as tmp_w, patch.object(config, "WORK_DIR", Path(tmp_w)), patch.object(
            config, "MAGPIE_BASE_URL", "http://127.0.0.1:1/v1"
        ):
            fb_down = explain_check_result(step, check_res, use_ai=True, timeout_sec=0.5)
            self.assertIsInstance(fb_down, TutorFeedback)
            self.assertEqual(fb_down.source, "local_fallback")
            self.assertEqual(fb_down.check_result, check_res)
            self.assertEqual(fb_down.status, "missing_param")

        # 4. Successful AI response only receives minimal_diff_payload and returns source="ai"
        fake_resp = MagicMock()
        fake_resp.status_code = 200
        fake_resp.json.return_value = {
            "choices": [
                {
                    "message": {
                        "content": json.dumps(
                            {
                                "summary": "目前还没有创建 polybevel 节点。",
                                "impact": "缺少倒角节点会让边缘保持生硬。",
                                "suggestion": "在网络视图按 Tab 输入 PolyBevel 并回车放置。",
                            },
                            ensure_ascii=False,
                        )
                    }
                }
            ]
        }
        fake_client = MagicMock()
        fake_client.__enter__.return_value.post.return_value = fake_resp
        with tempfile.TemporaryDirectory() as tmp_w, patch.object(config, "WORK_DIR", Path(tmp_w)), patch(
            "core.tutor_advisor.httpx.Client", return_value=fake_client
        ):
            fb_ai = explain_check_result(step, check_res, use_ai=True, timeout_sec=5.0)
            self.assertEqual(fb_ai.source, "ai")
            self.assertEqual(fb_ai.used_model, config.DEFAULT_MODEL)
            self.assertIn("PolyBevel", fb_ai.suggestion)
            sent_json = fake_client.__enter__.return_value.post.call_args.kwargs["json"]
            self.assertEqual(len(sent_json["messages"]), 2)
            self.assertIn("missing_param", sent_json["messages"][1]["content"])

    def test_7e_ingest_youtube_url_cleaning_and_sub_langs(self) -> None:
        url1, is_local1 = ingest.normalize_source_input("https://youtu.be/Tsv8UGqDibc?si=TRACKING_PARAM_123")
        self.assertFalse(is_local1)
        self.assertEqual(url1, "https://youtu.be/Tsv8UGqDibc")

        url2, is_local2 = ingest.normalize_source_input(
            "https://www.youtube.com/watch?v=Tsv8UGqDibc&feature=share&si=XYZ"
        )
        self.assertFalse(is_local2)
        self.assertEqual(url2, "https://youtu.be/Tsv8UGqDibc")

        # Bilibili normalization remains untouched
        url_bili, is_local_bili = ingest.normalize_source_input("BV1HsUizkEu7")
        self.assertFalse(is_local_bili)
        self.assertEqual(url_bili, "https://www.bilibili.com/video/BV1HsUizkEu7")

        # Verify yt-dlp --sub-langs uses safe short list for YouTube, original list for Bilibili
        captured_cmds: list[list[str]] = []

        def fake_run(cmd: list[str], cwd=None, timeout=300):
            captured_cmds.append(cmd)
            m = MagicMock()
            m.returncode = 0
            m.stdout = ""
            m.stderr = ""
            return m

        with tempfile.TemporaryDirectory() as tmp, patch.object(ingest, "_run_subprocess", side_effect=fake_run), patch.object(
            ingest, "_yt_dlp_exe", return_value="yt-dlp"
        ):
            ingest._download_with_ytdlp("https://youtu.be/Tsv8UGqDibc", Path(tmp), browser="", use_cookies=False)
            ingest._download_with_ytdlp("https://www.bilibili.com/video/BV1HsUizkEu7", Path(tmp), browser="", use_cookies=False)

        yt_cmd, bili_cmd = captured_cmds[0], captured_cmds[1]
        self.assertEqual(yt_cmd[yt_cmd.index("--sub-langs") + 1], "en,en-orig,zh-Hans,zh-CN")
        self.assertEqual(bili_cmd[bili_cmd.index("--sub-langs") + 1], "zh.*,ai-zh,en.*,all,-danmaku")

    def test_7f_planner_sanitize_preserves_ui_path(self) -> None:
        frame = ingest.ExtractedFrame(
            timestamp_sec=10.0,
            timestamp_label="00:10",
            rel_path="frames/frame_001_00m10s.jpg",
            abs_path=Path("frames/frame_001_00m10s.jpg"),
        )
        raw_step = GuideStep(
            index=1,
            title="开启防穿插",
            timestamp_sec=10.0,
            action_type="ocr_text",
            target="一个非常长的容易触发清洗规则的目标描述参数",
            ui_path=["Offsetting", "Collisions and Limits", "Detect Collisions"],
            params=[StepParam(name="Detect Collisions", value="On")],
            frame_file="frames/frame_001_00m10s.jpg",
        )
        cleaned = planner._sanitize_steps([raw_step], [frame])
        self.assertEqual(len(cleaned), 1)
        self.assertEqual(
            cleaned[0].ui_path,
            ["Offsetting", "Collisions and Limits", "Detect Collisions"],
        )
        self.assertEqual(cleaned[0].target, "Detect Collisions")

    def test_7g_hou_readonly_bridge_exact_snapshot_schema(self) -> None:
        step = _make_bevel_step(
            {
                "context": "SOP",
                "required": {
                    "node_types": ["box", "polybevel"],
                    "connections": [
                        {"from_type": "box", "from_output": 0, "to_type": "polybevel", "to_input": 0}
                    ],
                    "display_node_type": "polybevel",
                    "params": [
                        {"node_type": "polybevel", "parm": "detectcollisions", "op": "truthy", "label": "Detect Collisions"},
                        {"node_type": "polybevel", "parm": "offset", "op": "changed", "label": "Distance"},
                    ],
                },
                "adjustable": [
                    {"node_type": "polybevel", "parm": "offset", "reference": 0.05, "min": 0.01, "max": 0.2, "label": "Distance"}
                ],
                "check_target_parm": {"node_type": "polybevel", "parm": "detectcollisions"},
            }
        )
        focus_types, focus_parms = extract_focus_hints(step)
        self.assertIn("polybevel", focus_types)
        self.assertIn("detectcollisions", focus_parms)
        self.assertIn("offset", focus_parms)

        # Exact schema emitted by bridges/houdini/hou_readonly_bridge.py
        bridge_snapshot = {
            "ok": True,
            "timestamp": 1735150000.0,
            "software": "houdini",
            "version": "22.0.0",
            "network_path": "/obj/geo1",
            "network_category": "Sop",
            "selected_nodes": [
                {"name": "polybevel1", "path": "/obj/geo1/polybevel1", "type": "polybevel::3.0", "base_type": "polybevel"}
            ],
            "nodes": [
                {
                    "name": "box1",
                    "path": "/obj/geo1/box1",
                    "type": "box",
                    "base_type": "box",
                    "display_flag": False,
                    "render_flag": False,
                    "bypass": False,
                    "warnings": [],
                    "errors": [],
                    "inputs": [],
                    "parms": {},
                },
                {
                    "name": "polybevel1",
                    "path": "/obj/geo1/polybevel1",
                    "type": "polybevel::3.0",
                    "base_type": "polybevel",
                    "display_flag": True,
                    "render_flag": True,
                    "bypass": False,
                    "warnings": [],
                    "errors": [],
                    "inputs": [
                        {"input_index": 0, "from_name": "box1", "from_type": "box", "from_output": 0}
                    ],
                    "parms": {
                        "detectcollisions": {
                            "value": 1,
                            "label": "Detect Collisions",
                            "is_default": False,
                            "folders": [{"name": "Offsetting", "type": "Tabs", "index": 0, "expanded": True}],
                            "all_folders_expanded": True,
                        },
                        "offset": {
                            "value": 0.05,
                            "label": "Distance",
                            "is_default": False,
                            "folders": [],
                            "all_folders_expanded": True,
                        },
                    },
                },
            ],
            "connections": [
                {
                    "from_name": "box1",
                    "from_type": "box",
                    "from_output": 0,
                    "to_name": "polybevel1",
                    "to_type": "polybevel::3.0",
                    "to_input": 0,
                }
            ],
            "parm_pane_rect": [1200, 80, 1900, 800],
            "warnings": [],
            "errors": [],
        }

        res = check_step(step, None, bridge_snapshot)
        self.assertEqual(res.status, "matched")
        self.assertEqual(res.issues, [])
        # Ensure /obj/geo1 paths do not leak into minimal_diff_payload
        self.assertNotIn("/obj/geo1", json.dumps(res.minimal_diff_payload, ensure_ascii=False))


if __name__ == "__main__":
    unittest.main()
