"""Regression & unit tests for Wisp overlay locator, hotkeys, HUD feedback, and runner check loop."""

from __future__ import annotations

import sys
import threading
import time
import unittest
from dataclasses import dataclass
from pathlib import Path
from unittest import mock

import numpy as np
from pynput import keyboard

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from core.models import Guide, GuideStep, StepParam
from overlay.hotkeys import GlobalHotkeyMonitor
from overlay.locator import (
    LocateHit,
    _build_query_variants,
    _choose_local_roi,
    _score_text_match,
    is_target_window_foreground,
    locate_progressive_target,
    locate_text_on_screen,
    split_ui_path,
)
from overlay.runner import WispOverlayController


def _dummy_bgr(rect: tuple[int, int, int, int]) -> tuple[np.ndarray, tuple[int, int]]:
    x1, y1, x2, y2 = rect
    w = max(20, x2 - x1)
    h = max(20, y2 - y1)
    return np.zeros((h, w, 3), dtype=np.uint8), (x1, y1)


def _make_ocr_box(x1: float, y1: float, x2: float, y2: float) -> list[list[float]]:
    return [[x1, y1], [x2, y1], [x2, y2], [x1, y2]]


class _FakeOcrEngine:
    """Configurable mock RapidOCR engine."""

    def __init__(self, items: list[tuple[list[list[float]], str, float]]) -> None:
        self.items = items
        self.calls = 0

    def __call__(self, _img: np.ndarray):
        self.calls += 1
        return list(self.items), None


class TestLocatorScoringAndRoi(unittest.TestCase):
    """Regression 1 & 2: strict scoring rules, menu ROI narrowing, and no path flattening."""

    def test_regression_001_menu_path_never_matches_effect_controls(self) -> None:
        """'效果 > 模糊和锐化 > 方向模糊' must NEVER mis-highlight '效果控件'."""
        # Exact-preferred score must be penalized far below 0.92 and below threshold
        score = _score_text_match("效果控件", ["效果"], exact_preferred=True)
        self.assertLess(score, 0.78)
        self.assertNotAlmostEqual(score, 0.92, places=2)
        self.assertEqual(_score_text_match("效果", ["效果"], exact_preferred=True), 1.0)

        ae_profile = {
            "id": "ae",
            "name": "Adobe After Effects",
            "window_title_keywords": ["After Effects"],
            "ocr_regions": {"param_panel": [0.0, 0.04, 0.36, 0.72]},
        }
        fake_ocr = _FakeOcrEngine([(_make_ocr_box(10, 10, 90, 32), "效果控件", 0.99)])

        with (
            mock.patch("overlay.locator._grab_region_bgr", side_effect=_dummy_bgr),
            mock.patch("overlay.locator.get_ocr_engine", return_value=fake_ocr),
        ):
            hit = locate_text_on_screen(
                "效果 > 模糊和锐化 > 方向模糊",
                panel_hint="顶部菜单",
                profile=ae_profile,
                win_rect=(0, 0, 1920, 1080),
            )
            self.assertIsNone(hit, "Must NOT highlight '效果控件' when searching top menu path '效果 > 模糊和锐化 > 方向模糊'")

    def test_regression_002_short_noise_et_never_matches_detect_collisions(self) -> None:
        """Short OCR noise 'et' must score 0.0 against 'Detect Collisions' and never be highlighted."""
        self.assertEqual(_score_text_match("et", ["Detect Collisions"]), 0.0)
        self.assertEqual(_score_text_match("et", ["Detect Collisions"], exact_preferred=True), 0.0)
        # Single CJK char must also not reverse-match a longer Chinese label
        self.assertEqual(_score_text_match("模", ["方向模糊"]), 0.0)
        # Valid >=60% reverse containment (>=3 Latin chars) should still score well
        self.assertGreaterEqual(_score_text_match("Detect Collision", ["Detect Collisions"]), 0.80)

        houdini_profile = {
            "id": "houdini",
            "name": "SideFX Houdini",
            "window_title_keywords": ["Houdini"],
            "ocr_regions": {"param_panel": [0.55, 0.04, 1.0, 0.56]},
        }
        fake_ocr = _FakeOcrEngine([(_make_ocr_box(20, 40, 44, 58), "et", 0.95)])

        with (
            mock.patch("overlay.locator._grab_region_bgr", side_effect=_dummy_bgr),
            mock.patch("overlay.locator.get_ocr_engine", return_value=fake_ocr),
        ):
            hit = locate_text_on_screen(
                "Detect Collisions",
                panel_hint="Parameters",
                profile=houdini_profile,
                win_rect=(0, 0, 1920, 1080),
            )
            self.assertIsNone(hit, "Must NOT highlight short noise 'et' for 'Detect Collisions'")

    def test_menu_roi_is_strictly_top_left_bar(self) -> None:
        roi = _choose_local_roi((0, 0, 2000, 1000), "顶部菜单", profile=None)
        self.assertEqual(roi, (0, 0, 900, 60))

    def test_build_query_variants_does_not_flatten_hierarchy(self) -> None:
        self.assertEqual(split_ui_path("效果 > 模糊和锐化 > 方向模糊"), ["效果", "模糊和锐化", "方向模糊"])
        variants = _build_query_variants("方向模糊（Directional Blur）")
        self.assertEqual(variants, ["方向模糊（Directional Blur）", "方向模糊"])
        # Ensure parent terms are never injected into single-label variants
        single_variants = _build_query_variants("效果 > 方向模糊")
        self.assertNotIn("效果", single_variants)


class TestProgressiveRelayLocator(unittest.TestCase):
    """Regression 3: ordered progressive relay with and without native folder_chain."""

    def test_folder_chain_collapsed_then_expanded_relay(self) -> None:
        houdini_profile = {
            "id": "houdini",
            "name": "SideFX Houdini",
            "window_title_keywords": ["Houdini"],
            "ocr_regions": {"param_panel": [0.55, 0.04, 1.0, 0.56]},
        }
        explicit_roi = (1100, 60, 1900, 700)
        ui_path = ["Collisions and Limits", "Detect Collisions"]

        # Stage 1: Collisions and Limits is collapsed -> MUST highlight collapsed folder first
        collapsed_chain = [
            {"name": "Collisions and Limits", "type": "collapsible", "expanded": False},
        ]
        ocr_stage1 = _FakeOcrEngine(
            [
                (_make_ocr_box(20, 80, 220, 104), "Collisions and Limits", 0.98),
                # Even if something similar appeared elsewhere in OCR, collapsed rule checks parent ONLY
                (_make_ocr_box(20, 140, 180, 164), "Detect Collisions", 0.99),
            ]
        )
        grabbed_rois_stage1: list[tuple[int, int, int, int]] = []

        def _grab_s1(rect):
            grabbed_rois_stage1.append(rect)
            return _dummy_bgr(rect)

        with (
            mock.patch("overlay.locator._grab_region_bgr", side_effect=_grab_s1),
            mock.patch("overlay.locator.get_ocr_engine", return_value=ocr_stage1),
        ):
            hit1 = locate_progressive_target(
                ui_path=ui_path,
                panel_hint="Parameters",
                profile=houdini_profile,
                win_rect=(0, 0, 1920, 1080),
                explicit_roi=explicit_roi,
                folder_chain=collapsed_chain,
            )

        self.assertIsNotNone(hit1)
        assert hit1 is not None
        self.assertEqual(hit1.relay_stage, "expand_parent")
        self.assertEqual(hit1.matched_text, "Collisions and Limits")
        self.assertIn("Collisions and Limits", hit1.relay_hint)
        self.assertEqual(grabbed_rois_stage1, [explicit_roi])

        # Stage 2: Collisions and Limits is expanded -> MUST highlight leaf 'Detect Collisions'
        expanded_chain = [
            {"name": "Collisions and Limits", "type": "collapsible", "expanded": True},
        ]
        ocr_stage2 = _FakeOcrEngine(
            [
                (_make_ocr_box(20, 80, 220, 104), "Collisions and Limits", 0.98),
                (_make_ocr_box(36, 130, 200, 154), "Detect Collisions", 0.97),
            ]
        )

        with (
            mock.patch("overlay.locator._grab_region_bgr", side_effect=_dummy_bgr),
            mock.patch("overlay.locator.get_ocr_engine", return_value=ocr_stage2),
        ):
            hit2 = locate_progressive_target(
                ui_path=ui_path,
                panel_hint="Parameters",
                profile=houdini_profile,
                win_rect=(0, 0, 1920, 1080),
                explicit_roi=explicit_roi,
                folder_chain=expanded_chain,
            )

        self.assertIsNotNone(hit2)
        assert hit2 is not None
        self.assertEqual(hit2.relay_stage, "target")
        self.assertEqual(hit2.matched_text, "Detect Collisions")
        self.assertEqual(hit2.relay_hint, "")

    def test_collapsed_parent_missing_never_scans_full_window(self) -> None:
        explicit_roi = (1100, 60, 1900, 700)
        collapsed_chain = [{"name": "Collisions and Limits", "type": "collapsible", "expanded": False}]
        grabbed: list[tuple[int, int, int, int]] = []

        def _grab(rect):
            grabbed.append(rect)
            return _dummy_bgr(rect)

        with (
            mock.patch("overlay.locator._grab_region_bgr", side_effect=_grab),
            mock.patch("overlay.locator.get_ocr_engine", return_value=_FakeOcrEngine([])),
        ):
            hit = locate_progressive_target(
                ui_path=["Collisions and Limits", "Detect Collisions"],
                win_rect=(0, 0, 1920, 1080),
                explicit_roi=explicit_roi,
                folder_chain=collapsed_chain,
            )

        self.assertIsNone(hit)
        self.assertEqual(grabbed, [explicit_roi])

    def test_generic_menu_progressive_relay_walks_child_to_parent(self) -> None:
        """Without folder_chain, relay checks leaf first, then deepest visible parent."""
        ae_profile = {
            "id": "ae",
            "window_title_keywords": ["After Effects"],
            "ocr_regions": {"param_panel": [0.0, 0.04, 0.36, 0.72]},
        }
        # Only top-bar '效果' is visible on screen
        ocr_top_only = _FakeOcrEngine([(_make_ocr_box(180, 8, 220, 26), "效果", 0.99)])
        with (
            mock.patch("overlay.locator._grab_region_bgr", side_effect=_dummy_bgr),
            mock.patch("overlay.locator.get_ocr_engine", return_value=ocr_top_only),
        ):
            hit = locate_progressive_target(
                ui_path=["效果", "模糊和锐化", "方向模糊"],
                panel_hint="顶部菜单",
                profile=ae_profile,
                win_rect=(0, 0, 1920, 1080),
            )
        self.assertIsNotNone(hit)
        assert hit is not None
        self.assertEqual(hit.relay_stage, "expand_parent")
        self.assertEqual(hit.matched_text, "效果")
        self.assertIn("模糊和锐化", hit.relay_hint)


class TestForegroundAndHotkeys(unittest.TestCase):
    """Regression 4: foreground window gating & Alt+K check hotkey."""

    def test_is_target_window_foreground_empty_keywords_returns_true(self) -> None:
        self.assertTrue(is_target_window_foreground({"window_title_keywords": []}))
        self.assertTrue(is_target_window_foreground(None))

    def test_hotkey_monitor_respects_foreground_guard_and_alt_k(self) -> None:
        events: list[str] = []
        fg_state = {"is_fg": False}

        mon = GlobalHotkeyMonitor(
            on_step_hotkey=lambda: events.append("step_hotkey"),
            on_next=lambda: events.append("next"),
            on_prev=lambda: events.append("prev"),
            on_relocate=lambda: events.append("relocate"),
            on_copy=lambda: events.append("copy"),
            on_spotlight=lambda on: events.append(f"spot:{on}"),
            on_quit=lambda: events.append("quit"),
            on_check_step=lambda: events.append("check_step"),
            can_trigger_step_hotkey=lambda: fg_state["is_fg"],
        )
        mon.set_expected_hotkey("Ctrl+Y")

        # 1. Target window NOT foreground -> Ctrl+Y must be silently ignored
        mon._handle_press(keyboard.Key.ctrl_l)
        mon._handle_press(keyboard.KeyCode.from_vk(0x59))  # Y
        mon._handle_release(keyboard.KeyCode.from_vk(0x59))
        mon._handle_release(keyboard.Key.ctrl_l)
        self.assertEqual(events, [])

        # 2. Target window IS foreground -> Ctrl+Y triggers on_step_hotkey
        fg_state["is_fg"] = True
        mon._handle_press(keyboard.Key.ctrl_l)
        mon._handle_press(keyboard.KeyCode.from_vk(0x59))  # Y
        mon._handle_release(keyboard.KeyCode.from_vk(0x59))
        mon._handle_release(keyboard.Key.ctrl_l)
        self.assertEqual(events, ["step_hotkey"])

        # 3. Alt+K triggers on_check_step even when fg_state is False
        fg_state["is_fg"] = False
        mon._handle_press(keyboard.Key.alt_l)
        mon._handle_press(keyboard.KeyCode.from_vk(0x4B))  # K
        mon._handle_release(keyboard.KeyCode.from_vk(0x4B))
        mon._handle_release(keyboard.Key.alt_l)
        self.assertEqual(events, ["step_hotkey", "check_step"])


class _FakeCanvas:
    def __init__(self) -> None:
        self.flashes: list[float] = []
        self.highlights: list[tuple] = []

    def flash_success(self, duration_sec: float = 0.42) -> None:
        self.flashes.append(duration_sec)

    def set_highlight(self, rect, label: str = "") -> None:
        self.highlights.append((rect, label))

    def clear(self) -> None:
        pass


class _FakeHud:
    def __init__(self) -> None:
        self.statuses: list[tuple[str, str | None]] = []
        self.feedbacks: list[tuple[str, str, str, str]] = []
        self.cleared = 0

    def set_status(self, text: str, color: str | None = None) -> None:
        self.statuses.append((text, color))

    def set_feedback(self, status: str, headline: str, detail: str, source: str = "") -> None:
        self.feedbacks.append((status, headline, detail, source))

    def clear_feedback(self) -> None:
        self.cleared += 1


class _FakeRoot:
    def __init__(self) -> None:
        self.after_calls: list[tuple[int, object]] = []

    def after(self, delay_ms: int, fn) -> None:
        self.after_calls.append((delay_ms, fn))
        if delay_ms == 0:
            fn()


@dataclass
class _FakeFeedback:
    status: str
    headline: str
    summary: str
    impact: str
    suggestion: str
    source: str = "rule"


class TestRunnerNoAutoAdvanceAndCheckLoop(unittest.TestCase):
    """Regression 5: hotkey press never auto-advances; check_current_step runs full closed loop."""

    def _make_stub_controller(self) -> WispOverlayController:
        ctrl = WispOverlayController.__new__(WispOverlayController)
        ctrl.guide = Guide(
            id="test_guide",
            profile_id="houdini",
            software_name="SideFX Houdini",
            title="Houdini Test",
            steps=[
                GuideStep(
                    index=1,
                    title="新建节点",
                    action_type="hotkey",
                    target="Ctrl+Y",
                    instruction="按下快捷键创建节点",
                ),
                GuideStep(
                    index=2,
                    title="调整碰撞",
                    action_type="ocr_text",
                    target="Collisions and Limits > Detect Collisions",
                    panel="Parameters",
                    params=[StepParam(name="docollisions", value="1")],
                ),
            ],
        )
        ctrl.profile = {"id": "houdini", "name": "SideFX Houdini", "window_title_keywords": ["Houdini"]}
        ctrl.accent = "#FC8181"
        ctrl.step_idx = 0
        ctrl._spotlight_on = False
        ctrl._locate_seq = 0
        ctrl._check_seq = 0
        ctrl._shutting_down = False
        ctrl._step_before_snapshots = {0: {"nodes": []}}
        ctrl._mcp_client = None
        ctrl.root = _FakeRoot()  # type: ignore[assignment]
        ctrl.canvas = _FakeCanvas()  # type: ignore[assignment]
        ctrl.hud = _FakeHud()  # type: ignore[assignment]
        return ctrl

    def test_hotkey_press_never_auto_advances_step(self) -> None:
        ctrl = self._make_stub_controller()
        self.assertEqual(ctrl.step_idx, 0)

        ctrl._on_expected_hotkey_pressed()

        # Must stay on step 0, schedule NO auto-advance, and NEVER flash green success on hotkey clue alone!
        self.assertEqual(ctrl.step_idx, 0)
        delayed_calls = [c for c in ctrl.root.after_calls if c[0] > 0]
        self.assertEqual(delayed_calls, [], "Hotkey press must NOT schedule auto-advance timer")
        self.assertEqual(len(ctrl.canvas.flashes), 0)
        self.assertTrue(any("Alt+K" in msg for msg, _ in ctrl.hud.statuses))

    def test_check_current_step_runs_checker_and_updates_hud_feedback(self) -> None:
        ctrl = self._make_stub_controller()
        done_event = threading.Event()

        orig_set_feedback = ctrl.hud.set_feedback

        def _wrapped_set_feedback(status, headline, detail, source=""):
            orig_set_feedback(status, headline, detail, source)
            if status != "checking":
                done_event.set()

        ctrl.hud.set_feedback = _wrapped_set_feedback  # type: ignore[method-assign]

        fake_mcp = mock.MagicMock()
        fake_mcp.is_available.return_value = True
        fake_mcp.get_step_snapshot.return_value = {"nodes": [{"name": "box1"}]}
        ctrl._mcp_client = fake_mcp

        def _fake_check(step, before_snap, after_snap):
            self.assertEqual(before_snap, {"nodes": []})
            self.assertEqual(after_snap, {"nodes": [{"name": "box1"}]})
            return {"status": "reasonable_deviation"}

        def _fake_explain(step, check_res, use_ai=True):
            self.assertTrue(use_ai)
            return _FakeFeedback(
                status="reasonable_deviation",
                headline="参数略有不同，方向完全正确",
                summary="你将强度调得比教程稍高。",
                impact="运动幅度会更明显。",
                suggestion="当前效果很好，可直接进入下一步。",
                source="ai",
            )

        with mock.patch("overlay.runner._try_load_check_pipeline", return_value=(_fake_check, _fake_explain)):
            ctrl.check_current_step()
            self.assertTrue(done_event.wait(timeout=3.0), "check_current_step worker did not finish in time")

        final_fb = ctrl.hud.feedbacks[-1]
        self.assertEqual(final_fb[0], "reasonable_deviation")
        self.assertEqual(final_fb[1], "参数略有不同，方向完全正确")
        self.assertIn("影响：运动幅度会更明显。", final_fb[2])
        self.assertIn("建议：当前效果很好，可直接进入下一步。", final_fb[2])
        self.assertEqual(final_fb[3], "ai")
        self.assertEqual(len(ctrl.canvas.flashes), 1)

    def test_run_async_locate_uses_houdini_folder_state_relay(self) -> None:
        ctrl = self._make_stub_controller()
        ctrl.step_idx = 1
        step = ctrl.current_step
        # Attach contract attributes dynamically to simulate updated GuideStep
        step.ui_path = ["Collisions and Limits", "Detect Collisions"]  # type: ignore[attr-defined]
        step.expected_state = {  # type: ignore[attr-defined]
            "check_target_parm": {"node_type": "vellumsolver", "parm": "docollisions"}
        }

        done = threading.Event()
        orig_set_hl = ctrl.canvas.set_highlight

        def _wrapped_hl(rect, label=""):
            orig_set_hl(rect, label)
            done.set()

        ctrl.canvas.set_highlight = _wrapped_hl  # type: ignore[method-assign]

        fake_mcp = mock.MagicMock()
        fake_mcp.is_available.return_value = True
        fake_mcp.get_parm_folder_state.return_value = {
            "ok": True,
            "folders": [{"name": "Collisions and Limits", "type": "collapsible", "expanded": False}],
            "all_folders_expanded": False,
            "first_collapsed_folder": "Collisions and Limits",
            "parm_pane_rect": [1100, 60, 1900, 700],
        }
        ctrl._mcp_client = fake_mcp

        fake_ocr = _FakeOcrEngine([(_make_ocr_box(20, 80, 220, 104), "Collisions and Limits", 0.98)])
        with (
            mock.patch("overlay.locator._grab_region_bgr", side_effect=_dummy_bgr),
            mock.patch("overlay.locator.get_ocr_engine", return_value=fake_ocr),
        ):
            ctrl._locate_seq = 1
            ctrl._run_async_locate(1, step, (0, 0, 1920, 1080), matched_app=True)
            self.assertTrue(done.wait(timeout=3.0), "_run_async_locate did not apply highlight in time")

        fake_mcp.get_parm_folder_state.assert_called_once_with(
            parm_name="docollisions",
            node_path="",
            node_type="vellumsolver",
        )
        self.assertEqual(len(ctrl.canvas.highlights), 1)
        _, hl_label = ctrl.canvas.highlights[0]
        self.assertIn("先展开", hl_label)
        self.assertTrue(any("Collisions and Limits" in msg for msg, _ in ctrl.hud.statuses))


class TestHudCardFeedbackWidget(unittest.TestCase):
    """Smoke-test WispHudCard feedback rendering and button callback without leaving windows open."""

    def test_hud_card_render_and_feedback_lifecycle(self) -> None:
        import tkinter as tk
        from overlay.hud_card import WispHudCard

        checked: list[bool] = []
        root = tk.Tk()
        try:
            with mock.patch("overlay.hud_card._show_noactivate"):
                hud = WispHudCard(
                    root=root,
                    guide_title="Houdini 教程",
                    guide_folder=ROOT_DIR,
                    accent_hex="#FC8181",
                    on_prev=lambda: None,
                    on_next=lambda: None,
                    on_relocate=lambda: None,
                    on_toggle_spotlight=lambda: None,
                    on_quit=lambda: None,
                    on_check_step=lambda: checked.append(True),
                )
            step = GuideStep(
                index=1,
                title="开启碰撞检测",
                action_type="ocr_text",
                target="Collisions and Limits > Detect Collisions",
                panel="Parameters",
                instruction="勾选 Detect Collisions",
            )
            step.goal = "让布料在解算时检测与地面碰撞"  # type: ignore[attr-defined]
            step.principle = "未开启碰撞时求解器会跳过碰撞体检测"  # type: ignore[attr-defined]

            hud.render_step(step, total_steps=3)
            self.assertIn("目标：", hud._lbl_goal.cget("text"))
            self.assertIn("原理：", hud._lbl_principle.cget("text"))

            hud.set_feedback("reasonable_deviation", "参数合理微调", "你选择了更细腻的步长", source="ai")
            self.assertEqual(hud._fb_badge.cget("text"), "✦ 合理微调")
            self.assertEqual(hud._fb_source.cget("text"), "AI助教")
            self.assertEqual(hud._fb_badge.cget("fg"), "#63B3ED")

            hud._btn_check.invoke()
            self.assertEqual(checked, [True])

            hud.clear_feedback()
            self.assertEqual(hud._fb_badge.cget("text"), "")
        finally:
            root.destroy()


if __name__ == "__main__":
    unittest.main()
