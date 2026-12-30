"""Discrete desktop action primitives and atomic Held-Input Ledger.

Matches the interface capabilities (absolute/relative pointer moves, clicks,
persistent drag holds, scroll, named keys, literal text, modifier holds/releases,
high-res crop requests, and on-screen visual annotations) while guaranteeing
held buttons and modifier keys are cleanly released on stop, interruption, or crash.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
import threading
import time
from typing import Any, Literal

from pydantic import BaseModel, Field


class ActionKind(str, Enum):
    MOVE_ABS = "move_abs"
    MOVE_REL = "move_rel"
    CLICK = "click"
    DOUBLE_CLICK = "double_click"
    TRIPLE_CLICK = "triple_click"
    RIGHT_CLICK = "right_click"
    MIDDLE_CLICK = "middle_click"
    MOUSE_DOWN = "mouse_down"
    MOUSE_UP = "mouse_up"
    DRAG = "drag"
    DRAW_PATH = "draw_path"
    SCROLL = "scroll"
    KEY_PRESS = "key_press"
    KEY_DOWN = "key_down"
    KEY_UP = "key_up"
    HOTKEY = "hotkey"
    TYPE_TEXT = "type_text"
    LAUNCH_APP = "launch_app"
    REQUEST_HIGH_RES_CROP = "request_high_res_crop"
    ANNOTATE = "annotate"
    WAIT = "wait"
    YIELD_TO_USER = "yield_to_user"


MouseButton = Literal["left", "right", "middle", "x1", "x2"]
ScrollDirection = Literal["up", "down", "left", "right"]


class DesktopAction(BaseModel):
    """Single discrete action issued by the reasoning loop."""

    kind: ActionKind
    intent: str = Field(default="", max_length=300)
    monitor_id: str | None = None
    end_monitor_id: str | None = None
    x_norm: int | None = Field(default=None, ge=0, le=999)
    y_norm: int | None = Field(default=None, ge=0, le=999)
    end_x_norm: int | None = Field(default=None, ge=0, le=999)
    end_y_norm: int | None = Field(default=None, ge=0, le=999)
    strokes: list[list[tuple[int, int]]] = Field(default_factory=list)
    shapes: list[Any] = Field(default_factory=list)
    svg: str | None = None
    draw_subject: str | None = None
    canvas_box: tuple[int, int, int, int] | None = None
    dx_px: int | None = None
    dy_px: int | None = None
    button: MouseButton = "left"
    key: str | None = None
    keys: list[str] = Field(default_factory=list)
    text: str | None = None
    press_enter: bool = False
    app_name: str | None = None
    force_new_window: bool = False
    direction: ScrollDirection | None = None
    magnitude_px: int = Field(default=300, ge=1, le=5000)
    crop_width_px: int = Field(default=640, ge=64, le=3440)
    crop_height_px: int = Field(default=640, ge=64, le=1440)
    wait_ms: int = Field(default=250, ge=0, le=10000)
    annotation_label: str | None = None
    annotation_box_norm: tuple[int, int, int, int] | None = None
    arrow_from_norm: tuple[int, int] | None = None
    expected_process: str | None = None
    expected_window_title_substr: str | None = None
    is_submit_like: bool = False
    model_safety_decision: Literal["allowed", "require_confirmation", "blocked"] = "allowed"


class ActionBatch(BaseModel):
    """Bounded micro-batch of safe correlated actions (e.g. click field + type text)."""

    batch_id: str
    topology_fingerprint: str
    actions: list[DesktopAction] = Field(min_length=1, max_length=6)


@dataclass(frozen=True)
class ReleaseEvent:
    """Explicit OS UP event emitted to unwind a held mouse button or key."""

    kind: Literal["mouse_up", "key_up"]
    target: str
    held_duration_ms: float


@dataclass
class HeldEntry:
    kind: Literal["mouse", "key"]
    target: str
    pressed_at_ns: int


@dataclass
class HeldInputLedger:
    """Thread-safe tracker for active mouse_down / key_down so Stop/Interrupt unwinds atomically."""

    _entries: list[HeldEntry] = field(default_factory=list)
    _lock: threading.RLock = field(default_factory=threading.RLock, init=False, repr=False, compare=False)

    @property
    def active_holds(self) -> tuple[tuple[str, str], ...]:
        with self._lock:
            return tuple((e.kind, e.target) for e in self._entries)

    def has_holds(self) -> bool:
        with self._lock:
            return bool(self._entries)

    def record_mouse_down(self, button: MouseButton, now_ns: int | None = None) -> None:
        ts = time.perf_counter_ns() if now_ns is None else now_ns
        with self._lock:
            if not any(e.kind == "mouse" and e.target == button for e in self._entries):
                self._entries.append(HeldEntry(kind="mouse", target=button, pressed_at_ns=ts))

    def record_mouse_up(self, button: MouseButton) -> bool:
        with self._lock:
            before = len(self._entries)
            self._entries = [
                e for e in self._entries if not (e.kind == "mouse" and e.target == button)
            ]
            return len(self._entries) < before

    def record_key_down(self, key: str, now_ns: int | None = None) -> None:
        norm = key.strip().lower()
        ts = time.perf_counter_ns() if now_ns is None else now_ns
        with self._lock:
            if not any(e.kind == "key" and e.target == norm for e in self._entries):
                self._entries.append(HeldEntry(kind="key", target=norm, pressed_at_ns=ts))

    def record_key_up(self, key: str) -> bool:
        norm = key.strip().lower()
        with self._lock:
            before = len(self._entries)
            self._entries = [
                e for e in self._entries if not (e.kind == "key" and e.target == norm)
            ]
            return len(self._entries) < before

    def expired_holds(self, max_hold_ms: float, now_ns: int | None = None) -> list[HeldEntry]:
        ts = time.perf_counter_ns() if now_ns is None else now_ns
        threshold_ns = int(max_hold_ms * 1_000_000)
        with self._lock:
            return [e for e in self._entries if (ts - e.pressed_at_ns) >= threshold_ns]

    def drain_release_plan(self, now_ns: int | None = None) -> list[ReleaseEvent]:
        """Atomically clear ledger and return LIFO release events for every held input."""
        ts = time.perf_counter_ns() if now_ns is None else now_ns
        plan: list[ReleaseEvent] = []
        with self._lock:
            while self._entries:
                entry = self._entries.pop()
                elapsed_ms = max(0.0, (ts - entry.pressed_at_ns) / 1_000_000.0)
                ev_kind: Literal["mouse_up", "key_up"] = (
                    "mouse_up" if entry.kind == "mouse" else "key_up"
                )
                plan.append(
                    ReleaseEvent(
                        kind=ev_kind,
                        target=entry.target,
                        held_duration_ms=round(elapsed_ms, 3),
                    )
                )
        return plan


def action_summary(action: DesktopAction) -> dict[str, Any]:
    """Compact JSON-safe summary for step history and overlay badges."""
    return action.model_dump(mode="json", exclude_none=True, exclude_defaults=True)
