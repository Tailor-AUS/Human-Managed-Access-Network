"""Configurable model backends and Gemini 4 / 3.5 / Live / Decision request builders.

Supports switching between:
- Google AI Studio / Gemini Developer API (`gemini_direct`)
- Google Cloud Vertex AI regional endpoints (`gemini_vertex`, e.g. `australia-southeast1`)
- SOVRGN Gateway (`sovrgn_gateway`)
- OpenAI-compatible / local Ollama vision endpoints (`openai_compat` / `local_ollama`)

Phase 0 validates schemas, pricing estimates, sliding-window context compaction,
and dry-run payloads without configuring credentials or sending desktop data.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import threading
import time
from typing import Any
from urllib.parse import urlparse

import httpx

from desktop_hands.actions import ActionKind, DesktopAction
from desktop_hands.config import BackendProvider, ModelRoutingConfig


_HTTP_CLIENT_LOCK = threading.Lock()
_LOCAL_HTTP_CLIENT: httpx.Client | None = None
_EXTERNAL_HTTP_CLIENT: httpx.Client | None = None
_OLLAMA_CACHE_LOCK = threading.Lock()
_OLLAMA_MODELS_CACHE: dict[str, tuple[float, list[str]]] = {}
_OLLAMA_CACHE_TTL_S = 15.0


def _is_loopback_url(url: str) -> bool:
    try:
        host = (urlparse(url).hostname or "").lower()
        return host in ("127.0.0.1", "localhost", "::1")
    except Exception:
        return False


def _get_http_client(url: str) -> httpx.Client:
    """Return a warm persistent httpx.Client.

    On Windows, top-level httpx.get/post creates a fresh Client(trust_env=True) per call,
    reloading the Windows SSL cert store and registry proxy settings (~600-700 ms/call).
    Reusing a pooled Client (with trust_env=False for loopback HTTP) eliminates that overhead.
    """
    global _LOCAL_HTTP_CLIENT, _EXTERNAL_HTTP_CLIENT
    with _HTTP_CLIENT_LOCK:
        if _is_loopback_url(url):
            if _LOCAL_HTTP_CLIENT is None or _LOCAL_HTTP_CLIENT.is_closed:
                _LOCAL_HTTP_CLIENT = httpx.Client(
                    trust_env=False,
                    timeout=httpx.Timeout(25.0, connect=2.0),
                )
            return _LOCAL_HTTP_CLIENT
        if _EXTERNAL_HTTP_CLIENT is None or _EXTERNAL_HTTP_CLIENT.is_closed:
            _EXTERNAL_HTTP_CLIENT = httpx.Client(
                timeout=httpx.Timeout(25.0, connect=5.0),
            )
        return _EXTERNAL_HTTP_CLIENT


@dataclass(frozen=True)
class ModelSpec:
    model_id: str
    api_surface: str
    supports_computer_use: bool
    supports_live_audio: bool
    input_usd_per_1m: float
    output_usd_per_1m: float
    cached_input_usd_per_1m: float | None
    notes: str


# Verified against upstream Gemini API documentation (December 2026)
GEMINI_MODEL_CATALOG: dict[str, ModelSpec] = {
    "gemini-live-1": ModelSpec(
        model_id="gemini-live-1",
        api_surface="live_interactions_v1beta",
        supports_computer_use=False,
        supports_live_audio=True,
        input_usd_per_1m=3.00,
        output_usd_per_1m=12.00,
        cached_input_usd_per_1m=0.15,
        notes=(
            "Stable default Live Interactions AV model (turn-based voice + 1 FPS screen vision, "
            "minimal thinking, instant barge-in, Fola voice)."
        ),
    ),
    "gemini-live-duplex-1": ModelSpec(
        model_id="gemini-live-duplex-1",
        api_surface="live_interactions_v1beta",
        supports_computer_use=False,
        supports_live_audio=True,
        input_usd_per_1m=1.50,
        output_usd_per_1m=7.50,
        cached_input_usd_per_1m=0.075,
        notes=(
            "Full-duplex overlapping AV Live model ($0.09/min audio, $0.105/min audio+1 FPS video; "
            "natural backchannels & smooth barge-in)."
        ),
    ),
    "gemini-4-live": ModelSpec(
        model_id="gemini-4-live",
        api_surface="live_websocket_v1beta",
        supports_computer_use=False,
        supports_live_audio=True,
        input_usd_per_1m=3.00,
        output_usd_per_1m=12.00,
        cached_input_usd_per_1m=None,
        notes=(
            "Retained BidiGenerateContent voice/video Live model for history seeding & legacy WS."
        ),
    ),
    "gemini-3.5-flash-lite": ModelSpec(
        model_id="gemini-3.5-flash-lite",
        api_surface="interactions_v1",
        supports_computer_use=True,
        supports_live_audio=False,
        input_usd_per_1m=0.30,
        output_usd_per_1m=2.50,
        cached_input_usd_per_1m=0.03,
        notes="Fastest, lowest-cost Computer Use worker (minimal thinking default, 1M in / 64K out).",
    ),
    "gemini-3.1-flash-lite": ModelSpec(
        model_id="gemini-3.1-flash-lite",
        api_surface="interactions_v1",
        supports_computer_use=False,
        supports_live_audio=False,
        input_usd_per_1m=0.25,
        output_usd_per_1m=1.50,
        cached_input_usd_per_1m=0.025,
        notes="Sub-second (~980 ms priority) multimodal tool-calling desktop brain (custom tools, 1M context).",
    ),
    "gemini-helium": ModelSpec(
        model_id="gemini-helium",
        api_surface="interactions_v1",
        supports_computer_use=True,
        supports_live_audio=False,
        input_usd_per_1m=1.50,
        output_usd_per_1m=7.50,
        cached_input_usd_per_1m=0.075,
        notes="Fast, token-efficient default for agentic & Desktop Computer Use precision steps (1M context).",
    ),
    "gemini-4-hydrogen": ModelSpec(
        model_id="gemini-4-hydrogen",
        api_surface="interactions_v1",
        supports_computer_use=True,
        supports_live_audio=False,
        input_usd_per_1m=1.50,
        output_usd_per_1m=7.50,
        cached_input_usd_per_1m=0.075,
        notes="Balanced speed & strong UI grounding with Computer Use safety decisions & 1M unified context.",
    ),
    "gemini-4-neon": ModelSpec(
        model_id="gemini-4-neon",
        api_surface="interactions_v1",
        supports_computer_use=True,
        supports_live_audio=False,
        input_usd_per_1m=3.00,
        output_usd_per_1m=15.00,
        cached_input_usd_per_1m=0.15,
        notes="Frontier escalation planner for complex diagnosis; exceeds 1s on fast click loops.",
    ),
    "gemini-4-carbon": ModelSpec(
        model_id="gemini-4-carbon",
        api_surface="interactions_v1",
        supports_computer_use=True,
        supports_live_audio=False,
        input_usd_per_1m=4.00,
        output_usd_per_1m=20.00,
        cached_input_usd_per_1m=0.20,
        notes="Deliberate frontier reasoning (post-Dec 1 2026 pricing); unsuitable for <1s click hot-path.",
    ),
    "gemini-decision-2": ModelSpec(
        model_id="gemini-decision-2",
        api_surface="decisions_v1beta",
        supports_computer_use=False,
        supports_live_audio=False,
        input_usd_per_1m=0.10,
        output_usd_per_1m=0.00,
        cached_input_usd_per_1m=None,
        notes="Zero-output-token calibrated multimodal yes/no/choice gate for fast verification.",
    ),
    "gemini-transcribe-live-1": ModelSpec(
        model_id="gemini-transcribe-live-1",
        api_surface="live_websocket_v1beta",
        supports_computer_use=False,
        supports_live_audio=True,
        input_usd_per_1m=2.50,
        output_usd_per_1m=15.00,
        cached_input_usd_per_1m=None,
        notes="Streaming STT (~$0.0064/min) fallback for decoupled non-Live-Audio backends.",
    ),
}

MEDIA_RESOLUTION_TOKENS: dict[str, int] = {
    "low": 280,
    "medium": 560,
    "high": 1120,
    "ultra_high": 2240,
}


def estimate_step_cost_usd(
    model_id: str,
    *,
    frame_resolution: str = "medium",
    num_frames: int = 1,
    text_input_tokens: int = 900,
    output_tokens: int = 120,
    cached_prefix_tokens: int = 0,
) -> float:
    """Estimate single observe-reason-act step cost in USD using documented rates."""
    spec = GEMINI_MODEL_CATALOG[model_id]
    img_tokens = MEDIA_RESOLUTION_TOKENS[frame_resolution] * max(0, num_frames)
    uncached_in = max(0, text_input_tokens + img_tokens - cached_prefix_tokens)
    in_cost = (uncached_in / 1_000_000.0) * spec.input_usd_per_1m
    cache_rate = spec.cached_input_usd_per_1m or spec.input_usd_per_1m
    cache_cost = (cached_prefix_tokens / 1_000_000.0) * cache_rate
    out_cost = (output_tokens / 1_000_000.0) * spec.output_usd_per_1m
    return round(in_cost + cache_cost + out_cost, 6)


def compact_step_history(
    turns: list[dict[str, Any]], *, max_image_turns: int = 3
) -> list[dict[str, Any]]:
    """Keep full image payloads only on the newest N turns; replace older images with summaries.

    Prevents monotonic token growth and keeps per-step prefill latency flat across long tasks.
    """
    if max_image_turns < 1:
        raise ValueError("max_image_turns must be >= 1")
    image_indices = [
        idx
        for idx, turn in enumerate(turns)
        if any(part.get("type") == "image" for part in turn.get("content", []))
    ]
    keep_set = set(image_indices[-max_image_turns:])
    compacted: list[dict[str, Any]] = []
    for idx, turn in enumerate(turns):
        if idx in keep_set:
            compacted.append(turn)
            continue
        new_parts = []
        for part in turn.get("content", []):
            if part.get("type") == "image":
                meta = part.get("meta", {})
                new_parts.append(
                    {
                        "type": "text",
                        "text": (
                            f"[Compacted frame monitor={meta.get('monitor_id', 'unknown')} "
                            f"res={part.get('resolution', 'medium')}]"
                        ),
                    }
                )
            else:
                new_parts.append(part)
        compacted.append({**turn, "content": new_parts})
    return compacted


def build_desktop_custom_tools(*, include_computer_use: bool = True) -> list[dict[str, Any]]:
    """Desktop tools paired with Gemini Interactions API (native Computer Use or custom tools)."""
    tools: list[dict[str, Any]] = []
    if include_computer_use:
        tools.append(
            {
                "type": "computer_use",
                "environment": "desktop",
                "enable_prompt_injection_detection": True,
            }
        )
    else:
        tools.extend(
            [
                {
                    "type": "function",
                    "name": "click",
                    "description": "Click at normalized coordinates (x, y) in 0..999 on the active monitor.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "monitor_id": {"type": "string"},
                            "x": {"type": "integer", "minimum": 0, "maximum": 999},
                            "y": {"type": "integer", "minimum": 0, "maximum": 999},
                            "button": {"type": "string", "enum": ["left", "right", "middle"]},
                            "intent": {"type": "string"},
                        },
                        "required": ["x", "y", "intent"],
                    },
                },
                {
                    "type": "function",
                    "name": "double_click",
                    "description": "Double-click at normalized coordinates (x, y) in 0..999.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "monitor_id": {"type": "string"},
                            "x": {"type": "integer", "minimum": 0, "maximum": 999},
                            "y": {"type": "integer", "minimum": 0, "maximum": 999},
                            "intent": {"type": "string"},
                        },
                        "required": ["x", "y", "intent"],
                    },
                },
                {
                    "type": "function",
                    "name": "type_text",
                    "description": "Type literal text into the focused input (or click x,y first if provided).",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "text": {"type": "string"},
                            "press_enter": {"type": "boolean"},
                            "x": {"type": "integer", "minimum": 0, "maximum": 999},
                            "y": {"type": "integer", "minimum": 0, "maximum": 999},
                            "intent": {"type": "string"},
                        },
                        "required": ["text", "intent"],
                    },
                },
                {
                    "type": "function",
                    "name": "press_key",
                    "description": "Press a single keyboard key (e.g. win, enter, esc, tab, backspace, up, down).",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "key": {"type": "string"},
                            "intent": {"type": "string"},
                        },
                        "required": ["key", "intent"],
                    },
                },
                {
                    "type": "function",
                    "name": "hotkey",
                    "description": "Press a key combination like ['ctrl', 'l'] or ['alt', 'tab'].",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "keys": {"type": "array", "items": {"type": "string"}},
                            "intent": {"type": "string"},
                        },
                        "required": ["keys", "intent"],
                    },
                },
                {
                    "type": "function",
                    "name": "scroll",
                    "description": "Scroll up/down/left/right at normalized coordinates (x, y).",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "x": {"type": "integer", "minimum": 0, "maximum": 999},
                            "y": {"type": "integer", "minimum": 0, "maximum": 999},
                            "direction": {"type": "string", "enum": ["up", "down", "left", "right"]},
                            "magnitude_px": {"type": "integer", "minimum": 50, "maximum": 2000},
                            "intent": {"type": "string"},
                        },
                        "required": ["direction", "intent"],
                    },
                },
                {
                    "type": "function",
                    "name": "drag_and_drop",
                    "description": "Drag from (start_x, start_y) to (end_x, end_y) in 0..999 coordinates.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "start_x": {"type": "integer", "minimum": 0, "maximum": 999},
                            "start_y": {"type": "integer", "minimum": 0, "maximum": 999},
                            "end_x": {"type": "integer", "minimum": 0, "maximum": 999},
                            "end_y": {"type": "integer", "minimum": 0, "maximum": 999},
                            "intent": {"type": "string"},
                        },
                        "required": ["start_x", "start_y", "end_x", "end_y", "intent"],
                    },
                },
                {
                    "type": "function",
                    "name": "draw_path",
                    "description": "Draw smooth geometric shapes or strokes inside a drawing canvas.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "monitor_id": {"type": "string"},
                            "box": {
                                "type": "array",
                                "description": "Target canvas [x1, y1, x2, y2] in 0..999 monitor coords.",
                                "items": {"type": "integer"},
                                "minItems": 4,
                                "maxItems": 4,
                            },
                            "shapes": {
                                "type": "array",
                                "description": "Compact shapes in 0..100 canvas coords: [\"circle\",cx,cy,r], [\"oval\",cx,cy,rx,ry], [\"arc\",cx,cy,r,start_deg,end_deg], [\"rect\",x1,y1,x2,y2], [\"line\",x1,y1,x2,y2], [\"poly\",x1,y1,x2,y2,...].",
                            },
                            "strokes": {
                                "type": "array",
                                "description": "Optional freehand strokes as lists of [x, y] points in 0..999.",
                                "items": {
                                    "type": "array",
                                    "items": {"type": "array", "items": {"type": "integer"}, "minItems": 2, "maxItems": 2},
                                },
                            },
                            "intent": {"type": "string"},
                        },
                        "required": ["intent"],
                    },
                },
            ]
        )

    tools.extend(
        [
            {
                "type": "function",
                "name": "launch_app",
                "description": (
                    "Open or focus a benign installed desktop application on this PC using its exact name "
                    "from INSTALLED APPS (e.g. 'Microsoft Edge', 'Bambu Studio', 'Blender 5.3', 'Google Chrome'). "
                    "Prefer this over Start Menu typing whenever the user wants to open an installed desktop app."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "app_name": {
                            "type": "string",
                            "description": "Exact app name from INSTALLED APPS (e.g. 'Bambu Studio', 'Microsoft Edge').",
                        },
                        "force_new_window": {
                            "type": "boolean",
                            "description": "Set true only if user explicitly asked for a new window.",
                        },
                        "intent": {"type": "string"},
                    },
                    "required": ["app_name", "intent"],
                },
            },
            {
                "type": "function",
                "name": "request_high_res_crop",
                "description": (
                    "Request a native 1:1 high-resolution crop around normalized coordinates (x, y) "
                    "on a specific monitor to read small text or dense UI controls accurately."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "monitor_id": {"type": "string"},
                        "x": {"type": "integer", "minimum": 0, "maximum": 999},
                        "y": {"type": "integer", "minimum": 0, "maximum": 999},
                        "width_px": {"type": "integer", "minimum": 128, "maximum": 1920},
                        "height_px": {"type": "integer", "minimum": 128, "maximum": 1440},
                    },
                    "required": ["monitor_id", "x", "y"],
                },
            },
            {
                "type": "function",
                "name": "annotate_screen",
                "description": (
                    "Draw a click-through visual highlight box or pointer callout on the user's screen "
                    "without clicking."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "monitor_id": {"type": "string"},
                        "label": {"type": "string"},
                        "box_norm": {
                            "type": "array",
                            "description": "Bounding box [x1, y1, x2, y2] in 0..999 where x is horizontal (left..right) and y is vertical (top..bottom).",
                            "items": {"type": "integer"},
                            "minItems": 4,
                            "maxItems": 4,
                        },
                    },
                    "required": ["monitor_id", "label"],
                },
            },
            {
                "type": "function",
                "name": "yield_to_user",
                "description": (
                    "Pause automation and ask the user to take over or confirm a consequential, "
                    "ambiguous, elevated, or security-protected step."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {"reason": {"type": "string"}},
                    "required": ["reason"],
                },
            },
            {
                "type": "function",
                "name": "done",
                "description": "Call when the user's goal is visibly complete.",
                "parameters": {
                    "type": "object",
                    "properties": {"summary": {"type": "string"}},
                    "required": ["summary"],
                },
            },
        ]
    )
    return tools


def build_interactions_step_request(
    *,
    routing: ModelRoutingConfig,
    goal: str,
    monitor_id: str,
    cursor_norm: tuple[int, int],
    image_bytes: bytes,
    mime_type: str = "image/jpeg",
    use_precision_tier: bool = False,
    resolution: str | None = None,
    previous_interaction_id: str | None = None,
) -> dict[str, Any]:
    """Construct a valid Gemini Interactions API payload for a single GUI observe-act turn."""
    model = routing.precision_action_model if use_precision_tier else routing.fast_action_model
    thinking = routing.precision_thinking_level if use_precision_tier else routing.fast_thinking_level
    res = resolution or routing.default_media_resolution
    b64 = base64.b64encode(image_bytes).decode("ascii")

    payload: dict[str, Any] = {
        "model": model,
        "input": [
            {
                "type": "text",
                "text": (
                    f"Goal: {goal}\n"
                    f"Active monitor: {monitor_id} | Cursor normalized: ({cursor_norm[0]}, {cursor_norm[1]}).\n"
                    "Verify focus before typing, re-observe before submitting, and yield on "
                    "elevated/security/send/delete/payment actions."
                ),
            },
            {
                "type": "image",
                "mime_type": mime_type,
                "data": b64,
                "resolution": res,
            },
        ],
        "tools": build_desktop_custom_tools(),
        "generation_config": {
            "thinking_level": thinking,
        },
    }
    if previous_interaction_id:
        payload["previous_interaction_id"] = previous_interaction_id
    return payload


def build_live_voice_session_spec(routing: ModelRoutingConfig) -> dict[str, Any]:
    """Build v1beta Gemini 4 Live WebSocket setup spec with NON_BLOCKING desktop tools."""
    # Note: In LOW/MEDIUM/HIGH thinking modes on gemini-4-live, ALL function declarations
    # must set behavior="NON_BLOCKING" and clients must monitor interaction_status (IDLE vs IN_PROGRESS).
    declarations = [
        {
            "name": "dispatch_desktop_task",
            "description": "Start or update an asynchronous desktop control task on Loop B.",
            "behavior": "NON_BLOCKING",
            "parameters": {
                "type": "OBJECT",
                "properties": {
                    "goal": {"type": "STRING"},
                    "target_monitor": {"type": "STRING"},
                },
                "required": ["goal"],
            },
        },
        {
            "name": "stop_and_release",
            "description": "Immediately cancel active desktop automation and release all held keys/buttons.",
            "behavior": "NON_BLOCKING",
            "parameters": {"type": "OBJECT", "properties": {}},
        },
        {
            "name": "confirm_pending_action",
            "description": "Approve or deny a consequential desktop action waiting for user confirmation.",
            "behavior": "NON_BLOCKING",
            "parameters": {
                "type": "OBJECT",
                "properties": {"approved": {"type": "BOOLEAN"}},
                "required": ["approved"],
            },
        },
    ]
    spec: dict[str, Any] = {
        "api_version": "v1beta",
        "model": routing.voice_live_model,
        "response_modalities": ["AUDIO"],
        "input_audio_transcription": {},
        "output_audio_transcription": {},
        "session_resumption": {"enabled": True},
        "context_window_compression": {"enabled": True},
        "idle_disconnect_seconds": routing.live_idle_disconnect_seconds,
        "tools": [{"function_declarations": declarations}],
    }
    if routing.voice_thinking_level != "minimal":
        spec["thinking_config"] = {"thinking_level": routing.voice_thinking_level}
    return spec


def resolve_ollama_base_url(custom_base_url: str | None = None) -> str:
    """Resolve local Ollama HTTP URL respecting OLLAMA_HOST (e.g. 0.0.0.0:11434 -> http://127.0.0.1:11434)."""
    raw = (custom_base_url or os.environ.get("OLLAMA_HOST") or "http://127.0.0.1:11434").strip()
    if not raw:
        return "http://127.0.0.1:11434"
    if not raw.startswith(("http://", "https://")):
        if raw.startswith(":"):
            raw = f"http://127.0.0.1{raw}"
        else:
            raw = f"http://{raw}"
    parsed = urlparse(raw)
    host = (parsed.hostname or "127.0.0.1").strip()
    if host in ("0.0.0.0", "::", "[::]", "*"):
        host = "127.0.0.1"
    port = parsed.port or (443 if parsed.scheme == "https" else 11434)
    path = (parsed.path or "").rstrip("/")
    if path.endswith("/v1"):
        path = path[:-3]
    return f"{parsed.scheme or 'http'}://{host}:{port}{path}".rstrip("/")


def find_ollama_executable() -> str | None:
    """Locate an already-installed Ollama binary on disk (never downloads or installs anything)."""
    found = shutil.which("ollama")
    if found:
        return found
    candidates = [
        Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "Ollama" / "ollama.exe",
        Path(r"C:\Program Files\Ollama\ollama.exe"),
    ]
    for cand in candidates:
        try:
            if cand.is_file():
                return str(cand)
        except Exception:
            pass
    return None


def start_local_ollama_service(
    base_url: str | None = None,
    *,
    wait_timeout_s: float = 6.0,
) -> dict[str, Any]:
    """Start the user's already-installed local Ollama server if not already listening."""
    endpoint = resolve_ollama_base_url(base_url)
    existing = detect_ollama_vision_models(endpoint, timeout_s=0.6, force_refresh=True)
    if existing:
        return {
            "ok": True,
            "already_running": True,
            "endpoint": endpoint,
            "models": existing,
            "message": f"Local Ollama already running ({', '.join(existing[:3])}).",
        }
    exe = find_ollama_executable()
    if not exe:
        return {
            "ok": False,
            "already_running": False,
            "endpoint": endpoint,
            "models": [],
            "error": "Ollama executable not found on this machine.",
        }
    try:
        detached = getattr(subprocess, "DETACHED_PROCESS", 0)
        new_group = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        no_win = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        subprocess.Popen(
            [exe, "serve"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=detached | new_group | no_win,
            close_fds=True,
        )
    except Exception as exc:
        return {
            "ok": False,
            "already_running": False,
            "endpoint": endpoint,
            "models": [],
            "error": f"Failed to start Ollama: {exc}",
        }

    deadline = time.monotonic() + max(1.0, float(wait_timeout_s))
    models: list[str] = []
    while time.monotonic() < deadline:
        time.sleep(0.35)
        models = detect_ollama_vision_models(endpoint, timeout_s=0.6, force_refresh=True)
        if models:
            break
    if models:
        prewarm_ollama_model_async(endpoint, models[0])
        return {
            "ok": True,
            "already_running": False,
            "endpoint": endpoint,
            "models": models,
            "message": f"Started local Ollama ({', '.join(models[:3])}).",
        }
    return {
        "ok": False,
        "already_running": False,
        "endpoint": endpoint,
        "models": [],
        "error": f"Started Ollama ({exe}), but no vision models responded at {endpoint} within {wait_timeout_s:.0f}s.",
    }


_PREWARM_LOCK = threading.Lock()
_PREWARMED_AT: dict[tuple[str, str], float] = {}
_PREWARM_TTL_S = 480.0  # Re-ping VRAM keep-alive after 8 min idle so first wake step stays <1s


def is_ollama_model_loaded(base_url: str | None, model: str, *, timeout_s: float = 0.35) -> bool:
    """Fast loopback probe to check whether an Ollama model is currently resident in VRAM."""
    endpoint = resolve_ollama_base_url(base_url)
    clean_model = (model or "").strip().lower()
    if not clean_model:
        return False
    try:
        client = _get_http_client(endpoint)
        r = client.get(f"{endpoint}/api/ps", timeout=timeout_s)
        if r.status_code != 200:
            return False
        models = r.json().get("models") or []
        for item in models:
            name = str(item.get("name") or item.get("model") or "").strip().lower()
            if name == clean_model or (":" not in clean_model and name.startswith(f"{clean_model}:")):
                return True
        return False
    except Exception:
        return False


_OLLAMA_LOCAL_NUM_CTX = 3072


def _is_gemma4_model(model: str) -> bool:
    low = (model or "").strip().lower()
    return "gemma4" in low or "gemma-4" in low


def _is_recently_warm_local(endpoint: str, model: str, max_age_s: float = 180.0) -> bool:
    with _PREWARM_LOCK:
        ts = _PREWARMED_AT.get((endpoint, model), 0.0)
    return ts > 0.0 and (time.monotonic() - ts) < max_age_s


def prewarm_ollama_model_async(base_url: str, model: str, *, force: bool = False) -> None:
    """Keep the selected local Ollama vision model hot in VRAM and warm its prompt cache.

    Sending the static _VISION_SYSTEM_PROMPT during background prewarm both faults lazy-mmap
    embedding pages (e.g. Gemma 4 E4B's 5.3 GB per_layer_token_embd) into RAM and seeds
    llama-server's prefix KV prompt cache, dropping first-step prompt eval from ~16 s to <50 ms.
    """
    endpoint = resolve_ollama_base_url(base_url)
    clean_model = (model or "").strip()
    if not clean_model or clean_model.lower().startswith("gemini-"):
        return
    key = (endpoint, clean_model)
    now = time.monotonic()
    with _PREWARM_LOCK:
        last_ts = _PREWARMED_AT.get(key, 0.0)
        if not force and last_ts > 0.0 and (now - last_ts) < _PREWARM_TTL_S:
            return
        _PREWARMED_AT[key] = now

    def _run() -> None:
        try:
            client = _get_http_client(endpoint)
            payload: dict[str, Any] = {
                "model": clean_model,
                "format": "json",
                "stream": False,
                "think": False,
                "keep_alive": "60m",
                "options": {
                    "temperature": 0.0,
                    "top_k": 1,
                    "num_predict": 8,
                    "num_ctx": _OLLAMA_LOCAL_NUM_CTX,
                },
                "messages": [
                    {"role": "system", "content": _VISION_SYSTEM_PROMPT},
                    {"role": "user", "content": "GOAL: warmup\nACTIVE MONITOR: DISPLAY1\nRECENT STEPS: (warmup)"},
                ],
            }
            client.post(
                f"{endpoint}/api/chat",
                json=payload,
                timeout=150.0,
            )
            with _PREWARM_LOCK:
                _PREWARMED_AT[key] = time.monotonic()
        except Exception:
            with _PREWARM_LOCK:
                _PREWARMED_AT.pop(key, None)

    threading.Thread(target=_run, name="visor-ollama-prewarm", daemon=True).start()


def detect_ollama_vision_models(
    base_url: str | None = None,
    timeout_s: float = 0.7,
    *,
    force_refresh: bool = False,
) -> list[str]:
    """Read-only cached probe of local Ollama for installed vision-capable models."""
    root = resolve_ollama_base_url(base_url)
    now = time.monotonic()
    if not force_refresh:
        with _OLLAMA_CACHE_LOCK:
            cached = _OLLAMA_MODELS_CACHE.get(root)
            if cached is not None and (now - cached[0]) < _OLLAMA_CACHE_TTL_S:
                return list(cached[1])
    try:
        client = _get_http_client(root)
        r = client.get(f"{root}/api/tags", timeout=timeout_s)
        if r.status_code != 200:
            return []
        models = r.json().get("models") or []
        names = [str(m.get("name", "")) for m in models if m.get("name")]
        preferred_vision = [
            n
            for n in names
            if any(
                tag in n.lower()
                for tag in ("gemma4", "gemma-4", "qwen3.6", "qwen2.5vl", "qwen2-vl", "llava", "llama3.2-vision", "minicpm-v", "vl")
            )
        ]
        # Prefer <= 6 GB VRAM vision models that NEVER trigger Windows WDDM VRAM paging
        # on a busy 24 GB desktop (4090 with Chrome/Bambu/Broadcast uses ~5-6 GB already).
        def _rank(name: str) -> tuple[int, str]:
            low = name.lower()
            if "qwen3-vl" in low or "qwen2.5vl" in low:
                return (0, low)
            if ("gemma4" in low or "gemma-4" in low) and "26b" not in low and "31b" not in low:
                return (1, low)
            if "gemma4:26b" in low or "gemma-4-26b" in low:
                return (2, low)
            return (3, low)

        preferred_vision.sort(key=_rank)
        with _OLLAMA_CACHE_LOCK:
            _OLLAMA_MODELS_CACHE[root] = (now, list(preferred_vision))
        return preferred_vision
    except Exception:
        with _OLLAMA_CACHE_LOCK:
            _OLLAMA_MODELS_CACHE[root] = (now, [])
        return []


def check_backend_readiness(
    routing: ModelRoutingConfig, *, force_refresh: bool = False
) -> dict[str, Any]:
    """Read-only readiness check; enforces Gate 2 local-only default unless cloud escalation is opted in."""
    if routing.provider != BackendProvider.LOCAL_OLLAMA:
        is_local_compat = (
            routing.provider == BackendProvider.OPENAI_COMPAT
            and _is_loopback_url(routing.custom_base_url or "http://127.0.0.1:11434/v1")
        )
        if not is_local_compat and not routing.allow_cloud_escalation:
            return {
                "provider": routing.provider.value,
                "ready": False,
                "credential_env": "Gate 2 (Local-Only)",
                "endpoint": "loopback-only",
                "cloud_blocked": True,
                "notes": (
                    "Gate 2 (Member Control): outbound cloud inference is disabled by default. "
                    "Use Local Ollama or explicitly enable Cloud Escalation in .HMAN Desktop Hands."
                ),
            }
    if routing.provider == BackendProvider.GEMINI_DIRECT:
        has_key = bool(os.environ.get(routing.api_key_env))
        return {
            "provider": routing.provider.value,
            "ready": has_key,
            "credential_env": routing.api_key_env,
            "endpoint": "https://generativelanguage.googleapis.com",
            "notes": "Set paid-tier GEMINI_API_KEY only with Knox approval before Phase 1.",
        }
    if routing.provider == BackendProvider.GEMINI_VERTEX:
        has_project = bool(os.environ.get(routing.vertex_project_env))
        return {
            "provider": routing.provider.value,
            "ready": has_project,
            "credential_env": routing.vertex_project_env,
            "endpoint": f"https://{routing.vertex_location}-aiplatform.googleapis.com",
            "notes": "Regional Vertex AI endpoint minimizes Brisbane RTT.",
        }
    if routing.provider == BackendProvider.SOVRGN_GATEWAY:
        has_key = bool(os.environ.get("SOVRGN_API_KEY"))
        return {
            "provider": routing.provider.value,
            "ready": has_key,
            "credential_env": "SOVRGN_API_KEY",
            "endpoint": routing.custom_base_url or "https://api.sovrgn.ai",
            "notes": "Tailor SOVRGN routing gateway.",
        }
    if routing.provider == BackendProvider.LOCAL_OLLAMA:
        endpoint = resolve_ollama_base_url(routing.custom_base_url)
        vision_models = detect_ollama_vision_models(endpoint, force_refresh=force_refresh)
        return {
            "provider": routing.provider.value,
            "ready": len(vision_models) > 0,
            "credential_env": "LOCAL (No API Key)",
            "endpoint": endpoint,
            "detected_models": vision_models,
            "notes": (
                f"Local RTX 4090 Ollama ready ({', '.join(vision_models[:3])})."
                if vision_models
                else f"Ollama not reachable or no vision model found at {endpoint}."
            ),
        }
    return {
        "provider": routing.provider.value,
        "ready": bool(routing.custom_base_url),
        "credential_env": routing.api_key_env,
        "endpoint": routing.custom_base_url or "http://127.0.0.1:11434/v1",
        "notes": "OpenAI-compatible endpoint.",
    }


@dataclass(frozen=True)
class AgentProposal:
    """Normalized model output representing either a DesktopAction or a loop control signal."""

    control: str  # "action" | "crop" | "annotate" | "switch_monitor" | "done" | "yield" | "screenshot"
    action: DesktopAction | None = None
    message: str = ""
    monitor_id: str | None = None
    crop_x_norm: int | None = None
    crop_y_norm: int | None = None
    crop_width_px: int = 640
    crop_height_px: int = 640
    annotation_label: str = ""
    annotation_box_norm: tuple[int, int, int, int] | None = None
    annotation_point_norm: tuple[int, int] | None = None
    call_id: str | None = None
    call_name: str | None = None


@dataclass(frozen=True)
class AgentStepPlan:
    proposals: list[AgentProposal] = field(default_factory=list)
    thought_summary: str = ""
    infer_ms: float = 0.0
    model_used: str = ""
    provider_used: str = ""
    done: bool = False
    interaction_id: str | None = None
    raw_text: str = ""
    error: str | None = None


def _clamp_norm(val: Any, default: int = 500) -> int:
    try:
        return max(0, min(999, int(round(float(val)))))
    except Exception:
        return default


def _parse_safety_decision(args: dict[str, Any]) -> str:
    sd = args.get("safety_decision")
    if isinstance(sd, dict):
        decision = str(sd.get("decision", "")).lower()
    else:
        decision = str(sd or "").lower()
    if decision in ("require_confirmation", "confirmation_required"):
        return "require_confirmation"
    if decision in ("blocked", "block"):
        return "blocked"
    return "allowed"


def translate_computer_use_call(
    name: str,
    args: dict[str, Any],
    *,
    default_monitor_id: str = "DISPLAY1",
    call_id: str | None = None,
) -> AgentProposal:
    """Map Gemini Desktop Computer Use or JSON agent tool calls into an AgentProposal."""
    fn = (name or "").strip().lower()
    mon = str(args.get("monitor_id") or args.get("target_monitor") or default_monitor_id)
    intent = str(args.get("intent") or args.get("reason") or fn)[:300]
    safety = _parse_safety_decision(args)
    exp_proc = args.get("expected_process")
    exp_title = args.get("expected_window_title_substr")
    is_submit = bool(args.get("is_submit_like", False))

    if fn in ("done", "task_complete", "finish"):
        return AgentProposal(
            control="done",
            message=str(args.get("summary") or args.get("message") or intent or "Task completed."),
            monitor_id=mon,
            call_id=call_id,
            call_name=fn,
        )

    if fn in ("yield_to_user", "yield"):
        return AgentProposal(
            control="yield",
            message=str(args.get("reason") or intent or "Yielding control to user."),
            monitor_id=mon,
            call_id=call_id,
            call_name=fn,
        )

    if fn in ("take_screenshot", "observe", "reobserve"):
        return AgentProposal(
            control="screenshot",
            message=intent or "Taking fresh screenshot",
            monitor_id=mon,
            call_id=call_id,
            call_name=fn,
        )

    if fn == "switch_monitor":
        return AgentProposal(
            control="switch_monitor",
            message=intent or f"Switching to {mon}",
            monitor_id=mon,
            call_id=call_id,
            call_name=fn,
        )

    if fn == "request_high_res_crop":
        return AgentProposal(
            control="crop",
            message=intent or "Inspecting high-resolution crop",
            monitor_id=mon,
            crop_x_norm=_clamp_norm(args.get("x", args.get("x_norm", 500))),
            crop_y_norm=_clamp_norm(args.get("y", args.get("y_norm", 500))),
            crop_width_px=max(128, min(1920, int(args.get("width_px", 640)))),
            crop_height_px=max(128, min(1440, int(args.get("height_px", 640)))),
            call_id=call_id,
            call_name=fn,
        )

    if fn in ("annotate_screen", "annotate"):
        box = args.get("box_norm")
        pt = args.get("point_norm")
        box_t = (
            (_clamp_norm(box[0]), _clamp_norm(box[1]), _clamp_norm(box[2]), _clamp_norm(box[3]))
            if isinstance(box, (list, tuple)) and len(box) == 4
            else None
        )
        pt_t = (
            (_clamp_norm(pt[0]), _clamp_norm(pt[1]))
            if isinstance(pt, (list, tuple)) and len(pt) == 2
            else (
                (_clamp_norm(args["x"]), _clamp_norm(args["y"]))
                if "x" in args and "y" in args
                else None
            )
        )
        return AgentProposal(
            control="annotate",
            message=str(args.get("label") or intent),
            monitor_id=mon,
            annotation_label=str(args.get("label") or intent),
            annotation_box_norm=box_t,
            annotation_point_norm=pt_t,
            call_id=call_id,
            call_name=fn,
        )

    click_map = {
        "click": ActionKind.CLICK,
        "click_at": ActionKind.CLICK,
        "left_click": ActionKind.CLICK,
        "double_click": ActionKind.DOUBLE_CLICK,
        "triple_click": ActionKind.TRIPLE_CLICK,
        "right_click": ActionKind.RIGHT_CLICK,
        "middle_click": ActionKind.MIDDLE_CLICK,
        "mouse_down": ActionKind.MOUSE_DOWN,
        "mouse_up": ActionKind.MOUSE_UP,
        "move": ActionKind.MOVE_ABS,
        "move_abs": ActionKind.MOVE_ABS,
        "hover": ActionKind.MOVE_ABS,
    }
    if fn in click_map:
        x_val = args.get("x", args.get("x_norm"))
        y_val = args.get("y", args.get("y_norm"))
        action = DesktopAction(
            kind=click_map[fn],
            intent=intent,
            monitor_id=mon,
            x_norm=_clamp_norm(x_val) if x_val is not None else None,
            y_norm=_clamp_norm(y_val) if y_val is not None else None,
            button=str(args.get("button") or ("right" if fn == "right_click" else "middle" if fn == "middle_click" else "left")),  # type: ignore[arg-type]
            expected_process=str(exp_proc) if exp_proc else None,
            expected_window_title_substr=str(exp_title) if exp_title else None,
            is_submit_like=is_submit,
            model_safety_decision=safety,  # type: ignore[arg-type]
        )
        return AgentProposal(control="action", action=action, message=intent, monitor_id=mon, call_id=call_id, call_name=fn)

    if fn == "move_rel":
        action = DesktopAction(
            kind=ActionKind.MOVE_REL,
            intent=intent,
            monitor_id=mon,
            dx_px=int(args.get("dx_px", args.get("dx", 0))),
            dy_px=int(args.get("dy_px", args.get("dy", 0))),
            model_safety_decision=safety,  # type: ignore[arg-type]
        )
        return AgentProposal(control="action", action=action, message=intent, monitor_id=mon, call_id=call_id, call_name=fn)

    if fn in ("drag_and_drop", "drag"):
        action = DesktopAction(
            kind=ActionKind.DRAG,
            intent=intent,
            monitor_id=mon,
            end_monitor_id=str(args.get("end_monitor_id")) if args.get("end_monitor_id") else None,
            x_norm=_clamp_norm(args.get("start_x", args.get("x_norm", args.get("x", 500)))),
            y_norm=_clamp_norm(args.get("start_y", args.get("y_norm", args.get("y", 500)))),
            end_x_norm=_clamp_norm(args.get("end_x", args.get("end_x_norm", 500))),
            end_y_norm=_clamp_norm(args.get("end_y", args.get("end_y_norm", 500))),
            button=str(args.get("button") or "left"),  # type: ignore[arg-type]
            model_safety_decision=safety,  # type: ignore[arg-type]
        )
        return AgentProposal(control="action", action=action, message=intent, monitor_id=mon, call_id=call_id, call_name=fn)

    if fn in ("draw_subject", "draw_svg"):
        subject = str(args.get("subject") or args.get("description") or intent or "").strip()
        svg_str = str(args.get("svg") or "").strip() or None
        raw_box = args.get("box") or args.get("canvas_box")
        parsed_box_s: tuple[int, int, int, int] | None = None
        if isinstance(raw_box, (list, tuple)) and len(raw_box) == 4:
            parsed_box_s = (
                _clamp_norm(raw_box[0]),
                _clamp_norm(raw_box[1]),
                _clamp_norm(raw_box[2]),
                _clamp_norm(raw_box[3]),
            )
        if not subject and not svg_str:
            return AgentProposal(
                control="yield",
                message="draw_subject had no subject or svg; yielding to user.",
                monitor_id=mon,
                call_id=call_id,
                call_name=fn,
            )
        anchor_x = (parsed_box_s[0] + parsed_box_s[2]) // 2 if parsed_box_s else 500
        anchor_y = (parsed_box_s[1] + parsed_box_s[3]) // 2 if parsed_box_s else 500
        action = DesktopAction(
            kind=ActionKind.DRAW_PATH,
            intent=intent or f"Draw {subject}",
            monitor_id=mon,
            x_norm=anchor_x,
            y_norm=anchor_y,
            svg=svg_str,
            draw_subject=subject or None,
            canvas_box=parsed_box_s,
            button=str(args.get("button") or "left"),  # type: ignore[arg-type]
            model_safety_decision=safety,  # type: ignore[arg-type]
        )
        return AgentProposal(control="action", action=action, message=action.intent, monitor_id=mon, call_id=call_id, call_name=fn)

    if fn in ("draw_path", "draw_strokes", "draw"):
        raw_strokes = args.get("strokes") or args.get("paths") or []
        parsed_strokes: list[list[tuple[int, int]]] = []
        if isinstance(raw_strokes, list):
            for st in raw_strokes[:16]:
                if isinstance(st, list):
                    pts: list[tuple[int, int]] = []
                    for pt in st[:64]:
                        if isinstance(pt, (list, tuple)) and len(pt) >= 2:
                            pts.append((_clamp_norm(pt[0]), _clamp_norm(pt[1])))
                    if pts:
                        parsed_strokes.append(pts)
        raw_shapes = args.get("shapes") or []
        parsed_shapes = [s for s in raw_shapes[:20] if isinstance(s, (list, tuple, dict))] if isinstance(raw_shapes, list) else []
        svg_str = str(args.get("svg") or "").strip() or None
        subject = str(args.get("subject") or "").strip() or None
        raw_box = args.get("box") or args.get("canvas_box")
        parsed_box: tuple[int, int, int, int] | None = None
        if isinstance(raw_box, (list, tuple)) and len(raw_box) == 4:
            parsed_box = (
                _clamp_norm(raw_box[0]),
                _clamp_norm(raw_box[1]),
                _clamp_norm(raw_box[2]),
                _clamp_norm(raw_box[3]),
            )
        if not parsed_strokes and not parsed_shapes and not svg_str and not subject:
            return AgentProposal(
                control="yield",
                message="draw_path had no valid strokes, shapes, or svg; yielding to user.",
                monitor_id=mon,
                call_id=call_id,
                call_name=fn,
            )
        if parsed_box is not None:
            anchor_x = (parsed_box[0] + parsed_box[2]) // 2
            anchor_y = (parsed_box[1] + parsed_box[3]) // 2
        elif parsed_strokes:
            anchor_x, anchor_y = parsed_strokes[0][0]
        else:
            anchor_x, anchor_y = 500, 500
        action = DesktopAction(
            kind=ActionKind.DRAW_PATH,
            intent=intent or "Draw shapes",
            monitor_id=mon,
            x_norm=anchor_x,
            y_norm=anchor_y,
            strokes=parsed_strokes,
            shapes=parsed_shapes,
            svg=svg_str,
            draw_subject=subject,
            canvas_box=parsed_box,
            button=str(args.get("button") or "left"),  # type: ignore[arg-type]
            model_safety_decision=safety,  # type: ignore[arg-type]
        )
        return AgentProposal(control="action", action=action, message=action.intent, monitor_id=mon, call_id=call_id, call_name=fn)

    if fn == "scroll":
        x_val = args.get("x", args.get("x_norm"))
        y_val = args.get("y", args.get("y_norm"))
        direction = str(args.get("direction") or "down").lower()
        if direction not in ("up", "down", "left", "right"):
            direction = "down"
        mag = int(args.get("magnitude_in_pixels", args.get("magnitude_px", 300)))
        action = DesktopAction(
            kind=ActionKind.SCROLL,
            intent=intent,
            monitor_id=mon,
            x_norm=_clamp_norm(x_val) if x_val is not None else None,
            y_norm=_clamp_norm(y_val) if y_val is not None else None,
            direction=direction,  # type: ignore[arg-type]
            magnitude_px=max(1, min(5000, mag)),
            model_safety_decision=safety,  # type: ignore[arg-type]
        )
        return AgentProposal(control="action", action=action, message=intent, monitor_id=mon, call_id=call_id, call_name=fn)

    if fn in ("type", "type_text", "type_text_at"):
        x_val = args.get("x", args.get("x_norm"))
        y_val = args.get("y", args.get("y_norm"))
        action = DesktopAction(
            kind=ActionKind.TYPE_TEXT,
            intent=intent,
            monitor_id=mon,
            x_norm=_clamp_norm(x_val) if x_val is not None else None,
            y_norm=_clamp_norm(y_val) if y_val is not None else None,
            text=str(args.get("text") or ""),
            press_enter=bool(args.get("press_enter", False)),
            expected_process=str(exp_proc) if exp_proc else None,
            expected_window_title_substr=str(exp_title) if exp_title else None,
            is_submit_like=is_submit,
            model_safety_decision=safety,  # type: ignore[arg-type]
        )
        return AgentProposal(control="action", action=action, message=intent, monitor_id=mon, call_id=call_id, call_name=fn)

    if fn in ("press_key", "key_press", "key_down", "key_up"):
        kind_map = {
            "press_key": ActionKind.KEY_PRESS,
            "key_press": ActionKind.KEY_PRESS,
            "key_down": ActionKind.KEY_DOWN,
            "key_up": ActionKind.KEY_UP,
        }
        action = DesktopAction(
            kind=kind_map[fn],
            intent=intent,
            monitor_id=mon,
            key=str(args.get("key") or ""),
            expected_process=str(exp_proc) if exp_proc else None,
            expected_window_title_substr=str(exp_title) if exp_title else None,
            is_submit_like=is_submit,
            model_safety_decision=safety,  # type: ignore[arg-type]
        )
        return AgentProposal(control="action", action=action, message=intent, monitor_id=mon, call_id=call_id, call_name=fn)

    if fn in ("hotkey", "key_combination"):
        raw_keys = args.get("keys")
        if isinstance(raw_keys, str):
            keys_list = [k.strip() for k in raw_keys.split("+") if k.strip()]
        elif isinstance(raw_keys, list):
            keys_list = [str(k).strip() for k in raw_keys if str(k).strip()]
        else:
            keys_list = []
        action = DesktopAction(
            kind=ActionKind.HOTKEY,
            intent=intent,
            monitor_id=mon,
            keys=keys_list,
            expected_process=str(exp_proc) if exp_proc else None,
            expected_window_title_substr=str(exp_title) if exp_title else None,
            is_submit_like=is_submit,
            model_safety_decision=safety,  # type: ignore[arg-type]
        )
        return AgentProposal(control="action", action=action, message=intent, monitor_id=mon, call_id=call_id, call_name=fn)

    if fn in ("launch_app", "open_app"):
        app_name = str(args.get("app_name") or args.get("app") or args.get("name") or "").strip()
        action = DesktopAction(
            kind=ActionKind.LAUNCH_APP,
            app_name=app_name,
            force_new_window=bool(args.get("force_new_window", False)),
            intent=intent or f"Open {app_name}",
            monitor_id=mon,
            model_safety_decision=safety,  # type: ignore[arg-type]
        )
        return AgentProposal(control="action", action=action, message=action.intent, monitor_id=mon, call_id=call_id, call_name=fn)

    if fn == "wait":
        ms = int(args.get("wait_ms", round(float(args.get("seconds", 0.5)) * 1000)))
        action = DesktopAction(
            kind=ActionKind.WAIT,
            intent=intent,
            monitor_id=mon,
            wait_ms=max(0, min(5000, ms)),
        )
        return AgentProposal(control="action", action=action, message=intent, monitor_id=mon, call_id=call_id, call_name=fn)

    return AgentProposal(
        control="yield",
        message=f"Unsupported model action '{name}'; yielding to user.",
        monitor_id=mon,
        call_id=call_id,
        call_name=fn,
    )


def _extract_json_object(raw: str) -> dict[str, Any] | None:
    text = (raw or "").strip()
    if not text:
        return None
    # Strip markdown code fences if present
    fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, flags=re.DOTALL)
    if fence:
        text = fence.group(1)
    candidates = [text]
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        sub = text[start : end + 1]
        if sub != text:
            candidates.append(sub)
    for cand in candidates:
        try:
            parsed = json.loads(cand)
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            # Repair occasional small-model doubled quote before key names or stray extra closing brackets (e.g. ]]],)
            repaired = re.sub(r'([,{]\s*)""([A-Za-z_][A-Za-z0-9_]*")', r'\1"\2', cand)
            repaired = re.sub(r'\]\]\]+(\s*[,}])', r']]\1', repaired)
            if repaired != cand:
                try:
                    parsed = json.loads(repaired)
                    if isinstance(parsed, dict):
                        return parsed
                except Exception:
                    pass
    return None


_VISION_SYSTEM_PROMPT: str = "\n".join(
    [
        "You are .HMAN Desktop Hands, the member's local Windows desktop operator (Gate 3: terse, direct, no chatter).",
        "COORDS: (0,0) top-left to (999,999) bottom-right on active monitor. Taskbar box=[0,965,999,999].",
        "Return ONLY ONE compact raw JSON object (no markdown fences, no prose):",
        '  {"action":"launch_app","app_name":"<exact from APPS>","intent":"..."}',
        '  {"action":"click|double_click|right_click|move|mouse_down|mouse_up","monitor_id":"DISPLAY1|DISPLAY2","x":0..999,"y":0..999,"intent":"..."}',
        '  {"action":"drag_and_drop","monitor_id":"DISPLAY1|DISPLAY2","start_x":0..999,"start_y":0..999,"end_x":0..999,"end_y":0..999,"intent":"..."}',
        '  {"action":"draw_subject","monitor_id":"DISPLAY1|DISPLAY2","box":[x1,y1,x2,y2],"subject":"<detailed subject to draw>","intent":"Draw ..."}',
        '  {"action":"draw_path","monitor_id":"DISPLAY1|DISPLAY2","box":[x1,y1,x2,y2],"shapes":[["circle",cx,cy,r],["oval",cx,cy,rx,ry],["arc",cx,cy,r,start_deg,end_deg],["rect",x1,y1,x2,y2],["line",x1,y1,x2,y2],["poly",x1,y1,x2,y2,...]],"intent":"..."}',
        '  {"action":"type_text","text":"...","press_enter":false,"intent":"..."}',
        '  {"action":"press_key|key_down|key_up","key":"win|enter|esc|tab|backspace","intent":"..."}',
        '  {"action":"hotkey","keys":["ctrl","l"],"intent":"..."}',
        '  {"action":"scroll","x":500,"y":500,"direction":"up|down|left|right","magnitude_px":300,"intent":"..."}',
        '  {"action":"annotate_screen","monitor_id":"DISPLAY1|DISPLAY2","label":"...","box_norm":[x1,y1,x2,y2],"x":500,"y":500,"intent":"..."}',
        '  {"action":"request_high_res_crop","x":0..999,"y":0..999,"intent":"..."}',
        '  {"action":"switch_monitor","monitor_id":"DISPLAY1|DISPLAY2","intent":"..."}',
        '  {"action":"wait","wait_ms":500,"intent":"..."}',
        '  {"action":"yield_to_user","reason":"..."}',
        '  {"action":"done","summary":"..."}',
        "RULES:",
        "- Highlight/point/show WITHOUT clicking -> ALWAYS annotate_screen with tight box_norm (e.g. taskbar box_norm=[0,965,999,999]); NEVER click.",
        "- Open/launch/switch app -> emit launch_app with exact name from APPS (or click window center if open; if unlisted, press_key win then type_text with press_enter=true when start_menu_open=True). Never emit done until the app is visibly open/foreground.",
        "- Clicking inside FOREGROUND app: use exact OCR @(x,y) coords when available, strictly inside window_box=[x1,y1,x2,y2]. Never click a neighbouring window.",
        '- Browser search or URL navigation (chrome.exe/msedge.exe/firefox.exe): once the browser is FOREGROUND, ALWAYS emit {"action":"hotkey","keys":["ctrl","l"],"intent":"Focus address bar"} FIRST (unless RECENT STEPS already shows hotkey ctrl+l or ctrl+t -> executed!), then emit {"action":"type_text","text":"<query or url>","press_enter":true,"intent":"Search"} on the next step, then emit done once results load.',
        "- Drawing in Paint: ALWAYS emit draw_subject with monitor_id, box=<Paint canvas_box>, and subject=<what to draw> (this runs the local Gemma 4 SVG artist for crisp recognizable drawings!). If RECENT STEPS shows draw_path -> executed, IMMEDIATELY emit done!",
        "- Never bypass UAC, Bitdefender, Windows Security, or password managers -> yield_to_user.",
        "- If RECENT STEPS says previous action caused no screen change, try a different target, hotkey, or request_high_res_crop.",
    ]
)


_APP_PROCESS_ALIASES: dict[str, tuple[str, ...]] = {
    "chrome": ("chrome.exe",),
    "google chrome": ("chrome.exe",),
    "edge": ("msedge.exe",),
    "microsoft edge": ("msedge.exe",),
    "firefox": ("firefox.exe",),
    "outlook": ("olk.exe", "outlook.exe"),
    "microsoft outlook": ("olk.exe", "outlook.exe"),
    "teams": ("ms-teams.exe", "teams.exe"),
    "microsoft teams": ("ms-teams.exe", "teams.exe"),
    "notepad": ("notepad.exe",),
    "claude": ("claude.exe",),
    "code": ("code.exe",),
    "vscode": ("code.exe",),
    "vs code": ("code.exe",),
    "terminal": ("windowsterminal.exe",),
    "windows terminal": ("windowsterminal.exe",),
    "powershell": ("powershell.exe", "pwsh.exe", "windowsterminal.exe"),
    "explorer": ("explorer.exe",),
    "file explorer": ("explorer.exe",),
    "settings": ("systemsettings.exe",),
    "calculator": ("calculatorapp.exe", "calc.exe"),
    "excel": ("excel.exe",),
    "word": ("winword.exe",),
    "powerpoint": ("powerpnt.exe",),
    "docker": ("docker desktop.exe",),
    "docker desktop": ("docker desktop.exe",),
    "bambu": ("bambu-studio.exe",),
    "bambu studio": ("bambu-studio.exe",),
    "snipping tool": ("snippingtool.exe",),
    "spotify": ("spotify.exe",),
    "slack": ("slack.exe",),
    "discord": ("discord.exe",),
}


def _resolve_target_app_status(
    goal: str,
    visible_windows: list[dict[str, Any]],
    foreground_desc: str,
) -> str | None:
    """For open/launch/switch goals (including punctuated/repeated voice transcripts), ground by process name."""
    # Normalize spoken punctuation ("Open, edge, open edge." -> "open edge open edge")
    cleaned = re.sub(r"[.,!?;:]+", " ", (goal or "").lower())
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if not cleaned:
        return None
    matches = list(
        re.finditer(
            r"\b(?:open|launch|start|switch\s+to|focus|go\s+to)\s+(?:the\s+)?([a-z0-9][a-z0-9 ._-]{1,36}?)(?=\s+(?:open|launch|start|switch\s+to|focus|go\s+to)\b|$)",
            cleaned,
        )
    )
    if not matches:
        return None
    # Use the final command clause when speech repeats ("open edge open edge")
    target = re.sub(r"\s+", " ", matches[-1].group(1)).strip()
    target = re.sub(r"^(?:a|an|the|my|new)\s+", "", target).strip()
    target = re.sub(r"\s+(?:browser|app|application|window|please)$", "", target).strip()
    if not target or len(target.split()) > 3 or any(
        bad in target for bad in ("taskbar", "window", "tab", "file", "folder", "link", "url", "page", "menu", "without", "click")
    ):
        return None

    alias_procs = _APP_PROCESS_ALIASES.get(target)
    compact_target = re.sub(r"[^a-z0-9]", "", target)
    matched: dict[str, Any] | None = None
    for w in visible_windows:
        proc = str(w.get("process_name") or "").strip().lower()
        proc_stem = re.sub(r"[^a-z0-9]", "", proc[:-4] if proc.endswith(".exe") else proc)
        title = str(w.get("title") or "").strip().lower()
        # Match by known process alias first, then process stem, then final app suffix in title (e.g. "... - Notepad")
        if alias_procs is not None:
            if proc in alias_procs:
                matched = w
                break
        else:
            if compact_target and (proc_stem == compact_target or compact_target in proc_stem):
                matched = w
                break
            title_tail = re.split(r"\s[-—–]\s", title)[-1] if title else ""
            if compact_target and compact_target in re.sub(r"[^a-z0-9]", "", title_tail):
                matched = w
                break

    if matched is not None:
        box = matched.get("box_norm") or [0, 0, 999, 999]
        cx = (int(box[0]) + int(box[2])) // 2
        cy = (int(box[1]) + int(box[3])) // 2
        proc_name = str(matched.get("process_name") or "")
        fg_head = (foreground_desc.split("|", 1)[0] or "").strip().lower()
        if fg_head == proc_name.lower():
            return f"TARGET_APP_STATUS: ALREADY_FOREGROUND ({proc_name} is focused -> emit done)"
        return (
            f"TARGET_APP_STATUS: OPEN -> click {proc_name} on monitor_id={matched.get('monitor_id')} "
            f"at exact center=({cx},{cy})"
        )

    if "start_menu_open=true" in (foreground_desc or "").lower():
        return (
            f"TARGET_APP_STATUS: NOT_OPEN (Start menu is open -> emit type_text text='{target}' with press_enter=true to launch)"
        )
    return (
        f"TARGET_APP_STATUS: NOT_OPEN ('{target}' is not in VISIBLE WINDOWS -> "
        "emit launch_app with the matching name from INSTALLED APPS, or press_key win if not listed; do NOT click another app)"
    )


def _build_json_vision_user_prompt(
    *,
    goal: str,
    monitor_id: str,
    monitors_summary: str,
    cursor_norm: tuple[int, int],
    foreground_desc: str,
    visible_windows: list[dict[str, Any]],
    ocr_words: list[dict[str, Any]],
    history_lines: list[str],
    installed_apps: list[str] | None = None,
    crop_norm_box: tuple[int, int, int, int] | None = None,
) -> str:
    """Dynamic per-step state prompt paired with static _VISION_SYSTEM_PROMPT for KV prompt caching."""
    win_lines: list[str] = []
    antigravity_boxes: list[tuple[int, int, int, int]] = []
    for w in visible_windows[:10]:
        box = w.get("box_norm") or [0, 0, 999, 999]
        cx = (int(box[0]) + int(box[2])) // 2
        cy = (int(box[1]) + int(box[3])) // 2
        cbox_str = f" canvas_box={w['canvas_box']}" if w.get("canvas_box") else ""
        win_lines.append(
            f"  - {w['process_name']} ({w['monitor_id']} center=({cx},{cy}) box={box}{cbox_str}): {w['title'][:52]}"
        )
        if (
            str(w.get("monitor_id") or "") == monitor_id
            and "antigravity" in str(w.get("process_name") or "").lower()
            and len(box) == 4
        ):
            antigravity_boxes.append((int(box[0]), int(box[1]), int(box[2]), int(box[3])))

    goal_low = goal.lower()
    goal_mentions_ag = ("antigravity" in goal_low) or ("visor" in goal_low)

    def _inside_antigravity(x: int, y: int) -> bool:
        if goal_mentions_ag or crop_norm_box is not None:
            return False
        for bx1, by1, bx2, by2 in antigravity_boxes:
            if bx1 <= x <= bx2 and by1 <= y <= by2:
                return True
        return False

    goal_tokens = {tok for tok in re.findall(r"[a-z0-9]{3,}", goal_low)}
    matched_ocr: list[dict[str, Any]] = []
    taskbar_ocr: list[dict[str, Any]] = []
    other_ocr: list[dict[str, Any]] = []
    for w in ocr_words:
        txt = str(w.get("text") or "").strip()
        if not txt or "cx_norm" not in w:
            continue
        wx = int(w.get("cx_norm", 0))
        wy = int(w.get("cy_norm", 0))
        low = txt.lower()
        if wy >= 950:
            taskbar_ocr.append(w)
        elif _inside_antigravity(wx, wy):
            continue
        elif any(tok in low or low in tok for tok in goal_tokens):
            matched_ocr.append(w)
        else:
            other_ocr.append(w)
    ordered_ocr = (matched_ocr[:18] + taskbar_ocr[:8] + other_ocr[:14])[:35]
    ocr_hints = [f"{w['text']}@({w['cx_norm']},{w['cy_norm']})" for w in ordered_ocr]
    lines = [
        f"GOAL: {goal}",
        f"ACTIVE MONITOR: {monitor_id} | ALL MONITORS: {monitors_summary}",
    ]
    app_status = _resolve_target_app_status(goal, visible_windows, foreground_desc)
    if app_status:
        lines.append(app_status)
    if crop_norm_box is not None:
        lines.append(
            f"ZOOM CROP ACTIVE: This image is a 1:1 crop of monitor region {list(crop_norm_box)}. "
            "Return (x, y) in 0..999 coordinates of THIS crop image (Visor maps back to exact monitor pixels)."
        )
    lines.extend(
        [
            f"CURSOR (0..999 on {monitor_id}): ({cursor_norm[0]}, {cursor_norm[1]})",
            f"FOREGROUND: {foreground_desc}",
            "VISIBLE WINDOWS:\n" + ("\n".join(win_lines) if win_lines else "  (none)"),
        ]
    )
    if installed_apps:
        lines.append("APPS (valid for launch_app):\n  " + ", ".join(installed_apps[:45]))
    if ocr_hints:
        lines.append("OCR:\n  " + ", ".join(ocr_hints))
    lines.append("RECENT STEPS:\n" + ("\n".join(history_lines[-5:]) if history_lines else "  (first step)"))
    return "\n".join(lines)


def _build_json_vision_prompt(
    *,
    goal: str,
    monitor_id: str,
    monitors_summary: str,
    cursor_norm: tuple[int, int],
    foreground_desc: str,
    visible_windows: list[dict[str, Any]],
    ocr_words: list[dict[str, Any]],
    history_lines: list[str],
    installed_apps: list[str] | None = None,
    crop_norm_box: tuple[int, int, int, int] | None = None,
) -> str:
    """Combined system+user vision prompt kept for backwards compatibility."""
    user_part = _build_json_vision_user_prompt(
        goal=goal,
        monitor_id=monitor_id,
        monitors_summary=monitors_summary,
        cursor_norm=cursor_norm,
        foreground_desc=foreground_desc,
        visible_windows=visible_windows,
        ocr_words=ocr_words,
        history_lines=history_lines,
        crop_norm_box=crop_norm_box,
    )
    return f"{_VISION_SYSTEM_PROMPT}\n\n{user_part}"


_SVG_ARTIST_SYSTEM_PROMPT: str = (
    'You are an expert minimalist SVG line-art artist. Keep internal thinking concise (< 100 words), '
    'then output ONLY a single compact <svg viewBox="0 0 100 100" stroke="black" fill="none">...</svg> '
    "(NO markdown fences, NO XML comments, NO explanation, NO fill/stroke attributes on child tags).\n"
    "Rules:\n"
    "- Draw ONLY features that genuinely belong to the requested subject (e.g. NEVER add whiskers or a giant nose to a plain smiley face; DO add ears/whiskers/tail for a cat, limbs/torso for a person, roof/door/windows for a house).\n"
    "- Use 5-14 clean, properly proportioned geometric elements (<circle>, <ellipse>, <polygon>, <rect>, <line>, <path>) centered inside 12..88 so parts connect cleanly.\n"
    "- Never draw a single empty silhouette or repeat identical circles in a row."
)


def compose_svg_drawing_local(
    routing: ModelRoutingConfig,
    subject: str,
    *,
    abort_event: threading.Event | None = None,
    timeout_s: float = 25.0,
) -> tuple[str, float, str | None]:
    """Use the already-warm local Gemma 4 model in focused thinking mode to compose clean SVG line art.

    Returns (svg_text, compose_ms, error_or_none). Runs 100% locally on loopback Ollama with
    zero model swaps and instant abort_event cancellation.
    """
    t0 = time.perf_counter_ns()
    endpoint = resolve_ollama_base_url(routing.custom_base_url)
    model = (routing.fast_action_model or "").strip()
    if not model or model.lower().startswith("gemini-"):
        detected = detect_ollama_vision_models(endpoint)
        model = detected[0] if detected else "gemma4:latest"
    try:
        client = _get_http_client(endpoint)
        content_chunks: list[str] = []
        think_chunks: list[str] = []
        with client.stream(
            "POST",
            f"{endpoint}/api/chat",
            json={
                "model": model,
                "stream": True,
                "think": True,
                "keep_alive": "60m",
                "options": {
                    "temperature": 0.2,
                    "num_predict": 1400,
                    "num_ctx": _OLLAMA_LOCAL_NUM_CTX,
                },
                "messages": [
                    {"role": "system", "content": _SVG_ARTIST_SYSTEM_PROMPT},
                    {"role": "user", "content": f"Draw {subject.strip()} as clean minimalist SVG line art."},
                ],
            },
            timeout=timeout_s,
        ) as resp:
            if resp.status_code != 200:
                body = resp.read().decode("utf-8", errors="replace")[:160]
                return "", round((time.perf_counter_ns() - t0) / 1e6, 1), f"Ollama HTTP {resp.status_code}: {body}"
            for line in resp.iter_lines():
                if abort_event is not None and abort_event.is_set():
                    return "", round((time.perf_counter_ns() - t0) / 1e6, 1), "Aborted by user."
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except Exception:
                    continue
                msg = obj.get("message") or {}
                if msg.get("content"):
                    content_chunks.append(str(msg["content"]))
                if msg.get("thinking"):
                    think_chunks.append(str(msg["thinking"]))
                if obj.get("done"):
                    break
        compose_ms = round((time.perf_counter_ns() - t0) / 1e6, 1)
        with _PREWARM_LOCK:
            _PREWARMED_AT[(endpoint, model)] = time.monotonic()
        raw_content = "".join(content_chunks).strip()
        raw_think = "".join(think_chunks).strip()
        svg_src = raw_content if "<svg" in raw_content.lower() else raw_think
        if "<svg" not in svg_src.lower():
            return "", compose_ms, f"Local SVG artist returned no <svg> tag: {(raw_content or raw_think)[:140]}"
        return svg_src, compose_ms, None
    except Exception as exc:
        return "", round((time.perf_counter_ns() - t0) / 1e6, 1), f"SVG compose error: {exc}"


class VisionActionBackendClient:
    """Real multi-provider multimodal action planner (Gemini, Vertex, SOVRGN, Ollama, OpenAI-compat)."""

    def __init__(self) -> None:
        self._genai_lock = threading.Lock()
        self._genai_clients: dict[tuple[str, str, str, str], Any] = {}

    def _get_genai_client(self, routing: ModelRoutingConfig) -> tuple[Any | None, str | None]:
        from google import genai

        if routing.provider == BackendProvider.GEMINI_VERTEX:
            project = os.environ.get(routing.vertex_project_env) or ""
            if not project:
                return None, f"Env {routing.vertex_project_env} not set for Vertex AI."
            cache_key = ("vertex", project, routing.vertex_location, "")
            with self._genai_lock:
                client = self._genai_clients.get(cache_key)
                if client is None:
                    client = genai.Client(vertexai=True, project=project, location=routing.vertex_location)
                    self._genai_clients[cache_key] = client
            return client, None

        api_key = os.environ.get(routing.api_key_env) or ""
        if not api_key:
            return None, f"Env {routing.api_key_env} not set for Gemini Direct."
        cache_key = ("direct", "", "", str(hash(api_key)))
        with self._genai_lock:
            client = self._genai_clients.get(cache_key)
            if client is None:
                client = genai.Client(api_key=api_key)
                self._genai_clients[cache_key] = client
        return client, None

    def plan_next_step(
        self,
        *,
        routing: ModelRoutingConfig,
        goal: str,
        monitor_id: str,
        monitors_summary: str,
        cursor_norm: tuple[int, int],
        foreground_desc: str,
        image_bytes: bytes,
        mime_type: str = "image/jpeg",
        visible_windows: list[dict[str, Any]] | None = None,
        ocr_words: list[dict[str, Any]] | None = None,
        history_lines: list[str] | None = None,
        installed_apps: list[str] | None = None,
        previous_interaction_id: str | None = None,
        pending_function_results: list[dict[str, Any]] | None = None,
        crop_norm_box: tuple[int, int, int, int] | None = None,
        use_precision_tier: bool = False,
        timeout_s: float = 25.0,
        abort_event: threading.Event | None = None,
    ) -> AgentStepPlan:
        if routing.provider in (BackendProvider.GEMINI_DIRECT, BackendProvider.GEMINI_VERTEX):
            if not routing.allow_cloud_escalation:
                return AgentStepPlan(
                    model_used=routing.fast_action_model,
                    provider_used=routing.provider.value,
                    error="Gate 2 (Member Control): cloud escalation is OFF. Enable explicitly or use local_ollama.",
                )
            return self._call_gemini_interactions(
                routing=routing,
                goal=goal,
                monitor_id=monitor_id,
                monitors_summary=monitors_summary,
                cursor_norm=cursor_norm,
                foreground_desc=foreground_desc,
                image_bytes=image_bytes,
                mime_type=mime_type,
                visible_windows=visible_windows or [],
                ocr_words=ocr_words or [],
                history_lines=history_lines or [],
                installed_apps=installed_apps or [],
                previous_interaction_id=previous_interaction_id,
                pending_function_results=pending_function_results or [],
                crop_norm_box=crop_norm_box,
                use_precision_tier=use_precision_tier,
                timeout_s=timeout_s,
            )
        if routing.provider == BackendProvider.LOCAL_OLLAMA:
            return self._call_local_ollama(
                routing=routing,
                goal=goal,
                monitor_id=monitor_id,
                monitors_summary=monitors_summary,
                cursor_norm=cursor_norm,
                foreground_desc=foreground_desc,
                image_bytes=image_bytes,
                visible_windows=visible_windows or [],
                ocr_words=ocr_words or [],
                history_lines=history_lines or [],
                installed_apps=installed_apps or [],
                crop_norm_box=crop_norm_box,
                timeout_s=timeout_s,
                abort_event=abort_event,
            )
        if (
            routing.provider != BackendProvider.LOCAL_OLLAMA
            and not _is_loopback_url(routing.custom_base_url or "")
            and not routing.allow_cloud_escalation
        ):
            return AgentStepPlan(
                model_used=routing.fast_action_model,
                provider_used=routing.provider.value,
                error="Gate 2 (Member Control): outbound cloud endpoint blocked while cloud escalation is OFF.",
            )
        return self._call_openai_compat(
            routing=routing,
            goal=goal,
            monitor_id=monitor_id,
            monitors_summary=monitors_summary,
            cursor_norm=cursor_norm,
            foreground_desc=foreground_desc,
            image_bytes=image_bytes,
            mime_type=mime_type,
            visible_windows=visible_windows or [],
            ocr_words=ocr_words or [],
            history_lines=history_lines or [],
            installed_apps=installed_apps or [],
            crop_norm_box=crop_norm_box,
            timeout_s=timeout_s,
        )

    def _call_gemini_interactions(
        self,
        *,
        routing: ModelRoutingConfig,
        goal: str,
        monitor_id: str,
        monitors_summary: str,
        cursor_norm: tuple[int, int],
        foreground_desc: str,
        image_bytes: bytes,
        mime_type: str,
        visible_windows: list[dict[str, Any]],
        ocr_words: list[dict[str, Any]],
        history_lines: list[str],
        installed_apps: list[str],
        previous_interaction_id: str | None,
        pending_function_results: list[dict[str, Any]],
        crop_norm_box: tuple[int, int, int, int] | None,
        use_precision_tier: bool,
        timeout_s: float = 25.0,
    ) -> AgentStepPlan:
        t0 = time.perf_counter_ns()
        model = routing.precision_action_model if use_precision_tier else routing.fast_action_model
        # Guard model-supported thinking levels: gemini-helium/4-hydrogen/3.8-flash reject or hang on "minimal"
        raw_thinking = routing.precision_thinking_level if use_precision_tier else routing.fast_thinking_level
        model_low = (model or "").lower()
        if raw_thinking == "minimal" and not any(tok in model_low for tok in ("flash-lite", "3.5-flash-lite", "3.1-flash-lite")):
            thinking = "low"
        else:
            thinking = raw_thinking
        spec = GEMINI_MODEL_CATALOG.get(model)
        use_native_cu = bool(spec.supports_computer_use) if spec is not None else ("3.1-flash-lite" not in model_low)
        resolution = routing.high_res_crop_resolution if crop_norm_box else routing.default_media_resolution
        try:
            client, cred_err = self._get_genai_client(routing)
            if client is None:
                return AgentStepPlan(
                    error=cred_err or "Gemini client unavailable.",
                    model_used=model,
                    provider_used=routing.provider.value,
                )

            b64 = base64.b64encode(image_bytes).decode("ascii")
            win_str = "; ".join(
                f"{w['process_name']}({w.get('monitor_id','')}):{w['title'][:40]}"
                for w in visible_windows[:12]
            )
            apps_str = ", ".join(installed_apps[:55]) if installed_apps else "(none)"
            crop_note = (
                f"Viewing 1:1 zoomed crop covering monitor box {list(crop_norm_box)}; return coordinates in 0..999 of this crop image."
                if crop_norm_box
                else ""
            )
            tools = build_desktop_custom_tools(include_computer_use=use_native_cu) + [
                {
                    "type": "function",
                    "name": "switch_monitor",
                    "description": "Switch observation and input target to another monitor (e.g. DISPLAY1 or DISPLAY2).",
                    "parameters": {
                        "type": "object",
                        "properties": {"monitor_id": {"type": "string"}, "intent": {"type": "string"}},
                        "required": ["monitor_id"],
                    },
                }
            ]

            system_instruction = (
                "You are .HMAN Desktop Hands — the member's intelligent native Windows desktop assistant. "
                "Reason visually from the live screenshot, OPEN WINDOWS, and INSTALLED APPS. "
                "When the user asks to open/launch an app (even by informal name like 'bambu lab' for 'Bambu Studio' "
                "or 'my 3D slicer'), match it intelligently against INSTALLED APPS and call launch_app(app_name=...). "
                "For multi-step UI tasks, click/type/scroll/hotkey using normalized 0..999 coordinates. "
                "Never bypass UAC, Bitdefender, Windows Security, or password managers; call yield_to_user instead. "
                "Always verify focus before typing, re-observe before submitting consequential actions, and call done() once visibly achieved."
            )
            # Stateless store=False keeps desktop frames off Google retention AND unlocks ~4x faster priority latency
            prompt_text = (
                f"Goal: {goal}\n"
                f"Active monitor: {monitor_id} (all: {monitors_summary}) | Cursor: ({cursor_norm[0]},{cursor_norm[1]})\n"
                + (f"{crop_note}\n" if crop_note else "")
                + f"Foreground: {foreground_desc}\n"
                + f"Open windows: {win_str or 'none'}\n"
                + f"INSTALLED APPS (exact names for launch_app): {apps_str}\n"
                + ("Recent steps:\n" + "\n".join(history_lines[-6:]) + "\n" if history_lines else "")
                + "Execute the single best next desktop action using a tool call, or call done() if the goal is already visibly achieved."
            )
            kwargs: dict[str, Any] = {
                "model": model,
                "tools": tools,
                "system_instruction": system_instruction,
                "generation_config": {"thinking_level": thinking},
                "store": False,
                "timeout": timeout_s,
                "input": [
                    {"type": "text", "text": prompt_text},
                    {
                        "type": "image",
                        "mime_type": mime_type,
                        "data": b64,
                        "resolution": resolution,
                    },
                ],
            }
            if routing.priority_tier:
                kwargs["service_tier"] = "priority"

            interaction = client.interactions.create(**kwargs)
            infer_ms = round((time.perf_counter_ns() - t0) / 1e6, 2)

            proposals: list[AgentProposal] = []
            text_parts: list[str] = []
            steps = getattr(interaction, "steps", None) or getattr(interaction, "outputs", None) or []
            for item in steps:
                itype = getattr(item, "type", None) or (item.get("type") if isinstance(item, dict) else "")
                if itype == "function_call":
                    fname = getattr(item, "name", None) or (item.get("name") if isinstance(item, dict) else "")
                    fargs = getattr(item, "arguments", None) or (item.get("arguments") if isinstance(item, dict) else {}) or {}
                    fid = (
                        getattr(item, "id", None)
                        or getattr(item, "call_id", None)
                        or (item.get("id") or item.get("call_id") if isinstance(item, dict) else None)
                    )
                    proposals.append(
                        translate_computer_use_call(
                            str(fname),
                            dict(fargs) if isinstance(fargs, dict) else {},
                            default_monitor_id=monitor_id,
                            call_id=str(fid) if fid else None,
                        )
                    )
                elif itype == "model_output":
                    content_blocks = getattr(item, "content", None) or (
                        item.get("content") if isinstance(item, dict) else []
                    ) or []
                    for blk in content_blocks:
                        btype = getattr(blk, "type", None) or (blk.get("type") if isinstance(blk, dict) else "")
                        if btype == "text":
                            txt = getattr(blk, "text", None) or (blk.get("text") if isinstance(blk, dict) else "")
                            if txt:
                                text_parts.append(str(txt))
                elif itype == "text":
                    txt = getattr(item, "text", None) or (item.get("text") if isinstance(item, dict) else "")
                    if txt:
                        text_parts.append(str(txt))

            summary = " ".join(text_parts).strip()
            if not summary:
                summary = str(getattr(interaction, "output_text", None) or "").strip()
            done = len(proposals) == 0
            if done:
                proposals.append(
                    AgentProposal(
                        control="done",
                        message=summary or "Model reported task complete.",
                        monitor_id=monitor_id,
                    )
                )
            return AgentStepPlan(
                proposals=proposals,
                thought_summary=summary or (proposals[0].message if proposals else ""),
                infer_ms=infer_ms,
                model_used=model,
                provider_used=routing.provider.value,
                done=done,
                interaction_id=str(getattr(interaction, "id", "") or "") or None,
                raw_text=summary,
            )
        except Exception as exc:
            return AgentStepPlan(
                infer_ms=round((time.perf_counter_ns() - t0) / 1e6, 2),
                model_used=model,
                provider_used=routing.provider.value,
                error=f"{type(exc).__name__}: {exc}",
            )

    def _call_local_ollama(
        self,
        *,
        routing: ModelRoutingConfig,
        goal: str,
        monitor_id: str,
        monitors_summary: str,
        cursor_norm: tuple[int, int],
        foreground_desc: str,
        image_bytes: bytes,
        visible_windows: list[dict[str, Any]],
        ocr_words: list[dict[str, Any]],
        history_lines: list[str],
        installed_apps: list[str] | None = None,
        crop_norm_box: tuple[int, int, int, int] | None = None,
        timeout_s: float = 25.0,
        abort_event: threading.Event | None = None,
    ) -> AgentStepPlan:
        t0 = time.perf_counter_ns()
        endpoint = resolve_ollama_base_url(routing.custom_base_url)
        model = (routing.fast_action_model or "").strip()
        if not model or model.lower().startswith("gemini-"):
            detected = detect_ollama_vision_models(endpoint)
            if detected:
                model = detected[0]
        user_prompt = _build_json_vision_user_prompt(
            goal=goal,
            monitor_id=monitor_id,
            monitors_summary=monitors_summary,
            cursor_norm=cursor_norm,
            foreground_desc=foreground_desc,
            visible_windows=visible_windows,
            ocr_words=ocr_words,
            history_lines=history_lines,
            installed_apps=installed_apps,
            crop_norm_box=crop_norm_box,
        )
        b64 = base64.b64encode(image_bytes).decode("ascii")
        warm = _is_recently_warm_local(endpoint, model) or is_ollama_model_loaded(endpoint, model)
        eff_timeout = 18.0 if warm else max(float(timeout_s), 65.0)
        try:
            client = _get_http_client(endpoint)
            chunks: list[str] = []
            req_payload: dict[str, Any] = {
                "model": model,
                "format": "json",
                "stream": True,
                "think": False,
                "keep_alive": "60m",
                "options": {
                    "temperature": 0.0,
                    "top_k": 1,
                    "num_predict": 240,
                    "num_ctx": _OLLAMA_LOCAL_NUM_CTX,
                },
                "messages": [
                    {"role": "system", "content": _VISION_SYSTEM_PROMPT},
                    {"role": "user", "content": user_prompt, "images": [b64]},
                ],
            }
            with client.stream(
                "POST",
                f"{endpoint}/api/chat",
                json=req_payload,
                timeout=eff_timeout,
            ) as resp:
                if resp.status_code != 200:
                    err_body = resp.read().decode("utf-8", errors="replace")[:200]
                    return AgentStepPlan(
                        infer_ms=round((time.perf_counter_ns() - t0) / 1e6, 2),
                        model_used=model,
                        provider_used="local_ollama",
                        error=f"Ollama HTTP {resp.status_code}: {err_body}",
                    )
                for line in resp.iter_lines():
                    if abort_event is not None and abort_event.is_set():
                        # Closing the stream cancels Ollama server-side generation immediately!
                        return AgentStepPlan(
                            infer_ms=round((time.perf_counter_ns() - t0) / 1e6, 2),
                            model_used=model,
                            provider_used="local_ollama",
                            error="Aborted by user.",
                        )
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                    except Exception:
                        continue
                    piece = str((obj.get("message") or {}).get("content") or "")
                    if piece:
                        chunks.append(piece)
                    if obj.get("done"):
                        break
            infer_ms = round((time.perf_counter_ns() - t0) / 1e6, 2)
            with _PREWARM_LOCK:
                _PREWARMED_AT[(endpoint, model)] = time.monotonic()
            raw = "".join(chunks).strip()
            parsed = _extract_json_object(raw)
            if not parsed:
                return AgentStepPlan(
                    infer_ms=infer_ms,
                    model_used=model,
                    provider_used="local_ollama",
                    raw_text=raw,
                    error=f"Local model returned non-JSON: {raw[:160]}",
                )
            action_name = str(parsed.get("action") or parsed.get("kind") or "yield_to_user")
            proposal = translate_computer_use_call(action_name, parsed, default_monitor_id=monitor_id)
            return AgentStepPlan(
                proposals=[proposal],
                thought_summary=proposal.message,
                infer_ms=infer_ms,
                model_used=model,
                provider_used="local_ollama",
                done=(proposal.control == "done"),
                raw_text=raw,
            )
        except Exception as exc:
            return AgentStepPlan(
                infer_ms=round((time.perf_counter_ns() - t0) / 1e6, 2),
                model_used=model,
                provider_used="local_ollama",
                error=f"Ollama error: {exc}",
            )

    def _call_openai_compat(
        self,
        *,
        routing: ModelRoutingConfig,
        goal: str,
        monitor_id: str,
        monitors_summary: str,
        cursor_norm: tuple[int, int],
        foreground_desc: str,
        image_bytes: bytes,
        mime_type: str,
        visible_windows: list[dict[str, Any]],
        ocr_words: list[dict[str, Any]],
        history_lines: list[str],
        installed_apps: list[str] | None = None,
        crop_norm_box: tuple[int, int, int, int] | None = None,
        timeout_s: float = 25.0,
    ) -> AgentStepPlan:
        t0 = time.perf_counter_ns()
        if routing.provider == BackendProvider.SOVRGN_GATEWAY:
            base = (routing.custom_base_url or "https://api.sovrgn.ai/v1").rstrip("/")
            api_key = os.environ.get("SOVRGN_API_KEY", "")
        else:
            base = (routing.custom_base_url or "http://127.0.0.1:11434/v1").rstrip("/")
            api_key = os.environ.get(routing.api_key_env, "")
        url = base if base.endswith("/chat/completions") else f"{base}/chat/completions"
        model = routing.fast_action_model
        user_prompt = _build_json_vision_user_prompt(
            goal=goal,
            monitor_id=monitor_id,
            monitors_summary=monitors_summary,
            cursor_norm=cursor_norm,
            foreground_desc=foreground_desc,
            visible_windows=visible_windows,
            ocr_words=ocr_words,
            history_lines=history_lines,
            installed_apps=installed_apps,
            crop_norm_box=crop_norm_box,
        )
        b64 = base64.b64encode(image_bytes).decode("ascii")
        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        try:
            client = _get_http_client(url)
            resp = client.post(
                url,
                headers=headers,
                json={
                    "model": model,
                    "temperature": 0.0,
                    "max_tokens": 200,
                    "messages": [
                        {"role": "system", "content": _VISION_SYSTEM_PROMPT},
                        {
                            "role": "user",
                            "content": [
                                {"type": "text", "text": user_prompt},
                                {"type": "image_url", "image_url": {"url": f"data:{mime_type};base64,{b64}"}},
                            ],
                        },
                    ],
                },
                timeout=timeout_s,
            )
            infer_ms = round((time.perf_counter_ns() - t0) / 1e6, 2)
            if resp.status_code != 200:
                return AgentStepPlan(
                    infer_ms=infer_ms,
                    model_used=model,
                    provider_used=routing.provider.value,
                    error=f"Endpoint HTTP {resp.status_code}: {resp.text[:200]}",
                )
            data = resp.json()
            raw = str((((data.get("choices") or [{}])[0]).get("message") or {}).get("content") or "").strip()
            parsed = _extract_json_object(raw)
            if not parsed:
                return AgentStepPlan(
                    infer_ms=infer_ms,
                    model_used=model,
                    provider_used=routing.provider.value,
                    raw_text=raw,
                    error=f"Model returned non-JSON: {raw[:160]}",
                )
            action_name = str(parsed.get("action") or parsed.get("kind") or "yield_to_user")
            proposal = translate_computer_use_call(action_name, parsed, default_monitor_id=monitor_id)
            return AgentStepPlan(
                proposals=[proposal],
                thought_summary=proposal.message,
                infer_ms=infer_ms,
                model_used=model,
                provider_used=routing.provider.value,
                done=(proposal.control == "done"),
                raw_text=raw,
            )
        except Exception as exc:
            return AgentStepPlan(
                infer_ms=round((time.perf_counter_ns() - t0) / 1e6, 2),
                model_used=model,
                provider_used=routing.provider.value,
                error=f"Backend error: {exc}",
            )
