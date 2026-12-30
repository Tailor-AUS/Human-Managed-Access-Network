"""Sovereign .HMAN Desktop Hands Service — Five-Gate Windows observation & actuation.

Invariants enforced at runtime:
- Gate 1 (Light Bulb Moment): always boots in `dry_run`; only explicit member tasks act;
  pings `.HMAN` Gate 1 callback on every deliberate command.
- Gate 2 (Member Control): defaults to 100% local loopback (`local_ollama` + local GPU/CPU
  `faster-whisper` + WinRT OCR, RAM-only frames/audio, state & hash-chained audit inside
  `<HMAN_DATA_DIR>/`); cloud escalation is OFF by default and requires explicit opt-in.
- Gate 3 (Extension of Thinking): terse first-person operator status & prompt register.
- Gate 4 (Reactive & Non-Invasive): never initiates uninvited; instant non-exclusive
  `PhysicalInputMonitor` + `Ctrl+Alt+Pause` stop/release; respects `.HMAN` receptivity hook.
- Gate 5 (Voice-Bound): spoken commands verify enrolled member speaker before transcription;
  rejected utterances drop silently in RAM with zero transcript stored.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass
import os
from pathlib import Path
import re
import threading
import time
from typing import Any, Callable, Literal
import uuid

import numpy as np

from desktop_hands.actions import ActionKind, DesktopAction, HeldInputLedger, action_summary
from desktop_hands.agent import DesktopAgentRunner
from desktop_hands.audit import DesktopHandsAuditLog
from desktop_hands.backends import (
    GEMINI_MODEL_CATALOG,
    check_backend_readiness,
    detect_ollama_vision_models,
    estimate_step_cost_usd,
    find_ollama_executable,
    prewarm_ollama_model_async,
    resolve_ollama_base_url,
    start_local_ollama_service,
)
from desktop_hands.config import BackendProvider, VisorConfig, load_visor_dotenv, resolve_hman_data_dir
from desktop_hands.continuity import TaskContinuityStore, TaskStatus
from desktop_hands.coordinates import (
    DesktopTopology,
    monitor_px_to_normalized,
    normalized_to_monitor_px,
    query_cursor_physical_pos,
    query_live_topology,
)
from desktop_hands.executor import (
    Win32InputExecutor,
    _resolve_monitor_safe,
    prewarm_start_menu_apps_async,
)
from desktop_hands.interrupt import PhysicalInputMonitor
from desktop_hands.live_voice import GeminiLiveVoiceSession
from desktop_hands.observation import (
    BoundedUiaInspector,
    ContinuousCaptureService,
    FrameRingBuffer,
    WarmWinRtOcrWorker,
    compute_high_res_crop_rect,
    encode_crop_thumbnail_b64,
    encode_frame_cv2,
    encode_high_res_crop,
    inspect_foreground_window,
    list_visible_windows,
)
from desktop_hands.overlay import AnnotationItem, DesktopOverlayManager
from desktop_hands.policy import ForegroundContext, PolicyVerdict, SafetyPolicyEngine
from desktop_hands.voice import VoiceCaptureEngine, normalize_pcm16_audio, should_review_voice_transcript


ArmedMode = Literal["dry_run", "confirm_each", "armed_guarded"]


@dataclass
class PendingConfirmation:
    confirmation_id: str
    task_id: str | None
    action: DesktopAction
    reason: str
    rule_id: str
    target_process: str
    target_title: str
    created_at: float
    target_hwnd: int = 0
    target_crop_b64: str = ""
    from_agent: bool = False
    call_id: str | None = None
    call_name: str | None = None


class DesktopHandsService:
    """In-process sovereign Windows Desktop Hands runtime for .HMAN python-bridge."""

    def __init__(
        self,
        data_root: Path | None = None,
        *,
        enable_input_monitor: bool = False,
        auto_select_local_ollama: bool = True,
        prewarm_ocr: bool = False,
        on_gate1_ping: Callable[[str], None] | None = None,
        get_gate5_status: Callable[[], dict[str, Any]] | None = None,
        get_receptivity_status: Callable[[], dict[str, Any]] | None = None,
    ) -> None:
        hman_root = data_root or resolve_hman_data_dir()
        hands_root = hman_root / "desktop_hands"
        hands_root.mkdir(parents=True, exist_ok=True)
        load_visor_dotenv(hands_root, include_host_fallback=(data_root is None))

        self.config = VisorConfig(
            workspace_root=hands_root,
            state_db_path=hands_root / "tasks.db",
        )
        self.audit = DesktopHandsAuditLog(hman_root / "logs" / "desktop_hands_events.jsonl")
        self._on_gate1_ping = on_gate1_ping
        self._get_gate5_status = get_gate5_status
        self._get_receptivity_status = get_receptivity_status

        self.topology: DesktopTopology = query_live_topology()
        self.ring = FrameRingBuffer(max_frames_per_monitor=self.config.capture.ring_buffer_size)
        self.capture_service = ContinuousCaptureService(
            self.ring, sample_interval_ms=120.0, idle_timeout_s=15.0
        )
        self.uia_inspector = BoundedUiaInspector(timeout_ms=self.config.capture.uia_focus_timeout_ms)
        self.ocr_worker = WarmWinRtOcrWorker()
        self.policy = SafetyPolicyEngine(self.config.safety)
        self.ledger = HeldInputLedger()
        self.executor = Win32InputExecutor(
            self.ledger,
            physical_takeover_px=self.config.safety.physical_mouse_takeover_px,
        )
        self.store = TaskContinuityStore(self.config.state_db_path)
        self.store.recover_orphaned_running_tasks()
        self.overlay = DesktopOverlayManager()

        # Gate 1 & Gate 2 safe defaults: NEVER self-arm, NEVER escalate to cloud without opt-in
        self.armed_mode: ArmedMode = "dry_run"
        self.active_task_id: str | None = None
        self.reobserved_since_last_mutation: bool = True
        self.pending_confirmations: dict[str, PendingConfirmation] = {}
        self.recent_latencies: list[dict[str, Any]] = []
        self.last_stop_event: dict[str, Any] | None = None
        self._state_lock = threading.RLock()

        self.agent = DesktopAgentRunner(self)
        self.voice = VoiceCaptureEngine(
            get_routing=lambda: self.config.models,
            on_transcript=None,  # Gate 5 enforced explicitly on /api/desktop/voice/command
        )
        self.live_voice = GeminiLiveVoiceSession(self)
        self.input_monitor = PhysicalInputMonitor(
            on_interrupt=self._handle_physical_interrupt,
            is_automation_active=self._is_automation_active,
            get_synthetic_cursor=self.executor.get_synthetic_cursor_state,
            physical_takeover_px=self.config.safety.physical_mouse_takeover_px,
            planning_takeover_px=110,
        )
        if enable_input_monitor:
            self.input_monitor.start()

        if auto_select_local_ollama:
            self._detect_local_ollama_only()

        if prewarm_ocr:
            self.ocr_worker.prewarm_async()
            self.voice.prewarm_async()
            prewarm_start_menu_apps_async()

    def _detect_local_ollama_only(self, *, force_refresh: bool = False) -> bool:
        """Gate 2 local-only discovery: loopback Ollama vision models only."""
        ollama_url = resolve_ollama_base_url(self.config.models.custom_base_url)
        ollama_models = detect_ollama_vision_models(ollama_url, timeout_s=0.5, force_refresh=force_refresh)
        if ollama_models:
            self.config.models.provider = BackendProvider.LOCAL_OLLAMA
            self.config.models.custom_base_url = ollama_url
            self.config.models.fast_action_model = ollama_models[0]
            prewarm_ollama_model_async(ollama_url, ollama_models[0])
            return True
        return False

    def _maybe_autorecover_backend(self, *, force_refresh: bool = False) -> dict[str, Any]:
        readiness = check_backend_readiness(self.config.models, force_refresh=force_refresh)
        if (
            not readiness.get("ready")
            and self.config.models.provider == BackendProvider.LOCAL_OLLAMA
            and self._detect_local_ollama_only(force_refresh=force_refresh)
        ):
            readiness = check_backend_readiness(self.config.models, force_refresh=False)
        return readiness

    def _is_automation_active(self) -> bool:
        if self.ledger.has_holds() or self.agent.is_actuating:
            return True
        if self.agent.is_running:
            # Also treat multi-step driving right after our own synthetic pointer input as active
            last_pos, last_ts_ns = self.executor.get_synthetic_cursor_state()
            if last_pos is not None and (time.perf_counter_ns() - last_ts_ns) <= 1_800_000_000:
                return True
        return False

    def _handle_physical_interrupt(self, reason: str, _source: str) -> None:
        self.stop_and_release(reason=reason)

    def _ping_gate1(self, method: str) -> None:
        if self._on_gate1_ping is not None:
            try:
                self._on_gate1_ping(method)
            except Exception:
                pass

    @staticmethod
    def _normalize_command(text: str) -> str:
        cleaned = re.sub(r"[.!?,;:]+", " ", (text or "").lower())
        return " ".join(cleaned.split())

    def shutdown(self) -> None:
        self.agent.close()
        self.live_voice.stop()
        self.input_monitor.stop()
        self.executor.release_all_holds(dry_run=(self.armed_mode == "dry_run"))
        self.voice.close()
        self.ocr_worker.close()
        self.uia_inspector.close()
        self.overlay.shutdown()
        self.capture_service.close()

    def _refresh_topology(self) -> DesktopTopology:
        self.topology = query_live_topology()
        return self.topology

    def _inspect_foreground_bounded(self, *, include_uia: bool = False) -> tuple[ForegroundContext, float]:
        fg, fg_ms = inspect_foreground_window()
        if include_uia:
            uia_name, uia_type, _, _ = self.uia_inspector.query()
            fg = ForegroundContext(
                hwnd=fg.hwnd,
                pid=fg.pid,
                process_name=fg.process_name,
                window_title=fg.window_title,
                is_elevated=fg.is_elevated,
                focused_control_name=uia_name,
                focused_control_type=uia_type,
                on_secure_desktop=fg.on_secure_desktop,
            )
        return fg, fg_ms

    def _push_latency(self, record: dict[str, Any]) -> None:
        with self._state_lock:
            self.recent_latencies.append(record)
            if len(self.recent_latencies) > 30:
                self.recent_latencies = self.recent_latencies[-30:]

    def _five_gates_snapshot(self) -> dict[str, Any]:
        g5 = self._get_gate5_status() if self._get_gate5_status else {"enrolled": False, "armed": False}
        rec = self._get_receptivity_status() if self._get_receptivity_status else {}
        local_only = not self.config.models.allow_cloud_escalation
        return {
            "gate1_deliberate": True,
            "gate2_local_only": local_only,
            "gate3_inner_voice": True,
            "gate4_non_invasive": True,
            "gate4_receptivity": rec,
            "gate5_enrolled": bool(g5.get("enrolled", False)),
            "gate5_armed": bool(g5.get("armed", False)),
        }

    def get_state(self) -> dict[str, Any]:
        topo = self._refresh_topology()
        cx, cy = query_cursor_physical_pos()
        cursor_mon = topo.monitor_at(cx, cy) or topo.primary_monitor()
        cursor_norm = monitor_px_to_normalized(cursor_mon, cx, cy)
        fg, fg_ms = inspect_foreground_window()

        resumable = self.store.latest_resumable_task()
        recent_recs = self.store.list_recent_tasks(limit=10)
        active_task = None
        steps: list[dict[str, Any]] = []
        tid = self.active_task_id or (
            resumable.task_id if resumable else (recent_recs[0].task_id if recent_recs else None)
        )
        if tid:
            try:
                t = self.store.get_task(tid)
                active_task = {
                    "task_id": t.task_id,
                    "goal": t.goal,
                    "status": t.status.value,
                    "source_modality": t.source_modality,
                    "active_monitor": t.active_monitor,
                    "last_window_context": t.last_window_context,
                    "resume_notes": t.resume_notes,
                    "updated_at": t.updated_at,
                }
                steps = [
                    {
                        "step_index": s.step_index,
                        "timestamp": s.timestamp,
                        "intent": s.intent,
                        "action": s.action_json,
                        "policy_verdict": s.policy_verdict,
                        "outcome": s.outcome,
                        "latency_ms": s.latency_ms,
                    }
                    for s in self.store.list_steps(tid, limit=25)
                ]
            except KeyError:
                self.active_task_id = None

        readiness = self._maybe_autorecover_backend(force_refresh=False)
        ollama_url = resolve_ollama_base_url(self.config.models.custom_base_url)
        ollama_models = detect_ollama_vision_models(ollama_url, timeout_s=0.35, force_refresh=False)

        with self._state_lock:
            recent_lat = list(self.recent_latencies[-15:])
            pending_snapshot = list(self.pending_confirmations.values())
            last_stop = dict(self.last_stop_event) if self.last_stop_event else None

        return {
            "armed_mode": self.armed_mode,
            "allow_cloud_escalation": self.config.models.allow_cloud_escalation,
            "overlay_enabled": self.overlay.enabled,
            "overlay_error": self.overlay.last_error,
            "input_monitor_active": self.input_monitor.running,
            "stop_hotkey": self.config.safety.stop_hotkey,
            "reobserved_since_last_mutation": self.reobserved_since_last_mutation,
            "five_gates": self._five_gates_snapshot(),
            "topology": {
                "fingerprint": topo.fingerprint(),
                "virtual_bounds": {
                    "left": topo.virtual_bounds.left,
                    "top": topo.virtual_bounds.top,
                    "width": topo.virtual_bounds.width,
                    "height": topo.virtual_bounds.height,
                },
                "monitors": [
                    {
                        "monitor_id": m.monitor_id,
                        "device_name": m.device_name,
                        "is_primary": m.is_primary,
                        "bounds": {
                            "left": m.bounds.left,
                            "top": m.bounds.top,
                            "width": m.bounds.width,
                            "height": m.bounds.height,
                        },
                        "dpi": f"{m.dpi_x}x{m.dpi_y}",
                        "scale": round(m.scale_x, 2),
                    }
                    for m in topo.monitors
                ],
            },
            "cursor": {
                "monitor_id": cursor_mon.monitor_id,
                "px": cx,
                "py": cy,
                "x_norm": cursor_norm[0],
                "y_norm": cursor_norm[1],
            },
            "foreground": {
                "hwnd": fg.hwnd,
                "pid": fg.pid,
                "process_name": fg.process_name,
                "window_title": fg.window_title,
                "is_elevated": fg.is_elevated,
                "on_secure_desktop": fg.on_secure_desktop,
                "inspect_ms": round(fg_ms, 3),
            },
            "held_inputs": [f"{k}:{t}" for k, t in self.ledger.active_holds],
            "annotations": self.overlay.list_annotations(),
            "pending_confirmations": [
                {
                    "confirmation_id": p.confirmation_id,
                    "task_id": p.task_id,
                    "action": action_summary(p.action),
                    "reason": p.reason,
                    "rule_id": p.rule_id,
                    "target_process": p.target_process,
                    "target_title": p.target_title,
                    "age_s": round(time.time() - p.created_at, 1),
                    "target_crop_b64": p.target_crop_b64,
                }
                for p in pending_snapshot
            ],
            "active_task": active_task,
            "recent_tasks": [
                {
                    "task_id": r.task_id,
                    "goal": r.goal,
                    "status": r.status.value,
                    "source_modality": r.source_modality,
                    "active_monitor": r.active_monitor,
                    "resume_notes": r.resume_notes,
                    "updated_at": r.updated_at,
                }
                for r in recent_recs
            ],
            "recent_steps": steps[-15:],
            "recent_latencies": recent_lat,
            "last_stop_event": last_stop,
            "agent": self.agent.get_status(),
            "voice": self.voice.get_status(),
            "live_voice": self.live_voice.get_status(),
            "audit_tail": self.audit.read_recent(limit=12),
            "backend": {
                "provider": self.config.models.provider.value,
                "allow_cloud_escalation": self.config.models.allow_cloud_escalation,
                "priority_tier": self.config.models.priority_tier,
                "voice_live_model": self.config.models.voice_live_model,
                "fast_action_model": self.config.models.fast_action_model,
                "precision_action_model": self.config.models.precision_action_model,
                "vertex_location": self.config.models.vertex_location,
                "custom_base_url": self.config.models.custom_base_url or "",
                "default_media_resolution": self.config.models.default_media_resolution,
                "readiness": readiness,
                "ollama_models": ollama_models,
                "ollama_installed": bool(find_ollama_executable()),
                "catalog": [
                    {
                        "model_id": spec.model_id,
                        "api_surface": spec.api_surface,
                        "computer_use": spec.supports_computer_use,
                        "live_audio": spec.supports_live_audio,
                        "input_usd_1m": spec.input_usd_per_1m,
                        "output_usd_1m": spec.output_usd_per_1m,
                        "est_100_steps_usd": round(
                            estimate_step_cost_usd(spec.model_id, frame_resolution="medium") * 100, 4
                        ),
                        "notes": spec.notes,
                    }
                    for spec in GEMINI_MODEL_CATALOG.values()
                ],
            },
        }

    def observe(self, params: dict[str, Any]) -> dict[str, Any]:
        t_start = time.perf_counter_ns()
        topo = self._refresh_topology()
        mon_id = params.get("monitor_id")
        if mon_id:
            mon = _resolve_monitor_safe(topo, str(mon_id))
        else:
            cx, cy = query_cursor_physical_pos()
            mon = topo.monitor_at(cx, cy) or topo.primary_monitor()

        force_fresh = bool(params.get("force_fresh", not self.reobserved_since_last_mutation))
        sample = self.capture_service.get_or_capture(
            mon, force_fresh=force_fresh, max_age_ms=float(params.get("max_frame_age_ms", 140.0))
        )
        frame = sample.frame

        crop_x_norm = params.get("crop_x_norm")
        crop_y_norm = params.get("crop_y_norm")
        if crop_x_norm is not None and crop_y_norm is not None:
            cpx, cpy = normalized_to_monitor_px(mon, float(crop_x_norm), float(crop_y_norm))
            encoded = encode_high_res_crop(
                frame,
                mon,
                cpx,
                cpy,
                crop_width=int(params.get("crop_width_px", 640)),
                crop_height=int(params.get("crop_height_px", 640)),
                quality=int(params.get("quality", 85)),
            )
        else:
            encoded = encode_frame_cv2(
                frame,
                target_width=int(params.get("target_width", self.config.capture.target_width_px)),
                fmt="jpeg",
                quality=int(params.get("quality", self.config.capture.jpeg_quality)),
            )

        fg, fg_ms = inspect_foreground_window()
        uia_name, uia_type, uia_ms, uia_timed_out = "", "", 0.0, False
        if bool(params.get("include_uia_focus", False)):
            uia_name, uia_type, uia_ms, uia_timed_out = self.uia_inspector.query()

        ocr_payload: dict[str, Any] | None = None
        ocr_ms = 0.0
        if bool(params.get("include_ocr", False)):
            if encoded.is_crop and encoded.crop_bounds:
                rx = encoded.crop_bounds.left - mon.bounds.left
                ry = encoded.crop_bounds.top - mon.bounds.top
                ocr_bgr = frame.bgra[
                    ry : ry + encoded.crop_bounds.height, rx : rx + encoded.crop_bounds.width, :3
                ]
                ocr_payload = self.ocr_worker.recognize_image_bgr(
                    ocr_bgr, monitor=mon, crop_bounds=encoded.crop_bounds
                )
            else:
                ocr_payload = self.ocr_worker.recognize_image_bgr(frame.bgra[:, :, :3], monitor=mon)
            ocr_ms = float(ocr_payload.get("wall_ms") or ocr_payload.get("ocr_ms") or 0.0)

        cursor_norm = monitor_px_to_normalized(mon, frame.cursor_px, frame.cursor_py)
        total_ms = round((time.perf_counter_ns() - t_start) / 1_000_000.0, 3)
        self.reobserved_since_last_mutation = True

        lat = {
            "op": "observe_crop" if encoded.is_crop else "observe",
            "monitor_id": mon.monitor_id,
            "capture_ms": 0.2 if sample.from_ring else round(frame.capture_ms, 3),
            "encode_ms": round(encoded.encode_ms, 3),
            "foreground_ms": round(fg_ms, 3),
            "uia_ms": round(uia_ms, 3),
            "uia_timed_out": uia_timed_out,
            "ocr_ms": round(ocr_ms, 3),
            "total_ms": total_ms,
            "size_kb": round(encoded.size_kb, 1),
            "ts": round(time.time(), 2),
        }
        self._push_latency(lat)

        result: dict[str, Any] = {
            "monitor_id": mon.monitor_id,
            "topology_fingerprint": topo.fingerprint(),
            "frame_seq": sample.frame_seq,
            "frame_age_ms": sample.age_ms,
            "change_ratio": sample.change_ratio,
            "is_crop": encoded.is_crop,
            "crop_bounds": (
                {
                    "left": encoded.crop_bounds.left,
                    "top": encoded.crop_bounds.top,
                    "width": encoded.crop_bounds.width,
                    "height": encoded.crop_bounds.height,
                }
                if encoded.crop_bounds
                else None
            ),
            "width": encoded.width,
            "height": encoded.height,
            "mime_type": encoded.mime_type,
            "size_kb": round(encoded.size_kb, 1),
            "image_base64": base64.b64encode(encoded.payload).decode("ascii"),
            "cursor": {
                "px": frame.cursor_px,
                "py": frame.cursor_py,
                "x_norm": cursor_norm[0],
                "y_norm": cursor_norm[1],
            },
            "foreground": {
                "hwnd": fg.hwnd,
                "pid": fg.pid,
                "process_name": fg.process_name,
                "window_title": fg.window_title,
                "is_elevated": fg.is_elevated,
                "on_secure_desktop": fg.on_secure_desktop,
                "focused_control_name": uia_name,
                "focused_control_type": uia_type,
            },
            "visible_windows": list_visible_windows(topo, limit=12) if bool(params.get("include_windows", False)) else [],
            "latency_ms": lat,
        }
        if ocr_payload is not None:
            result["ocr"] = ocr_payload
        return result

    def ocr(self, params: dict[str, Any]) -> dict[str, Any]:
        topo = self._refresh_topology()
        mon_id = params.get("monitor_id")
        if mon_id:
            mon = _resolve_monitor_safe(topo, str(mon_id))
        else:
            cx, cy = query_cursor_physical_pos()
            mon = topo.monitor_at(cx, cy) or topo.primary_monitor()

        sample = self.capture_service.get_or_capture(mon, force_fresh=False, max_age_ms=200.0)
        frame = sample.frame
        crop_x = params.get("crop_x_norm")
        crop_y = params.get("crop_y_norm")
        if crop_x is not None and crop_y is not None:
            cpx, cpy = normalized_to_monitor_px(mon, float(crop_x), float(crop_y))
            crop_rect = compute_high_res_crop_rect(
                mon,
                cpx,
                cpy,
                int(params.get("crop_width_px", 640)),
                int(params.get("crop_height_px", 640)),
            )
            rx = crop_rect.left - mon.bounds.left
            ry = crop_rect.top - mon.bounds.top
            bgr = frame.bgra[ry : ry + crop_rect.height, rx : rx + crop_rect.width, :3]
            res = self.ocr_worker.recognize_image_bgr(bgr, monitor=mon, crop_bounds=crop_rect)
            res["is_crop"] = True
        else:
            res = self.ocr_worker.recognize_image_bgr(frame.bgra[:, :, :3], monitor=mon)
            res["is_crop"] = False
        res["monitor_id"] = mon.monitor_id
        self._push_latency(
            {
                "op": "winrt_ocr",
                "monitor_id": mon.monitor_id,
                "ocr_ms": res.get("ocr_ms", 0.0),
                "total_ms": res.get("wall_ms", 0.0),
                "ts": round(time.time(), 2),
            }
        )
        return res

    def annotate(self, params: dict[str, Any]) -> dict[str, Any]:
        topo = self._refresh_topology()
        if bool(params.get("clear", False)):
            self.overlay.clear_annotations(topo)
            return {"cleared": True, "annotations": [], "overlay_enabled": self.overlay.enabled}

        mon = _resolve_monitor_safe(topo, str(params.get("monitor_id") or ""))
        box = params.get("box_norm")
        pt = params.get("point_norm")
        arrow_from = params.get("arrow_from_norm")
        item = AnnotationItem(
            annotation_id=str(params.get("annotation_id") or f"ann_{uuid.uuid4().hex[:8]}"),
            monitor_id=mon.monitor_id,
            label=str(params.get("label") or ""),
            box_norm=tuple(int(v) for v in box) if box and len(box) == 4 else None,
            point_norm=(int(pt[0]), int(pt[1])) if pt and len(pt) == 2 else None,
            arrow_from_norm=(
                (int(arrow_from[0]), int(arrow_from[1]))
                if arrow_from and len(arrow_from) == 2
                else None
            ),
            color=str(params.get("color") or "#22d3ee"),
            created_at=time.time(),
            ttl_seconds=float(params.get("ttl_seconds", 12.0)),
        )
        anns = self.overlay.add_annotation(item, topo)
        return {"cleared": False, "annotations": anns, "overlay_enabled": self.overlay.enabled}

    def act(
        self,
        params: dict[str, Any],
        *,
        from_user_confirmation: bool = False,
        abort_event: threading.Event | None = None,
        record_step_in_store: bool = True,
        call_id: str | None = None,
        call_name: str | None = None,
    ) -> dict[str, Any]:
        t0 = time.perf_counter_ns()
        topo = self._refresh_topology()
        action = DesktopAction(**params["action"])
        include_uia = action.kind in (ActionKind.CLICK, ActionKind.TYPE_TEXT, ActionKind.HOTKEY)
        fg, fg_ms = self._inspect_foreground_bounded(include_uia=include_uia)

        decision = self.policy.evaluate(
            action,
            fg,
            reobserved_since_last_mutation=self.reobserved_since_last_mutation,
            user_confirmed=from_user_confirmation,
        )

        if (
            self.armed_mode == "confirm_each"
            and decision.verdict == PolicyVerdict.ALLOW
            and not from_user_confirmation
            and action.kind
            not in (
                ActionKind.ANNOTATE,
                ActionKind.REQUEST_HIGH_RES_CROP,
                ActionKind.WAIT,
                ActionKind.YIELD_TO_USER,
            )
        ):
            decision = type(decision)(
                verdict=PolicyVerdict.REQUIRE_CONFIRMATION,
                reason="Confirm-each mode: waiting for member approval.",
                rule_id="confirm_each_mode",
                requires_release_holds=False,
            )

        if decision.requires_release_holds:
            self.executor.release_all_holds(dry_run=(self.armed_mode == "dry_run"))

        if decision.verdict == PolicyVerdict.REQUIRE_CONFIRMATION:
            conf_id = f"conf_{uuid.uuid4().hex[:8]}"
            crop_b64 = ""
            if action.x_norm is not None and action.y_norm is not None:
                try:
                    mon = _resolve_monitor_safe(topo, action.monitor_id)
                    sample = self.capture_service.get_or_capture(mon, force_fresh=False, max_age_ms=350.0)
                    crop_b64 = encode_crop_thumbnail_b64(sample.frame, mon, action.x_norm, action.y_norm)
                except Exception:
                    crop_b64 = ""
            with self._state_lock:
                self.pending_confirmations[conf_id] = PendingConfirmation(
                    confirmation_id=conf_id,
                    task_id=self.active_task_id,
                    action=action,
                    reason=decision.reason,
                    rule_id=decision.rule_id,
                    target_process=fg.process_name,
                    target_title=fg.window_title,
                    created_at=time.time(),
                    target_hwnd=fg.hwnd,
                    target_crop_b64=crop_b64,
                    from_agent=(abort_event is not None),
                    call_id=call_id,
                    call_name=call_name,
                )
            if self.active_task_id:
                self.store.update_status(
                    self.active_task_id,
                    TaskStatus.AWAITING_CONFIRMATION,
                    last_window_context=f"{fg.process_name} | {fg.window_title[:60]}",
                    resume_notes=decision.reason,
                )
            self.audit.append(
                "confirmation_queued",
                gate=2,
                details={
                    "confirmation_id": conf_id,
                    "rule_id": decision.rule_id,
                    "action_kind": action.kind.value,
                    "target_process": fg.process_name,
                },
            )
            return {
                "status": "awaiting_confirmation",
                "confirmation_id": conf_id,
                "verdict": decision.verdict.value,
                "rule_id": decision.rule_id,
                "reason": decision.reason,
                "armed_mode": self.armed_mode,
            }

        if decision.verdict in (PolicyVerdict.BLOCK_AND_YIELD, PolicyVerdict.REQUIRE_REOBSERVE):
            self.audit.append(
                f"policy_{decision.verdict.value}",
                gate=2,
                details={"rule_id": decision.rule_id, "target_process": fg.process_name},
            )
            return {
                "status": decision.verdict.value,
                "verdict": decision.verdict.value,
                "rule_id": decision.rule_id,
                "reason": decision.reason,
                "armed_mode": self.armed_mode,
            }

        if action.x_norm is not None and action.y_norm is not None:
            mon_id = _resolve_monitor_safe(topo, action.monitor_id).monitor_id
            self.overlay.add_annotation(
                AnnotationItem(
                    annotation_id="active_target",
                    monitor_id=mon_id,
                    label=action.intent or action.kind.value,
                    box_norm=None,
                    point_norm=(action.x_norm, action.y_norm),
                    arrow_from_norm=action.arrow_from_norm,
                    color="#f59e0b" if self.armed_mode != "dry_run" else "#22d3ee",
                    created_at=time.time(),
                    ttl_seconds=5.0,
                ),
                topo,
            )

        dry_run = self.armed_mode == "dry_run"
        dry_run_crop_b64 = ""
        if dry_run and action.x_norm is not None and action.y_norm is not None:
            try:
                mon = _resolve_monitor_safe(topo, action.monitor_id)
                sample = self.capture_service.get_or_capture(mon, force_fresh=False, max_age_ms=350.0)
                dry_run_crop_b64 = encode_crop_thumbnail_b64(sample.frame, mon, action.x_norm, action.y_norm)
            except Exception:
                dry_run_crop_b64 = ""

        exec_res = self.executor.execute(action, topo, dry_run=dry_run, abort_event=abort_event)
        if exec_res.executed:
            self.reobserved_since_last_mutation = False

        total_ms = round((time.perf_counter_ns() - t0) / 1_000_000.0, 3)
        lat = {
            "op": f"act_{action.kind.value}",
            "foreground_ms": round(fg_ms, 3),
            "exec_ms": exec_res.elapsed_ms,
            "total_ms": total_ms,
            "dry_run": dry_run,
            "ts": round(time.time(), 2),
        }
        self._push_latency(lat)

        outcome_status = (
            "interrupted"
            if exec_res.interrupted
            else ("executed" if exec_res.executed else ("dry_run" if dry_run else "block_and_yield"))
        )
        self.audit.append(
            f"action_{outcome_status}",
            details={
                "kind": action.kind.value,
                "intent": (action.intent or "")[:120],
                "dry_run": dry_run,
                "target_process": fg.process_name,
                "total_ms": total_ms,
            },
        )
        if record_step_in_store and self.active_task_id:
            if exec_res.interrupted:
                self.store.update_status(
                    self.active_task_id,
                    TaskStatus.INTERRUPTED_BY_USER,
                    resume_notes=exec_res.detail,
                )
            self.store.record_step(
                self.active_task_id,
                intent=action.intent or action.kind.value,
                action_json=action_summary(action),
                policy_verdict=decision.verdict.value,
                outcome=outcome_status,
                latency_ms={"exec_ms": exec_res.elapsed_ms, "total_ms": total_ms},
            )

        return {
            "status": outcome_status,
            "verdict": decision.verdict.value,
            "armed_mode": self.armed_mode,
            "executed": exec_res.executed,
            "interrupted": exec_res.interrupted,
            "detail": exec_res.detail,
            "target_px": list(exec_res.target_px) if exec_res.target_px else None,
            "target_crop_b64": dry_run_crop_b64,
            "held_inputs": [f"{k}:{t}" for k, t in self.ledger.active_holds],
            "latency_ms": lat,
        }

    _DASHBOARD_HOST_PROCESSES = frozenset(
        {"chrome.exe", "msedge.exe", "firefox.exe", "brave.exe", "antigravity.exe"}
    )
    _START_MENU_PROCESSES = frozenset(
        {"searchhost.exe", "startmenuexperiencehost.exe", "searchapp.exe"}
    )

    def _restore_window_focus_if_needed(self, pending: PendingConfirmation) -> None:
        """Restore target window focus if clicking Approve in the dashboard stole focus.

        Special case: clicking Chrome/Edge/Antigravity auto-dismisses the Windows Start Menu
        (`SearchHost.exe`). When the member just approved typing/pressing a key into Start,
        re-open Start (`Win`) and verify `SearchHost.exe` is foreground again before executing
        so focus verification stays 100% intact and keystrokes never leak into Chrome.
        """
        if pending.action.kind not in (
            ActionKind.TYPE_TEXT,
            ActionKind.KEY_PRESS,
            ActionKind.KEY_DOWN,
            ActionKind.HOTKEY,
        ):
            return
        if pending.action.x_norm is not None and pending.action.y_norm is not None:
            return

        target_proc = (pending.target_process or "").lower()
        fg_now, _ = inspect_foreground_window()
        fg_proc = (fg_now.process_name or "").lower()

        if target_proc in self._START_MENU_PROCESSES:
            if fg_proc in self._START_MENU_PROCESSES:
                return
            if fg_proc not in self._DASHBOARD_HOST_PROCESSES:
                return
            # Re-open Start menu dismissed by clicking Approve, then wait for SearchHost focus
            topo = self._refresh_topology()
            self.executor.execute(
                DesktopAction(kind=ActionKind.KEY_PRESS, key="win", intent="Re-open Start menu after approval"),
                topo,
                dry_run=False,
                check_conflict=False,
            )
            deadline = time.monotonic() + 0.55
            while time.monotonic() < deadline:
                fg_chk, _ = inspect_foreground_window()
                if (fg_chk.process_name or "").lower() in self._START_MENU_PROCESSES:
                    time.sleep(0.06)
                    break
                time.sleep(0.025)
            return

        if pending.target_hwnd <= 0 or fg_now.hwnd == pending.target_hwnd:
            return
        if fg_proc not in self._DASHBOARD_HOST_PROCESSES or target_proc == fg_proc:
            return
        try:
            import win32gui

            if not win32gui.IsWindow(pending.target_hwnd) or not win32gui.IsWindowVisible(pending.target_hwnd):
                return
            win32gui.SetForegroundWindow(pending.target_hwnd)
            deadline = time.monotonic() + 0.18
            while time.monotonic() < deadline:
                if int(win32gui.GetForegroundWindow() or 0) == pending.target_hwnd:
                    break
                time.sleep(0.015)
        except Exception:
            pass

    def resolve_confirmation(self, params: dict[str, Any]) -> dict[str, Any]:
        conf_id = str(params["confirmation_id"])
        approved = bool(params["approved"])
        with self._state_lock:
            pending = self.pending_confirmations.pop(conf_id, None)
        if pending is None:
            return {"ok": False, "error": f"Confirmation {conf_id} not found or already resolved."}
        self.audit.append(
            "confirmation_approved" if approved else "confirmation_denied",
            gate=2,
            details={"confirmation_id": conf_id, "action_kind": pending.action.kind.value},
        )
        if not approved:
            deny_note = f"Denied: {pending.action.intent or pending.action.kind.value}"
            if pending.from_agent:
                self.agent.on_confirmation_resolved(
                    status="denied",
                    message=deny_note,
                    task_id=pending.task_id,
                    from_agent=True,
                )
            else:
                if pending.task_id:
                    self.store.update_status(pending.task_id, TaskStatus.PAUSED, resume_notes=deny_note)
                self.agent.pause("Action denied by member.")
            return {"ok": True, "approved": False, "confirmation_id": conf_id}

        if pending.task_id:
            self.store.update_status(pending.task_id, TaskStatus.RUNNING)
        self.executor.clear_synthetic_tracking()
        self.input_monitor.arm_grace(1.2)
        if self.armed_mode != "dry_run":
            self._restore_window_focus_if_needed(pending)
        result = self.act({"action": pending.action.model_dump()}, from_user_confirmation=True)
        status = str(result.get("status") or "")
        detail_msg = str(result.get("detail") or result.get("reason") or f"Status: {status}")
        if status == "dry_run":
            detail_msg = "Approved in Dry Run — switch to Confirm Each or Armed Guarded to execute live."
        self.agent.on_confirmation_resolved(
            status=status,
            message=detail_msg,
            task_id=pending.task_id,
            from_agent=pending.from_agent,
            call_id=pending.call_id,
            call_name=pending.call_name,
            safety_acknowledged=(pending.action.model_safety_decision == "require_confirmation"),
        )
        return {"ok": True, "approved": True, "confirmation_id": conf_id, "result": result}

    def stop_and_release(self, reason: str = "Member stop") -> dict[str, Any]:
        t0 = time.perf_counter_ns()
        self.agent.abort_event.set()
        self.live_voice.flush_playback()
        released = self.executor.release_all_holds(dry_run=(self.armed_mode == "dry_run"))
        with self._state_lock:
            dropped_confirmations = len(self.pending_confirmations)
            self.pending_confirmations.clear()
        self.overlay.clear_annotations(self.topology)
        self.agent.stop(reason=reason, mark_task_interrupted=False)
        if self.active_task_id:
            try:
                self.store.update_status(
                    self.active_task_id,
                    TaskStatus.INTERRUPTED_BY_USER,
                    resume_notes=reason,
                )
            except KeyError:
                pass
        elapsed_ms = round((time.perf_counter_ns() - t0) / 1_000_000.0, 3)
        stop_ev = {
            "timestamp": time.time(),
            "reason": reason,
            "released_holds": [f"{r.kind}:{r.target}" for r in released],
            "dropped_confirmations": dropped_confirmations,
            "l1_stop_ms": elapsed_ms,
        }
        with self._state_lock:
            self.last_stop_event = stop_ev
        self.audit.append("stop_and_release", gate=4, details={"reason": reason, "l1_stop_ms": elapsed_ms})
        return stop_ev

    def set_mode(self, params: dict[str, Any]) -> dict[str, Any]:
        if "armed_mode" in params and params["armed_mode"] is not None:
            mode = str(params["armed_mode"])
            if mode not in ("dry_run", "confirm_each", "armed_guarded"):
                raise ValueError(f"Invalid armed_mode: {mode}")
            if mode == "dry_run" and self.armed_mode != "dry_run":
                self.executor.release_all_holds(dry_run=False)
            elif mode != "dry_run":
                self.input_monitor.arm_grace(1.2)
            self.armed_mode = mode  # type: ignore[assignment]
            self.audit.append("armed_mode_changed", gate=2, details={"armed_mode": mode})
        if "overlay_enabled" in params and params["overlay_enabled"] is not None:
            self.overlay.set_enabled(bool(params["overlay_enabled"]), self._refresh_topology())
        if "allow_cloud_escalation" in params and params["allow_cloud_escalation"] is not None:
            allow = bool(params["allow_cloud_escalation"])
            self.config.models.allow_cloud_escalation = allow
            if not allow:
                self.live_voice.stop()
                if self.config.models.provider != BackendProvider.LOCAL_OLLAMA:
                    self.config.models.provider = BackendProvider.LOCAL_OLLAMA
                    self._detect_local_ollama_only(force_refresh=False)
            self.audit.append("cloud_escalation_toggled", gate=2, details={"allow_cloud_escalation": allow})
        if bool(params.get("resume_active_task", False)) and self.armed_mode != "dry_run":
            self.agent.resume_task()
        elif self.armed_mode != "dry_run" and self.agent.get_status().get("state") == "dry_run_preview":
            # Switching from Dry Run to Armed without explicit resume clears the stale preview instead of replaying it
            self.agent.stop(reason="Ready (armed)", mark_task_interrupted=False)
        return {
            "armed_mode": self.armed_mode,
            "allow_cloud_escalation": self.config.models.allow_cloud_escalation,
            "overlay_enabled": self.overlay.enabled,
            "overlay_error": self.overlay.last_error,
        }

    def run_agent_task(self, params: dict[str, Any]) -> dict[str, Any]:
        goal = str(params.get("goal") or "").strip()
        if not goal:
            raise ValueError("goal is required")
        modality = str(params.get("source_modality") or "typed")
        self._ping_gate1(f"desktop_{modality}")

        norm_cmd = self._normalize_command(goal)
        if norm_cmd in ("stop", "stop now", "cancel", "abort", "stop everything"):
            stop_info = self.stop_and_release(reason=f"Immediate {modality} '{goal}' command.")
            return {"task_id": self.active_task_id or "", "status": "interrupted", "goal": goal, "stop": stop_info}
        if norm_cmd == "pause":
            self.agent.pause("Paused by member.")
            return {"task_id": self.active_task_id or "", "status": "paused", "goal": goal}
        if norm_cmd == "resume":
            self.input_monitor.arm_grace(1.2)
            return self.agent.resume_task()

        self.input_monitor.arm_grace(1.2)
        self.audit.append("task_started", gate=1, details={"modality": modality, "monitor_id": params.get("monitor_id")})
        return self.agent.start_task(
            goal,
            monitor_id=params.get("monitor_id"),
            source_modality=modality,
            max_steps=int(params.get("max_steps", 12)),
        )

    def agent_control(self, params: dict[str, Any]) -> dict[str, Any]:
        op = str(params.get("op") or "status")
        if op == "pause":
            return self.agent.pause(str(params.get("reason") or "Paused by member"))
        if op == "resume":
            self.input_monitor.arm_grace(1.2)
            return self.agent.resume_task(params.get("task_id"))
        if op == "stop":
            return self.stop_and_release(str(params.get("reason") or "Stopped by member"))
        if op == "complete":
            tid = str(params.get("task_id") or self.active_task_id or "")
            if not tid:
                return {"ok": False, "error": "No active task."}
            self.agent.stop(reason="Marked complete", mark_task_interrupted=False)
            rec = self.store.update_status(tid, TaskStatus.COMPLETED)
            return {"task_id": rec.task_id, "status": rec.status.value}
        return self.agent.get_status()

    def process_voice_command_audio(
        self,
        audio_f32_16k: np.ndarray,
        *,
        gate5_check: Callable[[np.ndarray], dict[str, Any]] | None = None,
        dispatch: bool = True,
        monitor_id: str | None = None,
    ) -> dict[str, Any]:
        """Gate 5 voice-bound spoken command pipeline (zero transcript stored on reject!)."""
        # 1. GATE 5 BIOMETRIC CHECK BEFORE TRANSCRIPTION
        g5_info: dict[str, Any] = {"enrolled": False, "armed": False, "passing": True, "score": None}
        if gate5_check is not None:
            g5_info = gate5_check(audio_f32_16k)
            enrolled = bool(g5_info.get("enrolled", False))
            armed = bool(g5_info.get("armed", False))
            passing = bool(g5_info.get("passing", False))
            if enrolled and not armed:
                # Enrolled member, Gate 5 locked -> fail closed, drop audio silently
                self.audit.append("voice_rejected_gate5_locked", gate=5, details={"passing": False})
                return {
                    "accepted": False,
                    "gate5_enrolled": True,
                    "gate5_armed": False,
                    "gate5_passing": False,
                    "score": None,
                    "transcript": "",
                    "reason": "Gate 5 locked — unlock your voice reference first.",
                }
            if armed and not passing:
                # Gate 5 invariant: rejected utterances drop silently; ZERO transcript stored!
                self.audit.append(
                    "voice_rejected_gate5",
                    gate=5,
                    details={"passing": False, "score": g5_info.get("score")},
                )
                return {
                    "accepted": False,
                    "gate5_enrolled": True,
                    "gate5_armed": True,
                    "gate5_passing": False,
                    "score": g5_info.get("score"),
                    "transcript": "",
                    "reason": "Voice did not match enrolled member (dropped silently).",
                }

        # 2. RAM-ONLY NORMALIZATION & LOCAL RTX 4090 WHISPER TRANSCRIPTION
        pcm16 = np.clip(np.round(audio_f32_16k * 32767.0), -32768, 32767).astype(np.int16).tobytes()
        pcm_norm = normalize_pcm16_audio(pcm16, sample_rate=16000)
        res = self.voice.transcribe_pcm16_bytes(pcm_norm, sample_rate=16000)
        transcript = str(res.get("transcript") or "").strip()
        conf = float(res.get("confidence") or 0.0)
        backend = str(res.get("backend") or "")
        needs_review = should_review_voice_transcript(transcript, conf, backend)

        self._ping_gate1("desktop_voice_ptt")
        started = None
        if transcript and dispatch and not needs_review:
            started = self.run_agent_task(
                {"goal": transcript, "monitor_id": monitor_id, "source_modality": "voice"}
            )
        return {
            "accepted": True,
            "gate5_enrolled": bool(g5_info.get("enrolled", False)),
            "gate5_armed": bool(g5_info.get("armed", False)),
            "gate5_passing": bool(g5_info.get("passing", True)),
            "score": g5_info.get("score"),
            "transcript": transcript,
            "confidence": conf,
            "needs_review": needs_review,
            "backend": backend,
            "transcribe_ms": float(res.get("transcribe_ms") or 0.0),
            "started": started,
        }

    def start_ollama(self, params: dict[str, Any]) -> dict[str, Any]:
        res = start_local_ollama_service(
            params.get("base_url") or self.config.models.custom_base_url,
            wait_timeout_s=float(params.get("wait_timeout_s", 6.0)),
        )
        if res.get("ok") and res.get("models"):
            models = list(res["models"])
            self.config.models.provider = BackendProvider.LOCAL_OLLAMA
            self.config.models.custom_base_url = str(res["endpoint"])
            self.config.models.fast_action_model = models[0]
        return res

    def update_backend(self, params: dict[str, Any]) -> dict[str, Any]:
        if "allow_cloud_escalation" in params and params["allow_cloud_escalation"] is not None:
            self.config.models.allow_cloud_escalation = bool(params["allow_cloud_escalation"])
            self.audit.append(
                "cloud_escalation_toggled",
                gate=2,
                details={"allow_cloud_escalation": self.config.models.allow_cloud_escalation},
            )
        if "provider" in params and params["provider"]:
            new_prov = BackendProvider(str(params["provider"]))
            if new_prov != BackendProvider.LOCAL_OLLAMA and not self.config.models.allow_cloud_escalation:
                raise PermissionError(
                    "Gate 2 (Member Control): enable allow_cloud_escalation explicitly before selecting a cloud provider."
                )
            self.config.models.provider = new_prov
            if new_prov == BackendProvider.LOCAL_OLLAMA and not self.config.models.custom_base_url:
                self.config.models.custom_base_url = resolve_ollama_base_url()
        if "fast_action_model" in params and params["fast_action_model"]:
            self.config.models.fast_action_model = str(params["fast_action_model"])
        if "precision_action_model" in params and params["precision_action_model"]:
            self.config.models.precision_action_model = str(params["precision_action_model"])
        if "voice_live_model" in params and params["voice_live_model"]:
            self.config.models.voice_live_model = str(params["voice_live_model"])
        if "custom_base_url" in params and params["custom_base_url"] is not None:
            self.config.models.custom_base_url = str(params["custom_base_url"]).strip() or None
        if "priority_tier" in params and params["priority_tier"] is not None:
            self.config.models.priority_tier = bool(params["priority_tier"])
        readiness = check_backend_readiness(self.config.models, force_refresh=True)
        if (
            readiness.get("ready")
            and self.config.models.provider == BackendProvider.LOCAL_OLLAMA
            and self.config.models.fast_action_model
        ):
            prewarm_ollama_model_async(
                resolve_ollama_base_url(self.config.models.custom_base_url),
                self.config.models.fast_action_model,
            )
        return {
            "provider": self.config.models.provider.value,
            "allow_cloud_escalation": self.config.models.allow_cloud_escalation,
            "fast_action_model": self.config.models.fast_action_model,
            "voice_live_model": self.config.models.voice_live_model,
            "custom_base_url": self.config.models.custom_base_url or "",
            "readiness": readiness,
        }

    def get_debug_snapshot(self) -> dict[str, Any]:
        """Return live diagnostic telemetry: agent trace, stack top, Ollama VRAM/ctx, and foreground."""
        t0 = time.perf_counter_ns()
        topo = self._refresh_topology()
        cx, cy = query_cursor_physical_pos()
        cursor_mon = topo.monitor_at(cx, cy) or topo.primary_monitor()
        cursor_norm = monitor_px_to_normalized(cursor_mon, cx, cy)
        fg, fg_ms = inspect_foreground_window()

        ollama_url = resolve_ollama_base_url(self.config.models.custom_base_url)
        ollama_ps: list[dict[str, Any]] = []
        ollama_probe_ms = 0.0
        ollama_err: str | None = None
        try:
            from desktop_hands.backends import _get_http_client

            p0 = time.perf_counter_ns()
            client = _get_http_client(ollama_url)
            r = client.get(f"{ollama_url}/api/ps", timeout=1.0)
            ollama_probe_ms = round((time.perf_counter_ns() - p0) / 1e6, 1)
            if r.status_code == 200:
                for item in r.json().get("models") or []:
                    ollama_ps.append(
                        {
                            "name": str(item.get("name") or item.get("model") or ""),
                            "vram_gb": round(float(item.get("size_vram") or 0) / 1e9, 2),
                            "context_length": int(item.get("context_length") or 0),
                            "expires_at": str(item.get("expires_at") or ""),
                        }
                    )
            else:
                ollama_err = f"HTTP {r.status_code}"
        except Exception as exc:
            ollama_err = f"{type(exc).__name__}: {exc}"[:140]

        with self._state_lock:
            recent_lat = list(self.recent_latencies[-10:])

        return {
            "ts": round(time.time(), 2),
            "debug_ms": round((time.perf_counter_ns() - t0) / 1e6, 1),
            "armed_mode": self.armed_mode,
            "provider": self.config.models.provider.value,
            "fast_action_model": self.config.models.fast_action_model,
            "allow_cloud_escalation": self.config.models.allow_cloud_escalation,
            "held_inputs": [list(h) for h in self.ledger.active_holds],
            "foreground": {
                "process_name": fg.process_name,
                "window_title": fg.window_title[:90],
                "is_elevated": fg.is_elevated,
                "hwnd": fg.hwnd,
                "monitor_id": cursor_mon.monitor_id,
                "cursor_px": [cx, cy],
                "cursor_norm": [cursor_norm[0], cursor_norm[1]],
                "inspect_ms": round(fg_ms, 2),
            },
            "ollama": {
                "endpoint": ollama_url,
                "probe_ms": ollama_probe_ms,
                "loaded_models": ollama_ps,
                "error": ollama_err,
            },
            "agent": self.agent.get_debug_snapshot(),
            "recent_latencies": recent_lat,
            "audit_tail": self.audit.read_recent(8),
        }
