"""Click-through transparent Windows visual annotation overlay (zero compiled .exe).

Uses standard Python tkinter + Win32 ctypes (`WS_EX_LAYERED | WS_EX_TRANSPARENT |
WS_EX_TOPMOST | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW` + `SetWindowDisplayAffinity`
`WDA_EXCLUDEFROMCAPTURE`) so on-screen bounding boxes, target reticles, and labels
never steal focus, never intercept clicks, and stay invisible to screen captures.

Disabled by default until explicitly enabled by Knox in the Visor Desktop UI.
"""

from __future__ import annotations

import ctypes
from dataclasses import dataclass
import queue
import threading
import time
from typing import Any

from desktop_hands.coordinates import DesktopTopology, enable_per_monitor_dpi_v2, normalized_to_monitor_px


GWL_EXSTYLE = -20
WS_EX_LAYERED = 0x00080000
WS_EX_TRANSPARENT = 0x00000020
WS_EX_TOPMOST = 0x00000008
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_NOACTIVATE = 0x08000000
WDA_EXCLUDEFROMCAPTURE = 0x00000011
HWND_TOPMOST = -1
SW_HIDE = 0
SW_SHOWNOACTIVATE = 4
SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOACTIVATE = 0x0010
SWP_SHOWWINDOW = 0x0040
CHROMA_KEY = "#010203"


def format_tk_geometry(width: int, height: int, left: int, top: int) -> str:
    """Format Tk geometry safely for negative-X / negative-Y multi-monitor origins."""
    return f"{int(width)}x{int(height)}{int(left):+d}{int(top):+d}"


def clamp_overlay_pill_x(
    desired_x: int, pill_width: int, monitor_width: int, margin: int = 4
) -> int:
    """Clamp an annotation tag pill's left X inside [margin, monitor_width - pill_width - margin]."""
    m = max(0, int(margin))
    max_x = max(m, int(monitor_width) - int(pill_width) - m)
    return max(m, min(int(desired_x), max_x))


def clamp_overlay_pill_y(
    desired_y: int, pill_height: int, monitor_height: int, margin: int = 4
) -> int:
    """Clamp an annotation tag pill's top Y inside [margin, monitor_height - pill_height - margin]."""
    m = max(0, int(margin))
    max_y = max(m, int(monitor_height) - int(pill_height) - m)
    return max(m, min(int(desired_y), max_y))


def fit_overlay_pill_label(label: str, monitor_width: int, *, max_chars: int = 38) -> tuple[str, int]:
    """Truncate overly long labels so rendered text never overflows the clamped pill width."""
    clean = " ".join(str(label or "").split())
    if len(clean) > max_chars:
        clean = clean[: max(1, max_chars - 1)].rstrip() + "…"
    max_w = max(48, min(360, int(monitor_width) - 8))
    pill_w = min(max_w, len(clean) * 9 + 18)
    return clean, pill_w


@dataclass(frozen=True)
class AnnotationItem:
    annotation_id: str
    monitor_id: str
    label: str
    box_norm: tuple[int, int, int, int] | None  # (x1, y1, x2, y2) in 0..999
    point_norm: tuple[int, int] | None  # (x, y) in 0..999
    arrow_from_norm: tuple[int, int] | None = None  # optional origin for pointer arrow
    color: str = "#22d3ee"
    created_at: float = 0.0
    ttl_seconds: float = 12.0


class DesktopOverlayManager:
    """Thread-safe optional click-through desktop annotation overlay per monitor."""

    def __init__(self) -> None:
        self._enabled = False
        self._lock = threading.Lock()
        self._annotations: list[AnnotationItem] = []
        self._status_banner: str = ""
        self._status_banner_monitor: str = ""
        self._status_banner_color: str = "#22d3ee"
        self._cmd_queue: queue.Queue[tuple[str, Any]] = queue.Queue()
        self._thread: threading.Thread | None = None
        self._last_error: str | None = None

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def last_error(self) -> str | None:
        return self._last_error

    def list_annotations(self) -> list[dict[str, Any]]:
        now = time.time()
        with self._lock:
            self._annotations = [
                a for a in self._annotations if (now - a.created_at) < a.ttl_seconds
            ]
            return [
                {
                    "id": a.annotation_id,
                    "monitor_id": a.monitor_id,
                    "label": a.label,
                    "box_norm": list(a.box_norm) if a.box_norm else None,
                    "point_norm": list(a.point_norm) if a.point_norm else None,
                    "arrow_from_norm": list(a.arrow_from_norm) if a.arrow_from_norm else None,
                    "color": a.color,
                    "ttl_remaining_s": round(max(0.0, a.ttl_seconds - (now - a.created_at)), 1),
                }
                for a in self._annotations
            ]

    def set_enabled(self, enabled: bool, topology: DesktopTopology) -> dict[str, Any]:
        self._enabled = bool(enabled)
        if self._enabled:
            self._ensure_thread(topology)
            self._cmd_queue.put(("redraw", topology))
        else:
            self._cmd_queue.put(("hide", None))
        return {"enabled": self._enabled, "error": self._last_error}

    def add_annotation(
        self,
        item: AnnotationItem,
        topology: DesktopTopology,
    ) -> list[dict[str, Any]]:
        with self._lock:
            self._annotations = [a for a in self._annotations if a.annotation_id != item.annotation_id]
            self._annotations.append(item)
        if self._enabled:
            self._ensure_thread(topology)
            self._cmd_queue.put(("redraw", topology))
        return self.list_annotations()

    def clear_annotations(self, topology: DesktopTopology | None = None) -> None:
        with self._lock:
            self._annotations.clear()
            self._status_banner = ""
            self._status_banner_monitor = ""
        if self._enabled:
            self._cmd_queue.put(("redraw", topology))

    def set_status_banner(
        self,
        text: str,
        monitor_id: str,
        topology: DesktopTopology,
        *,
        color: str = "#22d3ee",
    ) -> None:
        """Display a non-intrusive click-through HUD pill on the active monitor."""
        with self._lock:
            self._status_banner = text.strip()[:140]
            self._status_banner_monitor = monitor_id
            self._status_banner_color = color
        if self._enabled:
            self._ensure_thread(topology)
            self._cmd_queue.put(("redraw", topology))

    def shutdown(self) -> None:
        self._enabled = False
        self._cmd_queue.put(("quit", None))

    def _ensure_thread(self, topology: DesktopTopology) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._thread = threading.Thread(
            target=self._tk_loop, args=(topology,), name="visor-overlay", daemon=True
        )
        self._thread.start()

    def _tk_loop(self, initial_topology: DesktopTopology) -> None:
        enable_per_monitor_dpi_v2()
        try:
            import tkinter as tk
        except Exception as exc:
            self._last_error = f"tkinter unavailable: {exc}"
            self._enabled = False
            return

        root = tk.Tk()
        root.withdraw()
        windows: dict[str, tuple[Any, Any, int, tuple[int, int, int, int]]] = {}
        visible_state: dict[str, bool] = {}
        last_render_sig: dict[str, Any] = {}
        current_topo = initial_topology

        def _apply_win32_style(win: Any, mon: Any) -> int:
            win.update_idletasks()
            hwnd = int(win.winfo_id())
            parent = int(ctypes.windll.user32.GetParent(hwnd) or hwnd)
            ex = ctypes.windll.user32.GetWindowLongW(parent, GWL_EXSTYLE)
            new_ex = ex | WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_TOPMOST | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE
            ctypes.windll.user32.SetWindowLongW(parent, GWL_EXSTYLE, new_ex)
            ctypes.windll.user32.SetWindowDisplayAffinity(parent, WDA_EXCLUDEFROMCAPTURE)
            ctypes.windll.user32.SetWindowPos(
                parent,
                HWND_TOPMOST,
                int(mon.bounds.left),
                int(mon.bounds.top),
                int(mon.bounds.width),
                int(mon.bounds.height),
                SWP_NOACTIVATE,
            )
            ctypes.windll.user32.ShowWindow(parent, SW_HIDE)
            return parent

        def _ensure_windows(topo: DesktopTopology) -> None:
            for mon in topo.monitors:
                bounds_key = (mon.bounds.left, mon.bounds.top, mon.bounds.width, mon.bounds.height)
                existing = windows.get(mon.monitor_id)
                if existing is not None:
                    top, canvas, parent_hwnd, old_bounds = existing
                    if old_bounds != bounds_key:
                        top.geometry(format_tk_geometry(mon.bounds.width, mon.bounds.height, mon.bounds.left, mon.bounds.top))
                        canvas.configure(width=mon.bounds.width, height=mon.bounds.height)
                        ctypes.windll.user32.SetWindowPos(
                            parent_hwnd,
                            HWND_TOPMOST,
                            int(mon.bounds.left),
                            int(mon.bounds.top),
                            int(mon.bounds.width),
                            int(mon.bounds.height),
                            SWP_NOACTIVATE,
                        )
                        windows[mon.monitor_id] = (top, canvas, parent_hwnd, bounds_key)
                        last_render_sig.pop(mon.monitor_id, None)
                    continue
                top = tk.Toplevel(root)
                top.overrideredirect(True)
                top.attributes("-topmost", True)
                top.attributes("-transparentcolor", CHROMA_KEY)
                top.configure(bg=CHROMA_KEY)
                top.geometry(
                    format_tk_geometry(mon.bounds.width, mon.bounds.height, mon.bounds.left, mon.bounds.top)
                )
                canvas = tk.Canvas(
                    top,
                    width=mon.bounds.width,
                    height=mon.bounds.height,
                    bg=CHROMA_KEY,
                    highlightthickness=0,
                    bd=0,
                )
                canvas.pack(fill="both", expand=True)
                parent_hwnd = _apply_win32_style(top, mon)
                windows[mon.monitor_id] = (top, canvas, parent_hwnd, bounds_key)
                visible_state[mon.monitor_id] = False

        def _show_noactivate(parent_hwnd: int, mon_id: str) -> None:
            if not visible_state.get(mon_id, False):
                ctypes.windll.user32.ShowWindow(parent_hwnd, SW_SHOWNOACTIVATE)
                ctypes.windll.user32.SetWindowPos(
                    parent_hwnd,
                    HWND_TOPMOST,
                    0,
                    0,
                    0,
                    0,
                    SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_SHOWWINDOW,
                )
                visible_state[mon_id] = True

        def _hide_window(parent_hwnd: int, mon_id: str) -> None:
            if visible_state.get(mon_id, False):
                ctypes.windll.user32.ShowWindow(parent_hwnd, SW_HIDE)
                visible_state[mon_id] = False

        def _redraw(topo: DesktopTopology, *, force: bool = False) -> None:
            _ensure_windows(topo)
            active = self.list_annotations()
            with self._lock:
                banner_text = self._status_banner
                banner_mon = self._status_banner_monitor
                banner_color = self._status_banner_color
            for mon in topo.monitors:
                _top, canvas, parent_hwnd, bounds_key = windows[mon.monitor_id]
                mon_items = [a for a in active if a["monitor_id"] == mon.monitor_id]
                show_banner = bool(banner_text and (not banner_mon or banner_mon == mon.monitor_id))
                sig = (
                    bounds_key,
                    banner_text if show_banner else "",
                    banner_color if show_banner else "",
                    tuple(
                        (
                            a["id"],
                            a["label"],
                            tuple(a["box_norm"]) if a["box_norm"] else None,
                            tuple(a["point_norm"]) if a["point_norm"] else None,
                            tuple(a["arrow_from_norm"]) if a.get("arrow_from_norm") else None,
                            a["color"],
                        )
                        for a in mon_items
                    ),
                )
                if not force and last_render_sig.get(mon.monitor_id) == sig:
                    continue
                last_render_sig[mon.monitor_id] = sig
                canvas.delete("all")
                if not mon_items and not show_banner:
                    _hide_window(parent_hwnd, mon.monitor_id)
                    continue
                if show_banner:
                    pill_w = min(mon.bounds.width - 80, max(280, len(banner_text) * 8 + 36))
                    px1 = (mon.bounds.width - pill_w) // 2
                    canvas.create_rectangle(
                        px1, 14, px1 + pill_w, 44, fill="#0b1220", outline=banner_color, width=2
                    )
                    canvas.create_text(
                        mon.bounds.width // 2,
                        29,
                        text=banner_text,
                        fill=banner_color,
                        font=("Segoe UI", 10, "bold"),
                    )
                for item in mon_items:
                    color = item["color"]
                    label = item["label"]
                    if item["box_norm"]:
                        x1n, y1n, x2n, y2n = item["box_norm"]
                        x1, y1 = normalized_to_monitor_px(mon, x1n, y1n)
                        x2, y2 = normalized_to_monitor_px(mon, x2n, y2n)
                        rx1, ry1 = x1 - mon.bounds.left, y1 - mon.bounds.top
                        rx2, ry2 = x2 - mon.bounds.left, y2 - mon.bounds.top
                        canvas.create_rectangle(rx1, ry1, rx2, ry2, outline=color, width=3)
                        if label:
                            disp_label, pill_w = fit_overlay_pill_label(label, mon.bounds.width)
                            lx = clamp_overlay_pill_x(rx1, pill_w, mon.bounds.width)
                            ly1 = clamp_overlay_pill_y(ry1 - 24, 24, mon.bounds.height)
                            ly2 = ly1 + 24
                            canvas.create_rectangle(
                                lx, ly1, lx + pill_w, ly2,
                                fill="#0f172a", outline=color, width=1,
                            )
                            canvas.create_text(
                                lx + 8, ly1 + 12, text=disp_label, fill=color,
                                anchor="w", font=("Segoe UI", 10, "bold"),
                            )
                    if item["point_norm"]:
                        px, py = normalized_to_monitor_px(mon, item["point_norm"][0], item["point_norm"][1])
                        rx, ry = px - mon.bounds.left, py - mon.bounds.top
                        if item.get("arrow_from_norm"):
                            ax, ay = normalized_to_monitor_px(
                                mon, item["arrow_from_norm"][0], item["arrow_from_norm"][1]
                            )
                            canvas.create_line(
                                ax - mon.bounds.left,
                                ay - mon.bounds.top,
                                rx,
                                ry,
                                fill=color,
                                width=3,
                                arrow=tk.LAST,
                                arrowshape=(14, 16, 6),
                            )
                        r = 14
                        canvas.create_oval(rx - r - 5, ry - r - 5, rx + r + 5, ry + r + 5, outline=color, width=1)
                        canvas.create_oval(rx - r, ry - r, rx + r, ry + r, outline=color, width=3)
                        canvas.create_line(rx - r - 6, ry, rx + r + 6, ry, fill=color, width=2)
                        canvas.create_line(rx, ry - r - 6, rx, ry + r + 6, fill=color, width=2)
                        if label and not item["box_norm"]:
                            disp_label, pill_w = fit_overlay_pill_label(label, mon.bounds.width)
                            lx = clamp_overlay_pill_x(rx + 16, pill_w, mon.bounds.width)
                            ly1 = clamp_overlay_pill_y(ry - 26, 24, mon.bounds.height)
                            ly2 = ly1 + 24
                            canvas.create_rectangle(
                                lx,
                                ly1,
                                lx + pill_w,
                                ly2,
                                fill="#0f172a",
                                outline=color,
                                width=1,
                            )
                            canvas.create_text(
                                lx + 8, ly1 + 12, text=disp_label, fill=color,
                                anchor="w", font=("Segoe UI", 10, "bold"),
                            )
                _show_noactivate(parent_hwnd, mon.monitor_id)

        def _poll() -> None:
            nonlocal current_topo
            needs_redraw = False
            while True:
                try:
                    cmd, payload = self._cmd_queue.get_nowait()
                except queue.Empty:
                    break
                if cmd == "quit":
                    root.destroy()
                    return
                if cmd == "hide":
                    for mon_id, (_top, canvas, parent_hwnd, _bounds) in windows.items():
                        canvas.delete("all")
                        _hide_window(parent_hwnd, mon_id)
                        last_render_sig.pop(mon_id, None)
                elif cmd == "redraw":
                    if payload is not None:
                        current_topo = payload
                    needs_redraw = True
            if self._enabled and (needs_redraw or any(visible_state.values())):
                _redraw(current_topo, force=needs_redraw)
            root.after(160, _poll)

        root.after(50, _poll)
        try:
            root.mainloop()
        except Exception as exc:
            self._last_error = str(exc)
            self._enabled = False
