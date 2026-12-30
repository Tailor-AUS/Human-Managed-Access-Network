"""Real-time Windows microphone capture (sounddevice + WebRTC VAD) and speech-to-text.

Privacy & Safety:
- Audio stays strictly in RAM (never written to disk).
- Zero package installs and zero cloud credentials required: uses built-in Windows
  SAPI (`System.Speech.Recognition`) offline when no Gemini API key is configured,
  and automatically upgrades to Gemini audio transcription when Gemini credentials
  are present.
"""

from __future__ import annotations

import base64
import io
import json
import math
import os
from pathlib import Path
import queue
import subprocess
import threading
import time
from typing import Any, Callable
import wave

import numpy as np

from desktop_hands.config import BackendProvider, ModelRoutingConfig


_WARM_SAPI_STT_PS = r"""
$ErrorActionPreference = 'Stop'
[Console]::InputEncoding = [System.Text.Encoding]::UTF8
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
Add-Type -AssemblyName System.Speech
$culture = [System.Globalization.CultureInfo]::GetCultureInfo("en-US")
$installed = [System.Speech.Recognition.SpeechRecognitionEngine]::InstalledRecognizers()
if (-not $installed -or $installed.Count -eq 0) {
    [Console]::Out.WriteLine('{"ready":false,"error":"No Windows SAPI speech recognizer installed"}')
    [Console]::Out.Flush()
    exit 1
}
$rec = New-Object System.Speech.Recognition.SpeechRecognitionEngine($installed[0].Culture)

# Desktop command boost grammar + general dictation grammar so common tasks
# like "open chrome", "open outlook", "stop", "click save" transcribe reliably offline.
$verbs = New-Object System.Speech.Recognition.Choices @(
    "open", "launch", "start", "switch to", "focus", "check", "close", "minimize", "maximize",
    "click", "double click", "right click", "highlight", "point to", "show me", "find", "observe",
    "scroll up", "scroll down", "go back", "refresh", "new tab", "close tab", "pause", "resume", "stop", "cancel"
)
$apps = New-Object System.Speech.Recognition.Choices @(
    "chrome", "google chrome", "browser", "outlook", "microsoft outlook", "email", "calendar",
    "edge", "microsoft edge", "teams", "microsoft teams", "slack", "whatsapp",
    "word", "excel", "powerpoint", "notepad", "explorer", "file explorer",
    "settings", "terminal", "powershell", "vs code", "calculator",
    "docker desktop", "claude", "chatgpt", "the taskbar", "save button", "send button",
    "display one", "display two", "the save button", "the search box", "the address bar"
)
$gb = New-Object System.Speech.Recognition.GrammarBuilder
$gb.Culture = $installed[0].Culture
$gb.Append($verbs)
$gb.Append($apps)
$cmdGrammar = New-Object System.Speech.Recognition.Grammar($gb)
$cmdGrammar.Priority = 10

$noClickGb = New-Object System.Speech.Recognition.GrammarBuilder
$noClickGb.Culture = $installed[0].Culture
$noClickGb.Append((New-Object System.Speech.Recognition.Choices @("highlight", "point to", "show me")))
$noClickGb.Append($apps)
$noClickGb.Append("without clicking")
$noClickGrammar = New-Object System.Speech.Recognition.Grammar($noClickGb)
$noClickGrammar.Priority = 12

$soloControls = New-Object System.Speech.Recognition.Choices @(
    "stop", "stop now", "cancel", "abort", "stop everything",
    "pause", "resume",
    "approve", "approve action", "confirm", "yes approve",
    "deny", "deny action", "reject", "no deny",
    "scroll down", "scroll up", "new tab", "close tab", "go back", "refresh", "take a screenshot"
)
$soloGb = New-Object System.Speech.Recognition.GrammarBuilder($soloControls)
$soloGb.Culture = $installed[0].Culture
$soloGrammar = New-Object System.Speech.Recognition.Grammar($soloGb)
$soloGrammar.Priority = 15

$dictGrammar = New-Object System.Speech.Recognition.DictationGrammar
$dictGrammar.Priority = 0
$rec.LoadGrammar($soloGrammar)
$rec.LoadGrammar($noClickGrammar)
$rec.LoadGrammar($cmdGrammar)
$rec.LoadGrammar($dictGrammar)

[Console]::Out.WriteLine(('{"ready":true,"recognizer":"' + $installed[0].Name + '","culture":"' + $installed[0].Culture.Name + '"}'))
[Console]::Out.Flush()

while ($null -ne ($line = [Console]::In.ReadLine())) {
    if ($line -eq 'QUIT') { break }
    if ([string]::IsNullOrWhiteSpace($line)) { continue }
    $ms = $null
    try {
        $sw = [System.Diagnostics.Stopwatch]::StartNew()
        $bytes = [Convert]::FromBase64String($line)
        $ms = New-Object System.IO.MemoryStream(,$bytes)
        $rec.SetInputToWaveStream($ms)
        $res = $rec.Recognize()
        $sw.Stop()
        $text = if ($null -ne $res) { [string]$res.Text } else { "" }
        $conf = if ($null -ne $res) { [math]::Round([double]$res.Confidence, 3) } else { 0.0 }
        $out = @{
            ok = $true
            transcript = $text
            confidence = $conf
            transcribe_ms = [math]::Round($sw.Elapsed.TotalMilliseconds, 2)
        } | ConvertTo-Json -Compress
        [Console]::Out.WriteLine($out)
        [Console]::Out.Flush()
    } catch {
        $err = @{ ok = $false; error = $_.Exception.Message; transcript = "" } | ConvertTo-Json -Compress
        [Console]::Out.WriteLine($err)
        [Console]::Out.Flush()
    } finally {
        if ($null -ne $ms) { try { $ms.Dispose() } catch {} }
    }
}
$rec.Dispose()
"""


_CONTROL_VOICE_COMMANDS = {
    "stop",
    "stop now",
    "cancel",
    "abort",
    "stop everything",
    "pause",
    "resume",
    "approve",
    "approve action",
    "confirm",
    "yes approve",
    "deny",
    "deny action",
    "reject",
    "no deny",
}

_DESKTOP_COMMAND_STARTERS = (
    "open ",
    "launch ",
    "start ",
    "switch ",
    "focus ",
    "check ",
    "close ",
    "click ",
    "double click ",
    "right click ",
    "highlight ",
    "point ",
    "show ",
    "find ",
    "scroll ",
    "type ",
    "press ",
    "go ",
    "new tab",
    "close tab",
    "refresh",
    "take ",
)


def normalize_pcm16_audio(
    pcm_int16: bytes,
    *,
    sample_rate: int = 16000,
    target_peak: int = 23000,
    max_gain: float = 8.0,
) -> bytes:
    """Trim dead leading/trailing silence and peak-normalize quiet mic audio in RAM.

    Helps noise-gated microphones (e.g. NVIDIA Broadcast / Bluetooth HFP) deliver crisp
    speech amplitude to Windows SAPI and Gemini STT without amplifying empty room noise.
    """
    if not pcm_int16 or len(pcm_int16) < 4:
        return pcm_int16
    samples = np.frombuffer(pcm_int16, dtype=np.int16).astype(np.float32)
    peak = float(np.max(np.abs(samples)))
    if peak < 120.0:  # Effectively silence (~-48 dBFS): do not amplify background static
        return pcm_int16

    # Trim dead silence beyond 150ms padding around active speech (> 6% of peak)
    thresh = max(120.0, peak * 0.06)
    active = np.flatnonzero(np.abs(samples) >= thresh)
    if active.size > 0:
        pad = int(sample_rate * 0.15)
        start = max(0, int(active[0]) - pad)
        end = min(samples.size, int(active[-1]) + pad)
        samples = samples[start:end]
        peak = float(np.max(np.abs(samples)))

    if peak > 0.0 and peak < target_peak:
        gain = min(max_gain, target_peak / peak)
        samples = np.clip(np.round(samples * gain), -32768.0, 32767.0)
    return samples.astype(np.int16).tobytes()


def should_review_voice_transcript(transcript: str, confidence: float, backend: str) -> bool:
    """Return True when a transcript looks low-confidence / likely misheard.

    Prevents misheard noise (e.g. 'Excellent') from blindly launching an unintended desktop
    task while keeping exact control words and high-confidence commands instant.
    """
    clean = " ".join(transcript.lower().strip(" .!?,;:").split())
    if not clean:
        return True
    if clean in _CONTROL_VOICE_COMMANDS:
        return confidence < 0.35
    b_low = (backend or "").lower()
    if b_low.startswith("faster_whisper"):
        return confidence < 0.32 or len(clean) < 2
    if not b_low.startswith("windows_sapi"):
        return False
    # Single-word non-control SAPI dictation hits (like "Excellent") are almost always mishears
    if " " not in clean and not clean.startswith(("scroll", "refresh")):
        return True
    if clean.startswith(_DESKTOP_COMMAND_STARTERS):
        return confidence < 0.62
    return confidence < 0.78


_WHISPER_DESKTOP_PROMPT = (
    "Windows desktop voice commands: Google Chrome, Outlook, Microsoft Teams, Notepad, Claude, "
    "Display 1, Display 2, taskbar, click, double click, right click, scroll up, scroll down, "
    "highlight without clicking, open, switch to, stop, pause, resume, approve, deny."
)

_CUDA_DLLS_WIRED = False
_CUDA_DLL_LOCK = threading.Lock()


def _ensure_cuda_dll_dirs() -> None:
    """Register already-installed torch/nvidia CUDA/cuDNN DLL folders on Windows for CTranslate2."""
    global _CUDA_DLLS_WIRED
    if _CUDA_DLLS_WIRED:
        return
    with _CUDA_DLL_LOCK:
        if _CUDA_DLLS_WIRED:
            return
        _CUDA_DLLS_WIRED = True
        try:
            import torch

            torch_lib = Path(torch.__file__).parent / "lib"
            if torch_lib.is_dir():
                add_dir = getattr(os, "add_dll_directory", None)
                if callable(add_dir):
                    try:
                        add_dir(str(torch_lib))
                    except Exception:
                        pass
                cur_path = os.environ.get("PATH", "")
                if str(torch_lib) not in cur_path:
                    os.environ["PATH"] = f"{torch_lib}{os.pathsep}{cur_path}"
        except Exception:
            pass


def _cudnn_supports_ctranslate2_cuda() -> bool:
    """Verify cudnn_ops64_9.dll exports cudnnGetLibConfig before CTranslate2 CUDA init.

    CTranslate2 >= 4.7 calls native exit(1) inside C++ if cudnnGetLibConfig is missing
    (for example, torch 2.6+cu124 ships cuDNN 9.1.0 without that symbol), crashing the
    host process in a way Python try/except cannot catch.
    """
    import ctypes

    for dll_name in ("cudnn_ops64_9.dll", "cudnn_ops_infer64_8.dll"):
        try:
            dll = ctypes.WinDLL(dll_name)
            if hasattr(dll, "cudnnGetLibConfig"):
                return True
        except Exception:
            continue
    return False


def find_local_whisper_snapshot(
    preferred_models: tuple[str, ...] = ("small.en", "small", "base", "medium", "large-v3"),
) -> tuple[str, Path] | None:
    """Locate an already-downloaded CTranslate2 faster-whisper snapshot on disk (zero downloads)."""
    hub_roots: list[Path] = []
    hf_home = os.environ.get("HF_HOME")
    if hf_home:
        hub_roots.append(Path(hf_home) / "hub")
    hub_roots.extend(
        [
            Path(r"D:\cache\huggingface\hub"),
            Path.home() / ".cache" / "huggingface" / "hub",
            Path(r"D:\visor-win\models"),
        ]
    )
    seen: set[str] = set()
    for model_name in preferred_models:
        repo_dir_name = f"models--Systran--faster-whisper-{model_name}"
        for root in hub_roots:
            key = f"{root}|{repo_dir_name}".lower()
            if key in seen:
                continue
            seen.add(key)
            snaps_dir = root / repo_dir_name / "snapshots"
            if snaps_dir.is_dir():
                for snap in sorted(snaps_dir.iterdir(), reverse=True):
                    if (snap / "model.bin").is_file():
                        return model_name, snap
            direct = root / f"faster-whisper-{model_name}"
            if (direct / "model.bin").is_file():
                return model_name, direct
    return None


class WarmLocalWhisperTranscriber:
    """Warm GPU/CPU faster-whisper transcriber using already-cached local CTranslate2 weights."""

    def __init__(self, preferred_models: tuple[str, ...] = ("small.en", "small", "base")) -> None:
        self._preferred_models = preferred_models
        self._lock = threading.Lock()
        self._model: Any = None
        self._model_name: str = ""
        self._snapshot_path: Path | None = None
        self._device: str = ""
        self._compute_type: str = ""
        self._last_error: str | None = None
        self._available_checked = False
        found = find_local_whisper_snapshot(preferred_models)
        if found is not None:
            self._model_name, self._snapshot_path = found

    @property
    def is_cached_locally(self) -> bool:
        return self._snapshot_path is not None

    @property
    def info(self) -> dict[str, Any]:
        return {
            "available": self._snapshot_path is not None,
            "loaded": self._model is not None,
            "model": self._model_name or None,
            "device": self._device or None,
            "compute_type": self._compute_type or None,
            "error": self._last_error,
        }

    def prewarm_async(self) -> None:
        if self._snapshot_path is None or self._model is not None:
            return
        threading.Thread(
            target=self._ensure_loaded,
            name="visor-whisper-prewarm",
            daemon=True,
        ).start()

    def _ensure_loaded(self) -> bool:
        with self._lock:
            if self._model is not None:
                return True
            if self._snapshot_path is None:
                found = find_local_whisper_snapshot(self._preferred_models)
                if found is None:
                    self._last_error = "No local faster-whisper snapshot found in cache."
                    return False
                self._model_name, self._snapshot_path = found
            try:
                _ensure_cuda_dll_dirs()
                import ctranslate2
                from faster_whisper import WhisperModel

                use_cuda = False
                try:
                    use_cuda = (
                        ctranslate2.get_cuda_device_count() > 0
                        and _cudnn_supports_ctranslate2_cuda()
                    )
                except Exception:
                    use_cuda = False

                if use_cuda:
                    try:
                        self._model = WhisperModel(
                            str(self._snapshot_path),
                            device="cuda",
                            compute_type="float16",
                            local_files_only=True,
                        )
                        self._device = "cuda"
                        self._compute_type = "float16"
                        self._last_error = None
                        return True
                    except Exception:
                        pass

                self._model = WhisperModel(
                    str(self._snapshot_path),
                    device="cpu",
                    compute_type="int8",
                    cpu_threads=min(8, max(2, os.cpu_count() or 4)),
                    local_files_only=True,
                )
                self._device = "cpu"
                self._compute_type = "int8"
                self._last_error = None
                return True
            except Exception as exc:
                self._last_error = str(exc)
                self._model = None
                return False

    @staticmethod
    def _wav_bytes_to_float32_16k(wav_bytes: bytes) -> np.ndarray:
        with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
            sr = wf.getframerate()
            ch = wf.getnchannels()
            sw = wf.getsampwidth()
            raw = wf.readframes(wf.getnframes())
        if sw != 2:
            raise ValueError(f"Unsupported WAV sample width {sw}")
        arr = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
        if ch > 1:
            arr = arr.reshape(-1, ch).mean(axis=1)
        if sr != 16000 and arr.size > 0:
            dst_len = max(1, int(round(arr.size * (16000.0 / float(sr)))))
            arr = np.interp(
                np.linspace(0.0, 1.0, dst_len, endpoint=False),
                np.linspace(0.0, 1.0, arr.size, endpoint=False),
                arr,
            ).astype(np.float32)
        return arr

    def transcribe_audio_f32(self, audio_f32: np.ndarray) -> dict[str, Any]:
        t0 = time.perf_counter_ns()
        if audio_f32.size == 0 or float(np.sqrt(np.mean(audio_f32.astype(np.float32) ** 2))) < 0.0015:
            return {
                "ok": False,
                "transcript": "",
                "confidence": 0.0,
                "backend": f"faster_whisper ({self._model_name or 'cpu'})",
                "transcribe_ms": round((time.perf_counter_ns() - t0) / 1e6, 2),
            }
        if not self._ensure_loaded():
            return {
                "ok": False,
                "transcript": "",
                "confidence": 0.0,
                "backend": "faster_whisper",
                "error": self._last_error or "faster-whisper unavailable",
                "transcribe_ms": round((time.perf_counter_ns() - t0) / 1e6, 2),
            }
        with self._lock:
            model = self._model
            if model is None:
                return {"ok": False, "transcript": "", "confidence": 0.0, "backend": "faster_whisper"}
            try:
                segs_iter, _info = model.transcribe(
                    audio_f32,
                    language="en",
                    beam_size=1,
                    best_of=1,
                    temperature=0.0,
                    vad_filter=False,
                    no_speech_threshold=0.6,
                    compression_ratio_threshold=2.2,
                    max_new_tokens=48,
                    condition_on_previous_text=False,
                    initial_prompt=_WHISPER_DESKTOP_PROMPT,
                )
                segs = list(segs_iter)
                parts: list[str] = []
                logprobs: list[float] = []
                no_speech_probs: list[float] = []
                for s in segs:
                    txt = str(getattr(s, "text", "") or "").strip()
                    if txt:
                        parts.append(txt)
                    lp = getattr(s, "avg_logprob", None)
                    if isinstance(lp, (int, float)):
                        logprobs.append(float(lp))
                    nsp = getattr(s, "no_speech_prob", None)
                    if isinstance(nsp, (int, float)):
                        no_speech_probs.append(float(nsp))
                transcript = " ".join(parts).strip()
                avg_lp = sum(logprobs) / len(logprobs) if logprobs else -0.25
                avg_nsp = sum(no_speech_probs) / len(no_speech_probs) if no_speech_probs else 0.0
                # Map Whisper avg_logprob (-2..0) and no_speech_prob (0..1) into clean [0, 1] confidence
                conf = max(0.0, min(0.99, math.exp(max(-4.0, min(0.0, avg_lp))) * max(0.0, 1.0 - avg_nsp * 0.7)))
                if avg_nsp > 0.85 and len(transcript.split()) <= 2:
                    conf = min(conf, 0.20)
                ms = round((time.perf_counter_ns() - t0) / 1e6, 2)
                return {
                    "ok": bool(transcript),
                    "transcript": transcript,
                    "confidence": round(conf, 3),
                    "backend": f"faster_whisper ({self._model_name} · {self._device})",
                    "transcribe_ms": ms,
                }
            except Exception as exc:
                return {
                    "ok": False,
                    "transcript": "",
                    "confidence": 0.0,
                    "backend": f"faster_whisper ({self._model_name} · {self._device})",
                    "error": str(exc),
                    "transcribe_ms": round((time.perf_counter_ns() - t0) / 1e6, 2),
                }

    def transcribe_pcm16(self, pcm_int16: bytes, sample_rate: int = 16000) -> dict[str, Any]:
        arr = np.frombuffer(pcm_int16, dtype=np.int16).astype(np.float32) / 32768.0
        if sample_rate != 16000 and arr.size > 0:
            dst_len = max(1, int(round(arr.size * (16000.0 / float(sample_rate)))))
            arr = np.interp(
                np.linspace(0.0, 1.0, dst_len, endpoint=False),
                np.linspace(0.0, 1.0, arr.size, endpoint=False),
                arr,
            ).astype(np.float32)
        return self.transcribe_audio_f32(arr)

    def transcribe_wav(self, wav_bytes: bytes) -> dict[str, Any]:
        try:
            arr = self._wav_bytes_to_float32_16k(wav_bytes)
        except Exception as exc:
            return {"ok": False, "transcript": "", "confidence": 0.0, "backend": "faster_whisper", "error": str(exc)}
        return self.transcribe_audio_f32(arr)

    def close(self) -> None:
        with self._lock:
            self._model = None


def pcm16_to_wav_bytes(pcm_int16: bytes, sample_rate: int = 16000) -> bytes:
    """Wrap raw 16-bit mono PCM into an in-memory RIFF WAV byte buffer."""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm_int16)
    return buf.getvalue()


class WarmWindowsSapiTranscriber:
    """Persistent warm offline Windows SAPI speech-to-text worker (RAM-only WAV)."""

    def __init__(self, *, timeout_s: float = 10.0) -> None:
        self._lock = threading.Lock()
        self._proc: subprocess.Popen[str] | None = None
        self._stdout_q: queue.Queue[str | None] = queue.Queue()
        self._recognizer_name: str = ""
        self._last_error: str | None = None
        self._timeout_s = max(2.0, float(timeout_s))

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

    def _ensure_started(self) -> bool:
        if self._proc is not None and self._proc.poll() is None:
            return True
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            self._stdout_q = queue.Queue()
            self._proc = subprocess.Popen(
                ["powershell", "-NoProfile", "-Command", _WARM_SAPI_STT_PS],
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
                name="visor-sapi-stdout",
                daemon=True,
            ).start()
            ready = self._readline_bounded(max(12.0, self._timeout_s))
            if not ready:
                self._last_error = "SAPI STT worker timed out or exited before ready"
                self.close()
                return False
            parsed = json.loads(ready)
            if not parsed.get("ready"):
                self._last_error = str(parsed.get("error") or "SAPI recognizer unavailable")
                self.close()
                return False
            self._recognizer_name = str(parsed.get("recognizer") or "Windows SAPI")
            self._last_error = None
            return True
        except Exception as exc:
            self._last_error = str(exc)
            self.close()
            return False

    def transcribe_wav(self, wav_bytes: bytes) -> dict[str, Any]:
        t0 = time.perf_counter_ns()
        b64 = base64.b64encode(wav_bytes).decode("ascii")
        with self._lock:
            if not self._ensure_started():
                return {
                    "ok": False,
                    "transcript": "",
                    "backend": "windows_sapi",
                    "error": self._last_error or "SAPI unavailable",
                    "transcribe_ms": round((time.perf_counter_ns() - t0) / 1e6, 2),
                }
            assert self._proc is not None and self._proc.stdin is not None
            try:
                self._proc.stdin.write(b64 + "\n")
                self._proc.stdin.flush()
                line = self._readline_bounded(self._timeout_s)
                if not line:
                    self.close()
                    return {"ok": False, "transcript": "", "backend": "windows_sapi", "error": "SAPI timed out or closed"}
                parsed = json.loads(line)
                parsed["backend"] = f"windows_sapi ({self._recognizer_name})"
                parsed["wall_ms"] = round((time.perf_counter_ns() - t0) / 1e6, 2)
                return parsed
            except Exception as exc:
                self.close()
                return {"ok": False, "transcript": "", "backend": "windows_sapi", "error": str(exc)}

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


def _extract_interaction_text(interaction: Any) -> str:
    """Extract text from a Gemini Interactions API response (`model_output` steps or `output_text`)."""
    if interaction is None:
        return ""
    text_parts: list[str] = []
    steps = (
        getattr(interaction, "steps", None)
        or getattr(interaction, "outputs", None)
        or (interaction.get("steps") if isinstance(interaction, dict) else None)
        or (interaction.get("outputs") if isinstance(interaction, dict) else None)
        or []
    )
    for item in steps:
        itype = getattr(item, "type", None) or (item.get("type") if isinstance(item, dict) else "")
        if itype == "model_output":
            content_blocks = (
                getattr(item, "content", None)
                or (item.get("content") if isinstance(item, dict) else [])
                or []
            )
            for blk in content_blocks:
                btype = getattr(blk, "type", None) or (blk.get("type") if isinstance(blk, dict) else "")
                if btype == "text":
                    txt = getattr(blk, "text", None) or (blk.get("text") if isinstance(blk, dict) else "")
                    if txt and str(txt).strip():
                        text_parts.append(str(txt).strip())
        elif itype == "text":
            txt = getattr(item, "text", None) or (item.get("text") if isinstance(item, dict) else "")
            if txt and str(txt).strip():
                text_parts.append(str(txt).strip())
    joined = " ".join(text_parts).strip()
    if joined:
        return joined
    out_txt = getattr(interaction, "output_text", None)
    if out_txt is None and isinstance(interaction, dict):
        out_txt = interaction.get("output_text")
    return str(out_txt or "").strip()


def transcribe_wav_via_gemini(
    wav_bytes: bytes, routing: ModelRoutingConfig
) -> dict[str, Any] | None:
    """Transcribe RAM-only WAV via Gemini Interactions API ONLY if Gate 2 cloud escalation is opted in."""
    if not getattr(routing, "allow_cloud_escalation", False):
        return None
    use_vertex = routing.provider == BackendProvider.GEMINI_VERTEX and bool(
        os.environ.get(routing.vertex_project_env)
    )
    has_direct = bool(os.environ.get(routing.api_key_env))
    if not (use_vertex or has_direct):
        return None
    t0 = time.perf_counter_ns()
    try:
        from google import genai

        base_client_kwargs: dict[str, Any] = {}
        if use_vertex:
            base_client_kwargs.update(
                vertexai=True,
                project=os.environ.get(routing.vertex_project_env),
                location=routing.vertex_location,
            )
        else:
            base_client_kwargs["api_key"] = os.environ.get(routing.api_key_env)

        b64 = base64.b64encode(wav_bytes).decode("ascii")
        audio_block = {"type": "audio", "mime_type": "audio/wav", "data": b64}
        prompt_block = {
            "type": "text",
            "text": (
                "Transcribe the user's short Windows desktop voice command accurately. "
                "Return ONLY the spoken words, no quotes or commentary."
            ),
        }

        # Dedicated fast multimodal fallback (never send Ollama, TTS, image, or decision models)
        fallback_model = "gemini-3.5-flash-lite"

        # 1. Primary: dedicated speech-to-text model on Interactions API v1beta
        last_err: Exception | None = None
        try:
            beta_client = genai.Client(
                **base_client_kwargs,
                http_options={"api_version": "v1beta"},
            )
            resp = beta_client.interactions.create(
                model="gemini-transcribe-1",
                input=[audio_block],
                store=False,
            )
            text = _extract_interaction_text(resp)
            if text:
                ms = round((time.perf_counter_ns() - t0) / 1e6, 2)
                return {
                    "ok": True,
                    "transcript": text,
                    "confidence": 0.96,
                    "backend": "gemini (gemini-transcribe-1)",
                    "transcribe_ms": ms,
                }
        except Exception as exc:
            last_err = exc

        # 2. Fallback: multimodal Gemini Interactions API with audio + transcription prompt
        try:
            client = genai.Client(**base_client_kwargs)
            resp = client.interactions.create(
                model=fallback_model,
                input=[prompt_block, audio_block],
                store=False,
            )
            text = _extract_interaction_text(resp)
            ms = round((time.perf_counter_ns() - t0) / 1e6, 2)
            return {
                "ok": True,
                "transcript": text,
                "confidence": 0.95 if text else 0.0,
                "backend": f"gemini ({fallback_model})",
                "transcribe_ms": ms,
            }
        except Exception as exc:
            last_err = exc

        return {
            "ok": False,
            "transcript": "",
            "backend": "gemini",
            "error": str(last_err) if last_err else "Gemini transcription returned empty text",
            "transcribe_ms": round((time.perf_counter_ns() - t0) / 1e6, 2),
        }
    except Exception as exc:
        return {
            "ok": False,
            "transcript": "",
            "backend": "gemini",
            "error": str(exc),
            "transcribe_ms": round((time.perf_counter_ns() - t0) / 1e6, 2),
        }


class VoiceCaptureEngine:
    """Push-to-talk + WebRTC VAD microphone listener for spoken Visor Desktop tasks."""

    SAMPLE_RATE = 16000
    FRAME_MS = 30
    FRAME_SAMPLES = 480  # 30ms @ 16kHz (required by webrtcvad)

    def __init__(
        self,
        get_routing: Callable[[], ModelRoutingConfig],
        on_transcript: Callable[[str, dict[str, Any]], None] | None = None,
    ) -> None:
        self._get_routing = get_routing
        self._on_transcript = on_transcript
        self._whisper = WarmLocalWhisperTranscriber()
        self._sapi = WarmWindowsSapiTranscriber()
        self._lock = threading.RLock()
        self._recording = False
        self._transcribing = False
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._auto_dispatch = False
        self._target_monitor_id: str | None = None
        self._rms_level = 0.0
        self._speech_detected = False
        self._started_at = 0.0
        self._device_index: int | None = None
        self._device_name = self._detect_default_input_name()
        self._last_transcript = ""
        self._last_confidence = 0.0
        self._last_needs_review = False
        self._last_backend = ""
        self._last_transcribe_ms = 0.0
        self._last_error: str | None = None
        self._transcript_seq = 0

    @staticmethod
    def _detect_default_input_name() -> str:
        try:
            import sounddevice as sd

            info = sd.query_devices(kind="input")
            return str(info.get("name", "Default Microphone"))
        except Exception:
            return "Unavailable"

    @staticmethod
    def list_input_devices() -> list[dict[str, Any]]:
        """List clean deduplicated Windows input microphones (prefer MME/WASAPI user-facing names)."""
        try:
            import sounddevice as sd

            devices = sd.query_devices()
            apis = sd.query_hostapis()
            out: list[dict[str, Any]] = []
            seen_names: set[str] = set()
            for idx, dev in enumerate(devices):
                if int(dev.get("max_input_channels", 0)) <= 0:
                    continue
                api_name = str(apis[int(dev.get("hostapi", 0))].get("name", ""))
                if api_name not in ("MME", "Windows WASAPI", "Windows DirectSound"):
                    continue
                name = " ".join(str(dev.get("name", "")).split())
                if not name or name.lower() in ("microsoft sound mapper - input", "primary sound capture driver"):
                    continue
                norm_key = name.lower()[:28]
                if norm_key in seen_names:
                    continue
                seen_names.add(norm_key)
                out.append(
                    {
                        "index": idx,
                        "name": name,
                        "samplerate": int(round(float(dev.get("default_samplerate", 16000)))),
                    }
                )
            return out[:10]
        except Exception:
            return []

    def set_input_device(self, device_index: int | None) -> dict[str, Any]:
        with self._lock:
            self._device_index = device_index
            if device_index is None:
                self._device_name = self._detect_default_input_name()
            else:
                try:
                    import sounddevice as sd

                    info = sd.query_devices(device_index)
                    self._device_name = " ".join(str(info.get("name", f"Device #{device_index}")).split())
                except Exception as exc:
                    self._device_index = None
                    self._device_name = self._detect_default_input_name()
                    self._last_error = f"Invalid mic device {device_index}: {exc}"
        return self.get_status()

    def prewarm_async(self) -> None:
        """Warm local RTX 4090 Whisper in the background so first spoken command is <120 ms."""
        self._whisper.prewarm_async()

    def get_status(self) -> dict[str, Any]:
        with self._lock:
            duration = round(time.monotonic() - self._started_at, 2) if self._recording else 0.0
            return {
                "recording": self._recording,
                "transcribing": self._transcribing,
                "device_name": self._device_name,
                "device_index": self._device_index,
                "available_devices": self.list_input_devices(),
                "rms_level": round(self._rms_level, 3),
                "speech_detected": self._speech_detected,
                "duration_s": duration,
                "last_transcript": self._last_transcript,
                "confidence": round(self._last_confidence, 3),
                "needs_review": self._last_needs_review,
                "transcript_seq": self._transcript_seq,
                "backend": self._last_backend,
                "transcribe_ms": self._last_transcribe_ms,
                "monitor_id": self._target_monitor_id,
                "whisper": self._whisper.info,
                "error": self._last_error,
            }

    def start_listening(
        self,
        *,
        max_seconds: float = 12.0,
        silence_stop_seconds: float = 1.2,
        auto_dispatch: bool = False,
        monitor_id: str | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            if self._recording:
                if monitor_id is not None:
                    clean_mon = str(monitor_id).strip()
                    self._target_monitor_id = clean_mon or None
                already_recording = True
            else:
                already_recording = False
                self._recording = True
                self._transcribing = False
                self._speech_detected = False
                self._rms_level = 0.0
                self._last_error = None
                self._started_at = time.monotonic()
                self._auto_dispatch = auto_dispatch
                clean_mon = str(monitor_id).strip() if monitor_id is not None else ""
                self._target_monitor_id = clean_mon or None
                self._stop_event.clear()

        if already_recording:
            return self.get_status()

        self._thread = threading.Thread(
            target=self._record_and_transcribe,
            args=(max(2.0, min(20.0, max_seconds)), max(0.5, min(3.0, silence_stop_seconds))),
            name="visor-voice-capture",
            daemon=True,
        )
        self._thread.start()
        return self.get_status()

    def stop_listening(self) -> dict[str, Any]:
        self._stop_event.set()
        t = self._thread
        if t is not None and t.is_alive():
            t.join(timeout=4.0)
        return self.get_status()

    def transcribe_pcm16_bytes(self, pcm_int16: bytes, sample_rate: int = 16000) -> dict[str, Any]:
        """Fast path: RAM-only RTX 4090 faster-whisper (~60-115 ms), then Gemini STT, then SAPI."""
        if self._whisper.is_cached_locally:
            res = self._whisper.transcribe_pcm16(pcm_int16, sample_rate=sample_rate)
            if res.get("ok") and res.get("transcript"):
                return res
        wav_bytes = pcm16_to_wav_bytes(pcm_int16, sample_rate)
        return self.transcribe_wav_bytes(wav_bytes)

    def transcribe_wav_bytes(self, wav_bytes: bytes) -> dict[str, Any]:
        """Transcribe WAV bytes via local GPU faster-whisper -> Gemini Interactions -> Windows SAPI."""
        if self._whisper.is_cached_locally:
            wres = self._whisper.transcribe_wav(wav_bytes)
            if wres.get("ok") and wres.get("transcript"):
                return wres
        routing = self._get_routing()
        gem = transcribe_wav_via_gemini(wav_bytes, routing)
        if gem is not None and gem.get("ok") and gem.get("transcript"):
            return gem
        return self._sapi.transcribe_wav(wav_bytes)

    @staticmethod
    def _resample_int16(samples: np.ndarray, src_rate: int, dst_rate: int) -> np.ndarray:
        if src_rate == dst_rate or samples.size == 0:
            return samples.astype(np.int16, copy=False)
        dst_len = max(1, int(round(samples.size * (dst_rate / float(src_rate)))))
        x_old = np.linspace(0.0, 1.0, num=samples.size, endpoint=False)
        x_new = np.linspace(0.0, 1.0, num=dst_len, endpoint=False)
        resampled = np.interp(x_new, x_old, samples.astype(np.float32))
        return np.clip(np.round(resampled), -32768, 32767).astype(np.int16)

    def _record_and_transcribe(self, max_seconds: float, silence_stop_seconds: float) -> None:
        chunks: list[bytes] = []
        try:
            import sounddevice as sd
            import webrtcvad

            vad = webrtcvad.Vad(2)
            speech_frames = 0
            silence_after_speech = 0
            silence_limit_frames = max(10, int((silence_stop_seconds * 1000.0) / self.FRAME_MS))
            deadline = time.monotonic() + max_seconds
            vad_carry = bytearray()

            with self._lock:
                dev_idx = self._device_index

            # Pick 16 kHz directly if supported, else fall back to device default sample rate + resample
            capture_rate = self.SAMPLE_RATE
            try:
                sd.check_input_settings(device=dev_idx, samplerate=self.SAMPLE_RATE, channels=1, dtype="int16")
            except Exception:
                dev_info = sd.query_devices(dev_idx) if dev_idx is not None else sd.query_devices(kind="input")
                capture_rate = int(round(float(dev_info.get("default_samplerate", 44100))))
            capture_block = max(160, int(round(capture_rate * (self.FRAME_MS / 1000.0))))

            def _callback(indata: np.ndarray, frames: int, _time_info: Any, _status: Any) -> None:
                nonlocal speech_frames, silence_after_speech
                if self._stop_event.is_set():
                    return
                pcm_in = indata[:, 0].astype(np.int16, copy=False)
                pcm = (
                    pcm_in
                    if capture_rate == self.SAMPLE_RATE
                    else self._resample_int16(pcm_in, capture_rate, self.SAMPLE_RATE)
                )
                raw = pcm.tobytes()
                chunks.append(raw)
                rms = float(np.sqrt(np.mean(pcm.astype(np.float32) ** 2))) / 32768.0
                vad_carry.extend(raw)
                frame_bytes = self.FRAME_SAMPLES * 2
                while len(vad_carry) >= frame_bytes:
                    seg = bytes(vad_carry[:frame_bytes])
                    del vad_carry[:frame_bytes]
                    try:
                        is_speech = vad.is_speech(seg, self.SAMPLE_RATE)
                    except Exception:
                        is_speech = rms > 0.025
                    if is_speech:
                        speech_frames += 1
                        silence_after_speech = 0
                    elif speech_frames >= 4:
                        silence_after_speech += 1
                        if silence_after_speech >= silence_limit_frames:
                            self._stop_event.set()
                            break
                with self._lock:
                    self._rms_level = min(1.0, rms * 6.0)
                    if speech_frames >= 3:
                        self._speech_detected = True

            with sd.InputStream(
                device=dev_idx,
                samplerate=capture_rate,
                channels=1,
                dtype="int16",
                blocksize=capture_block,
                callback=_callback,
            ):
                while not self._stop_event.is_set() and time.monotonic() < deadline:
                    time.sleep(0.03)
        except Exception as exc:
            with self._lock:
                self._recording = False
                self._transcribing = False
                self._last_error = f"Microphone capture error: {exc}"
            return

        with self._lock:
            self._recording = False
            self._rms_level = 0.0
            self._transcribing = True

        pcm_bytes = b"".join(chunks)
        if len(pcm_bytes) < self.SAMPLE_RATE // 4:  # <125 ms captured
            with self._lock:
                self._transcribing = False
                self._last_error = "No speech captured (try speaking slightly longer)."
            return

        pcm_norm = normalize_pcm16_audio(pcm_bytes, sample_rate=self.SAMPLE_RATE)
        result = self.transcribe_pcm16_bytes(pcm_norm, sample_rate=self.SAMPLE_RATE)
        transcript = str(result.get("transcript") or "").strip()
        conf = float(result.get("confidence") or 0.0)
        backend_name = str(result.get("backend") or "")
        needs_review = should_review_voice_transcript(transcript, conf, backend_name)

        with self._lock:
            self._transcribing = False
            self._last_backend = backend_name
            self._last_confidence = conf
            self._last_needs_review = needs_review
            self._last_transcribe_ms = float(result.get("transcribe_ms") or 0.0)
            target_mon = self._target_monitor_id
            auto_dispatch = self._auto_dispatch
            if transcript:
                self._last_transcript = transcript
                self._transcript_seq += 1
                self._last_error = None
            else:
                self._last_error = str(result.get("error") or "Could not recognize speech; try again or type.")

        if transcript and auto_dispatch and not needs_review and self._on_transcript is not None:
            meta = dict(result)
            if target_mon:
                meta["monitor_id"] = target_mon
            try:
                self._on_transcript(transcript, meta)
            except Exception:
                pass

    def close(self) -> None:
        self._stop_event.set()
        self._whisper.close()
        self._sapi.close()
