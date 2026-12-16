import { memo, useEffect, useLayoutEffect, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import { Handle, NodeResizer, Position, type NodeProps } from '@xyflow/react'
import { api, assetUrl, downloadUrl, type AudioModelInfo, type AudioModelParam } from './api'
import { useCanvas } from './CanvasContext'
import { AudioIcon, ExpandIcon, RetryIcon, SparkleIcon, WaveIcon } from './icons'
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
      max_tokens: 900,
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
      { key: 'max_tokens', label: '最大生成长度', type: 'number', default: 900, min: 50, max: 1500, step: 1 },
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
      text_chunk_mode: 'endline',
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
        default: 'endline',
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
        <span className="caret">{open ? '▴' : '▾'}</span>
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
  const count = Math.max(1, Math.min(4, data.count || 1))
  const summary = `${seed < 0 ? '随机种子' : `种子 ${seed}`} · ${count} 条`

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
        <span className="agen-stream-label">边生成边试听</span>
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
          {summary} <span className="caret">▾</span>
        </button>
        <AudioModelMenu models={models} value={model} active={!!selected} onPick={key => patch({ model: key })} onOpen={() => { setOpen(false); refresh(true) }} />
        <button className="primary" disabled={!canRun || canvas.submitting.has(id)} onClick={() => canvas.generateAudio(id)}>
          <SparkleIcon className="ico-spark" />{canvas.submitting.has(id) ? '提交中…' : '生成'}
        </button>
      </div>

      {open && (
        <div className={`pop apop nodrag nowheel nopan${popUp !== null ? ' up' : ''}`} ref={popRef}
             style={popUp !== null ? { top: 'auto', bottom: popUp } : undefined}>
          <div className="pop-title">音频参数 · {model?.name}</div>

          <div className="adv-section">
            <div className="adv-header">
              <button className={`adv-toggle${advOpen ? ' open' : ''}`} onClick={() => setAdvOpen(v => !v)}>
                <span>{advOpen ? '▾' : '▸'} 进阶参数</span>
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

          <div className="pop-label">一次生成</div>
          <div className="seg">
            {[1, 2, 3, 4].map(n => (
              <button key={n} className={n === count ? 'on' : ''} onClick={() => patch({ count: n })}>{n} 条</button>
            ))}
          </div>
        </div>
      )}

      {(data.notice || loadErr || (model && !model.installed) || visibleJobs.length > 0) && (
        <div className="status-out nodrag nowheel">
          {data.notice && <div className="hint warn">{data.notice}</div>}
          {loadErr && <div className="hint warn">无法连接音频服务：{loadErr}</div>}
          {model && !model.installed && <div className="hint warn">未找到本地模型 {model.name}（请检查 C:\Users\ORICO\.yovoice\models）</div>}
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

/** Plays live incoming PCM16 chunks over Web Audio while an audio job with streamPreview is running. */
function useLivePcmPreview(jobId: string | undefined, enabled: boolean) {
  const [muted, setMuted] = useState(false)
  const mutedRef = useRef(false)
  mutedRef.current = muted

  useEffect(() => {
    if (!enabled || !jobId) return
    let closed = false
    let ctx: AudioContext | null = null
    let nextTime = 0
    const es = new EventSource(`/api/audio/jobs/${encodeURIComponent(jobId)}/stream`)

    const ensureCtx = (sr: number) => {
      if (!ctx) {
        const AC = window.AudioContext || (window as unknown as { webkitAudioContext: typeof AudioContext }).webkitAudioContext
        ctx = new AC({ sampleRate: sr || 24000 })
        nextTime = ctx.currentTime + 0.04
      }
      if (ctx.state === 'suspended') void ctx.resume()
      return ctx
    }

    es.addEventListener('chunk', (ev: MessageEvent) => {
      if (closed || mutedRef.current) return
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
        const ac = ensureCtx(sr)
        const buf = ac.createBuffer(ch, frames, sr)
        for (let c = 0; c < ch; c++) {
          const out = buf.getChannelData(c)
          for (let i = 0; i < frames; i++) out[i] = pcm16[i * ch + c] / 32768
        }
        const src = ac.createBufferSource()
        src.buffer = buf
        src.connect(ac.destination)
        const startAt = Math.max(ac.currentTime + 0.01, nextTime)
        src.start(startAt)
        nextTime = startAt + buf.duration
      } catch { /* ignore malformed chunk */ }
    })

    es.addEventListener('done', () => { es.close() })
    es.addEventListener('error', () => { es.close() })

    return () => {
      closed = true
      es.close()
      if (ctx) void ctx.close().catch(() => {})
    }
  }, [jobId, enabled])

  return { muted, toggleMute: () => setMuted(m => !m) }
}

export const AudioNode = memo(function AudioNode({ id, data, selected }: NodeProps<AudioNodeType>) {
  const canvas = useCanvas()
  const streamActive = !!(data.pending && data.streamPreview && data.status === 'running')
  const { muted, toggleMute } = useLivePcmPreview(data.jobId, streamActive)

  if (data.pending) {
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
                  <button className="dl nodrag" onClick={e => { e.stopPropagation(); toggleMute() }}>
                    {muted ? '取消静音' : '试听中 · 静音'}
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

  const durStr = fmtAudioDuration(data.duration)
  const edited = !!data.audioEdit

  return (
    <>
    <NodeResizer minWidth={300} minHeight={140} isVisible={selected} lineClassName="rz-line" handleClassName="rz-handle" />
    <div className={`card image audio-card${selected ? ' selected' : ''}`}>
      <Handle type="target" position={Position.Left} />
      <div className="audio-card-head">
        <span className="audio-title">
          <AudioIcon className="ico-image" />
          <span>{data.label || (edited ? '已编辑音频' : '语音')}</span>
          {edited && <span className="audio-badge edited">已编辑</span>}
        </span>
        <span className="audio-badges">
          {durStr && <span className="audio-badge">{durStr}</span>}
          {typeof data.seed === 'number' && data.seed >= 0 && (
            <span className="audio-badge" title="本次实际使用的随机种子">种子 {data.seed}</span>
          )}
        </span>
      </div>

      {data.text && <div className="audio-snippet" title={data.text}>{data.text}</div>}

      <audio className="nodrag nowheel nopan audio-el" src={assetUrl(data.assetId)} controls preload="metadata" />

      <div className="audio-foot nodrag nopan">
        <button className="dl nodrag nopan primary-lite" onClick={() => canvas.editAudio(id)} title="打开配音变速变调工作台（PR 时间重映射）">
          <WaveIcon /> {edited ? '再次编辑' : '编辑音频'}
        </button>
        {data.genSpec && (
          <button className="dl nodrag nopan" onClick={() => canvas.recreateFrom(id)} title="在附近新建一张相同参数的音频生成卡片">生成同款</button>
        )}
        <a className="dl nodrag nopan" href={downloadUrl(data.assetId)} title="下载音频">下载</a>
      </div>
      <Handle type="source" position={Position.Right} />
    </div>
    </>
  )
})
