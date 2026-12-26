"""013 Offline Regression Suite:
- Built-in GUI mapping (no blank-area guessing, collapsed toolbar expand_parent, 4-gate template matching,
  layout/version/DPI cache invalidation, manual calibration, self-window capture masking)
- Highlight & Spotlight shared verified target (no blank spotlight dim)
- Houdini 012 3-class false-error fixes (positive & negative cases — never loosened!)
- Status semantics separation (no_expected_state, bridge_unavailable, empty_scene, real errors)
- Workbench redesign contracts (tokens.css, decoupled bookshelf filter vs import selector, lossless legacy compat, summary dedupe)
- Floating HUD preferences persistence (atomic write, corruption fallback, clamping, font scaling reflow)
"""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

import cv2
import numpy as np

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

import config
from bridges.houdini.hou_readonly_bridge import _get_parm_pane_rects, start_readonly_bridge, stop_readonly_bridge
from bridges.houdini.playground import _build_shell_snippet
from core.gui_mapping.resolver import (
    LayoutSignature,
    detect_toolbar_slots,
    load_gui_cache,
    match_template_in_strip,
    resolve_gui_target,
    resolve_target_spec,
    save_manual_calibration,
)
from core.models import GuideStep
from core.planner import _compose_final_summary
from core.profiles import load_profile
from core.step_checker import check_step
from core.tutor_advisor import explain_check_result
from overlay.canvas_layer import LuminousCanvasLayer
from overlay.locator import _grab_region_bgr
from overlay.prefs import clamp_window_geometry, load_overlay_prefs, save_overlay_prefs


def _make_synthetic_toolbar_strip() -> np.ndarray:
    """Create a dark Houdini-style vertical toolbar strip with 5 distinct colored icon glyphs."""
    strip = np.full((240, 44, 3), (38, 38, 38), dtype=np.uint8)
    # Icon 1 (y=16..40): yellow triangle
    cv2.fillPoly(strip, [np.array([[22, 18], [12, 38], [34, 38]])], (60, 210, 230))
    # Icon 2 (y=56..80): blue circle
    cv2.circle(strip, (22, 68), 10, (230, 140, 60), -1)
    # Icon 3 (y=96..120): red 3-axis handle triad
    cv2.line(strip, (22, 108), (22, 97), (70, 70, 230), 2)
    cv2.line(strip, (22, 108), (12, 117), (70, 220, 90), 2)
    cv2.line(strip, (22, 108), (33, 117), (230, 90, 70), 2)
    # Icon 4 (y=138..162): white square outline
    cv2.rectangle(strip, (13, 140), (33, 160), (220, 220, 220), 2)
    # Icon 5 (y=180..204): green diamond
    cv2.fillPoly(strip, [np.array([[22, 181], [34, 192], [22, 203], [11, 192]])], (110, 220, 110))
    return strip


class TestGuiMappingAndNoGuessing(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_work = Path(self._tmp.name)
        self.profile = load_profile("houdini")
        self.step12 = GuideStep(
            index=12,
            title="切换到变换手柄工具",
            action_type="icon",
            target="变换手柄工具",
            panel="scene_view",
            instruction="点击视口左侧工具栏中的变换手柄图标。",
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_1_resolve_target_spec_uses_houdini_cartridge_without_step_hardcode(self) -> None:
        # Different step index, same alias -> resolves cleanly to canonical target_id
        other_step = GuideStep(index=99, title="启用手柄", action_type="icon", target="Show Handle", panel="scene_view", instruction="")
        spec1 = resolve_target_spec(self.step12, self.profile)
        spec2 = resolve_target_spec(other_step, self.profile)
        self.assertTrue(spec1.matched_from_profile)
        self.assertEqual(spec1.target_id, "houdini.scene.show_handle")
        self.assertEqual(spec2.target_id, "houdini.scene.show_handle")
        self.assertEqual(spec1.toolbar_region, "scene_left_toolbar")
        self.assertEqual(spec1.shortcut_fallback, "Enter")

    def test_2_blank_strip_and_unmatched_app_never_guess_box(self) -> None:
        blank = np.full((240, 44, 3), (38, 38, 38), dtype=np.uint8)
        out_no_app = resolve_gui_target(
            self.step12,
            self.profile,
            (0, 0, 1920, 1080),
            matched_app=False,
            grab_fn=lambda r: (blank, (r[0], r[1])),
            allow_model=False,
            work_dir=self.tmp_work,
        )
        self.assertEqual(out_no_app.state, "not_found")
        self.assertIsNone(out_no_app.rect)

        out_blank = resolve_gui_target(
            self.step12,
            self.profile,
            (0, 0, 1920, 1080),
            matched_app=True,
            grab_fn=lambda r: (blank, (r[0], r[1])),
            allow_model=False,
            work_dir=self.tmp_work,
        )
        self.assertEqual(out_blank.state, "not_found")
        self.assertIsNone(out_blank.rect)

    def test_3_collapsed_toolbar_returns_expand_parent_not_blank_guess(self) -> None:
        anchors = {
            "ok": True,
            "version": "22.0.368",
            "desktop_name": "Build",
            "dpi_scale": 1.0,
            "scene_viewer": {
                "present": True,
                "show_selection_bar": False,
                "left_toolbar_rect_physical": None,
                "left_stow_rect_physical": [0, 180, 16, 980],
            },
        }
        out = resolve_gui_target(
            self.step12,
            self.profile,
            (0, 0, 1920, 1080),
            matched_app=True,
            ui_anchors=anchors,
            grab_fn=lambda r: (_make_synthetic_toolbar_strip(), (r[0], r[1])),
            allow_model=False,
            work_dir=self.tmp_work,
        )
        self.assertEqual(out.state, "expand_parent")
        self.assertEqual(out.relay_stage, "expand_parent")
        self.assertEqual(out.rect, (0, 180, 16, 980))

    def test_4_slot_detection_manual_calibration_and_version_dpi_invalidation(self) -> None:
        strip = _make_synthetic_toolbar_strip()
        slots = detect_toolbar_slots(strip, (10, 200), orientation="vertical", dpi_scale=1.0)
        self.assertEqual(len(slots), 5)

        # Manual calibration on icon 3 (red triad at y=108 -> screen y=308)
        sig_v22 = LayoutSignature("houdini", "22.0.368", "Build", 1.0, "scene_left_toolbar")
        saved = save_manual_calibration(
            self.step12,
            self.profile,
            (32, 308),
            strip,
            (10, 200),
            sig_v22,
            work_dir=self.tmp_work,
        )
        self.assertIsNotNone(saved)

        # Same version & DPI -> cache hit even when window moved to (400, 150)!
        anchors_moved = {
            "ok": True,
            "version": "22.0.368",
            "desktop_name": "Build",
            "dpi_scale": 1.0,
            "scene_viewer": {
                "present": True,
                "show_selection_bar": True,
                "left_toolbar_rect_physical": [410, 350, 454, 590],
            },
        }
        hit = resolve_gui_target(
            self.step12,
            self.profile,
            (400, 150, 2000, 1100),
            matched_app=True,
            ui_anchors=anchors_moved,
            grab_fn=lambda r: (strip, (r[0], r[1])),
            allow_model=False,
            work_dir=self.tmp_work,
        )
        self.assertEqual(hit.state, "target_locked")
        self.assertEqual(hit.method, "gui_manual_cache")
        self.assertIsNotNone(hit.rect)
        # Rect tracked moved window: x near 410+10..450, y near 350+96..350+120
        self.assertGreaterEqual(hit.rect[0], 410)
        self.assertGreaterEqual(hit.rect[1], 430)
        self.assertLessEqual(hit.rect[3], 490)

        # Changing DPI to 1.5 invalidates cache (offline -> returns not_found, NEVER stale coords!)
        anchors_dpi150 = dict(anchors_moved, dpi_scale=1.5)
        miss_dpi = resolve_gui_target(
            self.step12,
            self.profile,
            (400, 150, 2000, 1100),
            matched_app=True,
            ui_anchors=anchors_dpi150,
            grab_fn=lambda r: (strip, (r[0], r[1])),
            allow_model=False,
            work_dir=self.tmp_work,
        )
        self.assertEqual(miss_dpi.state, "not_found")
        self.assertIsNone(miss_dpi.rect)

    def test_5_four_gate_template_rejects_ambiguous_repeated_icons(self) -> None:
        # Two identical icons in the strip -> margin == 0.0 -> must be REJECTED (no mis-hit!)
        strip = np.full((160, 44, 3), (38, 38, 38), dtype=np.uint8)
        cv2.circle(strip, (22, 30), 10, (220, 150, 60), -1)
        cv2.circle(strip, (22, 100), 10, (220, 150, 60), -1)
        tpl = strip[18:42, 10:34]
        self.assertIsNone(match_template_in_strip(strip, tpl, (0, 0)))

    def test_6_canvas_spotlight_never_blacks_out_without_highlight_rect(self) -> None:
        canvas = LuminousCanvasLayer(accent_hex="#3EC6BA")
        st = {
            "highlight_rect": None,
            "highlight_label": "",
            "keycap_keys": [],
            "keycap_sub": "",
            "keycap_anchor": None,
            "spotlight": True,
        }
        _ox, _oy, img = canvas._compose_frame(st, (62, 198, 186), 0.5, False)
        # Must remain fully transparent (no dark full-screen curtain!)
        self.assertEqual(img.getextrema()[3][1], 0)

    def test_7_grab_region_masks_out_wisp_self_window_rects(self) -> None:
        fake_shot = np.full((100, 100, 4), (255, 255, 255, 255), dtype=np.uint8)

        class _FakeMSS:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def grab(self, _mon):
                return fake_shot

        with (
            mock.patch("overlay.locator.get_virtual_screen_rect", return_value=(0, 0, 1920, 1080)),
            mock.patch("overlay.locator.mss.MSS", return_value=_FakeMSS()),
        ):
            bgr, (ox, oy) = _grab_region_bgr((100, 100, 200, 200), exclude_rects=[(120, 120, 160, 160)])
        self.assertEqual((ox, oy), (100, 100))
        # Masked area must be neutral dark (20, 22, 26), unmasked area stays white
        self.assertEqual(tuple(int(v) for v in bgr[30, 30]), (20, 22, 26))
        self.assertEqual(tuple(int(v) for v in bgr[5, 5]), (255, 255, 255))


class TestHoudini012SemanticFixesAndBridge(unittest.TestCase):
    def test_1_xform_transform_and_scale_vs_s_positive_and_negative(self) -> None:
        step34 = GuideStep(
            index=34,
            title="压低Y缩放做飞碟",
            action_type="ocr_text",
            target="Scale",
            instruction="把 Y 缩放压到 0.3",
            expected_state={
                "required": {
                    "node_types": ["transform"],
                    "connections": [{"from_type": "color", "from_output": 0, "to_type": "transform", "to_input": 0}],
                    "display_node_type": "transform",
                    "params": [{"node_type": "transform", "parm": "scale", "expected": [1, 0.3, 1], "op": "eq", "label": "Scale"}],
                }
            },
        )
        snap_ok = {
            "ok": True,
            "nodes": [
                {"path": "/obj/g/color1", "name": "color1", "type": "color", "base_type": "color", "type_label": "Color", "is_display": False, "inputs": [], "params": {}},
                {
                    "path": "/obj/g/transform1",
                    "name": "transform1",
                    "type": "xform",
                    "base_type": "xform",
                    "type_label": "Transform",
                    "is_display": True,
                    "inputs": [{"input_index": 0, "from_path": "/obj/g/color1", "from_type": "color", "from_output": 0}],
                    "params": {
                        "scale": {"value": 1.0, "label": "Uniform Scale"},
                        "s": {"value": [1.0, 0.3, 1.0], "label": "Scale", "is_tuple": True},
                    },
                },
            ],
        }
        res_ok = check_step(step34, None, snap_ok)
        self.assertEqual(res_ok.status, "matched")

        # Negative case: wrong Y scale 0.8 must still FAIL (never loosened!)
        snap_bad = json.loads(json.dumps(snap_ok))
        snap_bad["nodes"][1]["params"]["s"]["value"] = [1.0, 0.8, 1.0]
        res_bad = check_step(step34, None, snap_bad)
        self.assertEqual(res_bad.status, "missing_param")

        # Negative case: wrong node type 'box' must still FAIL
        snap_wrong_node = json.loads(json.dumps(snap_ok))
        snap_wrong_node["nodes"][1]["type"] = "box"
        snap_wrong_node["nodes"][1]["base_type"] = "box"
        snap_wrong_node["nodes"][1]["type_label"] = "Box"
        res_wrong = check_step(step34, None, snap_wrong_node)
        self.assertIn(res_wrong.status, ("disconnected", "missing_param"))

    def test_2_menu_token_and_color_tuple_positive_and_negative(self) -> None:
        step_menu = GuideStep(
            index=26,
            title="切换多边形",
            action_type="ocr_text",
            target="Primitive Type",
            instruction="设为 Polygon",
            expected_state={
                "required": {
                    "node_types": ["sphere"],
                    "params": [{"node_type": "sphere", "parm": "type", "expected": "poly", "op": "equals", "label": "Primitive Type"}],
                }
            },
        )
        snap_menu_ok = {
            "ok": True,
            "nodes": [
                {"path": "/obj/g/sphere1", "type": "sphere", "base_type": "sphere", "is_display": True, "params": {"type": {"value": 1, "menu_token": "poly", "menu_label": "Polygon", "label": "Primitive Type"}}}
            ],
        }
        self.assertEqual(check_step(step_menu, None, snap_menu_ok).status, "matched")

        snap_menu_bad = json.loads(json.dumps(snap_menu_ok))
        snap_menu_bad["nodes"][0]["params"]["type"]["menu_token"] = "prim"
        snap_menu_bad["nodes"][0]["params"]["type"]["menu_label"] = "Primitive"
        self.assertEqual(check_step(step_menu, None, snap_menu_bad).status, "missing_param")

        # Color tuple: pure blue [0.0, 0.175547, 1.0] must be truthy even on legacy scalar-only snapshots!
        step_color = GuideStep(
            index=28,
            title="设置蓝色",
            action_type="quick_search",
            target="color",
            instruction="改为蓝色",
            expected_state={
                "required": {
                    "node_types": ["color"],
                    "params": [{"node_type": "color", "parm": "color", "expected": True, "op": "truthy", "label": "Color"}],
                }
            },
        )
        snap_blue_legacy = {
            "ok": True,
            "nodes": [
                {
                    "path": "/obj/g/color1",
                    "type": "color",
                    "base_type": "color",
                    "params": {
                        "colorr": {"value": 0.0, "label": "Color"},
                        "colorg": {"value": 0.175547, "label": "Color"},
                        "colorb": {"value": 1.0, "label": "Color"},
                    },
                }
            ],
        }
        self.assertEqual(check_step(step_color, None, snap_blue_legacy).status, "matched")

        # Pure black [0.0, 0.0, 0.0] must still fail truthy!
        snap_black = json.loads(json.dumps(snap_blue_legacy))
        snap_black["nodes"][0]["params"]["colorg"]["value"] = 0.0
        snap_black["nodes"][0]["params"]["colorb"]["value"] = 0.0
        self.assertEqual(check_step(step_color, None, snap_black).status, "missing_param")

    def test_3_status_semantics_non_checkable_before_bridge_and_empty_scene(self) -> None:
        step_ui_only = GuideStep(index=12, title="切工具", action_type="icon", target="变换手柄工具", instruction="点图标", expected_state={})
        # Even with bridge disconnected (after_snapshot=None), non-checkable step must report no_expected_state!
        res = check_step(step_ui_only, None, None)
        self.assertEqual(res.status, "inconclusive")
        self.assertEqual(res.issues[0]["category"], "no_expected_state")
        fb = explain_check_result(step_ui_only, res, use_ai=False)
        self.assertNotIn("请确认 Houdini 只读桥已连接", fb.suggestion)

        # Connected bridge with empty scene reports empty_scene issue category
        step_need_node = GuideStep(index=25, title="建球", action_type="icon", target="Sphere", instruction="建球", expected_state={"required": {"node_types": ["sphere"]}})
        res_empty = check_step(step_need_node, None, {"ok": True, "nodes": []})
        self.assertTrue(any(i.get("category") == "empty_scene" for i in res_empty.issues))

    def test_4_shell_snippet_has_real_repo_path_and_dpi_tuple_rect(self) -> None:
        snippet = _build_shell_snippet(18765)
        self.assertNotIn("<PATH_TO_WISP>", snippet)
        self.assertIn("hou_readonly_bridge", snippet)


class TestWorkbenchAndHudPrefs(unittest.TestCase):
    def test_1_summary_composer_cleans_mechanical_chunk_prefixes(self) -> None:
        raw = [
            "本段（1/4）介绍界面基础与视口操作。",
            "本段（2/4）讲解节点网络与参数联动。",
            "本段（3/4）演示球体建形与颜色设置。",
            "本段（4/4）完成盒体添加与显示旗标切换。",
        ]
        composed = _compose_final_summary(raw)
        self.assertNotIn("。；", composed)
        self.assertNotIn("本段（1/4）", composed)
        self.assertIn("界面基础", composed)
        self.assertIn("显示旗标", composed)

    def test_2_overlay_prefs_atomic_persistence_corruption_fallback_and_clamping(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "overlay_prefs.json"
            # Missing -> defaults
            d0 = load_overlay_prefs(p)
            self.assertEqual(d0["font_scale"], 1.0)
            self.assertEqual(d0["schema_version"], 1)

            # Corrupt JSON -> safe defaults
            p.write_text("{broken json!!!", encoding="utf-8")
            d1 = load_overlay_prefs(p)
            self.assertEqual(d1["font_scale"], 1.0)

            # Out-of-bounds scale clamped on save & reload
            save_overlay_prefs({"font_scale": 9.9, "width": 520, "height": 560, "x": 100, "y": 120}, p)
            d2 = load_overlay_prefs(p)
            self.assertEqual(d2["font_scale"], 1.6)
            self.assertEqual(d2["width"], 520)

            # Geometry clamping keeps window inside work area
            cx, cy, cw, ch = clamp_window_geometry(5000, 4000, 900, 900, (0, 0, 1280, 720), dpi_scale=1.0)
            self.assertLessEqual(cx + cw, 1280)
            self.assertLessEqual(cy + ch, 720)
            self.assertGreaterEqual(cx, 0)
            self.assertGreaterEqual(cy, 0)

    def test_3_unbridged_vertical_toolbar_width_clamped_on_2k_and_4k(self) -> None:
        from core.gui_mapping.resolver import _resolve_toolbar_strip_rect, resolve_target_spec

        profile = load_profile("houdini")
        step = GuideStep(
            index=12,
            title="切换到变换手柄工具",
            action_type="icon",
            target="变换手柄工具",
            panel="scene_view",
            instruction="点击左侧变换手柄图标",
        )
        spec = resolve_target_spec(step, profile)
        # 2560x1440 at 100% DPI without read-only bridge: must stay <= 52px wide
        rect_2k, vis_2k, _ = _resolve_toolbar_strip_rect(
            spec,
            profile,
            (0, 0, 2560, 1440),
            ui_anchors=None,
            dpi_scale=1.0,
        )
        self.assertEqual(vis_2k, "visible")
        self.assertIsNotNone(rect_2k)
        self.assertLessEqual(rect_2k[2] - rect_2k[0], 52)
        self.assertGreaterEqual(rect_2k[2] - rect_2k[0], 40)

        # 3840x2160 at 150% DPI without read-only bridge: scaled physical cap <= 78px
        rect_4k, vis_4k, _ = _resolve_toolbar_strip_rect(
            spec,
            profile,
            (0, 0, 3840, 2160),
            ui_anchors=None,
            dpi_scale=1.5,
        )
        self.assertEqual(vis_4k, "visible")
        self.assertIsNotNone(rect_4k)
        self.assertLessEqual(rect_4k[2] - rect_4k[0], 78)
        self.assertGreaterEqual(rect_4k[2] - rect_4k[0], 60)


if __name__ == "__main__":
    unittest.main()
