// .HMAN member bridge — talks to the local Python server at localhost:8765.
// Everything stays on the member's device.

const BASE =
  ((import.meta as unknown as { env?: Record<string, string> }).env?.VITE_HMAN_BRIDGE) ??
  'http://127.0.0.1:8765'

// Bearer token for remote/production bridges.
// Dev (localhost) typically has no token. Production tunnels must use one.
// Stored in localStorage so it persists across page reloads. Setter lets
// the UI prompt for it when 401 is returned.
const TOKEN_KEY = 'hman.bridge.token'
export const token = {
  get: (): string | null => {
    try { return localStorage.getItem(TOKEN_KEY) } catch { return null }
  },
  set: (v: string | null) => {
    try {
      if (v) localStorage.setItem(TOKEN_KEY, v)
      else localStorage.removeItem(TOKEN_KEY)
    } catch {}
  },
}

function authHeaders(): HeadersInit {
  const t = token.get()
  return t ? { Authorization: `Bearer ${t}` } : {}
}

export interface Health {
  ok: boolean
  version: string
  gpu: boolean
  enrolled: boolean
}

export interface GateStatus {
  name: string
  passing: boolean
  detail: string
}

export interface GatesResponse {
  member_id: string
  gates: GateStatus[]
  last_activation: string | null
  rejections_last_hour: number
}

export interface EnrollmentSession {
  session_id: string
  member_id: string
  prompts: string[]
  current_index: number
  total: number
}

export interface SampleResult {
  ok: boolean
  reason: string
  index: number
  duration_s: number
  rms: number
  peak: number
  embed_ms: number
  self_similarity: number | null
  progress: number
  next_prompt: string | null
}

export interface FinalizeResult {
  saved_to: string
  samples_used: number
  self_consistency: { min: number; mean: number; max: number }
  audit_log: string
}

export interface Gate5Status {
  enrolled: boolean
  armed: boolean
  armed_at: string | null
  threshold: number
  accepts: number
  rejects: number
  last_activation: string | null
  recent_events: { ts: string; passing: boolean; score: number }[]
}

export interface Gate5Unlock {
  armed: boolean
  armed_at: string | null
  threshold: number
}

export interface TranscribeResult {
  text: string
  duration_s: number
  rms: number
}

export interface VoiceRespondResult {
  reply: string
  /** Path on the bridge serving a one-shot signed wav. Null when Piper
   * isn't available — the client falls back to Web Speech Synthesis. */
  tts_url: string | null
}

export interface PairBegin {
  code: string
  url: string
  expires_at: number   // unix epoch seconds
}

export interface PairRedeem {
  token: string
}

async function j<T>(r: Response): Promise<T> {
  if (!r.ok) {
    const body = await r.text().catch(() => '')
    throw new Error(`HTTP ${r.status}: ${body || r.statusText}`)
  }
  return (await r.json()) as T
}

export const hman = {
  async health(): Promise<Health> {
    return j(await fetch(`${BASE}/api/health`, { headers: authHeaders() }))
  },

  async gates(): Promise<GatesResponse> {
    return j(await fetch(`${BASE}/api/gates`, { headers: authHeaders() }))
  },

  async startEnrollment(passphrase: string, memberId = 'member'): Promise<EnrollmentSession> {
    return j(
      await fetch(`${BASE}/api/enrollment/session`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...authHeaders() },
        body: JSON.stringify({ passphrase, member_id: memberId }),
      }),
    )
  },

  async uploadSample(
    sessionId: string,
    index: number,
    audio: Blob,
  ): Promise<SampleResult> {
    const form = new FormData()
    form.append('session_id', sessionId)
    form.append('index', String(index))
    form.append('audio', audio, `sample_${index}.webm`)
    return j(
      await fetch(`${BASE}/api/enrollment/sample`, {
        method: 'POST',
        headers: authHeaders(),
        body: form,
      }),
    )
  },

  async finalize(sessionId: string): Promise<FinalizeResult> {
    const form = new FormData()
    form.append('session_id', sessionId)
    return j(
      await fetch(`${BASE}/api/enrollment/finalize`, {
        method: 'POST',
        headers: authHeaders(),
        body: form,
      }),
    )
  },

  async gate5Status(): Promise<Gate5Status> {
    return j(await fetch(`${BASE}/api/gate5/status`, { headers: authHeaders() }))
  },

  async gate5Unlock(passphrase: string): Promise<Gate5Unlock> {
    return j(
      await fetch(`${BASE}/api/gate5/unlock`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...authHeaders() },
        body: JSON.stringify({ passphrase }),
      }),
    )
  },

  async gate5Lock(): Promise<{ armed: boolean }> {
    return j(
      await fetch(`${BASE}/api/gate5/lock`, { method: 'POST', headers: authHeaders() }),
    )
  },

  // QR-code phone pairing — auth-exempt on the bridge side.
  async pairBegin(): Promise<PairBegin> {
    return j(
      await fetch(`${BASE}/api/pair/begin`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
      }),
    )
  },

  async pairRedeem(code: string): Promise<PairRedeem> {
    return j(
      await fetch(`${BASE}/api/pair/redeem`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ code }),
      }),
    )
  },

  // Sensors — unified API for every capture stream (audio, keystrokes, screen, eeg)
  async sensors(): Promise<SensorStatus[]> {
    return j(await fetch(`${BASE}/api/sensors`, { headers: authHeaders() }))
  },

  async sensorStart(name: string): Promise<SensorStatus> {
    return j(
      await fetch(`${BASE}/api/sensors/${name}/start`, {
        method: 'POST',
        headers: authHeaders(),
      }),
    )
  },

  async sensorStop(name: string): Promise<SensorStatus> {
    return j(
      await fetch(`${BASE}/api/sensors/${name}/stop`, {
        method: 'POST',
        headers: authHeaders(),
      }),
    )
  },

  async sensorRecent(name: string, seconds = 3600): Promise<SensorEntry[]> {
    return j(
      await fetch(`${BASE}/api/sensors/${name}/recent?seconds=${seconds}`, {
        headers: authHeaders(),
      }),
    )
  },

  async sensorsStartAll(): Promise<SensorStatus[]> {
    return j(
      await fetch(`${BASE}/api/sensors/start_all`, {
        method: 'POST',
        headers: authHeaders(),
      }),
    )
  },

  async sensorsStopAll(): Promise<SensorStatus[]> {
    return j(
      await fetch(`${BASE}/api/sensors/stop_all`, {
        method: 'POST',
        headers: authHeaders(),
      }),
    )
  },

  // In-PWA voice loop (issue #9) — push-to-talk in the dashboard
  async transcribe(audio: Blob): Promise<TranscribeResult> {
    const form = new FormData()
    form.append('audio', audio, 'utterance.webm')
    return j(
      await fetch(`${BASE}/api/audio/transcribe`, {
        method: 'POST',
        headers: authHeaders(),
        body: form,
      }),
    )
  },

  async voiceRespond(text: string, context?: string): Promise<VoiceRespondResult> {
    return j(
      await fetch(`${BASE}/api/voice/respond`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...authHeaders() },
        body: JSON.stringify({ text, context: context ?? null }),
      }),
    )
  },

  /** Build an absolute URL for a tts_url returned by /api/voice/respond.
   * Authorization isn't sendable from a plain `<audio>` src, so we
   * fetch the bytes here, blob-URL them, and let the caller play. */
  async fetchVoiceAudio(ttsUrl: string): Promise<string> {
    const r = await fetch(`${BASE}${ttsUrl}`, { headers: authHeaders() })
    if (!r.ok) throw new Error(`HTTP ${r.status}: ${await r.text().catch(() => '')}`)
    const blob = await r.blob()
    return URL.createObjectURL(blob)
  },

  // Desktop Hands — Five-Gate Windows observation & gated actuation
  async desktopState(): Promise<DesktopHandsState> {
    return j(await fetch(`${BASE}/api/desktop/state`, { headers: authHeaders() }))
  },

  async desktopObserve(opts: {
    monitor_id?: string
    target_width?: number
    quality?: number
    crop_x_norm?: number
    crop_y_norm?: number
    force_fresh?: boolean
    include_ocr?: boolean
  } = {}): Promise<DesktopFramePayload> {
    return j(
      await fetch(`${BASE}/api/desktop/observe`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...authHeaders() },
        body: JSON.stringify(opts),
      }),
    )
  },

  async desktopOcr(opts: {
    monitor_id?: string
    crop_x_norm?: number
    crop_y_norm?: number
  } = {}): Promise<DesktopOcrResult> {
    return j(
      await fetch(`${BASE}/api/desktop/ocr`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...authHeaders() },
        body: JSON.stringify(opts),
      }),
    )
  },

  async desktopAnnotate(opts: {
    clear?: boolean
    monitor_id?: string
    label?: string
    box_norm?: [number, number, number, number]
    point_norm?: [number, number]
  }): Promise<{ cleared: boolean; annotations: DesktopAnnotation[]; overlay_enabled: boolean }> {
    return j(
      await fetch(`${BASE}/api/desktop/annotate`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...authHeaders() },
        body: JSON.stringify(opts),
      }),
    )
  },

  async desktopRunTask(goal: string, monitorId?: string): Promise<{ started: Record<string, unknown>; state: DesktopHandsState }> {
    return j(
      await fetch(`${BASE}/api/desktop/tasks/run`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...authHeaders() },
        body: JSON.stringify({ goal, monitor_id: monitorId, source_modality: 'typed' }),
      }),
    )
  },

  async desktopTaskControl(op: 'pause' | 'resume' | 'stop' | 'complete' | 'status', taskId?: string): Promise<{ outcome: Record<string, unknown>; state: DesktopHandsState }> {
    return j(
      await fetch(`${BASE}/api/desktop/tasks/control`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...authHeaders() },
        body: JSON.stringify({ op, task_id: taskId }),
      }),
    )
  },

  async desktopSetMode(opts: {
    armed_mode?: DesktopArmedMode
    overlay_enabled?: boolean
    allow_cloud_escalation?: boolean
    resume_active_task?: boolean
  }): Promise<{ outcome: Record<string, unknown>; state: DesktopHandsState }> {
    return j(
      await fetch(`${BASE}/api/desktop/mode`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...authHeaders() },
        body: JSON.stringify(opts),
      }),
    )
  },

  async desktopResolveConfirmation(confirmationId: string, approved: boolean): Promise<{ outcome: Record<string, unknown>; state: DesktopHandsState }> {
    return j(
      await fetch(`${BASE}/api/desktop/confirmations/${encodeURIComponent(confirmationId)}`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...authHeaders() },
        body: JSON.stringify({ approved }),
      }),
    )
  },

  async desktopStop(reason = 'Member emergency stop'): Promise<{ stop: Record<string, unknown>; state: DesktopHandsState }> {
    return j(
      await fetch(`${BASE}/api/desktop/stop`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...authHeaders() },
        body: JSON.stringify({ reason }),
      }),
    )
  },

  async desktopVoiceCommand(audio: Blob, monitorId?: string, dispatch = true): Promise<{
    voice_command: {
      accepted: boolean
      gate5_enrolled: boolean
      gate5_armed: boolean
      gate5_passing: boolean
      score: number | null
      transcript: string
      confidence?: number
      needs_review?: boolean
      backend?: string
      transcribe_ms?: number
      reason?: string
    }
    state: DesktopHandsState
  }> {
    const form = new FormData()
    form.append('audio', audio, 'desktop_cmd.webm')
    if (monitorId) form.append('monitor_id', monitorId)
    form.append('dispatch', String(dispatch))
    return j(
      await fetch(`${BASE}/api/desktop/voice/command`, {
        method: 'POST',
        headers: authHeaders(),
        body: form,
      }),
    )
  },

  async desktopUpdateBackend(opts: {
    provider?: string
    allow_cloud_escalation?: boolean
    fast_action_model?: string
    voice_live_model?: string
    custom_base_url?: string
  }): Promise<{ outcome: Record<string, unknown>; state: DesktopHandsState }> {
    return j(
      await fetch(`${BASE}/api/desktop/backend`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...authHeaders() },
        body: JSON.stringify(opts),
      }),
    )
  },

  async desktopStartOllama(): Promise<{ outcome: { ok?: boolean; message?: string; error?: string }; state: DesktopHandsState }> {
    return j(
      await fetch(`${BASE}/api/desktop/ollama/start`, {
        method: 'POST',
        headers: authHeaders(),
      }),
    )
  },
}

export type DesktopArmedMode = 'dry_run' | 'confirm_each' | 'armed_guarded'

export interface DesktopMonitor {
  monitor_id: string
  device_name: string
  is_primary: boolean
  bounds: { left: number; top: number; width: number; height: number }
  dpi: string
  scale: number
}

export interface DesktopAnnotation {
  id: string
  monitor_id: string
  label: string
  box_norm: [number, number, number, number] | null
  point_norm: [number, number] | null
  color: string
  ttl_remaining_s: number
}

export interface DesktopConfirmation {
  confirmation_id: string
  task_id: string | null
  action: Record<string, unknown>
  reason: string
  rule_id: string
  target_process: string
  target_title: string
  age_s: number
  target_crop_b64?: string
}

export interface DesktopHandsState {
  armed_mode: DesktopArmedMode
  allow_cloud_escalation: boolean
  overlay_enabled: boolean
  overlay_error: string | null
  input_monitor_active: boolean
  stop_hotkey: string
  reobserved_since_last_mutation: boolean
  five_gates: {
    gate1_deliberate: boolean
    gate2_local_only: boolean
    gate3_inner_voice: boolean
    gate4_non_invasive: boolean
    gate5_enrolled: boolean
    gate5_armed: boolean
  }
  topology: {
    fingerprint: string
    monitors: DesktopMonitor[]
  }
  cursor: { monitor_id: string; px: number; py: number; x_norm: number; y_norm: number }
  foreground: {
    hwnd: number
    pid: number
    process_name: string
    window_title: string
    is_elevated: boolean
    on_secure_desktop: boolean
    inspect_ms: number
  }
  held_inputs: string[]
  annotations: DesktopAnnotation[]
  pending_confirmations: DesktopConfirmation[]
  active_task: {
    task_id: string
    goal: string
    status: string
    source_modality: string
    active_monitor: string | null
    resume_notes: string | null
    updated_at: string
  } | null
  recent_tasks: Array<{
    task_id: string
    goal: string
    status: string
    source_modality: string
    active_monitor: string | null
    updated_at: string
  }>
  recent_latencies: Array<Record<string, unknown>>
  agent: {
    state: string
    phase: string
    goal: string
    monitor_id: string
    step_count: number
    last_message: string
    last_error: string | null
    model: string
    provider: string
    last_step_latency: Record<string, number>
    last_planned_action: Record<string, unknown> | null
    last_planned_action_crop_b64?: string
  }
  voice: {
    device_name: string
    whisper?: {
      available: boolean
      loaded: boolean
      model: string | null
      device: string | null
    }
  }
  backend: {
    provider: string
    allow_cloud_escalation: boolean
    voice_live_model: string
    fast_action_model: string
    custom_base_url: string
    ollama_models: string[]
    ollama_installed: boolean
    readiness: {
      provider: string
      ready: boolean
      credential_env: string
      notes: string
    }
  }
  audit_tail: Array<{ seq: number; ts: string; event: string; gate?: number; hash: string }>
}

export interface DesktopFramePayload {
  monitor_id: string
  is_crop: boolean
  width: number
  height: number
  mime_type: string
  size_kb: number
  image_base64: string
  cursor: { px: number; py: number; x_norm: number; y_norm: number }
  foreground: { process_name: string; window_title: string; is_elevated: boolean }
  latency_ms: Record<string, number>
}

export interface DesktopOcrResult {
  ok: boolean
  monitor_id?: string
  text: string
  words: Array<{ text: string; cx_norm?: number; cy_norm?: number }>
  ocr_ms?: number
  wall_ms?: number
  error?: string
}

export interface SensorStatus {
  name: string
  available: boolean
  running: boolean
  started_at: string | null
  last_ts: string | null
  last_error: string | null
  summary: Record<string, unknown>
}

export type SensorEntry = {
  ts: string
  [key: string]: unknown
}
