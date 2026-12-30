// Desktop Hands — .HMAN Five-Gate Windows observation & safety-gated actuation surface.

import { useCallback, useEffect, useState } from 'react'
import {
  AlertTriangle,
  Camera,
  Check,
  Eye,
  Lock,
  Mic,
  Monitor,
  Pause,
  Play,
  RefreshCw,
  ScanText,
  Shield,
  Square,
  Unlock,
  X,
} from 'lucide-react'
import {
  hman,
  type DesktopArmedMode,
  type DesktopFramePayload,
  type DesktopHandsState,
  type DesktopOcrResult,
} from '../lib/hman'
import { useVoiceRecorder } from '../lib/useVoiceRecorder'

export function DesktopHandsPage() {
  const [state, setState] = useState<DesktopHandsState | null>(null)
  const [frame, setFrame] = useState<DesktopFramePayload | null>(null)
  const [crop, setCrop] = useState<DesktopFramePayload | null>(null)
  const [ocr, setOcr] = useState<DesktopOcrResult | null>(null)
  const [selectedMonitor, setSelectedMonitor] = useState<string>('DISPLAY1')
  const [goal, setGoal] = useState('')
  const [busy, setBusy] = useState(false)
  const [notice, setNotice] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [voiceBusy, setVoiceBusy] = useState(false)
  const [g5Passphrase, setG5Passphrase] = useState('')
  const [g5Busy, setG5Busy] = useState(false)
  const [micDevices, setMicDevices] = useState<Array<{ deviceId: string; label: string }>>([])
  const [selectedMicId, setSelectedMicId] = useState<string>('')

  const recorder = useVoiceRecorder()

  const refreshMics = useCallback(async () => {
    try {
      if (!navigator.mediaDevices?.enumerateDevices) return
      const all = await navigator.mediaDevices.enumerateDevices()
      const inputs = all
        .filter((d) => d.kind === 'audioinput')
        .map((d, idx) => ({
          deviceId: d.deviceId,
          label: d.label || (d.deviceId === 'default' ? 'System Default Mic' : `Microphone ${idx + 1}`),
        }))
      setMicDevices(inputs)
      setSelectedMicId((prev) => {
        if (prev && inputs.some((d) => d.deviceId === prev)) return prev
        const airpods = inputs.find((d) => d.label.toLowerCase().includes('airpod'))
        return airpods ? airpods.deviceId : inputs[0]?.deviceId ?? ''
      })
    } catch {
      // Ignore permission errors before first mic grant
    }
  }, [])

  useEffect(() => {
    void refreshMics()
    const handler = () => void refreshMics()
    navigator.mediaDevices?.addEventListener?.('devicechange', handler)
    return () => navigator.mediaDevices?.removeEventListener?.('devicechange', handler)
  }, [refreshMics])

  const loadState = useCallback(async () => {
    try {
      const s = await hman.desktopState()
      setState(s)
      setError(null)
      if (!selectedMonitor && s.cursor?.monitor_id) {
        setSelectedMonitor(s.cursor.monitor_id)
      }
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Desktop Hands bridge unreachable')
    }
  }, [selectedMonitor])

  const captureFrame = useCallback(
    async (monitorId?: string, forceFresh = true) => {
      try {
        const mon = monitorId || selectedMonitor || state?.cursor?.monitor_id || 'DISPLAY1'
        const f = await hman.desktopObserve({
          monitor_id: mon,
          target_width: 1280,
          quality: 72,
          force_fresh: forceFresh,
        })
        setFrame(f)
        setError(null)
      } catch (e) {
        setError(e instanceof Error ? e.message : 'Capture failed')
      }
    },
    [selectedMonitor, state?.cursor?.monitor_id],
  )

  useEffect(() => {
    void loadState()
  }, [loadState])

  // Poll while agent is running or approvals are pending
  useEffect(() => {
    const active =
      state?.agent?.state === 'running' ||
      state?.agent?.state === 'awaiting_confirmation' ||
      (state?.pending_confirmations?.length ?? 0) > 0
    if (!active) return
    const t = window.setInterval(() => {
      void loadState()
    }, 750)
    return () => window.clearInterval(t)
  }, [state?.agent?.state, state?.pending_confirmations?.length, loadState])

  const handleModeChange = async (armed_mode: DesktopArmedMode) => {
    setBusy(true)
    try {
      const res = await hman.desktopSetMode({ armed_mode })
      setState(res.state)
      setNotice(`Mode: ${armed_mode}`)
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Mode switch failed')
    } finally {
      setBusy(false)
    }
  }

  const handleToggleOverlay = async () => {
    if (!state) return
    try {
      const res = await hman.desktopSetMode({ overlay_enabled: !state.overlay_enabled })
      setState(res.state)
      setNotice(`Overlay: ${res.state.overlay_enabled ? 'ON' : 'OFF'}`)
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Overlay toggle failed')
    }
  }

  const handleToggleCloud = async () => {
    if (!state) return
    const nextAllow = !state.allow_cloud_escalation
    try {
      const res = await hman.desktopSetMode({ allow_cloud_escalation: nextAllow })
      setState(res.state)
      setNotice(
        nextAllow
          ? 'Gate 2: Cloud escalation explicitly enabled for this session'
          : 'Gate 2: Sovereign local-only mode restored (loopback Ollama + Whisper)',
      )
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Cloud escalation toggle failed')
    }
  }

  const handleStop = async () => {
    try {
      const res = await hman.desktopStop('Member clicked STOP & RELEASE in .HMAN dashboard')
      setState(res.state)
      setNotice('STOPPED — all held inputs released')
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Stop failed')
    }
  }

  const handleRunTask = async (e: React.FormEvent) => {
    e.preventDefault()
    const trimmed = goal.trim()
    if (!trimmed) return
    setBusy(true)
    try {
      const res = await hman.desktopRunTask(trimmed, selectedMonitor)
      setState(res.state)
      setGoal('')
      setNotice(`Running: ${trimmed}`)
      void captureFrame(selectedMonitor, true)
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Task dispatch failed')
    } finally {
      setBusy(false)
    }
  }

  const handleVoiceToggle = async () => {
    if (recorder.state === 'recording') {
      setVoiceBusy(true)
      try {
        const blob = await recorder.stop()
        if (!blob) return
        const res = await hman.desktopVoiceCommand(blob, selectedMonitor, true)
        setState(res.state)
        const vc = res.voice_command
        if (!vc.accepted) {
          setNotice(vc.reason || 'Gate 5 rejected utterance (dropped silently)')
        } else if (vc.needs_review) {
          setGoal(vc.transcript)
          setNotice(`Review voice (${Math.round((vc.confidence ?? 0) * 100)}%): "${vc.transcript}"`)
        } else if (vc.transcript) {
          setNotice(`Heard (${vc.transcribe_ms?.toFixed(0) ?? '?'} ms): "${vc.transcript}"`)
          void captureFrame(selectedMonitor, true)
        }
      } catch (e) {
        setError(e instanceof Error ? e.message : 'Voice command failed')
      } finally {
        setVoiceBusy(false)
      }
      return
    }
    await recorder.start(selectedMicId || undefined)
    void refreshMics()
  }

  const handleGate5Unlock = async (e: React.FormEvent) => {
    e.preventDefault()
    if (!g5Passphrase) return
    setG5Busy(true)
    try {
      await hman.gate5Unlock(g5Passphrase)
      setG5Passphrase('')
      setError(null)
      setNotice('Gate 5 voice-bound verification ARMED')
      await loadState()
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Gate 5 unlock failed')
    } finally {
      setG5Busy(false)
    }
  }

  const handleGate5Lock = async () => {
    setG5Busy(true)
    try {
      await hman.gate5Lock()
      setNotice('Gate 5 locked')
      await loadState()
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Gate 5 lock failed')
    } finally {
      setG5Busy(false)
    }
  }

  const handleConfirm = async (id: string, approved: boolean) => {
    try {
      const res = await hman.desktopResolveConfirmation(id, approved)
      setState(res.state)
      setNotice(approved ? 'Approved & executed' : 'Denied')
      void captureFrame(selectedMonitor, true)
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Confirmation failed')
    }
  }

  const handleImageClick = async (ev: React.MouseEvent<HTMLImageElement>) => {
    const rect = ev.currentTarget.getBoundingClientRect()
    if (rect.width <= 0 || rect.height <= 0) return
    const xNorm = Math.max(0, Math.min(999, Math.round(((ev.clientX - rect.left) / rect.width) * 999)))
    const yNorm = Math.max(0, Math.min(999, Math.round(((ev.clientY - rect.top) / rect.height) * 999)))
    try {
      const c = await hman.desktopObserve({
        monitor_id: selectedMonitor,
        crop_x_norm: xNorm,
        crop_y_norm: yNorm,
        quality: 85,
      })
      setCrop(c)
      setNotice(`1:1 crop @ (${xNorm}, ${yNorm})`)
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Crop failed')
    }
  }

  const handleOcr = async () => {
    try {
      const res = await hman.desktopOcr({ monitor_id: selectedMonitor })
      setOcr(res)
      setNotice(`WinRT OCR: ${res.words?.length ?? 0} words in ${res.ocr_ms ?? res.wall_ms ?? '?'} ms`)
    } catch (e) {
      setError(e instanceof Error ? e.message : 'OCR failed')
    }
  }

  const mode = state?.armed_mode ?? 'dry_run'
  const monitors = state?.topology?.monitors ?? []
  const g = state?.five_gates

  return (
    <div className="space-y-4 max-w-7xl mx-auto">
      {/* Header + Safety Mode + Emergency STOP */}
      <div className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-border bg-surface p-4">
        <div className="flex items-center gap-3">
          <div className="flex h-10 w-10 items-center justify-center rounded-lg bg-primary/20 text-primary">
            <Monitor className="h-5 w-5" />
          </div>
          <div>
            <h1 className="text-lg font-bold leading-tight">Desktop Hands</h1>
            <p className="text-xs text-text-secondary">
              Sovereign Windows observation &amp; gated actuation · Stop anywhere: <span className="font-mono">{state?.stop_hotkey ?? 'Ctrl+Alt+Pause'}</span>
            </p>
          </div>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <div className="inline-flex rounded-lg border border-border bg-background p-1 gap-1">
            {(['dry_run', 'armed_guarded', 'confirm_each'] as DesktopArmedMode[]).map((m) => (
              <button
                key={m}
                type="button"
                disabled={busy}
                onClick={() => void handleModeChange(m)}
                title={
                  m === 'dry_run'
                    ? 'Preview planned actions without OS input'
                    : m === 'armed_guarded'
                      ? 'Auto-executes routine actions with no approval popups; only confirms Send/Delete/Pay/Install/Security'
                      : 'Pause and ask for approval before every single click/keystroke'
                }
                className={`px-2.5 py-1 text-xs font-semibold rounded-md transition-colors ${
                  mode === m
                    ? m === 'dry_run'
                      ? 'bg-primary text-white'
                      : m === 'armed_guarded'
                        ? 'bg-green-600 text-white'
                        : 'bg-amber-500 text-black'
                    : 'text-text-secondary hover:text-white'
                }`}
              >
                {m === 'dry_run' ? 'Dry Run' : m === 'armed_guarded' ? 'Armed (Auto)' : 'Confirm Each'}
              </button>
            ))}
          </div>

          <button
            type="button"
            onClick={() => void handleToggleOverlay()}
            className="inline-flex items-center gap-1.5 rounded-lg border border-border bg-background px-3 py-1.5 text-xs font-medium hover:border-primary"
          >
            <Eye className="h-3.5 w-3.5" />
            Overlay: {state?.overlay_enabled ? 'ON' : 'OFF'}
          </button>

          <button
            type="button"
            onClick={() => void handleStop()}
            className="inline-flex items-center gap-1.5 rounded-lg bg-red-600 px-3.5 py-1.5 text-xs font-bold text-white hover:bg-red-500"
          >
            <AlertTriangle className="h-4 w-4" />
            STOP &amp; RELEASE
          </button>
        </div>
      </div>

      {/* Five-Gate Strip */}
      <div className="flex flex-wrap items-center gap-2 text-xs">
        <span className="inline-flex items-center gap-1 rounded-full bg-green-500/15 px-2.5 py-1 text-green-300">
          <Shield className="h-3 w-3" /> G1 Deliberate
        </span>
        <span
          className={`inline-flex items-center gap-1 rounded-full px-2.5 py-1 ${
            g?.gate2_local_only !== false ? 'bg-green-500/15 text-green-300' : 'bg-amber-500/15 text-amber-300'
          }`}
        >
          G2 {g?.gate2_local_only !== false ? 'Local-Only' : 'Cloud Opt-In'}
        </span>
        <span className="inline-flex items-center gap-1 rounded-full bg-green-500/15 px-2.5 py-1 text-green-300">
          G3 Inner-Voice
        </span>
        <span className="inline-flex items-center gap-1 rounded-full bg-green-500/15 px-2.5 py-1 text-green-300">
          G4 Non-Invasive
        </span>
        <span
          className={`inline-flex items-center gap-1 rounded-full px-2.5 py-1 ${
            g?.gate5_armed ? 'bg-green-500/15 text-green-300' : 'bg-amber-500/15 text-amber-300'
          }`}
        >
          G5 {g?.gate5_armed ? 'Voice-Bound Armed' : g?.gate5_enrolled ? 'Voice Locked' : 'Voice Unenrolled'}
        </span>
        {g?.gate5_armed && (
          <button
            type="button"
            disabled={g5Busy}
            onClick={() => void handleGate5Lock()}
            className="inline-flex items-center gap-1 rounded-full border border-border bg-background px-2.5 py-0.5 text-text-secondary hover:text-white"
          >
            <Lock className="h-3 w-3" /> Lock G5
          </button>
        )}
        {notice && <span className="ml-auto text-primary font-medium">{notice}</span>}
        {error && <span className="ml-auto text-red-400 font-medium">{error}</span>}
      </div>

      {/* Inline Gate 5 Passphrase Unlock (when voice reference is enrolled but locked) */}
      {g?.gate5_enrolled && !g?.gate5_armed && (
        <form
          onSubmit={handleGate5Unlock}
          className="flex flex-wrap items-center gap-2 rounded-xl border border-amber-500/40 bg-amber-500/10 px-3 py-2.5 text-xs"
        >
          <Unlock className="h-4 w-4 text-amber-300 shrink-0" />
          <span className="text-amber-200 font-medium">
            Gate 5 Voice Lock: enter your .HMAN passphrase to decrypt your voice reference in RAM for Speak (G5).
          </span>
          <input
            type="password"
            value={g5Passphrase}
            onChange={(e) => setG5Passphrase(e.target.value)}
            placeholder="Member passphrase…"
            className="ml-auto w-48 rounded-lg border border-border bg-background px-2.5 py-1.5 text-xs text-white placeholder:text-text-secondary focus:border-primary focus:outline-none"
          />
          <button
            type="submit"
            disabled={g5Busy || !g5Passphrase}
            className="rounded-lg bg-amber-500 px-3 py-1.5 text-xs font-semibold text-black hover:bg-amber-400 disabled:opacity-50"
          >
            {g5Busy ? 'Unlocking…' : 'Unlock Gate 5'}
          </button>
        </form>
      )}

      {/* Helpful banner if member is in Confirm Each mode */}
      {mode === 'confirm_each' && (
        <div className="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-amber-500/30 bg-amber-500/10 px-3 py-2 text-xs">
          <span className="text-amber-200">
            <strong>Confirm Each</strong> pauses before every single click/keystroke. Switch to <strong>Armed (Auto)</strong> to run routine commands like &ldquo;open edge&rdquo; with zero approval popups (Send/Delete/Pay/Install/Security stay guarded).
          </span>
          <button
            type="button"
            onClick={() => void handleModeChange('armed_guarded')}
            className="rounded-lg bg-green-600 px-3 py-1 text-xs font-semibold text-white hover:bg-green-500"
          >
            Switch to Armed (Auto)
          </button>
        </div>
      )}

      {/* Deliberate Task & Gate-5 Voice Command Bar */}
      <form onSubmit={handleRunTask} className="flex flex-wrap items-center gap-2 rounded-xl border border-border bg-surface p-3">
        <button
          type="button"
          disabled={voiceBusy}
          onClick={() => void handleVoiceToggle()}
          className={`inline-flex items-center gap-1.5 rounded-lg px-3 py-2 text-xs font-semibold transition-colors ${
            recorder.state === 'recording'
              ? 'bg-red-600 text-white animate-pulse'
              : 'border border-border bg-background text-white hover:border-primary'
          }`}
          title="Gate 5 voice-bound push-to-talk (Resemblyzer verify -> RTX 4090 Whisper)"
        >
          {recorder.state === 'recording' ? <Square className="h-3.5 w-3.5" /> : <Mic className="h-3.5 w-3.5" />}
          {recorder.state === 'recording' ? 'Stop Mic' : voiceBusy ? 'Verifying…' : 'Speak (G5)'}
        </button>

        <input
          type="text"
          value={goal}
          onChange={(e) => setGoal(e.target.value)}
          placeholder="Direct desktop command (e.g. 'open chrome', 'highlight the taskbar without clicking')…"
          className="flex-1 min-w-[200px] rounded-lg border border-border bg-background px-3 py-2 text-sm text-white placeholder:text-text-secondary focus:border-primary focus:outline-none"
        />

        <button
          type="submit"
          disabled={busy || !goal.trim()}
          className="inline-flex items-center gap-1.5 rounded-lg bg-primary px-4 py-2 text-xs font-semibold text-white hover:opacity-90 disabled:opacity-50"
        >
          <Play className="h-3.5 w-3.5" />
          Run
        </button>

        {state?.agent?.state === 'running' && (
          <button
            type="button"
            onClick={() => void hman.desktopTaskControl('pause').then((r) => setState(r.state))}
            className="inline-flex items-center gap-1 rounded-lg border border-border bg-background px-3 py-2 text-xs font-medium"
          >
            <Pause className="h-3.5 w-3.5" /> Pause
          </button>
        )}
        {(state?.agent?.state === 'paused' || state?.agent?.state === 'interrupted') && (
          <button
            type="button"
            onClick={() =>
              void hman.desktopTaskControl('resume', state.active_task?.task_id).then((r) => {
                setState(r.state)
                setNotice('Resumed')
              })
            }
            className="inline-flex items-center gap-1 rounded-lg bg-amber-500 px-3 py-2 text-xs font-semibold text-black hover:bg-amber-400"
          >
            <Play className="h-3.5 w-3.5" /> Resume
          </button>
        )}
      </form>

      {/* Main Split Grid */}
      <div className="grid grid-cols-1 lg:grid-cols-12 gap-4">
        {/* Left: Multi-Monitor Canvas + 1:1 Crop + OCR */}
        <div className="lg:col-span-7 space-y-3">
          <div className="rounded-xl border border-border bg-surface p-3 space-y-3">
            <div className="flex flex-wrap items-center gap-2">
              <div className="inline-flex rounded-lg border border-border bg-background p-1 gap-1">
                {monitors.map((m) => (
                  <button
                    key={m.monitor_id}
                    type="button"
                    onClick={() => {
                      setSelectedMonitor(m.monitor_id)
                      setCrop(null)
                      void captureFrame(m.monitor_id, true)
                    }}
                    className={`px-2.5 py-1 text-xs rounded-md font-medium ${
                      selectedMonitor === m.monitor_id ? 'bg-primary text-white' : 'text-text-secondary hover:text-white'
                    }`}
                  >
                    {m.monitor_id} ({m.bounds.width}×{m.bounds.height})
                  </button>
                ))}
              </div>
              <button
                type="button"
                onClick={() => void captureFrame(selectedMonitor, true)}
                className="inline-flex items-center gap-1 rounded-lg bg-primary/20 text-primary px-2.5 py-1 text-xs font-semibold hover:bg-primary/30"
              >
                <Camera className="h-3.5 w-3.5" /> Capture
              </button>
              <button
                type="button"
                onClick={() => void handleOcr()}
                className="inline-flex items-center gap-1 rounded-lg border border-border bg-background px-2.5 py-1 text-xs font-medium"
              >
                <ScanText className="h-3.5 w-3.5" /> WinRT OCR
              </button>
              <button
                type="button"
                onClick={() => void loadState()}
                className="ml-auto inline-flex items-center gap-1 rounded-lg border border-border bg-background px-2.5 py-1 text-xs text-text-secondary hover:text-white"
              >
                <RefreshCw className="h-3.5 w-3.5" /> Refresh
              </button>
            </div>

            <div className="relative rounded-lg border border-border bg-black overflow-hidden min-h-[220px] flex items-center justify-center">
              {frame ? (
                <img
                  src={`data:${frame.mime_type};base64,${frame.image_base64}`}
                  alt="Live desktop frame (click for 1:1 high-res zoom crop)"
                  onClick={handleImageClick}
                  className="w-full h-auto cursor-crosshair select-none block"
                />
              ) : (
                <div className="p-8 text-center text-xs text-text-secondary">
                  Click <strong>Capture</strong> or run a command to observe {selectedMonitor} (RAM-only, zero frames on disk).
                </div>
              )}
            </div>

            {crop && (
              <div className="flex items-start gap-3 rounded-lg border border-border bg-background p-2.5">
                <img
                  src={`data:${crop.mime_type};base64,${crop.image_base64}`}
                  alt="1:1 zoom crop"
                  className="w-28 h-28 object-cover rounded border border-border"
                />
                <div className="flex-1 text-xs space-y-1">
                  <div className="font-semibold">1:1 Native Zoom Crop ({crop.width}×{crop.height}, {crop.size_kb} KB)</div>
                  <div className="font-mono text-text-secondary">Encode: {crop.latency_ms?.encode_ms ?? '?'} ms</div>
                  <button
                    type="button"
                    onClick={() => setCrop(null)}
                    className="rounded border border-border px-2 py-0.5 text-text-secondary hover:text-white"
                  >
                    Dismiss
                  </button>
                </div>
              </div>
            )}

            {ocr && (
              <div className="rounded-lg border border-border bg-background p-2.5 text-xs space-y-1">
                <div className="flex items-center justify-between">
                  <span className="font-semibold">
                    WinRT OCR ({ocr.words?.length ?? 0} words · {ocr.ocr_ms ?? ocr.wall_ms ?? '?'} ms)
                  </span>
                  <button type="button" onClick={() => setOcr(null)} className="text-text-secondary hover:text-white">
                    Dismiss
                  </button>
                </div>
                <pre className="max-h-28 overflow-y-auto whitespace-pre-wrap font-mono text-[11px] text-text-secondary">
                  {ocr.ok ? ocr.text || '(no text)' : ocr.error}
                </pre>
              </div>
            )}
          </div>
        </div>

        {/* Right: Approval Gate, Dry-Run Preview, Sovereign Backend, Audit */}
        <div className="lg:col-span-5 space-y-3">
          {/* Pending Confirmations */}
          {(state?.pending_confirmations?.length ?? 0) > 0 && (
            <div className="rounded-xl border border-amber-500/50 bg-amber-500/10 p-3 space-y-2">
              <h2 className="text-xs font-bold uppercase tracking-wide text-amber-300">
                Approval Required ({state!.pending_confirmations.length})
              </h2>
              {state!.pending_confirmations.map((c) => (
                <div key={c.confirmation_id} className="rounded-lg border border-amber-500/30 bg-background p-2.5 space-y-2">
                  <div className="flex gap-2.5 items-start">
                    {c.target_crop_b64 && (
                      <img
                        src={`data:image/jpeg;base64,${c.target_crop_b64}`}
                        alt="Target crop"
                        className="w-20 h-20 object-cover rounded border border-amber-500/50 shrink-0"
                      />
                    )}
                    <div className="text-xs space-y-1 min-w-0">
                      <div className="font-semibold text-white">{c.reason}</div>
                      <div className="font-mono text-[11px] text-text-secondary break-all">
                        {c.target_process} — {c.target_title}
                      </div>
                      <div className="font-mono text-[11px] text-text-secondary break-all">
                        {JSON.stringify(c.action)}
                      </div>
                    </div>
                  </div>
                  <div className="flex gap-2">
                    <button
                      type="button"
                      onClick={() => void handleConfirm(c.confirmation_id, true)}
                      className="inline-flex items-center gap-1 rounded-md bg-green-600 px-3 py-1 text-xs font-semibold text-white hover:bg-green-500"
                    >
                      <Check className="h-3.5 w-3.5" /> Approve &amp; Execute
                    </button>
                    <button
                      type="button"
                      onClick={() => void handleConfirm(c.confirmation_id, false)}
                      className="inline-flex items-center gap-1 rounded-md bg-red-600 px-3 py-1 text-xs font-semibold text-white hover:bg-red-500"
                    >
                      <X className="h-3.5 w-3.5" /> Deny
                    </button>
                  </div>
                </div>
              ))}
            </div>
          )}

          {/* Dry Run Preview */}
          {state?.agent?.state === 'dry_run_preview' && state.agent.last_planned_action && (
            <div className="rounded-xl border border-amber-500/40 bg-surface p-3 space-y-2">
              <div className="text-xs font-bold text-amber-300 uppercase">Dry Run Preview</div>
              <div className="flex gap-2.5 items-start">
                {state.agent.last_planned_action_crop_b64 && (
                  <img
                    src={`data:image/jpeg;base64,${state.agent.last_planned_action_crop_b64}`}
                    alt="Planned target crop"
                    className="w-20 h-20 object-cover rounded border border-border shrink-0"
                  />
                )}
                <div className="text-xs space-y-1 min-w-0">
                  <div className="font-medium">{state.agent.goal}</div>
                  <div className="font-mono text-[11px] text-text-secondary break-all">
                    {JSON.stringify(state.agent.last_planned_action)}
                  </div>
                </div>
              </div>
              <div className="flex flex-wrap gap-2">
                <button
                  type="button"
                  onClick={() =>
                    void hman
                      .desktopSetMode({ armed_mode: 'confirm_each', resume_active_task: true })
                      .then((r) => setState(r.state))
                  }
                  className="rounded-md bg-amber-500 px-2.5 py-1 text-xs font-semibold text-black"
                >
                  Confirm Each &amp; Run
                </button>
                <button
                  type="button"
                  onClick={() =>
                    void hman
                      .desktopSetMode({ armed_mode: 'armed_guarded', resume_active_task: true })
                      .then((r) => setState(r.state))
                  }
                  className="rounded-md bg-primary px-2.5 py-1 text-xs font-semibold text-white"
                >
                  Armed Guarded &amp; Run
                </button>
              </div>
            </div>
          )}

          {/* Active Window & Sovereignty Posture */}
          <div className="rounded-xl border border-border bg-surface p-3 space-y-2 text-xs">
            <h2 className="font-bold uppercase tracking-wide text-text-secondary">Runtime &amp; Gate 2 Sovereignty</h2>
            <div className="grid grid-cols-[110px_1fr] gap-y-1.5 gap-x-2">
              <span className="text-text-secondary">Foreground</span>
              <span className="font-mono truncate">
                {state?.foreground?.process_name || '—'} {state?.foreground?.is_elevated ? '(UIPI ELEVATED)' : ''}
              </span>
              <span className="text-text-secondary">Vision Route</span>
              <span className="font-mono">
                {state?.backend?.provider}:{state?.backend?.fast_action_model}
              </span>
              <span className="text-text-secondary">Local Whisper</span>
              <span className="font-mono">
                {state?.voice?.whisper?.available
                  ? `${state.voice.whisper.model} (${state.voice.whisper.device ?? 'cached'})`
                  : 'Windows SAPI fallback'}
              </span>
              <span className="text-text-secondary">Browser Mic</span>
              <span>
                <select
                  value={selectedMicId}
                  onChange={(e) => setSelectedMicId(e.target.value)}
                  className="w-full rounded border border-border bg-background px-2 py-1 text-[11px] text-white"
                >
                  {micDevices.length === 0 ? (
                    <option value="">System Default (AirPods Pro)</option>
                  ) : (
                    micDevices.map((d) => (
                      <option key={d.deviceId} value={d.deviceId}>
                        {d.label}
                      </option>
                    ))
                  )}
                </select>
              </span>
              <span className="text-text-secondary">Held Inputs</span>
              <span className="font-mono">{state?.held_inputs?.length ?? 0} active holds</span>
              <span className="text-text-secondary">Agent Step</span>
              <span>
                {state?.agent?.state ?? 'idle'} · {state?.agent?.last_message || 'Ready'}
              </span>
            </div>

            <div className="pt-2 border-t border-border flex flex-wrap items-center justify-between gap-2">
              <span className="text-text-secondary">
                {state?.allow_cloud_escalation
                  ? 'Cloud escalation ON (opt-in)'
                  : 'Loopback only (0 outbound network)'}
              </span>
              <div className="flex gap-2">
                {state?.backend?.ollama_installed && !state.backend.ollama_models?.length && (
                  <button
                    type="button"
                    onClick={() => void hman.desktopStartOllama().then((r) => setState(r.state))}
                    className="rounded-md bg-amber-500/20 text-amber-300 px-2.5 py-1 font-medium"
                  >
                    Start Ollama
                  </button>
                )}
                <button
                  type="button"
                  onClick={() => void handleToggleCloud()}
                  className="rounded-md border border-border bg-background px-2.5 py-1 font-medium hover:border-primary"
                >
                  {state?.allow_cloud_escalation ? 'Lock Local-Only' : 'Opt-In Cloud'}
                </button>
              </div>
            </div>
          </div>

          {/* Hash-Chained Audit Tail */}
          <div className="rounded-xl border border-border bg-surface p-3 space-y-1.5 text-xs">
            <h2 className="font-bold uppercase tracking-wide text-text-secondary">Hash-Chained Audit Tail</h2>
            {(state?.audit_tail?.length ?? 0) === 0 ? (
              <div className="text-text-secondary">No desktop events logged yet.</div>
            ) : (
              <div className="space-y-1 max-h-40 overflow-y-auto font-mono text-[11px]">
                {state!.audit_tail
                  .slice()
                  .reverse()
                  .map((ev) => (
                    <div key={ev.seq} className="flex items-center justify-between gap-2 border-b border-border/50 pb-1">
                      <span className="truncate">
                        #{ev.seq} {ev.gate ? `[G${ev.gate}] ` : ''}
                        {ev.event}
                      </span>
                      <span className="text-text-secondary shrink-0">{ev.hash.slice(0, 8)}</span>
                    </div>
                  ))}
              </div>
            )}
          </div>
        </div>
      </div>
    </div>
  )
}
