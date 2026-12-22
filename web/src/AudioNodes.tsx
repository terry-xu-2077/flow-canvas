import { memo, useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import { Handle, NodeResizer, Position, type NodeProps } from '@xyflow/react'
import { api, assetUrl, downloadUrl, type AudioModelInfo, type AudioModelParam } from './api'
import { useCanvas } from './CanvasContext'
import { copyPlainText } from './clipboard'
import { AudioIcon, ChevronIcon, ExpandIcon, RetryIcon, SparkleIcon, WaveIcon } from './icons'
import type { AGenNodeType, AudioNodeType } from './types'

/** Fallback model definitions matching the 2 installed local models before /api/audio/models resolves. */
export const FALLBACK_AUDIO_MODELS: AudioModelInfo[] = [
  {
    key: 'breeze-tts-2-q8',
    name: 'Breeze TTS 2',
    family: 'breeze_tts',
    precision: 'Q8',
    installed: true,
    defaults: {
      text_chunk_size: 160,
      text_chunk_mode: 'default',
      max_tokens: 1500,
      guidance_scale: 1.0,
      temperature: 0.9,
      depth_temperature: 0.9,
      top_k: 50,
      top_p: 1.0,
    },
    params_schema: [
      { key: 'text_chunk_size', label: '长文分段字数（0 为模型默认）', type: 'number', default: 160, min: 0, max: 600, step: 1 },
      {
        key: 'text_chunk_mode',
        label: '分段方式',
        type: 'select',
        default: 'default',
        values: ['default', 'tag_aware', 'japanese', 'endline'],
        valueLabels: { default: '按句分段', tag_aware: '保留标签', japanese: '日语分段', endline: '按行分段' },
      },
      { key: 'max_tokens', label: '最大生成长度', type: 'number', default: 1500, min: 50, max: 1500, step: 1 },
      { key: 'guidance_scale', label: '引导强度', type: 'number', default: 1.0, min: 1.0, max: 5.0, step: 0.1 },
      { key: 'temperature', label: '温度', type: 'number', default: 0.9, min: 0.05, max: 2.0, step: 0.05 },
      { key: 'depth_temperature', label: '细节解码温度', type: 'number', default: 0.9, min: 0.05, max: 2.0, step: 0.05 },
      { key: 'top_k', label: 'Top K', type: 'number', default: 50, min: 0, max: 200, step: 1 },
      { key: 'top_p', label: 'Top P', type: 'number', default: 1.0, min: 0.01, max: 1.0, step: 0.01 },
    ],
  },
  {
    key: 'qwen3-tts-voicedesign-q8',
    name: 'Qwen3-TTS 1.7B VoiceDesign',
    family: 'qwen3_tts',
    precision: 'Q8',
    installed: true,
    defaults: {
      text_chunk_size: 8192,
      text_chunk_mode: 'default',
      max_tokens: 8192,
      do_sample: true,
      temperature: 0.9,
      top_k: 50,
      top_p: 1.0,
      repetition_penalty: 1.05,
      subtalker_do_sample: true,
      subtalker_temperature: 0.9,
      subtalker_top_k: 50,
      subtalker_top_p: 1.0,
    },
    params_schema: [
      { key: 'text_chunk_size', label: '长文分段字数（0 为模型默认）', type: 'number', default: 8192, min: 0, max: 12000, step: 1 },
      {
        key: 'text_chunk_mode',
        label: '分段方式',
        type: 'select',
        default: 'default',
        values: ['default', 'tag_aware', 'japanese', 'endline'],
        valueLabels: { default: '按句分段', tag_aware: '保留标签', japanese: '日语分段', endline: '按行分段' },
      },
      { key: 'max_tokens', label: '最大生成长度', type: 'number', default: 8192, min: 50, max: 16384, step: 1 },
      { key: 'do_sample', label: '随机采样', type: 'boolean', default: true },
      { key: 'temperature', label: '温度', type: 'number', default: 0.9, min: 0.05, max: 2.0, step: 0.05 },
      { key: 'top_k', label: 'Top K', type: 'number', default: 50, min: 0, max: 200, step: 1 },
      { key: 'top_p', label: 'Top P', type: 'number', default: 1.0, min: 0.01, max: 1.0, step: 0.01 },
      { key: 'repetition_penalty', label: '重复惩罚', type: 'number', default: 1.05, min: 0.1, max: 20.0, step: 0.05 },
      { key: 'subtalker_do_sample', label: '子解码器随机采样', type: 'boolean', default: true },
      { key: 'subtalker_temperature', label: '子解码器温度', type: 'number', default: 0.9, min: 0.05, max: 2.0, step: 0.05 },
      { key: 'subtalker_top_k', label: '子解码器 Top K', type: 'number', default: 50, min: 0, max: 200, step: 1 },
      { key: 'subtalker_top_p', label: '子解码器 Top P', type: 'number', default: 1.0, min: 0.01, max: 1.0, step: 0.01 },
    ],
  },
]

type AudioListState = { enabled: boolean; models: AudioModelInfo[] }
let audioModelsCache: Promise<AudioListState> | null = null
export const loadAudioModels = (force = false) => {
  if (!audioModelsCache || force) {
    audioModelsCache = api.audioModels().then(r => ({ enabled: r.enabled, models: r.models }))
    audioModelsCache.catch(() => { audioModelsCache = null })
  }
  return audioModelsCache
}

function fmtAudioDuration(sec?: number) {
  if (!sec || sec <= 0) return ''
  const m = Math.floor(sec / 60)
  const s = sec - m * 60
  return m > 0 ? `${m}:${s.toFixed(1).padStart(4, '0')}` : `${s.toFixed(1)}s`
}

function AudioTextModal(props: {
  text: string
  voiceDesc: string
  canRun: boolean
  submitting: boolean
  onChangeText: (v: string) => void
  onChangeVoiceDesc: (v: string) => void
  onSubmit: () => void
  onClose: () => void
}) {
  const { text, voiceDesc, canRun, submitting, onChangeText, onChangeVoiceDesc, onSubmit, onClose } = props
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => { if (e.key === 'Escape') onClose() }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [onClose])
  return createPortal(
    <div className="prompt-modal-mask" onPointerDown={e => { if (e.target === e.currentTarget) onClose() }}>
      <div className="prompt-modal audio-modal" role="dialog" aria-modal="true" aria-label="编辑语音文本与声音描述">
        <div className="prompt-modal-head">
          <span className="node-title"><AudioIcon className="ico-banana" />音频生成 · 大窗口编辑</span>
          <div className="prompt-modal-meta">
            <span>{text.length} 字</span>
            <button className="icon" title="关闭（Esc）" onClick={onClose}>✕</button>
          </div>
        </div>
        <div className="audio-modal-body">
          <label className="audio-field-label">语音文本</label>
          <textarea
            className="audio-modal-ta main"
            value={text}
            autoFocus
            placeholder="输入要合成的语音文本…"
            onChange={e => onChangeText(e.target.value)}
            onKeyDown={e => {
              if ((e.ctrlKey || e.metaKey) && e.key === 'Enter' && canRun && !submitting) {
                e.preventDefault(); onSubmit(); onClose()
              }
            }}
          />
          <label className="audio-field-label">声音描述</label>
          <textarea
            className="audio-modal-ta desc"
            value={voiceDesc}
            placeholder="描述说话人的音色、性别、年龄、情绪、语速、风格等…"
            onChange={e => onChangeVoiceDesc(e.target.value)}
            onKeyDown={e => {
              if ((e.ctrlKey || e.metaKey) && e.key === 'Enter' && canRun && !submitting) {
                e.preventDefault(); onSubmit(); onClose()
              }
            }}
          />
        </div>
        <div className="prompt-modal-foot">
          <span className="prompt-modal-hint">Ctrl+Enter 生成 · Esc 关闭</span>
          <div className="prompt-modal-btns">
            <button onClick={onClose}>完成</button>
            <button className="primary" disabled={!canRun || submitting} onClick={() => { onSubmit(); onClose() }}>
              <SparkleIcon className="ico-spark" />{submitting ? '提交中…' : '生成'}
            </button>
          </div>
        </div>
      </div>
    </div>,
    document.body,
  )
}

function AudioModelMenu({ models, value, active, onPick, onOpen }: {
  models: AudioModelInfo[]; value?: AudioModelInfo; active: boolean; onPick: (key: string) => void; onOpen: () => void
}) {
  const [open, setOpen] = useState(false)
  const ref = useRef<HTMLDivElement>(null)
  useEffect(() => {
    if (!open) return
    const close = (e: MouseEvent) => { if (!ref.current?.contains(e.target as Node)) setOpen(false) }
    document.addEventListener('mousedown', close)
    return () => document.removeEventListener('mousedown', close)
  }, [open])
  useEffect(() => { if (!active) setOpen(false) }, [active])
  return (
    <div className="model-dd nodrag" ref={ref}>
      <button className={`model-btn${open ? ' open' : ''}`} title="选择语音模型" aria-haspopup="listbox" aria-expanded={open}
              onClick={() => { if (!open) onOpen(); setOpen(o => !o) }}>
        <AudioIcon className="ico-model" />
        <span className="model-name">{value?.name ?? '…'}</span>
        <span className={`caret${open ? ' up' : ''}`}><ChevronIcon size={13} /></span>
      </button>
      {open && (
        <div className="model-menu nowheel nopan nodrag" role="listbox">
          {models.map(m => (
            <button key={m.key} role="option" aria-selected={m.key === value?.key}
                    className={`model-item${m.key === value?.key ? ' on' : ''}`}
                    onClick={() => { onPick(m.key); setOpen(false) }}>
              <AudioIcon className="ico-model" />
              <span className="model-name">{m.name}</span>
              <span className={`model-tag${m.installed ? ' free' : ' warn'}`}>
                {m.installed ? `${m.precision} · 本地` : '未找到模型'}
              </span>
              <span className="model-check">{m.key === value?.key ? '✓' : ''}</span>
            </button>
          ))}
        </div>
      )}
    </div>
  )
}

function ParamControl({ param, value, onChange }: {
  param: AudioModelParam
  value: unknown
  onChange: (val: number | string | boolean) => void
}) {
  if (param.type === 'boolean') {
    const on = Boolean(value)
    return (
      <div className="pop-row adv-row">
        <span className="pop-label">{param.label}</span>
        <button className={`switch${on ? ' on' : ''}`} role="switch" aria-checked={on} onClick={() => onChange(!on)}><i /></button>
      </div>
    )
  }
  if (param.type === 'select') {
    const vals = param.values ?? []
    const cur = vals.includes(String(value)) ? String(value) : String(param.default)
    return (
      <div className="adv-field">
        <label className="pop-label">{param.label}</label>
        <select className="adv-select" value={cur} onChange={e => onChange(e.target.value)}>
          {vals.map(v => (
            <option key={v} value={v}>{param.valueLabels?.[v] ?? v}</option>
          ))}
        </select>
      </div>
    )
  }
  const numVal = typeof value === 'number' && !Number.isNaN(value) ? value : Number(param.default)
  return (
    <div className="pop-row adv-row">
      <span className="pop-label">{param.label}</span>
      <input
        className="adv-num"
        type="number"
        value={numVal}
        min={param.min}
        max={param.max}
        step={param.step ?? 1}
        onChange={e => {
          const parsed = Number(e.target.value)
          if (!Number.isNaN(parsed)) onChange(parsed)
        }}
      />
    </div>
  )
}

export const AudioGenNode = memo(function AudioGenNode({ id, data, selected }: NodeProps<AGenNodeType>) {
  const canvas = useCanvas()
  const [open, setOpen] = useState(false)
  // Red-box advanced parameters ALWAYS default to collapsed every time the dropdown opens.
  const [advOpen, setAdvOpen] = useState(false)
  const [expandModal, setExpandModal] = useState(false)
  const [models, setModels] = useState<AudioModelInfo[]>(FALLBACK_AUDIO_MODELS)
  const [loadErr, setLoadErr] = useState('')
  const popRef = useRef<HTMLDivElement>(null)
  const [popUp, setPopUp] = useState<number | null>(null)

  const refresh = (force = false) => {
    setLoadErr('')
    loadAudioModels(force)
      .then(res => { if (res.models.length) setModels(res.models) })
      .catch(e => setLoadErr(String((e as Error).message || e)))
  }
  useEffect(() => { refresh() }, [])

  const model = models.find(m => m.key === data.model) ?? models[0]
  const visibleJobs = data.jobs.filter(j => j.id.startsWith('x') && j.status === 'failed')
  const patch = (p: Record<string, unknown>) => canvas.patchNode(id, p)
  const canRun = !!model && model.installed && !!data.text.trim()

  const curOpts: Record<string, unknown> = {
    ...(model?.defaults ?? {}),
    ...(data.modelOptions?.[model?.key ?? ''] ?? {}),
  }
  const setOption = (k: string, v: number | string | boolean) => {
    if (!model) return
    patch({
      modelOptions: {
        ...(data.modelOptions ?? {}),
        [model.key]: {
          ...(data.modelOptions?.[model.key] ?? model.defaults),
          [k]: v,
        },
      },
    })
  }
  const resetOptions = () => {
    if (!model) return
    patch({
      modelOptions: {
        ...(data.modelOptions ?? {}),
        [model.key]: { ...model.defaults },
      },
    })
  }

  useEffect(() => {
    if (!open) {
      setAdvOpen(false)
      return
    }
    const close = (e: MouseEvent) => { if (!popRef.current?.contains(e.target as Node)) setOpen(false) }
    document.addEventListener('mousedown', close)
    return () => document.removeEventListener('mousedown', close)
  }, [open])
  useEffect(() => { if (!selected) setOpen(false) }, [selected])

  useLayoutEffect(() => {
    setPopUp(null)
    if (!open) return
    const pop = popRef.current
    const card = pop?.parentElement
    const sum = card?.querySelector('.summary')
    if (!pop || !card || !sum) return
    pop.style.bottom = ''
    const pr = pop.getBoundingClientRect(), cr = card.getBoundingClientRect(), sr = sum.getBoundingClientRect()
    const scale = cr.height / Math.max(1, (card as HTMLElement).offsetHeight) || 1
    const below = innerHeight - 90 - pr.top
    const above = sr.top - 8
    if (pr.height > below && above > below) setPopUp((cr.bottom - sr.top) / scale + 8)
  }, [open, advOpen])

  const seed = typeof data.seed === 'number' ? data.seed : -1
  const summary = seed < 0 ? '随机种子' : `种子 ${seed}`
  const previewing = !!data.streamPreview && data.jobs.some(j => j.status === 'queued' || j.status === 'running')

  return (
    <>
    <NodeResizer minWidth={340} minHeight={290} isVisible={selected} lineClassName="rz-line" handleClassName="rz-handle" />
    <div className={`card gen agen${selected ? ' selected' : ''}`}>
      <Handle type="target" position={Position.Left} />
      <div className="card-head">
        <span className="node-title"><AudioIcon className="ico-banana" />音频生成</span>
        <div className="card-head-actions">
          <button className="icon nodrag copy-btn" title="复制卡片（Ctrl+D；按住 Alt 拖动卡片也可复制）" onClick={() => canvas.duplicate(id)}>⧉</button>
          <button className="icon nodrag expand-btn" title="悬浮大窗口编辑语音文本与声音描述" onClick={() => setExpandModal(true)}><ExpandIcon /></button>
        </div>
      </div>

      {expandModal && (
        <AudioTextModal
          text={data.text}
          voiceDesc={data.voiceDesc}
          canRun={canRun}
          submitting={canvas.submitting.has(id)}
          onChangeText={v => patch({ text: v })}
          onChangeVoiceDesc={v => patch({ voiceDesc: v })}
          onSubmit={() => canvas.generateAudio(id)}
          onClose={() => setExpandModal(false)}
        />
      )}

      <div className="agen-fields nodrag nowheel">
        <div className="agen-field agen-field-text">
          <div className="agen-field-head">
            <span className="agen-label">语音文本</span>
            <span className="agen-count">{data.text.length} 字</span>
          </div>
          <textarea
            className="agen-ta"
            value={data.text}
            placeholder="输入要合成的语音文本…（Ctrl+Enter 生成）"
            onChange={e => patch({ text: e.target.value })}
            onKeyDown={e => {
              if ((e.ctrlKey || e.metaKey) && e.key === 'Enter' && canRun && !canvas.submitting.has(id)) {
                e.preventDefault(); canvas.generateAudio(id)
              }
            }}
          />
        </div>
        <div className="agen-field agen-field-desc">
          <div className="agen-field-head">
            <span className="agen-label">声音描述</span>
          </div>
          <textarea
            className="agen-ta agen-ta-desc"
            value={data.voiceDesc}
            placeholder="描述说话人的音色、性别、年龄、情绪、语速等（如：沉稳磁性的青年男声，语速适中）…"
            onChange={e => patch({ voiceDesc: e.target.value })}
            onKeyDown={e => {
              if ((e.ctrlKey || e.metaKey) && e.key === 'Enter' && canRun && !canvas.submitting.has(id)) {
                e.preventDefault(); canvas.generateAudio(id)
              }
            }}
          />
        </div>
      </div>

      <div className="agen-stream-bar nodrag">
        <span className="agen-stream-label">生成时试听</span>
        <button
          className={`switch${data.streamPreview ? ' on' : ''}`}
          role="switch"
          aria-checked={!!data.streamPreview}
          title="开启后，生成过程中实时播放已合成的语音片段"
          onClick={() => patch({ streamPreview: !data.streamPreview })}
        ><i /></button>
      </div>

      <div className="foot nodrag">
        <button className={`summary${open ? ' open' : ''}`} onClick={() => setOpen(o => !o)} title="音频参数设置">
          {summary} <span className={`caret${open ? ' up' : ''}`}><ChevronIcon size={13} /></span>
        </button>
        <AudioModelMenu models={models} value={model} active={!!selected} onPick={key => patch({ model: key })} onOpen={() => { setOpen(false); refresh(true) }} />
        <button className="primary" disabled={!canRun || canvas.submitting.has(id)} onClick={() => canvas.generateAudio(id)}>
          {previewing ? <RetryIcon className="ico-spark" /> : <SparkleIcon className="ico-spark" />}
          {canvas.submitting.has(id) ? '提交中…' : previewing ? '重新生成' : '生成'}
        </button>
      </div>

      {open && (
        <div className={`pop apop nodrag nowheel nopan${popUp !== null ? ' up' : ''}`} ref={popRef}
             style={popUp !== null ? { top: 'auto', bottom: popUp } : undefined}>
          <div className="pop-title">音频参数 · {model?.name}</div>

          <div className="adv-section">
            <div className="adv-header">
              <button className={`adv-toggle${advOpen ? ' open' : ''}`} onClick={() => setAdvOpen(v => !v)}>
                <span className="adv-toggle-lbl"><span className={`caret${advOpen ? '' : ' right'}`}><ChevronIcon size={13} /></span> 进阶参数</span>
                <span className="adv-badge">{advOpen ? '点击收起' : '默认折叠'}</span>
              </button>
              {advOpen && (
                <button className="adv-reset" onClick={resetOptions} title="恢复当前模型默认进阶参数">恢复默认</button>
              )}
            </div>
            {advOpen && (
              <div className="adv-body">
                {(model?.params_schema ?? []).map(p => (
                  <ParamControl key={p.key} param={p} value={curOpts[p.key] ?? p.default} onChange={v => setOption(p.key, v)} />
                ))}
              </div>
            )}
          </div>

          <div className="pop-row adv-row">
            <span className="pop-label" title="-1 表示每次生成自动随机新种子">随机种子</span>
            <div className="seed-ctrl">
              <input
                className="adv-num"
                type="number"
                value={seed}
                min={-1}
                max={2147483647}
                step={1}
                onChange={e => {
                  const v = parseInt(e.target.value, 10)
                  patch({ seed: Number.isNaN(v) ? -1 : Math.max(-1, v) })
                }}
              />
              {seed !== -1 && (
                <button className="seed-auto" onClick={() => patch({ seed: -1 })} title="设为 -1（每次自动使用新种子）">-1</button>
              )}
            </div>
          </div>
        </div>
      )}

      {(data.notice || loadErr || (model && !model.installed) || visibleJobs.length > 0) && (
        <div className="status-out nodrag nowheel">
          {data.notice && <div className="hint warn">{data.notice}</div>}
          {loadErr && <div className="hint warn">无法连接音频服务：{loadErr}</div>}
          {model && !model.installed && <div className="hint warn">未找到本地模型 {model.name}（请在控制台「子服务」中检查语音模型目录）</div>}
          {visibleJobs.length > 0 && (
            <ul className="jobs">{visibleJobs.map(j => <li key={j.id} className={j.status}>{j.error || '失败'}</li>)}</ul>
          )}
        </div>
      )}
      <Handle type="source" position={Position.Right} />
    </div>
    </>
  )
})

interface LiveHandoff {
  getPosition: () => number
  stop: () => void
}

/** Plays live incoming PCM16 chunks over Web Audio while an audio job with streamPreview is running. */
function useLivePcmPreview(jobId: string | undefined, enabled: boolean) {
  const [muted, setMuted] = useState(false)
  const mutedRef = useRef(false)
  mutedRef.current = muted
  const ctxRef = useRef<AudioContext | null>(null)
  const gainRef = useRef<GainNode | null>(null)
  const firstStartRef = useRef<number | null>(null)
  const nextTimeRef = useRef(0)

  const stop = useCallback(() => {
    const ctx = ctxRef.current
    ctxRef.current = null
    gainRef.current = null
    firstStartRef.current = null
    nextTimeRef.current = 0
    if (ctx) void ctx.close().catch(() => {})
  }, [])

  const toggleMute = useCallback(() => {
    setMuted(prev => {
      const next = !prev
      mutedRef.current = next
      if (gainRef.current && ctxRef.current) {
        gainRef.current.gain.setValueAtTime(next ? 0 : 1, ctxRef.current.currentTime)
      }
      return next
    })
  }, [])

  const getPosition = useCallback(() => {
    const ctx = ctxRef.current
    const first = firstStartRef.current
    if (!ctx || first === null) return 0
    const end = Math.max(0, nextTimeRef.current - first)
    return Math.max(0, Math.min(end, ctx.currentTime - first))
  }, [])

  const hasAudio = useCallback(() => (
    !mutedRef.current && ctxRef.current !== null && firstStartRef.current !== null
  ), [])

  useEffect(() => () => stop(), [jobId, stop])

  useEffect(() => {
    if (!enabled || !jobId) return
    let closed = false
    const es = new EventSource(`/api/audio/jobs/${encodeURIComponent(jobId)}/stream`)

    const ensureCtx = (sr: number) => {
      if (!ctxRef.current) {
        const AC = window.AudioContext || (window as unknown as { webkitAudioContext: typeof AudioContext }).webkitAudioContext
        const ctx = new AC({ sampleRate: sr || 24000 })
        const gain = ctx.createGain()
        gain.gain.value = mutedRef.current ? 0 : 1
        gain.connect(ctx.destination)
        ctxRef.current = ctx
        gainRef.current = gain
        firstStartRef.current = null
        nextTimeRef.current = ctx.currentTime + 0.04
      }
      if (ctxRef.current.state === 'suspended') void ctxRef.current.resume()
      return { ac: ctxRef.current, gain: gainRef.current! }
    }

    es.addEventListener('chunk', (ev: MessageEvent) => {
      if (closed) return
      try {
        const msg = JSON.parse(ev.data) as { pcm_b64?: string; sample_rate?: number; channels?: number }
        if (!msg.pcm_b64) return
        const bin = atob(msg.pcm_b64)
        const bytes = new Uint8Array(bin.length)
        for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i)
        const pcm16 = new Int16Array(bytes.buffer, bytes.byteOffset, Math.floor(bytes.byteLength / 2))
        if (!pcm16.length) return
        const sr = msg.sample_rate || 24000
        const ch = Math.max(1, msg.channels || 1)
        const frames = Math.floor(pcm16.length / ch)
        const { ac, gain } = ensureCtx(sr)
        const buf = ac.createBuffer(ch, frames, sr)
        for (let c = 0; c < ch; c++) {
          const out = buf.getChannelData(c)
          for (let i = 0; i < frames; i++) out[i] = pcm16[i * ch + c] / 32768
        }
        const src = ac.createBufferSource()
        src.buffer = buf
        src.connect(gain)
        const startAt = Math.max(ac.currentTime + 0.01, nextTimeRef.current)
        if (firstStartRef.current === null) firstStartRef.current = startAt
        src.start(startAt)
        nextTimeRef.current = startAt + buf.duration
      } catch { /* ignore malformed chunk */ }
    })

    es.addEventListener('done', () => { es.close() })
    es.addEventListener('error', () => { es.close() })

    return () => {
      closed = true
      es.close()
    }
  }, [jobId, enabled])

  return { muted, toggleMute, getPosition, hasAudio, stop }
}

export const AudioNode = memo(function AudioNode({ id, data, selected }: NodeProps<AudioNodeType>) {
  const canvas = useCanvas()
  const streamActive = !!(data.pending && data.streamPreview && data.status === 'running')
  const live = useLivePcmPreview(data.jobId, streamActive)
  const wasStreamingRef = useRef(false)
  const handoffRef = useRef<LiveHandoff | null>(null)

  useEffect(() => {
    if (data.pending && (data.status === 'failed' || !data.streamPreview)) {
      wasStreamingRef.current = false
      live.stop()
    }
  }, [data.pending, data.status, data.streamPreview, live.stop])

  if (data.pending) {
    if (streamActive && !live.muted) {
      wasStreamingRef.current = true
    } else if (live.muted) {
      wasStreamingRef.current = false
    }
    const failed = data.status === 'failed'
    const retrying = canvas.submitting.has(id)
    return (
      <>
        <div className={`card image audio-card pending${failed ? ' failed' : ''}${selected ? ' selected' : ''}`}>
          <Handle type="target" position={Position.Left} />
          <div className="shimmer" />
          <div className="audio-pending-inner">
            <AudioIcon className="ico-banana" />
            <span>{failed ? '生成失败' : (data.progress || (data.status === 'queued' ? '排队中…' : '音频生成中…'))}</span>
            {!failed && (
              <div className="audio-pending-actions">
                {streamActive && (
                  <button className="dl nodrag" onClick={e => { e.stopPropagation(); live.toggleMute() }}>
                    {live.muted ? '取消静音' : '试听中 · 静音'}
                  </button>
                )}
                <button
                  className="dl cancel-inline nodrag nopan"
                  title="取消生成"
                  disabled={data.progress === '取消中…'}
                  onClick={e => { e.stopPropagation(); canvas.cancelNode(id) }}
                >
                  {data.progress === '取消中…' ? '取消中…' : '✕ 取消'}
                </button>
              </div>
            )}
          </div>
          {failed && (
            <button
              className="retry-btn nodrag nopan"
              title="重新生成"
              disabled={retrying}
              onClick={e => { e.stopPropagation(); canvas.retryNode(id) }}
            >
              <RetryIcon />
              <span>{retrying ? '提交中…' : '重试'}</span>
            </button>
          )}
          <Handle type="source" position={Position.Right} />
        </div>
        <div className={`status-out nodrag${failed ? ' err' : ''}`}>
          {failed ? (data.error || '失败') : (data.progress || (data.status === 'queued' ? '排队中' : '生成中'))}
        </div>
      </>
    )
  }

  if (wasStreamingRef.current && data.assetId) {
    wasStreamingRef.current = false
    if (live.hasAudio()) {
      handoffRef.current = { getPosition: live.getPosition, stop: live.stop }
    } else {
      live.stop()
    }
  }

  const durStr = fmtAudioDuration(data.duration)
  const edited = !!data.audioEdit

  return (
    <>
    <NodeResizer minWidth={300} minHeight={160} isVisible={selected} lineClassName="rz-line" handleClassName="rz-handle" />
    <AudioResultCard data={data} selected={!!selected} durStr={durStr} edited={edited} handoff={handoffRef.current} />
    </>
  )
})

const VIZ_BARS: { track: number; tone?: 'soft' | 'dim' }[] = [
  { track: 24, tone: 'soft' },
  { track: 46 },
  { track: 72 },
  { track: 44 },
  { track: 56 },
  { track: 40 },
  { track: 20, tone: 'dim' },
]

function fmtClock(sec: number) {
  const s = Math.max(0, Math.floor(sec || 0))
  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, '0')}`
}

function PopCopyBtn({ text, title, copied, onCopied }: { text: string; title: string; copied: boolean; onCopied: () => void }) {
  return (
    <button
      className={`ac-copy-btn${copied ? ' done' : ''}`} type="button" title={copied ? '已复制' : title}
      onClick={() => { if (copyPlainText(text)) onCopied() }}
    >
      <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
        {copied ? <path d="M5 12.5l4.5 4.5L19 7.5" /> : <><rect x="9" y="9" width="12" height="12" rx="2.5" /><path d="M5 15V6.5A2.5 2.5 0 0 1 7.5 4H15" /></>}
      </svg>
    </button>
  )
}

function AudioResultCard({ data, selected, durStr, edited, handoff }: {
  data: AudioNodeType['data']; selected: boolean; durStr: string; edited: boolean; handoff?: LiveHandoff | null
}) {
  const cardRef = useRef<HTMLDivElement>(null)
  const audioRef = useRef<HTMLAudioElement>(null)
  const trackRef = useRef<HTMLDivElement>(null)
  const [playing, setPlaying] = useState(() => !!handoff)
  const handoffStateRef = useRef<'idle' | 'seeking' | 'done'>(handoff ? 'idle' : 'done')
  const [cur, setCur] = useState(() => (handoff ? handoff.getPosition() : 0))
  const [dur, setDur] = useState(data.duration || 0)
  const [infoOpen, setInfoOpen] = useState(false)
  const [copiedKey, setCopiedKey] = useState<'seed' | 'text' | 'desc' | null>(null)
  const copyTimerRef = useRef<number | null>(null)
  const dragging = useRef(false)
  const markCopied = (k: 'seed' | 'text' | 'desc') => {
    setCopiedKey(k)
    if (copyTimerRef.current) window.clearTimeout(copyTimerRef.current)
    copyTimerRef.current = window.setTimeout(() => setCopiedKey(null), 1400)
  }

  useEffect(() => { if (!selected) setInfoOpen(false) }, [selected])
  useEffect(() => {
    if (!infoOpen) return
    const onDown = (e: PointerEvent) => {
      if (cardRef.current && !cardRef.current.contains(e.target as Node)) setInfoOpen(false)
    }
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') setInfoOpen(false)
    }
    window.addEventListener('pointerdown', onDown, true)
    window.addEventListener('keydown', onKey)
    return () => {
      window.removeEventListener('pointerdown', onDown, true)
      window.removeEventListener('keydown', onKey)
    }
  }, [infoOpen])
  useEffect(() => { setDur(data.duration || 0) }, [data.duration, data.assetId])
  useEffect(() => {
    if (!handoff || handoffStateRef.current === 'done') return
    const id = window.setInterval(() => {
      if (handoffStateRef.current === 'done') { window.clearInterval(id); return }
      setCur(handoff.getPosition())
    }, 150)
    return () => window.clearInterval(id)
  }, [handoff])

  const cancelHandoff = () => {
    if (handoff && handoffStateRef.current !== 'done') {
      handoffStateRef.current = 'done'
      handoff.stop()
      setPlaying(false)
    }
  }
  const tryHandoff = (a: HTMLAudioElement) => {
    if (!handoff || handoffStateRef.current !== 'idle') return
    const pos = handoff.getPosition()
    const total = Number.isFinite(a.duration) ? a.duration : (data.duration || 0)
    if (total > 0 && pos >= total - 0.15) {
      handoffStateRef.current = 'done'
      handoff.stop()
      setPlaying(false)
      return
    }
    const maxSeek = a.seekable.length > 0 ? a.seekable.end(a.seekable.length - 1) : 0
    if (maxSeek < pos) return
    handoffStateRef.current = 'seeking'
    a.currentTime = pos
    setCur(pos)
  }
  const toggle = () => {
    cancelHandoff()
    const a = audioRef.current
    if (!a) return
    if (a.paused) void a.play().catch(() => {})
    else a.pause()
  }
  const seekAt = (clientX: number) => {
    cancelHandoff()
    const a = audioRef.current
    const r = trackRef.current?.getBoundingClientRect()
    const total = dur || a?.duration || 0
    if (!a || !r || !total) return
    const t = Math.max(0, Math.min(1, (clientX - r.left) / r.width)) * total
    a.currentTime = t
    setCur(t)
  }
  const pct = dur ? Math.max(0, Math.min(100, (cur / dur) * 100)) : 0
  const hasSeed = typeof data.seed === 'number' && data.seed >= 0
  const modelName = data.genSpec?.model ? (data.label || data.genSpec.model) : (data.label || (edited ? '已编辑音频' : '语音'))
  const headline = (data.text || '').trim() || modelName

  return (
    <div ref={cardRef} className={`card image audio-card audio-card-v2${selected ? ' selected' : ''}${playing ? ' is-playing' : ''}`}>
      <Handle type="target" position={Position.Left} />
      <audio
        ref={audioRef} src={assetUrl(data.assetId)} preload="auto"
        onPlay={() => setPlaying(true)}
        onPause={() => { if (handoffStateRef.current === 'done') setPlaying(false) }}
        onEnded={() => { setPlaying(false); setCur(0) }}
        onTimeUpdate={e => { if (!dragging.current && handoffStateRef.current === 'done') setCur(e.currentTarget.currentTime) }}
        onLoadedMetadata={e => {
          if (Number.isFinite(e.currentTarget.duration)) setDur(e.currentTarget.duration)
          tryHandoff(e.currentTarget)
        }}
        onProgress={e => tryHandoff(e.currentTarget)}
        onCanPlay={e => tryHandoff(e.currentTarget)}
        onCanPlayThrough={e => tryHandoff(e.currentTarget)}
        onSeeked={e => {
          if (!handoff || handoffStateRef.current !== 'seeking') return
          handoffStateRef.current = 'done'
          void e.currentTarget.play().then(() => handoff.stop()).catch(() => {
            handoff.stop()
            setPlaying(false)
          })
        }}
      />
      <div className="ac-head">
        <span className="ac-title" title={headline}>
          <AudioIcon className="ac-title-ico" />
          <span className="ac-title-text">{headline}</span>
        </span>
        <span className="ac-head-right">
          {edited && <span className="audio-badge edited">已编辑</span>}
          <button
            className={`ac-info-btn nodrag nopan${infoOpen ? ' on' : ''}`} type="button" title="查看模型、种子与生成参数"
            onClick={e => { e.stopPropagation(); setInfoOpen(o => !o) }}
          >i</button>
        </span>
      </div>

      <div className="ac-center">
        <div className={`ac-viz nodrag nopan${playing ? ' playing' : ''}`} onClick={toggle} title={playing ? '暂停' : '播放'} role="button" aria-label={playing ? '暂停' : '播放'}>
          {VIZ_BARS.map((b, i) => (
            <div key={i} className={`ac-bar${b.tone ? ' ' + b.tone : ''}`} style={{ '--track-h': `${b.track}px` } as React.CSSProperties} />
          ))}
        </div>
      </div>

      <div className="ac-player nodrag nopan nowheel">
        <div className="ac-track-row">
          <button className="ac-play-btn" type="button" aria-label={playing ? '暂停' : '播放'} onClick={toggle}>
            <svg width="12" height="12" viewBox="0 0 24 24" fill="currentColor">
              {playing ? <><rect x="5" y="4" width="5" height="16" rx="1.2" /><rect x="14" y="4" width="5" height="16" rx="1.2" /></> : <polygon points="6,4 20,12 6,20" />}
            </svg>
          </button>
          <div
            ref={trackRef} className="ac-scrub-wrap" role="slider" aria-label="播放进度"
            onPointerDown={e => { dragging.current = true; e.currentTarget.setPointerCapture(e.pointerId); seekAt(e.clientX) }}
            onPointerMove={e => { if (dragging.current) seekAt(e.clientX) }}
            onPointerUp={() => { dragging.current = false }} onPointerCancel={() => { dragging.current = false }}
          >
            <div className="ac-scrub-bg">
              <div className="ac-scrub-fill" style={{ width: `${pct}%` }} />
              <div className="ac-scrub-thumb" style={{ left: `${pct}%` }} />
            </div>
          </div>
        </div>
        <div className="ac-times"><span>{fmtClock(cur)}</span><span>{fmtClock(dur)}</span></div>
      </div>

      {infoOpen && (
        <div className="ac-info-pop nodrag nopan nowheel" onClick={e => e.stopPropagation()} onDoubleClick={e => e.stopPropagation()}>
          <div className="ac-pop-head"><span>生成参数</span><span className="ac-pop-sub">{durStr}{data.sampleRate ? ` · ${Math.round(data.sampleRate / 1000)} kHz` : ''}</span></div>
          <div className="ac-pop-row"><span className="ac-pop-lbl">模型</span><span className="ac-pop-val">{modelName}</span></div>
          {hasSeed && (
            <div className="ac-pop-row">
              <span className="ac-pop-lbl">随机种子</span>
              <span className="ac-pop-seed">
                <span className="ac-pop-seedval">{data.seed}</span>
                <PopCopyBtn text={String(data.seed)} title="复制种子" copied={copiedKey === 'seed'} onCopied={() => markCopied('seed')} />
              </span>
            </div>
          )}
          {data.text && (
            <div className="ac-pop-block">
              <div className="ac-pop-block-head">
                <span className="ac-pop-lbl">语音文本</span>
                <PopCopyBtn text={data.text} title="复制语音文本" copied={copiedKey === 'text'} onCopied={() => markCopied('text')} />
              </div>
              <div className="ac-pop-text">{data.text}</div>
            </div>
          )}
          {data.voiceDesc && (
            <div className="ac-pop-block">
              <div className="ac-pop-block-head">
                <span className="ac-pop-lbl">声音描述</span>
                <PopCopyBtn text={data.voiceDesc} title="复制声音描述" copied={copiedKey === 'desc'} onCopied={() => markCopied('desc')} />
              </div>
              <div className="ac-pop-text">{data.voiceDesc}</div>
            </div>
          )}
        </div>
      )}
      <Handle type="source" position={Position.Right} />
    </div>
  )
}
