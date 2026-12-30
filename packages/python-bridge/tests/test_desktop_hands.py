"""Tests for .HMAN Desktop Hands extension (Five Gates, FastAPI routes, audit chain, safety).

Zero live OS SendInput injected. Hermetically isolated via HMAN_DATA_DIR=tmp_path.
"""

from __future__ import annotations

import io
import json
from pathlib import Path
import sys
import wave

import numpy as np
import pytest

_BRIDGE_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_BRIDGE_ROOT))
sys.path.insert(0, str(_BRIDGE_ROOT / "api"))


@pytest.fixture
def isolated_desktop_service(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("HMAN_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_CLOUD_PROJECT", raising=False)
    monkeypatch.delenv("SOVRGN_API_KEY", raising=False)

    from desktop_hands.service import DesktopHandsService

    gate1_pings: list[str] = []
    svc = DesktopHandsService(
        data_root=tmp_path,
        enable_input_monitor=False,
        auto_select_local_ollama=False,
        prewarm_ocr=False,
        on_gate1_ping=lambda m: gate1_pings.append(m),
        get_gate5_status=lambda: {"enrolled": True, "armed": True},
        get_receptivity_status=lambda: {"remaining": 3, "limit": 3},
    )
    try:
        yield svc, gate1_pings, tmp_path
    finally:
        svc.shutdown()


def test_gate1_and_gate2_sovereign_defaults_and_cloud_escalation_block(isolated_desktop_service):
    svc, _pings, _tmp = isolated_desktop_service

    # Gate 1: always boots in dry_run
    assert svc.armed_mode == "dry_run"
    # Gate 2: local-only loopback default; cloud escalation OFF
    assert svc.config.models.allow_cloud_escalation is False
    assert svc.config.models.provider.value == "local_ollama"

    # Attempting to switch to cloud provider while cloud escalation is OFF MUST fail
    with pytest.raises(PermissionError, match="Gate 2"):
        svc.update_backend({"provider": "gemini_direct"})

    # Attempting to start Gemini Live while cloud escalation is OFF MUST refuse
    live_st = svc.live_voice.start(model="gemini-live-1")
    assert live_st["connected"] is False
    assert "Gate 2" in (live_st["error"] or "")

    # Explicit opt-in allows switching; locking local-only restores local_ollama
    out = svc.update_backend({"allow_cloud_escalation": True, "provider": "gemini_direct"})
    assert out["allow_cloud_escalation"] is True
    assert out["provider"] == "gemini_direct"

    svc.set_mode({"allow_cloud_escalation": False})
    assert svc.config.models.allow_cloud_escalation is False
    assert svc.config.models.provider.value == "local_ollama"


def test_gate5_voice_bound_rejects_silently_with_zero_transcript_stored(isolated_desktop_service, monkeypatch):
    svc, pings, tmp_path = isolated_desktop_service

    transcribe_called = {"count": 0}

    def _spy_transcribe(*_a, **_kw):
        transcribe_called["count"] += 1
        return {
            "ok": True,
            "transcript": "open chrome",
            "confidence": 0.94,
            "backend": "faster_whisper (small.en · cuda)",
            "transcribe_ms": 62.0,
        }

    monkeypatch.setattr(svc.voice, "transcribe_pcm16_bytes", _spy_transcribe)
    audio = np.zeros(16000, dtype=np.float32)

    # 1. Unenrolled/non-member speaker fails Gate 5 -> dropped silently BEFORE Whisper runs!
    rejected = svc.process_voice_command_audio(
        audio,
        gate5_check=lambda _a: {"enrolled": True, "armed": True, "passing": False, "score": 0.31},
        dispatch=False,
    )
    assert rejected["accepted"] is False
    assert rejected["gate5_passing"] is False
    assert rejected["transcript"] == ""
    assert transcribe_called["count"] == 0, "Gate 5 violation: Whisper MUST NOT run on rejected voice!"

    # 2. Enrolled member with Gate 5 locked -> fail closed!
    locked = svc.process_voice_command_audio(
        audio,
        gate5_check=lambda _a: {"enrolled": True, "armed": False, "passing": False, "score": None},
        dispatch=False,
    )
    assert locked["accepted"] is False
    assert locked["transcript"] == ""
    assert transcribe_called["count"] == 0

    # Verify audit file contains zero transcripts from rejected calls and intact hash chain
    log_text = svc.audit.path.read_text(encoding="utf-8")
    assert "open chrome" not in log_text
    ok, count, msg = svc.audit.verify_chain(svc.audit.path)
    assert ok is True and count >= 2 and msg == "ok"

    # 3. Verified member voice passes Gate 5 -> transcribes and pings Gate 1!
    accepted = svc.process_voice_command_audio(
        audio,
        gate5_check=lambda _a: {"enrolled": True, "armed": True, "passing": True, "score": 0.84},
        dispatch=False,
    )
    assert accepted["accepted"] is True
    assert accepted["gate5_passing"] is True
    assert accepted["transcript"] == "open chrome"
    assert transcribe_called["count"] == 1
    assert "desktop_voice_ptt" in pings


def test_hash_chained_audit_detects_tampering(tmp_path: Path):
    from desktop_hands.audit import DesktopHandsAuditLog

    log = DesktopHandsAuditLog(tmp_path / "audit.jsonl")
    log.append("armed_mode_changed", gate=2, details={"armed_mode": "confirm_each"})
    log.append("stop_and_release", gate=4, details={"reason": "test"})
    ok, count, _ = DesktopHandsAuditLog.verify_chain(log.path)
    assert ok is True and count == 2

    # Tamper line 1 -> chain verification MUST fail
    lines = log.path.read_text(encoding="utf-8").splitlines()
    rec0 = json.loads(lines[0])
    rec0["details"]["armed_mode"] = "dry_run"
    lines[0] = json.dumps(rec0)
    log.path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    ok2, _, _ = DesktopHandsAuditLog.verify_chain(log.path)
    assert ok2 is False


def test_safety_policy_and_negative_y_coordinates_inside_hman():
    from desktop_hands.actions import ActionKind, DesktopAction, HeldInputLedger
    from desktop_hands.coordinates import (
        MonitorInfo,
        Rect,
        build_topology_from_monitors,
        normalized_to_monitor_px,
    )
    from desktop_hands.policy import ForegroundContext, PolicyVerdict, SafetyPolicyEngine

    topo = build_topology_from_monitors(
        [
            MonitorInfo("DISPLAY1", r"\\.\DISPLAY1", True, Rect(0, 0, 3440, 1440), Rect(0, 0, 3440, 1392)),
            MonitorInfo("DISPLAY2", r"\\.\DISPLAY2", False, Rect(0, -1440, 3440, 1440), Rect(0, -1440, 3440, 1392)),
        ]
    )
    px, py = normalized_to_monitor_px(topo.monitors[1], 500, 500)
    assert py < 0 and 1700 <= px <= 1740

    engine = SafetyPolicyEngine()
    click = DesktopAction(kind=ActionKind.CLICK, intent="Click", x_norm=500, y_norm=500)
    bd = ForegroundContext(hwnd=1, pid=1, process_name="seccenter.exe", window_title="Bitdefender")
    assert engine.evaluate(click, bd).verdict == PolicyVerdict.BLOCK_AND_YIELD

    ledger = HeldInputLedger()
    ledger.record_key_down("ctrl")
    ledger.record_mouse_down("left")
    plan = ledger.drain_release_plan()
    assert [(p.kind, p.target) for p in plan] == [("mouse_up", "left"), ("key_up", "ctrl")]


def test_fastapi_desktop_router_and_bearer_auth_protection(isolated_desktop_service, monkeypatch):
    from fastapi.testclient import TestClient
    from api import desktop as desktop_api
    from api import server as bridge_server

    svc, _pings, _tmp = isolated_desktop_service
    desktop_api.set_service_for_testing(svc)
    monkeypatch.setattr(bridge_server, "_AUTH_TOKEN", "test-secret-token")

    try:
        client = TestClient(bridge_server.app)

        # Missing Bearer token MUST return 401 on /api/desktop/*
        r_unauth = client.get("/api/desktop/state", headers={"Origin": "http://localhost:5173"})
        assert r_unauth.status_code == 401
        assert r_unauth.headers.get("access-control-allow-origin") == "http://localhost:5173"

        headers = {"Authorization": "Bearer test-secret-token"}
        r_state = client.get("/api/desktop/state", headers=headers)
        assert r_state.status_code == 200
        body = r_state.json()
        assert body["armed_mode"] == "dry_run"
        assert body["five_gates"]["gate2_local_only"] is True

        # Gate 2: /api/desktop/backend rejects cloud provider when cloud escalation is OFF
        r_cloud = client.post("/api/desktop/backend", json={"provider": "gemini_direct"}, headers=headers)
        assert r_cloud.status_code == 403

        # Stop & release works cleanly via HTTP
        r_stop = client.post("/api/desktop/stop", json={"reason": "test stop"}, headers=headers)
        assert r_stop.status_code == 200
        assert r_stop.json()["stop"]["l1_stop_ms"] >= 0.0

        # Gate 5 voice command rejects silently when verifier returns passing=False
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(16000)
            wf.writeframes(np.zeros(8000, dtype=np.int16).tobytes())
        desktop_api.configure_hman_hooks(
            decode_audio=lambda _u: np.zeros(8000, dtype=np.float32),
            verify_gate5_audio=lambda _a: {"enrolled": True, "armed": True, "passing": False, "score": 0.2},
        )
        r_voice = client.post(
            "/api/desktop/voice/command",
            files={"audio": ("cmd.wav", buf.getvalue(), "audio/wav")},
            headers=headers,
        )
        assert r_voice.status_code == 200
        vc = r_voice.json()["voice_command"]
        assert vc["accepted"] is False
        assert vc["transcript"] == ""
    finally:
        desktop_api.set_service_for_testing(None)


def test_start_menu_focus_restored_after_chrome_approval(isolated_desktop_service, monkeypatch):
    from desktop_hands.actions import ActionKind, DesktopAction
    from desktop_hands.policy import ForegroundContext
    from desktop_hands.service import PendingConfirmation

    svc, _pings, _tmp = isolated_desktop_service
    svc.armed_mode = "confirm_each"

    # Simulate clicking Approve in Chrome which dismissed Start Menu (SearchHost.exe -> chrome.exe)
    fg_state = {"proc": "chrome.exe", "title": ".HMAN — Google Chrome"}

    def _fake_fg():
        return ForegroundContext(hwnd=100, pid=100, process_name=fg_state["proc"], window_title=fg_state["title"]), 0.1

    monkeypatch.setattr("desktop_hands.service.inspect_foreground_window", _fake_fg)
    reopened_keys: list[str] = []

    def _fake_exec(action, _topo, **_kw):
        if action.kind == ActionKind.KEY_PRESS and action.key == "win":
            reopened_keys.append("win")
            fg_state["proc"] = "SearchHost.exe"
            fg_state["title"] = "Search"
        return type("Res", (), {"executed": True, "interrupted": False, "elapsed_ms": 1.0, "detail": "ok", "target_px": None})()

    monkeypatch.setattr(svc.executor, "execute", _fake_exec)

    pending = PendingConfirmation(
        confirmation_id="conf_start1",
        task_id=None,
        action=DesktopAction(
            kind=ActionKind.TYPE_TEXT,
            text="notepad",
            intent="Search for notepad",
            expected_process="SearchHost.exe",
        ),
        reason="Confirm each",
        rule_id="confirm_each_mode",
        target_process="SearchHost.exe",
        target_title="Search",
        created_at=0.0,
        target_hwnd=555,
    )
    svc._restore_window_focus_if_needed(pending)
    assert reopened_keys == ["win"]
    assert fg_state["proc"] == "SearchHost.exe"


def test_spoken_repeated_punctuated_open_edge_resolves_to_start_launch():
    from desktop_hands.backends import _resolve_target_app_status

    wins = [
        {"process_name": "chrome.exe", "monitor_id": "DISPLAY1", "box_norm": [0, 0, 500, 970], "title": ".HMAN"},
        {"process_name": "claude.exe", "monitor_id": "DISPLAY2", "box_norm": [500, 0, 999, 970], "title": "Claude"},
    ]
    s1 = _resolve_target_app_status("Open, edge, open edge.", wins, "chrome.exe | .HMAN | start_menu_open=False")
    assert s1 is not None and "NOT_OPEN" in s1 and "'edge'" in s1 and "press_key win" in s1

    s2 = _resolve_target_app_status("Open, edge, open edge.", wins, "SearchHost.exe | Search | start_menu_open=True")
    assert s2 is not None and "press_enter=true" in s2 and "'edge'" in s2


