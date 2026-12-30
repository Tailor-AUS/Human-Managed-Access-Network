"""Real-time Gemini Live Interactions voice + 1 FPS screen vision session.

Supports both:
- `gemini-live-1` (Stable default: turn-based low-latency AV with instant barge-in & `output.interrupted`)
- `gemini-live-duplex-1` (Preview: full-duplex overlapping AV on one continuous timeline)

Safety & Privacy:
- NEVER auto-starts on boot; runs ONLY while explicitly started by the user in Visor Desktop.
- Audio and 1 FPS desktop frames remain strictly in RAM (never persisted to disk).
- Desktop tool calls route exclusively through `VisorWorkerService` — Live Voice can NEVER
  self-arm `SendInput`, approve consequential actions behind the UI, or bypass UIPI/Bitdefender.
"""

from __future__ import annotations

import asyncio
import base64
from collections import deque
import contextlib
import json
import os
import queue
import threading
import time
from typing import Any

import numpy as np

from desktop_hands.config import load_visor_dotenv
from desktop_hands.executor import _resolve_monitor_safe
from desktop_hands.observation import encode_frame_cv2


LIVE_ALLOWED_MODELS = ("gemini-live-1", "gemini-live-duplex-1")
_ZERO_PCM_200MS_B64 = base64.b64encode(bytes(16000 * 2 // 5)).decode("ascii")  # 200 ms @ 16 kHz mono int16


def build_live_interactions_create_kwargs(
    *,
    model: str = "gemini-live-1",
    voice_name: str = "Fola",
    language: str = "en-US",
    thinking_level: str | None = None,
) -> dict[str, Any]:
    """Build spec-compliant Live Interactions (`v1beta`, `store=False`) creation parameters."""
    clean_model = model if model in LIVE_ALLOWED_MODELS else "gemini-live-1"
    is_duplex = clean_model == "gemini-live-duplex-1"

    # Lowercase thinking_level on Live Interactions; Duplex 1 rejects "minimal"!
    if thinking_level:
        level = thinking_level.strip().lower()
    else:
        level = "low" if is_duplex else "minimal"
    if is_duplex and level == "minimal":
        level = "low"
    if level not in ("minimal", "low", "medium", "high"):
        level = "low" if is_duplex else "minimal"

    system_instruction = (
        "You are .HMAN Desktop Hands — the member's inner-voice desktop extension (Gate 3). "
        "Speak in terse, direct first-person operator register (1 short sentence, no assistant-speak or pleasantries). "
        "Use `dispatch_desktop_task` when asked to act on the Windows desktop. "
        "Use `annotate_screen` to mark items visually without clicking. "
        "Use `stop_and_release` immediately on stop, cancel, or abort. "
        "Never claim a consequential action (send, delete, pay, install, security change) ran "
        "until `get_desktop_status` confirms it; if an approval gate is open, state what is waiting."
    )

    tools: list[dict[str, Any]] = [
        {
            "type": "function",
            "name": "dispatch_desktop_task",
            "description": (
                "Start a Visor Desktop automation task asynchronously (respecting safety mode, "
                "focus checks, UIPI/Bitdefender boundaries, and confirmation gates)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "goal": {"type": "string", "description": "Clear natural-language desktop task goal."},
                    "monitor_id": {"type": "string", "description": "Optional target monitor e.g. DISPLAY1 or DISPLAY2."},
                },
                "required": ["goal"],
            },
        },
        {
            "type": "function",
            "name": "stop_and_release",
            "description": "Immediately stop active desktop automation and release all held keys and mouse buttons.",
            "parameters": {
                "type": "object",
                "properties": {
                    "reason": {"type": "string"},
                },
            },
        },
        {
            "type": "function",
            "name": "annotate_screen",
            "description": "Draw a click-through highlight callout on DISPLAY1 or DISPLAY2 without clicking.",
            "parameters": {
                "type": "object",
                "properties": {
                    "monitor_id": {"type": "string"},
                    "label": {"type": "string"},
                    "x_norm": {"type": "integer", "minimum": 0, "maximum": 999},
                    "y_norm": {"type": "integer", "minimum": 0, "maximum": 999},
                    "box_norm": {
                        "type": "array",
                        "items": {"type": "integer"},
                        "minItems": 4,
                        "maxItems": 4,
                    },
                },
                "required": ["label"],
            },
        },
        {
            "type": "function",
            "name": "get_desktop_status",
            "description": "Read current foreground window, armed safety mode, active task progress, and pending confirmations.",
            "parameters": {"type": "object", "properties": {}},
        },
    ]

    return {
        "model": clean_model,
        "store": False,
        "api_version": "v1beta",
        "system_instruction": system_instruction,
        "tools": tools,
        "generation_config": {
            "thinking_level": level,
            "speech_config": [{"voice": voice_name or "Fola", "language": language or "en-US"}],
        },
    }


def _is_tiny_zero_pcm(chunk: bytes) -> bool:
    """Filter tiny leading <=4-byte all-zero PCM packets before playback/TTFA measurement."""
    if not chunk:
        return True
    if len(chunk) <= 4 and all(b == 0 for b in chunk):
        return True
    return False


class RollingCaptionBuffer:
    """3-row rolling caption state keyed by (transcript_id, source) for Live / Duplex UI."""

    def __init__(self, max_rows: int = 3) -> None:
        self._max_rows = max(1, max_rows)
        self._order: deque[tuple[str, str]] = deque()
        self._items: dict[tuple[str, str], dict[str, Any]] = {}

    def upsert(
        self,
        *,
        transcript_id: str,
        source: str,
        text: str,
        is_delta: bool,
        is_final: bool,
    ) -> None:
        src = "user" if str(source).lower() == "user" else "model"
        tid = str(transcript_id or f"{src}-{int(time.time() * 1000)}")
        key = (tid, src)
        existing = self._items.get(key)
        if existing is None:
            entry = {
                "transcript_id": tid,
                "source": src,
                "text": text,
                "final": is_final,
                "ts": round(time.time(), 2),
            }
            self._items[key] = entry
            self._order.append(key)
            while len(self._order) > self._max_rows:
                oldest = self._order.popleft()
                self._items.pop(oldest, None)
        else:
            if is_delta:
                existing["text"] = f"{existing['text']}{text}"
            elif text:
                existing["text"] = text
            if is_final:
                existing["final"] = True
            existing["ts"] = round(time.time(), 2)

    def snapshot(self) -> list[dict[str, Any]]:
        return [dict(self._items[k]) for k in self._order if k in self._items]

    def clear(self) -> None:
        self._order.clear()
        self._items.clear()


class GeminiLiveVoiceSession:
    """Thread-safe controller for a real-time Gemini Live 1 / Live Duplex 1 session."""

    INPUT_RATE = 16000
    OUTPUT_RATE = 24000
    INPUT_CHUNK_MS = 100

    def __init__(self, worker: Any) -> None:
        self._worker = worker
        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None

        self._connecting: bool = False
        self._connected: bool = False
        self._model: str = "gemini-live-1"
        self._voice_name: str = "Fola"
        self._monitor_id: str = "DISPLAY1"
        self._share_screen: bool = False
        self._muted: bool = False
        self._interaction_id: str | None = None
        self._connect_ms: float = 0.0
        self._last_ttfa_ms: float = 0.0
        self._last_user_speech_ns: int = 0
        self._awaiting_first_audio: bool = False
        self._rms_level: float = 0.0
        self._last_error: str | None = None
        self._captions = RollingCaptionBuffer(max_rows=3)

        # Thread-safe 24 kHz output PCM buffer for low-jitter speaker playback
        self._audio_out_q: queue.Queue[bytes] = queue.Queue(maxsize=48)
        self._out_stream: Any = None

    def _resolve_api_key(self) -> str:
        load_visor_dotenv(getattr(self._worker.config, "workspace_root", None))
        key_env = getattr(self._worker.config.models, "api_key_env", "GEMINI_API_KEY")
        return (os.environ.get(key_env) or os.environ.get("GEMINI_API_KEY") or "").strip()

    @property
    def is_active(self) -> bool:
        with self._lock:
            return self._connected or self._connecting

    def get_status(self) -> dict[str, Any]:
        with self._lock:
            cloud_allowed = bool(getattr(self._worker.config.models, "allow_cloud_escalation", False))
            return {
                "available": bool(cloud_allowed and self._resolve_api_key()),
                "cloud_escalation_enabled": cloud_allowed,
                "connecting": self._connecting,
                "connected": self._connected,
                "model": self._model,
                "voice_name": self._voice_name,
                "monitor_id": self._monitor_id,
                "share_screen": self._share_screen,
                "muted": self._muted,
                "rms_level": round(self._rms_level, 3),
                "connect_ms": round(self._connect_ms, 1),
                "ttfa_ms": round(self._last_ttfa_ms, 1),
                "captions": self._captions.snapshot(),
                "error": self._last_error,
            }

    def start(
        self,
        *,
        model: str | None = None,
        share_screen: bool = False,
        monitor_id: str | None = None,
        voice_name: str = "Fola",
    ) -> dict[str, Any]:
        if not getattr(self._worker.config.models, "allow_cloud_escalation", False):
            with self._lock:
                self._last_error = "Gate 2 (Member Control): enable Cloud Escalation explicitly before starting Gemini Live."
            return self.get_status()
        api_key = self._resolve_api_key()
        if not api_key:
            with self._lock:
                self._last_error = "GEMINI_API_KEY not configured (required for Gemini Live)."
            return self.get_status()

        # Stop any active push-to-talk capture so we never open the mic twice
        try:
            if self._worker.voice.get_status().get("recording"):
                self._worker.voice.stop_listening()
        except Exception:
            pass

        with self._lock:
            if self._connected or self._connecting:
                if monitor_id:
                    self._monitor_id = monitor_id
                self._share_screen = bool(share_screen)
                return self.get_status()

            chosen_model = (model or self._worker.config.models.voice_live_model or "gemini-live-1").strip()
            if chosen_model not in LIVE_ALLOWED_MODELS:
                chosen_model = "gemini-live-1"
            self._model = chosen_model
            self._voice_name = (voice_name or "Fola").strip() or "Fola"
            self._monitor_id = (monitor_id or "DISPLAY1").strip() or "DISPLAY1"
            self._share_screen = bool(share_screen)
            self._muted = False
            self._connecting = True
            self._connected = False
            self._last_error = None
            self._connect_ms = 0.0
            self._last_ttfa_ms = 0.0
            self._rms_level = 0.0
            self._captions.clear()
            self._stop_event.clear()

        self._thread = threading.Thread(
            target=self._run_thread,
            args=(api_key,),
            name="visor-gemini-live",
            daemon=True,
        )
        self._thread.start()
        return self.get_status()

    def stop(self) -> dict[str, Any]:
        self._stop_event.set()
        self.flush_playback()
        t = self._thread
        if t is not None and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=4.0)
        with self._lock:
            self._connecting = False
            self._connected = False
            self._rms_level = 0.0
        return self.get_status()

    def set_muted(self, muted: bool) -> dict[str, Any]:
        with self._lock:
            self._muted = bool(muted)
        return self.get_status()

    def set_share_screen(self, share_screen: bool, monitor_id: str | None = None) -> dict[str, Any]:
        with self._lock:
            self._share_screen = bool(share_screen)
            if monitor_id:
                self._monitor_id = monitor_id
        return self.get_status()

    def flush_playback(self) -> None:
        """Immediately drain buffered 24 kHz output PCM (called on output.interrupted or Stop)."""
        while True:
            try:
                self._audio_out_q.get_nowait()
            except queue.Empty:
                break

    @staticmethod
    def _resample_int16(samples: np.ndarray, src_rate: int, dst_rate: int) -> np.ndarray:
        if src_rate == dst_rate or samples.size == 0:
            return samples.astype(np.int16, copy=False)
        dst_len = max(1, int(round(samples.size * (dst_rate / float(src_rate)))))
        x_old = np.linspace(0.0, 1.0, num=samples.size, endpoint=False)
        x_new = np.linspace(0.0, 1.0, num=dst_len, endpoint=False)
        resampled = np.interp(x_new, x_old, samples.astype(np.float32))
        return np.clip(np.round(resampled), -32768, 32767).astype(np.int16)

    def _enqueue_playback_pcm(self, raw_pcm: bytes, *, is_duplex: bool) -> None:
        if _is_tiny_zero_pcm(raw_pcm):
            return
        with self._lock:
            if self._awaiting_first_audio and self._last_user_speech_ns > 0:
                self._last_ttfa_ms = (time.perf_counter_ns() - self._last_user_speech_ns) / 1e6
                self._awaiting_first_audio = False
        # Keep Duplex playback queue tight (~250-350 ms) so overlap stays responsive
        max_depth = 6 if is_duplex else 40
        while self._audio_out_q.qsize() >= max_depth:
            try:
                self._audio_out_q.get_nowait()
            except queue.Empty:
                break
        try:
            self._audio_out_q.put_nowait(raw_pcm)
        except queue.Full:
            pass

    def _execute_live_tool(self, name: str, args: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        fn = (name or "").strip().lower()
        try:
            if fn == "dispatch_desktop_task":
                goal = str(args.get("goal") or "").strip()
                if not goal:
                    return {"ok": False, "error": "Goal cannot be empty."}, True
                mon_id = str(args.get("monitor_id") or self._monitor_id or "DISPLAY1")
                res = self._worker.run_agent_task(
                    {
                        "goal": goal,
                        "monitor_id": mon_id,
                        "source_modality": "voice",
                    }
                )
                return {
                    "ok": True,
                    "armed_mode": self._worker.armed_mode,
                    "task_id": res.get("task_id"),
                    "status": res.get("status"),
                    "note": (
                        "Running in Dry Run preview mode (no live clicks injected)."
                        if self._worker.armed_mode == "dry_run"
                        else f"Running in {self._worker.armed_mode} mode."
                    ),
                }, False

            if fn == "stop_and_release":
                reason = str(args.get("reason") or "Stopped by Gemini Live voice command")
                self.flush_playback()
                res = self._worker.stop_and_release({"reason": reason})
                return {"ok": True, "stopped": True, "released_holds": res.get("released_holds", [])}, False

            if fn == "annotate_screen":
                mon_id = str(args.get("monitor_id") or self._monitor_id or "DISPLAY1")
                label = str(args.get("label") or "Highlight")
                box = args.get("box_norm")
                x = args.get("x_norm")
                y = args.get("y_norm")
                pt = [int(x), int(y)] if x is not None and y is not None else None
                res = self._worker.annotate(
                    {
                        "monitor_id": mon_id,
                        "label": label,
                        "box_norm": list(box) if isinstance(box, (list, tuple)) and len(box) == 4 else None,
                        "point_norm": pt,
                        "color": "#22d3ee",
                        "ttl_seconds": 15.0,
                    }
                )
                return {"ok": True, "annotations_count": len(res.get("annotations", []))}, False

            if fn == "get_desktop_status":
                st = self._worker.get_state()
                return {
                    "armed_mode": st.get("armed_mode"),
                    "foreground": st.get("foreground"),
                    "agent": {
                        "state": (st.get("agent") or {}).get("state"),
                        "step_count": (st.get("agent") or {}).get("step_count"),
                        "last_message": (st.get("agent") or {}).get("last_message"),
                    },
                    "pending_confirmations": [
                        {"id": c.get("confirmation_id"), "reason": c.get("reason")}
                        for c in (st.get("pending_confirmations") or [])
                    ],
                }, False

            return {"ok": False, "error": f"Unknown tool '{name}'"}, True
        except Exception as exc:
            return {"ok": False, "error": str(exc)}, True

    def _run_thread(self, api_key: str) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop
        try:
            loop.run_until_complete(self._session_main(api_key))
        except Exception as exc:
            with self._lock:
                self._last_error = f"Live voice error: {exc}"
        finally:
            self.flush_playback()
            with self._lock:
                self._connecting = False
                self._connected = False
                self._rms_level = 0.0
                self._loop = None
            with contextlib.suppress(Exception):
                loop.close()

    async def _session_main(self, api_key: str) -> None:
        import sounddevice as sd
        from google import genai

        with self._lock:
            model = self._model
            voice_name = self._voice_name
        is_duplex = model == "gemini-live-duplex-1"

        client = genai.Client(api_key=api_key, http_options={"api_version": "v1beta"})
        t0 = time.perf_counter_ns()
        create_kwargs = build_live_interactions_create_kwargs(
            model=model,
            voice_name=voice_name,
        )
        interaction = await asyncio.to_thread(client.interactions.create, **create_kwargs)
        interaction_id = str(getattr(interaction, "id", "") or "")
        if not interaction_id:
            raise RuntimeError("Live interaction did not return an interaction id.")

        with self._lock:
            self._interaction_id = interaction_id

        # Persistent speaker output thread (24 kHz 16-bit mono PCM)
        out_stop = threading.Event()
        playback_thread = threading.Thread(
            target=self._playback_worker,
            args=(out_stop,),
            name="visor-live-playback",
            daemon=True,
        )
        playback_thread.start()

        # Persistent microphone stream (16 kHz mono int16 -> async queue)
        loop = asyncio.get_running_loop()
        mic_q: asyncio.Queue[bytes] = asyncio.Queue(maxsize=40)
        dev_idx = self._worker.voice.get_status().get("device_index")
        capture_rate = self.INPUT_RATE
        try:
            sd.check_input_settings(device=dev_idx, samplerate=self.INPUT_RATE, channels=1, dtype="int16")
        except Exception:
            dev_info = sd.query_devices(dev_idx) if dev_idx is not None else sd.query_devices(kind="input")
            capture_rate = int(round(float(dev_info.get("default_samplerate", 44100))))
        capture_block = max(320, int(round(capture_rate * (self.INPUT_CHUNK_MS / 1000.0))))

        def _mic_cb(indata: np.ndarray, _frames: int, _time_info: Any, _status: Any) -> None:
            if self._stop_event.is_set():
                return
            pcm_in = indata[:, 0].astype(np.int16, copy=False)
            pcm = (
                pcm_in
                if capture_rate == self.INPUT_RATE
                else self._resample_int16(pcm_in, capture_rate, self.INPUT_RATE)
            )
            rms = float(np.sqrt(np.mean(pcm.astype(np.float32) ** 2))) / 32768.0
            with self._lock:
                muted = self._muted
                self._rms_level = 0.0 if muted else min(1.0, rms * 6.0)
                if not muted and rms > 0.02:
                    self._last_user_speech_ns = time.perf_counter_ns()
                    self._awaiting_first_audio = True
            if muted:
                return
            raw = pcm.tobytes()

            def _put() -> None:
                if mic_q.full():
                    with contextlib.suppress(asyncio.QueueEmpty):
                        mic_q.get_nowait()
                with contextlib.suppress(asyncio.QueueFull):
                    mic_q.put_nowait(raw)

            with contextlib.suppress(Exception):
                loop.call_soon_threadsafe(_put)

        mic_stream = sd.InputStream(
            device=dev_idx,
            samplerate=capture_rate,
            channels=1,
            dtype="int16",
            blocksize=capture_block,
            callback=_mic_cb,
        )
        mic_stream.start()

        try:
            reconnect_needed = True
            while reconnect_needed and not self._stop_event.is_set():
                reconnect_needed = False
                async with client.aio.interactions.connect(interaction_id, api_version="v1beta") as conn:
                    with self._lock:
                        self._connect_ms = (time.perf_counter_ns() - t0) / 1e6
                        self._connecting = False
                        self._connected = True

                    send_error: list[BaseException] = []

                    async def _audio_sender() -> None:
                        try:
                            while not self._stop_event.is_set():
                                try:
                                    chunk = await asyncio.wait_for(mic_q.get(), timeout=0.2)
                                    await conn.send(
                                        {
                                            "event_type": "input.audio.append",
                                            "data": base64.b64encode(chunk).decode("ascii"),
                                        }
                                    )
                                except asyncio.TimeoutError:
                                    # Duplex 1 requires continuous 100-500ms zero-PCM keepalive during mute/pauses
                                    if is_duplex:
                                        await conn.send(
                                            {
                                                "event_type": "input.audio.append",
                                                "data": _ZERO_PCM_200MS_B64,
                                            }
                                        )
                        except asyncio.CancelledError:
                            raise
                        except BaseException as exc:
                            send_error.append(exc)

                    async def _video_sender() -> None:
                        try:
                            while not self._stop_event.is_set():
                                await asyncio.sleep(1.0)
                                with self._lock:
                                    want_screen = self._share_screen
                                    mon_id = self._monitor_id
                                if not want_screen:
                                    continue
                                frame_b64 = await asyncio.to_thread(self._capture_live_jpeg_b64, mon_id)
                                if frame_b64:
                                    await conn.send(
                                        {
                                            "event_type": "input.video.append",
                                            "mime_type": "image/jpeg",
                                            "data": frame_b64,
                                        }
                                    )
                        except asyncio.CancelledError:
                            raise
                        except BaseException as exc:
                            send_error.append(exc)

                    async def _receiver() -> bool:
                        nonlocal reconnect_needed
                        async for ev in conn.receive():
                            if self._stop_event.is_set():
                                break
                            et = str(getattr(ev, "event_type", None) or getattr(ev, "type", None) or "")
                            if et == "output.audio.append":
                                data = getattr(ev, "data", None)
                                if data:
                                    raw = base64.b64decode(data) if isinstance(data, str) else bytes(data)
                                    self._enqueue_playback_pcm(raw, is_duplex=is_duplex)
                            elif et == "output.interrupted":
                                # Turn-based barge-in: immediately flush buffered audio playback
                                self.flush_playback()
                            elif et in ("output.transcript.start", "output.transcript.delta", "output.transcript.stop"):
                                tid = str(getattr(ev, "transcript_id", None) or "")
                                src = str(getattr(ev, "source", None) or "model")
                                txt = str(getattr(ev, "text", None) or "")
                                ttype = str(getattr(ev, "transcription_type", None) or "")
                                with self._lock:
                                    self._captions.upsert(
                                        transcript_id=tid,
                                        source=src,
                                        text=txt,
                                        is_delta=(et == "output.transcript.delta"),
                                        is_final=(et == "output.transcript.stop" or ttype == "final"),
                                    )
                            elif et == "function_call":
                                call_id = str(getattr(ev, "call_id", None) or getattr(ev, "id", None) or "")
                                fname = str(getattr(ev, "name", None) or "")
                                fargs = getattr(ev, "arguments", None) or {}
                                res_obj, is_err = await asyncio.to_thread(
                                    self._execute_live_tool,
                                    fname,
                                    dict(fargs) if isinstance(fargs, dict) else {},
                                )
                                await conn.send(
                                    {
                                        "event_type": "function_result",
                                        "call_id": call_id,
                                        "name": fname,
                                        "is_error": is_err,
                                        "result": json.dumps(res_obj),
                                    }
                                )
                            elif et in ("interaction.requires_reconnection", "reconnection_required"):
                                reconnect_needed = True
                                await conn.detach()
                                return True
                            elif et == "error":
                                err_obj = getattr(ev, "error", None)
                                msg = str(getattr(err_obj, "message", None) or err_obj or "Live stream error")
                                with self._lock:
                                    self._last_error = msg
                                return False
                            elif et in ("interaction.completed", "interaction.cancelled", "interaction.canceled"):
                                return False
                        return False

                    async def _stop_watcher() -> None:
                        while not self._stop_event.is_set() and not send_error:
                            await asyncio.sleep(0.05)

                    audio_t = asyncio.create_task(_audio_sender())
                    video_t = asyncio.create_task(_video_sender())
                    recv_t = asyncio.create_task(_receiver())
                    stop_t = asyncio.create_task(_stop_watcher())

                    done, pending = await asyncio.wait(
                        {audio_t, video_t, recv_t, stop_t},
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    for task in pending:
                        task.cancel()
                        with contextlib.suppress(asyncio.CancelledError, Exception):
                            await task
                    for task in done:
                        with contextlib.suppress(asyncio.CancelledError, Exception):
                            task.result()

                    if send_error:
                        raise send_error[0]
                    if not reconnect_needed:
                        # Cleanly close server-side interaction (stops Duplex 1 per-second meter)
                        with contextlib.suppress(Exception):
                            await conn.complete()
        finally:
            out_stop.set()
            with contextlib.suppress(Exception):
                mic_stream.stop()
                mic_stream.close()
            self.flush_playback()
            playback_thread.join(timeout=1.5)

    def _capture_live_jpeg_b64(self, monitor_id: str) -> str | None:
        """Capture RAM-only 640x360 JPEG (<45 KB) for 1 FPS Gemini Live vision."""
        try:
            topo = self._worker._refresh_topology()
            mon = _resolve_monitor_safe(topo, monitor_id)
            sample = self._worker.capture_service.get_or_capture(mon, force_fresh=False, max_age_ms=800.0)
            enc = encode_frame_cv2(sample.frame, target_width=640, fmt="jpeg", quality=60)
            if len(enc.payload) > 47000:
                enc = encode_frame_cv2(sample.frame, target_width=512, fmt="jpeg", quality=50)
            return base64.b64encode(enc.payload).decode("ascii")
        except Exception:
            return None

    def _playback_worker(self, stop_ev: threading.Event) -> None:
        import sounddevice as sd

        try:
            with sd.RawOutputStream(
                samplerate=self.OUTPUT_RATE,
                channels=1,
                dtype="int16",
                blocksize=1200,  # 50 ms playback quantum
            ) as stream:
                self._out_stream = stream
                while not stop_ev.is_set():
                    try:
                        chunk = self._audio_out_q.get(timeout=0.05)
                    except queue.Empty:
                        continue
                    if not chunk or stop_ev.is_set():
                        continue
                    try:
                        stream.write(chunk)
                    except Exception:
                        break
        except Exception as exc:
            with self._lock:
                self._last_error = f"Speaker playback error: {exc}"
        finally:
            self._out_stream = None
