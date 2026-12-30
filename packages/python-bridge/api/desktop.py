"""HTTP endpoints for the .HMAN Desktop Hands extension (`/api/desktop/*`).

Security & Five-Gate invariants:
- Mounted under `/api/desktop/*`, so `_AUTH_TOKEN` bearer middleware & CORS allow-list
  in `api/server.py` automatically protect every single route.
- Lazy-initialized so non-Windows / headless CI environments keep importing cleanly.
- Gate 1 (Light Bulb Moment): boots in `dry_run`; deliberate task & voice calls ping Gate 1.
- Gate 2 (Member Control): local-only Ollama + local Whisper default; cloud escalation OFF
  unless member explicitly opts in via `/api/desktop/mode` or `/api/desktop/backend`.
- Gate 5 (Voice-Bound): `/api/desktop/voice/command` runs `.HMAN` Resemblyzer verification
  BEFORE transcription and drops unenrolled speakers silently with zero transcript stored.
"""

from __future__ import annotations

import platform
import threading
from typing import Any, Callable, Optional

from fastapi import APIRouter, File, Form, HTTPException, UploadFile
from pydantic import BaseModel, Field


router = APIRouter(prefix="/api/desktop", tags=["desktop-hands"])

_service_lock = threading.Lock()
_service: Any = None
_init_error: Optional[str] = None

# Dependency hooks wired by api/server.py at mount time (avoids circular imports)
_gate1_ping_cb: Optional[Callable[[str], None]] = None
_gate5_status_cb: Optional[Callable[[], dict[str, Any]]] = None
_gate5_verify_cb: Optional[Callable[[Any], dict[str, Any]]] = None
_decode_audio_cb: Optional[Callable[[UploadFile], Any]] = None
_receptivity_cb: Optional[Callable[[], dict[str, Any]]] = None


def configure_hman_hooks(
    *,
    on_gate1_ping: Optional[Callable[[str], None]] = None,
    get_gate5_status: Optional[Callable[[], dict[str, Any]]] = None,
    verify_gate5_audio: Optional[Callable[[Any], dict[str, Any]]] = None,
    decode_audio: Optional[Callable[[UploadFile], Any]] = None,
    get_receptivity_status: Optional[Callable[[], dict[str, Any]]] = None,
) -> None:
    global _gate1_ping_cb, _gate5_status_cb, _gate5_verify_cb, _decode_audio_cb, _receptivity_cb
    _gate1_ping_cb = on_gate1_ping
    _gate5_status_cb = get_gate5_status
    _gate5_verify_cb = verify_gate5_audio
    _decode_audio_cb = decode_audio
    _receptivity_cb = get_receptivity_status


def set_service_for_testing(svc: Any) -> None:
    """Inject a test DesktopHandsService instance (used by unit tests)."""
    global _service, _init_error
    with _service_lock:
        _service = svc
        _init_error = None


def shutdown_desktop_hands() -> None:
    global _service
    with _service_lock:
        svc = _service
        _service = None
    if svc is not None:
        try:
            svc.shutdown()
        except Exception:
            pass


def get_service() -> Any:
    global _service, _init_error
    with _service_lock:
        if _service is not None:
            return _service
        if platform.system() != "Windows":
            raise HTTPException(
                status_code=501,
                detail="Desktop Hands requires Windows (Win32 capture/input).",
            )
        try:
            from desktop_hands.service import DesktopHandsService

            _service = DesktopHandsService(
                enable_input_monitor=True,
                auto_select_local_ollama=True,
                prewarm_ocr=True,
                on_gate1_ping=_gate1_ping_cb,
                get_gate5_status=_gate5_status_cb,
                get_receptivity_status=_receptivity_cb,
            )
            _init_error = None
            return _service
        except Exception as exc:
            _init_error = f"{type(exc).__name__}: {exc}"
            raise HTTPException(
                status_code=503,
                detail=f"Desktop Hands unavailable: {_init_error}",
            ) from exc


# ── Wire Schemas ────────────────────────────────────────────────────


class ObserveIn(BaseModel):
    monitor_id: Optional[str] = None
    target_width: int = Field(default=1280, ge=640, le=2560)
    quality: int = Field(default=72, ge=40, le=95)
    crop_x_norm: Optional[int] = Field(default=None, ge=0, le=999)
    crop_y_norm: Optional[int] = Field(default=None, ge=0, le=999)
    crop_width_px: int = Field(default=640, ge=128, le=1920)
    crop_height_px: int = Field(default=640, ge=128, le=1440)
    force_fresh: bool = False
    include_uia_focus: bool = False
    include_ocr: bool = False
    include_windows: bool = False


class OcrIn(BaseModel):
    monitor_id: Optional[str] = None
    crop_x_norm: Optional[int] = Field(default=None, ge=0, le=999)
    crop_y_norm: Optional[int] = Field(default=None, ge=0, le=999)
    crop_width_px: int = Field(default=640, ge=128, le=1920)
    crop_height_px: int = Field(default=640, ge=128, le=1440)


class AnnotateIn(BaseModel):
    clear: bool = False
    monitor_id: Optional[str] = None
    label: str = ""
    box_norm: Optional[list[int]] = None
    point_norm: Optional[list[int]] = None
    arrow_from_norm: Optional[list[int]] = None
    color: str = "#22d3ee"
    ttl_seconds: float = 12.0


class ActIn(BaseModel):
    action: dict[str, Any]


class TaskRunIn(BaseModel):
    goal: str
    monitor_id: Optional[str] = None
    source_modality: str = "typed"
    max_steps: int = Field(default=12, ge=1, le=25)


class TaskControlIn(BaseModel):
    op: str = Field(pattern="^(pause|resume|stop|complete|status)$")
    task_id: Optional[str] = None
    reason: Optional[str] = None


class ModeIn(BaseModel):
    armed_mode: Optional[str] = None
    overlay_enabled: Optional[bool] = None
    allow_cloud_escalation: Optional[bool] = None
    resume_active_task: bool = False


class ConfirmIn(BaseModel):
    approved: bool


class StopIn(BaseModel):
    reason: str = "Member stopped Desktop Hands"


class BackendIn(BaseModel):
    provider: Optional[str] = None
    allow_cloud_escalation: Optional[bool] = None
    fast_action_model: Optional[str] = None
    precision_action_model: Optional[str] = None
    voice_live_model: Optional[str] = None
    custom_base_url: Optional[str] = None
    priority_tier: Optional[bool] = None


class LiveStartIn(BaseModel):
    model: Optional[str] = None
    share_screen: bool = False
    monitor_id: Optional[str] = None
    voice_name: str = "Fola"


class LiveControlIn(BaseModel):
    muted: Optional[bool] = None
    share_screen: Optional[bool] = None
    monitor_id: Optional[str] = None


# ── Routes ──────────────────────────────────────────────────────────


@router.get("/state")
def desktop_state() -> dict[str, Any]:
    return get_service().get_state()


@router.get("/debug")
def desktop_debug() -> dict[str, Any]:
    return get_service().get_debug_snapshot()


@router.post("/observe")
def desktop_observe(body: ObserveIn) -> dict[str, Any]:
    return get_service().observe(body.model_dump(exclude_none=True))


@router.post("/ocr")
def desktop_ocr(body: OcrIn) -> dict[str, Any]:
    return get_service().ocr(body.model_dump(exclude_none=True))


@router.post("/annotate")
def desktop_annotate(body: AnnotateIn) -> dict[str, Any]:
    return get_service().annotate(body.model_dump(exclude_none=True))


@router.post("/act")
def desktop_act(body: ActIn) -> dict[str, Any]:
    try:
        return get_service().act({"action": body.action})
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/tasks/run")
def desktop_task_run(body: TaskRunIn) -> dict[str, Any]:
    try:
        svc = get_service()
        started = svc.run_agent_task(body.model_dump(exclude_none=True))
        return {"started": started, "state": svc.get_state()}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/tasks/control")
def desktop_task_control(body: TaskControlIn) -> dict[str, Any]:
    svc = get_service()
    outcome = svc.agent_control(body.model_dump(exclude_none=True))
    return {"outcome": outcome, "state": svc.get_state()}


@router.post("/mode")
def desktop_mode(body: ModeIn) -> dict[str, Any]:
    try:
        svc = get_service()
        outcome = svc.set_mode(body.model_dump(exclude_none=True))
        return {"outcome": outcome, "state": svc.get_state()}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/confirmations/{confirmation_id}")
def desktop_resolve_confirmation(confirmation_id: str, body: ConfirmIn) -> dict[str, Any]:
    svc = get_service()
    outcome = svc.resolve_confirmation(
        {"confirmation_id": confirmation_id, "approved": body.approved}
    )
    return {"outcome": outcome, "state": svc.get_state()}


@router.post("/stop")
def desktop_stop(body: StopIn | None = None) -> dict[str, Any]:
    svc = get_service()
    stop_info = svc.stop_and_release(reason=(body.reason if body else "Member stopped Desktop Hands"))
    return {"stop": stop_info, "state": svc.get_state()}


@router.post("/voice/command")
async def desktop_voice_command(
    audio: UploadFile = File(...),
    monitor_id: Optional[str] = Form(default=None),
    dispatch: bool = Form(default=True),
) -> dict[str, Any]:
    """Gate 5 voice-bound desktop command: verify member voice BEFORE transcription."""
    if _decode_audio_cb is None:
        raise HTTPException(status_code=503, detail="Audio decoder not wired")
    svc = get_service()
    audio_np = _decode_audio_cb(audio)
    result = svc.process_voice_command_audio(
        audio_np,
        gate5_check=_gate5_verify_cb,
        dispatch=dispatch,
        monitor_id=monitor_id,
    )
    return {"voice_command": result, "state": svc.get_state()}


@router.post("/backend")
def desktop_backend(body: BackendIn) -> dict[str, Any]:
    try:
        svc = get_service()
        outcome = svc.update_backend(body.model_dump(exclude_none=True))
        return {"outcome": outcome, "state": svc.get_state()}
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/ollama/start")
def desktop_start_ollama() -> dict[str, Any]:
    svc = get_service()
    outcome = svc.start_ollama({})
    return {"outcome": outcome, "state": svc.get_state()}


@router.post("/live/start")
def desktop_live_start(body: LiveStartIn) -> dict[str, Any]:
    svc = get_service()
    if not svc.config.models.allow_cloud_escalation:
        raise HTTPException(
            status_code=403,
            detail="Gate 2 (Member Control): enable Cloud Escalation explicitly before starting Gemini Live.",
        )
    live = svc.live_voice.start(
        model=body.model,
        share_screen=body.share_screen,
        monitor_id=body.monitor_id,
        voice_name=body.voice_name,
    )
    return {"live_voice": live, "state": svc.get_state()}


@router.post("/live/stop")
def desktop_live_stop() -> dict[str, Any]:
    svc = get_service()
    live = svc.live_voice.stop()
    return {"live_voice": live, "state": svc.get_state()}


@router.post("/live/control")
def desktop_live_control(body: LiveControlIn) -> dict[str, Any]:
    svc = get_service()
    if body.muted is not None:
        svc.live_voice.set_muted(body.muted)
    if body.share_screen is not None:
        svc.live_voice.set_share_screen(body.share_screen, monitor_id=body.monitor_id)
    return {"live_voice": svc.live_voice.get_status(), "state": svc.get_state()}
