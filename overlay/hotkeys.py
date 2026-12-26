"""Global non-blocking keyboard listener for Wisp overlay (0ms hotkey detection & spotlight hold).

Uses Windows virtual-key codes (vk) so Ctrl+<letter> combinations are matched accurately
without getting mangled into ASCII control codes, and never blocks or consumes events
intended for AE / Blender / Houdini.
"""

from __future__ import annotations

import ctypes
import sys
import threading
import time
from typing import Callable

from pynput import keyboard

_MOD_ALIASES = {
    "ctrl": "ctrl",
    "control": "ctrl",
    "cmd": "ctrl",
    "shift": "shift",
    "alt": "alt",
    "option": "alt",
}

_KEY_ALIASES = {
    "space": "space",
    "spacebar": "space",
    "空格": "space",
    "enter": "enter",
    "return": "enter",
    "回车": "enter",
    "esc": "esc",
    "escape": "esc",
    "tab": "tab",
    "backspace": "backspace",
    "delete": "delete",
    "del": "delete",
    "up": "up",
    "down": "down",
    "left": "left",
    "right": "right",
    "plus": "=",
    "minus": "-",
}


def parse_hotkey_combo(combo: str) -> tuple[frozenset[str], str] | None:
    """Parse strings like 'Ctrl+Y', 'Ctrl+Shift+C', 'Ctrl+Space', 'Space+G', 'P', 'F3' into (mods, main_key).

    Supports Houdini-style hold-Space chord shortcuts (e.g. 'Space+G', 'Space+H') where
    'space' acts as a modifier when paired with another key, and as main_key when alone or with Ctrl/Alt/Shift.
    """
    raw = (combo or "").strip()
    if not raw:
        return None
    # Take first option if separated by / or 、
    raw = raw.split("/")[0].split("、")[0].strip()
    parts = [p.strip().lower() for p in raw.split("+") if p.strip()]
    if not parts:
        return None

    mods: set[str] = set()
    non_mods: list[str] = []
    for part in parts:
        if part in _MOD_ALIASES:
            mods.add(_MOD_ALIASES[part])
        elif part in _KEY_ALIASES:
            non_mods.append(_KEY_ALIASES[part])
        elif len(part) == 1 and part.isalnum():
            non_mods.append(part)
        elif part.startswith("f") and part[1:].isdigit():
            non_mods.append(part)
        else:
            non_mods.append(part)

    if not non_mods:
        return None
    if len(non_mods) == 1:
        main_key = non_mods[0]
    else:
        # Promote leading 'space' into hold-modifier when combined with another key (e.g. Space+G)
        remaining: list[str] = []
        for token in non_mods:
            if token == "space":
                mods.add("space")
            else:
                remaining.append(token)
        if len(remaining) != 1:
            return None
        main_key = remaining[0]

    if not main_key:
        return None
    return frozenset(mods), main_key


def _normalize_pynput_key(key: keyboard.Key | keyboard.KeyCode) -> tuple[str | None, str | None]:
    """Return (modifier_name_or_None, main_key_name_or_None)."""
    if key in (keyboard.Key.ctrl, keyboard.Key.ctrl_l, keyboard.Key.ctrl_r):
        return "ctrl", None
    if key in (keyboard.Key.shift, keyboard.Key.shift_l, keyboard.Key.shift_r):
        return "shift", None
    if key in (keyboard.Key.alt, keyboard.Key.alt_l, keyboard.Key.alt_r, keyboard.Key.alt_gr):
        return "alt", None

    special_map = {
        keyboard.Key.space: "space",
        keyboard.Key.enter: "enter",
        keyboard.Key.esc: "esc",
        keyboard.Key.tab: "tab",
        keyboard.Key.backspace: "backspace",
        keyboard.Key.delete: "delete",
        keyboard.Key.up: "up",
        keyboard.Key.down: "down",
        keyboard.Key.left: "left",
        keyboard.Key.right: "right",
    }
    if key in special_map:
        return None, special_map[key]

    # Function keys F1..F12
    name = getattr(key, "name", None)
    if isinstance(name, str) and name.startswith("f") and name[1:].isdigit():
        return None, name.lower()

    # Use Windows virtual-key code first so Ctrl+Y / Ctrl+D don't turn into \x19 / \x04
    vk = getattr(key, "vk", None)
    if isinstance(vk, int):
        if 0x41 <= vk <= 0x5A:  # A-Z
            return None, chr(vk).lower()
        if 0x30 <= vk <= 0x39:  # 0-9
            return None, chr(vk)
        if 0x60 <= vk <= 0x69:  # Numpad 0-9
            return None, chr(ord("0") + (vk - 0x60))
        if vk == 0x20:
            return None, "space"
        if 0x70 <= vk <= 0x7B:  # F1-F12
            return None, f"f{vk - 0x6F}"

    ch = getattr(key, "char", None)
    if isinstance(ch, str) and len(ch) == 1 and ch.isprintable():
        return None, ch.lower()
    return None, None


class GlobalHotkeyMonitor:
    """Listens for step hotkey detection, navigation/check hotkeys, and hold-to-spotlight."""

    def __init__(
        self,
        on_step_hotkey: Callable[[], None],
        on_next: Callable[[], None],
        on_prev: Callable[[], None],
        on_relocate: Callable[[], None],
        on_copy: Callable[[], None],
        on_spotlight: Callable[[bool], None],
        on_quit: Callable[[], None],
        on_check_step: Callable[[], None] | None = None,
        can_trigger_step_hotkey: Callable[[], bool] | None = None,
    ) -> None:
        self._on_step_hotkey = on_step_hotkey
        self._on_next = on_next
        self._on_prev = on_prev
        self._on_relocate = on_relocate
        self._on_copy = on_copy
        self._on_spotlight = on_spotlight
        self._on_quit = on_quit
        self._on_check_step = on_check_step
        self._can_trigger_step_hotkey = can_trigger_step_hotkey

        self._lock = threading.Lock()
        self._active_mods: set[str] = set()
        self._pressed_main_keys: set[str] = set()
        self._mod_press_ts: dict[str, float] = {}
        self._expected_combo: tuple[frozenset[str], str] | None = None
        self._spotlight_active = False
        self._last_fire: dict[str, float] = {}
        self._listener: keyboard.Listener | None = None

    def set_expected_hotkey(self, combo_str: str | None) -> None:
        with self._lock:
            self._expected_combo = parse_hotkey_combo(combo_str or "")

    def sync_spotlight_state(self, active: bool) -> None:
        """Keep hold-hotkey state aligned with HUD button toggle & step resets."""
        with self._lock:
            self._spotlight_active = bool(active)

    def _heal_stuck_modifiers_locked(self) -> None:
        """Self-heal modifier set using Win32 GetAsyncKeyState if a modifier appears stuck (>1.5s)."""
        if sys.platform != "win32" or not self._active_mods:
            return
        now = time.monotonic()
        try:
            user32 = ctypes.windll.user32
            vk_groups = {
                "ctrl": (0x11, 0xA2, 0xA3),
                "shift": (0x10, 0xA0, 0xA1),
                "alt": (0x12, 0xA4, 0xA5),
                "space": (0x20,),
            }
            for mod_name in list(self._active_mods):
                if (now - self._mod_press_ts.get(mod_name, now)) < 1.5:
                    continue
                vks = vk_groups.get(mod_name, ())
                if vks and not any((user32.GetAsyncKeyState(vk) & 0x8000) for vk in vks):
                    self._active_mods.discard(mod_name)
                    self._mod_press_ts.pop(mod_name, None)
        except Exception:
            pass

    def start(self) -> None:
        if self._listener is not None:
            return
        self._listener = keyboard.Listener(
            on_press=self._handle_press,
            on_release=self._handle_release,
        )
        self._listener.daemon = True
        self._listener.start()

    def stop(self) -> None:
        if self._listener is not None:
            try:
                self._listener.stop()
            except Exception:
                pass
            self._listener = None

    def _debounced(self, tag: str, gap_sec: float = 0.25) -> bool:
        now = time.monotonic()
        prev = self._last_fire.get(tag, 0.0)
        if now - prev < gap_sec:
            return False
        self._last_fire[tag] = now
        return True

    def _handle_press(self, key: keyboard.Key | keyboard.KeyCode) -> None:
        mod, main = _normalize_pynput_key(key)
        fire_cb: Callable[[], None] | None = None
        spotlight_change: bool | None = None
        step_hotkey_matched = False

        with self._lock:
            if mod:
                self._active_mods.add(mod)
                self._mod_press_ts[mod] = time.monotonic()
                return

            if not main:
                return

            # Track Space as a chord modifier when held (for combos like Space+G)
            if main == "space":
                self._active_mods.add("space")
                self._mod_press_ts["space"] = time.monotonic()

            # Ignore OS key-repeat while the same main key is already held down
            is_repeat = main in self._pressed_main_keys
            self._pressed_main_keys.add(main)
            if is_repeat:
                return

            self._heal_stuck_modifiers_locked()
            # When main key itself is 'space' (e.g. Ctrl+Space), don't treat 'space' as a modifier of itself
            mods_now = frozenset(m for m in self._active_mods if not (main == "space" and m == "space"))

            # 1. Hold Alt+S -> spotlight dim mode
            if mods_now == frozenset({"alt"}) and main == "s":
                if not self._spotlight_active:
                    self._spotlight_active = True
                    spotlight_change = True

            # 2. Global Wisp controls (Alt + Right/Left/R/K/C/Esc)
            elif mods_now == frozenset({"alt"}) and main in ("right", "n"):
                if self._debounced("next"):
                    fire_cb = self._on_next
            elif mods_now == frozenset({"alt"}) and main in ("left", "p"):
                if self._debounced("prev"):
                    fire_cb = self._on_prev
            elif mods_now == frozenset({"alt"}) and main == "r":
                if self._debounced("relocate", 0.35):
                    fire_cb = self._on_relocate
            elif mods_now == frozenset({"alt"}) and main == "k":
                if self._on_check_step is not None and self._debounced("check_step", 0.35):
                    fire_cb = self._on_check_step
            elif mods_now == frozenset({"alt"}) and main == "c":
                if self._debounced("copy"):
                    fire_cb = self._on_copy
            elif mods_now == frozenset({"alt"}) and main == "esc":
                if self._debounced("quit"):
                    fire_cb = self._on_quit

            # 3. Step target hotkey / quick_search trigger (guarded by foreground + panel check)
            elif self._expected_combo is not None:
                exp_mods, exp_key = self._expected_combo
                if main == exp_key and exp_mods.issubset(mods_now):
                    # Require exact modifier match (including Space chord) or no Ctrl/Alt/Space when expecting bare key
                    if exp_mods == mods_now or (not exp_mods and not (mods_now & {"ctrl", "alt", "space"})):
                        step_hotkey_matched = True

        if step_hotkey_matched:
            allowed = True
            if self._can_trigger_step_hotkey is not None:
                try:
                    allowed = bool(self._can_trigger_step_hotkey())
                except Exception:
                    allowed = False
            if allowed:
                with self._lock:
                    if self._debounced("step_hotkey", 0.35):
                        fire_cb = self._on_step_hotkey

        if spotlight_change is not None:
            try:
                self._on_spotlight(spotlight_change)
            except Exception:
                pass
        if fire_cb is not None:
            try:
                fire_cb()
            except Exception:
                pass

    def _handle_release(self, key: keyboard.Key | keyboard.KeyCode) -> None:
        mod, main = _normalize_pynput_key(key)
        turn_off = False
        with self._lock:
            if mod:
                self._active_mods.discard(mod)
                self._mod_press_ts.pop(mod, None)
                if mod == "alt" and self._spotlight_active:
                    self._spotlight_active = False
                    turn_off = True
            elif main:
                self._pressed_main_keys.discard(main)
                if main == "space":
                    self._active_mods.discard("space")
                    self._mod_press_ts.pop("space", None)
                if main == "s" and self._spotlight_active:
                    self._spotlight_active = False
                    turn_off = True

        if turn_off:
            try:
                self._on_spotlight(False)
            except Exception:
                pass
