"""Configuration models for Visor-Win backends, latency targets, and safety posture."""

from __future__ import annotations

from enum import Enum
import os
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field


def resolve_hman_data_dir() -> Path:
    """Honor HMAN_DATA_DIR or fall back to ~/.hman (Gate 2: Member Control)."""
    raw = os.environ.get("HMAN_DATA_DIR", "").strip()
    return Path(raw).expanduser().resolve() if raw else (Path.home() / ".hman")


def load_visor_dotenv(
    workspace_root: Path | None = None,
    *,
    include_host_fallback: bool = False,
) -> list[str]:
    """Load non-empty KEY=VALUE entries from local gitignored .env without overwriting env vars.

    Never returns or logs secret values — returns only the loaded variable names.
    When `workspace_root` is provided with `include_host_fallback=False` (e.g. tmp_path in tests),
    only that directory's `.env` is inspected so unit tests stay hermetically isolated.
    """
    base = Path(workspace_root) if workspace_root is not None else (resolve_hman_data_dir() / "desktop_hands")
    candidates = [base / ".env"]
    if include_host_fallback:
        candidates.append(Path(r"D:\visor-win\.env"))
    loaded: list[str] = []
    for env_path in candidates:
        try:
            if not env_path.is_file():
                continue
            for raw_line in env_path.read_text(encoding="utf-8", errors="ignore").splitlines():
                line = raw_line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, val = line.split("=", 1)
                key = key.strip()
                val = val.strip().strip('"').strip("'")
                if not key or not val:
                    continue
                if not os.environ.get(key):
                    os.environ[key] = val
                    loaded.append(key)
        except Exception:
            pass
    return loaded


class BackendProvider(str, Enum):
    GEMINI_DIRECT = "gemini_direct"
    GEMINI_VERTEX = "gemini_vertex"
    SOVRGN_GATEWAY = "sovrgn_gateway"
    OPENAI_COMPAT = "openai_compat"
    LOCAL_OLLAMA = "local_ollama"


class LatencyTargetsMs(BaseModel):
    """Explicit latency budgets matching the five defined measurement boundaries."""

    l1_interrupt_stop_p95_ms: float = Field(default=15.0, gt=0)
    l2_voice_ttfa_p50_ms: float = Field(default=600.0, gt=0)
    l2_voice_ttfa_p95_ms: float = Field(default=1000.0, gt=0)
    l3_local_overhead_p95_ms: float = Field(default=60.0, gt=0)
    l4_single_step_p50_ms: float = Field(default=1000.0, gt=0)
    l5_microbatch_per_action_ms: float = Field(default=300.0, gt=0)


class ModelRoutingConfig(BaseModel):
    """Configurable model routing — Gate 2 sovereign local-first default."""

    provider: BackendProvider = BackendProvider.LOCAL_OLLAMA
    allow_cloud_escalation: bool = False  # Gate 2: MUST be explicitly opted-in by member
    voice_live_model: str = "gemini-live-1"
    voice_thinking_level: Literal["minimal", "low", "medium", "high"] = "minimal"
    fast_action_model: str = "gemma4:latest"
    fast_thinking_level: Literal["minimal", "low", "medium", "high"] = "minimal"
    precision_action_model: str = "gemini-helium"
    precision_thinking_level: Literal["low", "medium", "high", "xhigh"] = "low"
    escalation_planner_model: str = "gemini-4-neon"
    decision_gate_model: str = "gemini-decision-2"
    fallback_stt_model: str = "gemini-transcribe-live-1"
    vertex_location: str = "australia-southeast1"
    vertex_project_env: str = "GOOGLE_CLOUD_PROJECT"
    api_key_env: str = "GEMINI_API_KEY"
    custom_base_url: str | None = "http://127.0.0.1:11434"
    priority_tier: bool = True
    default_media_resolution: Literal["low", "medium", "high", "ultra_high"] = "low"
    high_res_crop_resolution: Literal["high", "ultra_high"] = "ultra_high"
    sliding_frame_window: int = Field(default=3, ge=1, le=8)
    live_idle_disconnect_seconds: int = Field(default=90, ge=15, le=110)


class CaptureConfig(BaseModel):
    """Desktop observation parameters."""

    preferred_backend: Literal["wgc", "dxgi", "mss", "gdi"] = "wgc"
    target_width_px: int = Field(default=1536, ge=640, le=3840)
    jpeg_quality: int = Field(default=75, ge=40, le=95)
    ring_buffer_size: int = Field(default=4, ge=1, le=16)
    uia_focus_timeout_ms: int = Field(default=15, ge=5, le=200)
    persist_raw_frames: bool = False  # Privacy default: RAM-only frames


class SafetyConfig(BaseModel):
    """Client-side deterministic guardrails and confirmation rules."""

    require_reobserve_before_submit: bool = True
    require_focus_verification_before_typing: bool = True
    physical_mouse_takeover_px: int = Field(default=15, ge=4, le=100)
    hold_watchdog_timeout_ms: int = Field(default=500, ge=100, le=5000)
    stop_hotkey: str = "Ctrl+Alt+Pause"
    protected_processes: tuple[str, ...] = (
        "bdagent.exe",
        "bdservicehost.exe",
        "seccenter.exe",
        "bitdefender",
        "msmpeng.exe",
        "sechealthui.exe",
        "consent.exe",
        "credentialuibroker.exe",
        "1password.exe",
        "bitwarden.exe",
        "keepass.exe",
        "keepassxc.exe",
        "regedit.exe",
        "taskmgr.exe",
    )
    confirmation_label_keywords: tuple[str, ...] = (
        "send",
        "submit",
        "delete",
        "remove",
        "erase",
        "format",
        "pay",
        "transfer",
        "purchase",
        "confirm order",
        "place order",
        "install",
        "uninstall",
        "disable protection",
        "turn off",
        "restore quarantine",
        "quarantine",
        "publish",
        "post",
        "sign out",
        "authorize",
        "allow access",
        "grant",
        "approve",
        "merge",
        "deploy",
    )
    mail_and_chat_processes: tuple[str, ...] = (
        "olk.exe",
        "outlook.exe",
        "ms-teams.exe",
        "teams.exe",
        "slack.exe",
        "discord.exe",
        "whatsapp.exe",
    )


class VisorConfig(BaseModel):
    """Top-level .HMAN Desktop Hands configuration rooted in ~/.hman/desktop_hands."""

    workspace_root: Path = Field(default_factory=lambda: resolve_hman_data_dir() / "desktop_hands")
    state_db_path: Path = Field(default_factory=lambda: resolve_hman_data_dir() / "desktop_hands" / "tasks.db")
    latency_targets: LatencyTargetsMs = Field(default_factory=LatencyTargetsMs)
    models: ModelRoutingConfig = Field(default_factory=ModelRoutingConfig)
    capture: CaptureConfig = Field(default_factory=CaptureConfig)
    safety: SafetyConfig = Field(default_factory=SafetyConfig)
