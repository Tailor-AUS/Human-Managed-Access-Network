"""Native Clippy-style floating Windows companion widget for .HMAN Desktop Hands.

Zero browser required. Docks cleanly in the bottom-right corner of the primary
monitor (draggable across multi-monitor setups), stays always-on-top without
cluttering Alt+Tab/taskbar (`WS_EX_TOOLWINDOW`), and excludes itself from screen
captures (`WDA_EXCLUDEFROMCAPTURE`) so .HMAN vision never sees its own HUD.

Preserves all Five .HMAN Gates:
- Gate 1: boots in `dry_run`; one click toggles `Armed` (`armed_guarded` — zero
  per-step approvals for routine actions while keeping consequential guardrails).
- Gate 2: talks strictly to loopback `127.0.0.1:8765`, RAM-only audio buffers.
- Gate 3: terse inner-voice status captions in a compact speech bubble.
- Gate 4: instant red STOP button + Ctrl+Alt+Pause stop/release anywhere.
- Gate 5: inline passphrase unlock + direct AirPods/default-mic push-to-talk
  routed straight through `.HMAN` Resemblyzer speaker verification.
"""

from __future__ import annotations

import argparse
import ctypes
from dataclasses import dataclass
import io
import json
import math
import os
import queue
import threading
import time
from typing import Any
import wave

import httpx
import numpy as np

from desktop_hands.coordinates import DesktopTopology, enable_per_monitor_dpi_v2, query_live_topology
from desktop_hands.overlay import format_tk_geometry


GWL_EXSTYLE = -20
WS_EX_TOPMOST = 0x00000008
WS_EX_TOOLWINDOW = 0x00000080
WDA_EXCLUDEFROMCAPTURE = 0x00000011
DWMWA_WINDOW_CORNER_PREFERENCE = 33
DWMWCP_ROUND = 2


# ── Pure Helpers (unit-testable headless without launching Tk) ──────


def compute_widget_dock_position(
    topology: DesktopTopology,
    width: int,
    height: int,
    *,
    margin_x: int = 22,
    margin_y: int = 22,
) -> tuple[int, int]:
    """Compute bottom-right dock (left, top) inside the primary monitor's work area."""
    mon = topology.primary_monitor()
    wa = mon.work_area
    left = max(wa.left + 8, wa.right - int(width) - int(margin_x))
    top = max(wa.top + 8, wa.bottom - int(height) - int(margin_y))
    return left, top


def encode_pcm_wav_bytes(audio_f32: np.ndarray, sample_rate: int = 16000) -> bytes:
    """Encode mono float32 audio in RAM to PCM16 WAV bytes (zero disk I/O)."""
    if audio_f32.ndim > 1:
        audio_f32 = audio_f32.mean(axis=1)
    clipped = np.clip(np.round(audio_f32.astype(np.float32) * 32767.0), -32768, 32767).astype(np.int16)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(int(sample_rate))
        wf.writeframes(clipped.tobytes())
    return buf.getvalue()


def format_widget_status_line(state: dict[str, Any] | None) -> str:
    """Format a terse Gate 3 inner-voice status line from bridge state."""
    if not state:
        return "Connecting to .HMAN…"
    pending = state.get("pending_confirmations") or []
    if pending:
        reason = str(pending[0].get("reason") or "Confirm action")
        return f"Confirm: {reason[:52]}"
    agent = state.get("agent") or {}
    st = str(agent.get("state") or "idle")
    msg = str(agent.get("last_message") or "").strip()
    if st == "running":
        return msg[:58] or "Working…"
    if st == "completed" and msg:
        return msg[:58]
    if st in ("dry_run_preview", "paused", "interrupted", "error") and msg:
        return msg[:58]
    mode = str(state.get("armed_mode") or "dry_run")
    g5 = state.get("five_gates") or {}
    if g5.get("gate5_enrolled") and not g5.get("gate5_armed"):
        return "Ready · Unlock G5 for voice"
    if mode == "armed_guarded":
        return "Ready · Armed (guardrails on)"
    if mode == "confirm_each":
        return "Ready · Confirm Each"
    return "Ready · Dry Run (click Arm)"


def next_primary_armed_mode(current_mode: str) -> str:
    """Toggle cleanly between safe Dry Run and fast Armed Guarded (no per-step approvals)."""
    return "dry_run" if current_mode == "armed_guarded" else "armed_guarded"


BRAIN_PRESETS: tuple[dict[str, Any], ...] = (
    {
        "id": "local",
        "label": "Local E4B",
        "provider": "local_ollama",
        "model": "gemma4:latest",
        "allow_cloud": False,
        "priority_tier": False,
    },
    {
        "id": "gemini_31",
        "label": "Gemini 3.1 <1s",
        "provider": "gemini_direct",
        "model": "gemini-3.1-flash-lite",
        "allow_cloud": True,
        "priority_tier": True,
    },
    {
        "id": "gemini_35",
        "label": "Gemini 3.5 CU",
        "provider": "gemini_direct",
        "model": "gemini-3.5-flash-lite",
        "allow_cloud": True,
        "priority_tier": True,
    },
    {
        "id": "local_26b",
        "label": "Local 26B",
        "provider": "local_ollama",
        "model": "gemma4:26b",
        "allow_cloud": False,
        "priority_tier": False,
    },
    {
        "id": "gemini_helium",
        "label": "Gemini Helium",
        "provider": "gemini_direct",
        "model": "gemini-helium",
        "allow_cloud": True,
        "priority_tier": True,
    },
)


def next_brain_preset(provider: str, model: str) -> dict[str, Any]:
    """Cycle cleanly: Local E4B -> Gemini 3.1 <1s -> Gemini 3.5 CU -> Local 26B -> Helium."""
    cur_p = (provider or "").lower()
    cur_m = (model or "").lower()
    for idx, preset in enumerate(BRAIN_PRESETS):
        if preset["provider"] == cur_p and preset["model"].lower() == cur_m:
            return BRAIN_PRESETS[(idx + 1) % len(BRAIN_PRESETS)]
    if cur_p == "local_ollama":
        return BRAIN_PRESETS[1]
    return BRAIN_PRESETS[0]


def format_brain_label(provider: str, model: str) -> str:
    cur_p = (provider or "").lower()
    cur_m = (model or "").lower()
    for preset in BRAIN_PRESETS:
        if preset["provider"] == cur_p and preset["model"].lower() == cur_m:
            return str(preset["label"])
    if cur_p == "local_ollama":
        return f"Local ({model.split(':', 1)[-1]})" if ":" in model else "Local"
    return model or provider or "Local"


def format_latency_badge(state: dict[str, Any] | None) -> tuple[str, str]:
    """Return (short_badge_text, color_hex) for the bubble header live telemetry pill."""
    if not state:
        return "", "#94a3b8"
    agent = state.get("agent") or {}
    st = str(agent.get("state") or "idle")
    elapsed_ms = float(agent.get("phase_elapsed_ms") or 0.0)
    if st == "running":
        if elapsed_ms >= 5000.0:
            return f"STALL {elapsed_ms / 1000.0:.1f}s", "#ef4444"
        if elapsed_ms >= 100.0:
            return f"{elapsed_ms / 1000.0:.1f}s", "#22d3ee"
        return "RUN", "#22d3ee"
    if st == "error":
        return "ERR", "#ef4444"
    lat = agent.get("last_step_latency") or {}
    tot = lat.get("total_ms")
    if isinstance(tot, (int, float)) and tot > 0:
        if tot < 1000.0:
            return f"{tot:.0f}ms", "#22c55e"
        return f"{tot / 1000.0:.2f}s", "#f59e0b"
    return "", "#94a3b8"


def format_debug_drawer_text(debug_snap: dict[str, Any] | None, *, extra_notes: list[str] | None = None) -> str:
    """Format a compact, high-signal monospace debug console snapshot for the widget drawer."""
    lines: list[str] = []
    if extra_notes:
        for note in extra_notes[-4:]:
            lines.append(note)
        lines.append("-" * 52)
    if not debug_snap:
        lines.append("No debug telemetry yet — click Ping or Refresh.")
        return "\n".join(lines)

    ag = debug_snap.get("agent") or {}
    fg = debug_snap.get("foreground") or {}
    ol = debug_snap.get("ollama") or {}
    loaded = ol.get("loaded_models") or []
    ol_str = (
        ", ".join(f"{m.get('name')} {m.get('vram_gb')}GB ctx={m.get('context_length')}" for m in loaded)
        if loaded
        else (f"ERR {ol.get('error')}" if ol.get("error") else "none loaded")
    )
    elapsed_s = float(ag.get("phase_elapsed_ms") or 0.0) / 1000.0
    lines.append(
        f"AGENT: {ag.get('state','idle')} | phase={ag.get('phase','idle')} ({elapsed_s:.1f}s) | "
        f"step={ag.get('step_count',0)}/{ag.get('max_steps',12)} | thr={'UP' if ag.get('thread_alive') else 'idle'}"
    )
    lines.append(
        f"BRAIN: {debug_snap.get('provider')} / {debug_snap.get('fast_action_model')} | "
        f"OLLAMA({ol.get('probe_ms',0)}ms): {ol_str}"
    )
    cn = fg.get("cursor_norm") or [0, 0]
    lines.append(
        f"FG: {fg.get('process_name') or '?'} ({fg.get('monitor_id') or '?'}) "
        f"cur=({cn[0]},{cn[1]}) elev={fg.get('is_elevated')} holds={len(debug_snap.get('held_inputs') or [])}"
    )
    lat = ag.get("last_step_latency") or {}
    if lat:
        lines.append(
            f"LAST MS: cap={lat.get('capture_ms',0):.0f} enc={lat.get('encode_ms',0):.0f} "
            f"ocr={lat.get('ocr_ms',0):.0f} inf={lat.get('infer_ms',0):.0f} "
            f"exec={lat.get('exec_ms',0):.0f} tot={lat.get('total_ms',0):.0f}"
        )
    if ag.get("last_error"):
        lines.append(f"ERROR: {ag['last_error']}")
    raw_out = str(ag.get("last_raw_model_output") or "").strip()
    if raw_out:
        lines.append(f"RAW: {raw_out[:200]}")
    stack = ag.get("agent_stack_top") or []
    if stack:
        lines.append("STACK (live agent thread):")
        for s_line in stack[-4:]:
            lines.append(f"  {s_line}")
    trace = ag.get("trace") or []
    if trace:
        lines.append("TRACE (newest first):")
        for ev in reversed(trace[-10:]):
            clk = ev.get("clock", "")
            k = ev.get("kind", "")
            if k == "observe":
                lines.append(
                    f"  [{clk}] obs s{ev.get('step')} {ev.get('mon')} fg={ev.get('fg')} "
                    f"cap={ev.get('cap_ms')}ms enc={ev.get('enc_ms')}ms ocr={ev.get('ocr_ms')}ms"
                )
            elif k == "model":
                err = f" ERR={ev.get('error')}" if ev.get("error") else ""
                lines.append(
                    f"  [{clk}] llm s{ev.get('step')} {ev.get('model')} {ev.get('infer_ms')}ms -> {ev.get('action')}{err}"
                )
            elif k == "svg":
                err = f" ERR={ev.get('error')}" if ev.get("error") else ""
                lines.append(
                    f"  [{clk}] svg s{ev.get('step')} '{ev.get('subject')}' {ev.get('svg_ms')}ms ({ev.get('svg_len')}ch){err}"
                )
            elif k == "act":
                lines.append(
                    f"  [{clk}] act s{ev.get('step')} {ev.get('action_kind') or ev.get('kind')} {ev.get('status')} "
                    f"exec={ev.get('exec_ms')}ms tot={ev.get('total_ms')}ms"
                )
            elif k == "finish":
                lines.append(f"  [{clk}] end {ev.get('state')}: {str(ev.get('message') or '')[:90]}")
            else:
                lines.append(f"  [{clk}] {k}: {ev}")
    return "\n".join(lines)


# ── Loopback HTTP Client ────────────────────────────────────────────


class WidgetBridgeClient:
    """Loopback-only HTTP client for the .HMAN python-bridge (`127.0.0.1:8765`)."""

    def __init__(self, base_url: str = "http://127.0.0.1:8765", token: str | None = None) -> None:
        self.base_url = base_url.rstrip("/")
        tok = (token if token is not None else os.environ.get("HMAN_AUTH_TOKEN", "")).strip()
        self._headers: dict[str, str] = {"Authorization": f"Bearer {tok}"} if tok else {}
        self._client = httpx.Client(
            base_url=self.base_url,
            headers=self._headers,
            trust_env=False,
            timeout=httpx.Timeout(15.0, connect=2.0),
        )

    def close(self) -> None:
        try:
            self._client.close()
        except Exception:
            pass

    def health_ok(self) -> bool:
        try:
            r = self._client.get("/api/health", timeout=1.2)
            return r.status_code == 200
        except Exception:
            return False

    def get_state(self) -> dict[str, Any]:
        r = self._client.get("/api/desktop/state", timeout=4.0)
        r.raise_for_status()
        return r.json()

    def get_debug(self) -> dict[str, Any]:
        r = self._client.get("/api/desktop/debug", timeout=4.0)
        r.raise_for_status()
        return r.json()

    def observe_probe(self, monitor_id: str | None = None) -> dict[str, Any]:
        payload: dict[str, Any] = {"target_width": 768, "force_fresh": True, "include_windows": True}
        if monitor_id:
            payload["monitor_id"] = monitor_id
        r = self._client.post("/api/desktop/observe", json=payload, timeout=6.0)
        r.raise_for_status()
        return r.json()

    def set_mode(
        self,
        *,
        armed_mode: str | None = None,
        overlay_enabled: bool | None = None,
        resume_active_task: bool = False,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"resume_active_task": resume_active_task}
        if armed_mode is not None:
            payload["armed_mode"] = armed_mode
        if overlay_enabled is not None:
            payload["overlay_enabled"] = overlay_enabled
        r = self._client.post("/api/desktop/mode", json=payload, timeout=5.0)
        r.raise_for_status()
        return r.json()

    def run_task(self, goal: str, monitor_id: str | None = None) -> dict[str, Any]:
        payload: dict[str, Any] = {"goal": goal, "source_modality": "typed"}
        if monitor_id:
            payload["monitor_id"] = monitor_id
        r = self._client.post("/api/desktop/tasks/run", json=payload, timeout=8.0)
        r.raise_for_status()
        return r.json()

    def send_voice_wav(
        self, wav_bytes: bytes, *, monitor_id: str | None = None, dispatch: bool = True
    ) -> dict[str, Any]:
        data: dict[str, str] = {"dispatch": "true" if dispatch else "false"}
        if monitor_id:
            data["monitor_id"] = monitor_id
        files = {"audio": ("command.wav", wav_bytes, "audio/wav")}
        r = self._client.post("/api/desktop/voice/command", data=data, files=files, timeout=25.0)
        r.raise_for_status()
        return r.json()

    def resolve_confirmation(self, confirmation_id: str, approved: bool) -> dict[str, Any]:
        r = self._client.post(
            f"/api/desktop/confirmations/{confirmation_id}",
            json={"approved": approved},
            timeout=10.0,
        )
        r.raise_for_status()
        return r.json()

    def stop(self, reason: str = "Stopped from .HMAN floating widget") -> dict[str, Any]:
        r = self._client.post("/api/desktop/stop", json={"reason": reason}, timeout=5.0)
        r.raise_for_status()
        return r.json()

    def update_backend(
        self,
        *,
        provider: str,
        fast_action_model: str,
        allow_cloud_escalation: bool,
        priority_tier: bool = True,
    ) -> dict[str, Any]:
        r = self._client.post(
            "/api/desktop/backend",
            json={
                "allow_cloud_escalation": allow_cloud_escalation,
                "provider": provider,
                "fast_action_model": fast_action_model,
                "priority_tier": priority_tier,
            },
            timeout=8.0,
        )
        r.raise_for_status()
        return r.json()

    def unlock_gate5(self, passphrase: str) -> dict[str, Any]:
        r = self._client.post("/api/gate5/unlock", json={"passphrase": passphrase}, timeout=10.0)
        r.raise_for_status()
        return r.json()

    def lock_gate5(self) -> dict[str, Any]:
        r = self._client.post("/api/gate5/lock", timeout=5.0)
        r.raise_for_status()
        return r.json()


# ── RAM-Only Default-Mic Recorder (AirPods Pro Ready) ───────────────


@dataclass
class MicCaptureResult:
    wav_bytes: bytes
    duration_s: float
    sample_rate: int


class WidgetMicRecorder:
    """Push-to-talk RAM-only recorder using Windows default mic (e.g. AirPods Pro)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._chunks: list[np.ndarray] = []
        self._stream: Any = None
        self._sample_rate: int = 16000
        self._level: float = 0.0
        self._recording: bool = False

    @property
    def recording(self) -> bool:
        return self._recording

    @property
    def level(self) -> float:
        return self._level

    def start(self) -> int:
        import sounddevice as sd

        with self._lock:
            if self._recording:
                return self._sample_rate
            self._chunks = []
            self._level = 0.0
            chosen_sr = 16000
            try:
                sd.check_input_settings(channels=1, samplerate=16000, dtype="float32")
            except Exception:
                dev = sd.query_devices(kind="input")
                chosen_sr = int(round(float(dev.get("default_samplerate", 16000))))
            self._sample_rate = chosen_sr

            def _cb(indata: np.ndarray, _frames: int, _t: Any, _status: Any) -> None:
                mono = indata[:, 0].copy() if indata.ndim > 1 else indata.copy()
                rms = float(np.sqrt(np.mean(mono * mono) + 1e-12))
                self._level = min(1.0, rms * 14.0)
                with self._lock:
                    if self._recording:
                        self._chunks.append(mono)

            self._stream = sd.InputStream(
                channels=1,
                samplerate=chosen_sr,
                dtype="float32",
                blocksize=1024,
                callback=_cb,
            )
            self._recording = True
            self._stream.start()
            return chosen_sr

    def stop(self) -> MicCaptureResult | None:
        with self._lock:
            self._recording = False
            stream = self._stream
            self._stream = None
            chunks = list(self._chunks)
            self._chunks = []
            sr = self._sample_rate
            self._level = 0.0
        if stream is not None:
            try:
                stream.stop()
                stream.close()
            except Exception:
                pass
        if not chunks:
            return None
        audio = np.concatenate(chunks)
        dur = float(len(audio)) / float(max(1, sr))
        return MicCaptureResult(
            wav_bytes=encode_pcm_wav_bytes(audio, sample_rate=sr),
            duration_s=round(dur, 2),
            sample_rate=sr,
        )


# ── Native Floating Clippy-Style Companion Widget ───────────────────


class HmanClippyWidget:
    """Floating bottom-right .HMAN sovereign companion orb + expandable speech bubble."""

    BG = "#0b1120"
    SURFACE = "#111a2e"
    BORDER = "#24324d"
    TEXT = "#f8fafc"
    MUTED = "#94a3b8"
    CYAN = "#22d3ee"
    AMBER = "#f59e0b"
    GREEN = "#22c55e"
    RED = "#ef4444"

    MINI_SIZE = 66
    EXPANDED_W = 368
    DEBUG_W = 468

    def __init__(self, base_url: str = "http://127.0.0.1:8765", token: str | None = None) -> None:
        self.client = WidgetBridgeClient(base_url=base_url, token=token)
        self.mic = WidgetMicRecorder()
        self._ui_queue: queue.Queue[tuple[str, Any]] = queue.Queue()
        self._state: dict[str, Any] | None = None
        self._debug_snap: dict[str, Any] | None = None
        self._debug_open: bool = False
        self._debug_notes: list[str] = []
        self._debug_poll_inflight: bool = False
        self._last_debug_poll_ts: float = 0.0
        self._expanded: bool = True
        self._status_override: str | None = None
        self._status_override_until: float = 0.0
        self._anim_phase: float = 0.0
        self._blink_until: float = 0.0
        self._next_blink: float = time.monotonic() + 3.2
        self._drag_origin: tuple[int, int, int, int] | None = None
        self._dragging: bool = False
        self._closing: bool = False
        self._last_poll_ts: float = 0.0
        self._poll_inflight: bool = False
        self._voice_inflight: bool = False
        self._pending_conf_id: str | None = None
        self._win_w: int = self.EXPANDED_W
        self._win_h: int = 160
        self._win_x: int = 0
        self._win_y: int = 0
        self._anchor_right: int = 0
        self._anchor_bottom: int = 0

    def _apply_win32_style(self, tk_win: Any) -> None:
        try:
            tk_win.update_idletasks()
            hwnd = int(tk_win.winfo_id())
            parent = int(ctypes.windll.user32.GetParent(hwnd) or hwnd)
            ex = ctypes.windll.user32.GetWindowLongW(parent, GWL_EXSTYLE)
            ctypes.windll.user32.SetWindowLongW(
                parent,
                GWL_EXSTYLE,
                ex | WS_EX_TOPMOST | WS_EX_TOOLWINDOW,
            )
            # Exclude widget from screen captures so .HMAN vision never sees its own HUD
            ctypes.windll.user32.SetWindowDisplayAffinity(parent, WDA_EXCLUDEFROMCAPTURE)
            # Native Windows 11 crisp rounded corners
            pref = ctypes.c_int(DWMWCP_ROUND)
            ctypes.windll.dwmapi.DwmSetWindowAttribute(
                parent,
                DWMWA_WINDOW_CORNER_PREFERENCE,
                ctypes.byref(pref),
                ctypes.sizeof(pref),
            )
        except Exception:
            pass

    def _post_bg(self, fn: Any) -> None:
        threading.Thread(target=fn, daemon=True).start()

    def _set_notice(self, text: str, ttl_s: float = 4.5) -> None:
        self._status_override = text
        self._status_override_until = time.monotonic() + ttl_s

    def run(self) -> None:
        enable_per_monitor_dpi_v2()
        import tkinter as tk

        self._tk = tk
        self.root = tk.Tk()
        self.root.title(".HMAN")
        self.root.overrideredirect(True)
        self.root.attributes("-topmost", True)
        self.root.configure(bg=self.BORDER)

        # Anchor bottom-right inside primary monitor work area (single unified window!)
        self._topology = query_live_topology()
        dock_x, dock_y = compute_widget_dock_position(self._topology, self.MINI_SIZE, self.MINI_SIZE)
        self._anchor_right = dock_x + self.MINI_SIZE
        self._anchor_bottom = dock_y + self.MINI_SIZE

        # ── Single Unified Card Container ──
        self.card_inner = tk.Frame(self.root, bg=self.BG, padx=7, pady=7)
        self.card_inner.pack(fill="both", expand=True, padx=1, pady=1)

        # Top Row: Always shows the Clippy .HMAN Face Orb; when expanded also shows header controls
        self.top_bar = tk.Frame(self.card_inner, bg=self.BG)
        self.top_bar.pack(fill="x")

        self.orb_canvas = tk.Canvas(
            self.top_bar,
            width=50,
            height=50,
            bg=self.BG,
            highlightthickness=0,
            bd=0,
            cursor="hand2",
        )
        self.orb_canvas.pack(side="left")
        self.orb_canvas.bind("<ButtonPress-1>", self._on_drag_start)
        self.orb_canvas.bind("<B1-Motion>", self._on_drag_motion)
        self.orb_canvas.bind("<ButtonRelease-1>", self._on_orb_release)

        # Header meta & mode pills (hidden when minimized to super-simple face!)
        self.hdr_right = tk.Frame(self.top_bar, bg=self.BG)
        self.hdr_right.pack(side="left", fill="both", expand=True, padx=(8, 0))

        hdr_top = tk.Frame(self.hdr_right, bg=self.BG)
        hdr_top.pack(fill="x")

        self.brand_lbl = tk.Label(
            hdr_top,
            text=".HMAN",
            fg=self.TEXT,
            bg=self.BG,
            font=("Segoe UI", 9, "bold"),
            cursor="fleur",
        )
        self.brand_lbl.pack(side="left")
        self.brand_lbl.bind("<ButtonPress-1>", self._on_drag_start)
        self.brand_lbl.bind("<B1-Motion>", self._on_drag_motion)
        self.brand_lbl.bind("<ButtonRelease-1>", self._on_drag_end)

        tk.Button(
            hdr_top,
            text="–",
            command=self._toggle_bubble,
            bg=self.BG,
            fg=self.MUTED,
            activebackground=self.SURFACE,
            activeforeground=self.TEXT,
            relief="flat",
            bd=0,
            padx=5,
            font=("Segoe UI", 10, "bold"),
            cursor="hand2",
        ).pack(side="right")

        self.mode_btn = tk.Button(
            hdr_top,
            text="Dry Run",
            command=self._toggle_armed_mode,
            bg="#1e293b",
            fg=self.CYAN,
            activebackground="#334155",
            activeforeground=self.TEXT,
            relief="flat",
            bd=0,
            padx=8,
            pady=1,
            font=("Segoe UI", 8, "bold"),
            cursor="hand2",
        )
        self.mode_btn.pack(side="right", padx=(4, 2))

        self.lat_lbl = tk.Label(
            hdr_top,
            text="",
            fg=self.MUTED,
            bg=self.BG,
            font=("Consolas", 8, "bold"),
            padx=4,
        )
        self.lat_lbl.pack(side="right")

        self.status_lbl = tk.Label(
            self.hdr_right,
            text="Connecting to .HMAN…",
            fg=self.CYAN,
            bg=self.BG,
            font=("Segoe UI", 8, "bold"),
            anchor="w",
            justify="left",
            wraplength=280,
            cursor="fleur",
        )
        self.status_lbl.pack(fill="x", pady=(3, 0))
        self.status_lbl.bind("<ButtonPress-1>", self._on_drag_start)
        self.status_lbl.bind("<B1-Motion>", self._on_drag_motion)
        self.status_lbl.bind("<ButtonRelease-1>", self._on_drag_end)

        # ── Expandable Body (hidden when minimized to super-simple face!) ──
        self.body_frame = tk.Frame(self.card_inner, bg=self.BG)
        self.body_frame.pack(fill="both", expand=True, pady=(6, 0))

        # Subtle divider inside the single unified card
        tk.Frame(self.body_frame, bg="#1e293b", height=1).pack(fill="x", pady=(0, 7))

        # Inline Gate 5 Passphrase Unlock Bar (hidden automatically once unlocked)
        self.g5_frame = tk.Frame(self.body_frame, bg="#291d0b", padx=6, pady=5)
        tk.Label(
            self.g5_frame,
            text="G5 Voice Locked:",
            fg=self.AMBER,
            bg="#291d0b",
            font=("Segoe UI", 8, "bold"),
        ).pack(side="left", padx=(0, 4))
        self.g5_entry = tk.Entry(
            self.g5_frame,
            show="*",
            bg=self.BG,
            fg=self.TEXT,
            insertbackground=self.TEXT,
            relief="flat",
            font=("Segoe UI", 8),
            width=14,
        )
        self.g5_entry.pack(side="left", fill="x", expand=True, padx=(0, 4))
        self.g5_entry.bind("<Return>", lambda _e: self._handle_g5_unlock())
        tk.Button(
            self.g5_frame,
            text="Unlock",
            command=self._handle_g5_unlock,
            bg=self.AMBER,
            fg="#000000",
            relief="flat",
            bd=0,
            padx=7,
            pady=2,
            font=("Segoe UI", 8, "bold"),
            cursor="hand2",
        ).pack(side="right")

        # Inline Consequential Approval Card (hidden unless consequential action needs OK)
        self.conf_frame = tk.Frame(self.body_frame, bg="#2a1515", padx=7, pady=6)
        self.conf_lbl = tk.Label(
            self.conf_frame,
            text="",
            fg="#fde68a",
            bg="#2a1515",
            font=("Segoe UI", 8, "bold"),
            anchor="w",
            justify="left",
            wraplength=320,
        )
        self.conf_lbl.pack(fill="x", pady=(0, 5))
        conf_btns = tk.Frame(self.conf_frame, bg="#2a1515")
        conf_btns.pack(fill="x")
        tk.Button(
            conf_btns,
            text="Approve",
            command=lambda: self._handle_confirm(True),
            bg="#16a34a",
            fg="#ffffff",
            relief="flat",
            bd=0,
            padx=10,
            pady=3,
            font=("Segoe UI", 8, "bold"),
            cursor="hand2",
        ).pack(side="left", padx=(0, 6))
        tk.Button(
            conf_btns,
            text="Deny",
            command=lambda: self._handle_confirm(False),
            bg="#dc2626",
            fg="#ffffff",
            relief="flat",
            bd=0,
            padx=10,
            pady=3,
            font=("Segoe UI", 8, "bold"),
            cursor="hand2",
        ).pack(side="left")

        # Command Input + Run + Speak + STOP (all in one crisp panel)
        self.cmd_row = tk.Frame(self.body_frame, bg=self.BG)
        self.cmd_row.pack(fill="x", pady=(0, 6))
        self.cmd_entry = tk.Entry(
            self.cmd_row,
            bg=self.SURFACE,
            fg=self.TEXT,
            insertbackground=self.CYAN,
            relief="flat",
            font=("Segoe UI", 9),
        )
        self.cmd_entry.pack(side="left", fill="x", expand=True, ipady=4, padx=(0, 5))
        self.cmd_entry.bind("<Return>", lambda _e: self._handle_submit_cmd())
        tk.Button(
            self.cmd_row,
            text="Run",
            command=self._handle_submit_cmd,
            bg="#2563eb",
            fg="#ffffff",
            activebackground="#3b82f6",
            activeforeground="#ffffff",
            relief="flat",
            bd=0,
            padx=9,
            pady=3,
            font=("Segoe UI", 8, "bold"),
            cursor="hand2",
        ).pack(side="left", padx=(0, 4))

        self.mic_btn = tk.Button(
            self.cmd_row,
            text="Speak",
            command=self._toggle_voice,
            bg=self.SURFACE,
            fg=self.TEXT,
            activebackground="#1e293b",
            activeforeground=self.TEXT,
            relief="flat",
            bd=0,
            padx=8,
            pady=3,
            font=("Segoe UI", 8, "bold"),
            cursor="hand2",
        )
        self.mic_btn.pack(side="left", padx=(0, 4))

        self.stop_btn = tk.Button(
            self.cmd_row,
            text="STOP",
            command=self._handle_stop,
            bg="#991b1b",
            fg="#ffffff",
            activebackground=self.RED,
            activeforeground="#ffffff",
            relief="flat",
            bd=0,
            padx=8,
            pady=3,
            font=("Segoe UI", 8, "bold"),
            cursor="hand2",
        )
        self.stop_btn.pack(side="left")

        # Compact Footer Strip (Gates + Dbg + Brain + Overlay + Quit)
        foot = tk.Frame(self.body_frame, bg=self.BG)
        foot.pack(fill="x")
        self.gates_lbl = tk.Label(
            foot,
            text="G2 Local · G5 —",
            fg=self.MUTED,
            bg=self.BG,
            font=("Segoe UI", 7),
        )
        self.gates_lbl.pack(side="left")

        tk.Button(
            foot,
            text="Quit",
            command=self._quit,
            bg=self.BG,
            fg=self.MUTED,
            activebackground=self.SURFACE,
            activeforeground=self.RED,
            relief="flat",
            bd=0,
            padx=4,
            font=("Segoe UI", 7, "bold"),
            cursor="hand2",
        ).pack(side="right")

        self.overlay_btn = tk.Button(
            foot,
            text="OV:OFF",
            command=self._toggle_overlay,
            bg=self.BG,
            fg=self.MUTED,
            activebackground=self.SURFACE,
            activeforeground=self.TEXT,
            relief="flat",
            bd=0,
            padx=4,
            font=("Segoe UI", 7, "bold"),
            cursor="hand2",
        )
        self.overlay_btn.pack(side="right", padx=(0, 3))

        self.brain_btn = tk.Button(
            foot,
            text="Brain: Local",
            command=self._cycle_brain,
            bg="#1e293b",
            fg=self.CYAN,
            activebackground="#334155",
            activeforeground=self.TEXT,
            relief="flat",
            bd=0,
            padx=6,
            pady=1,
            font=("Segoe UI", 7, "bold"),
            cursor="hand2",
        )
        self.brain_btn.pack(side="right", padx=(0, 4))

        self.debug_btn = tk.Button(
            foot,
            text="Dbg",
            command=self._toggle_debug,
            bg="#1e293b",
            fg=self.MUTED,
            activebackground="#334155",
            activeforeground=self.TEXT,
            relief="flat",
            bd=0,
            padx=6,
            pady=1,
            font=("Segoe UI", 7, "bold"),
            cursor="hand2",
        )
        self.debug_btn.pack(side="right", padx=(0, 4))

        # Collapsible Live Debug Drawer (inside the same unified card!)
        self.debug_frame = tk.Frame(self.body_frame, bg="#070d1a", padx=6, pady=6)
        dbg_bar = tk.Frame(self.debug_frame, bg="#070d1a")
        dbg_bar.pack(fill="x", pady=(0, 4))
        for lbl, cmd in (
            ("Ping", self._dbg_ping),
            ("Snap", self._dbg_snap),
            ("Stack", self._dbg_stack),
            ("Copy", self._dbg_copy),
            ("Clear", self._dbg_clear),
        ):
            tk.Button(
                dbg_bar,
                text=lbl,
                command=cmd,
                bg="#162238",
                fg=self.CYAN if lbl in ("Ping", "Copy") else self.TEXT,
                activebackground="#243452",
                activeforeground="#ffffff",
                relief="flat",
                bd=0,
                padx=7,
                pady=2,
                font=("Segoe UI", 7, "bold"),
                cursor="hand2",
            ).pack(side="left", padx=(0, 4))

        self.debug_text = tk.Text(
            self.debug_frame,
            height=12,
            bg="#050a14",
            fg="#cbd5e1",
            insertbackground=self.CYAN,
            relief="flat",
            bd=0,
            wrap="word",
            font=("Consolas", 8),
            padx=5,
            pady=4,
        )
        self.debug_text.pack(fill="both", expand=True)
        self.debug_text.configure(state="disabled")

        self._apply_win32_style(self.root)
        self._relayout_window()

        self.root.after(40, self._tick)
        self.root.protocol("WM_DELETE_WINDOW", self._quit)
        try:
            self.root.mainloop()
        finally:
            self.mic.stop()
            self.client.close()

    # ── Single-Window Drag & Bottom-Right Anchored Layout ───────────

    def _on_drag_start(self, ev: Any) -> None:
        self._drag_origin = (ev.x_root, ev.y_root, self._win_x, self._win_y)
        self._dragging = False

    def _on_drag_motion(self, ev: Any) -> None:
        if not self._drag_origin:
            return
        sx, sy, ox, oy = self._drag_origin
        dx = ev.x_root - sx
        dy = ev.y_root - sy
        if abs(dx) > 4 or abs(dy) > 4:
            self._dragging = True
        self._win_x = ox + dx
        self._win_y = oy + dy
        self._anchor_right = self._win_x + self._win_w
        self._anchor_bottom = self._win_y + self._win_h
        self.root.geometry(format_tk_geometry(self._win_w, self._win_h, self._win_x, self._win_y))

    def _on_drag_end(self, _ev: Any) -> None:
        self._drag_origin = None
        self._dragging = False
        try:
            self._topology = query_live_topology()
        except Exception:
            pass

    def _on_orb_release(self, _ev: Any) -> None:
        was_drag = self._dragging
        self._drag_origin = None
        self._dragging = False
        if was_drag:
            try:
                self._topology = query_live_topology()
            except Exception:
                pass
        else:
            self._toggle_bubble()

    def _relayout_window(self) -> None:
        """Resize & anchor the single floating window smoothly around its bottom-right anchor."""
        if not self._expanded:
            w = self.MINI_SIZE
            h = self.MINI_SIZE
        else:
            w = self.DEBUG_W if self._debug_open else self.EXPANDED_W
            self.root.update_idletasks()
            h = max(136, self.card_inner.winfo_reqheight() + 2)
        mon = (
            self._topology.monitor_at(self._anchor_right - 16, self._anchor_bottom - 16)
            or self._topology.primary_monitor()
        )
        wa = mon.work_area
        x = max(wa.left + 8, min(wa.right - w - 8, self._anchor_right - w))
        y = max(wa.top + 8, min(wa.bottom - h - 8, self._anchor_bottom - h))
        self._win_w, self._win_h, self._win_x, self._win_y = w, h, x, y
        self.root.geometry(format_tk_geometry(w, h, x, y))

    def _toggle_debug(self) -> None:
        self._debug_open = not self._debug_open
        if self._debug_open:
            self.debug_btn.configure(bg="#164e63", fg=self.CYAN)
            if not self.debug_frame.winfo_ismapped():
                self.debug_frame.pack(fill="both", expand=True, pady=(6, 0))
            self._render_debug_drawer()
            self._poll_debug_now()
        else:
            self.debug_btn.configure(bg="#1e293b", fg=self.MUTED)
            if self.debug_frame.winfo_ismapped():
                self.debug_frame.pack_forget()
        if self._expanded:
            self._relayout_window()

    def _append_debug_note(self, line: str) -> None:
        ts = time.strftime("%H:%M:%S")
        self._debug_notes.append(f"[{ts}] {line}")
        if len(self._debug_notes) > 12:
            self._debug_notes = self._debug_notes[-12:]
        if self._debug_open:
            self._render_debug_drawer()

    def _render_debug_drawer(self) -> None:
        txt = format_debug_drawer_text(self._debug_snap, extra_notes=self._debug_notes)
        self.debug_text.configure(state="normal")
        self.debug_text.delete("1.0", self._tk.END)
        self.debug_text.insert("1.0", txt)
        self.debug_text.configure(state="disabled")

    def _poll_debug_now(self) -> None:
        if self._debug_poll_inflight:
            return
        self._debug_poll_inflight = True
        self._last_debug_poll_ts = time.monotonic()

        def _work() -> None:
            try:
                snap = self.client.get_debug()
                self._ui_queue.put(("debug_snap", snap))
            except Exception as exc:
                self._ui_queue.put(("debug_note", f"debug poll err: {exc}"))
            finally:
                self._debug_poll_inflight = False

        self._post_bg(_work)

    def _dbg_ping(self) -> None:
        def _work() -> None:
            t0 = time.perf_counter_ns()
            try:
                snap = self.client.get_debug()
                rtt = (time.perf_counter_ns() - t0) / 1e6
                ol = snap.get("ollama") or {}
                loaded = ol.get("loaded_models") or []
                m_info = (
                    f"{loaded[0].get('name')} ({loaded[0].get('vram_gb')}GB ctx={loaded[0].get('context_length')})"
                    if loaded
                    else (ol.get("error") or "no model loaded")
                )
                self._ui_queue.put(("debug_snap", snap))
                self._ui_queue.put(("debug_note", f"PING OK bridge={rtt:.1f}ms ollama={ol.get('probe_ms',0)}ms -> {m_info}"))
            except Exception as exc:
                self._ui_queue.put(("debug_note", f"PING FAIL: {exc}"))

        self._post_bg(_work)

    def _dbg_snap(self) -> None:
        def _work() -> None:
            try:
                res = self.client.observe_probe()
                lat = res.get("latency_ms") or {}
                fg = res.get("foreground") or {}
                self._ui_queue.put(
                    (
                        "debug_note",
                        f"SNAP {res.get('monitor_id')} fg={fg.get('process_name')} "
                        f"cap={lat.get('capture_ms')}ms enc={lat.get('encode_ms')}ms "
                        f"wins={len(res.get('visible_windows') or [])}",
                    )
                )
            except Exception as exc:
                self._ui_queue.put(("debug_note", f"SNAP FAIL: {exc}"))

        self._post_bg(_work)

    def _dbg_stack(self) -> None:
        def _work() -> None:
            try:
                snap = self.client.get_debug()
                self._ui_queue.put(("debug_snap", snap))
                stack = ((snap.get("agent") or {}).get("agent_stack_top")) or []
                if stack:
                    self._ui_queue.put(("debug_note", f"STACK TOP: {stack[-1]}"))
                else:
                    self._ui_queue.put(("debug_note", "STACK: agent thread idle (not blocked)"))
            except Exception as exc:
                self._ui_queue.put(("debug_note", f"STACK FAIL: {exc}"))

        self._post_bg(_work)

    def _dbg_copy(self) -> None:
        payload = {
            "debug": self._debug_snap,
            "notes": self._debug_notes,
            "armed_mode": (self._state or {}).get("armed_mode"),
            "agent": (self._state or {}).get("agent"),
        }
        try:
            text = json.dumps(payload, indent=2)
            self.root.clipboard_clear()
            self.root.clipboard_append(text)
            self.root.update_idletasks()
            self._append_debug_note(f"Copied debug JSON ({len(text)} chars) to clipboard")
            self._set_notice("Debug snapshot copied to clipboard", ttl_s=3.0)
        except Exception as exc:
            self._append_debug_note(f"Copy failed: {exc}")

    def _dbg_clear(self) -> None:
        self._debug_notes.clear()
        self._render_debug_drawer()

    def _toggle_bubble(self) -> None:
        self._expanded = not self._expanded
        if self._expanded:
            self.hdr_right.pack(side="left", fill="both", expand=True, padx=(8, 0))
            self.body_frame.pack(fill="both", expand=True, pady=(6, 0))
            self._relayout_window()
            self.cmd_entry.focus_set()
        else:
            self.body_frame.pack_forget()
            self.hdr_right.pack_forget()
            self._relayout_window()

    # ── Companion Orb Rendering (Clippy Expressive Avatar) ──────────

    def _draw_orb(self) -> None:
        c = self.orb_canvas
        c.delete("all")
        st = self._state or {}
        mode = str(st.get("armed_mode") or "dry_run")
        agent = st.get("agent") or {}
        agent_st = str(agent.get("state") or "idle")
        stalled = agent_st == "running" and float(agent.get("phase_elapsed_ms") or 0.0) >= 5000.0
        has_pending = bool(st.get("pending_confirmations"))

        if self.mic.recording:
            ring = self.RED
        elif agent_st == "error" or stalled:
            ring = self.RED
        elif has_pending:
            ring = self.AMBER
        elif agent_st == "running":
            ring = self.CYAN
        elif mode == "armed_guarded":
            ring = self.GREEN
        elif mode == "confirm_each":
            ring = self.AMBER
        else:
            ring = self.CYAN

        cx, cy = 25, 25
        # Animated outer aura when listening or working
        if self.mic.recording:
            pulse = 19 + int(4.5 * self.mic.level + 1.5 * math.sin(self._anim_phase * 2.5))
            c.create_oval(cx - pulse, cy - pulse, cx + pulse, cy + pulse, outline=self.RED, width=2)
        elif agent_st == "running":
            start_deg = (self._anim_phase * 90.0) % 360.0
            c.create_arc(4, 4, 46, 46, start=start_deg, extent=110, style="arc", outline=self.CYAN, width=2.5)

        # Core orb body + ring
        c.create_oval(7, 7, 43, 43, fill="#131e36", outline=ring, width=2.5)

        # Expressive Clippy-inspired companion eyes
        now = time.monotonic()
        if now >= self._next_blink:
            self._blink_until = now + 0.13
            self._next_blink = now + 3.4 + (self._anim_phase % 2.4)
        blinking = now < self._blink_until
        eye_color = self.RED if self.mic.recording else ring
        look_dx = int(round(math.sin(self._anim_phase * 0.7) * 1.4)) if agent_st == "running" else 0
        if blinking:
            c.create_line(16, 23, 22, 23, fill=eye_color, width=2)
            c.create_line(28, 23, 34, 23, fill=eye_color, width=2)
        else:
            c.create_oval(16 + look_dx, 19, 22 + look_dx, 26, fill=eye_color, outline="")
            c.create_oval(28 + look_dx, 19, 34 + look_dx, 26, fill=eye_color, outline="")
            # Subtle specular highlight
            c.create_oval(18 + look_dx, 20, 20 + look_dx, 22, fill="#ffffff", outline="")
            c.create_oval(30 + look_dx, 20, 32 + look_dx, 22, fill="#ffffff", outline="")

        # Subtle smile/status arc
        if self.mic.recording:
            c.create_oval(22, 30, 28, 35, fill=self.RED, outline="")
        elif agent_st == "error" or stalled:
            c.create_line(19, 32, 31, 32, fill=self.AMBER, width=1.8)
        else:
            c.create_arc(18, 26, 32, 35, start=200, extent=140, style="arc", outline=self.MUTED, width=1.6)

    # ── Bridge Actions ──────────────────────────────────────────────

    def _toggle_armed_mode(self) -> None:
        cur = str((self._state or {}).get("armed_mode") or "dry_run")
        target = next_primary_armed_mode(cur)
        agent_st = str(((self._state or {}).get("agent") or {}).get("state") or "")
        should_resume = target == "armed_guarded" and agent_st == "dry_run_preview"

        def _work() -> None:
            try:
                res = self.client.set_mode(armed_mode=target, resume_active_task=should_resume)
                self._ui_queue.put(("state", res.get("state")))
                lbl = "Armed (zero routine approvals)" if target == "armed_guarded" else "Dry Run (preview only)"
                self._ui_queue.put(("notice", lbl))
            except Exception as exc:
                self._ui_queue.put(("notice", f"Mode error: {exc}"))

        self._post_bg(_work)

    def _cycle_brain(self) -> None:
        backend = (self._state or {}).get("backend") or {}
        cur_p = str(backend.get("provider") or "local_ollama")
        cur_m = str(backend.get("fast_action_model") or "")
        nxt = next_brain_preset(cur_p, cur_m)
        self.brain_btn.configure(text=f"Brain: {nxt['label']}…")
        self._set_notice(f"Switching brain -> {nxt['label']}…", ttl_s=4.0)

        def _work() -> None:
            try:
                res = self.client.update_backend(
                    provider=str(nxt["provider"]),
                    fast_action_model=str(nxt["model"]),
                    allow_cloud_escalation=bool(nxt["allow_cloud"]),
                    priority_tier=bool(nxt["priority_tier"]),
                )
                self._ui_queue.put(("state", res.get("state")))
                self._ui_queue.put(("notice", f"Brain: {nxt['label']}"))
            except Exception as exc:
                self._ui_queue.put(("notice", f"Brain switch failed: {exc}"))

        self._post_bg(_work)

    def _toggle_overlay(self) -> None:
        cur = bool((self._state or {}).get("overlay_enabled", False))

        def _work() -> None:
            try:
                res = self.client.set_mode(overlay_enabled=not cur)
                self._ui_queue.put(("state", res.get("state")))
            except Exception as exc:
                self._ui_queue.put(("notice", f"Overlay error: {exc}"))

        self._post_bg(_work)

    def _handle_stop(self) -> None:
        if self.mic.recording:
            self.mic.stop()
            self.mic_btn.configure(text="Speak", bg=self.SURFACE)

        def _work() -> None:
            try:
                res = self.client.stop()
                self._ui_queue.put(("state", res.get("state")))
                self._ui_queue.put(("notice", "STOPPED — all holds released"))
            except Exception as exc:
                self._ui_queue.put(("notice", f"Stop error: {exc}"))

        self._post_bg(_work)

    def _handle_submit_cmd(self) -> None:
        text = self.cmd_entry.get().strip()
        if not text:
            return
        self.cmd_entry.delete(0, self._tk.END)
        self._set_notice(f"Running: {text[:44]}", ttl_s=6.0)

        def _work() -> None:
            try:
                res = self.client.run_task(text)
                self._ui_queue.put(("state", res.get("state")))
            except Exception as exc:
                self._ui_queue.put(("notice", f"Command failed: {exc}"))

        self._post_bg(_work)

    def _toggle_voice(self) -> None:
        if self._voice_inflight:
            return
        if not self.mic.recording:
            try:
                self.mic.start()
                self.mic_btn.configure(text="Stop Mic", bg=self.RED)
                self._set_notice("Listening… click Stop Mic when done", ttl_s=30.0)
                if not self._expanded:
                    self._toggle_bubble()
            except Exception as exc:
                self._set_notice(f"Mic error: {exc}", ttl_s=5.0)
            return

        cap = self.mic.stop()
        self.mic_btn.configure(text="Verify…", bg=self.SURFACE)
        if cap is None or cap.duration_s < 0.25:
            self.mic_btn.configure(text="Speak", bg=self.SURFACE)
            self._set_notice("Too short — hold a moment longer", ttl_s=3.0)
            return

        self._voice_inflight = True
        self._set_notice("Verifying voice (G5)…", ttl_s=8.0)

        def _work() -> None:
            try:
                res = self.client.send_voice_wav(cap.wav_bytes, dispatch=True)
                self._ui_queue.put(("voice_done", res))
            except Exception as exc:
                self._ui_queue.put(("voice_err", str(exc)))

        self._post_bg(_work)

    def _handle_g5_unlock(self) -> None:
        pw = self.g5_entry.get()
        if not pw:
            return
        self.g5_entry.delete(0, self._tk.END)
        self._set_notice("Unlocking Gate 5…", ttl_s=5.0)

        def _work() -> None:
            try:
                self.client.unlock_gate5(pw)
                st = self.client.get_state()
                self._ui_queue.put(("state", st))
                self._ui_queue.put(("notice", "Gate 5 voice armed"))
            except Exception as exc:
                self._ui_queue.put(("notice", f"G5 unlock failed: {exc}"))

        self._post_bg(_work)

    def _handle_confirm(self, approved: bool) -> None:
        cid = self._pending_conf_id
        if not cid:
            return
        self._pending_conf_id = None

        def _work() -> None:
            try:
                res = self.client.resolve_confirmation(cid, approved)
                self._ui_queue.put(("state", res.get("state")))
                self._ui_queue.put(("notice", "Approved" if approved else "Denied"))
            except Exception as exc:
                self._ui_queue.put(("notice", f"Confirm error: {exc}"))

        self._post_bg(_work)

    # ── UI Refresh & Polling Loop ───────────────────────────────────

    def _apply_state(self, st: dict[str, Any] | None) -> None:
        self._state = st
        if not st:
            return
        mode = str(st.get("armed_mode") or "dry_run")
        if mode == "armed_guarded":
            self.mode_btn.configure(text="Armed", bg="#14532d", fg="#86efac")
        elif mode == "confirm_each":
            self.mode_btn.configure(text="Confirm", bg="#78350f", fg="#fde68a")
        else:
            self.mode_btn.configure(text="Dry Run", bg="#1e293b", fg=self.CYAN)

        ov = bool(st.get("overlay_enabled", False))
        self.overlay_btn.configure(text=f"OV:{'ON' if ov else 'OFF'}", fg=self.CYAN if ov else self.MUTED)

        backend = st.get("backend") or {}
        b_prov = str(backend.get("provider") or "local_ollama")
        b_mod = str(backend.get("fast_action_model") or "")
        b_lbl = format_brain_label(b_prov, b_mod)
        is_cloud = b_prov != "local_ollama"
        self.brain_btn.configure(
            text=f"Brain: {b_lbl}",
            bg="#1e3a5f" if is_cloud else "#1e293b",
            fg="#38bdf8" if is_cloud else self.MUTED,
        )

        g5 = st.get("five_gates") or {}
        g5_enrolled = bool(g5.get("gate5_enrolled", False))
        g5_armed = bool(g5.get("gate5_armed", False))
        g2_txt = "G2 Local" if g5.get("gate2_local_only", True) else "G2 Cloud"
        g5_txt = "G5 Armed" if g5_armed else ("G5 Locked" if g5_enrolled else "G5 Open")
        self.gates_lbl.configure(text=f"{g2_txt} · {g5_txt}")

        # Show/hide Gate 5 unlock row cleanly
        need_g5 = g5_enrolled and not g5_armed
        if need_g5 and not self.g5_frame.winfo_ismapped():
            self.g5_frame.pack(fill="x", pady=(0, 6), before=self.cmd_row)
        elif not need_g5 and self.g5_frame.winfo_ismapped():
            self.g5_frame.pack_forget()

        # Show/hide consequential confirmation card (auto-expands from minimized face when needed!)
        pending = st.get("pending_confirmations") or []
        if pending:
            top_c = pending[0]
            self._pending_conf_id = str(top_c.get("confirmation_id") or "")
            self.conf_lbl.configure(text=f"Approve? {top_c.get('reason', 'Consequential action')}")
            if not self.conf_frame.winfo_ismapped():
                self.conf_frame.pack(fill="x", pady=(0, 6), before=self.cmd_row)
            if not self._expanded:
                self._toggle_bubble()
        else:
            self._pending_conf_id = None
            if self.conf_frame.winfo_ismapped():
                self.conf_frame.pack_forget()

        badge_txt, badge_fg = format_latency_badge(st)
        self.lat_lbl.configure(text=badge_txt, fg=badge_fg)

        if self._expanded:
            self._relayout_window()

    def _tick(self) -> None:
        if self._closing:
            return
        # Drain async worker updates
        while True:
            try:
                kind, payload = self._ui_queue.get_nowait()
            except queue.Empty:
                break
            if kind == "state":
                self._apply_state(payload)
            elif kind == "debug_snap":
                self._debug_snap = payload
                if self._debug_open:
                    self._render_debug_drawer()
            elif kind == "debug_note":
                self._append_debug_note(str(payload))
            elif kind == "notice":
                self._set_notice(str(payload))
            elif kind == "voice_done":
                self._voice_inflight = False
                self.mic_btn.configure(text="Speak", bg=self.SURFACE)
                self._apply_state(payload.get("state"))
                vc = payload.get("voice_command") or {}
                if not vc.get("accepted"):
                    self._set_notice(str(vc.get("reason") or "Voice rejected (G5)"), ttl_s=5.0)
                elif vc.get("needs_review"):
                    self.cmd_entry.delete(0, self._tk.END)
                    self.cmd_entry.insert(0, str(vc.get("transcript") or ""))
                    self._set_notice("Check voice transcript & press Enter", ttl_s=6.0)
                elif vc.get("transcript"):
                    ms = vc.get("transcribe_ms")
                    ms_s = f"{ms:.0f} ms" if isinstance(ms, (int, float)) else ""
                    self._set_notice(f"Heard ({ms_s}): {vc['transcript']}", ttl_s=4.0)
            elif kind == "voice_err":
                self._voice_inflight = False
                self.mic_btn.configure(text="Speak", bg=self.SURFACE)
                self._set_notice(f"Voice error: {payload}", ttl_s=5.0)

        # Update terse status line
        now = time.monotonic()
        if self._status_override and now < self._status_override_until:
            self.status_lbl.configure(text=self._status_override)
        else:
            self._status_override = None
            self.status_lbl.configure(text=format_widget_status_line(self._state))

        # Animate Clippy companion orb (~12 FPS)
        self._anim_phase += 0.22
        self._draw_orb()

        # Lightweight background poll
        active = bool(
            self._state
            and (
                (self._state.get("agent") or {}).get("state") == "running"
                or self._state.get("pending_confirmations")
            )
        )
        interval = 0.45 if active else 1.5
        if not self._poll_inflight and (now - self._last_poll_ts) >= interval:
            self._poll_inflight = True
            self._last_poll_ts = now

            def _poll() -> None:
                try:
                    st = self.client.get_state()
                    self._ui_queue.put(("state", st))
                except Exception:
                    self._ui_queue.put(("notice", "Waiting for .HMAN bridge on :8765…"))
                finally:
                    self._poll_inflight = False

            self._post_bg(_poll)

        # Auto-refresh debug drawer telemetry when open
        if self._debug_open:
            dbg_interval = 0.6 if active else 1.8
            if not self._debug_poll_inflight and (now - self._last_debug_poll_ts) >= dbg_interval:
                self._poll_debug_now()

        self.root.after(80, self._tick)

    def _quit(self) -> None:
        self._closing = True
        self.mic.stop()
        try:
            self.root.destroy()
        except Exception:
            pass


def _ensure_local_bridge_running(base_url: str, token: str | None) -> None:
    """Optionally launch the .HMAN bridge in a background thread for 1-command startup."""
    probe = WidgetBridgeClient(base_url=base_url, token=token)
    try:
        if probe.health_ok():
            return
    finally:
        probe.close()

    def _run_uvicorn() -> None:
        import uvicorn
        from api.server import app

        uvicorn.run(app, host="127.0.0.1", port=8765, log_level="warning")

    threading.Thread(target=_run_uvicorn, name="hman-bridge-embedded", daemon=True).start()
    deadline = time.monotonic() + 12.0
    probe2 = WidgetBridgeClient(base_url=base_url, token=token)
    try:
        while time.monotonic() < deadline:
            if probe2.health_ok():
                return
            time.sleep(0.2)
    finally:
        probe2.close()


def launch_widget_process(base_url: str = "http://127.0.0.1:8765") -> None:
    """Start the Clippy widget on a dedicated thread (Tk requires owning its loop thread)."""
    widget = HmanClippyWidget(base_url=base_url)
    widget.run()


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=".HMAN Floating Companion Widget (Clippy-style)")
    parser.add_argument("--url", default="http://127.0.0.1:8765", help="Loopback .HMAN bridge URL")
    parser.add_argument("--token", default=None, help="Optional Bearer token (defaults to HMAN_AUTH_TOKEN)")
    parser.add_argument(
        "--with-bridge",
        action="store_true",
        help="Start the local .HMAN bridge in-process if 127.0.0.1:8765 is not already running",
    )
    args = parser.parse_args(argv)
    if args.with_bridge:
        _ensure_local_bridge_running(args.url, args.token)
    HmanClippyWidget(base_url=args.url, token=args.token).run()


if __name__ == "__main__":
    main()
