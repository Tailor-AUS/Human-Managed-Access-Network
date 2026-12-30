"""Per-Monitor DPI Aware (PMv2) multi-monitor geometry and coordinate transforms.

Handles negative virtual-desktop coordinates (e.g. stacked monitors with Y < 0),
mixed DPI scales, normalized 0..999 model coordinates, SendInput VIRTUALDESK
0..65535 absolute mapping with exact pixel-center round-trip, and clamped 1:1
high-resolution crop rectangles.
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import hashlib
import json
import math
from dataclasses import dataclass
from typing import Sequence


DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = ctypes.c_void_p(-4)
MDT_EFFECTIVE_DPI = 0
SM_XVIRTUALSCREEN = 76
SM_YVIRTUALSCREEN = 77
SM_CXVIRTUALSCREEN = 78
SM_CYVIRTUALSCREEN = 79
MONITORINFOF_PRIMARY = 1


@dataclass(frozen=True)
class Rect:
    left: int
    top: int
    width: int
    height: int

    @property
    def right(self) -> int:
        return self.left + self.width

    @property
    def bottom(self) -> int:
        return self.top + self.height

    def contains(self, px: int, py: int) -> bool:
        return self.left <= px < self.right and self.top <= py < self.bottom


@dataclass(frozen=True)
class MonitorInfo:
    monitor_id: str
    device_name: str
    is_primary: bool
    bounds: Rect
    work_area: Rect
    dpi_x: int = 96
    dpi_y: int = 96

    @property
    def scale_x(self) -> float:
        return self.dpi_x / 96.0

    @property
    def scale_y(self) -> float:
        return self.dpi_y / 96.0


@dataclass(frozen=True)
class DesktopTopology:
    virtual_bounds: Rect
    monitors: tuple[MonitorInfo, ...]

    def get_monitor(self, monitor_id: str) -> MonitorInfo:
        for mon in self.monitors:
            if mon.monitor_id == monitor_id or mon.device_name == monitor_id:
                return mon
        raise KeyError(f"Unknown monitor_id: {monitor_id}")

    def monitor_at(self, px: int, py: int) -> MonitorInfo | None:
        for mon in self.monitors:
            if mon.bounds.contains(px, py):
                return mon
        return None

    def primary_monitor(self) -> MonitorInfo:
        for mon in self.monitors:
            if mon.is_primary:
                return mon
        if not self.monitors:
            raise RuntimeError("No active monitors in topology")
        return self.monitors[0]

    def fingerprint(self) -> str:
        payload = {
            "virtual": (
                self.virtual_bounds.left,
                self.virtual_bounds.top,
                self.virtual_bounds.width,
                self.virtual_bounds.height,
            ),
            "monitors": [
                (
                    m.monitor_id,
                    m.device_name,
                    m.is_primary,
                    m.bounds.left,
                    m.bounds.top,
                    m.bounds.width,
                    m.bounds.height,
                    m.dpi_x,
                    m.dpi_y,
                )
                for m in self.monitors
            ],
        }
        raw = json.dumps(payload, sort_keys=True).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()[:16]


def enable_per_monitor_dpi_v2() -> bool:
    """Opt the current process into Per-Monitor DPI Awareness V2."""
    try:
        user32 = ctypes.windll.user32
        user32.SetProcessDpiAwarenessContext.argtypes = [ctypes.c_void_p]
        user32.SetProcessDpiAwarenessContext.restype = wintypes.BOOL
        ok = bool(user32.SetProcessDpiAwarenessContext(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2))
        if ok:
            return True
    except Exception:
        pass
    try:
        shcore = ctypes.windll.shcore
        # PROCESS_PER_MONITOR_DPI_AWARE = 2
        res = shcore.SetProcessDpiAwareness(2)
        return res == 0
    except Exception:
        return False


class _MONITORINFOEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("rcMonitor", wintypes.RECT),
        ("rcWork", wintypes.RECT),
        ("dwFlags", wintypes.DWORD),
        ("szDevice", wintypes.WCHAR * 32),
    ]


def query_live_topology() -> DesktopTopology:
    """Read live Windows virtual screen and per-monitor physical bounds + DPI."""
    enable_per_monitor_dpi_v2()
    user32 = ctypes.windll.user32
    shcore = getattr(ctypes.windll, "shcore", None)

    v_left = int(user32.GetSystemMetrics(SM_XVIRTUALSCREEN))
    v_top = int(user32.GetSystemMetrics(SM_YVIRTUALSCREEN))
    v_width = int(user32.GetSystemMetrics(SM_CXVIRTUALSCREEN))
    v_height = int(user32.GetSystemMetrics(SM_CYVIRTUALSCREEN))
    virtual_bounds = Rect(v_left, v_top, v_width, v_height)

    monitors: list[MonitorInfo] = []
    MONITORENUMPROC = ctypes.WINFUNCTYPE(
        wintypes.BOOL,
        wintypes.HMONITOR,
        wintypes.HDC,
        ctypes.POINTER(wintypes.RECT),
        wintypes.LPARAM,
    )

    def _callback(hmonitor, _hdc, _lprect, _lparam) -> bool:
        info = _MONITORINFOEXW()
        info.cbSize = ctypes.sizeof(_MONITORINFOEXW)
        if not user32.GetMonitorInfoW(hmonitor, ctypes.byref(info)):
            return True

        dpi_x = wintypes.UINT(96)
        dpi_y = wintypes.UINT(96)
        if shcore is not None:
            try:
                hr = shcore.GetDpiForMonitor(
                    hmonitor, MDT_EFFECTIVE_DPI, ctypes.byref(dpi_x), ctypes.byref(dpi_y)
                )
                if hr != 0:
                    dpi_x.value, dpi_y.value = 96, 96
            except Exception:
                dpi_x.value, dpi_y.value = 96, 96

        rc = info.rcMonitor
        wk = info.rcWork
        device_name = info.szDevice or f"MONITOR_{len(monitors) + 1}"
        # Normalize canonical short monitor_id like DISPLAY1 / DISPLAY2
        short_id = device_name.replace("\\\\.\\", "")
        monitors.append(
            MonitorInfo(
                monitor_id=short_id,
                device_name=device_name,
                is_primary=bool(info.dwFlags & MONITORINFOF_PRIMARY),
                bounds=Rect(rc.left, rc.top, rc.right - rc.left, rc.bottom - rc.top),
                work_area=Rect(wk.left, wk.top, wk.right - wk.left, wk.bottom - wk.top),
                dpi_x=int(dpi_x.value),
                dpi_y=int(dpi_y.value),
            )
        )
        return True

    cb = MONITORENUMPROC(_callback)
    user32.EnumDisplayMonitors(0, 0, cb, 0)
    monitors.sort(key=lambda m: (not m.is_primary, m.monitor_id))
    return DesktopTopology(virtual_bounds=virtual_bounds, monitors=tuple(monitors))


def query_cursor_physical_pos() -> tuple[int, int]:
    """Return physical desktop cursor coordinates (supports negative Y/X monitors)."""
    pt = wintypes.POINT()
    ctypes.windll.user32.GetCursorPos(ctypes.byref(pt))
    return int(pt.x), int(pt.y)


def normalized_to_monitor_px(
    monitor: MonitorInfo, x_norm: float, y_norm: float, grid_max: int = 999
) -> tuple[int, int]:
    """Map model normalized coordinates [0..grid_max] to target monitor physical pixels."""
    if grid_max <= 0:
        raise ValueError("grid_max must be positive")
    xn = max(0.0, min(float(grid_max), float(x_norm)))
    yn = max(0.0, min(float(grid_max), float(y_norm)))
    px = monitor.bounds.left + round((xn / grid_max) * (monitor.bounds.width - 1))
    py = monitor.bounds.top + round((yn / grid_max) * (monitor.bounds.height - 1))
    px = max(monitor.bounds.left, min(monitor.bounds.right - 1, px))
    py = max(monitor.bounds.top, min(monitor.bounds.bottom - 1, py))
    return int(px), int(py)


def monitor_px_to_normalized(
    monitor: MonitorInfo, px: int, py: int, grid_max: int = 999
) -> tuple[int, int]:
    """Map monitor physical pixels back to model normalized coordinates [0..grid_max]."""
    if monitor.bounds.width <= 1 or monitor.bounds.height <= 1:
        return 0, 0
    rel_x = max(0, min(monitor.bounds.width - 1, px - monitor.bounds.left))
    rel_y = max(0, min(monitor.bounds.height - 1, py - monitor.bounds.top))
    nx = round((rel_x / (monitor.bounds.width - 1)) * grid_max)
    ny = round((rel_y / (monitor.bounds.height - 1)) * grid_max)
    return int(max(0, min(grid_max, nx))), int(max(0, min(grid_max, ny)))


def physical_px_to_virtual_desk_abs(
    virtual_bounds: Rect, px: int, py: int
) -> tuple[int, int]:
    """Map physical screen pixel (including negative coords) to SendInput VIRTUALDESK [0..65535].

    Uses pixel-center projection `floor(((p - origin) + 0.5) * 65536 / span)` so
    Win32's inverse mapping `origin + (abs_coord * span) // 65536` recovers the
    exact physical pixel with zero off-by-one drift across ultra-wide and multi-monitor
    virtual desktops.
    """
    if virtual_bounds.width <= 0 or virtual_bounds.height <= 0:
        raise ValueError("Virtual desktop dimensions must be positive")

    clamped_x = max(virtual_bounds.left, min(virtual_bounds.right - 1, px))
    clamped_y = max(virtual_bounds.top, min(virtual_bounds.bottom - 1, py))

    abs_x = math.floor(((clamped_x - virtual_bounds.left) + 0.5) * 65536.0 / virtual_bounds.width)
    abs_y = math.floor(((clamped_y - virtual_bounds.top) + 0.5) * 65536.0 / virtual_bounds.height)

    return int(max(0, min(65535, abs_x))), int(max(0, min(65535, abs_y)))


def virtual_desk_abs_to_physical_px(
    virtual_bounds: Rect, abs_x: int, abs_y: int
) -> tuple[int, int]:
    """Inverse of SendInput VIRTUALDESK mapping as evaluated by Windows win32k."""
    ax = max(0, min(65535, int(abs_x)))
    ay = max(0, min(65535, int(abs_y)))
    px = virtual_bounds.left + (ax * virtual_bounds.width) // 65536
    py = virtual_bounds.top + (ay * virtual_bounds.height) // 65536
    return int(px), int(py)


def compute_high_res_crop_rect(
    monitor: MonitorInfo,
    center_px: int,
    center_py: int,
    crop_width: int = 640,
    crop_height: int = 640,
) -> Rect:
    """Compute a 1:1 native-pixel crop rectangle strictly clamped inside a monitor."""
    cw = max(32, min(int(crop_width), monitor.bounds.width))
    ch = max(32, min(int(crop_height), monitor.bounds.height))

    left = center_px - cw // 2
    top = center_py - ch // 2

    left = max(monitor.bounds.left, min(monitor.bounds.right - cw, left))
    top = max(monitor.bounds.top, min(monitor.bounds.bottom - ch, top))
    return Rect(left=int(left), top=int(top), width=int(cw), height=int(ch))


def build_topology_from_monitors(monitors: Sequence[MonitorInfo]) -> DesktopTopology:
    """Construct a DesktopTopology from explicit MonitorInfo records (useful for tests)."""
    if not monitors:
        raise ValueError("At least one monitor is required")
    min_x = min(m.bounds.left for m in monitors)
    min_y = min(m.bounds.top for m in monitors)
    max_x = max(m.bounds.right for m in monitors)
    max_y = max(m.bounds.bottom for m in monitors)
    return DesktopTopology(
        virtual_bounds=Rect(min_x, min_y, max_x - min_x, max_y - min_y),
        monitors=tuple(monitors),
    )
