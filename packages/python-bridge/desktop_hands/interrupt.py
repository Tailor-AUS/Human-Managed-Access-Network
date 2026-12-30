"""Non-exclusive physical user input monitor and global emergency Stop hotkey.

Passively observes Win32 low-level mouse and keyboard events via pynput hooks
without ever suppressing or taking exclusive control of user devices:
1. Ignores Visor's own synthetic SendInput events (tagged with VISOR_EXTRA_INFO
   or LL*HF_INJECTED flags).
2. Always watches for the global emergency stop hotkey (Ctrl+Alt+Pause) and
   fires the L1 stop callback immediately (<15 ms) even when Visor is unfocused.
3. While Visor is actively automating or holding inputs (`is_active_fn()`), any
   conflicting physical mouse movement (>= physical_takeover_px), physical mouse
   click, or physical key press immediately interrupts automation and unwinds
   all held keys/buttons.
"""

from __future__ import annotations

import math
import threading
import time
from typing import Callable

from desktop_hands.executor import VISOR_EXTRA_INFO


WM_MOUSEMOVE = 0x0200
WM_LBUTTONDOWN = 0x0201
WM_RBUTTONDOWN = 0x0204
WM_MBUTTONDOWN = 0x0207
WM_XBUTTONDOWN = 0x020B
WM_KEYDOWN = 0x0100
WM_KEYUP = 0x0101
WM_SYSKEYDOWN = 0x0104
WM_SYSKEYUP = 0x0105

LLMHF_INJECTED = 0x00000001
LLMHF_LOWER_IL_INJECTED = 0x00000002
LLKHF_INJECTED = 0x00000010
LLKHF_LOWER_IL_INJECTED = 0x00000002

VK_CANCEL = 0x03  # Windows emits VK_CANCEL (Ctrl+Break) when Ctrl is held with Pause!
VK_CONTROL = 0x11
VK_LCONTROL = 0xA2
VK_RCONTROL = 0xA3
VK_MENU = 0x12
VK_LMENU = 0xA4
VK_RMENU = 0xA5
VK_PAUSE = 0x13
VK_CAPITAL = 0x14
VK_NUMLOCK = 0x90
VK_SCROLL = 0x91

_CTRL_VKS = {VK_CONTROL, VK_LCONTROL, VK_RCONTROL}
_ALT_VKS = {VK_MENU, VK_LMENU, VK_RMENU}
_STOP_TRIGGER_VKS = {VK_PAUSE, VK_CANCEL}
_NON_CONFLICT_LOCK_VKS = {VK_CAPITAL, VK_NUMLOCK, VK_SCROLL}


class PhysicalInputMonitor:
    """Passive, non-exclusive observer for physical conflicts and global stop hotkey."""

    def __init__(
        self,
        *,
        on_interrupt: Callable[[str, str], None],
        is_automation_active: Callable[[], bool],
        get_synthetic_cursor: Callable[[], tuple[tuple[int, int] | None, int]],
        physical_takeover_px: int = 15,
        planning_takeover_px: int | None = None,
        cooldown_ms: float = 250.0,
    ) -> None:
        self._on_interrupt = on_interrupt
        self._is_automation_active = is_automation_active
        self._get_synthetic_cursor = get_synthetic_cursor
        self._physical_takeover_px = max(4, int(physical_takeover_px))
        self._planning_takeover_px = (
            max(self._physical_takeover_px, int(planning_takeover_px))
            if planning_takeover_px is not None
            else self._physical_takeover_px
        )
        self._cooldown_ns = int(max(50.0, cooldown_ms) * 1_000_000)

        self._lock = threading.Lock()
        self._pressed_vks: set[int] = set()
        self._active_move_anchor: tuple[int, int] | None = None
        self._grace_until_ns: int = 0
        self._last_fire_ns: int = 0
        self._mouse_listener = None
        self._key_listener = None
        self._running = False
        self._last_error: str | None = None

    def arm_grace(self, seconds: float = 1.2, *, now_ns: int | None = None) -> None:
        """Briefly ignore hand-off-button mouse jitter right after user clicks Run/Resume/Approve.

        Global Ctrl+Alt+Pause emergency stop ALWAYS bypasses grace immediately.
        """
        ts = time.perf_counter_ns() if now_ns is None else now_ns
        with self._lock:
            self._grace_until_ns = max(self._grace_until_ns, ts + int(max(0.0, seconds) * 1_000_000_000))
            self._active_move_anchor = None

    @property
    def running(self) -> bool:
        return self._running

    @property
    def last_error(self) -> str | None:
        return self._last_error

    def start(self) -> bool:
        """Start passive Win32 listeners without suppressing any user input."""
        if self._running:
            return True
        try:
            from pynput import keyboard, mouse

            self._mouse_listener = mouse.Listener(
                win32_event_filter=self._mouse_filter,
                suppress=False,
            )
            self._key_listener = keyboard.Listener(
                win32_event_filter=self._keyboard_filter,
                suppress=False,
            )
            self._mouse_listener.daemon = True
            self._key_listener.daemon = True
            self._mouse_listener.start()
            self._key_listener.start()
            self._running = True
            self._last_error = None
            return True
        except Exception as exc:
            self._last_error = str(exc)
            self.stop()
            return False

    def stop(self) -> None:
        self._running = False
        for attr in ("_mouse_listener", "_key_listener"):
            listener = getattr(self, attr, None)
            setattr(self, attr, None)
            if listener is not None:
                try:
                    listener.stop()
                except Exception:
                    pass
        with self._lock:
            self._pressed_vks.clear()
            self._active_move_anchor = None

    def _fire_interrupt(self, reason: str, source: str) -> bool:
        now = time.perf_counter_ns()
        with self._lock:
            if (now - self._last_fire_ns) < self._cooldown_ns:
                return False
            self._last_fire_ns = now
        # Dispatch asynchronously so the Windows low-level hook returns in microseconds!
        threading.Thread(
            target=self._safe_invoke_callback,
            args=(reason, source),
            name="visor-interrupt-dispatch",
            daemon=True,
        ).start()
        return True

    def _safe_invoke_callback(self, reason: str, source: str) -> None:
        try:
            self._on_interrupt(reason, source)
        except Exception:
            pass

    @staticmethod
    def _extract_extra_info(val: object) -> int:
        if val is None:
            return 0
        if isinstance(val, int):
            return val
        inner = getattr(val, "value", None)
        return int(inner) if isinstance(inner, int) else 0

    def handle_mouse_event(
        self,
        *,
        msg: int,
        x: int,
        y: int,
        flags: int,
        extra_info: int,
        now_ns: int | None = None,
    ) -> str | None:
        """Pure event evaluator (also directly unit-testable without OS hooks)."""
        if extra_info == VISOR_EXTRA_INFO or (flags & (LLMHF_INJECTED | LLMHF_LOWER_IL_INJECTED)):
            return None
        if not self._is_automation_active():
            with self._lock:
                self._active_move_anchor = None
            return None

        ts = time.perf_counter_ns() if now_ns is None else now_ns
        with self._lock:
            in_grace = ts < self._grace_until_ns
            if in_grace and msg == WM_MOUSEMOVE:
                self._active_move_anchor = (x, y)
                return None

        if msg in (WM_LBUTTONDOWN, WM_RBUTTONDOWN, WM_MBUTTONDOWN, WM_XBUTTONDOWN):
            if in_grace and msg == WM_LBUTTONDOWN:
                return None
            reason = "Conflicting physical mouse click detected; yielding immediately and releasing holds."
            self._fire_interrupt(reason, "physical_mouse_click")
            return "physical_mouse_click"

        if msg == WM_MOUSEMOVE:
            last_pos, last_ts_ns = self._get_synthetic_cursor()
            if last_pos is not None and (ts - last_ts_ns) <= 5_000_000_000:
                anchor = last_pos
                threshold = float(self._physical_takeover_px)
                with self._lock:
                    self._active_move_anchor = None
            else:
                # Planning or keyboard-only phase before Visor touches the pointer:
                # use planning_takeover_px so normal resting hand jitter never aborts the task.
                threshold = float(self._planning_takeover_px)
                with self._lock:
                    if self._active_move_anchor is None:
                        self._active_move_anchor = (x, y)
                        return None
                    anchor = self._active_move_anchor
            dist = math.hypot(x - anchor[0], y - anchor[1])
            if dist >= threshold:
                with self._lock:
                    self._active_move_anchor = None
                reason = (
                    f"Conflicting physical mouse movement ({dist:.1f} px) detected; "
                    "interrupting automation and releasing holds."
                )
                self._fire_interrupt(reason, "physical_mouse_move")
                return "physical_mouse_move"
        return None

    def handle_key_event(
        self,
        *,
        msg: int,
        vk_code: int,
        flags: int,
        extra_info: int,
        now_ns: int | None = None,
    ) -> str | None:
        """Pure keyboard event evaluator for global stop hotkey and physical key conflicts."""
        if extra_info == VISOR_EXTRA_INFO or (flags & (LLKHF_INJECTED | LLKHF_LOWER_IL_INJECTED)):
            return None

        is_down = msg in (WM_KEYDOWN, WM_SYSKEYDOWN)
        is_up = msg in (WM_KEYUP, WM_SYSKEYUP)
        if not (is_down or is_up):
            return None

        ts = time.perf_counter_ns() if now_ns is None else now_ns
        with self._lock:
            if is_down:
                self._pressed_vks.add(vk_code)
            else:
                self._pressed_vks.discard(vk_code)
            ctrl_held = bool(self._pressed_vks & _CTRL_VKS)
            alt_held = bool(self._pressed_vks & _ALT_VKS)
            in_grace = ts < self._grace_until_ns

        if is_down and vk_code in _STOP_TRIGGER_VKS and ctrl_held and alt_held:
            reason = "Global emergency stop hotkey (Ctrl+Alt+Pause) pressed."
            self._fire_interrupt(reason, "global_stop_hotkey")
            return "global_stop_hotkey"

        if is_down and not in_grace and self._is_automation_active():
            # Ignore lone modifiers (Ctrl/Alt) and toggle lock keys (Caps/Num/Scroll Lock)
            if vk_code not in (_CTRL_VKS | _ALT_VKS | _NON_CONFLICT_LOCK_VKS):
                reason = (
                    f"Conflicting physical keyboard input (vk=0x{vk_code:02X}) detected; "
                    "interrupting automation and releasing holds."
                )
                self._fire_interrupt(reason, "physical_keyboard")
                return "physical_keyboard"
        return None

    def _mouse_filter(self, msg: int, data: object) -> bool:
        try:
            self.handle_mouse_event(
                msg=int(msg),
                x=int(data.pt.x),  # type: ignore[attr-defined]
                y=int(data.pt.y),  # type: ignore[attr-defined]
                flags=int(data.flags),  # type: ignore[attr-defined]
                extra_info=self._extract_extra_info(getattr(data, "dwExtraInfo", 0)),
            )
        except Exception:
            pass
        return True  # Always non-exclusive!

    def _keyboard_filter(self, msg: int, data: object) -> bool:
        try:
            self.handle_key_event(
                msg=int(msg),
                vk_code=int(data.vkCode),  # type: ignore[attr-defined]
                flags=int(data.flags),  # type: ignore[attr-defined]
                extra_info=self._extract_extra_info(getattr(data, "dwExtraInfo", 0)),
            )
        except Exception:
            pass
        return True  # Always non-exclusive!
