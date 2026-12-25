"""Compact dark non-activating floating HUD card for Wisp step-by-step guidance.

Docked at top-right (draggable anywhere), styled to match Wisp's dark workbench,
configured with WS_EX_NOACTIVATE so clicking buttons never steals focus from AE/Blender/Houdini.
"""

from __future__ import annotations

import ctypes
import sys
import tkinter as tk
from pathlib import Path
from typing import Callable

import pyperclip
from PIL import Image, ImageTk

from core.models import ACTION_LABELS, GuideStep

GWL_EXSTYLE = -20
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_NOACTIVATE = 0x08000000
SWP_NOMOVE = 0x0002
SWP_NOSIZE = 0x0001
SWP_NOZORDER = 0x0004
SWP_NOACTIVATE = 0x0010
SWP_FRAMECHANGED = 0x0020

# Feedback status palette: reasonable_deviation uses encouraging cyan-blue (never error red)
_FEEDBACK_STYLES: dict[str, tuple[str, str, str, str]] = {
    # status: (badge_text, badge_bg, badge_fg, border_hex)
    "matched": ("✓ 已达成", "#163526", "#68D391", "#276749"),
    "reasonable_deviation": ("✦ 合理微调", "#143044", "#63B3ED", "#2B6CB0"),
    "inconclusive": ("◐ 暂未判定", "#332E1C", "#ECC94B", "#744210"),
    "wrong_connection": ("⚠ 连线有误", "#3A2224", "#FEB2B2", "#9B2C2C"),
    "missing_param": ("⚠ 参数未改", "#3A2918", "#F6AD55", "#9C4221"),
    "disconnected": ("⚠ 未连接", "#3A2224", "#FEB2B2", "#9B2C2C"),
    "warning_or_error": ("⚠ 节点告警", "#3A2224", "#FC8181", "#9B2C2C"),
    "checking": ("⏳ 核验中", "#1D2634", "#90CDF4", "#2C5282"),
}


def _setup_window_noactivate(tk_win: tk.Tk | tk.Toplevel) -> int:
    """Apply WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW before mapping so the HUD never steals focus."""
    if sys.platform != "win32":
        return 0
    try:
        tk_win.update_idletasks()
        hwnd = ctypes.windll.user32.GetParent(tk_win.winfo_id()) or tk_win.winfo_id()
        user32 = ctypes.windll.user32
        get_wl = getattr(user32, "GetWindowLongPtrW", user32.GetWindowLongW)
        set_wl = getattr(user32, "SetWindowLongPtrW", user32.SetWindowLongW)
        get_wl.argtypes = [ctypes.c_void_p, ctypes.c_int]
        get_wl.restype = ctypes.c_ssize_t
        set_wl.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_ssize_t]
        set_wl.restype = ctypes.c_ssize_t

        style = get_wl(hwnd, GWL_EXSTYLE)
        new_style = style | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW
        set_wl(hwnd, GWL_EXSTYLE, new_style)
        user32.SetWindowPos(
            hwnd,
            0,
            0,
            0,
            0,
            0,
            SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE | SWP_FRAMECHANGED,
        )
        return int(hwnd)
    except Exception:
        return 0


def _show_noactivate(tk_win: tk.Tk | tk.Toplevel) -> None:
    prev_fg = 0
    if sys.platform == "win32":
        try:
            prev_fg = int(ctypes.windll.user32.GetForegroundWindow() or 0)
        except Exception:
            prev_fg = 0
    hwnd = _setup_window_noactivate(tk_win)
    tk_win.deiconify()
    if sys.platform == "win32" and hwnd:
        try:
            _setup_window_noactivate(tk_win)
            # SW_SHOWNOACTIVATE = 4
            ctypes.windll.user32.ShowWindow(hwnd, 4)
            if prev_fg and prev_fg != hwnd:
                ctypes.windll.user32.SetForegroundWindow(prev_fg)
        except Exception:
            pass


class WispHudCard:
    """Floating draggable Wisp guide controller card."""

    def __init__(
        self,
        root: tk.Tk,
        guide_title: str,
        guide_folder: Path,
        accent_hex: str,
        on_prev: Callable[[], None],
        on_next: Callable[[], None],
        on_relocate: Callable[[], None],
        on_toggle_spotlight: Callable[[], None],
        on_quit: Callable[[], None],
        on_check_step: Callable[[], None] | None = None,
    ) -> None:
        self.root = root
        self.guide_folder = guide_folder
        self.accent = accent_hex or "#4FD1C5"
        self._on_prev = on_prev
        self._on_next = on_next
        self._on_relocate = on_relocate
        self._on_toggle_spotlight = on_toggle_spotlight
        self._on_quit = on_quit
        self._on_check_step = on_check_step

        self._collapsed = False
        self._thumb_photo: ImageTk.PhotoImage | None = None
        self._zoom_win: tk.Toplevel | None = None
        self._zoom_photo: ImageTk.PhotoImage | None = None
        self._current_frame_path: Path | None = None
        self._drag_dx = 0
        self._drag_dy = 0

        self._bg = "#13161C"
        self._card = "#1A1F28"
        self._card_hi = "#232A36"
        self._border = "#2A3240"
        self._fg = "#ECF2F8"
        self._muted = "#9AA6B8"

        self._setup_window(guide_title)

    def _setup_window(self, guide_title: str) -> None:
        r = self.root
        r.withdraw()
        r.title("Wisp 小光灵悬浮卡")
        r.overrideredirect(True)
        r.attributes("-topmost", True)
        try:
            r.attributes("-alpha", 0.95)
        except Exception:
            pass
        r.configure(bg=self._border)

        # Dock cleanly at physical top-right (accounting for high-DPI screens)
        sw = r.winfo_screenwidth()
        if sys.platform == "win32":
            try:
                sw = max(sw, int(ctypes.windll.user32.GetSystemMetrics(0)))
            except Exception:
                pass
        card_w = 396
        x0 = max(20, sw - card_w - 32)
        y0 = 56
        r.geometry(f"{card_w}x540+{x0}+{y0}")

        # Outer 1px border frame
        outer = tk.Frame(r, bg=self._bg, padx=14, pady=12)
        outer.pack(fill="both", expand=True, padx=1, pady=1)

        # --- Drag Header ---
        header = tk.Frame(outer, bg=self._bg, cursor="fleur")
        header.pack(fill="x")
        header.bind("<ButtonPress-1>", self._start_drag)
        header.bind("<B1-Motion>", self._do_drag)

        orb = tk.Canvas(header, width=14, height=14, bg=self._bg, highlightthickness=0)
        orb.create_oval(2, 2, 12, 12, fill=self.accent, outline="")
        orb.pack(side="left", padx=(0, 7))
        orb.bind("<ButtonPress-1>", self._start_drag)
        orb.bind("<B1-Motion>", self._do_drag)

        self._lbl_step_counter = tk.Label(
            header,
            text="Wisp · STEP 01/01",
            bg=self._bg,
            fg=self.accent,
            font=("Microsoft YaHei UI", 9, "bold"),
        )
        self._lbl_step_counter.pack(side="left")
        self._lbl_step_counter.bind("<ButtonPress-1>", self._start_drag)
        self._lbl_step_counter.bind("<B1-Motion>", self._do_drag)

        btn_close = tk.Button(
            header,
            text="×",
            command=self._on_quit,
            bg=self._bg,
            fg=self._muted,
            activebackground="#3A2226",
            activeforeground="#FF8A8A",
            bd=0,
            font=("Microsoft YaHei UI", 12, "bold"),
            cursor="hand2",
            padx=6,
            pady=0,
        )
        btn_close.pack(side="right")

        self._btn_collapse = tk.Button(
            header,
            text="收起",
            command=self._toggle_collapse,
            bg=self._bg,
            fg=self._muted,
            activebackground=self._card_hi,
            activeforeground=self._fg,
            bd=0,
            font=("Microsoft YaHei UI", 8),
            cursor="hand2",
            padx=6,
        )
        self._btn_collapse.pack(side="right", padx=(0, 4))

        short_title = guide_title if len(guide_title) <= 24 else guide_title[:23] + "…"
        lbl_guide = tk.Label(
            outer,
            text=short_title,
            bg=self._bg,
            fg=self._muted,
            font=("Microsoft YaHei UI", 8),
            anchor="w",
        )
        lbl_guide.pack(fill="x", pady=(3, 6))

        # --- Collapsible Body ---
        self._body = tk.Frame(outer, bg=self._bg)
        self._body.pack(fill="both", expand=True)

        # Live status pill
        self._status_bar = tk.Label(
            self._body,
            text="● 准备就绪",
            bg=self._card,
            fg=self.accent,
            font=("Microsoft YaHei UI", 9),
            anchor="w",
            padx=9,
            pady=5,
            wraplength=330,
            justify="left",
        )
        self._status_bar.pack(fill="x", pady=(0, 8))

        # Step title
        self._lbl_title = tk.Label(
            self._body,
            text="",
            bg=self._bg,
            fg=self._fg,
            font=("Microsoft YaHei UI", 12, "bold"),
            anchor="w",
            justify="left",
            wraplength=340,
        )
        self._lbl_title.pack(fill="x")

        # Optional step goal (shown when step.goal is non-empty)
        self._lbl_goal = tk.Label(
            self._body,
            text="",
            bg=self._bg,
            fg="#81E6D9",
            font=("Microsoft YaHei UI", 9),
            anchor="w",
            justify="left",
            wraplength=342,
        )

        # Badges row (action + target + panel)
        self._badges_frame = tk.Frame(self._body, bg=self._bg)
        self._badges_frame.pack(fill="x", pady=(5, 7))

        # Instruction text
        self._lbl_instr = tk.Label(
            self._body,
            text="",
            bg=self._bg,
            fg="#D6DFEB",
            font=("Microsoft YaHei UI", 10),
            anchor="w",
            justify="left",
            wraplength=342,
        )
        self._lbl_instr.pack(fill="x", pady=(0, 6))

        # Click-to-copy params container
        self._params_frame = tk.Frame(self._body, bg=self._bg)
        self._params_frame.pack(fill="x", pady=(0, 6))

        # Optional step principle (shown when step.principle or step.reason is non-empty)
        self._lbl_principle = tk.Label(
            self._body,
            text="",
            bg=self._card,
            fg="#B7C4D6",
            font=("Microsoft YaHei UI", 8),
            anchor="w",
            justify="left",
            wraplength=334,
            padx=8,
            pady=4,
        )

        # Tutor check feedback container (hidden until set_feedback is called)
        self._feedback_frame = tk.Frame(self._body, bg=self._border, padx=1, pady=1)
        self._feedback_inner = tk.Frame(self._feedback_frame, bg=self._card, padx=9, pady=7)
        self._feedback_inner.pack(fill="both", expand=True)

        fb_top = tk.Frame(self._feedback_inner, bg=self._card)
        fb_top.pack(fill="x")
        self._fb_badge = tk.Label(
            fb_top,
            text="",
            bg=self._card_hi,
            fg=self.accent,
            font=("Microsoft YaHei UI", 8, "bold"),
            padx=6,
            pady=1,
        )
        self._fb_badge.pack(side="left", padx=(0, 6))

        self._fb_headline = tk.Label(
            fb_top,
            text="",
            bg=self._card,
            fg=self._fg,
            font=("Microsoft YaHei UI", 9, "bold"),
            anchor="w",
            justify="left",
            wraplength=220,
        )
        self._fb_headline.pack(side="left", fill="x", expand=True)

        self._fb_source = tk.Label(
            fb_top,
            text="",
            bg=self._card,
            fg="#6E7A8D",
            font=("Microsoft YaHei UI", 7),
        )
        self._fb_source.pack(side="right")

        self._fb_detail = tk.Label(
            self._feedback_inner,
            text="",
            bg=self._card,
            fg="#CBD5E0",
            font=("Microsoft YaHei UI", 8),
            anchor="w",
            justify="left",
            wraplength=332,
        )
        self._fb_detail.pack(fill="x", pady=(4, 0))

        # Reference thumbnail container
        self._thumb_frame = tk.Frame(self._body, bg=self._card, bd=1, relief="flat")
        self._thumb_label = tk.Label(
            self._thumb_frame,
            bg=self._card,
            cursor="hand2",
        )
        self._thumb_label.pack(fill="x", padx=2, pady=2)
        self._thumb_label.bind("<Button-1>", lambda _e: self._toggle_zoom_preview())
        self._thumb_cap = tk.Label(
            self._thumb_frame,
            text="点击放大原视频参考帧",
            bg=self._card,
            fg=self._muted,
            font=("Microsoft YaHei UI", 8),
            pady=2,
        )
        self._thumb_cap.pack(fill="x")

        # --- Footer Controls (always visible even when collapsed) ---
        check_row = tk.Frame(outer, bg=self._bg)
        check_row.pack(fill="x", pady=(8, 4))
        self._btn_check = tk.Button(
            check_row,
            text="✓ 检查这一步  (Alt+K)",
            command=self._handle_check_step,
            bg="#1D2B38",
            fg="#7CE3DA",
            activebackground="#283E52",
            activeforeground="#FFFFFF",
            bd=0,
            font=("Microsoft YaHei UI", 9, "bold"),
            cursor="hand2",
            pady=6,
        )
        self._btn_check.pack(fill="x")

        controls = tk.Frame(outer, bg=self._bg)
        controls.pack(fill="x", pady=(2, 4))

        btn_prev = self._mk_btn(controls, "← 上一步", self._on_prev, accent=False)
        btn_prev.pack(side="left", fill="x", expand=True, padx=(0, 4))

        btn_reloc = self._mk_btn(controls, "◎ 照亮", self._on_relocate, accent=False)
        btn_reloc.pack(side="left", fill="x", expand=True, padx=4)

        btn_spot = self._mk_btn(controls, "聚光灯", self._on_toggle_spotlight, accent=False)
        btn_spot.pack(side="left", fill="x", expand=True, padx=4)

        btn_next = self._mk_btn(controls, "下一步 →", self._on_next, accent=True)
        btn_next.pack(side="left", fill="x", expand=True, padx=(4, 0))

        self._lbl_hotkeys = tk.Label(
            outer,
            text="Alt+←/→ 切步 · Alt+K 检查 · Alt+R 照亮 · Alt+S 聚光灯 · Alt+Esc 退",
            bg=self._bg,
            fg="#6E7A8D",
            font=("Microsoft YaHei UI", 8),
            anchor="center",
        )
        self._lbl_hotkeys.pack(fill="x", pady=(2, 0))

        _show_noactivate(r)

    def _handle_check_step(self) -> None:
        if self._on_check_step is not None:
            self._on_check_step()

    def _mk_btn(self, parent: tk.Widget, text: str, cmd: Callable[[], None], accent: bool) -> tk.Button:
        bg = self.accent if accent else self._card_hi
        fg = "#10141A" if accent else self._fg
        abg = "#7CE3DA" if accent else "#303A4B"
        return tk.Button(
            parent,
            text=text,
            command=cmd,
            bg=bg,
            fg=fg,
            activebackground=abg,
            activeforeground=fg,
            bd=0,
            font=("Microsoft YaHei UI", 9, "bold" if accent else "normal"),
            cursor="hand2",
            pady=6,
        )

    def _start_drag(self, event: tk.Event) -> None:
        self._drag_dx = event.x_root - self.root.winfo_x()
        self._drag_dy = event.y_root - self.root.winfo_y()

    def _do_drag(self, event: tk.Event) -> None:
        nx = event.x_root - self._drag_dx
        ny = event.y_root - self._drag_dy
        self.root.geometry(f"+{nx}+{ny}")

    def _toggle_collapse(self) -> None:
        self._collapsed = not self._collapsed
        if self._collapsed:
            self._body.pack_forget()
            self._btn_collapse.config(text="展开")
        else:
            self._body.pack(fill="both", expand=True)
            self._btn_collapse.config(text="收起")
        self._fit_height()

    def _fit_height(self) -> None:
        self.root.update_idletasks()
        req_h = min(self.root.winfo_screenheight() - 120, max(136, self.root.winfo_reqheight()))
        x, y = self.root.winfo_x(), self.root.winfo_y()
        self.root.geometry(f"396x{req_h}+{x}+{y}")

    def set_status(self, text: str, color: str | None = None) -> None:
        self._status_bar.config(text=text, fg=color or self.accent)

    def set_feedback(self, status: str, headline: str, detail: str, source: str = "") -> None:
        """Render tutor check feedback inside the HUD card with status-aware non-punitive colors."""
        badge_text, badge_bg, badge_fg, border_hex = _FEEDBACK_STYLES.get(
            (status or "").strip().lower(),
            ("● 核验反馈", self._card_hi, self.accent, self._border),
        )
        self._feedback_frame.config(bg=border_hex)
        self._fb_badge.config(text=badge_text, bg=badge_bg, fg=badge_fg)
        self._fb_headline.config(text=headline or badge_text)

        src_label = ""
        if source:
            src_low = source.strip().lower()
            if src_low in ("ai", "llm"):
                src_label = "AI助教"
            elif src_low in ("rule", "rules", "local", "local_fallback"):
                src_label = "本地核验"
            else:
                src_label = source.strip()
        self._fb_source.config(text=src_label)

        clean_detail = (detail or "").strip()
        if clean_detail:
            self._fb_detail.config(text=clean_detail)
            if not self._fb_detail.winfo_ismapped():
                self._fb_detail.pack(fill="x", pady=(4, 0))
        else:
            self._fb_detail.pack_forget()

        if not self._feedback_frame.winfo_ismapped():
            if self._thumb_frame.winfo_ismapped():
                self._feedback_frame.pack(fill="x", pady=(0, 6), before=self._thumb_frame)
            else:
                self._feedback_frame.pack(fill="x", pady=(0, 6))
        self._fit_height()

    def clear_feedback(self) -> None:
        """Hide and clear any previous step check feedback."""
        if self._feedback_frame.winfo_ismapped():
            self._feedback_frame.pack_forget()
        self._fb_badge.config(text="")
        self._fb_headline.config(text="")
        self._fb_source.config(text="")
        self._fb_detail.config(text="")
        self._fit_height()

    def render_step(self, step: GuideStep, total_steps: int) -> None:
        self._close_zoom_preview()
        self._lbl_step_counter.config(
            text=f"Wisp · STEP {step.index:02d} / {total_steps:02d}  [{step.timestamp_label}]"
        )
        self._lbl_title.config(text=step.title)

        # Optional goal line
        goal = str(getattr(step, "goal", "") or "").strip()
        if goal:
            self._lbl_goal.config(text=f"🎯 目标：{goal}")
            if not self._lbl_goal.winfo_ismapped():
                self._lbl_goal.pack(fill="x", pady=(3, 0), before=self._badges_frame)
        else:
            self._lbl_goal.pack_forget()

        self._lbl_instr.config(text=step.instruction or "对照下方原视频截图进行操作。")

        # Rebuild badges
        for w in self._badges_frame.winfo_children():
            w.destroy()
        act_cn = ACTION_LABELS.get(step.action_type, step.action_type)
        tk.Label(
            self._badges_frame,
            text=act_cn,
            bg=self._card_hi,
            fg=self.accent,
            font=("Microsoft YaHei UI", 8, "bold"),
            padx=7,
            pady=2,
        ).pack(side="left", padx=(0, 5))

        if step.target:
            tgt_btn = tk.Button(
                self._badges_frame,
                text=f"📋 {step.target}",
                command=lambda t=step.target: self._copy_text(t, f"已复制目标：{t}"),
                bg="#202836",
                fg=self._fg,
                activebackground="#2E3A4E",
                activeforeground=self._fg,
                bd=0,
                font=("Consolas", 9, "bold"),
                cursor="hand2",
                padx=7,
                pady=2,
            )
            tgt_btn.pack(side="left", padx=(0, 5))

        if step.panel:
            tk.Label(
                self._badges_frame,
                text=f"面板：{step.panel}",
                bg=self._bg,
                fg=self._muted,
                font=("Microsoft YaHei UI", 8),
            ).pack(side="left")

        # Rebuild click-to-copy params pills
        for w in self._params_frame.winfo_children():
            w.destroy()
        params = step.params or []
        if params:
            for p in params[:6]:
                row = tk.Frame(self._params_frame, bg=self._card)
                row.pack(fill="x", pady=2)
                tk.Label(
                    row,
                    text=p.name,
                    bg=self._card,
                    fg=self._muted,
                    font=("Microsoft YaHei UI", 9),
                    anchor="w",
                    padx=7,
                    pady=3,
                ).pack(side="left")
                val_btn = tk.Button(
                    row,
                    text=p.value or "-",
                    command=lambda v=p.value, n=p.name: self._copy_text(v, f"已复制 {n} = {v}"),
                    bg="#222C3C",
                    fg=self.accent,
                    activebackground="#2D3B52",
                    activeforeground="#FFFFFF",
                    bd=0,
                    font=("Consolas", 9, "bold"),
                    cursor="hand2",
                    padx=8,
                    pady=2,
                )
                val_btn.pack(side="right", padx=4, pady=2)
            if len(params) > 6:
                tk.Label(
                    self._params_frame,
                    text=f"… 还有 {len(params) - 6} 项参数（见工作台完整笔记）",
                    bg=self._bg,
                    fg="#6E7A8D",
                    font=("Microsoft YaHei UI", 8),
                    anchor="w",
                ).pack(fill="x", pady=(2, 0))

        # Optional principle / reason line
        principle = str(getattr(step, "principle", "") or getattr(step, "reason", "") or "").strip()
        if principle:
            self._lbl_principle.config(text=f"💡 原理：{principle}")
            if not self._lbl_principle.winfo_ismapped():
                if self._feedback_frame.winfo_ismapped():
                    self._lbl_principle.pack(fill="x", pady=(0, 6), before=self._feedback_frame)
                elif self._thumb_frame.winfo_ismapped():
                    self._lbl_principle.pack(fill="x", pady=(0, 6), before=self._thumb_frame)
                else:
                    self._lbl_principle.pack(fill="x", pady=(0, 6))
        else:
            self._lbl_principle.pack_forget()

        # Reference thumbnail
        self._current_frame_path = None
        if step.frame_file:
            fp = self.guide_folder / step.frame_file
            if fp.exists():
                self._current_frame_path = fp
                try:
                    with Image.open(fp) as im:
                        rgb = im.convert("RGB")
                        rgb.thumbnail((342, 176), Image.Resampling.LANCZOS)
                        self._thumb_photo = ImageTk.PhotoImage(rgb)
                        self._thumb_label.config(image=self._thumb_photo)
                        self._thumb_cap.config(text=f"原视频参照 [{step.timestamp_label}] · 点击放大")
                    if not self._thumb_frame.winfo_ismapped():
                        self._thumb_frame.pack(fill="x", pady=(0, 2))
                except Exception:
                    self._thumb_frame.pack_forget()
            else:
                self._thumb_frame.pack_forget()
        else:
            self._thumb_frame.pack_forget()

        self._fit_height()

    def _copy_text(self, value: str, toast: str) -> None:
        if not value:
            return
        try:
            pyperclip.copy(value)
            self.set_status(f"✓ {toast}", color="#68D391")
        except Exception:
            pass

    def _toggle_zoom_preview(self) -> None:
        if self._zoom_win is not None and self._zoom_win.winfo_exists():
            self._close_zoom_preview()
            return
        if not self._current_frame_path or not self._current_frame_path.exists():
            return
        try:
            win = tk.Toplevel(self.root)
            win.withdraw()
            win.overrideredirect(True)
            win.attributes("-topmost", True)
            win.configure(bg=self.accent)
            with Image.open(self._current_frame_path) as im:
                rgb = im.convert("RGB")
                max_w = int(self.root.winfo_screenwidth() * 0.62)
                max_h = int(self.root.winfo_screenheight() * 0.62)
                rgb.thumbnail((max_w, max_h), Image.Resampling.LANCZOS)
                self._zoom_photo = ImageTk.PhotoImage(rgb)
                lbl = tk.Label(win, image=self._zoom_photo, bg="#111317", cursor="hand2")
                lbl.pack(padx=2, pady=2)
                lbl.bind("<Button-1>", lambda _e: self._close_zoom_preview())
                bar = tk.Label(
                    win,
                    text="点击图片任意处关闭大图预览",
                    bg="#13161C",
                    fg=self._muted,
                    font=("Microsoft YaHei UI", 9),
                    pady=4,
                )
                bar.pack(fill="x")
                bar.bind("<Button-1>", lambda _e: self._close_zoom_preview())
                w, h = rgb.size
            cx = (self.root.winfo_screenwidth() - w) // 2
            cy = (self.root.winfo_screenheight() - h) // 2
            win.geometry(f"+{max(20, cx)}+{max(20, cy)}")
            _show_noactivate(win)
            self._zoom_win = win
        except Exception:
            pass

    def _close_zoom_preview(self) -> None:
        if self._zoom_win is not None:
            try:
                self._zoom_win.destroy()
            except Exception:
                pass
            self._zoom_win = None
            self._zoom_photo = None
