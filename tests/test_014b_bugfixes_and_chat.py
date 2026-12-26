"""Comprehensive regression tests for Wisp 014-B fixes and in-practice Q&A."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest import mock

import numpy as np
from pynput import keyboard

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from core.gui_mapping.resolver import resolve_houdini_network_target, resolve_target_spec
from core.models import Guide, GuideStep, StepParam
from core.planner import _clean_user_text, _sanitize_expected_state, _sanitize_steps
from core.profiles import load_profile
from core.step_checker import _sanitize_text, check_step
from core.tutor_advisor import explain_check_result
from core.tutor_chat import ask_tutor_chat, build_chat_context
from overlay.hotkeys import GlobalHotkeyMonitor, _normalize_pynput_key, parse_hotkey_combo
from overlay.locator import (
    _expand_param_input_rect,
    _expand_shelf_icon_rect,
    is_cursor_in_expected_panel,
    locate_progressive_target,
    resolve_panel_rect_phys,
)


def _dummy_bgr(rect: tuple[int, int, int, int]) -> tuple[np.ndarray, tuple[int, int]]:
    x1, y1, x2, y2 = rect
    return np.zeros((max(20, y2 - y1), max(20, x2 - x1), 3), dtype=np.uint8), (x1, y1)


class _FakeOcr:
    def __init__(self, items):
        self.items = items

    def __call__(self, _img):
        return list(self.items), None


class Test014BStepCheckerStrictness(unittest.TestCase):
    """Issue #1 & #3: zero-evidence never passes, pwd checks, aliases, and concise diffs."""

    def test_empty_evidence_never_passes_matched(self) -> None:
        # Old #23 bug: adjustable has wrong instance name 'sphere_object1', zero passed_items, zero issues
        step = GuideStep(
            index=23,
            title="移动球体",
            action_type="hint",
            expected_state={
                "required": {},
                "adjustable": [
                    {"node_type": "sphere_object1", "parm": "Translate", "reference": -1.2, "label": "Translate"}
                ],
            },
        )
        snap = {
            "ok": True,
            "network_path": "/obj",
            "nodes": [{"name": "sphere_object1", "type": "geo", "parms": {}}],
            "connections": [],
        }
        res = check_step(step, snap, snap)
        self.assertEqual(res.status, "inconclusive")
        self.assertEqual(res.passed_items, [])
        self.assertTrue(any(i.get("category") == "no_verified_evidence" for i in res.issues))

    def test_network_path_contains_verifies_enter_container(self) -> None:
        step = GuideStep(
            index=2,
            title="双击进入球体内部",
            action_type="ocr_text",
            target="sphere_object1",
            panel="network_view",
            expected_state={
                "required": {
                    "network_path_contains": "sphere_object",
                    "node_types": ["sphere"],
                }
            },
        )
        # Still at /obj -> must fail!
        snap_obj = {
            "ok": True,
            "network_path": "/obj",
            "network_editor_pwd": "/obj",
            "nodes": [{"name": "sphere_object1", "type": "geo", "parms": {}}],
            "connections": [],
        }
        res_fail = check_step(step, None, snap_obj)
        self.assertEqual(res_fail.status, "missing_param")
        self.assertTrue(any(i.get("category") == "wrong_network_context" for i in res_fail.issues))

        # Inside /obj/sphere_object1 with sphere1 -> passes!
        snap_sop = {
            "ok": True,
            "network_path": "/obj/sphere_object1",
            "network_editor_pwd": "/obj/sphere_object1",
            "nodes": [{"name": "sphere1", "type": "sphere", "display_flag": True, "parms": {}}],
            "connections": [],
        }
        res_ok = check_step(step, snap_obj, snap_sop)
        self.assertEqual(res_ok.status, "matched")

    def test_wrong_scale_y_gives_concise_current_vs_target_diff(self) -> None:
        step = GuideStep(
            index=6,
            title="压低Y缩放做飞碟",
            action_type="ocr_text",
            target="Scale",
            panel="parameters",
            expected_state={
                "required": {
                    "node_types": ["transform"],
                    "connections": [{"from_type": "color", "from_output": 0, "to_type": "transform", "to_input": 0}],
                    "display_node_type": "transform",
                    "params": [{"node_type": "transform", "parm": "scale", "expected": [1, 0.3, 1], "op": "eq", "label": "Scale"}],
                }
            },
        )
        snap_wrong = {
            "ok": True,
            "network_path": "/obj/sphere_object1",
            "nodes": [
                {"name": "color1", "type": "color", "display_flag": False, "parms": {}},
                {
                    "name": "transform1",
                    "type": "xform",
                    "display_flag": True,
                    "parms": {
                        "s": {"value": [1.0, 0.4, 1.0], "is_tuple": True, "label": "Scale"},
                        "scale": {"value": 1.0, "label": "Uniform Scale"},
                    },
                },
            ],
            "connections": [
                {"from_name": "color1", "from_type": "color", "from_output": 0, "to_name": "transform1", "to_type": "xform", "to_input": 0}
            ],
        }
        res = check_step(step, None, snap_wrong)
        self.assertEqual(res.status, "missing_param")
        param_issue = next(i for i in res.issues if i.get("category") == "missing_param")
        self.assertIn("0.4", param_issue["concise_diff"])
        self.assertIn("0.3", param_issue["concise_diff"])
        fb = explain_check_result(step, res, use_ai=False)
        self.assertIn("0.4", fb.summary)
        self.assertIn("0.3", fb.summary)
        self.assertNotIn("已做对：", fb.summary)

    def test_houdini_error_sentence_not_over_redacted(self) -> None:
        msg = "Not enough sources specified; connect input 0."
        cleaned = _sanitize_text(msg)
        self.assertNotEqual(cleaned, "<omitted_expression_or_code>")
        self.assertIn("Not enough sources", cleaned)

    def test_uniformscale_and_axis_component_aliases(self) -> None:
        step = GuideStep(
            index=10,
            title="核验变换节点默认与Y轴缩放",
            action_type="ocr_text",
            target="Scale",
            panel="parameters",
            expected_state={
                "required": {
                    "node_types": ["xform"],
                    "params": [
                        {"node_type": "xform", "parm": "uniformscale", "expected": 1, "op": "eq", "label": "Uniform Scale"},
                        {"node_type": "xform", "parm": "Scale Y", "expected": 0.3, "op": "eq", "label": "Scale Y"},
                    ],
                }
            },
        )
        snap = {
            "ok": True,
            "network_path": "/obj/sphere_object1",
            "nodes": [
                {
                    "name": "transform1",
                    "type": "xform",
                    "parms": {
                        "scale": {"value": 1.0, "label": "Uniform Scale"},
                        "sy": {"value": 0.3, "label": "Scale"},
                    },
                }
            ],
            "connections": [],
        }
        res = check_step(step, None, snap)
        self.assertEqual(res.status, "matched")


class Test014BHotkeysAndPanelGating(unittest.TestCase):
    """Issue #2: Space+G chord parsing, no partial trigger, numpad keys, and panel hit-testing."""

    def test_space_plus_g_requires_space_held_and_ignores_g_alone(self) -> None:
        parsed = parse_hotkey_combo("Space+G")
        self.assertEqual(parsed, (frozenset({"space"}), "g"))
        self.assertEqual(parse_hotkey_combo("Ctrl+Space"), (frozenset({"ctrl"}), "space"))
        self.assertEqual(parse_hotkey_combo("Space"), (frozenset(), "space"))

        fired: list[int] = []
        mon = GlobalHotkeyMonitor(
            on_step_hotkey=lambda: fired.append(1),
            on_next=lambda: None,
            on_prev=lambda: None,
            on_relocate=lambda: None,
            on_copy=lambda: None,
            on_spotlight=lambda _b: None,
            on_quit=lambda: None,
        )
        mon.set_expected_hotkey("Space+G")

        # 1. Press G alone -> MUST NOT fire!
        g_key = keyboard.KeyCode.from_vk(0x47)
        mon._handle_press(g_key)
        mon._handle_release(g_key)
        self.assertEqual(len(fired), 0)

        # 2. Hold Space + Press G -> MUST fire once!
        mon._handle_press(keyboard.Key.space)
        mon._handle_press(g_key)
        # Key-repeat while held -> MUST NOT double-fire
        mon._handle_press(g_key)
        self.assertEqual(len(fired), 1)
        mon._handle_release(g_key)
        mon._handle_release(keyboard.Key.space)

        # 3. After releasing Space, pressing G alone again -> MUST NOT fire!
        mon._handle_press(g_key)
        mon._handle_release(g_key)
        self.assertEqual(len(fired), 1)

    def test_numpad_digits_normalized(self) -> None:
        for digit in range(10):
            mod, key = _normalize_pynput_key(keyboard.KeyCode.from_vk(0x60 + digit))
            self.assertIsNone(mod)
            self.assertEqual(key, str(digit))

    def test_cursor_panel_gating_blocks_wrong_panel(self) -> None:
        anchors = {
            "panes": [
                {"type": "SceneViewer", "is_current": True, "rect_physical": [0, 150, 1400, 1400]},
                {"type": "Parm", "is_current": True, "rect_physical": [1410, 150, 2560, 800]},
                {"type": "NetworkEditor", "is_current": True, "rect_physical": [1410, 810, 2560, 1460]},
            ]
        }
        win = (0, 0, 2560, 1600)
        # Cursor inside Parameters while step expects Scene View -> False
        self.assertFalse(
            is_cursor_in_expected_panel("scene_view", win, ui_anchors=anchors, cursor_pos=(1900, 400))
        )
        # Cursor inside Scene View -> True
        self.assertTrue(
            is_cursor_in_expected_panel("scene_view", win, ui_anchors=anchors, cursor_pos=(600, 700))
        )
        # Panel rect helper returns exact bridge NetworkEditor rect
        self.assertEqual(
            resolve_panel_rect_phys("network_view", win, ui_anchors=anchors),
            (1410, 810, 2560, 1460),
        )


class Test014BGuiMappingRouting(unittest.TestCase):
    """Issue #4: no cross-panel hijack, HOM node/flag/port coords, canvas clip, shelf expand."""

    def test_uniform_scale_not_hijacked_to_left_toolbar_scale_tool(self) -> None:
        profile = load_profile("houdini")
        step = GuideStep(
            index=32,
            title="缩小变换后的球体",
            action_type="ocr_text",
            target="Uniform Scale",
            panel="parameters",
        )
        spec = resolve_target_spec(step, profile)
        self.assertFalse(spec.matched_from_profile)
        self.assertNotEqual(spec.target_id, "houdini.scene.scale_tool")

    def test_hom_network_target_locks_node_flag_port_and_clips_off_canvas(self) -> None:
        anchors = {
            "network_editor": {
                "present": True,
                "pwd": "/obj/sphere_object1",
                "pane_rect_physical": [1743, 846, 2559, 1460],
                "canvas_rect_physical": [1743, 920, 2559, 1460],
                "nodes": [
                    {
                        "name": "sphere1",
                        "type": "sphere",
                        "base_type": "sphere",
                        "in_canvas": False,
                        "rect_physical": [1900, 680, 2030, 715],
                        "display_flag_rect_physical": [2001, 680, 2030, 715],
                        "input_port_rects_physical": [[1957, 664, 1973, 682]],
                        "output_port_rects_physical": [[1957, 713, 1973, 731]],
                    },
                    {
                        "name": "color1",
                        "type": "color",
                        "base_type": "color",
                        "in_canvas": True,
                        "rect_physical": [2090, 960, 2228, 995],
                        "display_flag_rect_physical": [2198, 960, 2228, 995],
                        "input_port_rects_physical": [[2151, 944, 2167, 962]],
                        "output_port_rects_physical": [[2151, 993, 2167, 1011]],
                    },
                ],
            }
        }
        # 1. Blue Display Flag on color1 -> locked directly on display_flag_rect
        step_flag = GuideStep(
            index=30,
            title="把蓝灯切到颜色节点",
            action_type="icon",
            target="蓝灯（Display Flag）",
            panel="network_view",
            expected_state={"required": {"display_node_type": "color"}},
        )
        out_flag = resolve_houdini_network_target(step_flag, anchors)
        self.assertIsNotNone(out_flag)
        assert out_flag is not None
        self.assertEqual(out_flag.state, "target_locked")
        self.assertEqual(out_flag.rect, (2198, 960, 2228, 995))

        # 2. Wire connection -> locked on color1 input port dot
        step_wire = GuideStep(
            index=29,
            title="连接球体到颜色节点",
            action_type="hint",
            target="sphere1 -> color1",
            panel="network_view",
            expected_state={"required": {"connections": [{"from_type": "sphere", "to_type": "color", "to_input": 0}]}},
        )
        out_wire = resolve_houdini_network_target(step_wire, anchors)
        self.assertIsNotNone(out_wire)
        assert out_wire is not None
        self.assertEqual(out_wire.state, "target_locked")
        self.assertEqual(out_wire.rect, (2151, 944, 2167, 962))

        # 3. Off-canvas sphere1 -> MUST NOT draw outside canvas; return expand_parent with H hint
        step_off = GuideStep(
            index=25,
            title="选中球体节点",
            action_type="ocr_text",
            target="sphere1",
            panel="network_view",
        )
        out_off = resolve_houdini_network_target(step_off, anchors)
        self.assertIsNotNone(out_off)
        assert out_off is not None
        self.assertEqual(out_off.state, "expand_parent")
        self.assertEqual(out_off.shortcut_fallback, "H")
        self.assertEqual(out_off.rect, (1743, 920, 2559, 1460))

    def test_shelf_button_expands_upward_to_cover_icon_and_param_expands_right(self) -> None:
        fake_ocr = _FakeOcr([([[75, 95], [131, 95], [131, 120], [75, 120]], "Sphere", 0.99)])
        with (
            mock.patch("overlay.locator._grab_region_bgr", side_effect=_dummy_bgr),
            mock.patch("overlay.locator.get_ocr_engine", return_value=fake_ocr),
        ):
            hit = locate_progressive_target(
                ui_path=["Create", "Sphere"],
                panel_hint="shelf_bar",
                win_rect=(0, 0, 2560, 1600),
                is_shelf_button=True,
                dpi_scale=1.5,
            )
        self.assertIsNotNone(hit)
        assert hit is not None
        # Expanded upward by ~45px (30*1.5) to cover 3D icon above 'Sphere' text without hitting tabs
        self.assertGreater(hit.rect[3] - hit.rect[1], 65)

        p_rect = _expand_param_input_rect((1838, 527, 1957, 557), (1743, 186, 2559, 806), dpi_scale=1.0)
        self.assertGreater(p_rect[2], 2040)


class Test014BTutorialSanitizationAndChat(unittest.TestCase):
    """Issue #5 & #6: clean leaked logs, fix node_type instances, and contextual Q&A."""

    def test_sanitize_steps_strips_review_logs_and_fixes_instance_node_types(self) -> None:
        raw_step = GuideStep(
            index=1,
            title="切换显示旗标到颜色节点",
            action_type="ocr_text",
            target="Uniform Scale",
            instruction="在 Network View 点击显示旗标（数值校正：09:53 视口信息条显示 X=-1.2，14:00 补拍特写确认）。",
            params=[StepParam(name="Rows", value="13（10:46 画面值，补拍特写确认）", note="从补拍帧读取")],
            expected_state={
                "required": {
                    "node_types": ["sphere_object1", "transform1"],
                    "display_node_type": "color1",
                }
            },
        )
        cleaned = _sanitize_steps([raw_step], frames=[])[0]
        self.assertNotIn("数值校正", cleaned.instruction)
        self.assertNotIn("补拍特写", cleaned.instruction)
        self.assertIn("蓝灯（Display Flag）", cleaned.instruction)
        self.assertIn("节点图面板（Network View）", cleaned.instruction)
        self.assertEqual(cleaned.expected_state["required"]["node_types"], ["geo", "xform"])
        self.assertEqual(cleaned.expected_state["required"]["display_node_type"], "color")
        self.assertEqual(_sanitize_expected_state({"required": {"node_types": []}}), {})

    def test_tutor_chat_context_redacts_secrets_and_reflects_state_change(self) -> None:
        guide = Guide(
            id="demo",
            profile_id="houdini",
            software_name="SideFX Houdini",
            title="Walkthrough",
            steps=[
                GuideStep(
                    index=1,
                    title="压低Y缩放做飞碟",
                    action_type="ocr_text",
                    target="Scale",
                    panel="parameters",
                    instruction="把 transform1 的 Scale Y 改为 0.3",
                    principle="压扁 Y 轴把球变成飞碟形状",
                    expected_state={
                        "required": {
                            "node_types": ["xform"],
                            "display_node_type": "xform",
                            "params": [{"node_type": "xform", "parm": "scale", "expected": [1, 0.3, 1], "op": "eq", "label": "Scale"}],
                        }
                    },
                )
            ],
        )
        snap_wrong = {
            "ok": True,
            "network_editor_pwd": "/obj/sphere_object1",
            "selected_nodes": [{"name": "transform1", "base_type": "xform"}],
            "nodes": [
                {
                    "name": "transform1",
                    "type": "xform",
                    "base_type": "xform",
                    "display_flag": True,
                    "parms": {"s": {"value": [1.0, 0.4, 1.0], "is_tuple": True}},
                    "errors": [r"Failed to load C:\Users\secret\file.hip sk-1234567890abcdef"],
                }
            ],
            "connections": [],
        }
        ctx = build_chat_context(guide, 0, snapshot=snap_wrong)
        ctx_str = str(ctx)
        self.assertNotIn("secret", ctx_str)
        self.assertNotIn("sk-1234567890abcdef", ctx_str)

        # Offline deterministic answer changes accurately between wrong and fixed states
        r_wrong = ask_tutor_chat("我哪里错了？", guide, 0, snapshot=snap_wrong, use_ai=False)
        self.assertIn("0.4", r_wrong.answer)
        self.assertIn("0.3", r_wrong.answer)

        snap_fixed = {
            "ok": True,
            "network_editor_pwd": "/obj/sphere_object1",
            "selected_nodes": [{"name": "transform1", "base_type": "xform"}],
            "nodes": [
                {
                    "name": "transform1",
                    "type": "xform",
                    "base_type": "xform",
                    "display_flag": True,
                    "parms": {"s": {"value": [1.0, 0.3, 1.0], "is_tuple": True}},
                }
            ],
            "connections": [],
        }
        r_fixed = ask_tutor_chat("我哪里错了？", guide, 0, snapshot=snap_fixed, use_ai=False)
        self.assertIn("已对齐", r_fixed.answer)

        # Unbridged answer must honestly report not connected
        r_off = ask_tutor_chat("我哪里错了？", guide, 0, snapshot=None, use_ai=False)
        self.assertFalse(r_off.bridge_connected)
        self.assertIn("未连上", r_off.answer)


class Test014BRunnerAndHudRecoverableFocus(unittest.TestCase):
    """Negative assertions for hotkey-without-effect and Q&A drawer recoverable focus."""

    def test_hotkey_triggered_without_houdini_effect_never_passes(self) -> None:
        import threading
        from overlay.runner import WispOverlayController

        class _FakeRoot:
            def __init__(self) -> None:
                self.after_calls: list[tuple[int, object]] = []

            def after(self, ms: int, fn) -> None:
                self.after_calls.append((ms, fn))
                if ms == 0:
                    fn()

        class _FakeCanvas:
            def __init__(self) -> None:
                self.flashes: list[float] = []

            def flash_success(self, sec: float = 0.45) -> None:
                self.flashes.append(sec)

        class _FakeHud:
            def __init__(self) -> None:
                self.statuses: list[str] = []
                self.feedbacks: list[tuple[str, str, str, str]] = []
                self.done = threading.Event()

            def set_status(self, text: str, color=None) -> None:
                self.statuses.append(text)

            def set_feedback(self, status: str, headline: str, detail: str, source: str = "") -> None:
                self.feedbacks.append((status, headline, detail, source))
                if status != "checking":
                    self.done.set()

        step = GuideStep(
            index=1,
            title="撤销移动球体",
            action_type="hotkey",
            target="Ctrl+Z",
            panel="scene_view",
            expected_state={
                "required": {
                    "node_types": ["geo"],
                    "params": [{"node_type": "geo", "parm": "tx", "expected": 0, "op": "eq", "label": "Translate X"}],
                }
            },
        )
        ctrl = WispOverlayController.__new__(WispOverlayController)
        ctrl.guide = Guide(id="g", profile_id="houdini", software_name="Houdini", title="T", steps=[step])
        ctrl.profile = load_profile("houdini")
        ctrl.step_idx = 0
        ctrl._check_seq = 0
        ctrl._shutting_down = False
        ctrl._is_houdini = True
        ctrl._step_before_snapshots = {}
        ctrl._last_check_result = None
        ctrl.root = _FakeRoot()  # type: ignore[assignment]
        ctrl.canvas = _FakeCanvas()  # type: ignore[assignment]
        ctrl.hud = _FakeHud()  # type: ignore[assignment]

        fake_mcp = mock.MagicMock()
        fake_mcp.health.return_value = {"ok": True, "version": "22.0.368"}
        # Key pressed, but Houdini tx is STILL -1.2 (hotkey did NOT take effect!)
        fake_mcp.get_step_snapshot.return_value = {
            "ok": True,
            "network_path": "/obj",
            "nodes": [{"name": "sphere_object1", "type": "geo", "parms": {"tx": {"value": -1.2}}}],
            "connections": [],
        }
        ctrl._mcp_client = fake_mcp

        ctrl._on_expected_hotkey_pressed()
        # Delayed 450ms state check should be scheduled, and NO green flash yet
        delayed = [(ms, fn) for ms, fn in ctrl.root.after_calls if ms == 450]
        self.assertEqual(len(delayed), 1)
        self.assertEqual(len(ctrl.canvas.flashes), 0)

        # Fire the 450ms check callback
        delayed[0][1]()
        self.assertTrue(ctrl.hud.done.wait(timeout=3.0))
        final_status, final_head, _, _ = ctrl.hud.feedbacks[-1]
        self.assertEqual(final_status, "missing_param")
        self.assertIn("尚未生效", final_head)
        self.assertEqual(len(ctrl.canvas.flashes), 0)
        self.assertEqual(ctrl.step_idx, 0)

    def test_hud_chat_drawer_recovers_noactivate_on_submit_esc_collapse_and_destroy(self) -> None:
        import tkinter as tk
        from overlay.hud_card import WispHudCard

        asked: list[str] = []
        focus_calls: list[tuple[bool, int]] = []

        def _fake_set_act(_win, activatable: bool, *, restore_hwnd: int = 0) -> int:
            focus_calls.append((activatable, restore_hwnd))
            return 77777 if activatable else 0

        root = tk.Tk()
        try:
            with (
                mock.patch("overlay.hud_card._show_noactivate"),
                mock.patch("overlay.hud_card._set_window_activatable", side_effect=_fake_set_act),
            ):
                hud = WispHudCard(
                    root=root,
                    guide_title="Walkthrough",
                    guide_folder=ROOT_DIR,
                    accent_hex="#FC8181",
                    on_prev=lambda: None,
                    on_next=lambda: None,
                    on_relocate=lambda: None,
                    on_toggle_spotlight=lambda: None,
                    on_quit=lambda: None,
                    on_ask_tutor=lambda q: asked.append(q),
                )
                # 1. Quick-question pill must NEVER activate window
                hud._quick_ask_tutor("这个节点干嘛的？")
                self.assertEqual(asked, ["这个节点干嘛的？"])
                self.assertEqual(focus_calls, [])
                hud.set_chat_busy(False)

                # 2. Enter typing -> submit -> immediately restores NOACTIVATE + restores Houdini HWND 77777
                hud._enter_chat_typing_mode()
                hud._chat_entry.insert(0, "为什么还是圆球？")
                hud._submit_chat_entry()
                self.assertEqual(asked[-1], "为什么还是圆球？")
                self.assertEqual(focus_calls[-2], (True, 0))
                self.assertEqual(focus_calls[-1], (False, 77777))
                self.assertEqual(str(hud._chat_entry.cget("state")), "disabled")
                hud.set_chat_busy(False)

                # 3. Enter typing -> Esc -> restores NOACTIVATE + HWND 77777
                hud._enter_chat_typing_mode()
                hud._exit_chat_typing_mode()
                self.assertEqual(focus_calls[-1], (False, 77777))

                # 4. Enter typing -> collapse drawer -> restores NOACTIVATE + HWND 77777
                hud._enter_chat_typing_mode()
                hud.toggle_chat_drawer(False)
                self.assertEqual(focus_calls[-1], (False, 77777))
        finally:
            try:
                root.destroy()
            except Exception:
                pass


if __name__ == "__main__":
    unittest.main()
