/** Which sizes cost nothing: zero = 0 credits (['*'] = every size), slow = free only in the queued unlimited-slow mode. */
export interface FreeInfo { zero?: string[]; quota?: string[]; slow?: { days: number; condition: string; res: string[]; extra?: string[] } }
export interface ModelInfo {
  tool?: 'svg' | 'layers' | 'segments' | 'upsample' | null
  free?: FreeInfo | null
  qualities?: string[]                    // quality tiers of this model (low / medium / high ...); [] = no such option
  combos?: [string, string][] | null      // users without credit-model access: the free [size, quality] pairs ('' = the default quality)
  key: string; name: string; ratios: string[]; sizes: string[]
  provider?: 'flow' | 'gpt' | 'chatgpt' | 'xyq' | 'libtv' | 'lovart'   // where the model runs; direct Flow models leave it out
  legacy?: string             // the key a card saved before the aggregation API used (so old boards keep their model)
  tag?: string                // small label in the model menu, e.g. "ChatGPT Plus"
  kind?: 'image' | 'video'    // aggregation-service models say what they make
  refs?: boolean              // false = cannot take reference pictures
  available?: boolean         // false = the backend is configured but not reachable right now
}
export interface GptWindow { limit: number; used: number; remaining: number | null; resets_in: number | null }
export interface GptQuota { hour: GptWindow; day: GptWindow }
export interface UpscaleOption { size: string; target: number; engine: string }
export interface UpscaleInfo { enabled: boolean; options: UpscaleOption[] }
export interface BoardMeta { id: string; name: string; created: number; updated: number; thumbs?: string[] }
/** What a video model accepts (from terry2api's model_info): empty lists mean the option is not offered. */
export interface VideoModelInfo {
  ratios: string[]; resolutions: string[]; sound: boolean
  durations: { options?: number[]; min?: number; max?: number; step?: number; default?: number | string | null } | null
  default_ratio?: string | null; default_resolution?: string | null
}
export interface VideoModel extends Pick<ModelInfo, 'key' | 'name' | 'provider' | 'tag'> { vip?: boolean; info?: VideoModelInfo | null; free?: FreeInfo | null }
export interface VideoJobRequest {
  board: string; node: string | null; model: string; prompt: string; ratio: string; resolution: string
  duration: number; sound: boolean; mode: 'auto' | 'reference'; refs: string[]; count: number
}
export interface VideoQuote {
  amount: number; unit?: string; balance?: number
  unlimited?: { name: string; days: number; condition: string; eligible: boolean } | null
  quota_free?: boolean            // 0 only while the account's free allowance lasts; after that the normal price is charged
  typical_paid?: number | null    // what the last real run of this model at this size cost (credits)
  typical_wait?: { seconds: number; samples: number; min: number; max: number } | null   // measured, not guessed: slow-mode jobs of this model
}
export interface CloudBalance {
  provider: string; name: string; ok: boolean; balance: number | string | null; expire: string; error: string
  unlimited: { name: string; days: number; condition: string }[]; detail: Record<string, number | string>
}
export interface AudioModelParam {
  key: string
  label: string
  type: 'number' | 'select' | 'boolean'
  default: number | string | boolean
  min?: number
  max?: number
  step?: number
  values?: string[]
  valueLabels?: Record<string, string>
}
export interface AudioModelInfo {
  key: string
  name: string
  family: 'qwen3_tts' | 'breeze_tts'
  precision: string
  installed: boolean
  defaults: Record<string, unknown>
  params_schema: AudioModelParam[]
}
export interface AudioJobRequest {
  board: string
  node: string | null
  model: string
  text: string
  voice_desc: string
  count: number
  seed: number
  stream_preview: boolean
  options: Record<string, unknown>
}
export interface AudioMeta {
  duration: number
  sample_rate: number
  channels: number
  seed: number
  model?: string
  model_name?: string
}
export interface AudioFfmpegInfo {
  available: boolean
  path: string
  version: string
  hasRubberband: boolean
  hasSoxr: boolean
  hasAlimiter: boolean
  hasLoudnorm: boolean
  hasPsola: boolean
}
export interface AudioEditSession {
  fileId: string
  fileName: string
  sampleRate: number
  channels: number
  duration: number
  originalCodec: string
  sourceUrl: string
  ffmpeg: AudioFfmpegInfo
}
export interface AudioEditRenderResult {
  ok: boolean
  audioUrl: string
  filename: string
  duration: number
  sampleRate: number
  channels: number
  elapsedMs: number
  engineLabel: string
}
export interface AudioEditCommitResult {
  id: string
  mime: string
  duration: number
  sampleRate: number
  channels: number
  engineLabel: string
}
export interface JobInfo {
  kind?: 'image' | 'video' | 'audio'
  id: string; node: string | null; status: 'queued' | 'running' | 'done' | 'failed' | 'cancelled'
  progress: string; error: string | null; result_asset: string | null; model: string
  result_w: number | null; result_h: number | null
  result_files?: ResultFile[]
  audio_meta?: AudioMeta | null
  label?: string   // "厂商 · 模型名" of the source that made it
}
export interface ResultFile { id: string; mime: string; label: string; w?: number; h?: number }
export interface UserInfo { id: string; name: string; avatar: string; boards?: number; online?: boolean; holder_ip?: string; holder_is_self?: boolean }
export interface AssetInfo { id: string; w: number; h: number; mime: string }

const USER_KEY = 'fc_user'
const TAB_KEY = 'fc_tab_id'
export function getTabClientId(): string {
  try {
    const existing = sessionStorage.getItem(TAB_KEY)
    if (existing) return existing
    const id = typeof crypto !== 'undefined' && crypto.randomUUID
      ? crypto.randomUUID()
      : `${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}`
    sessionStorage.setItem(TAB_KEY, id)
    return id
  } catch {
    return `${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}`
  }
}
export const getUser = () => localStorage.getItem(USER_KEY) || ''
export const setUser = (id: string) => {
  if (getUser() !== id) localStorage.removeItem('fc_me') // cached profile of the previous user
  localStorage.setItem(USER_KEY, id)
}
export const clearUser = () => { localStorage.removeItem(USER_KEY); localStorage.removeItem('fc_me') }

async function call<T>(path: string, init: RequestInit = {}): Promise<T> {
  const headers = new Headers(init.headers)
  headers.set('X-User', encodeURIComponent(getUser()))
  headers.set('X-Client-Id', getTabClientId())
  const res = await fetch(path, { ...init, headers })
  if (!res.ok) {
    let msg = `HTTP ${res.status}`
    try { msg = (await res.json()).error || msg } catch { /* ignore */ }
    throw Object.assign(new Error(String(msg)), { status: res.status })
  }
  return res.json() as Promise<T>
}

const json = (method: string, body: unknown): RequestInit => ({
  method, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
})

export interface LibraryItem {
  asset: string; kind?: 'image' | 'video' | 'audio'; mime?: string; w: number; h: number; created: number; deleted_at?: number | null; in_use?: boolean
  prompt?: string; model?: string; label?: string
  refs?: string[]; ref_metas?: { assetId: string; w: number; h: number }[]; ratio?: string; size?: string; quality?: string
  resolution?: string; sound?: boolean
  duration?: number; sample_rate?: number; channels?: number; voice_desc?: string; seed?: number; used_seed?: number
  audio_options?: Record<string, unknown>
}

export interface UserLockState {
  owner: boolean; locked: boolean; holder_ip: string; rev?: number
}

export const api = {
  library: () => call<{ generated: LibraryItem[]; uploaded: LibraryItem[] }>('/api/library'),
  deleteLibraryItems: (assets: string[]) =>
    call<{ deleted: number; skipped: number; skipped_ids: string[]; freed_bytes: number }>('/api/library/delete', json('POST', { assets })),
  models: () => call<{ models: ModelInfo[]; max_count: number; upscale?: UpscaleInfo }>('/api/models'),
  usage: () => call<{ credits: number | null; image_daily: { name: string; used: number; limit: number }[]; date?: string; gpt?: GptQuota | null }>('/api/usage'),
  users: () => call<{ users: UserInfo[] }>('/api/users').then(r => r.users),
  createUser: (name: string) => call<UserInfo>('/api/users', json('POST', { name })),
  me: () => call<UserInfo>('/api/me'),
  updateMe: (patch: { name?: string; avatar?: string }) => call<UserInfo>('/api/me', json('PUT', patch)),
  boards: () => call<{ boards: BoardMeta[] }>('/api/boards').then(r => r.boards),
  createBoard: (name: string, conflictCopy = false) =>
    call<BoardMeta>('/api/boards', json('POST', { name, ...(conflictCopy ? { conflict_copy: true } : {}) })),
  getBoard: (id: string) => call<{ id: string; name: string; data: any; rev?: number }>(`/api/boards/${id}`),
  saveBoard: (id: string, data: unknown, baseRev?: number, keepalive = false, conflictCopy = false) => {
    const body = JSON.stringify({
      data, base_rev: baseRev, client_id: getTabClientId(),
      ...(conflictCopy ? { conflict_copy: true } : {}),
    })
    return call<{ ok: boolean; rev?: number; merged?: boolean }>(`/api/boards/${id}`, {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body,
      keepalive: keepalive && body.length < 60000,
    })
  },
  userLock: (action: 'acquire' | 'heartbeat' | 'takeover' | 'release', boardId?: string, keepalive = false) =>
    call<UserLockState>('/api/user/lock', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ client_id: getTabClientId(), action, ...(boardId ? { board_id: boardId } : {}) }),
      keepalive,
    }),
  renameBoard: (id: string, name: string) => call<{ ok: boolean }>(`/api/boards/${id}`, json('PUT', { name })),
  /** Download every image of a board as a zip (fetched with the user header, then saved through a temporary link). */
  downloadBoardZip: async (id: string, name: string) => {
    const res = await fetch(`/api/boards/${id}/zip`, { headers: { 'X-User': encodeURIComponent(getUser()) } })
    if (!res.ok) {
      let msg = `HTTP ${res.status}`
      try { msg = (await res.json()).error || msg } catch { /* ignore */ }
      throw new Error(String(msg))
    }
    const url = URL.createObjectURL(await res.blob())
    const a = document.createElement('a')
    a.href = url; a.download = `${name || 'board'}.zip`
    document.body.appendChild(a); a.click(); a.remove()
    setTimeout(() => URL.revokeObjectURL(url), 10000)
  },
  importBoardZip: (file: File) => call<BoardMeta & { images: number }>(
    `/api/boards/import?name=${encodeURIComponent(file.name.replace(/\.zip$/i, ''))}`,
    { method: 'POST', headers: { 'Content-Type': 'application/zip' }, body: file }),
  deleteBoard: (id: string) => call<{ ok: boolean }>(`/api/boards/${id}`, { method: 'DELETE' }),
  uploadAsset: (file: Blob) => call<AssetInfo>('/api/assets', { method: 'POST', body: file }),
  createJobs: (req: {
    board: string; node: string | null; model: string; ratio: string; size: string
    prompt: string; refs: string[]; count: number; quality?: string
  }) => call<{ jobs: string[] }>('/api/jobs', json('POST', req)).then(r => r.jobs),
  videoModels: () => call<{ enabled: boolean; models: VideoModel[]; errors: Record<string, string>; locked?: boolean }>('/api/video/models'),
  videoModelInfo: (model: string) => call<VideoModelInfo>(`/api/video/model_info?model=${encodeURIComponent(model)}`),
  videoQuote: (q: { model: string; resolution: string; duration: number; sound: boolean; ratio: string; refer_image: boolean; kind?: 'image' | 'video'; quality?: string }) =>
    call<VideoQuote>(`/api/video/quote?${new URLSearchParams({ model: q.model, resolution: q.resolution, duration: String(q.duration),
      sound: String(q.sound), ratio: q.ratio, refer_image: String(q.refer_image), kind: q.kind ?? 'video', quality: q.quality ?? '' })}`),
  videoBalances: () => call<{ enabled: boolean; items: CloudBalance[]; extension?: boolean }>('/api/video/balances'),
  createVideoJobs: (req: VideoJobRequest) => call<{ jobs: string[] }>('/api/video/jobs', json('POST', req)).then(r => r.jobs),
  audioModels: () => call<{ enabled: boolean; models: AudioModelInfo[]; ffmpeg?: AudioFfmpegInfo | null }>('/api/audio/models'),
  createAudioJobs: (req: AudioJobRequest) => call<{ jobs: string[] }>('/api/audio/jobs', json('POST', req)).then(r => r.jobs),
  uploadAudio: (file: Blob, fileName: string) => call<AssetInfo & { file_name: string; duration: number; sample_rate: number; channels: number }>(
    '/api/audio/upload',
    { method: 'POST', headers: { 'X-File-Name': encodeURIComponent(fileName) }, body: file },
  ),
  audioEditOpen: (assetId: string, fileName?: string) =>
    call<AudioEditSession>('/api/audio/edit/open', json('POST', { asset_id: assetId, file_name: fileName })),
  audioEditRender: (payload: Record<string, unknown>, signal?: AbortSignal) =>
    call<AudioEditRenderResult>('/api/audio/edit/render', { ...json('POST', payload), signal }),
  audioEditCommit: (payload: Record<string, unknown>) =>
    call<AudioEditCommitResult>('/api/audio/edit/commit', json('POST', payload)),
  upscale: (asset: string, board: string, size: string) => call<{ jobs: string[]; label: string }>('/api/upscale', json('POST', { asset, board, size })),
  jobs: (ids: string[]) => call<{ jobs: JobInfo[] }>(`/api/jobs?ids=${ids.join(',')}`).then(r => r.jobs),
  cancelJob: (id: string) => call<{ cancelled: boolean }>(`/api/jobs/${id}/cancel`, { method: 'POST' }),
}

export const assetUrl = (id: string, w?: number) => `/api/assets/${id}${w ? `?w=${w}` : ''}`
export const downloadUrl = (id: string, name?: string) => {
  const q = name?.trim()
  return q ? `/api/assets/${id}?download=1&name=${encodeURIComponent(q.slice(0, 80))}` : `/api/assets/${id}?download=1`
}
