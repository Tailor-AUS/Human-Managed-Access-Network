"""Built-in Iterative Vision-Reason-Act Desktop Agent Loop.

Runs asynchronously inside VisorWorkerService (zero split-brain across processes),
sharing live `armed_mode`, `SafetyPolicyEngine`, `HeldInputLedger`, `PhysicalInputMonitor`,
`ContinuousCaptureService`, `WarmWinRtOcrWorker`, `DesktopOverlayManager`, and SQLite
`TaskContinuityStore`.

Every single OS action flows through `VisorWorkerService.act()` — the agent can NEVER
self-arm, bypass UIPI/Bitdefender/Secure Desktop boundaries, skip focus verification,
or skip confirmation gates.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import sys
import threading
import time
import traceback
from typing import Any

from desktop_hands.actions import ActionKind, DesktopAction, action_summary
from desktop_hands.backends import (
    AgentProposal,
    AgentStepPlan,
    VisionActionBackendClient,
    _is_recently_warm_local,
    check_backend_readiness,
    compose_svg_drawing_local,
    is_ollama_model_loaded,
    resolve_ollama_base_url,
)
from desktop_hands.config import BackendProvider
from desktop_hands.continuity import TaskStatus
from desktop_hands.coordinates import MonitorInfo, Rect, monitor_px_to_normalized, normalized_to_monitor_px
from desktop_hands.executor import (
    _resolve_monitor_safe,
    list_safe_installed_app_names,
    resolve_safe_app_spec,
)
from desktop_hands.observation import (
    encode_frame_cv2,
    encode_high_res_crop,
    inspect_foreground_window,
    list_visible_windows,
)


def _crop_norm_to_monitor_norm(
    mon: MonitorInfo, crop_bounds: Rect, cx_norm: int, cy_norm: int
) -> tuple[int, int]:
    """Map crop-image normalized (0..999) coordinates back to full-monitor normalized (0..999)."""
    cw = max(1, crop_bounds.width - 1)
    ch = max(1, crop_bounds.height - 1)
    px = crop_bounds.left + round((max(0, min(999, int(cx_norm))) / 999.0) * cw)
    py = crop_bounds.top + round((max(0, min(999, int(cy_norm))) / 999.0) * ch)
    return monitor_px_to_normalized(mon, px, py)


def _remap_proposal_from_crop(
    proposal: AgentProposal, mon: MonitorInfo, crop_bounds: Rect
) -> AgentProposal:
    """Remap coordinates returned while viewing a 1:1 crop into full-monitor 0..999 space."""
    if proposal.control == "crop" and proposal.crop_x_norm is not None and proposal.crop_y_norm is not None:
        mx, my = _crop_norm_to_monitor_norm(mon, crop_bounds, proposal.crop_x_norm, proposal.crop_y_norm)
        return AgentProposal(
            control="crop",
            message=proposal.message,
            monitor_id=mon.monitor_id,
            crop_x_norm=mx,
            crop_y_norm=my,
            crop_width_px=proposal.crop_width_px,
            crop_height_px=proposal.crop_height_px,
            call_id=proposal.call_id,
            call_name=proposal.call_name,
        )
    if proposal.control == "annotate":
        new_box = None
        if proposal.annotation_box_norm is not None:
            x1, y1 = _crop_norm_to_monitor_norm(mon, crop_bounds, proposal.annotation_box_norm[0], proposal.annotation_box_norm[1])
            x2, y2 = _crop_norm_to_monitor_norm(mon, crop_bounds, proposal.annotation_box_norm[2], proposal.annotation_box_norm[3])
            new_box = (x1, y1, x2, y2)
        new_pt = None
        if proposal.annotation_point_norm is not None:
            new_pt = _crop_norm_to_monitor_norm(mon, crop_bounds, proposal.annotation_point_norm[0], proposal.annotation_point_norm[1])
        return AgentProposal(
            control="annotate",
            message=proposal.message,
            monitor_id=mon.monitor_id,
            annotation_label=proposal.annotation_label,
            annotation_box_norm=new_box,
            annotation_point_norm=new_pt,
            call_id=proposal.call_id,
            call_name=proposal.call_name,
        )
    if proposal.control == "action" and proposal.action is not None:
        updates: dict[str, Any] = {}
        act = proposal.action
        if act.x_norm is not None and act.y_norm is not None:
            mx, my = _crop_norm_to_monitor_norm(mon, crop_bounds, act.x_norm, act.y_norm)
            updates["x_norm"] = mx
            updates["y_norm"] = my
            updates["monitor_id"] = mon.monitor_id
        if act.end_x_norm is not None and act.end_y_norm is not None and not act.end_monitor_id:
            ex, ey = _crop_norm_to_monitor_norm(mon, crop_bounds, act.end_x_norm, act.end_y_norm)
            updates["end_x_norm"] = ex
            updates["end_y_norm"] = ey
        if updates:
            return AgentProposal(
                control="action",
                action=act.model_copy(update=updates),
                message=proposal.message,
                monitor_id=mon.monitor_id,
                call_id=proposal.call_id,
                call_name=proposal.call_name,
            )
    return proposal


def _is_highlight_only_goal(goal: str) -> bool:
    """Detect explicit non-clicking visual-callout goals so small models can never click instead."""
    g = (goal or "").lower()
    if any(
        phrase in g
        for phrase in (
            "without clicking",
            "do not click",
            "don't click",
            "dont click",
            "no click",
            "just highlight",
            "only highlight",
            "just point",
            "only point",
            "just show",
        )
    ):
        return True
    return any(g.startswith(p) for p in ("highlight ", "point to ", "point out ", "show me where "))


def _is_app_launch_goal(goal: str) -> bool:
    """Detect simple app-launch goals ('open chrome', 'Open, edge, open edge.') where stray typing must open Start first."""
    import re

    g = re.sub(r"[.,!?;:]+", " ", (goal or "").lower())
    g = " ".join(g.split())
    if not any(g.startswith(p) for p in ("open ", "launch ", "start ")):
        return False
    if any(
        tok in g
        for tok in ("type ", "write ", "search ", "http", ".com", ".au", ".org", "url", "tab", "link", "file", "folder")
    ):
        return False
    return len(g.split()) <= 6


def _needs_installed_apps_context(goal: str, fg_proc_low: str, visible_windows: list[dict[str, Any]]) -> bool:
    """Include INSTALLED APPS only when opening/switching/drawing in an app that may need launching."""
    g = (goal or "").lower()
    if fg_proc_low in ("searchhost.exe", "startmenuexperiencehost.exe", "searchapp.exe"):
        return True
    if any(kw in g for kw in ("open", "launch", "start", "switch", "focus", "run", "paint", "draw", "chrome", "edge", "bambu", "blender", "outlook", "notepad", "excel", "word", "teams", "code")):
        return True
    return len(visible_windows) == 0


def _needs_local_ocr(goal: str, fg_proc_low: str) -> bool:
    """Skip slow full-screen WinRT OCR on app-launch, highlight-taskbar, and canvas-drawing steps."""
    if _is_app_launch_goal(goal):
        return False
    g = (goal or "").lower()
    if "taskbar" in g and _is_highlight_only_goal(goal):
        return False
    is_draw_goal = any(
        kw in g for kw in ("draw ", "sketch ", "smiley", "happy face", "sad face", "draw a ")
    ) and not any(kw in g for kw in ("click", "brush", "color", "colour", "file", "save", "menu", "tool", "select"))
    if is_draw_goal:
        return False
    if fg_proc_low in ("mspaint.exe", "blender.exe") and any(
        kw in g for kw in ("draw", "sketch", "paint", "face", "circle", "house", "sun", "star", "square")
    ) and not any(kw in g for kw in ("click", "brush", "color", "colour", "file", "save", "menu", "tool", "select")):
        return False
    return True


def _estimate_paint_canvas_box(
    frame: Any,
    mon: MonitorInfo,
    window_box: list[int],
    fg_monitor_id: str,
) -> list[int]:
    """Compute a tight safe canvas_box inside Paint below its top ribbon (~0.3 ms)."""
    x1, y1, x2, y2 = (int(window_box[0]), int(window_box[1]), int(window_box[2]), int(window_box[3]))
    bw = max(20, x2 - x1)
    bh = max(20, y2 - y1)
    # Default safe inset inside Windows 11 Paint (below titlebar + ribbon ~26% height)
    fallback = [
        min(998, x1 + max(8, round(bw * 0.06))),
        min(998, y1 + max(20, round(bh * 0.27))),
        max(1, x2 - max(8, round(bw * 0.06))),
        max(1, y2 - max(10, round(bh * 0.08))),
    ]
    if fallback[2] <= fallback[0] + 10 or fallback[3] <= fallback[1] + 10:
        return [x1, y1, x2, y2]
    try:
        if getattr(frame, "monitor_id", "") != fg_monitor_id:
            return fallback
        bgra = getattr(frame, "bgra", None)
        if bgra is None:
            return fallback
        fh, fw = bgra.shape[:2]
        # Search inside Paint window below ribbon (y >= y1 + 22% height), 4x decimated for <0.3ms
        sx1 = max(0, min(fw - 1, round((x1 / 999.0) * (fw - 1))))
        sy1 = max(0, min(fh - 1, round(((y1 + bh * 0.22) / 999.0) * (fh - 1))))
        sx2 = max(sx1 + 4, min(fw, round((x2 / 999.0) * (fw - 1))))
        sy2 = max(sy1 + 4, min(fh, round(((y2 - bh * 0.04) / 999.0) * (fh - 1))))
        roi = bgra[sy1:sy2:4, sx1:sx2:4, :3]
        if roi.size == 0:
            return fallback
        white_mask = (roi[:, :, 0] > 238) & (roi[:, :, 1] > 238) & (roi[:, :, 2] > 238)
        if float(white_mask.mean()) < 0.12:
            return fallback
        ys, xs = white_mask.nonzero()
        if len(xs) < 20:
            return fallback
        wx1_px = sx1 + int(xs.min()) * 4
        wx2_px = sx1 + int(xs.max()) * 4
        wy1_px = sy1 + int(ys.min()) * 4
        wy2_px = sy1 + int(ys.max()) * 4
        if (wx2_px - wx1_px) < 80 or (wy2_px - wy1_px) < 80:
            return fallback
        pad_x = max(8, round((wx2_px - wx1_px) * 0.04))
        pad_y = max(8, round((wy2_px - wy1_px) * 0.04))
        cx1, cy1 = monitor_px_to_normalized(mon, mon.bounds.left + wx1_px + pad_x, mon.bounds.top + wy1_px + pad_y)
        cx2, cy2 = monitor_px_to_normalized(mon, mon.bounds.left + wx2_px - pad_x, mon.bounds.top + wy2_px - pad_y)
        if cx2 > cx1 + 20 and cy2 > cy1 + 20:
            return [cx1, cy1, cx2, cy2]
    except Exception:
        pass
    return fallback


def _ocr_words_in_crop_norm(ocr_words: list[dict[str, Any]], crop_bounds: Rect) -> list[dict[str, Any]]:
    """Express OCR words in crop-relative 0..999 coordinates so pixels and OCR share one frame."""
    cw = max(1, crop_bounds.width - 1)
    ch = max(1, crop_bounds.height - 1)
    out: list[dict[str, Any]] = []
    for w in ocr_words:
        cx_px = int(w.get("x", 0)) + max(1, int(w.get("w", 1))) // 2
        cy_px = int(w.get("y", 0)) + max(1, int(w.get("h", 1))) // 2
        cx_n = max(0, min(999, round((cx_px / float(cw)) * 999)))
        cy_n = max(0, min(999, round((cy_px / float(ch)) * 999)))
        out.append({**w, "cx_norm": cx_n, "cy_norm": cy_n})
    return out


class DesktopAgentRunner:
    """Iterative observe -> ground -> reason -> annotate -> policy -> act loop."""

    def __init__(
        self,
        worker: Any,
        backend_client: VisionActionBackendClient | None = None,
    ) -> None:
        self._worker = worker
        self._backend = backend_client or VisionActionBackendClient()
        self._lock = threading.Lock()
        self._abort_event = threading.Event()
        self._run_id: int = 0
        self._thread: threading.Thread | None = None
        self._state: str = "idle"  # idle | running | dry_run_preview | awaiting_confirmation | paused | completed | interrupted | error
        self._task_id: str | None = None
        self._goal: str = ""
        self._monitor_id: str = "DISPLAY1"
        self._step_count: int = 0
        self._max_steps: int = 12
        self._phase: str = "idle"
        self._phase_started_mono: float = time.monotonic()
        self._last_message: str = ""
        self._last_error: str | None = None
        self._last_model: str = ""
        self._last_provider: str = ""
        self._last_raw_model_output: str = ""
        self._last_step_latency: dict[str, Any] = {}
        self._last_planned_action: dict[str, Any] | None = None
        self._last_planned_action_crop_b64: str = ""
        self._debug_trace: list[dict[str, Any]] = []
        self._history_lines: list[str] = []
        self._interaction_id: str | None = None
        self._pending_call_results: list[dict[str, Any]] = []
        self._remaining_turn_calls: list[tuple[str, str]] = []
        self._pending_crop_request: tuple[str, int, int, int, int] | None = None
        self._prep_pool = ThreadPoolExecutor(max_workers=3, thread_name_prefix="visor-prep")

    @property
    def is_running(self) -> bool:
        with self._lock:
            return self._state == "running" and self._thread is not None and self._thread.is_alive()

    @property
    def is_actuating(self) -> bool:
        """True only while the agent is actively injecting OS input (not merely waiting on AI inference)."""
        with self._lock:
            return (
                self._state == "running"
                and self._phase == "acting"
                and self._thread is not None
                and self._thread.is_alive()
            )

    @property
    def abort_event(self) -> threading.Event:
        return self._abort_event

    def _push_trace(self, event_kind: str, **fields: Any) -> None:
        entry: dict[str, Any] = {
            "ts": round(time.time(), 2),
            "clock": time.strftime("%H:%M:%S"),
            "kind": event_kind,
            **fields,
        }
        with self._lock:
            self._debug_trace.append(entry)
            if len(self._debug_trace) > 40:
                self._debug_trace = self._debug_trace[-40:]

    def get_status(self) -> dict[str, Any]:
        with self._lock:
            phase_elapsed_ms = (
                round((time.monotonic() - self._phase_started_mono) * 1000.0, 1)
                if self._state == "running"
                else 0.0
            )
            return {
                "state": self._state,
                "phase": self._phase,
                "phase_elapsed_ms": phase_elapsed_ms,
                "task_id": self._task_id,
                "goal": self._goal,
                "monitor_id": self._monitor_id,
                "step_count": self._step_count,
                "max_steps": self._max_steps,
                "last_message": self._last_message,
                "last_error": self._last_error,
                "model": self._last_model,
                "provider": self._last_provider,
                "last_raw_model_output": self._last_raw_model_output,
                "last_step_latency": dict(self._last_step_latency),
                "last_planned_action": dict(self._last_planned_action) if self._last_planned_action else None,
                "last_planned_action_crop_b64": self._last_planned_action_crop_b64,
            }

    def get_debug_snapshot(self) -> dict[str, Any]:
        """Return live agent thread health, stack top, raw model output, and trace ring."""
        with self._lock:
            t = self._thread
            tid = t.ident if t is not None else None
            alive = bool(t is not None and t.is_alive())
            phase_elapsed_ms = (
                round((time.monotonic() - self._phase_started_mono) * 1000.0, 1)
                if self._state == "running"
                else 0.0
            )
            snap = {
                "state": self._state,
                "phase": self._phase,
                "phase_elapsed_ms": phase_elapsed_ms,
                "thread_alive": alive,
                "thread_id": tid,
                "task_id": self._task_id,
                "goal": self._goal,
                "monitor_id": self._monitor_id,
                "step_count": self._step_count,
                "max_steps": self._max_steps,
                "model": self._last_model,
                "provider": self._last_provider,
                "last_message": self._last_message,
                "last_error": self._last_error,
                "last_raw_model_output": self._last_raw_model_output,
                "last_step_latency": dict(self._last_step_latency),
                "last_planned_action": dict(self._last_planned_action) if self._last_planned_action else None,
                "trace": list(self._debug_trace[-25:]),
            }
        stack_lines: list[str] = []
        if alive and tid is not None:
            try:
                frame = sys._current_frames().get(tid)
                if frame is not None:
                    for fs in traceback.extract_stack(frame)[-6:]:
                        fname = fs.filename.replace("\\", "/").rsplit("/", 1)[-1]
                        stack_lines.append(f"{fname}:{fs.lineno} in {fs.name} -> {(fs.line or '').strip()[:90]}")
            except Exception:
                pass
        snap["agent_stack_top"] = stack_lines
        return snap

    def start_task(
        self,
        goal: str,
        *,
        monitor_id: str | None = None,
        source_modality: str = "typed",
        max_steps: int = 12,
        existing_task_id: str | None = None,
        preserve_interaction: bool = False,
    ) -> dict[str, Any]:
        clean_goal = goal.strip()
        if not clean_goal:
            raise ValueError("Task goal cannot be empty")

        # Permanently abort any prior active run cleanly before launching a new one
        self.stop(reason="Superseded by new task", mark_task_interrupted=False)

        topo = self._worker._refresh_topology()
        mon = _resolve_monitor_safe(topo, monitor_id)
        mon_id = mon.monitor_id

        if existing_task_id:
            rec = self._worker.store.update_status(
                existing_task_id,
                TaskStatus.RUNNING,
                active_monitor=mon_id,
                resume_notes="Resumed built-in Vision Agent loop.",
            )
            steps = self._worker.store.list_steps(existing_task_id, limit=25)
            history = [f"Step {s.step_index}: {s.intent} -> {s.outcome}" for s in steps[-8:]]
            step_offset = len(steps)
        else:
            rec = self._worker.store.create_task(
                clean_goal,
                source_modality=source_modality,
                active_monitor=mon_id,
            )
            history = []
            step_offset = 0

        self._worker.active_task_id = rec.task_id
        # Per-run immutable abort event + run_id guarantees an older thread can NEVER be un-aborted!
        run_abort = threading.Event()

        with self._lock:
            self._run_id += 1
            run_id = self._run_id
            self._abort_event = run_abort
            self._state = "running"
            self._phase = "starting"
            self._task_id = rec.task_id
            self._goal = rec.goal
            self._monitor_id = mon_id
            self._step_count = step_offset
            self._max_steps = max(1, min(30, int(max_steps)))
            self._last_message = f"Starting task on {mon_id}…"
            self._last_error = None
            self._last_planned_action = None
            self._last_planned_action_crop_b64 = ""
            self._history_lines = history
            if not preserve_interaction:
                self._interaction_id = None
                self._pending_call_results = []
                self._remaining_turn_calls = []
            self._pending_crop_request = None

        # Clear any stale target reticle from a previous task before starting a new one
        try:
            self._worker.overlay.clear_annotations(topo)
        except Exception:
            pass

        self._thread = threading.Thread(
            target=self._run_loop,
            args=(run_id, run_abort, rec.task_id, rec.goal, mon_id),
            name=f"visor-agent-{rec.task_id[-6:]}",
            daemon=True,
        )
        self._thread.start()
        return {
            "task_id": rec.task_id,
            "status": "running",
            "goal": rec.goal,
            "monitor_id": mon_id,
            "agent": self.get_status(),
        }

    def resume_task(
        self, task_id: str | None = None, *, preserve_interaction: bool = False
    ) -> dict[str, Any]:
        tid = task_id or self._task_id or self._worker.active_task_id
        if not tid:
            latest = self._worker.store.latest_resumable_task()
            tid = latest.task_id if latest else None
        if not tid:
            return {"ok": False, "error": "No resumable task found."}
        rec = self._worker.store.get_task(tid)
        return self.start_task(
            rec.goal,
            monitor_id=rec.active_monitor or self._monitor_id,
            source_modality=rec.source_modality,
            existing_task_id=rec.task_id,
            preserve_interaction=preserve_interaction,
        )

    def record_confirmed_call_result(
        self,
        *,
        call_id: str | None,
        call_name: str | None,
        status: str,
        detail: str,
        safety_acknowledged: bool = False,
    ) -> list[dict[str, Any]]:
        """Append a confirmed action's function_result while preserving earlier same-turn call_ids."""
        with self._lock:
            merged = [r for r in self._pending_call_results if r.get("call_id") != call_id]
            if call_id:
                merged.append(
                    {
                        "call_id": call_id,
                        "name": call_name or "action",
                        "status": status,
                        "detail": detail,
                        "safety_acknowledged": safety_acknowledged,
                    }
                )
            answered_ids = {r.get("call_id") for r in merged}
            for rem_id, rem_name in self._remaining_turn_calls:
                if rem_id and rem_id not in answered_ids:
                    merged.append(
                        {
                            "call_id": rem_id,
                            "name": rem_name,
                            "status": "skipped",
                            "detail": "Skipped while awaiting confirmation for prior action.",
                            "is_error": True,
                        }
                    )
                    answered_ids.add(rem_id)
            self._pending_call_results = merged
            self._remaining_turn_calls = []
            return list(self._pending_call_results)

    def on_confirmation_resolved(
        self,
        *,
        status: str,
        message: str,
        task_id: str | None,
        from_agent: bool,
        call_id: str | None = None,
        call_name: str | None = None,
        safety_acknowledged: bool = False,
    ) -> None:
        """Synchronize agent state after a user approves a queued confirmation in Visor Deck."""
        if not from_agent:
            return
        if status == "executed":
            merged = self.record_confirmed_call_result(
                call_id=call_id,
                call_name=call_name,
                status="executed",
                detail=message,
                safety_acknowledged=safety_acknowledged,
            )
            if task_id:
                self.resume_task(task_id, preserve_interaction=bool(call_id or merged))
            return

        if status == "dry_run":
            with self._lock:
                self._state = "dry_run_preview"
                self._phase = "dry_run_preview"
                self._last_message = message
                self._interaction_id = None
                self._pending_call_results = []
                self._remaining_turn_calls = []
            if task_id:
                try:
                    self._worker.store.update_status(task_id, TaskStatus.PAUSED, resume_notes=message[:300])
                except Exception:
                    pass
            try:
                self._worker.overlay.set_status_banner(
                    f"VISOR · DRY RUN · {message[:64]}",
                    self._monitor_id,
                    self._worker.topology,
                    color="#22d3ee",
                )
            except Exception:
                pass
            return

        new_agent_state = "interrupted" if status == "interrupted" else "paused"
        new_task_status = (
            TaskStatus.INTERRUPTED_BY_USER if status == "interrupted" else TaskStatus.PAUSED
        )
        with self._lock:
            self._state = new_agent_state
            self._phase = new_agent_state
            self._last_message = message
            self._interaction_id = None
            self._pending_call_results = []
            self._remaining_turn_calls = []
        if task_id:
            try:
                self._worker.store.update_status(task_id, new_task_status, resume_notes=message[:300])
            except Exception:
                pass
        try:
            if new_agent_state == "interrupted":
                self._worker.overlay.set_status_banner("", self._monitor_id, self._worker.topology)
            else:
                self._worker.overlay.set_status_banner(
                    f"VISOR · PAUSED · {message[:64]}",
                    self._monitor_id,
                    self._worker.topology,
                    color="#f59e0b",
                )
        except Exception:
            pass

    def pause(self, reason: str = "Paused by user") -> dict[str, Any]:
        self._abort_event.set()
        t = self._thread
        if t is not None and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=2.0)
        with self._lock:
            tid = self._task_id
            if self._state in ("running", "awaiting_confirmation"):
                if self._state == "awaiting_confirmation":
                    self._interaction_id = None
                    self._pending_call_results = []
                    self._remaining_turn_calls = []
                self._state = "paused"
            self._phase = "paused"
            self._last_message = reason
        if tid:
            try:
                self._worker.store.update_status(tid, TaskStatus.PAUSED, resume_notes=reason)
            except Exception:
                pass
        try:
            self._worker.overlay.set_status_banner(
                f"VISOR · PAUSED · {reason[:64]}",
                self._monitor_id,
                self._worker.topology,
                color="#f59e0b",
            )
        except Exception:
            pass
        return self.get_status()

    def stop(self, reason: str = "Stopped by user", *, mark_task_interrupted: bool = True) -> dict[str, Any]:
        self._abort_event.set()
        t = self._thread
        if t is not None and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=2.0)
        with self._lock:
            tid = self._task_id
            self._state = "interrupted" if mark_task_interrupted else "idle"
            self._phase = "stopped"
            self._last_message = reason
        if mark_task_interrupted and tid:
            try:
                self._worker.store.update_status(tid, TaskStatus.INTERRUPTED_BY_USER, resume_notes=reason)
            except Exception:
                pass
        return self.get_status()

    def close(self) -> None:
        self.stop(reason="Agent closing", mark_task_interrupted=False)
        try:
            self._prep_pool.shutdown(wait=False, cancel_futures=True)
        except Exception:
            pass

    def _set_phase(self, phase: str, message: str) -> None:
        with self._lock:
            if phase != self._phase:
                self._phase_started_mono = time.monotonic()
            self._phase = phase
            self._last_message = message
        try:
            topo = self._worker.topology
            mode_label = self._worker.armed_mode.upper().replace("_", " ")
            self._worker.overlay.set_status_banner(
                f"VISOR · {mode_label} · {message[:68]} · Ctrl+Alt+Pause to STOP",
                self._monitor_id,
                topo,
                color="#f59e0b" if self._worker.armed_mode != "dry_run" else "#22d3ee",
            )
        except Exception:
            pass

    def _sleep_interruptible(self, seconds: float, run_abort: threading.Event) -> bool:
        """Sleep up to `seconds`; returns False immediately if aborted."""
        deadline = time.monotonic() + max(0.0, seconds)
        while time.monotonic() < deadline:
            if run_abort.is_set():
                return False
            time.sleep(min(0.02, max(0.0, deadline - time.monotonic())))
        return not run_abort.is_set()

    def _is_current_run(self, run_id: int, run_abort: threading.Event) -> bool:
        if run_abort.is_set():
            return False
        with self._lock:
            return run_id == self._run_id

    def _run_loop(
        self,
        run_id: int,
        run_abort: threading.Event,
        task_id: str,
        goal: str,
        initial_monitor_id: str,
    ) -> None:
        mon_id = initial_monitor_id
        # Step 1 can reuse a warm ring frame (<130ms old -> 0.2ms capture); post-action steps force fresh.
        force_fresh_capture = False
        reobserve_retries = 0

        try:
            # Verify backend readiness (auto-recovering if local Ollama came online after boot)
            readiness = check_backend_readiness(self._worker.config.models)
            if not readiness.get("ready") and hasattr(self._worker, "_maybe_autorecover_backend"):
                readiness = self._worker._maybe_autorecover_backend(force_refresh=True)
            if not readiness.get("ready"):
                msg = (
                    f"Backend '{readiness.get('provider')}' not ready "
                    f"(missing {readiness.get('credential_env')}). "
                    "Click Start Local Ollama or switch Engine to Antigravity Chat."
                )
                if self._is_current_run(run_id, run_abort):
                    self._finish_state(task_id, "error", TaskStatus.PAUSED, msg, error=msg)
                return

            steps_in_run = 0
            last_action_sig: tuple[Any, ...] | None = None
            repeat_noop_count = 0
            start_search_launches = 0
            while steps_in_run < self._max_steps and self._is_current_run(run_id, run_abort):
                steps_in_run += 1
                step_t0 = time.perf_counter_ns()
                topo = self._worker._refresh_topology()
                mon = _resolve_monitor_safe(topo, mon_id)
                mon_id = mon.monitor_id

                # 1. OBSERVE
                self._set_phase("observing", f"Step {self._step_count + 1}: Observing {mon_id}…")
                sample = self._worker.capture_service.get_or_capture(
                    mon, force_fresh=force_fresh_capture, max_age_ms=140.0
                )
                frame = sample.frame
                cap_ms = 0.2 if sample.from_ring else round(frame.capture_ms, 2)

                # 2. PARALLEL JPEG ENCODE + OPTIONAL WARM WINRT OCR GROUNDING (~20 ms saved per step!)
                crop_bounds: Rect | None = None
                crop_norm_box: tuple[int, int, int, int] | None = None
                ocr_words: list[dict[str, Any]] = []
                ocr_ms = 0.0
                if self._pending_crop_request is not None:
                    c_mon_id, cxn, cyn, cw, ch = self._pending_crop_request
                    self._pending_crop_request = None
                    c_mon = _resolve_monitor_safe(topo, c_mon_id)
                    if c_mon.monitor_id != mon.monitor_id:
                        sample = self._worker.capture_service.get_or_capture(c_mon, force_fresh=True)
                        frame = sample.frame
                        mon = c_mon
                        mon_id = c_mon.monitor_id
                    cpx, cpy = normalized_to_monitor_px(mon, float(cxn), float(cyn))
                    encoded = encode_high_res_crop(
                        frame, mon, cpx, cpy, crop_width=cw, crop_height=ch, quality=85
                    )
                    crop_bounds = encoded.crop_bounds
                    if crop_bounds is not None:
                        x1n, y1n = monitor_px_to_normalized(mon, crop_bounds.left, crop_bounds.top)
                        x2n, y2n = monitor_px_to_normalized(
                            mon, crop_bounds.right - 1, crop_bounds.bottom - 1
                        )
                        crop_norm_box = (x1n, y1n, x2n, y2n)
                        if self._is_current_run(run_id, run_abort):
                            rx = crop_bounds.left - mon.bounds.left
                            ry = crop_bounds.top - mon.bounds.top
                            ocr_bgr = frame.bgra[ry : ry + crop_bounds.height, rx : rx + crop_bounds.width, :3]
                            ocr_res = self._worker.ocr_worker.recognize_image_bgr(
                                ocr_bgr, monitor=mon, crop_bounds=crop_bounds, max_width=1280
                            )
                            if ocr_res.get("ok"):
                                ocr_words = _ocr_words_in_crop_norm(list(ocr_res.get("words") or []), crop_bounds)
                                ocr_ms = float(ocr_res.get("wall_ms") or ocr_res.get("ocr_ms") or 0.0)
                else:
                    is_local_ollama = self._worker.config.models.provider == BackendProvider.LOCAL_OLLAMA
                    # 768px = 16x48 Gemma 4 vision patch-aligned (114 vision tokens, ~10ms encode)
                    target_w = (
                        768
                        if is_local_ollama
                        else self._worker.config.capture.target_width_px
                    )
                    jpeg_q = 72 if is_local_ollama else self._worker.config.capture.jpeg_quality
                    enc_fut = self._prep_pool.submit(
                        encode_frame_cv2,
                        frame,
                        target_width=target_w,
                        fmt="jpeg",
                        quality=jpeg_q,
                    )
                    # Inspect foreground & visible windows in parallel with JPEG encoding!
                    fg_fut = self._prep_pool.submit(self._worker._inspect_foreground_bounded)
                    wins_fut = self._prep_pool.submit(list_visible_windows, topo, 14)

                    fg, fg_ms = fg_fut.result()
                    visible_wins = wins_fut.result()
                    fg_proc_low_pre = (fg.process_name or "").lower()

                    ocr_fut = None
                    if (
                        is_local_ollama
                        and self._is_current_run(run_id, run_abort)
                        and _needs_local_ocr(goal, fg_proc_low_pre)
                    ):
                        # Crop OCR to the active foreground window when it sits on the active monitor
                        # for sharper small-text coords and ~2-3x faster WinRT OCR.
                        ocr_bgr = frame.bgra[:, :, :3]
                        ocr_crop_bounds: Rect | None = None
                        for w_item in visible_wins:
                            if int(w_item.get("hwnd") or 0) == int(fg.hwnd or -1) and w_item.get("monitor_id") == mon.monitor_id:
                                wb = w_item.get("box_norm")
                                if isinstance(wb, list) and len(wb) == 4:
                                    x1p, y1p = normalized_to_monitor_px(mon, wb[0], wb[1])
                                    x2p, y2p = normalized_to_monitor_px(mon, wb[2], wb[3])
                                    rx1 = max(0, x1p - mon.bounds.left)
                                    ry1 = max(0, y1p - mon.bounds.top)
                                    rx2 = min(frame.bgra.shape[1], max(rx1 + 64, x2p - mon.bounds.left))
                                    ry2 = min(frame.bgra.shape[0], max(ry1 + 64, y2p - mon.bounds.top))
                                    if (rx2 - rx1) >= 120 and (ry2 - ry1) >= 80:
                                        ocr_bgr = frame.bgra[ry1:ry2, rx1:rx2, :3]
                                        ocr_crop_bounds = Rect(
                                            left=mon.bounds.left + rx1,
                                            top=mon.bounds.top + ry1,
                                            width=rx2 - rx1,
                                            height=ry2 - ry1,
                                        )
                                break
                        ocr_fut = self._prep_pool.submit(
                            self._worker.ocr_worker.recognize_image_bgr,
                            ocr_bgr,
                            monitor=mon,
                            crop_bounds=ocr_crop_bounds,
                            max_width=768,
                        )
                    encoded = enc_fut.result()
                    if ocr_fut is not None:
                        ocr_res = ocr_fut.result()
                        if ocr_res.get("ok"):
                            ocr_words = list(ocr_res.get("words") or [])
                            ocr_ms = float(ocr_res.get("wall_ms") or ocr_res.get("ocr_ms") or 0.0)

                self._worker.reobserved_since_last_mutation = True
                if crop_bounds is not None:
                    fg, fg_ms = self._worker._inspect_foreground_bounded()
                    visible_wins = list_visible_windows(topo, limit=14)

                if not self._is_current_run(run_id, run_abort):
                    break

                # 3. REASON (Vision -> Next Discrete Action)
                model_label = self._worker.config.models.fast_action_model
                ep_local = resolve_ollama_base_url(self._worker.config.models.custom_base_url)
                if (
                    self._worker.config.models.provider == BackendProvider.LOCAL_OLLAMA
                    and not _is_recently_warm_local(ep_local, model_label)
                    and not is_ollama_model_loaded(ep_local, model_label)
                ):
                    self._set_phase(
                        "reasoning",
                        f"Step {self._step_count + 1}: Warming {model_label} into GPU VRAM (first load)…",
                    )
                else:
                    self._set_phase(
                        "reasoning",
                        f"Step {self._step_count + 1}: Planning via {model_label}…",
                    )
                cursor_norm = monitor_px_to_normalized(mon, frame.cursor_px, frame.cursor_py)
                mons_summary = ", ".join(
                    f"{m.monitor_id}({m.bounds.width}x{m.bounds.height}@{m.bounds.left},{m.bounds.top})"
                    for m in topo.monitors
                )
                fg_proc_low = (fg.process_name or "").lower()
                start_menu_open = fg_proc_low in (
                    "searchhost.exe",
                    "startmenuexperiencehost.exe",
                    "searchapp.exe",
                )
                fg_win_note = ""
                fg_paint_canvas_box: tuple[int, int, int, int] | None = None
                any_paint_win: tuple[str, tuple[int, int, int, int]] | None = None
                for w in visible_wins:
                    wb = w.get("box_norm") or [0, 0, 999, 999]
                    w_mon_id = str(w.get("monitor_id") or mon.monitor_id)
                    w_proc_low = str(w.get("process_name") or "").lower()
                    if w_proc_low == "mspaint.exe":
                        cbox = _estimate_paint_canvas_box(frame, mon, wb, w_mon_id)
                        w["canvas_box"] = cbox
                        cbox_t = (int(cbox[0]), int(cbox[1]), int(cbox[2]), int(cbox[3]))
                        if any_paint_win is None:
                            any_paint_win = (w_mon_id, cbox_t)
                    if int(w.get("hwnd") or 0) == int(fg.hwnd or -1):
                        wcx = (int(wb[0]) + int(wb[2])) // 2
                        wcy = (int(wb[1]) + int(wb[3])) // 2
                        canvas_note = ""
                        if fg_proc_low == "mspaint.exe" and w.get("canvas_box"):
                            cbox = w["canvas_box"]
                            fg_paint_canvas_box = (int(cbox[0]), int(cbox[1]), int(cbox[2]), int(cbox[3]))
                            canvas_note = f" | canvas_box={cbox}"
                        fg_win_note = (
                            f" | fg_monitor={w_mon_id} | window_box={wb} | "
                            f"window_center=({wcx},{wcy}){canvas_note}"
                        )
                fg_desc = (
                    f"{fg.process_name} | \"{fg.window_title[:70]}\"{fg_win_note} | "
                    f"start_menu_open={start_menu_open} | elevated={fg.is_elevated} | "
                    f"focused={fg.focused_control_name or 'unknown'}"
                )
                with self._lock:
                    prev_int_id = self._interaction_id
                    pending_results = list(self._pending_call_results)
                    self._pending_call_results = []

                installed_apps = (
                    list_safe_installed_app_names(limit=45)
                    if _needs_installed_apps_context(goal, fg_proc_low, visible_wins)
                    else []
                )
                self._push_trace(
                    "observe",
                    step=self._step_count + 1,
                    mon=mon.monitor_id,
                    fg=fg.process_name,
                    cap_ms=cap_ms,
                    enc_ms=round(encoded.encode_ms, 1),
                    ocr_ms=round(ocr_ms, 1),
                    ring=sample.from_ring,
                    apps=len(installed_apps),
                )
                plan: AgentStepPlan = self._backend.plan_next_step(
                    routing=self._worker.config.models,
                    goal=goal,
                    monitor_id=mon.monitor_id,
                    monitors_summary=mons_summary,
                    cursor_norm=cursor_norm,
                    foreground_desc=fg_desc,
                    image_bytes=encoded.payload,
                    mime_type=encoded.mime_type,
                    visible_windows=visible_wins,
                    ocr_words=ocr_words,
                    history_lines=list(self._history_lines),
                    installed_apps=installed_apps,
                    previous_interaction_id=prev_int_id,
                    pending_function_results=pending_results,
                    crop_norm_box=crop_norm_box,
                    abort_event=run_abort,
                )

                if not self._is_current_run(run_id, run_abort):
                    break

                with self._lock:
                    self._last_model = plan.model_used
                    self._last_provider = plan.provider_used
                    self._last_raw_model_output = (plan.raw_text or "")[:320]
                    if plan.interaction_id:
                        self._interaction_id = plan.interaction_id

                first_ctl = (
                    plan.proposals[0].action.kind.value
                    if (plan.proposals and plan.proposals[0].action is not None)
                    else (plan.proposals[0].control if plan.proposals else "none")
                )
                self._push_trace(
                    "model",
                    step=self._step_count + 1,
                    model=plan.model_used,
                    infer_ms=plan.infer_ms,
                    action=first_ctl,
                    raw=(plan.raw_text or "")[:220],
                    error=(plan.error or "")[:160] if plan.error else None,
                )

                if plan.error:
                    with self._lock:
                        self._interaction_id = None
                    self._finish_state(
                        task_id,
                        "error",
                        TaskStatus.PAUSED,
                        f"Vision model error: {plan.error}",
                        error=plan.error,
                    )
                    return

                if not plan.proposals:
                    self._finish_state(
                        task_id,
                        "completed",
                        TaskStatus.COMPLETED,
                        plan.thought_summary or "Task completed.",
                    )
                    return

                # Remap crop-space coordinates back to full-monitor 0..999 space if viewing a 1:1 crop
                proposals = [
                    _remap_proposal_from_crop(p, mon, crop_bounds) if crop_bounds is not None else p
                    for p in plan.proposals
                ]
                call_results_this_turn: list[dict[str, Any]] = []
                should_continue_loop = True

                for p_idx, proposal in enumerate(proposals):
                    if not self._is_current_run(run_id, run_abort):
                        return

                    # 4. HANDLE NON-INPUT LOOP CONTROL PROPOSALS
                    if proposal.control == "done":
                        total_ms = round((time.perf_counter_ns() - step_t0) / 1e6, 2)
                        done_lat = {
                            "op": "e2e_done",
                            "capture_ms": cap_ms,
                            "encode_ms": round(encoded.encode_ms, 2),
                            "ocr_ms": round(ocr_ms, 2),
                            "infer_ms": plan.infer_ms,
                            "exec_ms": 0.0,
                            "total_ms": total_ms,
                            "ts": round(time.time(), 2),
                        }
                        self._worker._push_latency(done_lat)
                        with self._lock:
                            self._last_step_latency = done_lat
                        self._record_step_telemetry(
                            task_id,
                            intent=proposal.message or "Task completed",
                            action_json={"kind": "done"},
                            verdict="allow",
                            outcome="completed",
                            latency={
                                "capture_ms": cap_ms,
                                "encode_ms": round(encoded.encode_ms, 2),
                                "ocr_ms": round(ocr_ms, 2),
                                "infer_ms": plan.infer_ms,
                                "exec_ms": 0.0,
                                "total_ms": total_ms,
                            },
                        )
                        self._finish_state(
                            task_id,
                            "completed",
                            TaskStatus.COMPLETED,
                            proposal.message or "Task completed.",
                        )
                        return

                    if proposal.control == "yield":
                        self._finish_state(
                            task_id,
                            "paused",
                            TaskStatus.PAUSED,
                            proposal.message or "Agent yielded control to user.",
                        )
                        return

                    if proposal.control == "switch_monitor" and proposal.monitor_id:
                        target_m = _resolve_monitor_safe(topo, proposal.monitor_id)
                        mon_id = target_m.monitor_id
                        with self._lock:
                            self._monitor_id = mon_id
                        self._history_lines.append(f"Switched monitor to {mon_id}")
                        if proposal.call_id:
                            call_results_this_turn.append(
                                {
                                    "call_id": proposal.call_id,
                                    "name": proposal.call_name or "switch_monitor",
                                    "status": "switched",
                                    "detail": f"Active monitor is now {mon_id}",
                                }
                            )
                        force_fresh_capture = True
                        break

                    if proposal.control == "screenshot":
                        if proposal.call_id:
                            call_results_this_turn.append(
                                {
                                    "call_id": proposal.call_id,
                                    "name": proposal.call_name or "take_screenshot",
                                    "status": "captured",
                                }
                            )
                        force_fresh_capture = True
                        break

                    if proposal.control == "crop":
                        self._pending_crop_request = (
                            proposal.monitor_id or mon_id,
                            proposal.crop_x_norm or 500,
                            proposal.crop_y_norm or 500,
                            proposal.crop_width_px,
                            proposal.crop_height_px,
                        )
                        self._history_lines.append(
                            f"Requested 1:1 high-res crop at ({proposal.crop_x_norm},{proposal.crop_y_norm})"
                        )
                        if proposal.call_id:
                            call_results_this_turn.append(
                                {
                                    "call_id": proposal.call_id,
                                    "name": proposal.call_name or "request_high_res_crop",
                                    "status": "cropped",
                                }
                            )
                        force_fresh_capture = False
                        break

                    # Deterministic safety guard: on simple app-launch goals ('open chrome'), never allow
                    # a small model to blindly type or hit Enter into an unrelated focused app before Start is open.
                    if (
                        proposal.control == "action"
                        and proposal.action is not None
                        and not start_menu_open
                        and _is_app_launch_goal(goal)
                        and (
                            (proposal.action.kind == ActionKind.TYPE_TEXT and proposal.action.x_norm is None)
                            or (
                                proposal.action.kind == ActionKind.KEY_PRESS
                                and (proposal.action.key or "").lower() in ("enter", "return")
                            )
                        )
                    ):
                        if start_search_launches >= 1:
                            self._finish_state(
                                task_id,
                                "paused",
                                TaskStatus.PAUSED,
                                f"Could not find an installed app for '{goal}'.",
                            )
                            return
                        proposal = AgentProposal(
                            control="action",
                            action=DesktopAction(
                                kind=ActionKind.KEY_PRESS,
                                key="win",
                                intent="Open Start menu",
                                monitor_id=mon_id,
                            ),
                            message="Open Start menu",
                            monitor_id=mon_id,
                            call_id=proposal.call_id,
                            call_name=proposal.call_name,
                        )

                    # Prevent infinite Start-Menu search loops when an unknown app isn't installed
                    if (
                        proposal.control == "action"
                        and proposal.action is not None
                        and _is_app_launch_goal(goal)
                        and start_search_launches >= 1
                        and (
                            (proposal.action.kind == ActionKind.KEY_PRESS and (proposal.action.key or "").lower() in ("win", "lwin", "rwin"))
                            or (proposal.action.kind == ActionKind.TYPE_TEXT and start_menu_open)
                        )
                    ):
                        self._finish_state(
                            task_id,
                            "paused",
                            TaskStatus.PAUSED,
                            f"Could not find an installed app for '{goal}'.",
                        )
                        return

                    # Deterministic safety guard: if user explicitly asked to highlight/show WITHOUT clicking,
                    # convert any spatial click proposal into a pure visual annotation (zero OS input!).
                    if (
                        proposal.control == "action"
                        and proposal.action is not None
                        and _is_highlight_only_goal(goal)
                    ):
                        act_p = proposal.action
                        if act_p.x_norm is not None and act_p.y_norm is not None:
                            proposal = AgentProposal(
                                control="annotate",
                                message=act_p.intent or goal,
                                monitor_id=act_p.monitor_id or mon_id,
                                annotation_label=act_p.intent or goal,
                                annotation_point_norm=(act_p.x_norm, act_p.y_norm),
                                call_id=proposal.call_id,
                                call_name=proposal.call_name,
                            )

                    if proposal.control == "annotate":
                        ann_mon = proposal.monitor_id or mon_id
                        self._worker.annotate(
                            {
                                "monitor_id": ann_mon,
                                "label": proposal.annotation_label or proposal.message,
                                "box_norm": list(proposal.annotation_box_norm) if proposal.annotation_box_norm else None,
                                "point_norm": list(proposal.annotation_point_norm) if proposal.annotation_point_norm else None,
                                "color": "#22d3ee",
                                "ttl_seconds": 15.0,
                            }
                        )
                        total_ms = round((time.perf_counter_ns() - step_t0) / 1e6, 2)
                        ann_lat = {
                            "op": "e2e_annotate",
                            "capture_ms": cap_ms,
                            "encode_ms": round(encoded.encode_ms, 2),
                            "ocr_ms": round(ocr_ms, 2),
                            "infer_ms": plan.infer_ms,
                            "exec_ms": 0.0,
                            "total_ms": total_ms,
                            "ts": round(time.time(), 2),
                        }
                        self._worker._push_latency(ann_lat)
                        with self._lock:
                            self._last_step_latency = ann_lat
                            self._last_planned_action = {
                                "kind": "annotate",
                                "monitor_id": ann_mon,
                                "label": proposal.annotation_label or proposal.message,
                                "box_norm": list(proposal.annotation_box_norm) if proposal.annotation_box_norm else None,
                                "point_norm": list(proposal.annotation_point_norm) if proposal.annotation_point_norm else None,
                            }
                        self._record_step_telemetry(
                            task_id,
                            intent=proposal.annotation_label or "Visual highlight",
                            action_json={"kind": "annotate", "label": proposal.annotation_label, "monitor_id": ann_mon},
                            verdict="allow",
                            outcome="annotated",
                            latency={
                                "capture_ms": cap_ms,
                                "encode_ms": round(encoded.encode_ms, 2),
                                "ocr_ms": round(ocr_ms, 2),
                                "infer_ms": plan.infer_ms,
                                "exec_ms": 0.0,
                                "total_ms": total_ms,
                            },
                        )
                        if _is_highlight_only_goal(goal):
                            self._finish_state(
                                task_id,
                                "completed",
                                TaskStatus.COMPLETED,
                                f"Highlighted: {proposal.annotation_label or proposal.message}",
                            )
                            return
                        self._history_lines.append(f"Annotated: {proposal.annotation_label}")
                        if proposal.call_id:
                            call_results_this_turn.append(
                                {
                                    "call_id": proposal.call_id,
                                    "name": proposal.call_name or "annotate_screen",
                                    "status": "annotated",
                                }
                            )
                        continue

                    # 5. EXECUTE DISCRETE ACTION THROUGH DETERMINISTIC SAFETY POLICY
                    action = proposal.action
                    if action is None:
                        self._finish_state(task_id, "paused", TaskStatus.PAUSED, "No executable action proposed.")
                        return

                    # Stage 2: Focused local Gemma 4 SVG Artist for draw_subject (zero model swap!)
                    if (
                        action.kind == ActionKind.DRAW_PATH
                        and action.draw_subject
                        and not action.svg
                        and not action.shapes
                        and not action.strokes
                    ):
                        self._set_phase(
                            "reasoning",
                            f"Step {self._step_count + 1}: Composing SVG '{action.draw_subject[:32]}' via {model_label}…",
                        )
                        svg_text, svg_ms, svg_err = compose_svg_drawing_local(
                            self._worker.config.models,
                            action.draw_subject,
                            abort_event=run_abort,
                        )
                        self._push_trace(
                            "svg",
                            step=self._step_count + 1,
                            subject=action.draw_subject[:60],
                            svg_ms=svg_ms,
                            svg_len=len(svg_text),
                            error=svg_err,
                        )
                        if not self._is_current_run(run_id, run_abort):
                            return
                        if svg_err or not svg_text:
                            self._finish_state(
                                task_id,
                                "error",
                                TaskStatus.PAUSED,
                                f"SVG drawing failed: {svg_err or 'empty SVG'}",
                                error=svg_err or "empty SVG",
                            )
                            return
                        action = action.model_copy(update={"svg": svg_text})
                        with self._lock:
                            self._last_raw_model_output = svg_text[:320]

                    # Keep Paint drawing strictly below the top ribbon and inside the detected white canvas
                    paint_guard_box = fg_paint_canvas_box or (any_paint_win[1] if any_paint_win else None)
                    if action.kind == ActionKind.DRAW_PATH and paint_guard_box is not None:
                        updates_dp: dict[str, Any] = {}
                        if any_paint_win is not None and not fg_paint_canvas_box:
                            # Paint is visible (e.g. on DISPLAY2 while widget had focus on DISPLAY1):
                            # ensure monitor_id matches Paint and bring Paint to front cleanly before stroking.
                            updates_dp["monitor_id"] = any_paint_win[0]
                            if self._worker.armed_mode != "dry_run":
                                try:
                                    from desktop_hands.executor import _focus_existing_app_window

                                    _focus_existing_app_window(("mspaint.exe",))
                                    time.sleep(0.06)
                                except Exception:
                                    pass
                        if action.canvas_box is None:
                            updates_dp["canvas_box"] = paint_guard_box
                        else:
                            bx1, by1, bx2, by2 = action.canvas_box
                            # Reject obviously ungrounded boxes (e.g. [0,0,100,100] outside Paint)
                            outside = bx2 <= paint_guard_box[0] + 20 or bx1 >= paint_guard_box[2] - 20 or by2 <= paint_guard_box[1] + 20
                            if outside:
                                clamped = paint_guard_box
                            else:
                                clamped = (
                                    max(paint_guard_box[0], min(paint_guard_box[2] - 20, bx1)),
                                    max(paint_guard_box[1], min(paint_guard_box[3] - 20, by1)),
                                    min(paint_guard_box[2], max(paint_guard_box[0] + 20, bx2)),
                                    min(paint_guard_box[3], max(paint_guard_box[1] + 20, by2)),
                                )
                            if clamped != action.canvas_box:
                                updates_dp["canvas_box"] = clamped
                        if updates_dp:
                            action = action.model_copy(update=updates_dp)

                    # Enforce focus verification during inference: stamp observed foreground process on untargeted TYPE_TEXT
                    if (
                        action.kind == ActionKind.TYPE_TEXT
                        and action.x_norm is None
                        and not action.expected_process
                        and fg.process_name
                    ):
                        action = action.model_copy(update={"expected_process": fg.process_name})

                    # When typing an app name into the open Windows Start Menu, always commit with Enter
                    if (
                        action.kind == ActionKind.TYPE_TEXT
                        and start_menu_open
                        and _is_app_launch_goal(goal)
                        and not action.press_enter
                    ):
                        action = action.model_copy(update={"press_enter": True})

                    # Stuck-loop guard: detect identical repeated actions with negligible screen change
                    # (or blind identical untargeted type_text repeating 3x despite tiny cursor/ad flicker)
                    act_sig = (
                        action.kind.value,
                        action.monitor_id,
                        (action.x_norm // 10) if action.x_norm is not None else None,
                        (action.y_norm // 10) if action.y_norm is not None else None,
                        (action.end_x_norm // 10) if action.end_x_norm is not None else None,
                        (action.end_y_norm // 10) if action.end_y_norm is not None else None,
                        (action.key or "").lower(),
                        action.text or "",
                    )
                    low_change = sample.change_ratio < 0.0002 or (
                        action.kind == ActionKind.TYPE_TEXT
                        and action.x_norm is None
                        and sample.change_ratio < 0.003
                    )
                    if steps_in_run > 1 and act_sig == last_action_sig and low_change:
                        repeat_noop_count += 1
                        if repeat_noop_count >= 2:
                            self._finish_state(
                                task_id,
                                "paused",
                                TaskStatus.PAUSED,
                                f"Paused: repeated {action.kind.value} produced no visible screen change.",
                            )
                            return
                        if action.kind == ActionKind.TYPE_TEXT and fg_proc_low in ("chrome.exe", "msedge.exe", "firefox.exe"):
                            self._history_lines.append(
                                'WARNING: type_text had no effect because no input was focused! Emit {"action":"hotkey","keys":["ctrl","l"],"intent":"Focus address bar"} FIRST.'
                            )
                        else:
                            self._history_lines.append(
                                "WARNING: Previous action produced no screen change; try a different target, hotkey, or request_high_res_crop."
                            )
                    else:
                        repeat_noop_count = 0
                    last_action_sig = act_sig

                    self._set_phase("acting", f"Step {self._step_count + 1}: {action.intent or action.kind.value}")
                    with self._lock:
                        self._last_planned_action = action_summary(action)

                    act_res = self._worker.act(
                        {"action": action.model_dump()},
                        abort_event=run_abort,
                        record_step_in_store=False,
                        call_id=proposal.call_id,
                        call_name=proposal.call_name or action.kind.value,
                    )
                    with self._lock:
                        self._last_planned_action_crop_b64 = str(act_res.get("target_crop_b64") or "")
                    total_ms = round((time.perf_counter_ns() - step_t0) / 1e6, 2)
                    exec_ms = float((act_res.get("latency_ms") or {}).get("exec_ms", 0.0))
                    step_lat = {
                        "op": f"e2e_{action.kind.value}",
                        "capture_ms": cap_ms,
                        "encode_ms": round(encoded.encode_ms, 2),
                        "ocr_ms": round(ocr_ms, 2),
                        "infer_ms": plan.infer_ms,
                        "foreground_ms": round(fg_ms, 2),
                        "exec_ms": exec_ms,
                        "total_ms": total_ms,
                        "ts": round(time.time(), 2),
                    }
                    self._worker._push_latency(step_lat)

                    status = str(act_res.get("status") or "")
                    self._record_step_telemetry(
                        task_id,
                        intent=action.intent or action.kind.value,
                        action_json=action_summary(action),
                        verdict=str(act_res.get("verdict") or "allow"),
                        outcome=status,
                        latency={
                            "capture_ms": cap_ms,
                            "encode_ms": round(encoded.encode_ms, 2),
                            "ocr_ms": round(ocr_ms, 2),
                            "infer_ms": plan.infer_ms,
                            "exec_ms": exec_ms,
                            "total_ms": total_ms,
                        },
                    )
                    self._push_trace(
                        "act",
                        step=self._step_count,
                        action_kind=action.kind.value,
                        status=status,
                        verdict=str(act_res.get("verdict") or "allow"),
                        exec_ms=round(exec_ms, 1),
                        total_ms=round(total_ms, 1),
                        detail=str(act_res.get("reason") or act_res.get("detail") or "")[:120],
                    )
                    with self._lock:
                        self._last_step_latency = step_lat

                    if status == "dry_run":
                        msg = (
                            f"Dry Run simulated '{action.intent or action.kind.value}' "
                            f"({action.kind.value}) — no OS input injected. Switch to Confirm Each "
                            "or Armed Guarded and click Resume to execute live."
                        )
                        self._finish_state(task_id, "dry_run_preview", TaskStatus.PAUSED, msg)
                        return

                    if status == "awaiting_confirmation":
                        msg = str(act_res.get("reason") or "Waiting for Approve & Execute in Control tab.")
                        with self._lock:
                            self._state = "awaiting_confirmation"
                            self._phase = "awaiting_confirmation"
                            self._last_message = msg
                            self._pending_call_results = list(call_results_this_turn)
                            self._remaining_turn_calls = [
                                (extra.call_id, extra.call_name or "action")
                                for extra in proposals[p_idx + 1 :]
                                if extra.call_id
                            ]
                        self._set_phase("awaiting_confirmation", msg)
                        return

                    if status == "require_reobserve":
                        reobserve_retries += 1
                        force_fresh_capture = True
                        self._history_lines.append(f"Re-observing ({act_res.get('reason', 'focus/submit guard')})")
                        if proposal.call_id:
                            call_results_this_turn.append(
                                {
                                    "call_id": proposal.call_id,
                                    "name": proposal.call_name or action.kind.value,
                                    "status": "require_reobserve",
                                    "detail": str(act_res.get("reason") or ""),
                                    "is_error": True,
                                }
                            )
                        if reobserve_retries > 2:
                            self._finish_state(
                                task_id,
                                "paused",
                                TaskStatus.PAUSED,
                                str(act_res.get("reason") or "Repeated re-observe required; yielding to user."),
                            )
                            return
                        break

                    if status == "block_and_yield":
                        msg = str(act_res.get("reason") or "Blocked by Windows security/UIPI boundary; yielding to user.")
                        self._finish_state(task_id, "paused", TaskStatus.PAUSED, msg)
                        return

                    if status == "interrupted":
                        msg = str(act_res.get("detail") or "Interrupted by user; all holds released.")
                        self._finish_state(task_id, "interrupted", TaskStatus.INTERRUPTED_BY_USER, msg)
                        return

                    if status != "executed":
                        msg = str(act_res.get("detail") or f"Action did not execute ({status}).")
                        self._finish_state(task_id, "paused", TaskStatus.PAUSED, msg)
                        return

                    # Executed cleanly! Follow cross-monitor actions automatically so next observation
                    # captures the monitor where the action actually landed (e.g. DISPLAY1 -> DISPLAY2).
                    reobserve_retries = 0
                    force_fresh_capture = True
                    if action.monitor_id and action.monitor_id != mon_id:
                        target_m = _resolve_monitor_safe(topo, action.monitor_id)
                        if target_m.monitor_id != mon_id:
                            mon_id = target_m.monitor_id
                            with self._lock:
                                self._monitor_id = mon_id
                            self._history_lines.append(f"Switched active observation to {mon_id}")
                    if action.kind == ActionKind.DRAW_PATH:
                        self._history_lines.append(
                            f"Step {self._step_count}: draw_path ({action.intent or 'Drew shapes in Paint'}) -> executed (drawing complete; emit done unless more edits were requested)"
                        )
                    elif action.kind == ActionKind.HOTKEY and action.keys:
                        combo = "+".join(k.lower() for k in action.keys)
                        self._history_lines.append(
                            f"Step {self._step_count}: hotkey {combo} ({action.intent or 'ok'}) -> executed"
                        )
                    elif action.kind == ActionKind.TYPE_TEXT and action.press_enter:
                        self._history_lines.append(
                            f"Step {self._step_count}: type_text '{(action.text or '')[:40]}' + Enter -> executed"
                        )
                    else:
                        self._history_lines.append(
                            f"Step {self._step_count}: {action.kind.value} ({action.intent or 'ok'}) -> executed"
                        )
                    if proposal.call_id:
                        call_results_this_turn.append(
                            {
                                "call_id": proposal.call_id,
                                "name": proposal.call_name or action.kind.value,
                                "status": "executed",
                                "detail": str(act_res.get("detail") or "ok"),
                            }
                        )
                    if p_idx < len(proposals) - 1:
                        if not self._sleep_interruptible(0.08, run_abort):
                            return

                if call_results_this_turn:
                    # If any remaining function_calls in the same turn were skipped (e.g. reobserve), answer them too
                    answered_ids = {r["call_id"] for r in call_results_this_turn}
                    for extra in proposals:
                        if extra.call_id and extra.call_id not in answered_ids:
                            call_results_this_turn.append(
                                {
                                    "call_id": extra.call_id,
                                    "name": extra.call_name or "action",
                                    "status": "skipped",
                                    "detail": "Skipped after prior step triggered re-observation.",
                                    "is_error": True,
                                }
                            )
                    with self._lock:
                        self._pending_call_results = call_results_this_turn

                settle_s = 0.06
                launched_app_action = next(
                    (p.action for p in proposals if p.action is not None and p.action.kind == ActionKind.LAUNCH_APP),
                    None,
                )
                launched_from_start = any(
                    p.action is not None
                    and p.action.kind == ActionKind.TYPE_TEXT
                    and start_menu_open
                    and (p.action.press_enter or _is_app_launch_goal(goal))
                    for p in proposals
                )
                if launched_app_action is not None:
                    spec = resolve_safe_app_spec(launched_app_action.app_name or "")
                    disp = str(spec["display"]) if spec else (launched_app_action.app_name or "app")
                    proc_names = {p.lower() for p in spec.get("process_names", ())} if spec else set()
                    deadline = time.monotonic() + 2.4
                    while time.monotonic() < deadline and self._is_current_run(run_id, run_abort):
                        fg_post, _ = inspect_foreground_window()
                        if proc_names and (fg_post.process_name or "").lower() in proc_names:
                            break
                        if not self._sleep_interruptible(0.1, run_abort):
                            return
                    # Follow the launched app onto whichever monitor its window actually appeared on
                    if proc_names:
                        vis_post = list_visible_windows(topo, limit=18)
                        for w in vis_post:
                            if (w.get("process_name") or "").lower() in proc_names and w.get("monitor_id"):
                                target_m = _resolve_monitor_safe(topo, str(w["monitor_id"]))
                                if target_m.monitor_id != mon_id:
                                    mon_id = target_m.monitor_id
                                    with self._lock:
                                        self._monitor_id = mon_id
                                    self._history_lines.append(f"Followed {disp} onto {mon_id}")
                                break
                    # If the user's goal was purely opening/switching to that app, finish cleanly now!
                    if _is_app_launch_goal(goal):
                        self._finish_state(
                            task_id,
                            "completed",
                            TaskStatus.COMPLETED,
                            f"Opened {disp} ({plan.model_used}, {plan.infer_ms:.0f} ms).",
                        )
                        return
                elif launched_from_start:
                    start_search_launches += 1
                    # Wait interruptibly for the launched app window to replace SearchHost.exe
                    deadline = time.monotonic() + 1.4
                    while time.monotonic() < deadline and self._is_current_run(run_id, run_abort):
                        fg_post, _ = inspect_foreground_window()
                        if (fg_post.process_name or "").lower() not in (
                            "searchhost.exe",
                            "startmenuexperiencehost.exe",
                            "searchapp.exe",
                        ):
                            self._sleep_interruptible(0.25, run_abort)
                            break
                        if not self._sleep_interruptible(0.08, run_abort):
                            break
                else:
                    if any(
                        p.action is not None
                        and p.action.kind == ActionKind.KEY_PRESS
                        and (p.action.key or "").lower() in ("win", "lwin", "rwin")
                        for p in proposals
                    ):
                        settle_s = 0.45
                    elif any(
                        p.action is not None
                        and p.action.kind == ActionKind.TYPE_TEXT
                        and p.action.press_enter
                        and fg_proc_low in ("chrome.exe", "msedge.exe", "firefox.exe")
                        for p in proposals
                    ):
                        settle_s = 0.85
                    if should_continue_loop and not self._sleep_interruptible(settle_s, run_abort):
                        break

            if not self._is_current_run(run_id, run_abort):
                return

            self._finish_state(
                task_id,
                "paused",
                TaskStatus.PAUSED,
                f"Reached step limit ({self._max_steps} steps); click Resume to continue.",
            )
        except Exception as exc:
            if self._is_current_run(run_id, run_abort):
                self._finish_state(
                    task_id,
                    "error",
                    TaskStatus.PAUSED,
                    f"Agent loop error: {exc}",
                    error=str(exc),
                )

    def _record_step_telemetry(
        self,
        task_id: str,
        *,
        intent: str,
        action_json: dict[str, Any],
        verdict: str,
        outcome: str,
        latency: dict[str, float],
    ) -> None:
        with self._lock:
            self._step_count += 1
        try:
            self._worker.store.record_step(
                task_id,
                intent=intent,
                action_json=action_json,
                policy_verdict=verdict,
                outcome=outcome,
                latency_ms=latency,
            )
        except Exception:
            pass

    def _finish_state(
        self,
        task_id: str,
        agent_state: str,
        task_status: TaskStatus,
        message: str,
        *,
        error: str | None = None,
    ) -> None:
        with self._lock:
            self._state = agent_state
            self._phase = agent_state
            self._phase_started_mono = time.monotonic()
            self._last_message = message
            self._last_error = error
        self._push_trace("finish", state=agent_state, message=message[:140], error=(error or "")[:140] if error else None)
        try:
            self._worker.store.update_status(
                task_id,
                task_status,
                active_monitor=self._monitor_id,
                resume_notes=message[:300],
            )
        except Exception:
            pass
        try:
            if agent_state in ("completed", "interrupted", "idle"):
                self._worker.overlay.set_status_banner("", self._monitor_id, self._worker.topology)
            else:
                self._worker.overlay.set_status_banner(
                    f"VISOR · {agent_state.upper()} · {message[:64]}",
                    self._monitor_id,
                    self._worker.topology,
                    color="#f59e0b",
                )
        except Exception:
            pass
