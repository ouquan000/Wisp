"""Wisp Step 2 Overlay Runner: orchestrates HUD card, click-through canvas, locator, hotkeys, and step checking.

Usage:
    python -m overlay.runner <guide_id> [--step 1]
"""

from __future__ import annotations

import argparse
import ctypes
import os
import signal
import sys
import threading
import tkinter as tk
from pathlib import Path
from typing import Any

import pyperclip

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from config import WORK_DIR
from core.frame_ocr import get_ocr_engine
from core.gui_mapping.resolver import (
    LayoutSignature,
    resolve_gui_target,
    resolve_houdini_network_target,
    resolve_target_spec,
    save_manual_calibration,
)
from core.guide_store import guide_dir, load_guide
from core.models import Guide, GuideStep
from core.profiles import load_profile
from overlay.canvas_layer import LuminousCanvasLayer
from overlay.hotkeys import GlobalHotkeyMonitor, parse_hotkey_combo
from overlay.hud_card import WispHudCard
from overlay.locator import (
    _grab_region_bgr,
    enable_dpi_awareness,
    find_target_window,
    get_wisp_window_rects,
    is_cursor_in_expected_panel,
    is_target_window_foreground,
    locate_icon_on_screen,
    locate_progressive_target,
    resolve_panel_rect_phys,
    split_ui_path,
)

_UNIFIED_HIGHLIGHT_ACCENT = "#3EC6BA"


def _try_create_houdini_mcp_client() -> Any | None:
    """Lazily create HoudiniMcpClient if bridges.houdini.mcp_client is available."""
    try:
        from bridges.houdini.mcp_client import HoudiniMcpClient

        return HoudiniMcpClient()
    except Exception:
        return None


def _try_load_check_pipeline():
    """Lazily import step_checker and tutor_advisor; return (check_step, explain_check_result) or (None, None)."""
    try:
        from core.step_checker import check_step
        from core.tutor_advisor import explain_check_result

        return check_step, explain_check_result
    except Exception:
        return None, None


def _try_load_chat_fn():
    try:
        from core.tutor_chat import ask_tutor_chat

        return ask_tutor_chat
    except Exception:
        return None


_SHELF_CREATE_TARGETS = frozenset({"sphere", "box", "torus", "grid", "tube", "circle", "curve", "line", "platonic"})


def _is_shelf_button_step(step: GuideStep, ui_path: list[str]) -> bool:
    panel_low = str(getattr(step, "panel", "") or "").strip().lower()
    if any(k in panel_low for k in ("shelf", "工具架")):
        return True
    title_instr = f"{getattr(step, 'title', '')} {getattr(step, 'instruction', '')}".lower()
    leaf = (ui_path[-1] if ui_path else str(getattr(step, "target", "") or "")).strip().lower()
    if any(k in title_instr for k in ("工具架", "shelf", "create")) and leaf in _SHELF_CREATE_TARGETS:
        return True
    return False


def _is_param_panel_step(step: GuideStep) -> bool:
    panel_low = str(getattr(step, "panel", "") or "").strip().lower()
    return any(k in panel_low for k in ("param", "parm", "参数"))


def _format_keycap_parts(combo_str: str) -> list[str]:
    raw = (combo_str or "").strip().split("/")[0].split("、")[0].strip()
    if not raw:
        return []
    pretty = {
        "ctrl": "Ctrl",
        "shift": "Shift",
        "alt": "Alt",
        "space": "Space",
        "enter": "Enter",
        "tab": "Tab",
        "esc": "Esc",
    }
    out: list[str] = []
    for p in raw.split("+"):
        t = p.strip()
        if not t:
            continue
        out.append(pretty.get(t.lower(), t.upper() if len(t) <= 2 else t.title()))
    return out


def _get_step_ui_path(step: GuideStep) -> list[str]:
    raw_path = getattr(step, "ui_path", None)
    if isinstance(raw_path, (list, tuple)):
        cleaned = [str(x).strip() for x in raw_path if str(x).strip()]
        if cleaned:
            tgt = str(getattr(step, "target", "") or "").strip()
            # Preserve leaf target when ui_path only holds parent path (e.g. ['Create'] + target 'Sphere')
            if tgt and ">" not in tgt and "->" not in tgt and cleaned[-1].lower() != tgt.lower():
                cleaned.append(tgt)
            return cleaned
    return split_ui_path(step.target)


def _extract_focus_hints(step: GuideStep) -> tuple[list[str] | None, list[str] | None]:
    try:
        from core.step_checker import extract_focus_hints as _checker_hints

        nt, pm = _checker_hints(step)
        return (nt or None), (pm or None)
    except Exception:
        pass

    expected = getattr(step, "expected_state", None)
    if not isinstance(expected, dict):
        expected = {}

    node_types: list[str] = []
    parms: list[str] = []

    ctp = expected.get("check_target_parm")
    if isinstance(ctp, dict):
        nt = str(ctp.get("node_type") or "").strip()
        pm = str(ctp.get("parm") or ctp.get("parm_name") or "").strip()
        if nt:
            node_types.append(nt)
        if pm:
            parms.append(pm)

    for bucket_key in ("required", "adjustable"):
        bucket = expected.get(bucket_key)
        if isinstance(bucket, dict):
            for nt in bucket.get("node_types") or []:
                s = str(nt).strip()
                if s and s not in node_types:
                    node_types.append(s)
            for pm in (bucket.get("params") or bucket.get("parms") or []):
                if isinstance(pm, dict):
                    s = str(pm.get("parm") or pm.get("name") or "").strip()
                else:
                    s = str(pm).strip()
                if s and s not in parms:
                    parms.append(s)
        elif isinstance(bucket, list):
            for item in bucket:
                if not isinstance(item, dict):
                    continue
                nt = str(item.get("node_type") or "").strip()
                pm = str(item.get("parm") or item.get("parm_name") or "").strip()
                if nt and nt not in node_types:
                    node_types.append(nt)
                if pm and pm not in parms:
                    parms.append(pm)

    for p in step.params or []:
        if p.name and p.name not in parms:
            parms.append(p.name)

    return (node_types or None), (parms or None)


def _infer_target_parm_spec(step: GuideStep, ui_path: list[str]) -> tuple[str, str, str]:
    """Return (parm_name, node_path, node_type) for Houdini folder-state lookup."""
    expected = getattr(step, "expected_state", None)
    if isinstance(expected, dict):
        ctp = expected.get("check_target_parm")
        if isinstance(ctp, dict):
            parm_name = str(ctp.get("parm") or ctp.get("parm_name") or "").strip()
            node_path = str(ctp.get("node_path") or "").strip()
            node_type = str(ctp.get("node_type") or "").strip()
            if parm_name:
                return parm_name, node_path, node_type

    if ui_path and step.action_type == "ocr_text":
        return ui_path[-1], "", ""
    if step.params:
        return step.params[0].name, "", ""
    return "", "", ""


_PID_FILE = WORK_DIR / "wisp_overlay.pid"


def _close_existing_overlay() -> None:
    """Close any previously running Wisp HUD overlay so only one Wisp floats at a time."""
    if _PID_FILE.exists():
        try:
            old_pid = int(_PID_FILE.read_text(encoding="utf-8").strip())
            if old_pid > 0 and old_pid != os.getpid():
                os.kill(old_pid, signal.SIGTERM)
        except Exception:
            pass
    if sys.platform != "win32":
        return
    try:
        user32 = ctypes.windll.user32
        hwnd = user32.FindWindowW(None, "Wisp 小光灵悬浮卡")
        if hwnd:
            user32.PostMessageW(hwnd, 0x0010, 0, 0)  # WM_CLOSE
    except Exception:
        pass


def _write_pid_file() -> None:
    try:
        _PID_FILE.parent.mkdir(parents=True, exist_ok=True)
        _PID_FILE.write_text(str(os.getpid()), encoding="utf-8")
    except Exception:
        pass


def _clear_pid_file() -> None:
    try:
        if _PID_FILE.exists() and _PID_FILE.read_text(encoding="utf-8").strip() == str(os.getpid()):
            _PID_FILE.unlink(missing_ok=True)
    except Exception:
        pass


class WispOverlayController:
    """Main Step 2 coordinator connecting guide steps to instant visual guidance & live step check."""

    def __init__(self, guide: Guide, profile: dict[str, Any], start_step: int = 1) -> None:
        self.guide = guide
        self.profile = profile
        self.software_accent = str(profile.get("accent") or _UNIFIED_HIGHLIGHT_ACCENT)
        self.accent = _UNIFIED_HIGHLIGHT_ACCENT
        self.step_idx = max(0, min(len(guide.steps) - 1, start_step - 1))
        self._spotlight_on = False
        self._locate_seq = 0
        self._check_seq = 0
        self._shutting_down = False
        self._step_before_snapshots: dict[int, dict[str, Any]] = {}
        self._verified_target: dict[str, Any] | None = None
        self._last_ui_anchors: dict[str, Any] | None = None
        self._last_strip_context: dict[str, Any] | None = None
        self._last_check_result: Any | None = None
        self._last_locate_state: str = "idle"
        self._last_heartbeat_sig: tuple[int, str, tuple[str, ...]] | None = None
        self._chat_history: list[dict[str, str]] = []
        self._heartbeat_stop = threading.Event()
        self._heartbeat_thread: threading.Thread | None = None

        pid_low = str(profile.get("id") or "").strip().lower()
        self._is_houdini = "houdini" in pid_low
        self._mcp_client: Any | None = None
        if self._is_houdini:
            self._mcp_client = _try_create_houdini_mcp_client()

        # Dock away from software parameter panel on first launch
        param_roi = ((profile.get("ocr_regions") or {}).get("param_panel")) or [0.55, 0.04, 1.0, 0.56]
        dock_hint = "left" if (isinstance(param_roi, (list, tuple)) and len(param_roi) == 4 and float(param_roi[0]) >= 0.45) else "right"

        self.root = tk.Tk()
        self.canvas = LuminousCanvasLayer(accent_hex=_UNIFIED_HIGHLIGHT_ACCENT)
        hud_kwargs: dict[str, Any] = {
            "root": self.root,
            "guide_title": guide.title,
            "guide_folder": guide_dir(guide.id),
            "accent_hex": self.software_accent,
            "on_prev": self.prev_step,
            "on_next": self.next_step,
            "on_relocate": self.relocate_current,
            "on_toggle_spotlight": self.toggle_spotlight,
            "on_quit": self.quit,
            "on_check_step": self.check_current_step,
        }
        try:
            import inspect

            sig = inspect.signature(WispHudCard.__init__)
            if "on_reconnect_bridge" in sig.parameters:
                hud_kwargs["on_reconnect_bridge"] = self.reconnect_bridge
            if "on_manual_mark" in sig.parameters:
                hud_kwargs["on_manual_mark"] = self.start_manual_mark
            if "on_manual_confirm" in sig.parameters:
                hud_kwargs["on_manual_confirm"] = self.manual_confirm_step
            if "on_ask_tutor" in sig.parameters:
                hud_kwargs["on_ask_tutor"] = self.ask_tutor
            if "dock_hint" in sig.parameters:
                hud_kwargs["dock_hint"] = dock_hint
        except Exception:
            pass
        self.hud = WispHudCard(**hud_kwargs)
        self.hotkeys = GlobalHotkeyMonitor(
            on_step_hotkey=lambda: self._ui_call(self._on_expected_hotkey_pressed),
            on_next=lambda: self._ui_call(self.next_step),
            on_prev=lambda: self._ui_call(self.prev_step),
            on_relocate=lambda: self._ui_call(self.relocate_current),
            on_copy=lambda: self._ui_call(self._copy_current_target),
            on_spotlight=lambda on: self._ui_call(lambda: self.set_spotlight(on)),
            on_quit=lambda: self._ui_call(self.quit),
            on_check_step=lambda: self._ui_call(self.check_current_step),
            can_trigger_step_hotkey=self._can_trigger_step_hotkey,
        )
        self.root.protocol("WM_DELETE_WINDOW", self.quit)

    def _ui_call(self, fn) -> None:
        if self._shutting_down:
            return
        try:
            self.root.after(0, fn)
        except Exception:
            pass

    def _can_trigger_step_hotkey(self) -> bool:
        """Require BOTH target app foreground AND mouse cursor inside expected panel (when specified)."""
        if not is_target_window_foreground(self.profile):
            return False
        step = self.current_step
        panel_hint = str(getattr(step, "panel", "") or "").strip()
        if not panel_hint:
            return True
        win = find_target_window(self.profile)
        if not win.matched_app:
            return False
        in_panel = is_cursor_in_expected_panel(
            panel_hint,
            win.rect,
            ui_anchors=self._last_ui_anchors,
            profile=self.profile,
        )
        if not in_panel:
            self._ui_call(
                lambda p=panel_hint: self.hud.set_status(
                    f"△ 请先把鼠标移到「{p}」面板内再按快捷键（在错误面板按下不会生效）",
                    color="#E5A93C",
                )
            )
            return False
        return True

    def start(self) -> None:
        # Warm up RapidOCR in background so first ocr_text step is ~120ms instead of cold start
        threading.Thread(target=get_ocr_engine, name="WispOcrWarmup", daemon=True).start()
        self.canvas.start()
        self.hotkeys.start()
        self._activate_step()
        if self._is_houdini and self._mcp_client is not None:
            self._heartbeat_stop.clear()
            self._heartbeat_thread = threading.Thread(
                target=self._heartbeat_loop,
                name="WispBridgeHeartbeat",
                daemon=True,
            )
            self._heartbeat_thread.start()
        self.root.mainloop()

    def quit(self) -> None:
        if self._shutting_down:
            return
        self._shutting_down = True
        self._heartbeat_stop.set()
        self.hotkeys.stop()
        self.canvas.clear()
        self.canvas.stop()
        if self._mcp_client is not None:
            try:
                self._mcp_client.close()
            except Exception:
                pass
            self._mcp_client = None
        _clear_pid_file()
        try:
            self.root.destroy()
        except Exception:
            pass

    @property
    def current_step(self) -> GuideStep:
        return self.guide.steps[self.step_idx]

    def prev_step(self) -> None:
        if self.step_idx > 0:
            self.step_idx -= 1
            self._activate_step()
        else:
            self.hud.set_status("● 已经是第 1 步啦", color=self.accent)

    def next_step(self) -> None:
        if self.step_idx < len(self.guide.steps) - 1:
            self.step_idx += 1
            self._activate_step()
        else:
            self.canvas.clear()
            self.hotkeys.set_expected_hotkey(None)
            self.hud.set_status("🎉 恭喜！本篇教程全部步骤已完成！(Alt+Esc 退出)", color="#68D391")

    def toggle_spotlight(self) -> None:
        self.set_spotlight(not self._spotlight_on)

    def _sync_spotlight_ui(self, active: bool) -> None:
        self._spotlight_on = bool(active)
        hotkeys = getattr(self, "hotkeys", None)
        if hotkeys is not None and hasattr(hotkeys, "sync_spotlight_state"):
            try:
                hotkeys.sync_spotlight_state(self._spotlight_on)
            except Exception:
                pass
        if hasattr(self.hud, "set_spotlight_active"):
            try:
                self.hud.set_spotlight_active(self._spotlight_on)
            except Exception:
                pass

    def _has_fresh_verified_target(self) -> bool:
        vt = getattr(self, "_verified_target", None)
        if not isinstance(vt, dict) or not vt.get("rect"):
            return False
        if vt.get("step_idx") != self.step_idx:
            return False
        win = find_target_window(self.profile)
        if vt.get("win_rect") and win.matched_app and tuple(win.rect) != tuple(vt["win_rect"]):
            return False
        return True

    def set_spotlight(self, enabled: bool) -> None:
        if not enabled:
            self._sync_spotlight_ui(False)
            self.canvas.set_spotlight(False)
            return

        # Highlight & Spotlight MUST share the same verified target; NEVER black out empty screen!
        if self._has_fresh_verified_target():
            vt = self._verified_target or {}
            self.canvas.set_highlight(vt["rect"], label=vt.get("label", ""))
            self._sync_spotlight_ui(True)
            self.canvas.set_spotlight(True)
            return

        # No valid target yet: do not enable blank spotlight mask; re-locate for locatable steps
        self._sync_spotlight_ui(False)
        self.canvas.set_spotlight(False)
        step = self.current_step
        if step.action_type in ("ocr_text", "icon"):
            self.relocate_current(auto_spotlight=True)
        else:
            self._set_locate_feedback("not_found", "当前步骤为快捷键/画面参考步，无独立聚光目标")

    def _set_locate_feedback(self, state: str, message: str, *, show_manual_mark: bool = False, color: str | None = None) -> None:
        self._last_locate_state = str(state or "").strip().lower()
        if hasattr(self.hud, "set_locate_state"):
            try:
                self.hud.set_locate_state(state, message, show_manual_mark=show_manual_mark)
            except Exception:
                pass
        self.hud.set_status(message, color=color)

    def _set_bridge_feedback(self, state: str, detail: str = "") -> None:
        if hasattr(self.hud, "set_bridge_state"):
            try:
                self.hud.set_bridge_state(state, detail)
            except Exception:
                pass

    def _get_exclude_rects(self) -> list[tuple[int, int, int, int]]:
        rects = list(get_wisp_window_rects())
        if hasattr(self.hud, "get_window_rect"):
            try:
                r = self.hud.get_window_rect()
                if r is not None:
                    rects.append(r)
            except Exception:
                pass
        return rects

    def reconnect_bridge(self) -> None:
        """Explicitly reconnect the Houdini read-only MCP bridge on demand."""
        if not getattr(self, "_is_houdini", False):
            self._set_bridge_feedback("na", "")
            return
        self._set_bridge_feedback("disconnected", "正在重连只读桥...")

        def _worker() -> None:
            old = self._mcp_client
            if old is not None:
                try:
                    old.close()
                except Exception:
                    pass
            client = _try_create_houdini_mcp_client()
            self._mcp_client = client
            ok = False
            detail = "未检测到运行中的 Houdini 只读桥"
            if client is not None:
                try:
                    h = client.health()
                    if isinstance(h, dict) and h.get("ok"):
                        ok = True
                        detail = f"Houdini {h.get('version', '')}".strip()
                    elif isinstance(h, dict) and h.get("error"):
                        detail = str(h.get("error"))[:80]
                except Exception as exc:
                    detail = str(exc)[:80]

            def _apply() -> None:
                if self._shutting_down:
                    return
                if ok:
                    self._set_bridge_feedback("connected", detail)
                    self._schedule_before_snapshot(self.step_idx, self.current_step)
                else:
                    self._set_bridge_feedback("disconnected", detail)

            self._ui_call(_apply)

        threading.Thread(target=_worker, name="WispReconnectBridge", daemon=True).start()

    def manual_confirm_step(self) -> None:
        """Allow user to manually confirm a non-checkable UI step without faking auto-check."""
        self.canvas.flash_success(0.4)
        self.hud.set_feedback(
            "matched",
            "已人工确认完成",
            "本步由你对照画面人工确认完成，可按 Alt+→ 进入下一步。",
            source="local_fallback",
        )

    def start_manual_mark(self) -> None:
        """Let user click once on the target toolbar icon to calibrate & cache its local appearance."""
        step = self.current_step
        win = find_target_window(self.profile)
        if not win.matched_app:
            self._set_locate_feedback("not_found", "请先打开目标软件窗口，再点击手动标位置", color="#E5A93C")
            return

        try:
            picker = tk.Toplevel(self.root)
            picker.overrideredirect(True)
            picker.attributes("-topmost", True)
            picker.attributes("-alpha", 0.16)
            picker.configure(bg="#0F1419", cursor="crosshair")
            wx1, wy1, wx2, wy2 = win.rect
            picker.geometry(f"{max(100, wx2 - wx1)}x{max(100, wy2 - wy1)}+{wx1}+{wy1}")

            hint_lbl = tk.Label(
                picker,
                text=f"请直接点击「{step.target or step.title}」所在按钮（按 Esc 取消）",
                bg="#16191F",
                fg="#EDF1F7",
                font=("Microsoft YaHei UI", 11, "bold"),
                padx=14,
                pady=8,
            )
            hint_lbl.place(x=20, y=16)

            def _cancel(_evt=None) -> None:
                try:
                    picker.destroy()
                except Exception:
                    pass

            def _on_click(evt) -> None:
                cx = int(evt.x_root)
                cy = int(evt.y_root)
                _cancel()
                self.root.after(120, lambda: self._finish_manual_mark(step, (cx, cy), win))

            picker.bind("<Button-1>", _on_click)
            picker.bind("<Escape>", _cancel)
            picker.bind("<Button-3>", _cancel)
            picker.focus_force()
        except Exception as exc:
            self._set_locate_feedback("not_found", f"无法启动手动标记：{exc}", color="#E5A93C")

    def _finish_manual_mark(self, step: GuideStep, click_xy: tuple[int, int], win: Any) -> None:
        spec = resolve_target_spec(step, self.profile)
        anchors = getattr(self, "_last_ui_anchors", None) or {}
        pid = str(self.profile.get("id") or "generic").strip().lower()
        sig = LayoutSignature(
            profile_id=pid,
            app_version=str(anchors.get("version") or self.profile.get("version") or "unknown"),
            desktop_name=str(anchors.get("desktop_name") or "default"),
            dpi_scale=float(anchors.get("dpi_scale") or 1.0),
            toolbar_region=spec.toolbar_region,
        )
        # Capture small clean area around click (excluding Wisp windows)
        cx, cy = click_xy
        pad_box = (cx - 48, cy - 48, cx + 48, cy + 48)
        bgr, origin_xy = _grab_region_bgr(pad_box, exclude_rects=self._get_exclude_rects())
        saved = save_manual_calibration(step, self.profile, click_xy, bgr, origin_xy, sig)
        if saved is None:
            self._set_locate_feedback("not_found", "点击区域为空白，未保存校准；请点在图标本体上", show_manual_mark=True, color="#E5A93C")
            return
        rect, _key = saved
        label = f"{spec.canonical_name} (已校准)"
        self._verified_target = {
            "rect": rect,
            "label": label,
            "step_idx": self.step_idx,
            "win_hwnd": win.hwnd,
            "win_rect": win.rect,
            "method": "gui_manual_cache",
        }
        self.canvas.set_highlight(rect, label=label)
        self._set_locate_feedback("target_locked", f"✓ 已记住「{spec.canonical_name}」在当前布局中的位置与图标", color="#4ADE80")

    def _copy_current_target(self) -> None:
        tgt = self.current_step.target.strip()
        if tgt:
            try:
                pyperclip.copy(tgt)
                self.hud.set_status(f"✓ 已复制「{tgt}」到剪贴板", color="#68D391")
            except Exception:
                pass

    def _is_houdini_bridge_enabled(self) -> bool:
        return bool(getattr(self, "_is_houdini", False) or getattr(self, "_mcp_client", None) is not None)

    def _on_expected_hotkey_pressed(self) -> None:
        step = self.current_step
        exp = step.expected_state if isinstance(step.expected_state, dict) else {}
        req = exp.get("required") if isinstance(exp.get("required"), dict) else {}
        has_verifiable = bool(
            req.get("node_types")
            or req.get("connections")
            or req.get("display_node_type")
            or req.get("params")
            or req.get("network_path")
            or req.get("network_path_contains")
            or exp.get("adjustable")
        )
        if step.action_type == "hotkey":
            # Hotkey press is ONLY a clue, NEVER step completion!
            if has_verifiable and self._mcp_client is not None:
                self.hud.set_status(
                    f"◌ 已检测到快捷键 {step.target}（仅作线索），正在核验 Houdini 状态是否生效...",
                    color="#90CDF4",
                )
                step_idx_snap = self.step_idx
                self.root.after(
                    450,
                    lambda idx=step_idx_snap: self._verify_hotkey_effect(idx),
                )
            else:
                self.hud.set_status(
                    f"◌ 已检测到按键 {step.target}（仅作线索，未确认完成），请核对画面后按 Alt+K 检查或 Alt+→ 下一步",
                    color="#E5B567",
                )
        elif step.action_type == "quick_search":
            self.hud.set_status(
                f"◌ 已检测到唤出键！请粘贴「{step.target}」并回车放置在节点图里，完成后点「检查这一步」(Alt+K)",
                color="#90CDF4",
            )

    def _verify_hotkey_effect(self, expected_step_idx: int) -> None:
        """Verify actual Houdini state after a hotkey clue; never pass if software state didn't change."""
        if self._shutting_down or self.step_idx != expected_step_idx:
            return
        self.check_current_step(silent_on_pending=False, use_ai=False, triggered_by_hotkey=True)

    def _heartbeat_loop(self) -> None:
        """Lightweight 0.9s text-only heartbeat polling (zero screenshots, zero LLM calls).

        Refreshes parameter/node highlight when user switches selected node or container `pwd`,
        and re-checks an unresolved step when `scene_rev` advances.
        """
        while not self._shutting_down and not self._heartbeat_stop.wait(0.9):
            client = self._mcp_client
            if client is None or not hasattr(client, "heartbeat"):
                continue
            try:
                hb = client.heartbeat()
            except Exception:
                continue
            if not isinstance(hb, dict) or not hb.get("ok"):
                continue
            rev = int(hb.get("scene_rev", 0) or 0)
            pwd = str(hb.get("pwd") or "")
            sel = tuple(str(x) for x in (hb.get("selected_paths") or []))
            sig = (rev, pwd, sel)
            prev = self._last_heartbeat_sig
            self._last_heartbeat_sig = sig
            if prev is None or sig == prev:
                continue

            prev_rev, prev_pwd, prev_sel = prev
            sel_or_pwd_changed = (pwd != prev_pwd) or (sel != prev_sel)
            rev_changed = rev != prev_rev

            def _react() -> None:
                if self._shutting_down:
                    return
                step = self.current_step
                # 1. Node selection or container changed -> auto-rescan hidden/parent-relay targets!
                if sel_or_pwd_changed and step.action_type in ("ocr_text", "icon", "hint"):
                    if (
                        self._last_locate_state in ("not_visible", "target_not_visible", "not_found", "expand_parent")
                        or _is_param_panel_step(step)
                    ):
                        self.relocate_current()

                # 2. Scene state mutated -> auto-recheck if previous check had an unresolved issue
                if rev_changed or sel_or_pwd_changed:
                    last_res = self._last_check_result
                    last_st = str(getattr(last_res, "status", "") or "")
                    if last_st in ("missing_param", "disconnected", "wrong_connection", "warning_or_error"):
                        self.check_current_step(use_ai=False)

            self._ui_call(_react)

    def ask_tutor(self, question: str) -> None:
        """In-practice Q&A handler: pulls fresh sanitized snapshot on demand and answers in the HUD drawer."""
        clean_q = str(question or "").strip()
        if not clean_q:
            return
        idx = self.step_idx
        step = self.current_step
        history_copy = list(self._chat_history[-10:])

        def _worker() -> None:
            chat_fn = _try_load_chat_fn()
            if chat_fn is None:
                def _apply_err() -> None:
                    if self._shutting_down:
                        return
                    if hasattr(self.hud, "append_chat_message"):
                        self.hud.append_chat_message("assistant", "答疑模块暂未就绪。", source="local_fallback")
                        self.hud.set_chat_busy(False)
                self._ui_call(_apply_err)
                return

            snap = self._capture_houdini_snapshot(step)
            reply = chat_fn(
                clean_q,
                self.guide,
                idx,
                snapshot=snap,
                last_check=self._last_check_result,
                history=history_copy,
                use_ai=True,
            )

            def _apply() -> None:
                if self._shutting_down:
                    return
                self._chat_history.append({"role": "user", "content": clean_q})
                self._chat_history.append({"role": "assistant", "content": reply.answer})
                if len(self._chat_history) > 10:
                    self._chat_history = self._chat_history[-10:]
                if hasattr(self.hud, "append_chat_message"):
                    self.hud.append_chat_message("assistant", reply.answer, source=reply.source)
                    self.hud.set_chat_busy(False)

            self._ui_call(_apply)

        threading.Thread(target=_worker, name="WispTutorChat", daemon=True).start()

    def _keycap_anchor_for_window(self, win_rect: tuple[int, int, int, int]) -> tuple[int, int]:
        x1, y1, x2, y2 = win_rect
        return ((x1 + x2) // 2, y2 - 84)

    def _capture_houdini_snapshot(self, step: GuideStep) -> dict[str, Any] | None:
        client = self._mcp_client
        if client is None:
            return None
        try:
            health_obj = client.health() if hasattr(client, "health") else None
            if isinstance(health_obj, dict):
                if not health_obj.get("ok"):
                    err = str(health_obj.get("error") or "未检测到运行中的 Houdini 只读桥")
                    self._ui_call(lambda e=err: self._set_bridge_feedback("disconnected", e))
                    return {"ok": False, "error_kind": "not_connected", "error": err}
                ver = str(health_obj.get("version") or "").strip()
                self._ui_call(lambda v=ver: self._set_bridge_feedback("connected", f"Houdini {v}".strip() if v else "已连接"))
            elif hasattr(client, "is_available") and not client.is_available():
                err = "未检测到运行中的 Houdini 只读桥"
                self._ui_call(lambda e=err: self._set_bridge_feedback("disconnected", e))
                return {"ok": False, "error_kind": "not_connected", "error": err}
            focus_types, focus_parms = _extract_focus_hints(step)
            snap = client.get_step_snapshot(
                focus_node_types=focus_types,
                focus_parms=focus_parms,
                max_nodes=80,
            )
            if isinstance(snap, dict) and snap.get("ok") is not False:
                return snap
            err = str((snap or {}).get("error") or "只读桥返回异常") if isinstance(snap, dict) else "只读桥返回无效响应"
            self._ui_call(lambda e=err: self._set_bridge_feedback("read_failed", e))
            return {"ok": False, "error_kind": "read_failed", "error": err}
        except Exception as exc:
            err = str(exc)
            self._ui_call(lambda e=err: self._set_bridge_feedback("read_failed", e))
            return {"ok": False, "error_kind": "read_failed", "error": err}

    def _schedule_before_snapshot(self, step_idx: int, step: GuideStep) -> None:
        if self._mcp_client is None:
            return

        def _worker() -> None:
            snap = self._capture_houdini_snapshot(step)
            if isinstance(snap, dict) and snap.get("ok") is not False and not self._shutting_down:
                self._step_before_snapshots[step_idx] = snap

        threading.Thread(target=_worker, name="WispBeforeSnap", daemon=True).start()

    def check_current_step(
        self,
        *,
        silent_on_pending: bool = False,
        use_ai: bool = True,
        triggered_by_hotkey: bool = False,
    ) -> None:
        """On-demand step verification: capture after-snapshot, run rule checker + tutor advisor."""
        self._check_seq += 1
        cseq = self._check_seq
        idx = self.step_idx
        step = self.current_step

        if not silent_on_pending:
            self.hud.set_feedback("checking", "正在核验当前步骤...", "正在读取当前工程状态并与本步目标比对...")

        def _worker() -> None:
            check_step_fn, explain_fn = _try_load_check_pipeline()
            if check_step_fn is None or explain_fn is None:
                def _apply_unavail() -> None:
                    if self._shutting_down or cseq != self._check_seq:
                        return
                    self.hud.set_feedback(
                        "not_checkable",
                        "自动检查模块未就绪",
                        "可先对照原视频参考图人工核对，确认无误后按 Alt+→ 进入下一步。",
                        source="local",
                    )

                self._ui_call(_apply_unavail)
                return

            before_snap = self._step_before_snapshots.get(idx)
            after_snap = self._capture_houdini_snapshot(step)
            try:
                result = check_step_fn(step, before_snap, after_snap)
                feedback = explain_fn(step, result, use_ai=use_ai)
            except Exception as exc:
                err_msg = str(exc)

                def _apply_err() -> None:
                    if self._shutting_down or cseq != self._check_seq:
                        return
                    self.hud.set_feedback(
                        "inconclusive",
                        "本次检查未能完成",
                        f"核验过程出现异常：{err_msg}\n可稍后重试或对照原图人工确认。",
                        source="local",
                    )

                self._ui_call(_apply_err)
                return

            status = str(getattr(feedback, "status", "inconclusive") or "inconclusive")
            # Map distinct inconclusive categories to clear HUD badge statuses when supported
            display_status = status
            if status == "inconclusive" and hasattr(self.hud, "set_locate_state"):
                issues = getattr(result, "issues", None) or []
                first_cat = str(issues[0].get("category") or "") if (issues and isinstance(issues[0], dict)) else ""
                if first_cat == "no_expected_state":
                    display_status = "not_checkable"
                elif first_cat == "bridge_unavailable":
                    display_status = "bridge_disconnected"
                elif first_cat == "empty_scene":
                    display_status = "scene_empty"

            headline = str(getattr(feedback, "headline", "") or "核验完成")
            if triggered_by_hotkey and status not in ("matched", "reasonable_deviation"):
                headline = f"快捷键已触发，但 Houdini 中尚未生效：{headline}"

            parts: list[str] = []
            for attr, prefix in (
                ("summary", ""),
                ("impact", "影响："),
                ("suggestion", "建议："),
            ):
                val = str(getattr(feedback, attr, "") or "").strip()
                if val:
                    parts.append(f"{prefix}{val}")
            detail = "\n".join(parts)
            source = str(getattr(feedback, "source", "") or "")

            def _apply_result() -> None:
                if self._shutting_down or cseq != self._check_seq:
                    return
                self._last_check_result = result
                self.hud.set_feedback(display_status, headline, detail, source=source)
                if status in ("matched", "reasonable_deviation"):
                    self.canvas.flash_success(0.45)
                    if triggered_by_hotkey:
                        self.hud.set_status("✓ 按键已生效，本步已达成（可按 Alt+→ 进入下一步）", color="#68D391")
                elif triggered_by_hotkey:
                    self.hud.set_status("△ 已按下按键，但 Houdini 中操作尚未生效，请检查焦点或重做", color="#E5A93C")

            self._ui_call(_apply_result)

        threading.Thread(target=_worker, name="WispStepCheck", daemon=True).start()

    def _activate_step(self) -> None:
        self._locate_seq += 1
        self._check_seq += 1
        seq = self._locate_seq
        step = self.current_step
        self._last_check_result = None
        self._last_locate_state = "idle"
        self.hud.clear_feedback()
        self.hud.render_step(step, len(self.guide.steps))
        self.canvas.clear()
        self._verified_target = None
        self._sync_spotlight_ui(False)
        self.hotkeys.set_expected_hotkey(None)

        # Capture a single baseline snapshot for this step (no continuous polling)
        self._schedule_before_snapshot(self.step_idx, step)

        win = find_target_window(self.profile)
        anchor = self._keycap_anchor_for_window(win.rect)
        act = step.action_type

        if act == "hotkey":
            keys = _format_keycap_parts(step.target)
            if keys and parse_hotkey_combo(step.target):
                self.hotkeys.set_expected_hotkey(step.target)
                self.canvas.set_keycap(
                    keys,
                    subtitle=f"{step.title} · 按下后核对画面或 Alt+K 检查",
                    anchor=anchor,
                )
                self.hud.set_status(
                    f"⚡ 0ms 等待按键：{step.target}（按下后核对结果，Alt+K 检查或 Alt+→ 下一步）",
                    color=self.accent,
                )
            else:
                self.hud.set_status("● 按界面操作说明执行后点「检查这一步」(Alt+K) 或按 Alt+→ 下一步", color=self.accent)
            return

        if act == "quick_search":
            qs = self.profile.get("quick_search") or {}
            qs_key = str(qs.get("hotkey") or "").strip()
            qs_tool = str(qs.get("tool") or "快捷搜索").strip()
            if step.target:
                try:
                    pyperclip.copy(step.target)
                except Exception:
                    pass
            keys = _format_keycap_parts(qs_key) if qs_key else []
            if keys and parse_hotkey_combo(qs_key):
                self.hotkeys.set_expected_hotkey(qs_key)
                self.canvas.set_keycap(
                    keys,
                    subtitle=f"已复制「{step.target}」· 唤出 {qs_tool} 后直接 Ctrl+V 回车",
                    anchor=anchor,
                )
                self.hud.set_status(
                    f"⚡ 0ms 已复制「{step.target}」，按 {'+'.join(keys)} 唤出 {qs_tool} 粘贴回车",
                    color="#68D391",
                )
            else:
                self.hud.set_status(f"✓ 已复制「{step.target}」，请在软件中搜索应用", color="#68D391")
            return

        if act in ("ocr_text", "icon"):
            self._run_async_locate(seq, step, win.rect, win.matched_app, win_hwnd=win.hwnd)
            return

        # hint / fallback: still offer L0 HOM network node/port highlight or visible panel region highlight!
        self._run_async_locate(seq, step, win.rect, win.matched_app, win_hwnd=win.hwnd)

    def relocate_current(self, *, auto_spotlight: bool = False) -> None:
        self._locate_seq += 1
        seq = self._locate_seq
        step = self.current_step
        # Always clear stale highlight/spotlight AND wait 95ms for layered canvas hide before re-capturing
        # (prevents self-capture blackout that drops template score from 1.0 -> 0.5832!)
        self.canvas.clear()
        self._verified_target = None
        self._sync_spotlight_ui(False)
        win = find_target_window(self.profile)
        if step.action_type in ("hotkey", "quick_search"):
            self._activate_step()
            return

        def _delayed_scan() -> None:
            if self._shutting_down or seq != self._locate_seq:
                return
            fresh_win = find_target_window(self.profile)
            self._run_async_locate(
                seq,
                step,
                fresh_win.rect,
                fresh_win.matched_app,
                win_hwnd=fresh_win.hwnd,
                auto_spotlight=auto_spotlight,
            )

        try:
            self.root.after(95, _delayed_scan)
        except Exception:
            _delayed_scan()

    def _query_houdini_ui_anchors(self) -> dict[str, Any] | None:
        client = self._mcp_client
        if client is None or not hasattr(client, "get_ui_anchors"):
            return None
        try:
            res = client.get_ui_anchors()
            if isinstance(res, dict) and res.get("ok"):
                self._last_ui_anchors = res
                ver = str(res.get("version") or "").strip()
                self._ui_call(lambda v=ver: self._set_bridge_feedback("connected", f"Houdini {v}".strip() if v else "已连接"))
                return res
        except Exception:
            pass
        return None

    def _query_houdini_folder_state(
        self,
        step: GuideStep,
        ui_path: list[str],
    ) -> tuple[list[dict[str, Any]] | None, tuple[int, int, int, int] | None]:
        client = self._mcp_client
        if client is None:
            return None, None
        parm_name, node_path, node_type = _infer_target_parm_spec(step, ui_path)
        if not parm_name:
            return None, None
        try:
            if not client.is_available():
                return None, None
            state = client.get_parm_folder_state(
                parm_name=parm_name,
                node_path=node_path,
                node_type=node_type,
            )
            if not isinstance(state, dict) or not state.get("ok"):
                return None, None
            folders = state.get("folders")
            folder_chain = folders if isinstance(folders, list) and folders else None
            # Prefer physical DPI-corrected rect over logical Qt rect
            raw_rect = state.get("parm_pane_rect_physical") or state.get("parm_pane_rect")
            explicit_roi: tuple[int, int, int, int] | None = None
            if isinstance(raw_rect, (list, tuple)) and len(raw_rect) == 4:
                x1, y1, x2, y2 = (int(v) for v in raw_rect)
                if x2 > x1 + 10 and y2 > y1 + 10:
                    explicit_roi = (x1, y1, x2, y2)
            return folder_chain, explicit_roi
        except Exception:
            return None, None

    def _run_async_locate(
        self,
        seq: int,
        step: GuideStep,
        win_rect: tuple[int, int, int, int],
        matched_app: bool,
        *,
        win_hwnd: int = 0,
        auto_spotlight: bool = False,
    ) -> None:
        self._set_locate_feedback("locating", f"🔍 正在定位「{step.target or step.title}」...", color="#90CDF4")
        exclude_rects = self._get_exclude_rects()

        def _worker() -> None:
            hit = None
            gui_outcome = None
            worker_error: str | None = None
            ui_path = _get_step_ui_path(step)
            try:
                has_bridge = self._is_houdini_bridge_enabled()
                ui_anchors = self._query_houdini_ui_anchors() if has_bridge else None
                dpi_scale = float((ui_anchors or {}).get("dpi_scale") or 1.0)
                spec = resolve_target_spec(step, self.profile)

                # Tier L0: HOM pixel-accurate locator for Houdini network nodes / blue display flag / wire ports
                if has_bridge and ui_anchors is not None:
                    gui_outcome = resolve_houdini_network_target(step, ui_anchors)

                # Tier L1-Icon: ONLY `icon` steps enter toolbar slot/template mapper.
                # NEVER route `ocr_text` steps into icon slotters!
                if gui_outcome is None and step.action_type == "icon":
                    gui_outcome = resolve_gui_target(
                        step,
                        self.profile,
                        win_rect,
                        matched_app=matched_app,
                        win_hwnd=win_hwnd,
                        ui_anchors=ui_anchors,
                        grab_fn=lambda r: _grab_region_bgr(r, exclude_rects=exclude_rects),
                        allow_model=True,
                    )

                # Tier L1-Text / Shelf / Parameter Panel OCR
                if gui_outcome is None and step.action_type == "ocr_text" and ui_path:
                    is_shelf = _is_shelf_button_step(step, ui_path)
                    exp_d = step.expected_state if isinstance(step.expected_state, dict) else {}
                    has_check_parm = isinstance(exp_d.get("check_target_parm"), dict) and bool(exp_d["check_target_parm"])
                    is_parm = (not is_shelf) and (_is_param_panel_step(step) or has_check_parm)
                    folder_chain = None
                    explicit_roi = None
                    if is_parm and has_bridge:
                        # If target param belongs to a specific node type that isn't currently selected,
                        # guide user to click that node in Network View first (parent relay)!
                        focus_types, _ = _extract_focus_hints(step)
                        ne_info = (ui_anchors or {}).get("network_editor") if isinstance(ui_anchors, dict) else None
                        if focus_types and isinstance(ne_info, dict) and ne_info.get("present"):
                            ne_nodes = ne_info.get("nodes") or []
                            want_alias = {"transform": "xform", "geometry": "geo"}
                            want_set = {want_alias.get(t.lower(), t.lower()) for t in focus_types}
                            selected_match = any(
                                n.get("selected")
                                and want_alias.get(str(n.get("base_type") or "").lower(), str(n.get("base_type") or "").lower()) in want_set
                                for n in ne_nodes
                            )
                            if not selected_match:
                                target_node = next(
                                    (
                                        n
                                        for n in ne_nodes
                                        if want_alias.get(str(n.get("base_type") or "").lower(), str(n.get("base_type") or "").lower()) in want_set
                                    ),
                                    None,
                                )
                                if target_node is not None and target_node.get("in_canvas", True) and target_node.get("rect_physical"):
                                    from core.gui_mapping.resolver import GuiLocateOutcome

                                    gui_outcome = GuiLocateOutcome(
                                        state="expand_parent",
                                        rect=tuple(int(v) for v in target_node["rect_physical"]),
                                        matched_text=f"先选中 {target_node.get('name', '目标节点')}",
                                        confidence=1.0,
                                        elapsed_ms=1.0,
                                        method="gui_native_pane",
                                        relay_stage="expand_parent",
                                        relay_hint=f"请先在节点图点击选中「{target_node.get('name')}」，参数面板将自动刷新显示「{ui_path[-1]}」",
                                    )
                        if gui_outcome is None:
                            folder_chain, explicit_roi = self._query_houdini_folder_state(step, ui_path)
                            if explicit_roi is None and ui_anchors is not None:
                                explicit_roi = resolve_panel_rect_phys(
                                    step.panel or "parameters",
                                    win_rect,
                                    ui_anchors=ui_anchors,
                                    profile=self.profile,
                                )

                    if gui_outcome is None:
                        hit = locate_progressive_target(
                            ui_path=ui_path,
                            panel_hint=step.panel,
                            profile=self.profile,
                            win_rect=win_rect,
                            explicit_roi=explicit_roi,
                            folder_chain=folder_chain,
                            is_shelf_button=is_shelf,
                            expand_param_input=is_parm,
                            dpi_scale=dpi_scale,
                        )

                # Tier L2-Panel: Provide visible panel region guide for hint / panel-level steps
                if gui_outcome is None and hit is None and step.action_type == "hint":
                    panel_key = step.panel or step.target
                    panel_rect = resolve_panel_rect_phys(
                        panel_key,
                        win_rect,
                        ui_anchors=ui_anchors,
                        profile=self.profile,
                    )
                    if panel_rect is not None and matched_app:
                        from core.gui_mapping.resolver import GuiLocateOutcome

                        gui_outcome = GuiLocateOutcome(
                            state="target_locked",
                            rect=panel_rect,
                            matched_text=f"操作区域：{panel_key}",
                            confidence=0.9,
                            elapsed_ms=1.0,
                            method="gui_native_pane",
                        )
            except Exception as exc:
                worker_error = str(exc)

            def _apply() -> None:
                if self._shutting_down or seq != self._locate_seq:
                    return

                if worker_error is not None:
                    self._verified_target = None
                    self.canvas.set_highlight(None)
                    self._set_locate_feedback(
                        "not_visible",
                        f"◎ 定位过程出现异常：{worker_error[:90]}（可重试或手动标位置）",
                        show_manual_mark=matched_app,
                        color="#E5A93C",
                    )
                    return

                if gui_outcome is not None:
                    if gui_outcome.state == "target_locked" and gui_outcome.rect is not None:
                        method_tag = {
                            "gui_cache": "缓存",
                            "gui_manual_cache": "校准",
                            "gui_template": "图标",
                            "gui_wb_som": "视觉识别",
                            "gui_native_pane": "原生",
                        }.get(gui_outcome.method, "定位")
                        label = f"{gui_outcome.matched_text} ({method_tag} {gui_outcome.elapsed_ms:.0f}ms)"
                        self._verified_target = {
                            "rect": gui_outcome.rect,
                            "label": label,
                            "step_idx": self.step_idx,
                            "win_hwnd": win_hwnd,
                            "win_rect": win_rect,
                            "method": gui_outcome.method,
                        }
                        self.canvas.set_highlight(gui_outcome.rect, label=label)
                        if auto_spotlight:
                            self._sync_spotlight_ui(True)
                            self.canvas.set_spotlight(True)
                        sc_note = f" · 快捷键 {gui_outcome.shortcut_fallback}" if gui_outcome.shortcut_fallback else ""
                        self._set_locate_feedback(
                            "target_locked",
                            f"✓ 已照亮「{gui_outcome.matched_text}」（{method_tag} {gui_outcome.elapsed_ms:.0f}ms{sc_note}）",
                            color="#4ADE80",
                        )
                    elif gui_outcome.state == "expand_parent":
                        if gui_outcome.rect is not None:
                            label = f"先展开: {gui_outcome.matched_text}"
                            self._verified_target = {
                                "rect": gui_outcome.rect,
                                "label": label,
                                "step_idx": self.step_idx,
                                "win_hwnd": win_hwnd,
                                "win_rect": win_rect,
                                "method": gui_outcome.method,
                            }
                            self.canvas.set_highlight(gui_outcome.rect, label=label)
                        else:
                            self._verified_target = None
                            self.canvas.set_highlight(None)
                        self._set_locate_feedback(
                            "expand_parent",
                            f"▸ {gui_outcome.relay_hint or '目标所在工具栏已折叠，请先展开后按 Alt+R'}",
                            show_manual_mark=False,
                            color="#E5A93C",
                        )
                    else:
                        self._verified_target = None
                        self.canvas.set_highlight(None)
                        sc = f"（等效快捷键 {gui_outcome.shortcut_fallback}）" if gui_outcome.shortcut_fallback else ""
                        self._set_locate_feedback(
                            "target_not_visible",
                            f"◎ 未可靠定位「{gui_outcome.matched_text}」{sc}：{gui_outcome.reason or '已安全跳过，不画猜框'}",
                            show_manual_mark=matched_app,
                            color="#E5A93C",
                        )
                    return

                if hit is not None:
                    if hit.relay_stage == "expand_parent":
                        label = f"先展开: {hit.matched_text} ({hit.elapsed_ms:.0f}ms)"
                        self._verified_target = {
                            "rect": hit.rect,
                            "label": label,
                            "step_idx": self.step_idx,
                            "win_hwnd": win_hwnd,
                            "win_rect": win_rect,
                            "method": hit.method,
                        }
                        self.canvas.set_highlight(hit.rect, label=label)
                        hint_msg = hit.relay_hint or f"请先点击展开「{hit.matched_text}」，展开后再按 Alt+R 定位子项"
                        self._set_locate_feedback("expand_parent", f"▸ {hint_msg}", color="#E5A93C")
                    else:
                        display_tgt = ui_path[-1] if ui_path else step.target
                        label = f"{display_tgt} ({hit.elapsed_ms:.0f}ms)"
                        self._verified_target = {
                            "rect": hit.rect,
                            "label": label,
                            "step_idx": self.step_idx,
                            "win_hwnd": win_hwnd,
                            "win_rect": win_rect,
                            "method": hit.method,
                        }
                        self.canvas.set_highlight(hit.rect, label=label)
                        if auto_spotlight:
                            self._sync_spotlight_ui(True)
                            self.canvas.set_spotlight(True)
                        app_note = "" if matched_app else "（在当前屏幕命中）"
                        self._set_locate_feedback(
                            "target_locked",
                            f"✓ {hit.elapsed_ms:.0f}ms 已照亮「{hit.matched_text}」{app_note}",
                            color="#4ADE80",
                        )
                else:
                    self._verified_target = None
                    self.canvas.set_highlight(None)
                    if not matched_app:
                        sw = self.profile.get("name", "目标软件")
                        self._set_locate_feedback(
                            "target_not_visible",
                            f"◎ 未检测到 {sw} 窗口，打开后按 Alt+R 重新扫描",
                            show_manual_mark=False,
                            color="#E5A93C",
                        )
                    else:
                        self._set_locate_feedback(
                            "target_not_visible",
                            f"◎ 目标「{step.target}」当前不可见，请展开对应面板后按 Alt+R 或手动标位置",
                            show_manual_mark=True,
                            color="#E5A93C",
                        )

            self._ui_call(_apply)

        threading.Thread(target=_worker, name="WispLocate", daemon=True).start()


def _ensure_stdio() -> None:
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")


def main() -> int:
    _ensure_stdio()
    enable_dpi_awareness()
    parser = argparse.ArgumentParser(description="Wisp 小光灵透明悬浮引导层")
    parser.add_argument("guide_id", help="攻略 ID（guides/<guide_id>）")
    parser.add_argument("--step", type=int, default=1, help="起始步骤编号（默认 1）")
    args = parser.parse_args()

    _close_existing_overlay()
    _write_pid_file()
    guide = load_guide(args.guide_id)
    if not guide.steps:
        raise RuntimeError("该攻略没有可引导的步骤。")
    profile = load_profile(guide.profile_id)
    controller = WispOverlayController(guide=guide, profile=profile, start_step=args.step)
    controller.start()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
