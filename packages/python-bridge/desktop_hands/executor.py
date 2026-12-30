"""Safety-gated Win32 SendInput executor with PMv2 multi-monitor math & physical conflict checks.

NEVER executes OS input unless:
1. Caller explicitly sets `armed_mode != 'dry_run'` (controlled only by the human UI, never model).
2. Deterministic `SafetyPolicyEngine` returns `ALLOW`.
3. No physical mouse conflict or emergency stop occurred.

All `mouse_down` and `key_down` holds are tracked in `HeldInputLedger` and
unwound in LIFO order on stop, interruption, focus loss, or error.
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
from dataclasses import dataclass
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import threading
import time
from typing import Any
import xml.etree.ElementTree as ET

from desktop_hands.actions import (
    ActionKind,
    DesktopAction,
    HeldInputLedger,
    MouseButton,
    ReleaseEvent,
)
from desktop_hands.coordinates import (
    DesktopTopology,
    normalized_to_monitor_px,
    physical_px_to_virtual_desk_abs,
    query_cursor_physical_pos,
)


INPUT_MOUSE = 0
INPUT_KEYBOARD = 1

MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_MIDDLEDOWN = 0x0020
MOUSEEVENTF_MIDDLEUP = 0x0040
MOUSEEVENTF_XDOWN = 0x0080
MOUSEEVENTF_XUP = 0x0100
MOUSEEVENTF_WHEEL = 0x0800
MOUSEEVENTF_HWHEEL = 0x01000
MOUSEEVENTF_VIRTUALDESK = 0x4000
MOUSEEVENTF_ABSOLUTE = 0x8000

XBUTTON1 = 0x0001
XBUTTON2 = 0x0002
WHEEL_DELTA = 120

KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004
KEYEVENTF_SCANCODE = 0x0008

VISOR_EXTRA_INFO = 0x56495352  # "VISR" tag on synthetic events


# Strictly allowlisted benign installed productivity/browser Windows apps.
# NEVER includes shells (cmd/powershell), installers, admin tools, or security software.
SAFE_LAUNCH_APPS: dict[str, dict[str, Any]] = {
    "edge": {
        "display": "Microsoft Edge",
        "process_names": ("msedge.exe",),
        "exe_candidates": (
            r"%ProgramFiles(x86)%\Microsoft\Edge\Application\msedge.exe",
            r"%ProgramFiles%\Microsoft\Edge\Application\msedge.exe",
        ),
        "which_names": ("msedge.exe",),
    },
    "chrome": {
        "display": "Google Chrome",
        "process_names": ("chrome.exe",),
        "exe_candidates": (
            r"%ProgramFiles%\Google\Chrome\Application\chrome.exe",
            r"%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe",
            r"%LocalAppData%\Google\Chrome\Application\chrome.exe",
        ),
        "which_names": ("chrome.exe",),
    },
    "firefox": {
        "display": "Mozilla Firefox",
        "process_names": ("firefox.exe",),
        "exe_candidates": (
            r"%ProgramFiles%\Mozilla Firefox\firefox.exe",
            r"%ProgramFiles(x86)%\Mozilla Firefox\firefox.exe",
        ),
        "which_names": ("firefox.exe",),
    },
    "notepad": {
        "display": "Notepad",
        "process_names": ("notepad.exe",),
        "exe_candidates": (r"%SystemRoot%\System32\notepad.exe",),
        "which_names": ("notepad.exe",),
    },
    "paint": {
        "display": "Paint",
        "process_names": ("mspaint.exe",),
        "exe_candidates": (
            r"%LocalAppData%\Microsoft\WindowsApps\mspaint.exe",
            r"%SystemRoot%\System32\mspaint.exe",
        ),
        "which_names": ("mspaint.exe",),
    },
    "calculator": {
        "display": "Calculator",
        "process_names": ("calculatorapp.exe", "calc.exe"),
        "exe_candidates": (r"%SystemRoot%\System32\calc.exe",),
        "which_names": ("calc.exe",),
    },
    "explorer": {
        "display": "File Explorer",
        "process_names": ("explorer.exe",),
        "exe_candidates": (r"%SystemRoot%\explorer.exe",),
        "which_names": ("explorer.exe",),
    },
    "vscode": {
        "display": "Visual Studio Code",
        "process_names": ("code.exe",),
        "exe_candidates": (
            r"%LocalAppData%\Programs\Microsoft VS Code\Code.exe",
            r"%ProgramFiles%\Microsoft VS Code\Code.exe",
        ),
        "which_names": (),
    },
    "outlook": {
        "display": "Microsoft Outlook",
        "process_names": ("olk.exe", "outlook.exe"),
        "exe_candidates": (
            r"%LocalAppData%\Microsoft\WindowsApps\olk.exe",
            r"%ProgramFiles%\Microsoft Office\root\Office16\OUTLOOK.EXE",
            r"%ProgramFiles(x86)%\Microsoft Office\root\Office16\OUTLOOK.EXE",
        ),
        "which_names": ("olk.exe",),
    },
    "teams": {
        "display": "Microsoft Teams",
        "process_names": ("ms-teams.exe", "teams.exe"),
        "exe_candidates": (r"%LocalAppData%\Microsoft\WindowsApps\ms-teams.exe",),
        "which_names": ("ms-teams.exe",),
    },
    "word": {
        "display": "Microsoft Word",
        "process_names": ("winword.exe",),
        "exe_candidates": (
            r"%ProgramFiles%\Microsoft Office\root\Office16\WINWORD.EXE",
            r"%ProgramFiles(x86)%\Microsoft Office\root\Office16\WINWORD.EXE",
        ),
        "which_names": (),
    },
    "excel": {
        "display": "Microsoft Excel",
        "process_names": ("excel.exe",),
        "exe_candidates": (
            r"%ProgramFiles%\Microsoft Office\root\Office16\EXCEL.EXE",
            r"%ProgramFiles(x86)%\Microsoft Office\root\Office16\EXCEL.EXE",
        ),
        "which_names": (),
    },
    "powerpoint": {
        "display": "Microsoft PowerPoint",
        "process_names": ("powerpnt.exe",),
        "exe_candidates": (
            r"%ProgramFiles%\Microsoft Office\root\Office16\POWERPNT.EXE",
            r"%ProgramFiles(x86)%\Microsoft Office\root\Office16\POWERPNT.EXE",
        ),
        "which_names": (),
    },
    "claude": {
        "display": "Claude",
        "process_names": ("claude.exe",),
        "exe_candidates": (r"%LocalAppData%\AnthropicClaude\claude.exe",),
        "which_names": (),
    },
    "slack": {
        "display": "Slack",
        "process_names": ("slack.exe",),
        "exe_candidates": (r"%LocalAppData%\slack\slack.exe",),
        "which_names": (),
    },
    "spotify": {
        "display": "Spotify",
        "process_names": ("spotify.exe",),
        "exe_candidates": (
            r"%AppData%\Spotify\Spotify.exe",
            r"%LocalAppData%\Microsoft\WindowsApps\Spotify.exe",
        ),
        "which_names": (),
    },
    "bambu": {
        "display": "Bambu Studio",
        "process_names": ("bambu-studio.exe",),
        "exe_candidates": (
            r"%ProgramFiles%\Bambu Studio\bambu-studio.exe",
            r"%ProgramFiles(x86)%\Bambu Studio\bambu-studio.exe",
            r"%LocalAppData%\Programs\Bambu Studio\bambu-studio.exe",
        ),
        "which_names": ("bambu-studio.exe",),
    },
    "blender": {
        "display": "Blender",
        "process_names": ("blender.exe", "blender-launcher.exe"),
        "exe_candidates": (
            r"%ProgramFiles%\Blender Foundation\Blender 5.3\blender-launcher.exe",
            r"%ProgramFiles%\Blender Foundation\Blender 5.3\blender.exe",
            r"%ProgramFiles%\Blender Foundation\Blender 4.3\blender-launcher.exe",
        ),
        "which_names": ("blender.exe",),
    },
    "cursor": {
        "display": "Cursor",
        "process_names": ("cursor.exe",),
        "exe_candidates": (
            r"%ProgramFiles%\cursor\Cursor.exe",
            r"%LocalAppData%\Programs\cursor\Cursor.exe",
        ),
        "which_names": (),
    },
    "beeper": {
        "display": "Beeper",
        "process_names": ("beeper.exe",),
        "exe_candidates": (r"%LocalAppData%\Programs\BeeperTexts\Beeper.exe",),
        "which_names": (),
    },
    "antigravity": {
        "display": "Antigravity",
        "process_names": ("antigravity.exe",),
        "exe_candidates": (r"%LocalAppData%\Programs\Antigravity\Antigravity.exe",),
        "which_names": (),
    },
    "github": {
        "display": "GitHub Desktop",
        "process_names": ("githubdesktop.exe",),
        "exe_candidates": (r"%LocalAppData%\GitHubDesktop\GitHubDesktop.exe",),
        "which_names": (),
    },
    "gemini": {
        "display": "Gemini",
        "process_names": ("gemini.exe",),
        "exe_candidates": (r"%LocalAppData%\Google\Gemini\Gemini.exe",),
        "which_names": (),
    },
}

APP_CANONICAL_ALIASES: dict[str, str] = {
    "edge": "edge",
    "microsoft edge": "edge",
    "msedge": "edge",
    "ms edge": "edge",
    "chrome": "chrome",
    "google chrome": "chrome",
    "firefox": "firefox",
    "mozilla firefox": "firefox",
    "notepad": "notepad",
    "paint": "paint",
    "ms paint": "paint",
    "mspaint": "paint",
    "microsoft paint": "paint",
    "calculator": "calculator",
    "calc": "calculator",
    "explorer": "explorer",
    "file explorer": "explorer",
    "vscode": "vscode",
    "vs code": "vscode",
    "code": "vscode",
    "visual studio code": "vscode",
    "outlook": "outlook",
    "microsoft outlook": "outlook",
    "teams": "teams",
    "microsoft teams": "teams",
    "word": "word",
    "microsoft word": "word",
    "excel": "excel",
    "microsoft excel": "excel",
    "powerpoint": "powerpoint",
    "microsoft powerpoint": "powerpoint",
    "claude": "claude",
    "slack": "slack",
    "spotify": "spotify",
    "bambu": "bambu",
    "bambu lab": "bambu",
    "bambu labs": "bambu",
    "bambulab": "bambu",
    "bambu studio": "bambu",
    "bambustudio": "bambu",
    "bamboo": "bambu",
    "bamboo lab": "bambu",
    "bamboo studio": "bambu",
    "blender": "blender",
    "blender 3d": "blender",
    "cursor": "cursor",
    "beeper": "beeper",
    "antigravity": "antigravity",
    "github": "github",
    "github desktop": "github",
    "gemini": "gemini",
}

# Hard denylist for Start Menu shortcut resolution: never auto-launch shells,
# admin tools, antivirus/security surfaces, password managers, or uninstallers.
_BLOCKED_LAUNCH_EXE_NAMES: frozenset[str] = frozenset(
    {
        "cmd.exe",
        "powershell.exe",
        "pwsh.exe",
        "wt.exe",
        "windowsterminal.exe",
        "git-bash.exe",
        "git-cmd.exe",
        "bash.exe",
        "wsl.exe",
        "wscript.exe",
        "cscript.exe",
        "mshta.exe",
        "msiexec.exe",
        "regedit.exe",
        "taskmgr.exe",
        "mmc.exe",
        "control.exe",
        "cleanmgr.exe",
        "appverif.exe",
        "consent.exe",
        "credentialuibroker.exe",
        "seccenter.exe",
        "bdagent.exe",
        "bdservicehost.exe",
        "bdvpnuiapp.exe",
        "obk.exe",
        "msmpeng.exe",
        "sechealthui.exe",
        "1password.exe",
        "bitwarden.exe",
        "keepass.exe",
        "keepassxc.exe",
        "chrome_proxy.exe",
        "msedge_proxy.exe",
        "uninstall.exe",
        "unins000.exe",
        "setup.exe",
        "update.exe",
    }
)

_BLOCKED_LAUNCH_NAME_TOKENS: tuple[str, ...] = (
    "uninstall",
    "unins",
    "bitdefender",
    "defender",
    "windows security",
    "safepay",
    "powershell",
    "command prompt",
    "registry",
    "task manager",
    "1password",
    "bitwarden",
    "keepass",
    "credential",
    "administrative",
    "verifier",
    "installer",
    "readme",
    "manual",
    "license",
    "website",
)

_START_MENU_CACHE_LOCK = threading.RLock()
_START_MENU_CACHE_TS: float = 0.0
_START_MENU_CACHE: dict[str, dict[str, Any]] = {}
_START_MENU_NAMES_CACHE: list[str] = []
_START_MENU_REFRESHING: bool = False
_START_MENU_CACHE_TTL_S: float = 300.0


def _parse_windows_lnk_target(lnk_path: Path) -> tuple[str, str]:
    """Pure-Python MS-SHLLINK (.lnk) parser returning (target_path, arguments).

    Avoids WScript.Shell COM entirely (zero CoInitialize/STA deadlocks, zero IUnknown
    release exceptions, and ~100x faster than win32com: ~5ms vs 470ms).
    """
    try:
        data = lnk_path.read_bytes()
    except Exception:
        return "", ""
    if len(data) < 76:
        return "", ""
    header_size = int.from_bytes(data[0:4], "little")
    if header_size != 0x4C:
        return "", ""
    flags = int.from_bytes(data[20:24], "little")
    has_id_list = bool(flags & 0x0001)
    has_link_info = bool(flags & 0x0002)
    has_name = bool(flags & 0x0004)
    has_rel_path = bool(flags & 0x0008)
    has_working_dir = bool(flags & 0x0010)
    has_arguments = bool(flags & 0x0020)
    is_unicode = bool(flags & 0x0080)

    off = 76
    if has_id_list:
        if off + 2 > len(data):
            return "", ""
        id_size = int.from_bytes(data[off : off + 2], "little")
        off += 2 + id_size

    target_path = ""
    if has_link_info:
        if off + 28 > len(data):
            return "", ""
        li_size = int.from_bytes(data[off : off + 4], "little")
        li_hdr_size = int.from_bytes(data[off + 4 : off + 8], "little")
        li_flags = int.from_bytes(data[off + 8 : off + 12], "little")
        li_end = min(len(data), off + li_size)
        if li_flags & 0x0001:  # VolumeIDAndLocalBasePath
            if li_hdr_size >= 0x24 and off + 32 <= li_end:
                u_off = int.from_bytes(data[off + 28 : off + 32], "little")
                if u_off and off + u_off < li_end:
                    raw_u = data[off + u_off : li_end]
                    # Split at UTF-16LE NUL terminator (aligned to 2 bytes)
                    nul = -1
                    for i in range(0, len(raw_u) - 1, 2):
                        if raw_u[i] == 0 and raw_u[i + 1] == 0:
                            nul = i
                            break
                    if nul > 0:
                        target_path = raw_u[:nul].decode("utf-16-le", errors="ignore").strip()
            if not target_path:
                a_off = int.from_bytes(data[off + 16 : off + 20], "little")
                if a_off and off + a_off < li_end:
                    raw_a = data[off + a_off : li_end]
                    nul = raw_a.find(b"\x00")
                    if nul > 0:
                        target_path = raw_a[:nul].decode("mbcs", errors="ignore").strip()
        off += li_size

    def _read_counted_str(pos: int) -> tuple[str, int]:
        if pos + 2 > len(data):
            return "", len(data)
        char_count = int.from_bytes(data[pos : pos + 2], "little")
        pos += 2
        byte_len = char_count * (2 if is_unicode else 1)
        if pos + byte_len > len(data):
            return "", len(data)
        chunk = data[pos : pos + byte_len]
        text = chunk.decode("utf-16-le" if is_unicode else "mbcs", errors="ignore")
        return text.strip(), pos + byte_len

    if has_name:
        _, off = _read_counted_str(off)
    if has_rel_path:
        _, off = _read_counted_str(off)
    if has_working_dir:
        _, off = _read_counted_str(off)
    arguments = ""
    if has_arguments:
        arguments, off = _read_counted_str(off)

    return target_path, arguments


def _refresh_start_menu_apps_sync() -> dict[str, dict[str, Any]]:
    global _START_MENU_CACHE_TS, _START_MENU_CACHE, _START_MENU_NAMES_CACHE, _START_MENU_REFRESHING
    discovered: dict[str, dict[str, Any]] = {}
    roots = [
        Path(os.path.expandvars(r"%ProgramData%\Microsoft\Windows\Start Menu\Programs")),
        Path(os.path.expandvars(r"%AppData%\Microsoft\Windows\Start Menu\Programs")),
    ]
    try:
        for root in roots:
            if not root.exists():
                continue
            for lnk in root.rglob("*.lnk"):
                stem = lnk.stem.strip()
                if not stem:
                    continue
                tgt_raw, args_raw = _parse_windows_lnk_target(lnk)
                # Skip shortcuts requiring custom arguments (e.g. PWAs, shell scripts)
                if args_raw or not tgt_raw.lower().endswith(".exe"):
                    continue
                tgt_path = Path(tgt_raw)
                try:
                    if not tgt_path.is_file():
                        continue
                except Exception:
                    continue
                if _is_blocked_launch_target(stem, tgt_path):
                    continue
                key = re.sub(r"\s+", " ", stem.lower()).strip()
                if key not in discovered:
                    discovered[key] = {
                        "display": stem,
                        "process_names": (tgt_path.name.lower(),),
                        "exe_path": tgt_path,
                    }
    except Exception:
        pass

    seen: dict[str, str] = {}
    for spec in SAFE_LAUNCH_APPS.values():
        disp = str(spec["display"])
        if any(
            Path(os.path.expandvars(c)).is_file() for c in spec.get("exe_candidates", ())
        ) or any(shutil.which(w) for w in spec.get("which_names", ())):
            seen[disp.lower()] = disp
    for entry in discovered.values():
        disp = str(entry["display"])
        seen.setdefault(disp.lower(), disp)
    sorted_names = sorted(seen.values(), key=str.lower)

    with _START_MENU_CACHE_LOCK:
        _START_MENU_CACHE = discovered
        _START_MENU_NAMES_CACHE = sorted_names
        _START_MENU_CACHE_TS = time.monotonic()
        _START_MENU_REFRESHING = False
    return dict(discovered)


def prewarm_start_menu_apps_async() -> None:
    """Populate the safe Start Menu app index on a background thread (non-blocking)."""
    global _START_MENU_REFRESHING
    with _START_MENU_CACHE_LOCK:
        if _START_MENU_REFRESHING:
            return
        _START_MENU_REFRESHING = True
    threading.Thread(
        target=_refresh_start_menu_apps_sync,
        name="visor-start-menu-prewarm",
        daemon=True,
    ).start()


def _is_blocked_launch_target(name: str, exe_path: Path | str) -> bool:
    """Return True if an app name or binary violates safe-launch boundaries."""
    low_name = (name or "").strip().lower()
    low_path = str(exe_path or "").strip().lower()
    exe_name = Path(low_path).name if low_path else ""
    if exe_name in _BLOCKED_LAUNCH_EXE_NAMES:
        return True
    if any(tok in low_name for tok in _BLOCKED_LAUNCH_NAME_TOKENS):
        return True
    if any(tok in exe_name for tok in ("uninstall", "unins", "setup", "bitdefender", "powershell", "regedit")):
        return True
    if any(tok in low_path for tok in ("\\bitdefender\\", "\\windows defender\\")):
        return True
    return False


def discover_start_menu_apps(*, force_refresh: bool = False) -> dict[str, dict[str, Any]]:
    """Read-only cached index of benign installed Windows Start Menu .lnk desktop apps."""
    now = time.monotonic()
    stale = False
    cached: dict[str, dict[str, Any]] | None = None
    with _START_MENU_CACHE_LOCK:
        if not force_refresh and _START_MENU_CACHE:
            stale = (now - _START_MENU_CACHE_TS) >= _START_MENU_CACHE_TTL_S
            cached = dict(_START_MENU_CACHE)
    if cached is not None:
        if stale:
            prewarm_start_menu_apps_async()
        return cached
    return _refresh_start_menu_apps_sync()


def list_safe_installed_app_names(limit: int = 60) -> list[str]:
    """Return sorted display names of benign installed Windows apps for AI reasoning context."""
    stale = False
    cached_names: list[str] | None = None
    with _START_MENU_CACHE_LOCK:
        if _START_MENU_NAMES_CACHE:
            stale = (time.monotonic() - _START_MENU_CACHE_TS) >= _START_MENU_CACHE_TTL_S
            cached_names = list(_START_MENU_NAMES_CACHE[: max(1, int(limit))])
    if cached_names is not None:
        if stale:
            prewarm_start_menu_apps_async()
        return cached_names
    discover_start_menu_apps()
    with _START_MENU_CACHE_LOCK:
        return list(_START_MENU_NAMES_CACHE[: max(1, int(limit))])


def resolve_safe_app_spec(app_key: str) -> dict[str, Any] | None:
    """Resolve either a curated allowlist key or a verified benign Start Menu app."""
    norm = re.sub(r"\s+", " ", (app_key or "").strip().lower())
    if not norm:
        return None
    if _is_blocked_launch_target(norm, norm):
        return None

    # 1. Curated first-party & common productivity allowlist
    canon = APP_CANONICAL_ALIASES.get(norm, norm)
    spec = SAFE_LAUNCH_APPS.get(canon)
    if spec is not None:
        return spec

    # 2. Safe installed Start Menu .lnk lookup (exact -> prefix -> distinctive token match)
    sm_apps = discover_start_menu_apps()
    if norm in sm_apps:
        return sm_apps[norm]
    for k, entry in sm_apps.items():
        if k.startswith(norm + " ") or k == norm:
            return entry
    # Distinctive token fallback (e.g. "bambu lab" -> "bambu studio", "epic games" -> "epic games launcher")
    stop_words = {"the", "app", "lab", "labs", "pro", "studio", "desktop", "edition", "viewer", "client", "for", "windows"}
    q_tokens = [t for t in re.findall(r"[a-z0-9]+", norm) if len(t) >= 4 and t not in stop_words]
    if q_tokens:
        best_entry: dict[str, Any] | None = None
        best_score = 0
        for k, entry in sm_apps.items():
            k_tokens = set(re.findall(r"[a-z0-9]+", k))
            overlap = sum(1 for t in q_tokens if t in k_tokens)
            if overlap > best_score:
                best_score = overlap
                best_entry = entry
        if best_entry is not None and best_score >= 1:
            return best_entry
    return None


def is_safe_launch_app(app_key: str | None) -> bool:
    """Return True iff `app_key` maps to a benign allowlisted or non-blocked Start Menu app."""
    if not app_key:
        return False
    norm = re.sub(r"\s+", " ", app_key.strip().lower())
    if _is_blocked_launch_target(norm, norm):
        return False
    if APP_CANONICAL_ALIASES.get(norm, norm) in SAFE_LAUNCH_APPS:
        return True
    return resolve_safe_app_spec(norm) is not None


def resolve_safe_app_executable(app_key: str) -> Path | None:
    """Resolve a strictly vetted app key to a verified local .exe path."""
    spec = resolve_safe_app_spec(app_key)
    if spec is None:
        return None
    direct_exe = spec.get("exe_path")
    if isinstance(direct_exe, Path) and direct_exe.is_file() and direct_exe.suffix.lower() == ".exe":
        if not _is_blocked_launch_target(str(spec.get("display") or app_key), direct_exe):
            return direct_exe
    for raw_cand in spec.get("exe_candidates", ()):
        expanded = Path(os.path.expandvars(raw_cand))
        if expanded.is_file() and expanded.suffix.lower() == ".exe":
            if not _is_blocked_launch_target(str(spec.get("display") or app_key), expanded):
                return expanded
    for name in spec.get("which_names", ()):
        found = shutil.which(name)
        if found and found.lower().endswith(".exe") and Path(found).is_file():
            p = Path(found)
            if not _is_blocked_launch_target(str(spec.get("display") or app_key), p):
                return p
    return None


def parse_direct_app_launch_goal(goal: str) -> tuple[str, bool] | None:
    """Parse pure app-launch goals (typed or spoken) into (app_key, force_new_window).

    Handles punctuation and spoken repetitions like 'Open, edge, open edge.',
    'open an edge browser', 'open bambu lab', or 'open a new edge window'.
    Matches curated allowlist aliases first, then benign installed Start Menu apps.
    Returns None for multi-step goals, blocked/security tools, or unknown phrases.
    """
    cleaned = re.sub(r"[.,!?;:]+", " ", (goal or "").lower())
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if not cleaned:
        return None
    # Multi-step / web / non-launch cues must stay in the full Vision loop
    if re.search(
        r"\b(and|then|search|type|write|click|scroll|highlight|without|http|www|tab|file|folder|link|url|page|email|message|send|delete)\b",
        cleaned,
    ) or any(tok in cleaned for tok in (".com", ".au", ".org", ".net", "://")):
        return None

    # Handle spoken repetitions ("open edge open edge") by taking the final open/launch clause
    matches = list(
        re.finditer(
            r"\b(?:open|launch|start|switch\s+to|focus|bring\s+up)\s+([a-z0-9 ]{1,48}?)(?=\s+(?:open|launch|start|switch\s+to|focus|bring\s+up)\b|$)",
            cleaned,
        )
    )
    if not matches:
        return None

    phrase = matches[-1].group(1).strip()
    phrase = re.sub(r"\bplease\b", "", phrase).strip()
    force_new = False
    if re.search(r"\bnew\b", phrase):
        force_new = True
        phrase = re.sub(r"\bnew\b", "", phrase).strip()
    # Strip optional leading articles & trailing generic nouns ("an edge browser" -> "edge")
    phrase = re.sub(r"^(?:a|an|the|my)\s+", "", phrase).strip()
    phrase = re.sub(r"\s+(?:browser|app|application|window|program)$", "", phrase).strip()
    phrase = re.sub(r"\s+", " ", phrase).strip()
    if not phrase or _is_blocked_launch_target(phrase, phrase):
        return None

    canonical = APP_CANONICAL_ALIASES.get(phrase)
    if canonical:
        return canonical, force_new
    if resolve_safe_app_spec(phrase) is not None:
        return phrase, force_new
    return None


def _focus_existing_app_window(process_names: tuple[str, ...]) -> bool:
    """Restore and focus an existing visible top-level window for a known process."""
    try:
        import win32con
        import win32gui
        import win32process
        import psutil
    except Exception:
        return False

    targets = {p.lower() for p in process_names}
    found_hwnd: list[int] = []

    def _enum_cb(hwnd: int, _extra: Any) -> bool:
        if found_hwnd or not win32gui.IsWindowVisible(hwnd):
            return True
        try:
            title = (win32gui.GetWindowText(hwnd) or "").strip()
            if not title:
                return True
            left, top, right, bottom = win32gui.GetWindowRect(hwnd)
            if (right - left) < 80 or (bottom - top) < 40:
                return True
            _, pid = win32process.GetWindowThreadProcessId(hwnd)
            proc = psutil.Process(pid).name().lower()
            if proc in targets:
                found_hwnd.append(hwnd)
                return False
        except Exception:
            return True
        return True

    try:
        win32gui.EnumWindows(_enum_cb, None)
        if not found_hwnd:
            return False
        hwnd = found_hwnd[0]
        if win32gui.IsIconic(hwnd):
            win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
        else:
            win32gui.ShowWindow(hwnd, win32con.SW_SHOW)
        try:
            # Alt-key nudge bypasses Windows foreground lock cleanly without UIPI elevation
            win32gui.SetForegroundWindow(hwnd)
        except Exception:
            return False
        return True
    except Exception:
        return False


VK_MAP: dict[str, tuple[int, bool]] = {
    "backspace": (0x08, False),
    "tab": (0x09, False),
    "enter": (0x0D, False),
    "return": (0x0D, False),
    "shift": (0x10, False),
    "lshift": (0xA0, False),
    "rshift": (0xA1, True),
    "ctrl": (0x11, False),
    "control": (0x11, False),
    "lctrl": (0xA2, False),
    "rctrl": (0xA3, True),
    "alt": (0x12, False),
    "lalt": (0xA4, False),
    "ralt": (0xA5, True),
    "pause": (0x13, False),
    "capslock": (0x14, False),
    "esc": (0x1B, False),
    "escape": (0x1B, False),
    "space": (0x20, False),
    "pageup": (0x21, True),
    "pagedown": (0x22, True),
    "end": (0x23, True),
    "home": (0x24, True),
    "left": (0x25, True),
    "up": (0x26, True),
    "right": (0x27, True),
    "down": (0x28, True),
    "printscreen": (0x2C, True),
    "insert": (0x2D, True),
    "delete": (0x2E, True),
    "del": (0x2E, True),
    "win": (0x5B, True),
    "lwin": (0x5B, True),
    "rwin": (0x5C, True),
    "f1": (0x70, False),
    "f2": (0x71, False),
    "f3": (0x72, False),
    "f4": (0x73, False),
    "f5": (0x74, False),
    "f6": (0x75, False),
    "f7": (0x76, False),
    "f8": (0x77, False),
    "f9": (0x78, False),
    "f10": (0x79, False),
    "f11": (0x7A, False),
    "f12": (0x7B, False),
    "numlock": (0x90, True),
    "scrolllock": (0x91, False),
    "apps": (0x5D, True),
    "menu": (0x5D, True),
    "contextmenu": (0x5D, True),
    "browser_back": (0xA6, True),
    "browser_forward": (0xA7, True),
    "browser_refresh": (0xA8, True),
    "volume_mute": (0xAD, True),
    "volume_down": (0xAE, True),
    "volume_up": (0xAF, True),
    "media_next": (0xB0, True),
    "media_prev": (0xB1, True),
    "media_play_pause": (0xB3, True),
    "numpad0": (0x60, False),
    "numpad1": (0x61, False),
    "numpad2": (0x62, False),
    "numpad3": (0x63, False),
    "numpad4": (0x64, False),
    "numpad5": (0x65, False),
    "numpad6": (0x66, False),
    "numpad7": (0x67, False),
    "numpad8": (0x68, False),
    "numpad9": (0x69, False),
    "multiply": (0x6A, False),
    "add": (0x6B, False),
    "subtract": (0x6D, False),
    "decimal": (0x6E, False),
    "divide": (0x6F, True),
    ";": (0xBA, False),
    "semicolon": (0xBA, False),
    "=": (0xBB, False),
    "equal": (0xBB, False),
    "plus": (0xBB, False),
    ",": (0xBC, False),
    "comma": (0xBC, False),
    "-": (0xBD, False),
    "minus": (0xBD, False),
    ".": (0xBE, False),
    "period": (0xBE, False),
    "/": (0xBF, False),
    "slash": (0xBF, False),
    "`": (0xC0, False),
    "grave": (0xC0, False),
    "backtick": (0xC0, False),
    "[": (0xDB, False),
    "lbracket": (0xDB, False),
    "\\": (0xDC, False),
    "backslash": (0xDC, False),
    "]": (0xDD, False),
    "rbracket": (0xDD, False),
    "'": (0xDE, False),
    "quote": (0xDE, False),
}


class _MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_void_p),
    ]


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_void_p),
    ]


class _HARDWAREINPUT(ctypes.Structure):
    _fields_ = [
        ("uMsg", wintypes.DWORD),
        ("wParamL", wintypes.WORD),
        ("wParamH", wintypes.WORD),
    ]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [
        ("mi", _MOUSEINPUT),
        ("ki", _KEYBDINPUT),
        ("hi", _HARDWAREINPUT),
    ]


class _INPUT(ctypes.Structure):
    _fields_ = [
        ("type", wintypes.DWORD),
        ("u", _INPUT_UNION),
    ]


@dataclass(frozen=True)
class ExecutionResult:
    executed: bool
    interrupted: bool
    elapsed_ms: float
    detail: str
    target_px: tuple[int, int] | None = None
    released_holds: tuple[str, ...] = ()


def resolve_vk(key_name: str) -> tuple[int, bool]:
    """Resolve a human-readable key name into (virtual_key, is_extended)."""
    raw = key_name.strip()
    norm = raw.lower().replace("-", "_").replace(" ", "_")
    if raw.lower() in VK_MAP:
        return VK_MAP[raw.lower()]
    if norm in VK_MAP:
        return VK_MAP[norm]
    # Common aliases emitted by Gemini Computer Use (including X11 keysyms)
    aliases = {
        "arrowup": "up",
        "arrowdown": "down",
        "arrowleft": "left",
        "arrowright": "right",
        "page_up": "pageup",
        "page_down": "pagedown",
        "prior": "pageup",
        "next": "pagedown",
        "super": "win",
        "super_l": "lwin",
        "super_r": "rwin",
        "meta": "win",
        "meta_l": "lwin",
        "meta_r": "rwin",
        "cmd": "win",
        "command": "win",
        "control_l": "lctrl",
        "control_r": "rctrl",
        "shift_l": "lshift",
        "shift_r": "rshift",
        "alt_l": "lalt",
        "alt_r": "ralt",
        "kp_enter": "enter",
        "iso_left_tab": "tab",
    }
    if norm in aliases:
        return VK_MAP[aliases[norm]]
    if len(raw) == 1:
        ch = raw.upper()
        if "A" <= ch <= "Z" or "0" <= ch <= "9":
            return ord(ch), False
        # Fallback to Win32 VkKeyScanW for single printable characters (typed for 64-bit safety)
        try:
            u32 = ctypes.windll.user32
            u32.VkKeyScanW.argtypes = [wintypes.WCHAR]
            u32.VkKeyScanW.restype = ctypes.c_short
            vk_scan = int(u32.VkKeyScanW(raw))
            if vk_scan != -1 and (vk_scan & 0xFF) != 0xFF:
                return int(vk_scan & 0xFF), False
        except Exception:
            pass
    raise ValueError(f"Unsupported key name: {key_name!r}")


def _resolve_monitor_safe(topology: DesktopTopology, monitor_id: str | None):
    if not monitor_id:
        return topology.primary_monitor()
    raw = monitor_id.strip()
    if raw.lower() in ("primary", "main", "default"):
        return topology.primary_monitor()
    try:
        return topology.get_monitor(raw)
    except KeyError:
        compact = raw.upper().replace(" ", "")
        for mon in topology.monitors:
            if mon.monitor_id.upper() == compact or mon.device_name.upper() == compact:
                return mon
        return topology.primary_monitor()


def _build_type_text_inputs(text: str, *, press_enter: bool = False) -> list[_INPUT]:
    """Encode literal UTF-16 text into Win32 SendInput events, mapping newlines/tabs to VK keys."""
    inputs: list[_INPUT] = []
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    enter_vk, _ = resolve_vk("enter")
    enter_scan = int(ctypes.windll.user32.MapVirtualKeyW(enter_vk, 0))
    tab_vk, _ = resolve_vk("tab")
    tab_scan = int(ctypes.windll.user32.MapVirtualKeyW(tab_vk, 0))
    for ch in normalized:
        if ch == "\n":
            inputs.append(_key_input(enter_vk, enter_scan, 0))
            inputs.append(_key_input(enter_vk, enter_scan, KEYEVENTF_KEYUP))
            continue
        if ch == "\t":
            inputs.append(_key_input(tab_vk, tab_scan, 0))
            inputs.append(_key_input(tab_vk, tab_scan, KEYEVENTF_KEYUP))
            continue
        code_units = ch.encode("utf-16-le")
        for i in range(0, len(code_units), 2):
            cu = int.from_bytes(code_units[i : i + 2], "little")
            inputs.append(_key_input(0, cu, KEYEVENTF_UNICODE))
            inputs.append(_key_input(0, cu, KEYEVENTF_UNICODE | KEYEVENTF_KEYUP))
    if press_enter:
        inputs.append(_key_input(enter_vk, enter_scan, 0))
        inputs.append(_key_input(enter_vk, enter_scan, KEYEVENTF_KEYUP))
    return inputs


def _send_inputs(items: list[_INPUT]) -> int:
    if not items:
        return 0
    arr = (_INPUT * len(items))(*items)
    user32 = ctypes.windll.user32
    sent = int(user32.SendInput(len(items), ctypes.byref(arr), ctypes.sizeof(_INPUT)))
    return sent


def _mouse_input(dx: int, dy: int, flags: int, mouse_data: int = 0) -> _INPUT:
    inp = _INPUT()
    inp.type = INPUT_MOUSE
    inp.u.mi = _MOUSEINPUT(
        dx=int(dx),
        dy=int(dy),
        mouseData=int(mouse_data) & 0xFFFFFFFF,
        dwFlags=int(flags),
        time=0,
        dwExtraInfo=ctypes.c_void_p(VISOR_EXTRA_INFO),
    )
    return inp


def _key_input(vk: int, scan: int, flags: int) -> _INPUT:
    inp = _INPUT()
    inp.type = INPUT_KEYBOARD
    inp.u.ki = _KEYBDINPUT(
        wVk=int(vk),
        wScan=int(scan),
        dwFlags=int(flags),
        time=0,
        dwExtraInfo=ctypes.c_void_p(VISOR_EXTRA_INFO),
    )
    return inp


def _button_flags(button: MouseButton) -> tuple[int, int, int]:
    if button == "left":
        return MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP, 0
    if button == "right":
        return MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP, 0
    if button == "middle":
        return MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP, 0
    if button == "x1":
        return MOUSEEVENTF_XDOWN, MOUSEEVENTF_XUP, XBUTTON1
    if button == "x2":
        return MOUSEEVENTF_XDOWN, MOUSEEVENTF_XUP, XBUTTON2
    raise ValueError(f"Unsupported mouse button: {button}")


def rasterize_draw_shapes(
    shapes: list[Any],
    monitor: Any,
    *,
    canvas_box: tuple[int, int, int, int] | None = None,
) -> list[list[tuple[int, int]]]:
    """Rasterize compact geometric shapes into physical monitor pixel strokes.

    Supports both array tuples (`["circle", cx, cy, r]`, `["oval", cx, cy, rx, ry]`,
    `["arc", cx, cy, r, start_deg, end_deg]`, `["rect", x1, y1, x2, y2]`,
    `["line", x1, y1, x2, y2]`, `["poly", x1, y1, x2, y2, ...]`) and dict objects.
    When `canvas_box` is provided and shape coords fit within 0..100, maps into a
    centered true-aspect pixel square inside `canvas_box` so circles stay round on
    ultrawide monitors and strokes stay strictly inside the target canvas.
    """
    parsed_items: list[tuple[str, list[float]]] = []
    max_coord = 0.0
    for item in shapes[:20]:
        kind = ""
        vals: list[float] = []
        if isinstance(item, (list, tuple)) and len(item) >= 3:
            kind = str(item[0]).strip().lower()
            try:
                vals = [float(v) for v in item[1:]]
            except Exception:
                continue
        elif isinstance(item, dict):
            kind = str(item.get("type") or item.get("shape") or "").strip().lower()
            try:
                if kind == "circle":
                    vals = [float(item["cx"]), float(item["cy"]), float(item["r"])]
                elif kind == "oval":
                    vals = [
                        float(item["cx"]),
                        float(item["cy"]),
                        float(item.get("rx", item.get("r", 20))),
                        float(item.get("ry", item.get("r", 20))),
                    ]
                elif kind == "arc":
                    vals = [
                        float(item["cx"]),
                        float(item["cy"]),
                        float(item["r"]),
                        float(item.get("start_deg", 20)),
                        float(item.get("end_deg", 160)),
                    ]
                elif kind in ("rect", "line"):
                    vals = [float(item["x1"]), float(item["y1"]), float(item["x2"]), float(item["y2"])]
                elif kind == "poly" and isinstance(item.get("points"), list):
                    for pt in item["points"]:
                        if isinstance(pt, (list, tuple)) and len(pt) >= 2:
                            vals.extend([float(pt[0]), float(pt[1])])
            except Exception:
                continue
        if not kind or not vals:
            continue
        # Track spatial coordinates (exclude arc angles at indices 3, 4)
        coord_slice = vals[:3] if kind == "arc" else vals
        if coord_slice:
            max_coord = max(max_coord, max(abs(v) for v in coord_slice))
        parsed_items.append((kind, vals))

    if not parsed_items:
        return []

    use_viewbox = canvas_box is not None and max_coord <= 100.5
    use_norm_in_box = canvas_box is not None and not use_viewbox and max_coord <= 1000.0
    if canvas_box is not None:
        bx1, by1 = normalized_to_monitor_px(monitor, canvas_box[0], canvas_box[1])
        bx2, by2 = normalized_to_monitor_px(monitor, canvas_box[2], canvas_box[3])
        if bx2 < bx1:
            bx1, bx2 = bx2, bx1
        if by2 < by1:
            by1, by2 = by2, by1
    else:
        bx1, by1 = monitor.bounds.left, monitor.bounds.top
        bx2, by2 = monitor.bounds.right - 1, monitor.bounds.bottom - 1

    bw = max(16.0, float(bx2 - bx1))
    bh = max(16.0, float(by2 - by1))
    side = min(bw, bh) * 0.92
    ox = (bx1 + bx2) / 2.0 - side / 2.0
    oy = (by1 + by2) / 2.0 - side / 2.0

    def _clamp_px(px: int, py: int) -> tuple[int, int]:
        return (
            max(bx1, min(bx2, int(px))),
            max(by1, min(by2, int(py))),
        )

    def _map_pt(u: float, v: float) -> tuple[int, int]:
        if use_viewbox:
            px = round(ox + (max(0.0, min(100.0, u)) / 100.0) * side)
            py = round(oy + (max(0.0, min(100.0, v)) / 100.0) * side)
            return _clamp_px(px, py)
        if use_norm_in_box:
            # Model emitted 0..999 coords while targeting a canvas_box: map proportionally inside canvas_box
            # instead of clamping y < box.top flat against the upper edge.
            px = round(ox + (max(0.0, min(999.0, u)) / 999.0) * side)
            py = round(oy + (max(0.0, min(999.0, v)) / 999.0) * side)
            return _clamp_px(px, py)
        px, py = normalized_to_monitor_px(monitor, max(0.0, min(999.0, u)), max(0.0, min(999.0, v)))
        return _clamp_px(px, py)

    aspect = monitor.bounds.height / float(max(1, monitor.bounds.width))
    uniform_box = use_viewbox or use_norm_in_box
    strokes: list[list[tuple[int, int]]] = []
    for kind, v in parsed_items:
        if kind == "circle" and len(v) >= 3:
            cx, cy, r = v[0], v[1], max(1.0, v[2])
            rx = r if uniform_box else (r * aspect)
            ry = r
            steps = 28 if r >= 12 else 14
            strokes.append(
                [
                    _map_pt(
                        cx + rx * math.cos(2.0 * math.pi * i / steps),
                        cy + ry * math.sin(2.0 * math.pi * i / steps),
                    )
                    for i in range(steps + 1)
                ]
            )
        elif kind == "oval" and len(v) >= 4:
            cx, cy, rx, ry = v[0], v[1], max(1.0, v[2]), max(1.0, v[3])
            steps = 28
            strokes.append(
                [
                    _map_pt(
                        cx + rx * math.cos(2.0 * math.pi * i / steps),
                        cy + ry * math.sin(2.0 * math.pi * i / steps),
                    )
                    for i in range(steps + 1)
                ]
            )
        elif kind == "arc" and len(v) >= 5:
            cx, cy, r, a0, a1 = v[0], v[1], max(1.0, v[2]), v[3], v[4]
            rx = r if uniform_box else (r * aspect)
            ry = r
            steps = 18
            strokes.append(
                [
                    _map_pt(
                        cx + rx * math.cos(math.radians(a0 + (a1 - a0) * i / steps)),
                        cy + ry * math.sin(math.radians(a0 + (a1 - a0) * i / steps)),
                    )
                    for i in range(steps + 1)
                ]
            )
        elif kind == "rect" and len(v) >= 4:
            rx1, ry1, rx2, ry2 = v[0], v[1], v[2], v[3]
            strokes.append(
                [
                    _map_pt(rx1, ry1),
                    _map_pt(rx2, ry1),
                    _map_pt(rx2, ry2),
                    _map_pt(rx1, ry2),
                    _map_pt(rx1, ry1),
                ]
            )
        elif kind == "line" and len(v) >= 4:
            strokes.append([_map_pt(v[0], v[1]), _map_pt(v[2], v[3])])
        elif kind == "poly" and len(v) >= 4:
            pts = [_map_pt(v[i], v[i + 1]) for i in range(0, len(v) - 1, 2)]
            if pts:
                strokes.append(pts)
    return strokes


def _sample_svg_quad(
    p0: tuple[float, float], p1: tuple[float, float], p2: tuple[float, float], steps: int = 12
) -> list[tuple[float, float]]:
    pts: list[tuple[float, float]] = []
    for i in range(1, steps + 1):
        t = i / steps
        mt = 1.0 - t
        pts.append(
            (
                mt * mt * p0[0] + 2.0 * mt * t * p1[0] + t * t * p2[0],
                mt * mt * p0[1] + 2.0 * mt * t * p1[1] + t * t * p2[1],
            )
        )
    return pts


def _sample_svg_cubic(
    p0: tuple[float, float],
    p1: tuple[float, float],
    p2: tuple[float, float],
    p3: tuple[float, float],
    steps: int = 14,
) -> list[tuple[float, float]]:
    pts: list[tuple[float, float]] = []
    for i in range(1, steps + 1):
        t = i / steps
        mt = 1.0 - t
        pts.append(
            (
                mt**3 * p0[0] + 3.0 * mt**2 * t * p1[0] + 3.0 * mt * t**2 * p2[0] + t**3 * p3[0],
                mt**3 * p0[1] + 3.0 * mt**2 * t * p1[1] + 3.0 * mt * t**2 * p2[1] + t**3 * p3[1],
            )
        )
    return pts


def _parse_svg_path_d(d: str) -> list[list[tuple[float, float]]]:
    """Parse SVG path `d` attribute (M/L/H/V/Q/C/T/S/A/Z) into float coordinate strokes."""
    tokens = re.findall(r"[MmLlHhVvQqCcTtSsAaZz]|[-+]?(?:\d*\.\d+|\d+)(?:[eE][-+]?\d+)?", d or "")
    strokes: list[list[tuple[float, float]]] = []
    cur: list[tuple[float, float]] = []
    cx, cy = 0.0, 0.0
    sx, sy = 0.0, 0.0
    last_ctrl: tuple[float, float] | None = None
    cmd = ""
    i = 0

    def _f() -> float:
        nonlocal i
        v = float(tokens[i])
        i += 1
        return v

    while i < len(tokens):
        if re.match(r"^[A-Za-z]$", tokens[i]):
            cmd = tokens[i]
            i += 1
            if cmd in ("Z", "z"):
                if cur:
                    cur.append((sx, sy))
                    cx, cy = sx, sy
                last_ctrl = None
            continue
        if not cmd:
            break
        try:
            if cmd in ("M", "m"):
                x, y = _f(), _f()
                if cmd == "m":
                    x += cx
                    y += cy
                if len(cur) >= 2:
                    strokes.append(cur)
                cur = [(x, y)]
                cx, cy = x, y
                sx, sy = x, y
                last_ctrl = None
                cmd = "L" if cmd == "M" else "l"
            elif cmd in ("L", "l"):
                x, y = _f(), _f()
                if cmd == "l":
                    x += cx
                    y += cy
                if not cur:
                    cur = [(cx, cy)]
                cur.append((x, y))
                cx, cy = x, y
                last_ctrl = None
            elif cmd in ("H", "h"):
                x = _f()
                if cmd == "h":
                    x += cx
                if not cur:
                    cur = [(cx, cy)]
                cur.append((x, cy))
                cx = x
                last_ctrl = None
            elif cmd in ("V", "v"):
                y = _f()
                if cmd == "v":
                    y += cy
                if not cur:
                    cur = [(cx, cy)]
                cur.append((cx, y))
                cy = y
                last_ctrl = None
            elif cmd in ("Q", "q"):
                x1, y1, x2, y2 = _f(), _f(), _f(), _f()
                if cmd == "q":
                    x1, y1, x2, y2 = cx + x1, cy + y1, cx + x2, cy + y2
                if not cur:
                    cur = [(cx, cy)]
                cur.extend(_sample_svg_quad((cx, cy), (x1, y1), (x2, y2)))
                last_ctrl = (x1, y1)
                cx, cy = x2, y2
            elif cmd in ("T", "t"):
                x2, y2 = _f(), _f()
                if cmd == "t":
                    x2, y2 = cx + x2, cy + y2
                rx1, ry1 = (2 * cx - last_ctrl[0], 2 * cy - last_ctrl[1]) if last_ctrl else (cx, cy)
                if not cur:
                    cur = [(cx, cy)]
                cur.extend(_sample_svg_quad((cx, cy), (rx1, ry1), (x2, y2)))
                last_ctrl = (rx1, ry1)
                cx, cy = x2, y2
            elif cmd in ("C", "c"):
                x1, y1, x2, y2, x3, y3 = _f(), _f(), _f(), _f(), _f(), _f()
                if cmd == "c":
                    x1, y1, x2, y2, x3, y3 = cx + x1, cy + y1, cx + x2, cy + y2, cx + x3, cy + y3
                if not cur:
                    cur = [(cx, cy)]
                cur.extend(_sample_svg_cubic((cx, cy), (x1, y1), (x2, y2), (x3, y3)))
                last_ctrl = (x2, y2)
                cx, cy = x3, y3
            elif cmd in ("S", "s"):
                x2, y2, x3, y3 = _f(), _f(), _f(), _f()
                if cmd == "s":
                    x2, y2, x3, y3 = cx + x2, cy + y2, cx + x3, cy + y3
                rx1, ry1 = (2 * cx - last_ctrl[0], 2 * cy - last_ctrl[1]) if last_ctrl else (cx, cy)
                if not cur:
                    cur = [(cx, cy)]
                cur.extend(_sample_svg_cubic((cx, cy), (rx1, ry1), (x2, y2), (x3, y3)))
                last_ctrl = (x2, y2)
                cx, cy = x3, y3
            elif cmd in ("A", "a"):
                rx, ry, _rot, _large, sweep, x2, y2 = _f(), _f(), _f(), _f(), _f(), _f(), _f()
                if cmd == "a":
                    x2, y2 = cx + x2, cy + y2
                if not cur:
                    cur = [(cx, cy)]
                mx, my = (cx + x2) / 2.0, (cy + y2) / 2.0
                dx, dy = x2 - cx, y2 - cy
                dist = max(1e-3, math.hypot(dx, dy))
                bulge = min(max(abs(rx), abs(ry), dist * 0.35), dist * 0.85) * (1.0 if sweep > 0 else -1.0)
                nx, ny = -dy / dist, dx / dist
                cur.extend(_sample_svg_quad((cx, cy), (mx + nx * bulge, my + ny * bulge), (x2, y2)))
                last_ctrl = None
                cx, cy = x2, y2
            else:
                i += 1
        except (IndexError, ValueError):
            break
    if len(cur) >= 2:
        strokes.append(cur)
    return strokes


def parse_svg_to_px_strokes(
    svg_text: str,
    monitor: Any,
    *,
    canvas_box: tuple[int, int, int, int] | None = None,
) -> list[list[tuple[int, int]]]:
    """Parse an <svg viewBox="..."> line drawing into physical pixel strokes inside canvas_box.

    Pure Python (xml.etree.ElementTree + regex fallback for partially truncated tags).
    Preserves true 1:1 pixel aspect ratio even on 3440x1440 ultrawide monitors.
    """
    text = (svg_text or "").strip()
    if not text:
        return []

    vb = (0.0, 0.0, 100.0, 100.0)
    vb_m = re.search(r'viewBox\s*=\s*["\']([^"\']+)["\']', text, flags=re.IGNORECASE)
    if vb_m:
        nums = [float(x) for x in re.findall(r"[-+]?(?:\d*\.\d+|\d+)", vb_m.group(1))]
        if len(nums) == 4 and nums[2] > 0 and nums[3] > 0:
            vb = (nums[0], nums[1], nums[2], nums[3])

    elements: list[tuple[str, dict[str, str]]] = []
    svg_m = re.search(r"<svg\b[^>]*>.*?</svg>", text, flags=re.DOTALL | re.IGNORECASE)
    if svg_m:
        try:
            root = ET.fromstring(svg_m.group(0))
            for el in root.iter():
                tag = el.tag.split("}")[-1].lower()
                if tag in ("circle", "ellipse", "rect", "line", "polygon", "polyline", "path"):
                    elements.append((tag, dict(el.attrib)))
        except Exception:
            elements = []

    if not elements:
        # Regex recovery if the SVG closing tag or an attribute was truncated
        for tag_m in re.finditer(
            r"<(circle|ellipse|rect|line|polygon|polyline|path)\b([^>]*?)/?>",
            text,
            flags=re.IGNORECASE | re.DOTALL,
        ):
            tag = tag_m.group(1).lower()
            attr_str = tag_m.group(2)
            attrs = {
                k.lower(): v
                for k, v in re.findall(r'([a-zA-Z0-9_-]+)\s*=\s*["\']([^"\']*)["\']', attr_str)
            }
            if attrs:
                elements.append((tag, attrs))

    raw_strokes: list[list[tuple[float, float]]] = []
    for tag, a in elements[:32]:
        try:
            if tag == "circle":
                cx, cy, r = float(a.get("cx", 50)), float(a.get("cy", 50)), float(a.get("r", 10))
                if r > 0:
                    n = 28 if r >= 8 else 14
                    raw_strokes.append(
                        [
                            (cx + r * math.cos(2.0 * math.pi * k / n), cy + r * math.sin(2.0 * math.pi * k / n))
                            for k in range(n + 1)
                        ]
                    )
            elif tag == "ellipse":
                cx, cy = float(a.get("cx", 50)), float(a.get("cy", 50))
                rx, ry = float(a.get("rx", 10)), float(a.get("ry", 10))
                if rx > 0 and ry > 0:
                    raw_strokes.append(
                        [
                            (cx + rx * math.cos(2.0 * math.pi * k / 28), cy + ry * math.sin(2.0 * math.pi * k / 28))
                            for k in range(29)
                        ]
                    )
            elif tag == "rect":
                x, y = float(a.get("x", 0)), float(a.get("y", 0))
                w, h = float(a.get("width", 0)), float(a.get("height", 0))
                if w > 0 and h > 0:
                    raw_strokes.append([(x, y), (x + w, y), (x + w, y + h), (x, y + h), (x, y)])
            elif tag == "line":
                raw_strokes.append(
                    [(float(a.get("x1", 0)), float(a.get("y1", 0))), (float(a.get("x2", 0)), float(a.get("y2", 0)))]
                )
            elif tag in ("polygon", "polyline"):
                nums = [float(x) for x in re.findall(r"[-+]?(?:\d*\.\d+|\d+)", a.get("points", ""))]
                pts = [(nums[k], nums[k + 1]) for k in range(0, len(nums) - 1, 2)]
                if len(pts) >= 2:
                    if tag == "polygon":
                        pts.append(pts[0])
                    raw_strokes.append(pts)
            elif tag == "path":
                raw_strokes.extend(_parse_svg_path_d(a.get("d", "")))
        except Exception:
            continue

    if not raw_strokes:
        return []

    if canvas_box is not None:
        bx1, by1 = normalized_to_monitor_px(monitor, canvas_box[0], canvas_box[1])
        bx2, by2 = normalized_to_monitor_px(monitor, canvas_box[2], canvas_box[3])
        if bx2 < bx1:
            bx1, bx2 = bx2, bx1
        if by2 < by1:
            by1, by2 = by2, by1
    else:
        bx1, by1 = monitor.bounds.left, monitor.bounds.top
        bx2, by2 = monitor.bounds.right - 1, monitor.bounds.bottom - 1

    bw = max(16.0, float(bx2 - bx1))
    bh = max(16.0, float(by2 - by1))
    vx, vy, vw, vh = vb
    scale = min((bw * 0.90) / max(1.0, vw), (bh * 0.90) / max(1.0, vh))
    ox = (bx1 + bx2) / 2.0 - (vw * scale) / 2.0
    oy = (by1 + by2) / 2.0 - (vh * scale) / 2.0

    px_strokes: list[list[tuple[int, int]]] = []
    for st in raw_strokes[:32]:
        mapped: list[tuple[int, int]] = []
        for x, y in st:
            px = max(bx1, min(bx2, round(ox + (x - vx) * scale)))
            py = max(by1, min(by2, round(oy + (y - vy) * scale)))
            if not mapped or mapped[-1] != (px, py):
                mapped.append((px, py))
        if len(mapped) >= 2:
            px_strokes.append(mapped)
    return px_strokes


class Win32InputExecutor:
    """Executes discrete DesktopActions via documented Win32 SendInput with conflict guard."""

    def __init__(
        self,
        ledger: HeldInputLedger,
        *,
        physical_takeover_px: int = 15,
    ) -> None:
        self.ledger = ledger
        self.physical_takeover_px = physical_takeover_px
        self._last_synthetic_cursor: tuple[int, int] | None = None
        self._last_synthetic_ts_ns: int = 0

    def detect_physical_mouse_conflict(self) -> tuple[bool, float]:
        """Detect if the user moved the physical mouse away while Visor is actively driving."""
        if self._last_synthetic_cursor is None:
            return False, 0.0
        # Only flag conflict if our last synthetic move was recent (< 2.5 seconds)
        age_ms = (time.perf_counter_ns() - self._last_synthetic_ts_ns) / 1_000_000.0
        if age_ms > 2500.0:
            return False, 0.0
        cx, cy = query_cursor_physical_pos()
        lx, ly = self._last_synthetic_cursor
        dist = math.hypot(cx - lx, cy - ly)
        return dist >= float(self.physical_takeover_px), round(dist, 1)

    def clear_synthetic_tracking(self) -> None:
        self._last_synthetic_cursor = None
        self._last_synthetic_ts_ns = 0

    def get_synthetic_cursor_state(self) -> tuple[tuple[int, int] | None, int]:
        return self._last_synthetic_cursor, self._last_synthetic_ts_ns

    def release_all_holds(self, *, dry_run: bool = False) -> list[ReleaseEvent]:
        """Atomically unwind every held mouse button and key in reverse order."""
        plan = self.ledger.drain_release_plan()
        self.clear_synthetic_tracking()
        if dry_run or not plan:
            return plan

        inputs: list[_INPUT] = []
        for ev in plan:
            if ev.kind == "mouse_up":
                _, up_flag, data = _button_flags(ev.target)  # type: ignore[arg-type]
                inputs.append(_mouse_input(0, 0, up_flag, data))
            else:
                vk, ext = resolve_vk(ev.target)
                scan = int(ctypes.windll.user32.MapVirtualKeyW(vk, 0))
                flags = KEYEVENTF_KEYUP | (KEYEVENTF_EXTENDEDKEY if ext else 0)
                inputs.append(_key_input(vk, scan, flags))
        _send_inputs(inputs)
        return plan

    def execute(
        self,
        action: DesktopAction,
        topology: DesktopTopology,
        *,
        dry_run: bool = True,
        check_conflict: bool = True,
        abort_event: threading.Event | None = None,
    ) -> ExecutionResult:
        t0 = time.perf_counter_ns()

        if abort_event is not None and abort_event.is_set():
            released = self.release_all_holds(dry_run=dry_run)
            return ExecutionResult(
                executed=False,
                interrupted=True,
                elapsed_ms=round((time.perf_counter_ns() - t0) / 1_000_000.0, 3),
                detail="Aborted before execution; holds released.",
                released_holds=tuple(f"{r.kind}:{r.target}" for r in released),
            )

        if check_conflict and not dry_run:
            conflict, dist = self.detect_physical_mouse_conflict()
            if conflict:
                released = self.release_all_holds(dry_run=False)
                return ExecutionResult(
                    executed=False,
                    interrupted=True,
                    elapsed_ms=round((time.perf_counter_ns() - t0) / 1_000_000.0, 3),
                    detail=f"Interrupted by physical mouse movement ({dist} px divergence); holds released.",
                    released_holds=tuple(f"{r.kind}:{r.target}" for r in released),
                )

        target_px: tuple[int, int] | None = None
        if action.x_norm is not None and action.y_norm is not None:
            mon = _resolve_monitor_safe(topology, action.monitor_id)
            target_px = normalized_to_monitor_px(mon, action.x_norm, action.y_norm)

        if dry_run:
            # Update held-input simulation cleanly only if explicitly testing; dry_run never touches OS.
            return ExecutionResult(
                executed=False,
                interrupted=False,
                elapsed_ms=round((time.perf_counter_ns() - t0) / 1_000_000.0, 3),
                detail=f"Dry-run simulated {action.kind.value} (no OS input injected).",
                target_px=target_px,
            )

        # Live SendInput path (only reached when user explicitly armed Visor AND policy allowed).
        kind = action.kind
        sent_count: int | None = None
        if kind == ActionKind.MOVE_ABS:
            if target_px is None:
                raise ValueError("move_abs requires x_norm and y_norm")
            sent_count = self._move_abs(topology, target_px)
        elif kind == ActionKind.MOVE_REL:
            dx = int(action.dx_px or 0)
            dy = int(action.dy_px or 0)
            sent_count = _send_inputs([_mouse_input(dx, dy, MOUSEEVENTF_MOVE)])
            self._record_cursor()
        elif kind in (
            ActionKind.CLICK,
            ActionKind.DOUBLE_CLICK,
            ActionKind.TRIPLE_CLICK,
            ActionKind.RIGHT_CLICK,
            ActionKind.MIDDLE_CLICK,
        ):
            if target_px is not None:
                self._move_abs(topology, target_px)
            btn: MouseButton = action.button
            clicks = 1
            if kind == ActionKind.DOUBLE_CLICK:
                clicks = 2
            elif kind == ActionKind.TRIPLE_CLICK:
                clicks = 3
            elif kind == ActionKind.RIGHT_CLICK:
                btn = "right"
            elif kind == ActionKind.MIDDLE_CLICK:
                btn = "middle"
            down_f, up_f, data = _button_flags(btn)
            seq: list[_INPUT] = []
            for _ in range(clicks):
                seq.append(_mouse_input(0, 0, down_f, data))
                seq.append(_mouse_input(0, 0, up_f, data))
            sent_count = _send_inputs(seq)
            self._record_cursor()
        elif kind == ActionKind.MOUSE_DOWN:
            if target_px is not None:
                self._move_abs(topology, target_px)
            down_f, _, data = _button_flags(action.button)
            self.ledger.record_mouse_down(action.button)
            sent_count = _send_inputs([_mouse_input(0, 0, down_f, data)])
            if sent_count == 0:
                self.ledger.record_mouse_up(action.button)
            self._record_cursor()
        elif kind == ActionKind.MOUSE_UP:
            if target_px is not None:
                self._move_abs(topology, target_px)
            _, up_f, data = _button_flags(action.button)
            sent_count = _send_inputs([_mouse_input(0, 0, up_f, data)])
            self.ledger.record_mouse_up(action.button)
            self._record_cursor()
        elif kind == ActionKind.DRAG:
            if target_px is None or action.end_x_norm is None or action.end_y_norm is None:
                raise ValueError("drag requires start (x_norm, y_norm) and end (end_x_norm, end_y_norm)")
            end_mon = _resolve_monitor_safe(topology, action.end_monitor_id or action.monitor_id)
            end_px = normalized_to_monitor_px(end_mon, action.end_x_norm, action.end_y_norm)
            down_f, up_f, data = _button_flags(action.button)
            self._move_abs(topology, target_px)
            self.ledger.record_mouse_down(action.button)
            interrupted_mid_drag = False
            try:
                sent_count = _send_inputs([_mouse_input(0, 0, down_f, data)])
                steps = 8
                for i in range(1, steps + 1):
                    if abort_event is not None and abort_event.is_set():
                        interrupted_mid_drag = True
                        break
                    if check_conflict:
                        conflict, _ = self.detect_physical_mouse_conflict()
                        if conflict:
                            interrupted_mid_drag = True
                            break
                    ix = round(target_px[0] + (end_px[0] - target_px[0]) * (i / steps))
                    iy = round(target_px[1] + (end_px[1] - target_px[1]) * (i / steps))
                    self._move_abs(topology, (ix, iy))
                    time.sleep(0.008)
            finally:
                _send_inputs([_mouse_input(0, 0, up_f, data)])
                self.ledger.record_mouse_up(action.button)
            if interrupted_mid_drag:
                released = self.release_all_holds(dry_run=False)
                return ExecutionResult(
                    executed=False,
                    interrupted=True,
                    elapsed_ms=round((time.perf_counter_ns() - t0) / 1_000_000.0, 3),
                    detail="Drag interrupted mid-flight by user/stop; button released cleanly.",
                    target_px=target_px,
                    released_holds=tuple(f"{r.kind}:{r.target}" for r in released),
                )
        elif kind == ActionKind.DRAW_PATH:
            mon = _resolve_monitor_safe(topology, action.monitor_id)
            px_strokes: list[list[tuple[int, int]]] = []
            if action.svg:
                px_strokes.extend(
                    parse_svg_to_px_strokes(action.svg, mon, canvas_box=action.canvas_box)
                )
            if action.shapes:
                px_strokes.extend(
                    rasterize_draw_shapes(action.shapes, mon, canvas_box=action.canvas_box)
                )
            for raw_stroke in action.strokes[:16]:
                pts = [
                    normalized_to_monitor_px(
                        mon,
                        max(0, min(999, int(p[0]))),
                        max(0, min(999, int(p[1]))),
                    )
                    for p in raw_stroke[:64]
                    if len(p) >= 2
                ]
                if pts:
                    px_strokes.append(pts)
            if not px_strokes:
                raise ValueError("draw_path requires non-empty svg, strokes, or shapes")
            down_f, up_f, data = _button_flags(action.button)
            interrupted_mid_draw = False
            sent_total = 0
            for pts in px_strokes[:32]:
                if not pts:
                    continue
                if abort_event is not None and abort_event.is_set():
                    interrupted_mid_draw = True
                    break
                if check_conflict:
                    conflict, _ = self.detect_physical_mouse_conflict()
                    if conflict:
                        interrupted_mid_draw = True
                        break
                self._move_abs(topology, pts[0])
                time.sleep(0.008)
                self.ledger.record_mouse_down(action.button)
                try:
                    sent_total += _send_inputs([_mouse_input(0, 0, down_f, data)])
                    if len(pts) == 1:
                        time.sleep(0.012)
                    for idx in range(len(pts) - 1):
                        p0 = pts[idx]
                        p1 = pts[idx + 1]
                        seg_dist = math.hypot(p1[0] - p0[0], p1[1] - p0[1])
                        substeps = max(1, min(12, int(round(seg_dist / 22.0))))
                        for s_i in range(1, substeps + 1):
                            if abort_event is not None and abort_event.is_set():
                                interrupted_mid_draw = True
                                break
                            if check_conflict:
                                conflict, _ = self.detect_physical_mouse_conflict()
                                if conflict:
                                    interrupted_mid_draw = True
                                    break
                            ix = round(p0[0] + (p1[0] - p0[0]) * (s_i / substeps))
                            iy = round(p0[1] + (p1[1] - p0[1]) * (s_i / substeps))
                            self._move_abs(topology, (ix, iy))
                            time.sleep(0.002)
                        if interrupted_mid_draw:
                            break
                finally:
                    _send_inputs([_mouse_input(0, 0, up_f, data)])
                    self.ledger.record_mouse_up(action.button)
                if interrupted_mid_draw:
                    break
                time.sleep(0.010)
            sent_count = sent_total
            if interrupted_mid_draw:
                released = self.release_all_holds(dry_run=False)
                return ExecutionResult(
                    executed=False,
                    interrupted=True,
                    elapsed_ms=round((time.perf_counter_ns() - t0) / 1_000_000.0, 3),
                    detail="Drawing interrupted mid-stroke by user/stop; button released cleanly.",
                    target_px=target_px,
                    released_holds=tuple(f"{r.kind}:{r.target}" for r in released),
                )
        elif kind == ActionKind.SCROLL:
            if target_px is not None:
                self._move_abs(topology, target_px)
            direction = action.direction or "down"
            detents = max(1, round(action.magnitude_px / 100.0))
            delta = detents * WHEEL_DELTA
            if direction == "up":
                sent_count = _send_inputs([_mouse_input(0, 0, MOUSEEVENTF_WHEEL, delta)])
            elif direction == "down":
                sent_count = _send_inputs([_mouse_input(0, 0, MOUSEEVENTF_WHEEL, -delta)])
            elif direction == "right":
                sent_count = _send_inputs([_mouse_input(0, 0, MOUSEEVENTF_HWHEEL, delta)])
            elif direction == "left":
                sent_count = _send_inputs([_mouse_input(0, 0, MOUSEEVENTF_HWHEEL, -delta)])
        elif kind == ActionKind.KEY_PRESS:
            if not action.key:
                raise ValueError("key_press requires key")
            vk, ext = resolve_vk(action.key)
            scan = int(ctypes.windll.user32.MapVirtualKeyW(vk, 0))
            ext_f = KEYEVENTF_EXTENDEDKEY if ext else 0
            sent_count = _send_inputs(
                [_key_input(vk, scan, ext_f), _key_input(vk, scan, ext_f | KEYEVENTF_KEYUP)]
            )
        elif kind == ActionKind.KEY_DOWN:
            if not action.key:
                raise ValueError("key_down requires key")
            vk, ext = resolve_vk(action.key)
            scan = int(ctypes.windll.user32.MapVirtualKeyW(vk, 0))
            ext_f = KEYEVENTF_EXTENDEDKEY if ext else 0
            self.ledger.record_key_down(action.key)
            sent_count = _send_inputs([_key_input(vk, scan, ext_f)])
            if sent_count == 0:
                self.ledger.record_key_up(action.key)
        elif kind == ActionKind.KEY_UP:
            if not action.key:
                raise ValueError("key_up requires key")
            vk, ext = resolve_vk(action.key)
            scan = int(ctypes.windll.user32.MapVirtualKeyW(vk, 0))
            ext_f = KEYEVENTF_EXTENDEDKEY if ext else 0
            sent_count = _send_inputs([_key_input(vk, scan, ext_f | KEYEVENTF_KEYUP)])
            self.ledger.record_key_up(action.key)
        elif kind == ActionKind.HOTKEY:
            if not action.keys:
                raise ValueError("hotkey requires non-empty keys list")
            resolved = [(k, *resolve_vk(k)) for k in action.keys]
            sent_total = 0
            try:
                for k, vk, ext in resolved:
                    scan = int(ctypes.windll.user32.MapVirtualKeyW(vk, 0))
                    self.ledger.record_key_down(k)
                    sent_total += _send_inputs([_key_input(vk, scan, KEYEVENTF_EXTENDEDKEY if ext else 0)])
            finally:
                for k, vk, ext in reversed(resolved):
                    scan = int(ctypes.windll.user32.MapVirtualKeyW(vk, 0))
                    _send_inputs(
                        [_key_input(vk, scan, KEYEVENTF_KEYUP | (KEYEVENTF_EXTENDEDKEY if ext else 0))]
                    )
                    self.ledger.record_key_up(k)
            sent_count = sent_total
        elif kind == ActionKind.TYPE_TEXT:
            if target_px is not None:
                self._move_abs(topology, target_px)
                down_f, up_f, data = _button_flags("left")
                _send_inputs([_mouse_input(0, 0, down_f, data), _mouse_input(0, 0, up_f, data)])
                self._record_cursor()
                time.sleep(0.025)
            text = action.text or ""
            is_start_search = (action.expected_process or "").lower() in (
                "searchhost.exe",
                "startmenuexperiencehost.exe",
                "searchapp.exe",
            )
            if action.press_enter and is_start_search and text:
                # Type into Windows Start Search first, pause ~350ms for top match to populate, then Enter
                text_inputs = _build_type_text_inputs(text, press_enter=False)
                sent_count = _send_inputs(text_inputs) if text_inputs else 1
                if sent_count > 0:
                    deadline = time.monotonic() + 0.35
                    aborted = False
                    while time.monotonic() < deadline:
                        if abort_event is not None and abort_event.is_set():
                            aborted = True
                            break
                        time.sleep(0.02)
                    if not aborted:
                        enter_inputs = _build_type_text_inputs("", press_enter=True)
                        sent_count += _send_inputs(enter_inputs) if enter_inputs else 0
            else:
                inputs = _build_type_text_inputs(text, press_enter=action.press_enter)
                sent_count = _send_inputs(inputs) if inputs else 1
        elif kind == ActionKind.LAUNCH_APP:
            app_key = (action.app_name or "").strip().lower()
            spec = resolve_safe_app_spec(app_key)
            if spec is None:
                return ExecutionResult(
                    executed=False,
                    interrupted=False,
                    elapsed_ms=round((time.perf_counter_ns() - t0) / 1_000_000.0, 3),
                    detail=f"App '{action.app_name}' is not in the allowlisted safe-launch catalog.",
                )
            display_name = str(spec["display"])
            proc_names: tuple[str, ...] = tuple(spec["process_names"])
            if not action.force_new_window and _focus_existing_app_window(proc_names):
                return ExecutionResult(
                    executed=True,
                    interrupted=False,
                    elapsed_ms=round((time.perf_counter_ns() - t0) / 1_000_000.0, 3),
                    detail=f"Focused existing {display_name} window.",
                )
            exe_path = resolve_safe_app_executable(app_key)
            if exe_path is None:
                return ExecutionResult(
                    executed=False,
                    interrupted=False,
                    elapsed_ms=round((time.perf_counter_ns() - t0) / 1_000_000.0, 3),
                    detail=f"{display_name} executable not found at standard Windows paths.",
                )
            # Safe direct Popen of verified first-party binary (shell=False, zero untrusted args)
            subprocess.Popen([str(exe_path)], close_fds=True)
            return ExecutionResult(
                executed=True,
                interrupted=False,
                elapsed_ms=round((time.perf_counter_ns() - t0) / 1_000_000.0, 3),
                detail=f"Launched {display_name}.",
            )
        elif kind == ActionKind.WAIT:
            remaining_s = min(action.wait_ms, 5000) / 1000.0
            deadline = time.monotonic() + remaining_s
            while time.monotonic() < deadline:
                if abort_event is not None and abort_event.is_set():
                    return ExecutionResult(
                        executed=False,
                        interrupted=True,
                        elapsed_ms=round((time.perf_counter_ns() - t0) / 1_000_000.0, 3),
                        detail="Wait interrupted immediately by stop/conflict.",
                        target_px=target_px,
                    )
                time.sleep(min(0.015, max(0.0, deadline - time.monotonic())))
        else:
            return ExecutionResult(
                executed=False,
                interrupted=False,
                elapsed_ms=round((time.perf_counter_ns() - t0) / 1_000_000.0, 3),
                detail=f"Non-input action '{kind.value}' handled outside SendInput.",
                target_px=target_px,
            )

        if sent_count == 0:
            return ExecutionResult(
                executed=False,
                interrupted=False,
                elapsed_ms=round((time.perf_counter_ns() - t0) / 1_000_000.0, 3),
                detail=f"SendInput returned 0 for {kind.value} (likely blocked by Windows UIPI / security boundary).",
                target_px=target_px,
            )

        return ExecutionResult(
            executed=True,
            interrupted=False,
            elapsed_ms=round((time.perf_counter_ns() - t0) / 1_000_000.0, 3),
            detail=f"Executed {kind.value}.",
            target_px=target_px,
        )

    def _move_abs(self, topology: DesktopTopology, target_px: tuple[int, int]) -> int:
        ax, ay = physical_px_to_virtual_desk_abs(topology.virtual_bounds, target_px[0], target_px[1])
        sent = _send_inputs(
            [
                _mouse_input(
                    ax,
                    ay,
                    MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK,
                )
            ]
        )
        self._last_synthetic_cursor = target_px
        self._last_synthetic_ts_ns = time.perf_counter_ns()
        return sent

    def _record_cursor(self) -> None:
        self._last_synthetic_cursor = query_cursor_physical_pos()
        self._last_synthetic_ts_ns = time.perf_counter_ns()
