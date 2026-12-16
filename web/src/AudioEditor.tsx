import { useEffect, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import { api, type AudioFfmpegInfo } from './api'
import type { AudioClip, AudioEditData, AudioKeyframe, AudioTrackCurve } from './types'

export interface AudioEditorSaveResult {
  id: string
  duration: number
  sampleRate: number
  channels: number
}

interface AudioEditorProps {
  assetId: string
  fileName: string
  initialEdit?: AudioEditData
  inPlace: boolean
  onClose: () => void
  onSave: (result: AudioEditorSaveResult, edit: AudioEditData, saveAsNew: boolean) => void
}

type TrackKind = 'speed' | 'pitch'
type ToolMode = 'select' | 'razor'
type AutoGainMode = 'gentle' | 'standard' | 'strong'
type Selection =
  | { type: 'segment' | 'kf'; track: TrackKind; index: number }
  | { type: 'clip'; index: number }
  | null

type HitTarget =
  | { type: 'ruler' }
  | { type: 'trimLeft' | 'trimRight'; clipIndex: number }
  | { type: 'kfLeft' | 'kfRight' | 'kfCenter'; index: number }
  | { type: 'laneEmpty'; clipIndex: number }
  | { type: 'clipHeader'; clipIndex: number }
  | { type: 'segment'; index: number }
  | { type: 'bodyEmpty'; clipIndex: number; tSrc: number; tOut: number }
  | null

type DragState =
  | { type: 'pan'; startX: number; initScrollRatio: number; trackW: number; changed?: boolean }
  | { type: 'scrub'; changed?: boolean }
  | { type: 'trimLeft'; clipIndex: number; startX: number; initStart: number; initEnd: number; changed: boolean }
  | { type: 'trimRight'; clipIndex: number; startX: number; initStart: number; initEnd: number; changed: boolean }
  | { type: 'segment'; trackType: TrackKind; index: number; changed: boolean }
  | { type: 'kfLeft' | 'kfRight' | 'kfCenter'; trackType: TrackKind; index: number; startX: number; initT: number; initRL: number; initRR: number; changed: boolean }
  | null

interface ClipMap {
  clipIndex: number
  srcStart: number
  srcEnd: number
  outStart: number
  outEnd: number
  M: number
  tOut: Float64Array
}

interface EditorSnapshot {
  clips: AudioClip[]
  speedTrack: AudioTrackCurve
  pitchTrack: AudioTrackCurve
  autoGain: boolean
  autoGainMode: AutoGainMode
  toneDetail: number
}

const SPEED_LOG_SPAN = Math.log2(2.5)
const MIN_CLIP_DUR = 0.06
const L = { rulerH: 28, padLeft: 56, padRight: 24, clipHeaderH: 24, kfLaneH: 24 }

function cloneTrack(t: AudioTrackCurve): AudioTrackCurve {
  return {
    segments: [...t.segments],
    keyframes: t.keyframes.map(k => ({ ...k })),
  }
}

function cloneClips(cs: AudioClip[]): AudioClip[] {
  return cs.map(c => ({ ...c }))
}

function evalEasing(u: number, ease?: string) {
  if (u <= 0) return 0
  if (u >= 1) return 1
  if (ease === 'linear') return u
  return u * u * (3 - 2 * u)
}

function evalTrack(track: AudioTrackCurve, tSrc: number): number {
  const segs = track.segments
  const kfs = track.keyframes
  if (kfs.length === 0) return segs[0] ?? 0
  for (let i = 0; i < kfs.length; i++) {
    const kf = kfs[i]
    const rStart = kf.t - kf.rampLeft
    const rEnd = kf.t + kf.rampRight
    if (tSrc < rStart) return segs[i]
    if (tSrc <= rEnd) {
      const span = rEnd - rStart
      if (span <= 1e-6) return segs[i + 1]
      const u = evalEasing((tSrc - rStart) / span, kf.ease || 'smooth')
      return segs[i] + (segs[i + 1] - segs[i]) * u
    }
  }
  return segs[segs.length - 1]
}

function computePeaks(audioBuffer: AudioBuffer, bins = 2400): Float32Array {
  const ch0 = audioBuffer.getChannelData(0)
  const ch1 = audioBuffer.numberOfChannels > 1 ? audioBuffer.getChannelData(1) : null
  const len = ch0.length
  const peaks = new Float32Array(bins)
  const step = len / bins
  for (let i = 0; i < bins; i++) {
    const s0 = Math.floor(i * step)
    const s1 = Math.min(len, Math.ceil((i + 1) * step))
    let mx = 0
    const stride = Math.max(1, Math.floor((s1 - s0) / 16))
    for (let j = s0; j < s1; j += stride) {
      let v = Math.abs(ch0[j])
      if (ch1) v = Math.max(v, Math.abs(ch1[j]))
      if (v > mx) mx = v
    }
    peaks[i] = mx
  }
  return peaks
}

function formatTimecode(sec: number) {
  const s = Math.max(0, sec)
  const mins = Math.floor(s / 60)
  const rem = s - mins * 60
  const whole = Math.floor(rem)
  const ms = Math.floor((rem - whole) * 1000)
  return `${String(mins).padStart(2, '0')}:${String(whole).padStart(2, '0')}.${String(ms).padStart(3, '0')}`
}

function formatShortTime(sec: number) {
  if (sec < 60) return `${sec.toFixed(sec < 10 ? 2 : 1)}s`
  const m = Math.floor(sec / 60)
  return `${m}:${(sec - m * 60).toFixed(1).padStart(4, '0')}`
}

export default function AudioEditor({ assetId, fileName, initialEdit, inPlace, onClose, onSave }: AudioEditorProps) {
  const baseAssetId = initialEdit?.baseAssetId ?? assetId

  const [statusMode, setStatusMode] = useState<'ok' | 'busy' | 'err'>('busy')
  const [statusText, setStatusText] = useState('正在初始化语音工作台…')
  const [toolMode, setToolMode] = useState<ToolMode>('select')
  const [activeTrack, setActiveTrack] = useState<TrackKind>('speed')
  const [isPlaying, setIsPlaying] = useState(false)
  const [loop, setLoop] = useState(false)
  const [bypass, setBypass] = useState(false)
  const [autoGain, setAutoGain] = useState(initialEdit?.autoGain ?? false)
  const [autoGainMode, setAutoGainMode] = useState<AutoGainMode>(initialEdit?.autoGainMode ?? 'standard')
  const [toneDetail, setToneDetail] = useState(initialEdit?.toneDetail ?? 0)
  const [zoom, setZoom] = useState(1.0)
  const [scrollRatio, setScrollRatio] = useState(0)
  const [exportFormat, setExportFormat] = useState<'wav24' | 'wav32' | 'wav16' | 'flac'>('wav24')
  const [hasAudio, setHasAudio] = useState(false)
  const [saving, setSaving] = useState(false)
  const [hasKfSel, setHasKfSel] = useState(false)
  const [canDelClip, setCanDelClip] = useState(false)
  const [isTrimmed, setIsTrimmed] = useState(false)
  const [canUndo, setCanUndo] = useState(false)
  const [canRedo, setCanRedo] = useState(false)
  const [timecode, setTimecode] = useState({ cur: '00:00.000', tot: '00:00.000', orig: '原 0.00s' })
  const [tooltip, setTooltip] = useState<{ x: number; y: number; text: string } | null>(null)
  const [cursorStyle, setCursorStyle] = useState('default')
  const [ffmpegInfo, setFfmpegInfo] = useState<AudioFfmpegInfo | null>(null)

  const canvasRef = useRef<HTMLCanvasElement>(null)
  const meterFillRef = useRef<HTMLDivElement>(null)
  const scrollTrackRef = useRef<HTMLDivElement>(null)
  const scrollDragRef = useRef<{ startX: number; startRatio: number } | null>(null)

  const stRef = useRef({
    audioCtx: null as AudioContext | null,
    analyserNode: null as AnalyserNode | null,
    activeSourceNode: null as AudioBufferSourceNode | null,
    fileId: '' as string,
    fileName: fileName || 'voiceover.wav',
    srcBuffer: null as AudioBuffer | null,
    procBuffer: null as AudioBuffer | null,
    srcPeaks: null as Float32Array | null,
    procPeaks: null as Float32Array | null,
    peaksDirty: false,
    srcDuration: 0,
    outDuration: 0,
    sampleRate: 24000,
    channels: 1,
    toolMode: 'select' as ToolMode,
    activeTrack: 'speed' as TrackKind,
    clips: (initialEdit?.clips ? cloneClips(initialEdit.clips) : []) as AudioClip[],
    clipMaps: [] as ClipMap[],
    speedTrack: initialEdit?.speedTrack ? cloneTrack(initialEdit.speedTrack) : { segments: [100], keyframes: [] as AudioKeyframe[] },
    pitchTrack: initialEdit?.pitchTrack ? cloneTrack(initialEdit.pitchTrack) : { segments: [0], keyframes: [] as AudioKeyframe[] },
    autoGain: initialEdit?.autoGain ?? false,
    autoGainMode: (initialEdit?.autoGainMode ?? 'standard') as AutoGainMode,
    toneDetail: initialEdit?.toneDetail ?? 0,
    selection: null as Selection,
    hoverTarget: null as HitTarget,
    hoverRazorX: null as number | null,
    dragState: null as DragState,
    isPlaying: false,
    loop: false,
    bypass: false,
    playheadOut: 0,
    playStartCtxTime: 0,
    playStartOffset: 0,
    zoom: 1.0,
    scrollRatio: 0,
    renderSeq: 0,
    renderTimer: null as number | null,
    renderAbort: null as AbortController | null,
    history: [] as string[],
    historyIdx: -1,
    nextKfId: 100,
    nextClipId: 20,
  })

  function ensureAudioCtx() {
    const st = stRef.current
    if (!st.audioCtx) {
      const AC = window.AudioContext || (window as unknown as { webkitAudioContext: typeof AudioContext }).webkitAudioContext
      st.audioCtx = new AC()
      st.analyserNode = st.audioCtx.createAnalyser()
      st.analyserNode.fftSize = 1024
      st.analyserNode.connect(st.audioCtx.destination)
    }
    if (st.audioCtx.state === 'suspended') void st.audioCtx.resume()
    return st.audioCtx
  }

  function syncSelectionUI() {
    const st = stRef.current
    setHasKfSel(Boolean(st.selection && st.selection.type === 'kf'))
    setCanDelClip(Boolean(st.selection && st.selection.type === 'clip' && st.clips.length > 1))
    const trimmed = st.clips.length > 1 || (st.clips.length === 1 && (st.clips[0].start > 0.005 || st.clips[0].end < st.srcDuration - 0.005))
    setIsTrimmed(trimmed)
  }

  function updateTimecodeUI() {
    const st = stRef.current
    setTimecode({
      cur: formatTimecode(st.playheadOut),
      tot: formatTimecode(st.outDuration),
      orig: `原 ${st.srcDuration.toFixed(2)}s`,
    })
  }

  function getEffSpeed(tSrc: number) {
    return Math.max(0.25, Math.min(4.0, evalTrack(stRef.current.speedTrack, tSrc) / 100))
  }

  function rebuildTimeMap() {
    const st = stRef.current
    if (!st.srcDuration || st.clips.length === 0) {
      st.outDuration = 0
      st.clipMaps = []
      updateTimecodeUI()
      syncSelectionUI()
      return
    }
    const maps: ClipMap[] = []
    let outCursor = 0
    for (let ci = 0; ci < st.clips.length; ci++) {
      const c = st.clips[ci]
      const dur = Math.max(0.001, c.end - c.start)
      const M = Math.max(40, Math.min(800, Math.ceil(dur * 200)))
      const dt = dur / M
      const tOut = new Float64Array(M + 1)
      tOut[0] = outCursor
      let prevInv = 1 / getEffSpeed(c.start)
      for (let i = 1; i <= M; i++) {
        const curInv = 1 / getEffSpeed(c.start + i * dt)
        tOut[i] = tOut[i - 1] + 0.5 * dt * (prevInv + curInv)
        prevInv = curInv
      }
      const outEnd = tOut[M]
      maps.push({ clipIndex: ci, srcStart: c.start, srcEnd: c.end, outStart: outCursor, outEnd, M, tOut })
      outCursor = outEnd
    }
    st.clipMaps = maps
    st.outDuration = outCursor
    if (st.playheadOut > st.outDuration) st.playheadOut = st.outDuration
    updateTimecodeUI()
    syncSelectionUI()
  }

  function findClipMapAtOut(tOut: number): ClipMap | null {
    const maps = stRef.current.clipMaps
    if (!maps.length) return null
    if (tOut <= 0) return maps[0]
    for (let i = 0; i < maps.length; i++) {
      if (tOut <= maps[i].outEnd + 1e-9) return maps[i]
    }
    return maps[maps.length - 1]
  }

  function outToSrc(tOut: number): number {
    const m = findClipMapAtOut(tOut)
    if (!m) return 0
    if (tOut <= m.outStart) return m.srcStart
    if (tOut >= m.outEnd) return m.srcEnd
    const tbl = m.tOut
    let lo = 0, hi = m.M
    while (lo + 1 < hi) {
      const mid = (lo + hi) >> 1
      if (tbl[mid] <= tOut) lo = mid
      else hi = mid
    }
    const span = tbl[hi] - tbl[lo]
    const frac = span > 1e-12 ? (tOut - tbl[lo]) / span : 0
    return m.srcStart + ((lo + frac) / m.M) * (m.srcEnd - m.srcStart)
  }

  function srcToOutInClip(tSrc: number, m: ClipMap): number {
    const clamped = Math.max(m.srcStart, Math.min(m.srcEnd, tSrc))
    const f = ((clamped - m.srcStart) / Math.max(1e-9, m.srcEnd - m.srcStart)) * m.M
    const i = Math.min(m.M - 1, Math.floor(f))
    return m.tOut[i] * (1 - (f - i)) + m.tOut[i + 1] * (f - i)
  }

  function srcToOut(tSrc: number): number {
    const maps = stRef.current.clipMaps
    if (!maps.length) return 0
    for (let i = 0; i < maps.length; i++) {
      const m = maps[i]
      if (tSrc <= m.srcEnd) {
        if (tSrc < m.srcStart) return m.outStart
        return srcToOutInClip(tSrc, m)
      }
    }
    return stRef.current.outDuration
  }

  function clampKeyframes(track: AudioTrackCurve) {
    const kfs = track.keyframes
    const dur = stRef.current.srcDuration
    const minGap = Math.min(0.03, dur * 0.01)
    for (let i = 0; i < kfs.length; i++) {
      const kf = kfs[i]
      const leftLimit = i === 0 ? minGap : kfs[i - 1].t + kfs[i - 1].rampRight + minGap
      const rightLimit = i === kfs.length - 1 ? dur - minGap : kfs[i + 1].t - kfs[i + 1].rampLeft - minGap
      kf.t = Math.max(leftLimit, Math.min(rightLimit, kf.t))
      const maxRL = i === 0 ? kf.t : Math.max(0, kf.t - (kfs[i - 1].t + kfs[i - 1].rampRight))
      const maxRR = i === kfs.length - 1 ? dur - kf.t : Math.max(0, (kfs[i + 1].t - kfs[i + 1].rampLeft) - kf.t)
      kf.rampLeft = Math.max(0, Math.min(maxRL, kf.rampLeft))
      kf.rampRight = Math.max(0, Math.min(maxRR, kf.rampRight))
    }
  }

  function syncUndoBtns() {
    const st = stRef.current
    setCanUndo(st.historyIdx > 0)
    setCanRedo(st.historyIdx < st.history.length - 1)
  }

  function pushHistory() {
    const st = stRef.current
    const snap = JSON.stringify({
      clips: st.clips,
      speedTrack: st.speedTrack,
      pitchTrack: st.pitchTrack,
      autoGain: st.autoGain,
      autoGainMode: st.autoGainMode,
      toneDetail: st.toneDetail,
    } satisfies EditorSnapshot)
    if (st.historyIdx >= 0 && st.history[st.historyIdx] === snap) return
    st.history = st.history.slice(0, st.historyIdx + 1)
    st.history.push(snap)
    if (st.history.length > 80) st.history.shift()
    st.historyIdx = st.history.length - 1
    syncUndoBtns()
  }

  function applySnapshot(snapStr: string) {
    const st = stRef.current
    const data = JSON.parse(snapStr) as EditorSnapshot
    st.clips = data.clips?.length ? cloneClips(data.clips) : [{ id: 1, start: 0, end: st.srcDuration }]
    st.speedTrack = data.speedTrack
    st.pitchTrack = data.pitchTrack
    st.autoGain = Boolean(data.autoGain)
    st.autoGainMode = data.autoGainMode || 'standard'
    st.toneDetail = typeof data.toneDetail === 'number' ? data.toneDetail : 0
    st.selection = null
    st.peaksDirty = true
    setAutoGain(st.autoGain)
    setAutoGainMode(st.autoGainMode)
    setToneDetail(st.toneDetail)
    rebuildTimeMap()
    scheduleRender(60)
    drawTimeline()
  }

  function undo() {
    const st = stRef.current
    if (st.historyIdx > 0) {
      st.historyIdx--
      applySnapshot(st.history[st.historyIdx])
      syncUndoBtns()
    }
  }

  function redo() {
    const st = stRef.current
    if (st.historyIdx < st.history.length - 1) {
      st.historyIdx++
      applySnapshot(st.history[st.historyIdx])
      syncUndoBtns()
    }
  }

  function getCurrentPlayhead(): number {
    const st = stRef.current
    if (!st.isPlaying || !st.audioCtx) return st.playheadOut
    const elapsed = st.audioCtx.currentTime - st.playStartCtxTime
    const activeDur = st.bypass ? st.srcDuration : (st.procBuffer ? st.procBuffer.duration : st.outDuration)
    if (activeDur <= 0) return 0
    let pos = st.playStartOffset + elapsed
    if (st.loop) pos = pos % activeDur
    else if (pos >= activeDur) pos = activeDur
    return st.bypass ? srcToOut(pos) : pos
  }

  function startPlaybackAt(outSec: number) {
    const st = stRef.current
    const buf = st.bypass ? st.srcBuffer : st.procBuffer
    if (!buf) return
    const ctx = ensureAudioCtx()
    if (st.activeSourceNode) {
      try { st.activeSourceNode.onended = null; st.activeSourceNode.stop() } catch { /* ignore */ }
      st.activeSourceNode = null
    }
    const offset = st.bypass ? outToSrc(outSec) : outSec
    const safeOffset = offset >= buf.duration - 0.01 ? 0 : Math.max(0, offset)
    const src = ctx.createBufferSource()
    src.buffer = buf
    src.loop = st.loop
    if (st.analyserNode) src.connect(st.analyserNode)
    else src.connect(ctx.destination)
    src.onended = () => {
      if (st.activeSourceNode === src && !st.loop) {
        st.isPlaying = false
        st.activeSourceNode = null
        st.playheadOut = st.outDuration
        setIsPlaying(false)
        updateTimecodeUI()
        drawTimeline()
      }
    }
    src.start(0, safeOffset)
    st.activeSourceNode = src
    st.isPlaying = true
    st.playStartCtxTime = ctx.currentTime
    st.playStartOffset = safeOffset
    setIsPlaying(true)
  }

  function stopPlayback() {
    const st = stRef.current
    if (st.isPlaying) st.playheadOut = getCurrentPlayhead()
    if (st.activeSourceNode) {
      try { st.activeSourceNode.onended = null; st.activeSourceNode.stop() } catch { /* ignore */ }
      st.activeSourceNode = null
    }
    st.isPlaying = false
    setIsPlaying(false)
    if (meterFillRef.current) meterFillRef.current.style.width = '0%'
  }

  function togglePlayback() {
    const st = stRef.current
    if (!st.srcBuffer) return
    if (st.isPlaying) stopPlayback()
    else startPlaybackAt(st.playheadOut >= st.outDuration - 0.02 ? 0 : st.playheadOut)
  }

  function buildRenderPayload(bitDepth = 24, format = 'wav', isExport = false) {
    const st = stRef.current
    return {
      fileId: st.fileId,
      clips: st.clips,
      speedTrack: st.speedTrack,
      pitchTrack: st.pitchTrack,
      globalSpeed: 100,
      globalPitch: 0,
      preservePitch: true,
      engine: 'wsola_soxr',
      formantPreserve: true,
      transients: 'crisp',
      pitchq: 'consistency',
      useLimiter: false,
      useLoudnorm: false,
      autoGain: st.autoGain,
      autoGainMode: st.autoGainMode,
      toneDetail: st.toneDetail,
      bitDepth,
      format,
      isExport,
    }
  }

  async function fetchDecodedAudio(url: string) {
    const ctx = ensureAudioCtx()
    const res = await fetch(url)
    if (!res.ok) throw new Error('拉取音频流失败')
    return ctx.decodeAudioData(await res.arrayBuffer())
  }

  async function runRender() {
    const st = stRef.current
    if (!st.fileId) return
    const seq = ++st.renderSeq
    if (st.renderAbort) st.renderAbort.abort()
    const ac = new AbortController()
    st.renderAbort = ac
    setStatusMode('busy')
    setStatusText('FFmpeg 渲染中…')
    try {
      const data = await api.audioEditRender(buildRenderPayload(24, 'wav', false), ac.signal)
      if (seq !== st.renderSeq) return
      if (data.audioUrl && data.audioUrl.endsWith('/source.wav') && st.srcBuffer) {
        st.procBuffer = st.srcBuffer
        st.procPeaks = st.srcPeaks
      } else {
        const decoded = await fetchDecodedAudio(data.audioUrl)
        if (seq !== st.renderSeq) return
        st.procBuffer = decoded
        st.procPeaks = computePeaks(decoded, 2400)
      }
      st.peaksDirty = false
      setStatusMode('ok')
      setStatusText(`${data.engineLabel || 'FFmpeg'} (${data.elapsedMs}ms)`)
      if (st.isPlaying && !st.bypass) {
        startPlaybackAt(Math.min(getCurrentPlayhead(), st.outDuration))
      }
      drawTimeline()
    } catch (err) {
      if ((err as Error).name === 'AbortError') return
      setStatusMode('err')
      setStatusText(`渲染失败：${(err as Error).message}`)
    }
  }

  function scheduleRender(delayMs = 80) {
    const st = stRef.current
    if (!st.fileId) return
    if (st.renderTimer) window.clearTimeout(st.renderTimer)
    st.renderTimer = window.setTimeout(() => { void runRender() }, delayMs)
  }

  // ---- Clip Operations ----
  function switchToolMode(mode: ToolMode) {
    stRef.current.toolMode = mode
    stRef.current.hoverRazorX = null
    setToolMode(mode)
    setTooltip(null)
    setCursorStyle(mode === 'razor' ? 'crosshair' : 'default')
    drawTimeline()
  }

  function splitClipAtOutTime(tOut: number) {
    const st = stRef.current
    if (!st.srcBuffer || !st.clipMaps.length) return
    const m = findClipMapAtOut(tOut)
    if (!m) return
    const tSrc = outToSrc(tOut)
    const c = st.clips[m.clipIndex]
    if (!c) return
    if (tSrc - c.start < MIN_CLIP_DUR || c.end - tSrc < MIN_CLIP_DUR) {
      setStatusMode('ok')
      setStatusText('片段过短，无法在此处分割')
      return
    }
    const left: AudioClip = { id: c.id, start: c.start, end: tSrc }
    const right: AudioClip = { id: st.nextClipId++, start: tSrc, end: c.end }
    st.clips.splice(m.clipIndex, 1, left, right)
    st.selection = { type: 'clip', index: m.clipIndex + 1 }
    st.peaksDirty = true
    rebuildTimeMap()
    pushHistory()
    scheduleRender(40)
    drawTimeline()
  }

  function deleteSelectedClip() {
    const st = stRef.current
    if (!st.selection || st.selection.type !== 'clip') return
    if (st.clips.length <= 1) return
    const idx = st.selection.index
    if (idx < 0 || idx >= st.clips.length) return
    st.clips.splice(idx, 1)
    st.selection = null
    st.peaksDirty = true
    rebuildTimeMap()
    pushHistory()
    scheduleRender(40)
    drawTimeline()
  }

  function resetClips() {
    const st = stRef.current
    if (!st.srcBuffer) return
    st.clips = [{ id: st.nextClipId++, start: 0, end: st.srcDuration }]
    st.selection = null
    st.peaksDirty = true
    rebuildTimeMap()
    pushHistory()
    scheduleRender(40)
    drawTimeline()
  }

  // ---- Canvas Geometry & Rendering ----
  function getLayout() {
    const c = canvasRef.current
    if (!c) return { w: 800, h: 400, trackW: 720, clipTop: 60, laneTop: 84, bodyTop: 108, bodyH: 200 }
    const rect = c.getBoundingClientRect()
    const w = rect.width
    const h = rect.height
    const trackW = Math.max(100, w - L.padLeft - L.padRight)
    const bodyH = Math.max(160, Math.min(260, Math.round((h - L.rulerH) * 0.50)))
    const totalClipH = L.clipHeaderH + L.kfLaneH + bodyH
    const clipTop = L.rulerH + Math.max(20, Math.round((h - L.rulerH - totalClipH) * 0.36))
    const laneTop = clipTop + L.clipHeaderH
    const bodyTop = laneTop + L.kfLaneH
    return { w, h, trackW, clipTop, laneTop, bodyTop, bodyH }
  }

  function getVisibleTimeRange() {
    const st = stRef.current
    const total = Math.max(st.outDuration, 0.5)
    const visDur = total / st.zoom
    const maxStart = Math.max(0, total - visDur)
    const start = Math.min(maxStart, Math.max(0, st.scrollRatio * total))
    return { start, end: start + visDur, visDur, total }
  }

  function outTimeToX(tOut: number, lay: ReturnType<typeof getLayout>) {
    const vr = getVisibleTimeRange()
    return L.padLeft + ((tOut - vr.start) / vr.visDur) * lay.trackW
  }

  function xToOutTime(x: number, lay: ReturnType<typeof getLayout>) {
    const vr = getVisibleTimeRange()
    return vr.start + ((x - L.padLeft) / lay.trackW) * vr.visDur
  }

  function valueToY(val: number, trackType: TrackKind, lay: ReturnType<typeof getLayout>) {
    const pad = 14
    const usableH = lay.bodyH - pad * 2
    const midY = lay.bodyTop + lay.bodyH * 0.5
    if (trackType === 'speed') {
      const clamped = Math.max(40, Math.min(250, val))
      const norm = Math.log2(clamped / 100) / SPEED_LOG_SPAN
      return midY - norm * (usableH * 0.5)
    }
    const clamped = Math.max(-12, Math.min(12, val))
    return midY - (clamped / 12) * (usableH * 0.5)
  }

  function yToValue(y: number, trackType: TrackKind, lay: ReturnType<typeof getLayout>) {
    const pad = 14
    const usableH = lay.bodyH - pad * 2
    const midY = lay.bodyTop + lay.bodyH * 0.5
    const norm = Math.max(-1, Math.min(1, (midY - y) / (usableH * 0.5)))
    if (trackType === 'speed') {
      const raw = 100 * Math.pow(2, norm * SPEED_LOG_SPAN)
      return Math.round(Math.max(40, Math.min(250, raw)))
    }
    return Math.round(Math.max(-12, Math.min(12, norm * 12)) * 10) / 10
  }

  function drawTimeline() {
    const canvas = canvasRef.current
    if (!canvas) return
    const ctx2d = canvas.getContext('2d')
    if (!ctx2d) return
    const st = stRef.current
    const dpr = window.devicePixelRatio || 1
    const lay = getLayout()
    if (lay.w <= 0 || lay.h <= 0) return
    if (canvas.width !== Math.round(lay.w * dpr) || canvas.height !== Math.round(lay.h * dpr)) {
      canvas.width = Math.round(lay.w * dpr)
      canvas.height = Math.round(lay.h * dpr)
    }

    ctx2d.save()
    ctx2d.scale(dpr, dpr)

    ctx2d.fillStyle = '#141414'
    ctx2d.fillRect(0, 0, lay.w, lay.h)

    // Ruler
    ctx2d.fillStyle = '#1d1d1d'
    ctx2d.fillRect(0, 0, lay.w, L.rulerH)
    ctx2d.strokeStyle = '#111111'
    ctx2d.beginPath(); ctx2d.moveTo(0, L.rulerH + 0.5); ctx2d.lineTo(lay.w, L.rulerH + 0.5); ctx2d.stroke()

    const vr = getVisibleTimeRange()
    const rawStep = vr.visDur / Math.max(4, Math.floor(lay.trackW / 95))
    const step = [0.05, 0.1, 0.2, 0.5, 1, 2, 5, 10, 15, 30, 60].find(s => s >= rawStep) || 60
    const firstTick = Math.ceil(vr.start / step) * step

    ctx2d.font = '10.5px Consolas, monospace'
    ctx2d.textAlign = 'left'
    for (let t = firstTick; t <= vr.end + 1e-6; t += step) {
      const x = outTimeToX(t, lay)
      if (x < L.padLeft - 2 || x > lay.w - L.padRight + 2) continue
      ctx2d.strokeStyle = '#484848'
      ctx2d.beginPath(); ctx2d.moveTo(x + 0.5, L.rulerH - 9); ctx2d.lineTo(x + 0.5, L.rulerH); ctx2d.stroke()
      for (let sub = 1; sub < 5; sub++) {
        const sx = outTimeToX(t + (step * sub) / 5, lay)
        if (sx >= L.padLeft && sx <= lay.w - L.padRight) {
          ctx2d.strokeStyle = '#2e2e2e'
          ctx2d.beginPath(); ctx2d.moveTo(sx + 0.5, L.rulerH - 4); ctx2d.lineTo(sx + 0.5, L.rulerH); ctx2d.stroke()
        }
      }
      ctx2d.strokeStyle = 'rgba(255,255,255,0.025)'
      ctx2d.beginPath(); ctx2d.moveTo(x + 0.5, L.rulerH); ctx2d.lineTo(x + 0.5, lay.h); ctx2d.stroke()
      ctx2d.fillStyle = '#8a8a8a'
      ctx2d.fillText(formatShortTime(t), x + 4, L.rulerH - 11)
    }

    const activeType = st.activeTrack
    const yTicks = activeType === 'speed' ? [200, 150, 100, 70, 50] : [12, 6, 0, -6, -12]
    ctx2d.textAlign = 'right'
    ctx2d.font = '10.5px Consolas, monospace'
    for (const v of yTicks) {
      const y = valueToY(v, activeType, lay)
      const isCenter = (activeType === 'speed' && v === 100) || (activeType === 'pitch' && v === 0)
      ctx2d.fillStyle = isCenter ? '#cccccc' : '#636363'
      ctx2d.fillText(activeType === 'speed' ? `${v}%` : `${v > 0 ? '+' : ''}${v}st`, L.padLeft - 8, y + 3.5)
    }

    if (!st.srcBuffer || !st.clipMaps.length) { ctx2d.restore(); return }

    ctx2d.save()
    ctx2d.beginPath()
    ctx2d.rect(L.padLeft, lay.clipTop - 2, lay.trackW, L.clipHeaderH + L.kfLaneH + lay.bodyH + 4)
    ctx2d.clip()

    for (const m of st.clipMaps) {
      const cx0 = outTimeToX(m.outStart, lay)
      const cx1 = outTimeToX(m.outEnd, lay)
      if (cx1 < L.padLeft || cx0 > lay.w - L.padRight) continue
      const clipW = Math.max(1, cx1 - cx0)
      const isClipSel = st.selection?.type === 'clip' && st.selection.index === m.clipIndex

      ctx2d.save()
      ctx2d.beginPath()
      ctx2d.rect(cx0, lay.clipTop, clipW, L.clipHeaderH + L.kfLaneH + lay.bodyH)
      ctx2d.clip()

      // Header
      ctx2d.fillStyle = activeType === 'speed'
        ? (isClipSel ? '#1f6e8f' : '#17546e')
        : (isClipSel ? '#534280' : '#403363')
      ctx2d.fillRect(cx0, lay.clipTop, clipW, L.clipHeaderH)

      const headerTxt = st.clipMaps.length > 1
        ? `#${m.clipIndex + 1} · ${(m.outEnd - m.outStart).toFixed(2)}s`
        : `${st.fileName} (${(m.outEnd - m.outStart).toFixed(2)}s)`
      ctx2d.fillStyle = '#e6f2f7'
      ctx2d.font = '500 11.5px "Segoe UI", sans-serif'
      ctx2d.textAlign = 'left'
      if (clipW > 36) ctx2d.fillText(headerTxt, cx0 + 8, lay.clipTop + 16)

      if (clipW > 95) {
        ctx2d.fillStyle = 'rgba(255,255,255,0.78)'
        ctx2d.font = 'italic 700 12.5px Georgia, serif'
        ctx2d.textAlign = 'right'
        ctx2d.fillText('fx', cx1 - 8, lay.clipTop + 16)
      }

      // PR gray keyframe lane
      ctx2d.fillStyle = '#cfd3d9'
      ctx2d.fillRect(cx0, lay.laneTop, clipW, L.kfLaneH)
      ctx2d.strokeStyle = '#8d939c'
      ctx2d.beginPath()
      ctx2d.moveTo(cx0, lay.laneTop + 0.5); ctx2d.lineTo(cx1, lay.laneTop + 0.5)
      ctx2d.moveTo(cx0, lay.laneTop + L.kfLaneH - 0.5); ctx2d.lineTo(cx1, lay.laneTop + L.kfLaneH - 0.5)
      ctx2d.stroke()

      // Clip body
      ctx2d.fillStyle = activeType === 'speed' ? '#0e3c50' : '#251d38'
      ctx2d.fillRect(cx0, lay.bodyTop, clipW, lay.bodyH)

      for (const v of yTicks) {
        const y = valueToY(v, activeType, lay)
        const isCenter = (activeType === 'speed' && v === 100) || (activeType === 'pitch' && v === 0)
        ctx2d.strokeStyle = isCenter ? 'rgba(255,255,255,0.28)' : 'rgba(255,255,255,0.06)'
        ctx2d.setLineDash(isCenter ? [5, 4] : [])
        ctx2d.beginPath(); ctx2d.moveTo(cx0, y + 0.5); ctx2d.lineTo(cx1, y + 0.5); ctx2d.stroke()
      }
      ctx2d.setLineDash([])

      // Waveform
      const useSrcMap = st.peaksDirty || !st.procPeaks
      const peaks = useSrcMap ? st.srcPeaks : st.procPeaks
      if (peaks && st.outDuration > 0 && st.srcDuration > 0) {
        const midY = lay.bodyTop + lay.bodyH * 0.5
        const maxAmp = lay.bodyH * 0.42
        const bins = peaks.length
        ctx2d.fillStyle = activeType === 'speed' ? 'rgba(94, 212, 255, 0.28)' : 'rgba(192, 132, 252, 0.28)'
        ctx2d.beginPath()
        const stepPx = 1.5
        const drawStart = Math.max(L.padLeft, cx0)
        const drawEnd = Math.min(lay.w - L.padRight, cx1)
        for (let x = drawStart; x <= drawEnd; x += stepPx) {
          const tOut = xToOutTime(x, lay)
          const ratio = useSrcMap ? (outToSrc(tOut) / st.srcDuration) : (tOut / st.outDuration)
          const bi = Math.max(0, Math.min(bins - 1, Math.floor(ratio * bins)))
          const amp = peaks[bi] * maxAmp
          ctx2d.rect(x, midY - amp, stepPx, Math.max(1, amp * 2))
        }
        ctx2d.fill()
      }

      const otherType: TrackKind = activeType === 'speed' ? 'pitch' : 'speed'
      drawCurveInClip(ctx2d, otherType === 'speed' ? st.speedTrack : st.pitchTrack, otherType, lay, m, true)

      const curTrack = activeType === 'speed' ? st.speedTrack : st.pitchTrack
      for (let i = 0; i < curTrack.keyframes.length; i++) {
        const kf = curTrack.keyframes[i]
        if (kf.t + kf.rampRight <= m.srcStart || kf.t - kf.rampLeft >= m.srcEnd) continue
        const xL = outTimeToX(srcToOutInClip(kf.t - kf.rampLeft, m), lay)
        const xR = outTimeToX(srcToOutInClip(kf.t + kf.rampRight, m), lay)
        if (xR - xL > 1) {
          const isSel = st.selection?.type === 'kf' && st.selection.track === activeType && st.selection.index === i
          ctx2d.fillStyle = isSel ? 'rgba(56, 189, 248, 0.25)' : 'rgba(15, 23, 42, 0.12)'
          ctx2d.fillRect(xL, lay.laneTop + 1, xR - xL, L.kfLaneH - 2)
          ctx2d.fillStyle = isSel ? 'rgba(56, 189, 248, 0.12)' : 'rgba(255, 255, 255, 0.04)'
          ctx2d.fillRect(xL, lay.bodyTop, xR - xL, lay.bodyH)
        }
      }
      drawCurveInClip(ctx2d, curTrack, activeType, lay, m, false)
      drawPrKeyframesInClip(ctx2d, curTrack, lay, activeType, m)

      ctx2d.restore()

      ctx2d.strokeStyle = isClipSel ? '#38bdf8' : 'rgba(255,255,255,0.52)'
      ctx2d.lineWidth = isClipSel ? 2 : 1.2
      ctx2d.strokeRect(cx0 + 0.5, lay.clipTop + 0.5, Math.max(1, clipW - 1), L.clipHeaderH + L.kfLaneH + lay.bodyH - 1)
      ctx2d.lineWidth = 1

      const hovTrimL = (st.hoverTarget?.type === 'trimLeft' && st.hoverTarget.clipIndex === m.clipIndex) ||
                       (st.dragState?.type === 'trimLeft' && st.dragState.clipIndex === m.clipIndex)
      const hovTrimR = (st.hoverTarget?.type === 'trimRight' && st.hoverTarget.clipIndex === m.clipIndex) ||
                       (st.dragState?.type === 'trimRight' && st.dragState.clipIndex === m.clipIndex)
      if (hovTrimL) drawTrimBracket(ctx2d, cx0, lay.clipTop, lay.bodyTop + lay.bodyH, true)
      if (hovTrimR) drawTrimBracket(ctx2d, cx1, lay.clipTop, lay.bodyTop + lay.bodyH, false)
    }

    if (st.toolMode === 'razor' && st.hoverRazorX !== null) {
      const rx = st.hoverRazorX
      ctx2d.save()
      ctx2d.strokeStyle = '#ef4444'
      ctx2d.lineWidth = 1.6
      ctx2d.setLineDash([4, 3])
      ctx2d.beginPath()
      ctx2d.moveTo(rx + 0.5, lay.clipTop - 2)
      ctx2d.lineTo(rx + 0.5, lay.bodyTop + lay.bodyH + 2)
      ctx2d.stroke()
      ctx2d.setLineDash([])
      ctx2d.fillStyle = '#ef4444'
      ctx2d.beginPath()
      ctx2d.moveTo(rx - 4, lay.clipTop - 2); ctx2d.lineTo(rx + 5, lay.clipTop - 2); ctx2d.lineTo(rx + 0.5, lay.clipTop + 5)
      ctx2d.closePath(); ctx2d.fill()
      ctx2d.restore()
    }

    ctx2d.restore()

    // Playhead
    const phX = outTimeToX(st.playheadOut, lay)
    if (phX >= L.padLeft - 8 && phX <= lay.w - L.padRight + 8) {
      ctx2d.strokeStyle = '#3b82f6'
      ctx2d.lineWidth = 1.5
      ctx2d.beginPath(); ctx2d.moveTo(phX + 0.5, L.rulerH - 2); ctx2d.lineTo(phX + 0.5, lay.h); ctx2d.stroke()
      ctx2d.lineWidth = 1
      ctx2d.fillStyle = '#3b82f6'
      ctx2d.beginPath()
      ctx2d.moveTo(phX - 6, 4); ctx2d.lineTo(phX + 6, 4); ctx2d.lineTo(phX + 6, 15)
      ctx2d.lineTo(phX, 22); ctx2d.lineTo(phX - 6, 15); ctx2d.closePath(); ctx2d.fill()
    }

    ctx2d.restore()
  }

  function drawTrimBracket(ctx2d: CanvasRenderingContext2D, x: number, y0: number, y1: number, isLeft: boolean) {
    const dir = isLeft ? 1 : -1
    ctx2d.save()
    ctx2d.strokeStyle = '#f59e0b'
    ctx2d.lineWidth = 3
    ctx2d.beginPath()
    ctx2d.moveTo(x + dir * 7, y0 + 2)
    ctx2d.lineTo(x + 0.5, y0 + 2)
    ctx2d.lineTo(x + 0.5, y1 - 2)
    ctx2d.lineTo(x + dir * 7, y1 - 2)
    ctx2d.stroke()
    ctx2d.restore()
  }

  function drawCurveInClip(
    ctx2d: CanvasRenderingContext2D,
    track: AudioTrackCurve,
    trackType: TrackKind,
    lay: ReturnType<typeof getLayout>,
    m: ClipMap,
    isGhost: boolean,
  ) {
    const xStart = Math.max(L.padLeft, outTimeToX(m.outStart, lay))
    const xEnd = Math.min(lay.w - L.padRight, outTimeToX(m.outEnd, lay))
    if (xEnd <= xStart) return

    ctx2d.save()
    ctx2d.beginPath()
    const samples = Math.min(400, Math.max(40, Math.ceil((xEnd - xStart) / 1.5)))
    for (let i = 0; i <= samples; i++) {
      const x = xStart + (i / samples) * (xEnd - xStart)
      const val = evalTrack(track, outToSrc(xToOutTime(x, lay)))
      const y = valueToY(val, trackType, lay)
      if (i === 0) ctx2d.moveTo(x, y)
      else ctx2d.lineTo(x, y)
    }

    if (isGhost) {
      ctx2d.strokeStyle = trackType === 'speed' ? 'rgba(56, 189, 248, 0.26)' : 'rgba(192, 132, 252, 0.26)'
      ctx2d.lineWidth = 1.2
      ctx2d.setLineDash([4, 4])
      ctx2d.stroke()
      ctx2d.restore()
      return
    }

    ctx2d.shadowColor = 'rgba(0, 0, 0, 0.65)'
    ctx2d.shadowBlur = 3
    ctx2d.strokeStyle = '#ffffff'
    ctx2d.lineWidth = 2.4
    ctx2d.stroke()
    ctx2d.shadowBlur = 0

    const st = stRef.current
    const kfs = track.keyframes
    for (let s = 0; s < track.segments.length; s++) {
      const segStart = s === 0 ? 0 : (kfs[s - 1].t + kfs[s - 1].rampRight)
      const segEnd = s === kfs.length ? st.srcDuration : (kfs[s].t - kfs[s].rampLeft)
      const tSrc0 = Math.max(m.srcStart, segStart)
      const tSrc1 = Math.min(m.srcEnd, segEnd)
      if (tSrc1 <= tSrc0) continue

      const sx0 = outTimeToX(srcToOutInClip(tSrc0, m), lay)
      const sx1 = outTimeToX(srcToOutInClip(tSrc1, m), lay)
      const sy = valueToY(track.segments[s], trackType, lay)

      const isSel = st.selection?.type === 'segment' && st.selection.track === trackType && st.selection.index === s
      const isHov = st.hoverTarget?.type === 'segment' && st.hoverTarget.index === s
      if (isSel || isHov) {
        ctx2d.strokeStyle = trackType === 'speed' ? '#38bdf8' : '#c084fc'
        ctx2d.lineWidth = 4
        ctx2d.beginPath(); ctx2d.moveTo(sx0, sy); ctx2d.lineTo(sx1, sy); ctx2d.stroke()
      }

      if (sx1 - sx0 > 46) {
        const midX = (Math.max(xStart, sx0) + Math.min(xEnd, sx1)) * 0.5
        const val = track.segments[s]
        const txt = trackType === 'speed' ? `${Math.round(val)}%` : `${val > 0 ? '+' : ''}${val.toFixed(1)}st`
        ctx2d.font = '600 10.5px Consolas, monospace'
        ctx2d.textAlign = 'center'
        const tw = ctx2d.measureText(txt).width + 10
        const py = sy - 20 < lay.bodyTop + 4 ? sy + 8 : sy - 21
        ctx2d.fillStyle = isSel ? (trackType === 'speed' ? '#0284c7' : '#7e22ce') : 'rgba(10, 14, 22, 0.78)'
        ctx2d.beginPath(); ctx2d.roundRect(midX - tw / 2, py, tw, 16, 3); ctx2d.fill()
        ctx2d.fillStyle = '#f8fafc'
        ctx2d.fillText(txt, midX, py + 11.5)
      }
    }
    ctx2d.restore()
  }

  function drawPrKeyframesInClip(
    ctx2d: CanvasRenderingContext2D,
    track: AudioTrackCurve,
    lay: ReturnType<typeof getLayout>,
    trackType: TrackKind,
    m: ClipMap,
  ) {
    const st = stRef.current
    const kfs = track.keyframes
    const topY = lay.laneTop + 2
    const botY = lay.laneTop + L.kfLaneH - 2
    const midY = (topY + botY) * 0.5
    const hw = 7

    for (let i = 0; i < kfs.length; i++) {
      const kf = kfs[i]
      if (kf.t < m.srcStart - 1e-4 || kf.t > m.srcEnd + 1e-4) continue
      const xL = outTimeToX(srcToOutInClip(kf.t - kf.rampLeft, m), lay)
      const xR = outTimeToX(srcToOutInClip(kf.t + kf.rampRight, m), lay)
      const isSel = st.selection?.type === 'kf' && st.selection.track === trackType && st.selection.index === i

      ctx2d.fillStyle = isSel ? (trackType === 'speed' ? '#0284c7' : '#9333ea') : '#8b94a3'
      ctx2d.strokeStyle = isSel ? '#e0f2fe' : '#525b6b'
      ctx2d.lineWidth = 1

      ctx2d.beginPath()
      ctx2d.moveTo(xL - hw, topY); ctx2d.lineTo(xL, topY); ctx2d.lineTo(xL, botY)
      ctx2d.lineTo(xL - hw + 2, botY); ctx2d.lineTo(xL - hw, botY - 5); ctx2d.closePath()
      ctx2d.fill(); ctx2d.stroke()

      ctx2d.beginPath()
      ctx2d.moveTo(xR, topY); ctx2d.lineTo(xR + hw, topY); ctx2d.lineTo(xR + hw, botY - 5)
      ctx2d.lineTo(xR + hw - 2, botY); ctx2d.lineTo(xR, botY); ctx2d.closePath()
      ctx2d.fill(); ctx2d.stroke()

      ctx2d.strokeStyle = isSel ? 'rgba(56, 189, 248, 0.55)' : 'rgba(255, 255, 255, 0.16)'
      ctx2d.beginPath()
      ctx2d.moveTo(xL + 0.5, lay.bodyTop); ctx2d.lineTo(xL + 0.5, lay.bodyTop + lay.bodyH)
      if (xR - xL > 1.5) {
        ctx2d.moveTo(xR + 0.5, lay.bodyTop); ctx2d.lineTo(xR + 0.5, lay.bodyTop + lay.bodyH)
      }
      ctx2d.stroke()

      if (xR - xL > 14) {
        ctx2d.fillStyle = isSel ? '#38bdf8' : '#64748b'
        ctx2d.beginPath(); ctx2d.arc((xL + xR) * 0.5, midY, 2.5, 0, Math.PI * 2); ctx2d.fill()
      }
    }
  }

  function hitTest(mx: number, my: number): HitTarget {
    const st = stRef.current
    if (!st.srcBuffer || !st.clipMaps.length) return null
    const lay = getLayout()
    if (my <= L.rulerH + 6 && mx >= L.padLeft && mx <= lay.w - L.padRight) return { type: 'ruler' }

    const inClipVert = my >= lay.clipTop && my <= lay.bodyTop + lay.bodyH
    if (inClipVert && mx >= L.padLeft - 8 && mx <= lay.w - L.padRight + 8) {
      for (let i = 0; i < st.clipMaps.length; i++) {
        const m = st.clipMaps[i]
        const cx0 = outTimeToX(m.outStart, lay)
        const cx1 = outTimeToX(m.outEnd, lay)
        if (Math.abs(mx - cx0) <= 7 && mx >= cx0 - 2) {
          if (i > 0 && mx < cx0) return { type: 'trimRight', clipIndex: i - 1 }
          return { type: 'trimLeft', clipIndex: m.clipIndex }
        }
        if (Math.abs(mx - cx1) <= 7 && mx <= cx1 + 2) {
          if (i < st.clipMaps.length - 1 && mx >= cx1) return { type: 'trimLeft', clipIndex: i + 1 }
          return { type: 'trimRight', clipIndex: m.clipIndex }
        }
      }
    }

    const tOut = xToOutTime(mx, lay)
    const activeMap = tOut >= 0 && tOut <= st.outDuration ? findClipMapAtOut(tOut) : null
    const clipIndex = activeMap ? activeMap.clipIndex : 0

    const trackType = st.activeTrack
    const track = trackType === 'speed' ? st.speedTrack : st.pitchTrack
    const kfs = track.keyframes

    if (my >= lay.laneTop - 2 && my <= lay.laneTop + L.kfLaneH + 2 && activeMap) {
      for (let i = 0; i < kfs.length; i++) {
        const kf = kfs[i]
        if (kf.t < activeMap.srcStart - 1e-4 || kf.t > activeMap.srcEnd + 1e-4) continue
        const xL = outTimeToX(srcToOutInClip(kf.t - kf.rampLeft, activeMap), lay)
        const xR = outTimeToX(srcToOutInClip(kf.t + kf.rampRight, activeMap), lay)
        if (xR - xL > 8) {
          if (mx >= xL - 10 && mx <= xL + 4) return { type: 'kfLeft', index: i }
          if (mx >= xR - 4 && mx <= xR + 10) return { type: 'kfRight', index: i }
          if (mx > xL + 4 && mx < xR - 4) return { type: 'kfCenter', index: i }
        } else {
          if (mx >= xL - 10 && mx < xL) return { type: 'kfLeft', index: i }
          if (mx >= xR && mx <= xR + 10) return { type: 'kfRight', index: i }
        }
      }
      return { type: 'laneEmpty', clipIndex }
    }

    if (my >= lay.clipTop && my < lay.laneTop && activeMap) {
      return { type: 'clipHeader', clipIndex }
    }

    if (my >= lay.bodyTop && my <= lay.bodyTop + lay.bodyH && mx >= L.padLeft && mx <= lay.w - L.padRight && activeMap) {
      const tSrc = outToSrc(tOut)
      for (let s = 0; s < track.segments.length; s++) {
        const t0 = s === 0 ? 0 : (kfs[s - 1].t + kfs[s - 1].rampRight)
        const t1 = s === kfs.length ? st.srcDuration : (kfs[s].t - kfs[s].rampLeft)
        if (tSrc >= t0 && tSrc <= t1) {
          if (Math.abs(my - valueToY(track.segments[s], trackType, lay)) <= 12) {
            return { type: 'segment', index: s }
          }
        }
      }
      return { type: 'bodyEmpty', clipIndex, tSrc, tOut }
    }
    return null
  }

  function addKeyframeAtSrcTime(tSrc: number) {
    const st = stRef.current
    if (!st.srcBuffer) return
    const trackType = st.activeTrack
    const track = trackType === 'speed' ? st.speedTrack : st.pitchTrack
    const safeT = Math.max(0.05, Math.min(st.srcDuration - 0.05, tSrc))

    let ins = track.keyframes.length
    for (let i = 0; i < track.keyframes.length; i++) {
      if (Math.abs(track.keyframes[i].t - safeT) < 0.04) {
        st.selection = { type: 'kf', track: trackType, index: i }
        syncSelectionUI()
        drawTimeline()
        return
      }
      if (safeT < track.keyframes[i].t) { ins = i; break }
    }

    const curVal = track.segments[ins]
    track.keyframes.splice(ins, 0, { id: st.nextKfId++, t: safeT, rampLeft: 0, rampRight: 0, ease: 'smooth' })
    track.segments.splice(ins + 1, 0, curVal)
    clampKeyframes(track)
    st.selection = { type: 'kf', track: trackType, index: ins }
    st.peaksDirty = true
    pushHistory()
    rebuildTimeMap()
    drawTimeline()
  }

  function deleteSelectedKeyframe() {
    const st = stRef.current
    if (!st.selection || st.selection.type !== 'kf') return
    const track = st.selection.track === 'speed' ? st.speedTrack : st.pitchTrack
    const idx = st.selection.index
    if (idx < 0 || idx >= track.keyframes.length) return
    track.keyframes.splice(idx, 1)
    track.segments.splice(idx + 1, 1)
    st.selection = null
    st.peaksDirty = true
    syncSelectionUI()
    pushHistory()
    rebuildTimeMap()
    scheduleRender(60)
    drawTimeline()
  }

  function splitSelectedKeyframeRamp() {
    const st = stRef.current
    if (!st.selection || st.selection.type !== 'kf') return
    const track = st.selection.track === 'speed' ? st.speedTrack : st.pitchTrack
    const kf = track.keyframes[st.selection.index]
    if (!kf) return
    const defaultHalf = Math.min(0.25, st.srcDuration * 0.05)
    if (kf.rampLeft + kf.rampRight < 0.02) {
      kf.rampLeft = defaultHalf
      kf.rampRight = defaultHalf
    } else {
      kf.rampLeft = 0
      kf.rampRight = 0
    }
    clampKeyframes(track)
    pushHistory()
    rebuildTimeMap()
    scheduleRender(60)
    drawTimeline()
  }

  function setZoomVal(z: number) {
    const st = stRef.current
    st.zoom = Math.max(1, Math.min(16, z))
    st.scrollRatio = Math.min(Math.max(0, 1 - 1 / st.zoom), st.scrollRatio)
    setZoom(st.zoom)
    setScrollRatio(st.scrollRatio)
    drawTimeline()
  }

  // ---- Mount: open session, decode audio, bind RAF ----
  useEffect(() => {
    let dead = false
    const st = stRef.current

    void (async () => {
      try {
        setStatusMode('busy')
        setStatusText('连接本地 FFmpeg 并加载波形…')
        const sess = await api.audioEditOpen(baseAssetId, fileName)
        if (dead) return
        setFfmpegInfo(sess.ffmpeg)
        st.fileId = sess.fileId
        st.fileName = sess.fileName
        st.sampleRate = sess.sampleRate
        st.channels = sess.channels
        const decoded = await fetchDecodedAudio(sess.sourceUrl)
        if (dead) return
        st.srcBuffer = decoded
        st.procBuffer = decoded
        st.srcDuration = decoded.duration
        st.srcPeaks = computePeaks(decoded, 2400)
        st.procPeaks = st.srcPeaks
        if (!st.clips.length) {
          st.clips = [{ id: 1, start: 0, end: decoded.duration }]
        } else {
          st.clips = st.clips
            .map(c => ({ id: c.id, start: Math.max(0, Math.min(decoded.duration, c.start)), end: Math.max(0, Math.min(decoded.duration, c.end)) }))
            .filter(c => c.end - c.start > 0.02)
          if (!st.clips.length) st.clips = [{ id: 1, start: 0, end: decoded.duration }]
          st.nextClipId = Math.max(20, ...st.clips.map(c => c.id + 1))
        }
        clampKeyframes(st.speedTrack)
        clampKeyframes(st.pitchTrack)
        rebuildTimeMap()
        pushHistory()
        setHasAudio(true)
        setStatusMode('ok')
        setStatusText(`就绪 · ${(sess.sampleRate / 1000).toFixed(1)}kHz 无损`)
        drawTimeline()
        if (initialEdit) {
          scheduleRender(30)
        }
      } catch (err) {
        if (dead) return
        setStatusMode('err')
        setStatusText((err as Error).message || '加载音频失败')
      }
    })()

    let rafId = 0
    const meterData = new Float32Array(512)
    const loopRaf = () => {
      if (st.isPlaying) {
        st.playheadOut = getCurrentPlayhead()
        updateTimecodeUI()
        drawTimeline()
        if (st.analyserNode && meterFillRef.current) {
          st.analyserNode.getFloatTimeDomainData(meterData)
          let peak = 0
          for (let i = 0; i < meterData.length; i++) {
            const a = Math.abs(meterData[i])
            if (a > peak) peak = a
          }
          meterFillRef.current.style.width = `${Math.min(100, Math.pow(peak, 0.65) * 100).toFixed(1)}%`
        }
      }
      rafId = requestAnimationFrame(loopRaf)
    }
    rafId = requestAnimationFrame(loopRaf)

    const onResize = () => drawTimeline()
    window.addEventListener('resize', onResize)

    return () => {
      dead = true
      cancelAnimationFrame(rafId)
      window.removeEventListener('resize', onResize)
      if (st.renderTimer) window.clearTimeout(st.renderTimer)
      if (st.renderAbort) st.renderAbort.abort()
      stopPlayback()
      if (st.audioCtx) void st.audioCtx.close().catch(() => {})
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [baseAssetId])

  // Global mousemove/mouseup + keyboard shortcuts
  useEffect(() => {
    const onMove = (e: MouseEvent) => {
      if (scrollDragRef.current && scrollTrackRef.current) {
        const st = stRef.current
        const dx = (e.clientX - scrollDragRef.current.startX) / Math.max(1, scrollTrackRef.current.clientWidth)
        st.scrollRatio = Math.max(0, Math.min(Math.max(0, 1 - 1 / st.zoom), scrollDragRef.current.startRatio + dx))
        setScrollRatio(st.scrollRatio)
        drawTimeline()
        return
      }
      const st = stRef.current
      const canvas = canvasRef.current
      if (!canvas || !st.srcBuffer) return
      const rect = canvas.getBoundingClientRect()
      const mx = e.clientX - rect.left
      const my = e.clientY - rect.top
      const lay = getLayout()

      const showTip = (txt: string) => {
        setTooltip({
          x: Math.min(Math.max(8, mx + 14), Math.max(8, canvas.clientWidth - 200)),
          y: Math.max(8, my - 30),
          text: txt,
        })
      }

      if (!st.dragState) {
        if (mx < 0 || my < 0 || mx > rect.width || my > rect.height) {
          if (st.hoverRazorX !== null) { st.hoverRazorX = null; drawTimeline() }
          return
        }
        if (st.toolMode === 'razor') {
          const inBody = my >= lay.clipTop && my <= lay.bodyTop + lay.bodyH && mx >= L.padLeft && mx <= lay.w - L.padRight
          const tOut = xToOutTime(mx, lay)
          if (inBody && tOut >= 0 && tOut <= st.outDuration) {
            st.hoverRazorX = mx
            setCursorStyle('crosshair')
            showTip(`点击分割 @ ${tOut.toFixed(2)}s (剃刀模式)`)
          } else {
            st.hoverRazorX = null
            setCursorStyle(my <= L.rulerH + 6 ? 'pointer' : 'default')
            setTooltip(null)
          }
          drawTimeline()
          return
        }

        const hit = hitTest(mx, my)
        st.hoverTarget = hit
        if (!hit) { setCursorStyle('default'); setTooltip(null) }
        else if (hit.type === 'trimLeft' || hit.type === 'trimRight') {
          setCursorStyle('ew-resize')
          showTip(hit.type === 'trimLeft' ? '拖拽修剪起点 (向左恢复 / 向右裁掉)' : '拖拽修剪终点 (向左裁掉 / 向右恢复)')
        } else if (hit.type === 'segment') {
          setCursorStyle('ns-resize')
          const tr = st.activeTrack === 'speed' ? st.speedTrack : st.pitchTrack
          const val = tr.segments[hit.index]
          showTip(st.activeTrack === 'speed' ? `语速 ${val}% (上下拖拽)` : `声调 ${val > 0 ? '+' : ''}${val.toFixed(1)}st (上下拖拽)`)
        } else if (hit.type === 'kfLeft' || hit.type === 'kfRight') {
          setCursorStyle('ew-resize')
          showTip('左右拉出 PR 斜坡 (按住 Alt 平移)')
        } else if (hit.type === 'kfCenter') {
          setCursorStyle('grab')
          showTip('拖拽整体平移关键帧')
        } else if (hit.type === 'clipHeader') {
          setCursorStyle('pointer')
          showTip('点击选中片段 (Delete 删除)')
        } else if (hit.type === 'ruler') {
          setCursorStyle('pointer'); setTooltip(null)
        } else {
          setCursorStyle((e.ctrlKey || e.metaKey) ? 'crosshair' : 'default'); setTooltip(null)
        }
        drawTimeline()
        return
      }

      const ds = st.dragState
      if (ds.type === 'pan') {
        const dx = mx - ds.startX
        const vr = getVisibleTimeRange()
        const deltaRatio = -(dx / ds.trackW) * (vr.visDur / vr.total)
        const maxScroll = Math.max(0, 1 - 1 / st.zoom)
        st.scrollRatio = Math.max(0, Math.min(maxScroll, ds.initScrollRatio + deltaRatio))
        setCursorStyle('grabbing')
        setScrollRatio(st.scrollRatio)
        drawTimeline()
        return
      }

      if (ds.type === 'scrub') {
        const tOut = Math.max(0, Math.min(st.outDuration, xToOutTime(mx, lay)))
        st.playheadOut = tOut
        if (st.isPlaying) startPlaybackAt(tOut)
        updateTimecodeUI()
        drawTimeline()
        return
      }

      if (ds.type === 'trimLeft' || ds.type === 'trimRight') {
        const c = st.clips[ds.clipIndex]
        if (!c) return
        const vr = getVisibleTimeRange()
        const dtOut = ((mx - ds.startX) / lay.trackW) * vr.visDur
        if (ds.type === 'trimLeft') {
          const minStart = ds.clipIndex === 0 ? 0 : st.clips[ds.clipIndex - 1].end
          const maxStart = c.end - MIN_CLIP_DUR
          const dtSrc = dtOut * getEffSpeed(ds.initStart)
          const nextStart = Math.max(minStart, Math.min(maxStart, ds.initStart + dtSrc))
          if (Math.abs(c.start - nextStart) > 1e-4) {
            c.start = nextStart
            ds.changed = true
            st.peaksDirty = true
            rebuildTimeMap()
            drawTimeline()
          }
          showTip(`入点 ${c.start.toFixed(2)}s · 片段 ${(c.end - c.start).toFixed(2)}s`)
        } else {
          const minEnd = c.start + MIN_CLIP_DUR
          const maxEnd = ds.clipIndex === st.clips.length - 1 ? st.srcDuration : st.clips[ds.clipIndex + 1].start
          const dtSrc = dtOut * getEffSpeed(ds.initEnd)
          const nextEnd = Math.max(minEnd, Math.min(maxEnd, ds.initEnd + dtSrc))
          if (Math.abs(c.end - nextEnd) > 1e-4) {
            c.end = nextEnd
            ds.changed = true
            st.peaksDirty = true
            rebuildTimeMap()
            drawTimeline()
          }
          showTip(`出点 ${c.end.toFixed(2)}s · 片段 ${(c.end - c.start).toFixed(2)}s`)
        }
        return
      }

      const track = ds.trackType === 'speed' ? st.speedTrack : st.pitchTrack
      if (ds.type === 'segment') {
        let newVal = yToValue(my, ds.trackType, lay)
        if (ds.trackType === 'speed' && Math.abs(newVal - 100) <= 3) newVal = 100
        if (ds.trackType === 'pitch' && Math.abs(newVal) <= 0.25) newVal = 0
        if (track.segments[ds.index] !== newVal) {
          track.segments[ds.index] = newVal
          ds.changed = true
          if (ds.trackType === 'speed') st.peaksDirty = true
          rebuildTimeMap()
          drawTimeline()
        }
        showTip(ds.trackType === 'speed' ? `语速: ${newVal}% · 新时长 ${st.outDuration.toFixed(2)}s` : `声调: ${newVal > 0 ? '+' : ''}${newVal.toFixed(1)} 半音`)
        return
      }

      const kf = track.keyframes[ds.index]
      if (!kf) return
      const tSrcCur = outToSrc(Math.max(0, Math.min(st.outDuration, xToOutTime(mx, lay))))
      if (ds.type === 'kfCenter') {
        const dtSrc = tSrcCur - outToSrc(Math.max(0, Math.min(st.outDuration, xToOutTime(ds.startX, lay))))
        kf.t = ds.initT + dtSrc
        clampKeyframes(track)
        ds.changed = true
        if (ds.trackType === 'speed') st.peaksDirty = true
        rebuildTimeMap()
        drawTimeline()
        showTip(`源时间 ${kf.t.toFixed(2)}s`)
      } else if (ds.type === 'kfLeft') {
        const fixedRight = ds.initT + ds.initRR
        const newLeft = Math.min(fixedRight, Math.max(0, tSrcCur))
        const half = (fixedRight - newLeft) * 0.5
        kf.t = newLeft + half; kf.rampLeft = half; kf.rampRight = half
        clampKeyframes(track)
        ds.changed = true
        if (ds.trackType === 'speed') st.peaksDirty = true
        rebuildTimeMap()
        drawTimeline()
        showTip(`斜坡宽度 ${Math.round((kf.rampLeft + kf.rampRight) * 1000)} ms`)
      } else if (ds.type === 'kfRight') {
        const fixedLeft = ds.initT - ds.initRL
        const newRight = Math.max(fixedLeft, Math.min(st.srcDuration, tSrcCur))
        const half = (newRight - fixedLeft) * 0.5
        kf.t = fixedLeft + half; kf.rampLeft = half; kf.rampRight = half
        clampKeyframes(track)
        ds.changed = true
        if (ds.trackType === 'speed') st.peaksDirty = true
        rebuildTimeMap()
        drawTimeline()
        showTip(`斜坡宽度 ${Math.round((kf.rampLeft + kf.rampRight) * 1000)} ms`)
      }
    }

    const onUp = () => {
      scrollDragRef.current = null
      const st = stRef.current
      if (!st.dragState) return
      const wasChanged = Boolean(st.dragState.changed)
      const wasPan = st.dragState.type === 'pan'
      st.dragState = null
      setTooltip(null)
      if (wasPan) setCursorStyle(st.toolMode === 'razor' ? 'crosshair' : 'default')
      if (wasChanged) {
        pushHistory()
        scheduleRender(60)
      }
    }

    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') { e.preventDefault(); e.stopPropagation(); onClose(); return }
      const tag = (e.target as HTMLElement | null)?.tagName
      if (tag === 'INPUT' || tag === 'SELECT' || tag === 'TEXTAREA') return
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'k') {
        e.preventDefault(); e.stopPropagation()
        splitClipAtOutTime(stRef.current.playheadOut)
        return
      }
      if (e.code === 'Space') { e.preventDefault(); e.stopPropagation(); togglePlayback() }
      else if (e.code === 'Delete' || e.code === 'Backspace') {
        e.preventDefault(); e.stopPropagation()
        if (stRef.current.selection?.type === 'kf') deleteSelectedKeyframe()
        else if (stRef.current.selection?.type === 'clip') deleteSelectedClip()
      } else if (e.code === 'Home') {
        e.preventDefault()
        stRef.current.playheadOut = 0
        if (stRef.current.isPlaying) startPlaybackAt(0)
        updateTimecodeUI()
        drawTimeline()
      } else if (!e.ctrlKey && !e.metaKey && !e.altKey && e.key.toLowerCase() === 'v') {
        e.preventDefault(); e.stopPropagation(); switchToolMode('select')
      } else if (!e.ctrlKey && !e.metaKey && !e.altKey && e.key.toLowerCase() === 'c') {
        e.preventDefault(); e.stopPropagation(); switchToolMode('razor')
      } else if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'z') {
        e.preventDefault(); e.stopPropagation()
        if (e.shiftKey) redo(); else undo()
      } else if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'y') {
        e.preventDefault(); e.stopPropagation(); redo()
      } else if (e.key === '=' || e.key === '+') { e.preventDefault(); setZoomVal(stRef.current.zoom * 1.25) }
      else if (e.key === '-') { e.preventDefault(); setZoomVal(stRef.current.zoom / 1.25) }
    }

    window.addEventListener('mousemove', onMove)
    window.addEventListener('mouseup', onUp)
    window.addEventListener('keydown', onKey, true)
    return () => {
      window.removeEventListener('mousemove', onMove)
      window.removeEventListener('mouseup', onUp)
      window.removeEventListener('keydown', onKey, true)
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [onClose])

  const onCanvasMouseDown = (e: React.MouseEvent<HTMLCanvasElement>) => {
    const st = stRef.current
    const canvas = canvasRef.current
    if (!canvas || !st.srcBuffer) return
    const rect = canvas.getBoundingClientRect()
    const mx = e.clientX - rect.left
    const my = e.clientY - rect.top
    const lay = getLayout()

    if (e.button === 1) {
      e.preventDefault()
      setCursorStyle('grabbing')
      st.dragState = { type: 'pan', startX: mx, initScrollRatio: st.scrollRatio, trackW: lay.trackW }
      return
    }
    if (e.button !== 0) return

    if (st.toolMode === 'razor' && my >= lay.clipTop && my <= lay.bodyTop + lay.bodyH && mx >= L.padLeft && mx <= lay.w - L.padRight) {
      const tOut = xToOutTime(mx, lay)
      if (tOut >= 0 && tOut <= st.outDuration) {
        splitClipAtOutTime(tOut)
        return
      }
    }

    const hit = hitTest(mx, my)
    if ((e.ctrlKey || e.metaKey) && hit && (hit.type === 'segment' || hit.type === 'bodyEmpty' || hit.type === 'laneEmpty')) {
      addKeyframeAtSrcTime(outToSrc(Math.max(0, Math.min(st.outDuration, xToOutTime(mx, lay)))))
      return
    }
    if (!hit) return

    if (hit.type === 'trimLeft' || hit.type === 'trimRight') {
      const c = st.clips[hit.clipIndex]
      if (!c) return
      st.selection = { type: 'clip', index: hit.clipIndex }
      syncSelectionUI()
      drawTimeline()
      st.dragState = {
        type: hit.type,
        clipIndex: hit.clipIndex,
        startX: mx,
        initStart: c.start,
        initEnd: c.end,
        changed: false,
      }
      return
    }

    if (hit.type === 'clipHeader') {
      st.selection = { type: 'clip', index: hit.clipIndex }
      syncSelectionUI()
      drawTimeline()
      return
    }

    if (hit.type === 'ruler' || hit.type === 'bodyEmpty') {
      if (hit.type === 'bodyEmpty') {
        st.selection = { type: 'clip', index: hit.clipIndex }
        syncSelectionUI()
      }
      const tOut = Math.max(0, Math.min(st.outDuration, xToOutTime(mx, lay)))
      st.playheadOut = tOut
      if (st.isPlaying) startPlaybackAt(tOut)
      updateTimecodeUI()
      drawTimeline()
      st.dragState = { type: 'scrub' }
      return
    }

    const trackType = st.activeTrack
    const track = trackType === 'speed' ? st.speedTrack : st.pitchTrack

    if (hit.type === 'segment') {
      st.selection = { type: 'segment', track: trackType, index: hit.index }
      syncSelectionUI()
      drawTimeline()
      st.dragState = { type: 'segment', trackType, index: hit.index, changed: false }
      return
    }

    if (hit.type === 'kfLeft' || hit.type === 'kfRight' || hit.type === 'kfCenter') {
      st.selection = { type: 'kf', track: trackType, index: hit.index }
      syncSelectionUI()
      drawTimeline()
      const kf = track.keyframes[hit.index]
      st.dragState = {
        type: e.altKey ? 'kfCenter' : hit.type,
        trackType,
        index: hit.index,
        startX: mx,
        initT: kf.t,
        initRL: kf.rampLeft,
        initRR: kf.rampRight,
        changed: false,
      }
    }
  }

  const onCanvasDoubleClick = (e: React.MouseEvent<HTMLCanvasElement>) => {
    const st = stRef.current
    if (st.toolMode === 'razor') return
    const canvas = canvasRef.current
    if (!canvas || !st.srcBuffer) return
    const rect = canvas.getBoundingClientRect()
    const mx = e.clientX - rect.left
    const my = e.clientY - rect.top
    const lay = getLayout()
    if (my >= lay.laneTop && my <= lay.bodyTop + lay.bodyH && mx >= L.padLeft && mx <= lay.w - L.padRight) {
      addKeyframeAtSrcTime(outToSrc(Math.max(0, Math.min(st.outDuration, xToOutTime(mx, lay)))))
    }
  }

  const onCanvasWheel = (e: React.WheelEvent<HTMLCanvasElement>) => {
    const st = stRef.current
    const canvas = canvasRef.current
    if (!canvas || !st.srcBuffer) return
    const rect = canvas.getBoundingClientRect()
    const mx = e.clientX - rect.left
    const lay = getLayout()
    const vr = getVisibleTimeRange()
    const relX = Math.max(0, Math.min(1, (mx - L.padLeft) / lay.trackW))
    const tUnderMouse = vr.start + relX * vr.visDur
    const factor = e.deltaY < 0 ? 1.22 : 1 / 1.22
    const newZoom = Math.max(1, Math.min(16, st.zoom * factor))
    const newVisDur = vr.total / newZoom
    const newStart = tUnderMouse - relX * newVisDur
    const maxScroll = Math.max(0, 1 - 1 / newZoom)
    st.zoom = newZoom
    st.scrollRatio = Math.max(0, Math.min(maxScroll, newStart / vr.total))
    setZoom(st.zoom)
    setScrollRatio(st.scrollRatio)
    drawTimeline()
  }

  const handleExportDownload = async () => {
    const st = stRef.current
    if (!st.fileId) return
    let format = 'wav', bitDepth = 24, suffix = '24bit.wav'
    if (exportFormat === 'wav32') { bitDepth = 32; suffix = '32bit_float.wav' }
    else if (exportFormat === 'wav16') { bitDepth = 16; suffix = '16bit.wav' }
    else if (exportFormat === 'flac') { format = 'flac'; bitDepth = 24; suffix = 'lossless.flac' }

    setStatusMode('busy')
    setStatusText(`正在导出 ${suffix}…`)
    try {
      const data = await api.audioEditRender(buildRenderPayload(bitDepth, format, true))
      const base = st.fileName.replace(/\.[^.]+$/, '') || 'voiceover'
      const dlName = `${base}_剪辑_${suffix}`
      const a = document.createElement('a')
      a.href = `${data.audioUrl}?download=1&name=${encodeURIComponent(dlName)}`
      a.download = dlName
      document.body.appendChild(a)
      a.click()
      a.remove()
      setStatusMode('ok')
      setStatusText(`已导出 ${suffix} (${data.elapsedMs}ms)`)
    } catch (err) {
      setStatusMode('err')
      setStatusText(`导出失败：${(err as Error).message}`)
    }
  }

  const handleCommitToCanvas = async (saveAsNew: boolean) => {
    const st = stRef.current
    if (!st.fileId || saving) return
    setSaving(true)
    setStatusMode('busy')
    setStatusText('正在无损渲染并保存到画板…')
    try {
      const committed = await api.audioEditCommit(buildRenderPayload(24, 'wav', true))
      const editData: AudioEditData = {
        baseAssetId,
        clips: cloneClips(st.clips),
        speedTrack: cloneTrack(st.speedTrack),
        pitchTrack: cloneTrack(st.pitchTrack),
        autoGain: st.autoGain,
        autoGainMode: st.autoGainMode,
        toneDetail: st.toneDetail,
      }
      onSave(
        { id: committed.id, duration: committed.duration, sampleRate: committed.sampleRate, channels: committed.channels },
        editData,
        saveAsNew,
      )
    } catch (err) {
      setStatusMode('err')
      setStatusText(`保存失败：${(err as Error).message}`)
      setSaving(false)
    }
  }

  const switchTrack = (t: TrackKind) => {
    stRef.current.activeTrack = t
    stRef.current.selection = null
    setActiveTrack(t)
    syncSelectionUI()
    drawTimeline()
  }

  const resetCurrentTrack = () => {
    const st = stRef.current
    if (!st.srcBuffer) return
    if (st.activeTrack === 'speed') {
      st.speedTrack = { segments: [100], keyframes: [] }
      st.peaksDirty = true
    } else {
      st.pitchTrack = { segments: [0], keyframes: [] }
    }
    st.selection = null
    syncSelectionUI()
    rebuildTimeMap()
    pushHistory()
    scheduleRender(40)
    drawTimeline()
  }

  const resetToneZero = () => {
    const st = stRef.current
    if (!st.srcBuffer || st.toneDetail === 0) return
    st.toneDetail = 0
    setToneDetail(0)
    pushHistory()
    scheduleRender(40)
  }

  return createPortal(
    <div className="ae-mask" role="dialog" aria-modal="true" aria-label="配音剪辑与变速变调工作台">
      <div className="ae-shell">
        {/* Top Bar */}
        <header className="ae-topbar">
          <div className="ae-brand">
            <span className="ae-brand-mark">VO</span>
            <span>配音剪辑 · 时间重映射</span>
            <span className={`ae-status-chip${statusMode === 'busy' ? ' busy' : statusMode === 'err' ? ' err' : ''}`}
                  title={ffmpegInfo ? `FFmpeg: ${ffmpegInfo.path}${ffmpegInfo.hasPsola ? ' · Praat TD-PSOLA 已就绪' : ''}` : undefined}>
              <span className="ae-status-dot" />
              <span>{statusText}</span>
            </span>
          </div>
          <div className="ae-topbar-group">
            <select className="ae-sel" value={exportFormat} onChange={e => setExportFormat(e.target.value as typeof exportFormat)} title="导出无损格式">
              <option value="wav24">24-bit WAV</option>
              <option value="wav32">32-bit Float WAV</option>
              <option value="wav16">16-bit WAV</option>
              <option value="flac">FLAC</option>
            </select>
            <button className="ae-btn ae-btn-export" disabled={!hasAudio} onClick={() => void handleExportDownload()}>导出下载</button>
            <span className="ae-v-sep" />
            {inPlace && (
              <button className="ae-btn" disabled={!hasAudio || saving} onClick={() => void handleCommitToCanvas(true)}>
                另存为新卡片
              </button>
            )}
            <button className="ae-btn ae-btn-primary" disabled={!hasAudio || saving} onClick={() => void handleCommitToCanvas(!inPlace)}>
              {saving ? '保存中…' : inPlace ? '保存覆盖' : '保存为新卡片'}
            </button>
            <button className="ae-btn ae-btn-ghost" onClick={onClose} title="关闭 (Esc)">✕</button>
          </div>
        </header>

        {/* Secondary Toolbar */}
        <div className="ae-toolbar">
          <div className="ae-topbar-group">
            <div className="ae-seg-tabs" role="tablist" title="剪辑工具">
              <button className={`ae-seg-tab${toolMode === 'select' ? ' active-speed' : ''}`} onClick={() => switchToolMode('select')} title="选择与修剪工具 (V)">
                选择 (V)
              </button>
              <button className={`ae-seg-tab${toolMode === 'razor' ? ' active-razor' : ''}`} onClick={() => switchToolMode('razor')} title="剃刀分割工具 (C)">
                剃刀 (C)
              </button>
            </div>
            <button className="ae-btn" disabled={!hasAudio} onClick={() => splitClipAtOutTime(stRef.current.playheadOut)} title="在播放头位置分割音频 (Ctrl+K)">
              ✂ 分割
            </button>
            <button className="ae-btn" disabled={!canDelClip} onClick={deleteSelectedClip} title="波纹删除选中的音频片段 (Delete)">
              删除片段
            </button>
            {isTrimmed && (
              <button className="ae-btn ae-btn-ghost" onClick={resetClips} title="还原完整未裁剪音频">
                重置剪辑
              </button>
            )}
            <span className="ae-v-sep" />
            <div className="ae-seg-tabs" role="tablist">
              <button className={`ae-seg-tab${activeTrack === 'speed' ? ' active-speed' : ''}`} onClick={() => switchTrack('speed')}>
                语速 · 重映射
              </button>
              <button className={`ae-seg-tab${activeTrack === 'pitch' ? ' active-pitch' : ''}`} onClick={() => switchTrack('pitch')}>
                声调 · 半音
              </button>
            </div>
            <button className="ae-btn" disabled={!hasAudio} onClick={() => addKeyframeAtSrcTime(outToSrc(stRef.current.playheadOut))}
                    title="在播放头添加关键帧 (或 Ctrl+点击曲线)">◆ 关键帧</button>
            <button className="ae-btn" disabled={!hasKfSel} onClick={splitSelectedKeyframeRamp} title="拉开或合拢 PR 平滑斜坡">斜坡</button>
            <button className="ae-btn" disabled={!hasKfSel} onClick={deleteSelectedKeyframe} title="删除选中关键帧 (Delete)">删帧</button>
            <span className="ae-v-sep" />
            <button className="ae-btn" disabled={!canUndo} onClick={undo} title="撤销 (Ctrl+Z)">撤销</button>
            <button className="ae-btn" disabled={!canRedo} onClick={redo} title="重做 (Ctrl+Y)">重做</button>
            <button className="ae-btn ae-btn-ghost" disabled={!hasAudio} onClick={resetCurrentTrack} title="重置当前轨曲线">重置曲线</button>
          </div>

          <div className="ae-topbar-group">
            <button className="ae-btn" disabled={!hasAudio} title="回到开头 (Home)"
                    onClick={() => { stRef.current.playheadOut = 0; if (stRef.current.isPlaying) startPlaybackAt(0); updateTimecodeUI(); drawTimeline() }}>⏮</button>
            <button className="ae-btn ae-btn-primary" disabled={!hasAudio} onClick={togglePlayback} title="播放 / 暂停 (Space)">
              {isPlaying ? '暂停' : '播放'}
            </button>
            <button className={`ae-btn${loop ? ' ae-btn-active-speed' : ''}`} title="循环播放"
                    onClick={() => { const next = !loop; setLoop(next); stRef.current.loop = next; if (stRef.current.activeSourceNode) stRef.current.activeSourceNode.loop = next }}>循环</button>
            <button className={`ae-btn${bypass ? ' ae-btn-ab-on' : ''}`} disabled={!hasAudio} title="对比原声与处理后音质"
                    onClick={() => {
                      const cur = getCurrentPlayhead()
                      const next = !bypass
                      setBypass(next)
                      stRef.current.bypass = next
                      if (stRef.current.isPlaying) startPlaybackAt(cur)
                    }}>{bypass ? 'A/B 当前原声' : 'A/B 原声'}</button>
            <span className="ae-v-sep" />
            <button className={`ae-btn${autoGain ? ' ae-btn-active-speed' : ''}`} disabled={!hasAudio}
                    title="逐字动态自动增益，让句子每个字电平保持均匀，静音段不抬底噪"
                    onClick={() => {
                      const next = !autoGain
                      setAutoGain(next)
                      stRef.current.autoGain = next
                      pushHistory()
                      scheduleRender(40)
                    }}>自动增益</button>
            {autoGain && (
              <select className="ae-sel" value={autoGainMode} onChange={e => {
                const m = e.target.value as AutoGainMode
                setAutoGainMode(m)
                stRef.current.autoGainMode = m
                pushHistory()
                scheduleRender(40)
              }}>
                <option value="gentle">轻度</option>
                <option value="standard">标准</option>
                <option value="strong">强力</option>
              </select>
            )}
            <div className={`ae-tone-ctrl${toneDetail !== 0 ? ' active' : ''}`} title="音色细节：往左柔化温暖，往右锐利清晰，双击或点数值归零">
              <span>柔</span>
              <input type="range" min={-100} max={100} step={1} value={toneDetail} disabled={!hasAudio}
                     onChange={e => {
                       let v = parseInt(e.target.value, 10) || 0
                       if (Math.abs(v) <= 4) v = 0
                       setToneDetail(v)
                       stRef.current.toneDetail = v
                     }}
                     onMouseUp={() => { pushHistory(); scheduleRender(40) }}
                     onDoubleClick={resetToneZero} />
              <span>锐</span>
              <span className="ae-tone-val" onClick={resetToneZero} title="点击归零">{toneDetail > 0 ? `+${toneDetail}` : toneDetail}</span>
            </div>
            <div className="ae-timecode-box">
              <span className="ae-tc-cur">{timecode.cur}</span>
              <span className="ae-tc-sep">/</span>
              <span className="ae-tc-tot">{timecode.tot}</span>
              <span className="ae-tc-delta">{timecode.orig}</span>
            </div>
          </div>
        </div>

        {/* Timeline Canvas */}
        <div className="ae-timeline-pane">
          <div className="ae-canvas-wrap">
            <canvas
              ref={canvasRef}
              className="ae-canvas"
              style={{ cursor: cursorStyle }}
              onAuxClick={e => { if (e.button === 1) e.preventDefault() }}
              onMouseDown={onCanvasMouseDown}
              onDoubleClick={onCanvasDoubleClick}
              onWheel={onCanvasWheel}
            />
            {tooltip && (
              <div className="ae-float-tip" style={{ left: tooltip.x, top: tooltip.y }}>{tooltip.text}</div>
            )}
          </div>

          <div className="ae-timeline-footer">
            <div className="ae-meter-wrap">
              <span>电平</span>
              <div className="ae-meter-bar-bg"><div className="ae-meter-bar-fill" ref={meterFillRef} /></div>
            </div>
            <div className="ae-scroll-track" ref={scrollTrackRef}>
              <div
                className="ae-scroll-thumb"
                style={{ left: `${scrollRatio * 100}%`, width: `${(1 / zoom) * 100}%` }}
                onMouseDown={e => { e.stopPropagation(); scrollDragRef.current = { startX: e.clientX, startRatio: stRef.current.scrollRatio } }}
              />
            </div>
            <div className="ae-zoom-ctrl">
              <span>缩放</span>
              <input type="range" min={1} max={16} step={0.1} value={zoom} style={{ width: 110 }}
                     onChange={e => setZoomVal(parseFloat(e.target.value))} />
              <span className="ae-zoom-label">{zoom.toFixed(1)}x</span>
            </div>
          </div>
        </div>

        {/* Bottom Shortcuts Bar */}
        <footer className="ae-statusbar">
          <div>
            <kbd className="ae-kbd">V</kbd> 选择 / <kbd className="ae-kbd">C</kbd> 剃刀 ·
            拖片段左右边缘修剪 ·
            <kbd className="ae-kbd">Ctrl+K</kbd> 播放头分割 ·
            <kbd className="ae-kbd">Delete</kbd> 删片段/关键帧 ·
            <kbd className="ae-kbd">Ctrl</kbd>+点击曲线加帧 ·
            <kbd className="ae-kbd">Space</kbd> 播放
          </div>
          <div>本地 FFmpeg PR 无损剪辑 + WSOLA + Praat TD-PSOLA</div>
        </footer>
      </div>
    </div>,
    document.body,
  )
}
