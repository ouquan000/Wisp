"""Wisp Step 2 Overlay Runner: orchestrates HUD card, click-through canvas, locator, and hotkeys.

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
    locate_icon_on_screen,
    locate_text_on_screen,
)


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


_PID_FILE = WORK_DIR / "wisp_overlay.pid"


def _close_existing_overlay() -> None:
    """Close any previously running Wisp HUD overlay so only one Wisp floats at a time."""
    if _PID_FILE.exists():
        try:
            old_pid = int(_PID_FILE.read_text(encoding="utf-8").strip())
            if old_pid > 0 and old_pid != os.getpid():
                if sys.platform == "win32":
                    os.kill(old_pid, signal.SIGTERM)
                else:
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
    """Main Step 2 coordinator connecting guide steps to instant visual guidance."""

    def __init__(self, guide: Guide, profile: dict[str, Any], start_step: int = 1) -> None:
        self.guide = guide
        self.profile = profile
        self.accent = str(profile.get("accent") or "#4FD1C5")
        self.step_idx = max(0, min(len(guide.steps) - 1, start_step - 1))
        self._spotlight_on = False
        self._locate_seq = 0
        self._shutting_down = False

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
        )
        self.hotkeys = GlobalHotkeyMonitor(
            on_step_hotkey=lambda: self._ui_call(self._on_expected_hotkey_pressed),
            on_next=lambda: self._ui_call(self.next_step),
            on_prev=lambda: self._ui_call(self.prev_step),
            on_relocate=lambda: self._ui_call(self.relocate_current),
            on_copy=lambda: self._ui_call(self._copy_current_target),
            on_spotlight=lambda on: self._ui_call(lambda: self.set_spotlight(on)),
            on_quit=lambda: self._ui_call(self.quit),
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
            self.hud.set_status(f"✓ 已按下 {step.target}！0.4s 后自动进入下一步...", color="#68D391")
            cur_idx = self.step_idx
            self.root.after(450, lambda: self._auto_advance_if_same(cur_idx))
        elif step.action_type == "quick_search":
            self.hud.set_status(
                f"✓ 搜索框已唤出！直接 Ctrl+V 粘贴「{step.target}」回车，完成后按 Alt+→ 下一步",
                color="#68D391",
            )

    def _auto_advance_if_same(self, expected_idx: int) -> None:
        if not self._shutting_down and self.step_idx == expected_idx:
            self.next_step()

    def _keycap_anchor_for_window(self, win_rect: tuple[int, int, int, int]) -> tuple[int, int]:
        x1, y1, x2, y2 = win_rect
        return ((x1 + x2) // 2, y2 - 84)

    def _activate_step(self) -> None:
        self._locate_seq += 1
        seq = self._locate_seq
        step = self.current_step
        self.hud.render_step(step, len(self.guide.steps))
        self.canvas.clear()
        self._spotlight_on = False
        self.hotkeys.set_expected_hotkey(None)

        win = find_target_window(self.profile)
        anchor = self._keycap_anchor_for_window(win.rect)
        act = step.action_type

        if act == "hotkey":
            keys = _format_keycap_parts(step.target)
            if keys and parse_hotkey_combo(step.target):
                self.hotkeys.set_expected_hotkey(step.target)
                self.canvas.set_keycap(
                    keys,
                    subtitle=f"{step.title} · 按下快捷键自动过关 (0ms)",
                    anchor=anchor,
                )
                self.hud.set_status(f"⚡ 0ms 等待按键：{step.target}（按下即过）", color=self.accent)
            else:
                self.hud.set_status("● 按界面操作说明执行后按 Alt+→ 下一步", color=self.accent)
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
        self.hud.set_status("👁 画面参考步：对照卡片原图操作，好了按 Alt+→ 下一步", color="#F6AD55")

    def relocate_current(self) -> None:
        self._locate_seq += 1
        seq = self._locate_seq
        step = self.current_step
        win = find_target_window(self.profile)
        if step.action_type in ("hotkey", "quick_search"):
            self._activate_step()
            return
        self._run_async_locate(seq, step, win.rect, win.matched_app)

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
            if step.action_type == "icon" and step.target:
                hit = locate_icon_on_screen(step.target, profile=self.profile, win_rect=win_rect)
            if hit is None and step.target:
                hit = locate_text_on_screen(
                    step.target,
                    panel_hint=step.panel,
                    profile=self.profile,
                    win_rect=win_rect,
                )

            def _apply() -> None:
                if self._shutting_down or seq != self._locate_seq:
                    return
                if hit is not None:
                    label = f"{step.target} ({hit.elapsed_ms:.0f}ms)"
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
                            f"⚠ 暂未在屏幕找到「{step.target}」（未检测到 {sw} 窗口，打开后按 Alt+R 重扫）",
                            color="#F6AD55",
                        )
                    else:
                        self.hud.set_status(
                            f"⚠ 暂未扫到「{step.target}」— 请展开「{step.panel or '对应面板'}」或菜单后按 Alt+R",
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
