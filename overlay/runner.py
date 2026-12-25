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
from core.guide_store import guide_dir, load_guide
from core.models import Guide, GuideStep
from core.profiles import load_profile
from overlay.canvas_layer import LuminousCanvasLayer
from overlay.hotkeys import GlobalHotkeyMonitor, parse_hotkey_combo
from overlay.hud_card import WispHudCard
from overlay.locator import (
    enable_dpi_awareness,
    find_target_window,
    is_target_window_foreground,
    locate_icon_on_screen,
    locate_progressive_target,
    split_ui_path,
)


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
            return cleaned
    return split_ui_path(step.target)


def _extract_focus_hints(step: GuideStep) -> tuple[list[str] | None, list[str] | None]:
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
            for pm in bucket.get("parms") or []:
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
        self.accent = str(profile.get("accent") or "#4FD1C5")
        self.step_idx = max(0, min(len(guide.steps) - 1, start_step - 1))
        self._spotlight_on = False
        self._locate_seq = 0
        self._check_seq = 0
        self._shutting_down = False
        self._step_before_snapshots: dict[int, dict[str, Any]] = {}

        self._mcp_client: Any | None = None
        if str(profile.get("id") or "").strip().lower() == "houdini":
            self._mcp_client = _try_create_houdini_mcp_client()

        self.root = tk.Tk()
        self.canvas = LuminousCanvasLayer(accent_hex=self.accent)
        self.hud = WispHudCard(
            root=self.root,
            guide_title=guide.title,
            guide_folder=guide_dir(guide.id),
            accent_hex=self.accent,
            on_prev=self.prev_step,
            on_next=self.next_step,
            on_relocate=self.relocate_current,
            on_toggle_spotlight=self.toggle_spotlight,
            on_quit=self.quit,
            on_check_step=self.check_current_step,
        )
        self.hotkeys = GlobalHotkeyMonitor(
            on_step_hotkey=lambda: self._ui_call(self._on_expected_hotkey_pressed),
            on_next=lambda: self._ui_call(self.next_step),
            on_prev=lambda: self._ui_call(self.prev_step),
            on_relocate=lambda: self._ui_call(self.relocate_current),
            on_copy=lambda: self._ui_call(self._copy_current_target),
            on_spotlight=lambda on: self._ui_call(lambda: self.set_spotlight(on)),
            on_quit=lambda: self._ui_call(self.quit),
            on_check_step=lambda: self._ui_call(self.check_current_step),
            can_trigger_step_hotkey=lambda: is_target_window_foreground(self.profile),
        )
        self.root.protocol("WM_DELETE_WINDOW", self.quit)

    def _ui_call(self, fn) -> None:
        if self._shutting_down:
            return
        try:
            self.root.after(0, fn)
        except Exception:
            pass

    def start(self) -> None:
        # Warm up RapidOCR in background so first ocr_text step is ~120ms instead of cold start
        threading.Thread(target=get_ocr_engine, name="WispOcrWarmup", daemon=True).start()
        self.canvas.start()
        self.hotkeys.start()
        self._activate_step()
        self.root.mainloop()

    def quit(self) -> None:
        if self._shutting_down:
            return
        self._shutting_down = True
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

    def set_spotlight(self, enabled: bool) -> None:
        self._spotlight_on = enabled
        self.canvas.set_spotlight(enabled)

    def _copy_current_target(self) -> None:
        tgt = self.current_step.target.strip()
        if tgt:
            try:
                pyperclip.copy(tgt)
                self.hud.set_status(f"✓ 已复制「{tgt}」到剪贴板", color="#68D391")
            except Exception:
                pass

    def _on_expected_hotkey_pressed(self) -> None:
        step = self.current_step
        self.canvas.flash_success(0.45)
        if step.action_type == "hotkey":
            # Hotkey press != step completion: never auto-advance; prompt user to verify or advance manually
            self.hud.set_status(
                f"✓ 已检测到快捷键 {step.target}（按键不代表已完成），核对结果后点「检查这一步」(Alt+K) 或按 Alt+→ 下一步",
                color="#68D391",
            )
        elif step.action_type == "quick_search":
            self.hud.set_status(
                f"✓ 搜索框已唤出！直接 Ctrl+V 粘贴「{step.target}」回车，完成后点「检查这一步」(Alt+K) 或按 Alt+→ 下一步",
                color="#68D391",
            )

    def _keycap_anchor_for_window(self, win_rect: tuple[int, int, int, int]) -> tuple[int, int]:
        x1, y1, x2, y2 = win_rect
        return ((x1 + x2) // 2, y2 - 84)

    def _capture_houdini_snapshot(self, step: GuideStep) -> dict[str, Any] | None:
        client = self._mcp_client
        if client is None:
            return None
        try:
            if not client.is_available():
                return None
            focus_types, focus_parms = _extract_focus_hints(step)
            snap = client.get_step_snapshot(
                focus_node_types=focus_types,
                focus_parms=focus_parms,
                max_nodes=80,
            )
            if isinstance(snap, dict) and snap.get("ok") is not False:
                return snap
            return None
        except Exception:
            return None

    def _schedule_before_snapshot(self, step_idx: int, step: GuideStep) -> None:
        if self._mcp_client is None:
            return

        def _worker() -> None:
            snap = self._capture_houdini_snapshot(step)
            if snap is not None and not self._shutting_down:
                self._step_before_snapshots[step_idx] = snap

        threading.Thread(target=_worker, name="WispBeforeSnap", daemon=True).start()

    def check_current_step(self) -> None:
        """On-demand step verification: capture after-snapshot, run rule checker + tutor advisor."""
        self._check_seq += 1
        cseq = self._check_seq
        idx = self.step_idx
        step = self.current_step

        self.hud.set_status("🔎 正在核验当前步骤状态...", color="#F6AD55")
        self.hud.set_feedback("checking", "正在核验当前步骤...", "正在读取当前工程状态并与本步目标比对...")

        def _worker() -> None:
            check_step_fn, explain_fn = _try_load_check_pipeline()
            if check_step_fn is None or explain_fn is None:
                def _apply_unavail() -> None:
                    if self._shutting_down or cseq != self._check_seq:
                        return
                    self.hud.set_status("◐ 当前环境未启用自动核验，请对照原图确认后按 Alt+→ 下一步", color="#ECC94B")
                    self.hud.set_feedback(
                        "inconclusive",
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
                feedback = explain_fn(step, result, use_ai=True)
            except Exception as exc:
                err_msg = str(exc)

                def _apply_err() -> None:
                    if self._shutting_down or cseq != self._check_seq:
                        return
                    self.hud.set_status("⚠ 步骤核验遇到异常，可对照参考图确认", color="#F6AD55")
                    self.hud.set_feedback(
                        "inconclusive",
                        "本次检查未能完成",
                        f"核验过程出现异常：{err_msg}\n可稍后重试或对照原图人工确认。",
                        source="local",
                    )

                self._ui_call(_apply_err)
                return

            status = str(getattr(feedback, "status", "inconclusive") or "inconclusive")
            headline = str(getattr(feedback, "headline", "") or "核验完成")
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
                self.hud.set_feedback(status, headline, detail, source=source)
                if status == "matched":
                    self.canvas.flash_success(0.45)
                    self.hud.set_status(f"✓ {headline} · 按 Alt+→ 进入下一步", color="#68D391")
                elif status == "reasonable_deviation":
                    self.canvas.flash_success(0.45)
                    self.hud.set_status(f"✦ {headline} · 可继续按 Alt+→ 下一步", color="#63B3ED")
                elif status == "inconclusive":
                    self.hud.set_status(f"◐ {headline}", color="#ECC94B")
                else:
                    self.hud.set_status(f"⚠ {headline}", color="#F6AD55")

            self._ui_call(_apply_result)

        threading.Thread(target=_worker, name="WispStepCheck", daemon=True).start()

    def _activate_step(self) -> None:
        self._locate_seq += 1
        self._check_seq += 1
        seq = self._locate_seq
        step = self.current_step
        self.hud.clear_feedback()
        self.hud.render_step(step, len(self.guide.steps))
        self.canvas.clear()
        self._spotlight_on = False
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
            self._run_async_locate(seq, step, win.rect, win.matched_app)
            return

        # hint / fallback
        self.hud.set_status("👁 画面参考步：对照卡片原图操作，完成后按 Alt+K 检查或 Alt+→ 下一步", color="#F6AD55")

    def relocate_current(self) -> None:
        self._locate_seq += 1
        seq = self._locate_seq
        step = self.current_step
        win = find_target_window(self.profile)
        if step.action_type in ("hotkey", "quick_search"):
            self._activate_step()
            return
        self._run_async_locate(seq, step, win.rect, win.matched_app)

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
            raw_rect = state.get("parm_pane_rect")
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
    ) -> None:
        self.hud.set_status(f"🔍 本地识字定位「{step.target or step.title}」中...", color="#F6AD55")

        def _worker() -> None:
            hit = None
            ui_path = _get_step_ui_path(step)

            if step.action_type == "icon" and step.target:
                hit = locate_icon_on_screen(step.target, profile=self.profile, win_rect=win_rect)

            if hit is None and ui_path:
                folder_chain, explicit_roi = self._query_houdini_folder_state(step, ui_path)
                hit = locate_progressive_target(
                    ui_path=ui_path,
                    panel_hint=step.panel,
                    profile=self.profile,
                    win_rect=win_rect,
                    explicit_roi=explicit_roi,
                    folder_chain=folder_chain,
                )

            def _apply() -> None:
                if self._shutting_down or seq != self._locate_seq:
                    return
                if hit is not None:
                    if hit.relay_stage == "expand_parent":
                        label = f"先展开: {hit.matched_text} ({hit.elapsed_ms:.0f}ms)"
                        self.canvas.set_highlight(hit.rect, label=label)
                        hint_msg = hit.relay_hint or f"请先点击展开「{hit.matched_text}」，展开后再按 Alt+R 定位子项"
                        self.hud.set_status(f"📂 {hint_msg}", color="#F6AD55")
                    else:
                        display_tgt = ui_path[-1] if ui_path else step.target
                        label = f"{display_tgt} ({hit.elapsed_ms:.0f}ms)"
                        self.canvas.set_highlight(hit.rect, label=label)
                        app_note = "" if matched_app else "（在当前屏幕命中）"
                        self.hud.set_status(
                            f"✨ {hit.elapsed_ms:.0f}ms 已照亮「{hit.matched_text}」{app_note} · 按住 Alt+S 聚光灯",
                            color="#68D391",
                        )
                else:
                    self.canvas.set_highlight(None)
                    if not matched_app:
                        sw = self.profile.get("name", "目标软件")
                        self.hud.set_status(
                            f"⚠ 暂未定位到「{step.target}」（未检测到 {sw} 窗口，打开后按 Alt+R 重扫）",
                            color="#F6AD55",
                        )
                    else:
                        self.hud.set_status(
                            f"⚠ 暂未扫到「{step.target}」— 请先展开「{step.panel or '对应面板'}」或菜单后按 Alt+R",
                            color="#F6AD55",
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
