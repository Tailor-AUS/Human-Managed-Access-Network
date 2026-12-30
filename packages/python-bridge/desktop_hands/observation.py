"""Read-only Windows desktop observation, frame encoding, focus inspection, and local OCR.

Phase 0 uses already-installed Python libraries (mss, pywin32, OpenCV, Pillow,
pywinauto/comtypes, and built-in WinRT OCR) with zero package installs and zero
disk persistence of desktop screenshots. Phase 2 plugs native C# WGC/DXGI into
the same CapturedFrame contract.
"""

from __future__ import annotations

import base64
from collections import deque
import ctypes
from ctypes import wintypes
from dataclasses import dataclass
import io
import json
from pathlib import Path
import queue
import subprocess
import threading
import time
from typing import Any, Literal

import cv2
import mss
import numpy as np
from PIL import Image
import win32con
import win32gui
import win32ui

from desktop_hands.coordinates import (
    DesktopTopology,
    MonitorInfo,
    Rect,
    compute_high_res_crop_rect,
    enable_per_monitor_dpi_v2,
    monitor_px_to_normalized,
    normalized_to_monitor_px,
    query_cursor_physical_pos,
)
from desktop_hands.policy import ForegroundContext


PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
TOKEN_QUERY = 0x0008
TOKEN_ELEVATION_CLASS = 20
DESKTOP_READOBJECTS = 0x0001


@dataclass(frozen=True)
class CapturedFrame:
    monitor_id: str
    device_name: str
    physical_bounds: Rect
    dpi_x: int
    dpi_y: int
    cursor_px: int
    cursor_py: int
    captured_at_qpc_ns: int
    capture_backend: str
    capture_ms: float
    bgra: np.ndarray  # Shape (H, W, 4), uint8, RAM-only


@dataclass(frozen=True)
class EncodedFrame:
    monitor_id: str
    mime_type: str
    width: int
    height: int
    payload: bytes
    encode_ms: float
    encoder: str
    is_crop: bool = False
    crop_bounds: Rect | None = None

    @property
    def size_kb(self) -> float:
        return len(self.payload) / 1024.0


class MssCaptureBackend:
    """Cross-monitor screen capture using already-installed mss (GDI)."""

    name = "mss"

    def __init__(self) -> None:
        enable_per_monitor_dpi_v2()
        self._sct = mss.mss()

    def close(self) -> None:
        self._sct.close()

    def capture_monitor(self, monitor: MonitorInfo) -> CapturedFrame:
        t0 = time.perf_counter_ns()
        region = {
            "left": monitor.bounds.left,
            "top": monitor.bounds.top,
            "width": monitor.bounds.width,
            "height": monitor.bounds.height,
        }
        shot = self._sct.grab(region)
        bgra = np.asarray(shot, dtype=np.uint8)
        t1 = time.perf_counter_ns()
        cx, cy = query_cursor_physical_pos()
        return CapturedFrame(
            monitor_id=monitor.monitor_id,
            device_name=monitor.device_name,
            physical_bounds=monitor.bounds,
            dpi_x=monitor.dpi_x,
            dpi_y=monitor.dpi_y,
            cursor_px=cx,
            cursor_py=cy,
            captured_at_qpc_ns=t1,
            capture_backend=self.name,
            capture_ms=(t1 - t0) / 1_000_000.0,
            bgra=bgra,
        )


class GdiBitBltCaptureBackend:
    """Direct pywin32 Win32 GDI BitBlt baseline capture for comparison against mss."""

    name = "gdi_bitblt"

    def __init__(self) -> None:
        enable_per_monitor_dpi_v2()

    def close(self) -> None:
        return None

    def capture_monitor(self, monitor: MonitorInfo) -> CapturedFrame:
        t0 = time.perf_counter_ns()
        w = monitor.bounds.width
        h = monitor.bounds.height
        hdesktop = win32gui.GetDesktopWindow()
        desktop_dc = win32gui.GetWindowDC(hdesktop)
        src_dc = win32ui.CreateDCFromHandle(desktop_dc)
        mem_dc = src_dc.CreateCompatibleDC()
        bmp = win32ui.CreateBitmap()
        try:
            bmp.CreateCompatibleBitmap(src_dc, w, h)
            mem_dc.SelectObject(bmp)
            mem_dc.BitBlt(
                (0, 0),
                (w, h),
                src_dc,
                (monitor.bounds.left, monitor.bounds.top),
                win32con.SRCCOPY,
            )
            raw = bmp.GetBitmapBits(True)
            bgra = np.frombuffer(raw, dtype=np.uint8).reshape((h, w, 4)).copy()
        finally:
            win32gui.DeleteObject(bmp.GetHandle())
            mem_dc.DeleteDC()
            src_dc.DeleteDC()
            win32gui.ReleaseDC(hdesktop, desktop_dc)

        t1 = time.perf_counter_ns()
        cx, cy = query_cursor_physical_pos()
        return CapturedFrame(
            monitor_id=monitor.monitor_id,
            device_name=monitor.device_name,
            physical_bounds=monitor.bounds,
            dpi_x=monitor.dpi_x,
            dpi_y=monitor.dpi_y,
            cursor_px=cx,
            cursor_py=cy,
            captured_at_qpc_ns=t1,
            capture_backend=self.name,
            capture_ms=(t1 - t0) / 1_000_000.0,
            bgra=bgra,
        )


class FrameRingBuffer:
    """RAM-only ring buffer keeping recent frames per monitor (never written to disk)."""

    def __init__(self, max_frames_per_monitor: int = 4) -> None:
        self._max = max(1, max_frames_per_monitor)
        self._buffers: dict[str, deque[CapturedFrame]] = {}

    def push(self, frame: CapturedFrame) -> None:
        buf = self._buffers.setdefault(frame.monitor_id, deque(maxlen=self._max))
        buf.append(frame)

    def latest(self, monitor_id: str) -> CapturedFrame | None:
        buf = self._buffers.get(monitor_id)
        if not buf:
            return None
        return buf[-1]

    def count(self, monitor_id: str) -> int:
        buf = self._buffers.get(monitor_id)
        return 0 if not buf else len(buf)


def compute_thumbnail_change_ratio(
    prev_bgra: np.ndarray, curr_bgra: np.ndarray, thumb_width: int = 320
) -> tuple[float, float]:
    """Fast visual change detector returning (mean_abs_diff_0_to_1, elapsed_ms).

    Computes a single-frame thumbnail delta against an already-computed previous
    grayscale thumbnail (matching real ring-buffer operation, where previous
    frames are cached once).
    """
    h, w = prev_bgra.shape[:2]
    scale = thumb_width / float(w)
    thumb_h = max(1, round(h * scale))
    g_prev = cv2.cvtColor(
        cv2.resize(prev_bgra, (thumb_width, thumb_h), interpolation=cv2.INTER_NEAREST),
        cv2.COLOR_BGRA2GRAY,
    )
    t0 = time.perf_counter_ns()
    g_curr = cv2.cvtColor(
        cv2.resize(curr_bgra, (thumb_width, thumb_h), interpolation=cv2.INTER_NEAREST),
        cv2.COLOR_BGRA2GRAY,
    )
    diff = float(np.mean(cv2.absdiff(g_prev, g_curr))) / 255.0
    elapsed_ms = (time.perf_counter_ns() - t0) / 1_000_000.0
    return diff, elapsed_ms


def encode_frame_cv2(
    frame: CapturedFrame,
    *,
    target_width: int = 1536,
    fmt: Literal["jpeg", "webp"] = "jpeg",
    quality: int = 75,
    interpolation: int = cv2.INTER_LINEAR,
) -> EncodedFrame:
    """Downscale BGRA frame and encode via OpenCV (fast native C++ path)."""
    t0 = time.perf_counter_ns()
    h, w = frame.bgra.shape[:2]
    bgr = frame.bgra[:, :, :3]
    # Pre-decimate 2x when shrinking >2.2x (e.g. 3440x1440 -> 768x321) so cv2.resize
    # touches 4x fewer bytes (~38ms -> ~10ms on ultrawide frames).
    if target_width < w and w >= int(target_width * 2.2):
        bgr = frame.bgra[::2, ::2, :3]
        h, w = bgr.shape[:2]
    if target_width < w:
        scale = target_width / float(w)
        out_w = target_width
        out_h = max(1, round(h * scale))
        resized = cv2.resize(bgr, (out_w, out_h), interpolation=interpolation)
    else:
        out_w, out_h = w, h
        resized = bgr

    if fmt == "jpeg":
        ext = ".jpg"
        params = [int(cv2.IMWRITE_JPEG_QUALITY), int(quality)]
        mime = "image/jpeg"
    else:
        ext = ".webp"
        params = [int(cv2.IMWRITE_WEBP_QUALITY), int(quality)]
        mime = "image/webp"

    ok, buf = cv2.imencode(ext, resized, params)
    if not ok:
        raise RuntimeError(f"OpenCV imencode failed for {fmt}")
    payload = buf.tobytes()
    elapsed_ms = (time.perf_counter_ns() - t0) / 1_000_000.0
    return EncodedFrame(
        monitor_id=frame.monitor_id,
        mime_type=mime,
        width=out_w,
        height=out_h,
        payload=payload,
        encode_ms=elapsed_ms,
        encoder=f"cv2_{fmt}_q{quality}",
    )


def encode_frame_pil(
    frame: CapturedFrame,
    *,
    target_width: int = 1536,
    fmt: Literal["jpeg", "webp"] = "jpeg",
    quality: int = 75,
) -> EncodedFrame:
    """Downscale and encode via Pillow for Phase 0 encoder comparison."""
    t0 = time.perf_counter_ns()
    h, w = frame.bgra.shape[:2]
    rgb = frame.bgra[:, :, 2::-1]
    img = Image.fromarray(rgb, mode="RGB")
    if target_width < w:
        scale = target_width / float(w)
        out_w = target_width
        out_h = max(1, round(h * scale))
        img = img.resize((out_w, out_h), Image.Resampling.BILINEAR)
    else:
        out_w, out_h = w, h

    out = io.BytesIO()
    if fmt == "jpeg":
        img.save(out, format="JPEG", quality=quality, optimize=False)
        mime = "image/jpeg"
    else:
        img.save(out, format="WEBP", quality=quality, method=0)
        mime = "image/webp"
    payload = out.getvalue()
    elapsed_ms = (time.perf_counter_ns() - t0) / 1_000_000.0
    return EncodedFrame(
        monitor_id=frame.monitor_id,
        mime_type=mime,
        width=out_w,
        height=out_h,
        payload=payload,
        encode_ms=elapsed_ms,
        encoder=f"pil_{fmt}_q{quality}",
    )


def encode_high_res_crop(
    frame: CapturedFrame,
    monitor: MonitorInfo,
    center_px: int,
    center_py: int,
    *,
    crop_width: int = 640,
    crop_height: int = 640,
    quality: int = 85,
) -> EncodedFrame:
    """Extract a 1:1 native-pixel high-resolution crop for reading small UI text."""
    t0 = time.perf_counter_ns()
    crop_rect = compute_high_res_crop_rect(monitor, center_px, center_py, crop_width, crop_height)
    rel_x = crop_rect.left - monitor.bounds.left
    rel_y = crop_rect.top - monitor.bounds.top
    crop_bgr = frame.bgra[rel_y : rel_y + crop_rect.height, rel_x : rel_x + crop_rect.width, :3]
    ok, buf = cv2.imencode(".jpg", crop_bgr, [int(cv2.IMWRITE_JPEG_QUALITY), int(quality)])
    if not ok:
        raise RuntimeError("OpenCV imencode failed for high-res crop")
    elapsed_ms = (time.perf_counter_ns() - t0) / 1_000_000.0
    return EncodedFrame(
        monitor_id=frame.monitor_id,
        mime_type="image/jpeg",
        width=crop_rect.width,
        height=crop_rect.height,
        payload=buf.tobytes(),
        encode_ms=elapsed_ms,
        encoder=f"cv2_crop_q{quality}",
        is_crop=True,
        crop_bounds=crop_rect,
    )


def _is_secure_desktop_active() -> bool:
    user32 = ctypes.windll.user32
    hdesk = user32.OpenInputDesktop(0, False, DESKTOP_READOBJECTS)
    if not hdesk:
        return True
    user32.CloseDesktop(hdesk)
    return False


def _query_process_name_and_elevation(pid: int) -> tuple[str, bool]:
    kernel32 = ctypes.windll.kernel32
    advapi32 = ctypes.windll.advapi32
    hproc = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not hproc:
        # Access denied on OpenProcess typically signals an elevated or protected process.
        return "unknown_protected", True

    try:
        buf_len = wintypes.DWORD(1024)
        buf = ctypes.create_unicode_buffer(buf_len.value)
        if kernel32.QueryFullProcessImageNameW(hproc, 0, buf, ctypes.byref(buf_len)):
            proc_name = Path(buf.value).name
        else:
            proc_name = f"pid_{pid}"

        htoken = wintypes.HANDLE()
        if not advapi32.OpenProcessToken(hproc, TOKEN_QUERY, ctypes.byref(htoken)):
            return proc_name, True
        try:
            elevation = wintypes.DWORD(0)
            ret_len = wintypes.DWORD(0)
            ok = advapi32.GetTokenInformation(
                htoken,
                TOKEN_ELEVATION_CLASS,
                ctypes.byref(elevation),
                ctypes.sizeof(elevation),
                ctypes.byref(ret_len),
            )
            is_elevated = bool(elevation.value) if ok else True
        finally:
            kernel32.CloseHandle(htoken)
        return proc_name, is_elevated
    finally:
        kernel32.CloseHandle(hproc)


def inspect_foreground_window() -> tuple[ForegroundContext, float]:
    """Read-only foreground window, process name, and UIPI elevation check."""
    t0 = time.perf_counter_ns()
    if _is_secure_desktop_active():
        elapsed_ms = (time.perf_counter_ns() - t0) / 1_000_000.0
        return (
            ForegroundContext(
                hwnd=0,
                pid=0,
                process_name="winlogon.exe",
                window_title="Secure Desktop",
                is_elevated=True,
                on_secure_desktop=True,
            ),
            elapsed_ms,
        )

    hwnd = int(win32gui.GetForegroundWindow() or 0)
    if hwnd == 0:
        elapsed_ms = (time.perf_counter_ns() - t0) / 1_000_000.0
        return (
            ForegroundContext(
                hwnd=0,
                pid=0,
                process_name="",
                window_title="",
                is_elevated=False,
            ),
            elapsed_ms,
        )

    title = win32gui.GetWindowText(hwnd) or ""
    pid = wintypes.DWORD(0)
    ctypes.windll.user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    proc_name, is_elevated = _query_process_name_and_elevation(int(pid.value))
    elapsed_ms = (time.perf_counter_ns() - t0) / 1_000_000.0
    return (
        ForegroundContext(
            hwnd=hwnd,
            pid=int(pid.value),
            process_name=proc_name,
            window_title=title,
            is_elevated=is_elevated,
        ),
        elapsed_ms,
    )


def inspect_focused_uia_shallow() -> tuple[str, str, float]:
    """Shallow UIA GetFocusedElement query (never walks the full window tree)."""
    t0 = time.perf_counter_ns()
    try:
        from pywinauto.uia_defines import IUIA

        iuia = IUIA()
        elem = iuia.iuia.GetFocusedElement()
        name = str(elem.CurrentName or "")
        ctrl_type_id = int(elem.CurrentControlType or 0)
        ctrl_type = str(elem.CurrentLocalizedControlType or ctrl_type_id)
        elapsed_ms = (time.perf_counter_ns() - t0) / 1_000_000.0
        return name, ctrl_type, elapsed_ms
    except Exception:
        elapsed_ms = (time.perf_counter_ns() - t0) / 1_000_000.0
        return "", "", elapsed_ms


def benchmark_winrt_ocr_synthetic_crop(iterations: int = 10) -> dict[str, object]:
    """Measure built-in Windows.Media.Ocr latency on an in-memory synthetic UI button image.

    Uses a synthetic image (never desktop content) to measure warm WinRT OCR speed
    without installing any third-party OCR library.
    """
    # Render a crisp synthetic 640x240 dark-UI dialog image with small 14px & 18px text
    img = np.full((240, 640, 3), 28, dtype=np.uint8)
    cv2.rectangle(img, (24, 24), (616, 216), (54, 54, 62), 2)
    cv2.putText(
        img,
        "Draft Ready: Whim Creek FEED Rev B",
        (44, 72),
        cv2.FONT_HERSHEY_SIMPLEX,
        0.72,
        (240, 240, 240),
        2,
        cv2.LINE_AA,
    )
    cv2.putText(
        img,
        "Recipient: knox@tailor.au | Attachments: 2 PDF",
        (44, 114),
        cv2.FONT_HERSHEY_SIMPLEX,
        0.52,
        (200, 210, 220),
        1,
        cv2.LINE_AA,
    )
    cv2.rectangle(img, (44, 148), (210, 192), (40, 120, 220), -1)
    cv2.putText(
        img,
        "Save Draft",
        (68, 177),
        cv2.FONT_HERSHEY_SIMPLEX,
        0.65,
        (255, 255, 255),
        2,
        cv2.LINE_AA,
    )
    cv2.rectangle(img, (240, 148), (406, 192), (45, 45, 200), -1)
    cv2.putText(
        img,
        "Send Now",
        (268, 177),
        cv2.FONT_HERSHEY_SIMPLEX,
        0.65,
        (255, 255, 255),
        2,
        cv2.LINE_AA,
    )

    ok, png_buf = cv2.imencode(".png", img)
    if not ok:
        raise RuntimeError("Failed to encode synthetic OCR crop")

    import base64

    b64_png = base64.b64encode(png_buf.tobytes()).decode("ascii")
    ps_script = f"""
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {{ $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' }})[0]
function Await($WinRtTask, $ResultType) {{
    $asTask = $asTaskGeneric.MakeGenericMethod($ResultType)
    $netTask = $asTask.Invoke($null, @($WinRtTask))
    $netTask.Wait(-1) | Out-Null
    return $netTask.Result
}}
[Windows.Storage.Streams.InMemoryRandomAccessStream, Windows.Storage.Streams, ContentType=WindowsRuntime] | Out-Null
[Windows.Storage.Streams.DataWriter, Windows.Storage.Streams, ContentType=WindowsRuntime] | Out-Null
[Windows.Graphics.Imaging.BitmapDecoder, Windows.Graphics.Imaging, ContentType=WindowsRuntime] | Out-Null
[Windows.Graphics.Imaging.SoftwareBitmap, Windows.Graphics.Imaging, ContentType=WindowsRuntime] | Out-Null
[Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType=WindowsRuntime] | Out-Null
[Windows.Media.Ocr.OcrResult, Windows.Foundation, ContentType=WindowsRuntime] | Out-Null

$b64 = [Console]::In.ReadToEnd().Trim()
$bytes = [Convert]::FromBase64String($b64)
$engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()
if (-not $engine) {{ throw 'No WinRT OCR engine available' }}

$stream = New-Object Windows.Storage.Streams.InMemoryRandomAccessStream
$writer = New-Object Windows.Storage.Streams.DataWriter($stream)
$writer.WriteBytes($bytes)
$null = Await ($writer.StoreAsync()) ([uint32])
$stream.Seek(0)
$decoder = Await ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
$sb = Await ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])

# Warm-up run
$warm = Await ($engine.RecognizeAsync($sb)) ([Windows.Media.Ocr.OcrResult])
$times = @()
for ($i = 0; $i -lt {int(iterations)}; $i++) {{
    $sw = [System.Diagnostics.Stopwatch]::StartNew()
    $res = Await ($engine.RecognizeAsync($sb)) ([Windows.Media.Ocr.OcrResult])
    $sw.Stop()
    $times += [math]::Round($sw.Elapsed.TotalMilliseconds, 3)
}}
[pscustomobject]@{{
    language = $engine.RecognizerLanguage.LanguageTag
    recognized_text = $warm.Text
    samples_ms = $times
}} | ConvertTo-Json -Compress
"""
    t_proc = time.perf_counter_ns()
    proc = subprocess.run(
        ["powershell", "-NoProfile", "-Command", ps_script],
        input=b64_png,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    proc_total_ms = (time.perf_counter_ns() - t_proc) / 1_000_000.0
    if proc.returncode != 0:
        return {
            "available": False,
            "error": (proc.stderr or proc.stdout).strip()[:400],
            "cold_process_ms": round(proc_total_ms, 2),
        }
    import json

    parsed = json.loads(proc.stdout.strip())
    parsed["available"] = True
    parsed["cold_process_ms"] = round(proc_total_ms, 2)
    return parsed


def list_visible_windows(topology: DesktopTopology, limit: int = 24) -> list[dict[str, Any]]:
    """Fast read-only Win32 enumeration of visible top-level application windows."""
    results: list[dict[str, Any]] = []
    dwmapi = getattr(ctypes.windll, "dwmapi", None)
    DWMWA_CLOAKED = 14

    def _cb(hwnd: int, _extra: Any) -> bool:
        if len(results) >= limit:
            return False
        if not win32gui.IsWindowVisible(hwnd):
            return True
        if win32gui.IsIconic(hwnd):
            return True
        title = (win32gui.GetWindowText(hwnd) or "").strip()
        if not title:
            return True
        exstyle = win32gui.GetWindowLong(hwnd, win32con.GWL_EXSTYLE)
        if exstyle & win32con.WS_EX_TOOLWINDOW:
            return True
        if dwmapi is not None:
            cloaked = wintypes.DWORD(0)
            try:
                hr = dwmapi.DwmGetWindowAttribute(
                    wintypes.HWND(hwnd),
                    wintypes.DWORD(DWMWA_CLOAKED),
                    ctypes.byref(cloaked),
                    ctypes.sizeof(cloaked),
                )
                if hr == 0 and cloaked.value != 0:
                    return True
            except Exception:
                pass
        try:
            left, top, right, bottom = win32gui.GetWindowRect(hwnd)
        except Exception:
            return True
        w, h = right - left, bottom - top
        if w < 40 or h < 24:
            return True
        cx, cy = left + w // 2, top + h // 2
        mon = topology.monitor_at(cx, cy) or topology.primary_monitor()
        x1n, y1n = monitor_px_to_normalized(mon, left, top)
        x2n, y2n = monitor_px_to_normalized(mon, right - 1, bottom - 1)
        pid = wintypes.DWORD(0)
        ctypes.windll.user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        proc_name, is_elevated = _query_process_name_and_elevation(int(pid.value))
        results.append(
            {
                "hwnd": int(hwnd),
                "pid": int(pid.value),
                "process_name": proc_name,
                "title": title[:120],
                "monitor_id": mon.monitor_id,
                "box_norm": [x1n, y1n, x2n, y2n],
                "is_elevated": is_elevated,
            }
        )
        return True

    try:
        win32gui.EnumWindows(_cb, None)
    except Exception:
        pass
    return results


def encode_crop_thumbnail_b64(
    frame: CapturedFrame,
    monitor: MonitorInfo,
    x_norm: int,
    y_norm: int,
    *,
    crop_size_px: int = 280,
    quality: int = 78,
) -> str:
    """Create a RAM-only 1:1 target crop thumbnail with reticle for confirmation cards."""
    cpx, cpy = normalized_to_monitor_px(monitor, float(x_norm), float(y_norm))
    crop_rect = compute_high_res_crop_rect(monitor, cpx, cpy, crop_size_px, crop_size_px)
    rel_x = crop_rect.left - monitor.bounds.left
    rel_y = crop_rect.top - monitor.bounds.top
    crop_bgr = frame.bgra[
        rel_y : rel_y + crop_rect.height, rel_x : rel_x + crop_rect.width, :3
    ].copy()
    rx = max(0, min(crop_rect.width - 1, cpx - crop_rect.left))
    ry = max(0, min(crop_rect.height - 1, cpy - crop_rect.top))
    cv2.circle(crop_bgr, (rx, ry), 14, (11, 158, 245), 2, cv2.LINE_AA)
    cv2.line(crop_bgr, (max(0, rx - 20), ry), (min(crop_rect.width - 1, rx + 20), ry), (11, 158, 245), 1)
    cv2.line(crop_bgr, (rx, max(0, ry - 20)), (rx, min(crop_rect.height - 1, ry + 20)), (11, 158, 245), 1)
    ok, buf = cv2.imencode(".jpg", crop_bgr, [int(cv2.IMWRITE_JPEG_QUALITY), int(quality)])
    if not ok:
        return ""
    return base64.b64encode(buf.tobytes()).decode("ascii")


@dataclass(frozen=True)
class RingFrameSample:
    frame: CapturedFrame
    frame_seq: int
    age_ms: float
    from_ring: bool
    change_ratio: float


class ContinuousCaptureService:
    """Thread-safe continuous RAM-only frame sampler keeping recent frames warm per monitor.

    Auto-idles when untouched for `idle_timeout_s` so zero background CPU is wasted
    between tasks, then spins up immediately on the first observe/agent call so
    subsequent reads take <1 ms from RAM while post-mutation calls can still force
    a fresh synchronous capture.
    """

    def __init__(
        self,
        ring: FrameRingBuffer,
        *,
        sample_interval_ms: float = 120.0,
        idle_timeout_s: float = 12.0,
    ) -> None:
        self.ring = ring
        self.sample_interval_s = max(0.03, sample_interval_ms / 1000.0)
        self.idle_timeout_s = max(1.0, idle_timeout_s)
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._target_monitor: MonitorInfo | None = None
        self._last_touch_mono: float = 0.0
        self._seq_by_monitor: dict[str, int] = {}
        self._thumb_by_monitor: dict[str, np.ndarray] = {}
        self._change_by_monitor: dict[str, float] = {}
        self._thread: threading.Thread | None = None
        self._fresh_req_q: queue.Queue[tuple[MonitorInfo, queue.Queue[CapturedFrame | Exception]]] = queue.Queue(maxsize=8)

    def _capture_once_isolated(self, monitor: MonitorInfo) -> CapturedFrame:
        backend = MssCaptureBackend()
        try:
            return backend.capture_monitor(monitor)
        finally:
            backend.close()

    def _ensure_thread(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._loop, name="visor-continuous-capture", daemon=True
        )
        self._thread.start()

    def set_active_monitor(self, monitor: MonitorInfo) -> None:
        with self._lock:
            self._target_monitor = monitor
            self._last_touch_mono = time.monotonic()
        self._ensure_thread()
        self._wake_event.set()

    def _record_frame(self, frame: CapturedFrame) -> tuple[int, float]:
        h, w = frame.bgra.shape[:2]
        thumb_w = 320
        thumb_h = max(1, round(h * (thumb_w / float(w))))
        thumb = cv2.cvtColor(
            cv2.resize(frame.bgra, (thumb_w, thumb_h), interpolation=cv2.INTER_NEAREST),
            cv2.COLOR_BGRA2GRAY,
        )
        with self._lock:
            prev = self._thumb_by_monitor.get(frame.monitor_id)
            if prev is not None and prev.shape == thumb.shape:
                change = float(np.mean(cv2.absdiff(prev, thumb))) / 255.0
            else:
                change = 1.0
            self._thumb_by_monitor[frame.monitor_id] = thumb
            self._change_by_monitor[frame.monitor_id] = round(change, 5)
            seq = self._seq_by_monitor.get(frame.monitor_id, 0) + 1
            self._seq_by_monitor[frame.monitor_id] = seq
            self.ring.push(frame)
            return seq, round(change, 5)

    def _service_fresh_requests(self, backend: MssCaptureBackend) -> bool:
        serviced = False
        while True:
            try:
                req_mon, reply_q = self._fresh_req_q.get_nowait()
            except queue.Empty:
                break
            serviced = True
            try:
                frame = backend.capture_monitor(req_mon)
                reply_q.put_nowait(frame)
            except Exception as exc:
                try:
                    reply_q.put_nowait(exc)
                except queue.Full:
                    pass
        return serviced

    def _loop(self) -> None:
        backend = MssCaptureBackend()
        try:
            while not self._stop_event.is_set():
                if self._service_fresh_requests(backend):
                    continue
                with self._lock:
                    mon = self._target_monitor
                    active = mon is not None and (time.monotonic() - self._last_touch_mono) < self.idle_timeout_s
                if not active or mon is None:
                    self._wake_event.wait(timeout=0.5)
                    self._wake_event.clear()
                    continue
                t0 = time.monotonic()
                try:
                    frame = backend.capture_monitor(mon)
                    self._record_frame(frame)
                except Exception:
                    pass
                elapsed = time.monotonic() - t0
                sleep_for = max(0.01, self.sample_interval_s - elapsed)
                # Wake early either on stop or on an explicit force_fresh request
                self._wake_event.wait(timeout=sleep_for)
                self._wake_event.clear()
        finally:
            backend.close()

    def get_or_capture(
        self,
        monitor: MonitorInfo,
        *,
        force_fresh: bool = False,
        max_age_ms: float = 140.0,
        keep_warm: bool = True,
    ) -> RingFrameSample:
        if keep_warm:
            self.set_active_monitor(monitor)

        if not force_fresh:
            with self._lock:
                latest = self.ring.latest(monitor.monitor_id)
                if latest is not None and latest.physical_bounds == monitor.bounds:
                    age_ms = max(0.0, (time.perf_counter_ns() - latest.captured_at_qpc_ns) / 1_000_000.0)
                    if age_ms <= max_age_ms:
                        seq = self._seq_by_monitor.get(monitor.monitor_id, 1)
                        change = self._change_by_monitor.get(monitor.monitor_id, 0.0)
                        return RingFrameSample(
                            frame=latest,
                            frame_seq=seq,
                            age_ms=round(age_ms, 2),
                            from_ring=True,
                            change_ratio=change,
                        )

        frame: CapturedFrame | None = None
        if not self._stop_event.is_set():
            self._ensure_thread()
            reply_q: queue.Queue[CapturedFrame | Exception] = queue.Queue(maxsize=1)
            try:
                self._fresh_req_q.put_nowait((monitor, reply_q))
                self._wake_event.set()
                item = reply_q.get(timeout=1.5)
                if isinstance(item, Exception):
                    raise item
                frame = item
            except queue.Full:
                frame = None
            except queue.Empty:
                frame = None
        if frame is None:
            frame = self._capture_once_isolated(monitor)
        seq, change = self._record_frame(frame)
        return RingFrameSample(
            frame=frame,
            frame_seq=seq,
            age_ms=0.0,
            from_ring=False,
            change_ratio=change,
        )

    def close(self) -> None:
        self._stop_event.set()
        self._wake_event.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=1.5)


class BoundedUiaInspector:
    """Dedicated STA worker capping shallow UIA GetFocusedElement latency to <=25 ms."""

    def __init__(self, timeout_ms: float = 25.0) -> None:
        self.timeout_s = max(0.005, timeout_ms / 1000.0)
        self._req_q: queue.Queue[queue.Queue[tuple[str, str, float]] | None] = queue.Queue(maxsize=4)
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._last_good: tuple[str, str] = ("", "")

    def _ensure_started(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._thread = threading.Thread(target=self._run, name="visor-uia-sta", daemon=True)
            self._thread.start()

    def _run(self) -> None:
        com_inited = False
        try:
            import pythoncom

            pythoncom.CoInitialize()
            com_inited = True
        except Exception:
            pass
        iuia = None
        try:
            from pywinauto.uia_defines import IUIA

            iuia = IUIA()
        except Exception:
            iuia = None

        try:
            while True:
                reply_q = self._req_q.get()
                if reply_q is None:
                    break
                t0 = time.perf_counter_ns()
                name, ctrl_type = "", ""
                if iuia is not None:
                    try:
                        elem = iuia.iuia.GetFocusedElement()
                        name = str(elem.CurrentName or "")
                        ctrl_type_id = int(elem.CurrentControlType or 0)
                        ctrl_type = str(elem.CurrentLocalizedControlType or ctrl_type_id)
                    except Exception:
                        name, ctrl_type = "", ""
                ms = (time.perf_counter_ns() - t0) / 1_000_000.0
                try:
                    reply_q.put_nowait((name, ctrl_type, ms))
                except queue.Full:
                    pass
        finally:
            if com_inited:
                try:
                    import pythoncom

                    pythoncom.CoUninitialize()
                except Exception:
                    pass

    def query(self, timeout_ms: float | None = None) -> tuple[str, str, float, bool]:
        """Return (name, control_type, elapsed_ms, timed_out) strictly bounded by timeout."""
        self._ensure_started()
        t0 = time.perf_counter_ns()
        # Drain any stale unclaimed request so a transient hang doesn't jam the queue
        while True:
            try:
                self._req_q.get_nowait()
            except queue.Empty:
                break
        reply_q: queue.Queue[tuple[str, str, float]] = queue.Queue(maxsize=1)
        try:
            self._req_q.put_nowait(reply_q)
        except queue.Full:
            return "", "", round((time.perf_counter_ns() - t0) / 1e6, 3), True
        budget = self.timeout_s if timeout_ms is None else max(0.005, timeout_ms / 1000.0)
        try:
            name, ctrl_type, _ = reply_q.get(timeout=budget)
            elapsed = (time.perf_counter_ns() - t0) / 1_000_000.0
            return name, ctrl_type, round(elapsed, 3), False
        except queue.Empty:
            elapsed = (time.perf_counter_ns() - t0) / 1_000_000.0
            return "", "", round(elapsed, 3), True

    def close(self) -> None:
        try:
            self._req_q.put_nowait(None)
        except queue.Full:
            pass


_WARM_WINRT_OCR_PS = r"""
$ErrorActionPreference = 'Stop'
[Console]::InputEncoding = [System.Text.Encoding]::UTF8
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object { $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' })[0]
function Await($WinRtTask, $ResultType) {
    $asTask = $asTaskGeneric.MakeGenericMethod($ResultType)
    $netTask = $asTask.Invoke($null, @($WinRtTask))
    $netTask.Wait(-1) | Out-Null
    return $netTask.Result
}
[Windows.Storage.Streams.InMemoryRandomAccessStream, Windows.Storage.Streams, ContentType=WindowsRuntime] | Out-Null
[Windows.Storage.Streams.DataWriter, Windows.Storage.Streams, ContentType=WindowsRuntime] | Out-Null
[Windows.Graphics.Imaging.BitmapDecoder, Windows.Graphics.Imaging, ContentType=WindowsRuntime] | Out-Null
[Windows.Graphics.Imaging.SoftwareBitmap, Windows.Graphics.Imaging, ContentType=WindowsRuntime] | Out-Null
[Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType=WindowsRuntime] | Out-Null
[Windows.Media.Ocr.OcrResult, Windows.Foundation, ContentType=WindowsRuntime] | Out-Null
$engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()
if (-not $engine) {
    [Console]::Out.WriteLine('{"ready":false,"error":"No WinRT OCR language available"}')
    [Console]::Out.Flush()
    exit 1
}
[Console]::Out.WriteLine(('{"ready":true,"language":"' + $engine.RecognizerLanguage.LanguageTag + '"}'))
[Console]::Out.Flush()
while ($null -ne ($line = [Console]::In.ReadLine())) {
    if ($line -eq 'QUIT') { break }
    if ([string]::IsNullOrWhiteSpace($line)) { continue }
    $stream = $null
    $writer = $null
    $sb = $null
    try {
        $sw = [System.Diagnostics.Stopwatch]::StartNew()
        $bytes = [Convert]::FromBase64String($line)
        $stream = New-Object Windows.Storage.Streams.InMemoryRandomAccessStream
        $writer = New-Object Windows.Storage.Streams.DataWriter($stream)
        $writer.WriteBytes($bytes)
        $null = Await ($writer.StoreAsync()) ([uint32])
        $stream.Seek(0)
        $decoder = Await ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
        $sb = Await ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
        $res = Await ($engine.RecognizeAsync($sb)) ([Windows.Media.Ocr.OcrResult])
        $sw.Stop()
        $linesOut = @()
        $wordsOut = @()
        foreach ($ln in $res.Lines) {
            $linesOut += $ln.Text
            foreach ($w in $ln.Words) {
                $r = $w.BoundingRect
                $wordsOut += @{
                    text = $w.Text
                    x = [int][math]::Round($r.X)
                    y = [int][math]::Round($r.Y)
                    w = [int][math]::Round($r.Width)
                    h = [int][math]::Round($r.Height)
                }
            }
        }
        $payload = @{
            ok = $true
            language = $engine.RecognizerLanguage.LanguageTag
            text = $res.Text
            lines = $linesOut
            words = $wordsOut
            ocr_ms = [math]::Round($sw.Elapsed.TotalMilliseconds, 3)
        } | ConvertTo-Json -Compress -Depth 5
        [Console]::Out.WriteLine($payload)
        [Console]::Out.Flush()
    } catch {
        $errObj = @{ ok = $false; error = $_.Exception.Message } | ConvertTo-Json -Compress
        [Console]::Out.WriteLine($errObj)
        [Console]::Out.Flush()
    } finally {
        if ($null -ne $sb) { try { $sb.Dispose() } catch {} }
        if ($null -ne $writer) { try { $writer.Dispose() } catch {} }
        if ($null -ne $stream) { try { $stream.Dispose() } catch {} }
    }
}
"""


class WarmWinRtOcrWorker:
    """Persistent warm RAM-only Windows.Media.Ocr worker (~5-12 ms warm latency, zero disk I/O)."""

    def __init__(self, *, timeout_s: float = 8.0) -> None:
        self._lock = threading.Lock()
        self._proc: subprocess.Popen[str] | None = None
        self._stdout_q: queue.Queue[str | None] = queue.Queue()
        self._language: str = ""
        self._last_error: str | None = None
        self._timeout_s = max(1.0, float(timeout_s))

    @staticmethod
    def _pump_stdout(stream: Any, out_q: queue.Queue[str | None]) -> None:
        try:
            for line in stream:
                out_q.put(line)
        except Exception:
            pass
        finally:
            out_q.put(None)

    def _readline_bounded(self, timeout_s: float) -> str | None:
        try:
            line = self._stdout_q.get(timeout=timeout_s)
        except queue.Empty:
            return None
        return None if line is None else line.strip()

    def prewarm_async(self) -> None:
        """Warm up the persistent WinRT OCR host in the background so first call is fast."""
        def _warm() -> None:
            with self._lock:
                self._ensure_started()

        threading.Thread(target=_warm, name="visor-ocr-prewarm", daemon=True).start()

    def _ensure_started(self) -> bool:
        if self._proc is not None and self._proc.poll() is None:
            return True
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            self._stdout_q = queue.Queue()
            self._proc = subprocess.Popen(
                ["powershell", "-NoProfile", "-Command", _WARM_WINRT_OCR_PS],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=creationflags,
            )
            assert self._proc.stdout is not None
            threading.Thread(
                target=self._pump_stdout,
                args=(self._proc.stdout, self._stdout_q),
                name="visor-ocr-stdout",
                daemon=True,
            ).start()
            ready_line = self._readline_bounded(max(12.0, self._timeout_s))
            if not ready_line:
                self._last_error = "WinRT OCR host timed out or exited before ready"
                self.close()
                return False
            parsed = json.loads(ready_line)
            if not parsed.get("ready"):
                self._last_error = str(parsed.get("error") or "WinRT OCR unavailable")
                self.close()
                return False
            self._language = str(parsed.get("language") or "")
            self._last_error = None
            return True
        except Exception as exc:
            self._last_error = str(exc)
            self.close()
            return False

    def recognize_image_bgr(
        self,
        bgr: np.ndarray,
        *,
        monitor: MonitorInfo | None = None,
        crop_bounds: Rect | None = None,
        max_width: int = 1600,
    ) -> dict[str, Any]:
        """Run warm in-memory WinRT OCR and map words to normalized 0..999 monitor coords."""
        t0 = time.perf_counter_ns()
        h_orig, w_orig = bgr.shape[:2]
        scale = 1.0
        img = bgr
        if w_orig > max_width:
            scale = max_width / float(w_orig)
            img = cv2.resize(
                bgr,
                (max_width, max(1, round(h_orig * scale))),
                interpolation=cv2.INTER_LINEAR,
            )
        ok, enc_buf = cv2.imencode(".jpg", img, [int(cv2.IMWRITE_JPEG_QUALITY), 92])
        if not ok:
            return {"ok": False, "error": "Failed to encode JPEG for OCR", "words": [], "text": ""}
        b64 = base64.b64encode(enc_buf.tobytes()).decode("ascii")

        with self._lock:
            if not self._ensure_started():
                return {
                    "ok": False,
                    "error": self._last_error or "WinRT OCR unavailable",
                    "words": [],
                    "text": "",
                    "wall_ms": round((time.perf_counter_ns() - t0) / 1_000_000.0, 2),
                }
            assert self._proc is not None and self._proc.stdin is not None
            try:
                self._proc.stdin.write(b64 + "\n")
                self._proc.stdin.flush()
                line = self._readline_bounded(self._timeout_s)
                if not line:
                    self.close()
                    return {"ok": False, "error": "WinRT OCR worker timed out or closed", "words": [], "text": ""}
                parsed = json.loads(line)
            except Exception as exc:
                self.close()
                return {"ok": False, "error": str(exc), "words": [], "text": ""}

        wall_ms = round((time.perf_counter_ns() - t0) / 1_000_000.0, 2)
        if not parsed.get("ok"):
            parsed["wall_ms"] = wall_ms
            parsed.setdefault("words", [])
            parsed.setdefault("text", "")
            return parsed

        # Convert word bounding boxes back into native monitor normalized 0..999 coords
        inv_scale = 1.0 / scale
        origin_left = crop_bounds.left if crop_bounds else (monitor.bounds.left if monitor else 0)
        origin_top = crop_bounds.top if crop_bounds else (monitor.bounds.top if monitor else 0)
        enriched_words: list[dict[str, Any]] = []
        raw_words = parsed.get("words") or []
        if isinstance(raw_words, dict):
            raw_words = [raw_words]
        for w_item in raw_words:
            wx = int(round(int(w_item.get("x", 0)) * inv_scale))
            wy = int(round(int(w_item.get("y", 0)) * inv_scale))
            ww = max(1, int(round(int(w_item.get("w", 1)) * inv_scale)))
            wh = max(1, int(round(int(w_item.get("h", 1)) * inv_scale)))
            abs_cx = origin_left + wx + ww // 2
            abs_cy = origin_top + wy + wh // 2
            entry: dict[str, Any] = {
                "text": str(w_item.get("text", "")),
                "x": wx,
                "y": wy,
                "w": ww,
                "h": wh,
            }
            if monitor is not None:
                cx_n, cy_n = monitor_px_to_normalized(monitor, abs_cx, abs_cy)
                x1_n, y1_n = monitor_px_to_normalized(monitor, origin_left + wx, origin_top + wy)
                x2_n, y2_n = monitor_px_to_normalized(
                    monitor, origin_left + wx + ww, origin_top + wy + wh
                )
                entry["cx_norm"] = cx_n
                entry["cy_norm"] = cy_n
                entry["box_norm"] = [x1_n, y1_n, x2_n, y2_n]
            enriched_words.append(entry)

        raw_lines = parsed.get("lines") or []
        if isinstance(raw_lines, str):
            raw_lines = [raw_lines]

        return {
            "ok": True,
            "language": parsed.get("language") or self._language,
            "text": str(parsed.get("text") or ""),
            "lines": [str(x) for x in raw_lines],
            "words": enriched_words,
            "ocr_ms": float(parsed.get("ocr_ms", 0.0)),
            "wall_ms": wall_ms,
        }

    def close(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        try:
            if proc.stdin:
                proc.stdin.write("QUIT\n")
                proc.stdin.flush()
        except Exception:
            pass
        try:
            proc.terminate()
            proc.wait(timeout=2)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
