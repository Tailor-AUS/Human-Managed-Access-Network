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

        # Missing Bearer token MUST return 401 on /api/desktop/* (both :5173 and :3000 allowed)
        r_unauth = client.get("/api/desktop/state", headers={"Origin": "http://localhost:5173"})
        assert r_unauth.status_code == 401
        assert r_unauth.headers.get("access-control-allow-origin") == "http://localhost:5173"

        r_opt3000 = client.options(
            "/api/desktop/mode",
            headers={
                "Origin": "http://localhost:3000",
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "content-type",
            },
        )
        assert r_opt3000.status_code == 200
        assert r_opt3000.headers.get("access-control-allow-origin") == "http://localhost:3000"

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
    assert s1 is not None and "NOT_OPEN" in s1 and "'edge'" in s1 and "launch_app" in s1

    s2 = _resolve_target_app_status("Open, edge, open edge.", wins, "SearchHost.exe | Search | start_menu_open=True")
    assert s2 is not None and "press_enter=true" in s2 and "'edge'" in s2

    s3 = _resolve_target_app_status("open an edge browser", wins, "chrome.exe | .HMAN | start_menu_open=False")
    assert s3 is not None and "NOT_OPEN" in s3 and "'edge'" in s3


def test_direct_app_launch_parser_and_allowlist_policy():
    from desktop_hands.actions import ActionKind, DesktopAction
    from desktop_hands.executor import parse_direct_app_launch_goal
    from desktop_hands.policy import ForegroundContext, PolicyVerdict, SafetyPolicyEngine

    # Spoken & typed phrasing variants for Microsoft Edge and Bambu Lab / Studio
    assert parse_direct_app_launch_goal("open edge") == ("edge", False)
    assert parse_direct_app_launch_goal("Open, edge, open edge.") == ("edge", False)
    assert parse_direct_app_launch_goal("open an edge browser") == ("edge", False)
    assert parse_direct_app_launch_goal("open the edge browser") == ("edge", False)
    assert parse_direct_app_launch_goal("please open microsoft edge") == ("edge", False)
    assert parse_direct_app_launch_goal("open a new edge window") == ("edge", True)
    assert parse_direct_app_launch_goal("open bambu lab") == ("bambu", False)
    assert parse_direct_app_launch_goal("open bamboo lab") == ("bambu", False)
    assert parse_direct_app_launch_goal("open bambu studio") == ("bambu", False)
    assert parse_direct_app_launch_goal("open blender") == ("blender", False)

    # Multi-step or unsafe goals MUST NOT trigger direct launch fast-path
    assert parse_direct_app_launch_goal("open edge and go to xero.com") is None
    assert parse_direct_app_launch_goal("open powershell") is None
    assert parse_direct_app_launch_goal("open cmd") is None
    assert parse_direct_app_launch_goal("open command prompt") is None
    assert parse_direct_app_launch_goal("open bitdefender") is None
    assert parse_direct_app_launch_goal("open uninstall bambu studio") is None

    # Policy allows allowlisted LAUNCH_APP cleanly and blocks non-allowlisted apps
    engine = SafetyPolicyEngine()
    chrome_fg = ForegroundContext(hwnd=1, pid=1, process_name="chrome.exe", window_title="Dashboard")
    edge_act = DesktopAction(kind=ActionKind.LAUNCH_APP, app_name="edge", intent="Open Microsoft Edge")
    assert engine.evaluate(edge_act, chrome_fg).verdict == PolicyVerdict.ALLOW

    rogue_act = DesktopAction(kind=ActionKind.LAUNCH_APP, app_name="powershell", intent="Open PowerShell")
    rogue_dec = engine.evaluate(rogue_act, chrome_fg)
    assert rogue_dec.verdict == PolicyVerdict.BLOCK_AND_YIELD
    assert rogue_dec.rule_id == "unapproved_app_launch"

    # Security surface boundary still blocks even allowlisted launch
    bd_fg = ForegroundContext(hwnd=2, pid=2, process_name="seccenter.exe", window_title="Bitdefender")
    assert engine.evaluate(edge_act, bd_fg).verdict == PolicyVerdict.BLOCK_AND_YIELD


def test_ai_brain_tool_launch_app_executes_without_approval_in_armed_guarded(isolated_desktop_service, monkeypatch, tmp_path: Path):
    import time
    from desktop_hands.actions import ActionKind, DesktopAction
    from desktop_hands.backends import AgentProposal, AgentStepPlan
    from desktop_hands.executor import resolve_vk
    from desktop_hands.policy import ForegroundContext

    # X11 keysyms emitted by Gemini Desktop Computer Use MUST resolve cleanly
    assert resolve_vk("Super_L")[0] == 0x5B
    assert resolve_vk("KP_Enter")[0] == 0x0D

    svc, _pings, _tmp = isolated_desktop_service
    monkeypatch.setattr(
        "desktop_hands.agent.check_backend_readiness",
        lambda *_a, **_kw: {"ready": True, "provider": "gemini_direct"},
    )
    monkeypatch.setattr(
        "desktop_hands.agent.list_safe_installed_app_names",
        lambda **_kw: ["Microsoft Edge", "Bambu Studio", "Blender 5.3"],
    )

    fg_proc = {"name": "chrome.exe"}

    def _fake_fg():
        return ForegroundContext(hwnd=10, pid=10, process_name=fg_proc["name"], window_title="Chrome"), 0.1

    monkeypatch.setattr("desktop_hands.service.inspect_foreground_window", _fake_fg)
    monkeypatch.setattr("desktop_hands.agent.inspect_foreground_window", _fake_fg)

    seen_installed_apps: list[list[str]] = []

    def _fake_plan_next_step(**kwargs):
        seen_installed_apps.append(list(kwargs.get("installed_apps") or []))
        return AgentStepPlan(
            proposals=[
                AgentProposal(
                    control="action",
                    action=DesktopAction(
                        kind=ActionKind.LAUNCH_APP,
                        app_name="Bambu Studio",
                        intent="Open Bambu Studio for 'open bambu lab'",
                        monitor_id="DISPLAY1",
                    ),
                    message="Open Bambu Studio",
                    monitor_id="DISPLAY1",
                )
            ],
            thought_summary="Open Bambu Studio",
            infer_ms=980.0,
            model_used="gemini-3.5-flash-lite",
            provider_used="gemini_direct",
        )

    monkeypatch.setattr(svc.agent._backend, "plan_next_step", _fake_plan_next_step)

    launched: list[str] = []

    def _fake_exec(action, _topo, *, dry_run=True, **_kw):
        if dry_run:
            return type("Res", (), {"executed": False, "interrupted": False, "elapsed_ms": 0.2, "detail": "dry_run", "target_px": None})()
        if action.kind == ActionKind.LAUNCH_APP:
            launched.append(str(action.app_name))
            fg_proc["name"] = "bambu-studio.exe"
            return type("Res", (), {"executed": True, "interrupted": False, "elapsed_ms": 1.2, "detail": "Launched Bambu Studio.", "target_px": None})()
        raise AssertionError(f"Unexpected action: {action}")

    monkeypatch.setattr(svc.executor, "execute", _fake_exec)

    # 1. In dry_run, AI plans launch_app("Bambu Studio") and previews cleanly with zero OS launch
    svc.run_agent_task({"goal": "open bambu lab"})
    for _ in range(80):
        if svc.agent.get_status()["state"] != "running":
            break
        time.sleep(0.025)
    assert svc.agent.get_status()["state"] == "dry_run_preview"
    assert launched == []
    assert seen_installed_apps and "Bambu Studio" in seen_installed_apps[0]

    # 2. Switching to armed_guarded must NOT replay the prior dry_run preview (Gate 1: deliberate intent)
    svc.set_mode({"armed_mode": "armed_guarded"})
    assert svc.agent.get_status()["state"] == "idle"
    assert launched == []

    # 3. Explicit new command in armed_guarded launches Bambu Studio directly with ZERO confirmation prompts!
    svc.run_agent_task({"goal": "open bambu lab", "source_modality": "voice"})
    for _ in range(80):
        if svc.agent.get_status()["state"] != "running":
            break
        time.sleep(0.025)
    st = svc.agent.get_status()
    assert st["state"] == "completed"
    assert "Bambu Studio" in st["last_message"]
    assert "gemini-3.5-flash-lite" in st["last_message"]
    assert launched == ["Bambu Studio"]
    assert svc.pending_confirmations == {}


def test_clippy_widget_headless_helpers_and_multi_monitor_dock():
    import wave as _wave
    from desktop_hands.coordinates import MonitorInfo, Rect, build_topology_from_monitors
    from desktop_hands.widget import (
        compute_widget_dock_position,
        encode_pcm_wav_bytes,
        format_brain_label,
        format_widget_status_line,
        next_brain_preset,
        next_primary_armed_mode,
    )

    topo = build_topology_from_monitors(
        [
            MonitorInfo("DISPLAY1", r"\\.\DISPLAY1", True, Rect(0, 0, 3440, 1440), Rect(0, 0, 3440, 1392)),
            MonitorInfo("DISPLAY2", r"\\.\DISPLAY2", False, Rect(0, -1440, 3440, 1440), Rect(0, -1440, 3440, 1392)),
        ]
    )
    x, y = compute_widget_dock_position(topo, 246, 62)
    assert x == 3440 - 246 - 22
    assert y == 1392 - 62 - 22

    wav = encode_pcm_wav_bytes(np.zeros(1600, dtype=np.float32), sample_rate=16000)
    with _wave.open(io.BytesIO(wav), "rb") as wf:
        assert wf.getnchannels() == 1
        assert wf.getframerate() == 16000
        assert wf.getnframes() == 1600

    assert next_primary_armed_mode("dry_run") == "armed_guarded"
    assert next_primary_armed_mode("confirm_each") == "armed_guarded"
    assert next_primary_armed_mode("armed_guarded") == "dry_run"

    # Brain preset cycling: Local E4B -> Gemini 3.1 <1s -> Gemini 3.5 CU -> Local 26B -> Gemini Helium -> Local E4B
    b1 = next_brain_preset("local_ollama", "gemma4:latest")
    assert b1["model"] == "gemini-3.1-flash-lite" and b1["allow_cloud"] is True
    b2 = next_brain_preset(b1["provider"], b1["model"])
    assert b2["model"] == "gemini-3.5-flash-lite"
    b3 = next_brain_preset(b2["provider"], b2["model"])
    assert b3["provider"] == "local_ollama" and b3["model"] == "gemma4:26b" and b3["allow_cloud"] is False
    b4 = next_brain_preset(b3["provider"], b3["model"])
    assert b4["model"] == "gemini-helium"
    b5 = next_brain_preset(b4["provider"], b4["model"])
    assert b5["provider"] == "local_ollama" and b5["model"] == "gemma4:latest" and b5["allow_cloud"] is False
    assert format_brain_label("local_ollama", "gemma4:26b") == "Local 26B"
    assert format_brain_label("gemini_direct", "gemini-3.5-flash-lite") == "Gemini 3.5 CU"

    assert "Armed" in format_widget_status_line({"armed_mode": "armed_guarded", "agent": {"state": "idle"}})
    assert "Opened Microsoft Edge" in format_widget_status_line(
        {"armed_mode": "armed_guarded", "agent": {"state": "completed", "last_message": "Opened Microsoft Edge."}}
    )


def test_physical_input_monitor_ignores_planning_phase_and_caps_lock_but_keeps_global_stop():
    from desktop_hands.interrupt import (
        PhysicalInputMonitor,
        VK_CAPITAL,
        VK_CONTROL,
        VK_MENU,
        VK_PAUSE,
        WM_KEYDOWN,
        WM_MOUSEMOVE,
    )

    events: list[tuple[str, str]] = []
    actuating = {"flag": False}
    mon = PhysicalInputMonitor(
        on_interrupt=lambda r, s: events.append((r, s)),
        is_automation_active=lambda: actuating["flag"],
        get_synthetic_cursor=lambda: (None, 0),
        physical_takeover_px=15,
        planning_takeover_px=110,
        cooldown_ms=50.0,
    )

    # 1. While AI is still reasoning (actuating=False), mouse moves & keys do NOT falsely abort
    assert mon.handle_mouse_event(msg=WM_MOUSEMOVE, x=100, y=100, flags=0, extra_info=0) is None
    assert mon.handle_mouse_event(msg=WM_MOUSEMOVE, x=500, y=500, flags=0, extra_info=0) is None
    assert mon.handle_key_event(msg=WM_KEYDOWN, vk_code=0x41, flags=0, extra_info=0) is None

    # 2. Global Ctrl+Alt+Pause ALWAYS fires immediately even while actuating=False
    assert mon.handle_key_event(msg=WM_KEYDOWN, vk_code=VK_CONTROL, flags=0, extra_info=0) is None
    assert mon.handle_key_event(msg=WM_KEYDOWN, vk_code=VK_MENU, flags=0, extra_info=0) is None
    assert mon.handle_key_event(msg=WM_KEYDOWN, vk_code=VK_PAUSE, flags=0, extra_info=0) == "global_stop_hotkey"

    # 3. Once actuating=True, Caps Lock (0x14) does NOT kill the task, while a real key DOES interrupt
    actuating["flag"] = True
    assert mon.handle_key_event(msg=WM_KEYDOWN, vk_code=VK_CAPITAL, flags=0, extra_info=0) is None
    assert mon.handle_key_event(msg=WM_KEYDOWN, vk_code=0x41, flags=0, extra_info=0) == "physical_keyboard"


def test_whisper_cudnn_probe_guards_against_missing_symbol(monkeypatch):
    import ctypes
    from desktop_hands.voice import _cudnn_supports_ctranslate2_cuda

    class _OldCudnn:
        pass

    class _NewCudnn:
        cudnnGetLibConfig = object()

    monkeypatch.setattr(ctypes, "WinDLL", lambda _name: _OldCudnn())
    assert _cudnn_supports_ctranslate2_cuda() is False

    monkeypatch.setattr(ctypes, "WinDLL", lambda _name: _NewCudnn())
    assert _cudnn_supports_ctranslate2_cuda() is True


def test_cross_monitor_click_auto_switches_active_observation_monitor(isolated_desktop_service, monkeypatch):
    import time
    from desktop_hands.actions import ActionKind, DesktopAction
    from desktop_hands.backends import AgentProposal, AgentStepPlan
    from desktop_hands.coordinates import MonitorInfo, Rect, build_topology_from_monitors
    from desktop_hands.policy import ForegroundContext

    svc, _pings, _tmp = isolated_desktop_service
    svc.set_mode({"armed_mode": "armed_guarded"})
    dual_topo = build_topology_from_monitors(
        [
            MonitorInfo("DISPLAY1", r"\\.\DISPLAY1", True, Rect(0, 0, 3440, 1440), Rect(0, 0, 3440, 1392)),
            MonitorInfo("DISPLAY2", r"\\.\DISPLAY2", False, Rect(0, -1440, 3440, 1440), Rect(0, -1440, 3440, 1392)),
        ]
    )
    monkeypatch.setattr(svc, "_refresh_topology", lambda: dual_topo)
    monkeypatch.setattr(
        "desktop_hands.agent.check_backend_readiness",
        lambda *_a, **_kw: {"ready": True, "provider": "local_ollama"},
    )
    monkeypatch.setattr(
        "desktop_hands.agent.list_safe_installed_app_names",
        lambda **_kw: ["Paint"],
    )
    monkeypatch.setattr(
        "desktop_hands.service.inspect_foreground_window",
        lambda: (ForegroundContext(hwnd=1, pid=1, process_name="mspaint.exe", window_title="Paint"), 0.1),
    )

    observed_monitors: list[str] = []

    def _fake_plan(**kwargs):
        mon_id = kwargs["monitor_id"]
        observed_monitors.append(mon_id)
        if len(observed_monitors) == 1:
            return AgentStepPlan(
                proposals=[
                    AgentProposal(
                        control="action",
                        action=DesktopAction(
                            kind=ActionKind.CLICK,
                            monitor_id="DISPLAY2",
                            x_norm=748,
                            y_norm=485,
                            intent="Focus Paint on DISPLAY2",
                        ),
                        message="Focus Paint on DISPLAY2",
                        monitor_id="DISPLAY2",
                    )
                ],
                model_used="gemma4:26b",
                provider_used="local_ollama",
                infer_ms=420.0,
            )
        return AgentStepPlan(
            proposals=[AgentProposal(control="done", message="Ready on DISPLAY2", monitor_id=mon_id)],
            model_used="gemma4:26b",
            provider_used="local_ollama",
            infer_ms=380.0,
        )

    monkeypatch.setattr(svc.agent._backend, "plan_next_step", _fake_plan)
    monkeypatch.setattr(
        svc.executor,
        "execute",
        lambda *_a, **_kw: type(
            "Res", (), {"executed": True, "interrupted": False, "elapsed_ms": 1.0, "detail": "ok", "target_px": (2573, -742)}
        )(),
    )

    svc.run_agent_task({"goal": "draw a happy face in paint", "monitor_id": "DISPLAY1"})
    for _ in range(120):
        if svc.agent.get_status()["state"] != "running":
            break
        time.sleep(0.025)
    assert svc.agent.get_status()["state"] == "completed"
    assert observed_monitors == ["DISPLAY1", "DISPLAY2"]


def test_draw_path_shapes_translation_rasterization_and_safety():
    """Verify compact viewBox 0..100 draw_path shapes render round circles strictly inside Paint canvas."""
    from desktop_hands.actions import ActionKind, HeldInputLedger
    from desktop_hands.backends import translate_computer_use_call
    from desktop_hands.coordinates import MonitorInfo, Rect, build_topology_from_monitors
    from desktop_hands.executor import Win32InputExecutor, rasterize_draw_shapes
    from desktop_hands.policy import ForegroundContext, PolicyVerdict, SafetyPolicyEngine

    prop = translate_computer_use_call(
        "draw_path",
        {
            "monitor_id": "DISPLAY2",
            "box": [535, 245, 965, 910],
            "shapes": [
                ["circle", 50, 50, 34],
                ["circle", 38, 40, 4],
                ["circle", 62, 40, 4],
                ["arc", 50, 52, 18, 20, 160],
            ],
            "intent": "Draw happy face",
        },
    )
    assert prop.control == "action"
    assert prop.action is not None
    assert prop.action.kind == ActionKind.DRAW_PATH
    assert prop.action.canvas_box == (535, 245, 965, 910)
    assert len(prop.action.shapes) == 4

    mon = MonitorInfo(
        monitor_id="DISPLAY2",
        device_name=r"\\.\DISPLAY2",
        is_primary=False,
        bounds=Rect(0, -1440, 3440, 1440),
        work_area=Rect(0, -1440, 3440, 1400),
    )
    strokes = rasterize_draw_shapes(prop.action.shapes, mon, canvas_box=prop.action.canvas_box)
    assert len(strokes) == 4

    # Head circle must be truly round in pixels despite 3440x1440 ultrawide aspect ratio
    head_xs = [p[0] for p in strokes[0]]
    head_ys = [p[1] for p in strokes[0]]
    head_w = max(head_xs) - min(head_xs)
    head_h = max(head_ys) - min(head_ys)
    assert abs(head_w - head_h) <= 4, f"Expected round pixel circle, got {head_w}x{head_h}"

    # Every rasterized pixel must lie strictly inside Paint's right-half canvas below the top ribbon
    for st in strokes:
        for px, py in st:
            assert 1840 <= px <= 3325, f"x={px} escaped Paint canvas"
            assert -1090 <= py <= -125, f"y={py} escaped Paint canvas"

    # Safety policy allows drawing on Paint, blocks drawing on Bitdefender / elevated windows
    policy = SafetyPolicyEngine()
    paint_fg = ForegroundContext(hwnd=1, pid=1, process_name="mspaint.exe", window_title="Untitled - Paint")
    bd_fg = ForegroundContext(hwnd=2, pid=2, process_name="seccenter.exe", window_title="Bitdefender Total Security")
    assert policy.evaluate(prop.action, paint_fg).verdict == PolicyVerdict.ALLOW
    assert policy.evaluate(prop.action, bd_fg).verdict == PolicyVerdict.BLOCK_AND_YIELD

    # Dry-run execution simulates cleanly with zero OS SendInput calls
    topo = build_topology_from_monitors([mon])
    exec_res = Win32InputExecutor(HeldInputLedger()).execute(prop.action, topo, dry_run=True)
    assert exec_res.executed is False
    assert not exec_res.interrupted


def test_gemma4_local_optimizations_canvas_and_ocr_gating():
    """Verify Paint white-canvas detection, selective OCR gating, and Gemma 4 Ollama options."""
    import numpy as np
    from desktop_hands.agent import _estimate_paint_canvas_box, _needs_local_ocr
    from desktop_hands.backends import _is_gemma4_model
    from desktop_hands.coordinates import MonitorInfo, Rect
    from desktop_hands.observation import CapturedFrame

    assert _is_gemma4_model("gemma4:latest") is True
    assert _is_gemma4_model("gemma4:26b") is True
    assert _is_gemma4_model("qwen3-vl:8b") is False

    # Selective OCR skips launch/taskbar/drawing goals and enables OCR for UI clicks
    assert _needs_local_ocr("open bambu lab", "chrome.exe") is False
    assert _needs_local_ocr("highlight the taskbar without clicking", "chrome.exe") is False
    assert _needs_local_ocr("draw a happy face in paint", "mspaint.exe") is False
    assert _needs_local_ocr("click Brushes in Paint", "mspaint.exe") is True

    # White-canvas detection inside split-screen Paint window (right half of 3440x1440)
    bgra = np.full((720, 1720, 4), 40, dtype=np.uint8)
    bgra[180:640, 930:1630, :3] = 255  # white Paint canvas on right half below top ribbon
    mon = MonitorInfo(
        monitor_id="DISPLAY2",
        device_name=r"\\.\DISPLAY2",
        is_primary=False,
        bounds=Rect(0, -1440, 1720, 720),
        work_area=Rect(0, -1440, 1720, 700),
    )
    frame = CapturedFrame(
        monitor_id="DISPLAY2",
        device_name=mon.device_name,
        physical_bounds=mon.bounds,
        dpi_x=96,
        dpi_y=96,
        cursor_px=1200,
        cursor_py=-1000,
        captured_at_qpc_ns=0,
        capture_backend="test",
        capture_ms=1.0,
        bgra=bgra,
    )
    cbox = _estimate_paint_canvas_box(frame, mon, [500, 0, 999, 970], "DISPLAY2")
    assert 535 <= cbox[0] <= 575
    assert 245 <= cbox[1] <= 290
    assert 910 <= cbox[2] <= 955
    assert 840 <= cbox[3] <= 895


def test_start_menu_cache_stale_ttl_never_deadlocks_and_debug_formatters(tmp_path):
    """Regression test: stale TTL refresh must never self-deadlock on _START_MENU_CACHE_LOCK."""
    import time
    import desktop_hands.executor as ex
    from desktop_hands.service import DesktopHandsService
    from desktop_hands.widget import format_debug_drawer_text, format_latency_badge

    # Populate cache, force TTL expiry, and verify re-entry returns immediately without deadlock
    apps1 = ex.list_safe_installed_app_names(30)
    assert isinstance(apps1, list)
    ex._START_MENU_CACHE_TS = 0.0
    t0 = time.perf_counter()
    apps2 = ex.list_safe_installed_app_names(30)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert elapsed_ms < 500.0, f"Stale TTL lookup stalled/deadlocked ({elapsed_ms:.1f}ms)"
    assert isinstance(apps2, list)

    # Verify /api/desktop/debug service snapshot & widget debug formatters
    svc = DesktopHandsService(
        data_root=tmp_path / "hman_dbg",
        enable_input_monitor=False,
        auto_select_local_ollama=False,
        prewarm_ocr=False,
    )
    try:
        snap = svc.get_debug_snapshot()
        assert "agent" in snap and "foreground" in snap and "ollama" in snap
        assert "agent_stack_top" in snap["agent"]
        txt = format_debug_drawer_text(snap, extra_notes=["[18:00:00] PING OK"])
        assert "AGENT:" in txt and "BRAIN:" in txt and "PING OK" in txt

        b_ok, c_ok = format_latency_badge({"agent": {"state": "completed", "last_step_latency": {"total_ms": 284.0}}})
        assert b_ok == "284ms" and c_ok == "#22c55e"
        b_stall, c_stall = format_latency_badge({"agent": {"state": "running", "phase_elapsed_ms": 6200.0}})
        assert "STALL" in b_stall and c_stall == "#ef4444"
    finally:
        svc.shutdown()


def test_extract_json_repairs_stray_extra_closing_bracket():
    """Verify _extract_json_object recovers from nested array extra ']]]' from small models."""
    from desktop_hands.backends import _extract_json_object

    bad = '{"action":"draw_path","monitor_id":"DISPLAY2","box":[535,245,965,910],"shapes":[["circle",50,50,34],["arc",50,70,16,200,340]]],"intent":"draw sad face"}'
    parsed = _extract_json_object(bad)
    assert parsed is not None
    assert parsed["action"] == "draw_path"
    assert len(parsed["shapes"]) == 2


def test_svg_artist_parser_and_draw_subject_translation():
    """Verify SVG line-art parser (circle/polygon/path/line/truncated) & ultrawide true aspect."""
    from desktop_hands.actions import ActionKind
    from desktop_hands.backends import translate_computer_use_call
    from desktop_hands.coordinates import MonitorInfo, Rect
    from desktop_hands.executor import parse_svg_to_px_strokes

    prop = translate_computer_use_call(
        "draw_subject",
        {
            "monitor_id": "DISPLAY2",
            "box": [245, 383, 948, 902],
            "subject": "a cute cat",
            "intent": "Draw a cat in Paint",
        },
    )
    assert prop.control == "action"
    assert prop.action is not None
    assert prop.action.kind == ActionKind.DRAW_PATH
    assert prop.action.draw_subject == "a cute cat"
    assert prop.action.canvas_box == (245, 383, 948, 902)

    svg = (
        '<svg viewBox="0 0 100 100" stroke="black" fill="none">'
        '<circle cx="50" cy="45" r="22"/>'
        '<polygon points="32,30 28,12 44,24"/>'
        '<polygon points="68,30 72,12 56,24"/>'
        '<circle cx="42" cy="42" r="3"/>'
        '<circle cx="58" cy="42" r="3"/>'
        '<path d="M 42 54 Q 50 62 58 54"/>'
        '<line x1="28" y1="48" x2="12" y2="46"/>'
        '<line x1="72" y1="48" x2="88" y2="46"/>'
        "</svg>"
    )
    mon = MonitorInfo("DISPLAY2", r"\\.\DISPLAY2", False, Rect(0, -1440, 3440, 1440), Rect(0, -1440, 3440, 1400))
    strokes = parse_svg_to_px_strokes(svg, mon, canvas_box=(245, 383, 948, 902))
    assert len(strokes) == 8

    # Head circle stays round in true pixels on 3440x1440 ultrawide & strictly inside Paint canvas
    xs = [p[0] for p in strokes[0]]
    ys = [p[1] for p in strokes[0]]
    assert abs((max(xs) - min(xs)) - (max(ys) - min(ys))) <= 4
    for st in strokes:
        for px, py in st:
            assert 840 <= px <= 3270
            assert -890 <= py <= -135

    # Truncated SVG without closing </svg> still recovers complete elements gracefully
    truncated = '<svg viewBox="0 0 100 100"><circle cx="50" cy="50" r="20"/><line x1="10" y1="10" x2="90" y2="90"/><path d="M 10'
    rec_strokes = parse_svg_to_px_strokes(truncated, mon, canvas_box=(245, 383, 948, 902))
    assert len(rec_strokes) == 2


def test_explorer_delete_key_requires_confirmation_regardless_of_intent():
    """Verify Delete/Del key presses on explorer.exe always require confirmation, while Paint allows clear."""
    from desktop_hands.actions import ActionKind, DesktopAction
    from desktop_hands.policy import ForegroundContext, PolicyVerdict, SafetyPolicyEngine

    engine = SafetyPolicyEngine()
    explorer_fg = ForegroundContext(hwnd=1, pid=1, process_name="explorer.exe", window_title="Program Manager")
    paint_fg = ForegroundContext(hwnd=2, pid=2, process_name="mspaint.exe", window_title="Untitled - Paint")

    del_act = DesktopAction(kind=ActionKind.KEY_PRESS, key="delete", intent="Clear canvas")
    dec_exp = engine.evaluate(del_act, explorer_fg)
    assert dec_exp.verdict == PolicyVerdict.REQUIRE_CONFIRMATION
    assert "explorer.exe" in dec_exp.reason

    ctrl_d_act = DesktopAction(kind=ActionKind.HOTKEY, keys=["ctrl", "d"], intent="Clear selection")
    assert engine.evaluate(ctrl_d_act, explorer_fg).verdict == PolicyVerdict.REQUIRE_CONFIRMATION

    assert engine.evaluate(del_act, paint_fg).verdict == PolicyVerdict.ALLOW








