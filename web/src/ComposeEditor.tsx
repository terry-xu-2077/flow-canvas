import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { api, assetUrl, type AssetInfo } from './api'
import type { ComposeData, ComposeLayer, MaskStroke } from './types'

type Tool = 'select' | 'mask-hide' | 'mask-show'
type Point = [number, number]
type Drag =
  | { kind: 'draw'; layerId: string; strokeId: string; pointerId: number }
  | { kind: 'move' | 'rotate' | 'scale'; layerId: string; pointerId: number; start: Point; orig: ComposeLayer; moved: boolean }

const uid = () => Math.random().toString(36).slice(2, 10)
const clamp = (n: number, min: number, max: number) => Math.max(min, Math.min(n, max))

const Ico = ({ children }: { children: React.ReactNode }) => (
  <svg className="mk-ico" viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden>{children}</svg>
)
const ICONS = {
  select: <path d="M4.037 4.688a.495.495 0 0 1 .651-.651l16 6.5a.5.5 0 0 1-.063.947l-6.124 1.58a2 2 0 0 0-1.438 1.435l-1.579 6.126a.5.5 0 0 1-.947.063z" />,
  hide: <><path d="m7 21-4.3-4.3c-1-1-1-2.5 0-3.4l9.6-9.6c1-1 2.5-1 3.4 0l5.6 5.6c1 1 1 2.5 0 3.4L13 21" /><path d="M22 21H7" /><path d="m5 11 9 9" /></>,
  show: <><path d="m9.06 11.9 8.07-8.06a2.85 2.85 0 1 1 4.03 4.03l-8.06 8.08" /><path d="M7.07 14.94c-1.66 0-3 1.35-3 3.02 0 1.33-2.5 1.52-2 2.02 1.08 1.1 2.49 2.02 4 2.02 2.2 0 4-1.8 4-4.04a3.01 3.01 0 0 0-3-3.02z" /></>,
  undo: <><path d="M9 14 4 9l5-5" /><path d="M4 9h10.5a5.5 5.5 0 0 1 5.5 5.5a5.5 5.5 0 0 1-5.5 5.5H11" /></>,
  redo: <><path d="m15 14 5-5-5-5" /><path d="M20 9H9.5A5.5 5.5 0 0 0 4 14.5A5.5 5.5 0 0 0 9.5 20H13" /></>,
}

/** Convert canvas pixel coordinates into a layer's own (0..w, 0..h) pixel space. */
function canvasToLayer(pt: Point, l: ComposeLayer): Point {
  const dx = pt[0] - l.x, dy = pt[1] - l.y
  const cos = Math.cos(-l.rotation), sin = Math.sin(-l.rotation)
  return [(dx * cos - dy * sin) / l.scale + l.w / 2, (dx * sin + dy * cos) / l.scale + l.h / 2]
}

function hitLayer(pt: Point, layers: ComposeLayer[]): ComposeLayer | undefined {
  for (let i = layers.length - 1; i >= 0; i--) {
    const l = layers[i]
    if (!l.visible) continue
    const [lx, ly] = canvasToLayer(pt, l)
    if (lx >= 0 && lx <= l.w && ly >= 0 && ly <= l.h) return l
  }
  return undefined
}

function strokePath(ctx: CanvasRenderingContext2D, pts: Point[]) {
  if (!pts.length) return
  ctx.beginPath()
  ctx.moveTo(pts[0][0], pts[0][1])
  if (pts.length === 1) ctx.lineTo(pts[0][0] + 0.01, pts[0][1] + 0.01)
  else for (let i = 1; i < pts.length; i++) ctx.lineTo(pts[i][0], pts[i][1])
  ctx.stroke()
}

interface Scratch {
  layer: HTMLCanvasElement
  mask: HTMLCanvasElement
  blur: HTMLCanvasElement
}

function ensureCanvas(c: HTMLCanvasElement, w: number, h: number) {
  if (c.width !== w) c.width = w
  if (c.height !== h) c.height = h
  return c.getContext('2d')!
}

/** Composite all visible layers (bottom-to-top) with each layer's transform, opacity, mask strokes, and whole-mask blur. */
function renderComposite(
  out: CanvasRenderingContext2D,
  w: number,
  h: number,
  layers: ComposeLayer[],
  images: Map<string, HTMLImageElement>,
  scratch: Scratch,
) {
  out.clearRect(0, 0, w, h)
  const k = Math.max(w, h) / 1000
  for (const l of layers) {
    if (!l.visible || l.opacity <= 0) continue
    const img = images.get(l.assetId)
    if (!img) continue
    const hasMask = l.maskStrokes.length > 0 || !!l.maskInverted
    if (!hasMask) {
      out.save()
      out.globalAlpha = clamp(l.opacity, 0, 1)
      out.translate(l.x, l.y)
      out.rotate(l.rotation)
      out.scale(l.scale, l.scale)
      out.drawImage(img, -l.w / 2, -l.h / 2, l.w, l.h)
      out.restore()
      continue
    }

    // Draw layer image onto scratch.layer (in canvas space)
    const lctx = ensureCanvas(scratch.layer, w, h)
    lctx.clearRect(0, 0, w, h)
    lctx.save()
    lctx.translate(l.x, l.y)
    lctx.rotate(l.rotation)
    lctx.scale(l.scale, l.scale)
    lctx.drawImage(img, -l.w / 2, -l.h / 2, l.w, l.h)
    lctx.restore()

    // Build padded mask so blur never fades the outer canvas borders
    const blur = Math.max(0, l.maskBlur || 0)
    const pad = blur > 0 ? Math.ceil(blur * 2) : 0
    const mctx = ensureCanvas(scratch.mask, w + pad * 2, h + pad * 2)
    mctx.clearRect(0, 0, w + pad * 2, h + pad * 2)
    if (!l.maskInverted) {
      mctx.fillStyle = '#fff'
      mctx.fillRect(0, 0, w + pad * 2, h + pad * 2)
    }
    mctx.save()
    mctx.translate(pad + l.x, pad + l.y)
    mctx.rotate(l.rotation)
    mctx.scale(l.scale, l.scale)
    mctx.translate(-l.w / 2, -l.h / 2)
    mctx.lineCap = 'round'
    mctx.lineJoin = 'round'
    for (const s of l.maskStrokes) {
      mctx.globalCompositeOperation = s.erase ? 'destination-out' : 'source-over'
      mctx.strokeStyle = '#fff'
      mctx.lineWidth = Math.max(1, (s.size * k) / Math.max(0.05, l.scale))
      strokePath(mctx, s.pts)
    }
    mctx.restore()

    lctx.save()
    lctx.globalCompositeOperation = 'destination-in'
    if (blur > 0) {
      const bctx = ensureCanvas(scratch.blur, w, h)
      bctx.clearRect(0, 0, w, h)
      bctx.filter = `blur(${blur}px)`
      bctx.drawImage(scratch.mask, -pad, -pad)
      bctx.filter = 'none'
      lctx.drawImage(scratch.blur, 0, 0)
    } else {
      lctx.drawImage(scratch.mask, -pad, -pad)
    }
    lctx.restore()

    out.save()
    out.globalAlpha = clamp(l.opacity, 0, 1)
    out.drawImage(scratch.layer, 0, 0)
    out.restore()
  }
}

export default function ComposeEditor({ compose, inPlace, onClose, onSave }: {
  compose: ComposeData
  inPlace: boolean
  onClose: () => void
  onSave: (info: AssetInfo, data: ComposeData) => void
}) {
  const [layers, setLayers] = useState<ComposeLayer[]>(() => compose.layers.map(l => ({ ...l, maskStrokes: [...l.maskStrokes] })))
  const [sel, setSel] = useState<string>(() => compose.layers[compose.layers.length - 1]?.id ?? '')
  const [tool, setTool] = useState<Tool>('mask-hide')
  const [brushSize, setBrushSize] = useState<number>(() => {
    const v = Number(localStorage.getItem('fc_cmp_brush'))
    return v >= 2 && v <= 150 ? v : 36
  })
  const [ready, setReady] = useState(false)
  const [saving, setSaving] = useState(false)
  const [err, setErr] = useState('')
  const [view, setView] = useState<{ scale: number; x: number; y: number } | null>(null)
  const [spaceDown, setSpaceDown] = useState(false)

  const cv = useRef<HTMLCanvasElement>(null)
  const stage = useRef<HTMLDivElement>(null)
  const imgs = useRef<Map<string, HTMLImageElement>>(new Map())
  const scratch = useRef<Scratch>({
    layer: document.createElement('canvas'),
    mask: document.createElement('canvas'),
    blur: document.createElement('canvas'),
  })
  const layersRef = useRef(layers)
  layersRef.current = layers
  const drag = useRef<Drag | null>(null)
  const panning = useRef<{ pointerId: number; sx: number; sy: number; ox: number; oy: number } | null>(null)
  const undoStack = useRef<ComposeLayer[][]>([])
  const redoStack = useRef<ComposeLayer[][]>([])

  const W = compose.w, H = compose.h
  const k = Math.max(W, H) / 1000
  const active = layers.find(l => l.id === sel) ?? layers[layers.length - 1]

  const rememberBrush = (v: number) => {
    setBrushSize(v)
    localStorage.setItem('fc_cmp_brush', String(v))
  }

  const pushHistory = useCallback((snapshot: ComposeLayer[]) => {
    undoStack.current = [...undoStack.current.slice(-49), snapshot]
    redoStack.current = []
  }, [])

  const undo = useCallback(() => {
    const prev = undoStack.current.pop()
    if (!prev) return
    redoStack.current.push(layersRef.current)
    setLayers(prev)
  }, [])

  const redo = useCallback(() => {
    const next = redoStack.current.pop()
    if (!next) return
    undoStack.current.push(layersRef.current)
    setLayers(next)
  }, [])

  // Load every unique layer asset
  useEffect(() => {
    let dead = false
    const ids = Array.from(new Set(compose.layers.map(l => l.assetId)))
    Promise.all(ids.map(id => new Promise<[string, HTMLImageElement]>((res, rej) => {
      const im = new Image()
      im.onload = () => res([id, im])
      im.onerror = () => rej(new Error('图片加载失败'))
      im.src = assetUrl(id)
    }))).then(pairs => {
      if (dead) return
      imgs.current = new Map(pairs)
      setReady(true)
    }).catch(() => { if (!dead) setErr('无法加载图层图片') })
    return () => { dead = true }
  }, [compose.layers])

  const fitScale = useCallback(() => {
    const el = stage.current
    if (!el) return 0.5
    return Math.min((el.clientWidth - 48) / W, (el.clientHeight - 48) / H, 1)
  }, [W, H])

  const resetView = useCallback(() => setView({ scale: fitScale(), x: 0, y: 0 }), [fitScale])
  useEffect(() => { if (ready) resetView() }, [ready, resetView])

  useEffect(() => {
    if (!ready) return
    const ctx = cv.current?.getContext('2d')
    if (ctx) renderComposite(ctx, W, H, layers, imgs.current, scratch.current)
  }, [ready, layers, W, H])

  const scale = view?.scale ?? 1
  const offsetX = view?.x ?? 0
  const offsetY = view?.y ?? 0

  useEffect(() => {
    const el = stage.current
    if (!el) return
    const onWheel = (e: WheelEvent) => {
      e.preventDefault()
      const factor = Math.exp(-e.deltaY * 0.0012)
      const rect = el.getBoundingClientRect()
      const mx = e.clientX - (rect.left + rect.width / 2)
      const my = e.clientY - (rect.top + rect.height / 2)
      setView(v => {
        const cur = v ?? { scale: fitScale(), x: 0, y: 0 }
        const next = clamp(cur.scale * factor, 0.15, 8)
        const r = next / cur.scale
        return { scale: next, x: mx - (mx - cur.x) * r, y: my - (my - cur.y) * r }
      })
    }
    el.addEventListener('wheel', onWheel, { passive: false })
    return () => el.removeEventListener('wheel', onWheel)
  }, [fitScale])

  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.code === 'Space' && !e.repeat) {
        const t = e.target as HTMLElement | null
        if (!t || !['INPUT', 'TEXTAREA'].includes(t.tagName)) { e.preventDefault(); setSpaceDown(true) }
      }
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'z') {
        e.preventDefault()
        if (e.shiftKey) redo(); else undo()
        return
      }
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'y') { e.preventDefault(); redo(); return }
      if (e.key === 'Escape' && !saving) onClose()
    }
    const onKeyUp = (e: KeyboardEvent) => { if (e.code === 'Space') setSpaceDown(false) }
    window.addEventListener('keydown', onKeyDown)
    window.addEventListener('keyup', onKeyUp)
    return () => { window.removeEventListener('keydown', onKeyDown); window.removeEventListener('keyup', onKeyUp) }
  }, [undo, redo, onClose, saving])

  const point = (e: React.PointerEvent): Point => {
    const rect = cv.current!.getBoundingClientRect()
    return [((e.clientX - rect.left) / rect.width) * W, ((e.clientY - rect.top) / rect.height) * H]
  }

  const startPan = (e: React.PointerEvent) => {
    if (e.button !== 1 && !(e.button === 0 && spaceDown)) return false
    e.preventDefault()
    stage.current!.setPointerCapture(e.pointerId)
    panning.current = { pointerId: e.pointerId, sx: e.clientX, sy: e.clientY, ox: offsetX, oy: offsetY }
    return true
  }

  const down = (e: React.PointerEvent) => {
    if (startPan(e) || e.button !== 0 || !ready) return
    const p = point(e)
    if (tool === 'select') {
      const hit = hitLayer(p, layersRef.current)
      if (!hit) return
      setSel(hit.id)
      e.currentTarget.setPointerCapture(e.pointerId)
      drag.current = { kind: 'move', layerId: hit.id, pointerId: e.pointerId, start: p, orig: hit, moved: false }
      return
    }
    if (!active) return
    const lp = canvasToLayer(p, active)
    const strokeId = uid()
    const stroke: MaskStroke = { id: strokeId, erase: tool === 'mask-hide', size: brushSize, pts: [lp] }
    pushHistory(layersRef.current)
    setLayers(ls => ls.map(l => (l.id === active.id ? { ...l, maskStrokes: [...l.maskStrokes, stroke] } : l)))
    e.currentTarget.setPointerCapture(e.pointerId)
    drag.current = { kind: 'draw', layerId: active.id, strokeId, pointerId: e.pointerId }
  }

  const startTransform = (e: React.PointerEvent, kind: 'rotate' | 'scale', layer: ComposeLayer) => {
    e.stopPropagation()
    if (startPan(e) || e.button !== 0 || saving) return
    e.currentTarget.setPointerCapture(e.pointerId)
    drag.current = { kind: 'rotate' === kind ? 'rotate' : 'scale', layerId: layer.id, pointerId: e.pointerId, start: point(e), orig: layer, moved: false }
  }

  const move = (e: React.PointerEvent) => {
    const d = drag.current
    if (!d || d.pointerId !== e.pointerId) return
    const p = point(e)
    if (d.kind === 'draw') {
      setLayers(ls => ls.map(l => {
        if (l.id !== d.layerId) return l
        const lp = canvasToLayer(p, l)
        return { ...l, maskStrokes: l.maskStrokes.map(s => (s.id === d.strokeId ? { ...s, pts: [...s.pts, lp] } : s)) }
      }))
      return
    }
    const { orig } = d
    if (!d.moved && Math.hypot(p[0] - d.start[0], p[1] - d.start[1]) < 1.5) return
    if (!d.moved) { pushHistory(layersRef.current); d.moved = true }
    setLayers(ls => ls.map(l => {
      if (l.id !== d.layerId) return l
      if (d.kind === 'move') return { ...l, x: orig.x + (p[0] - d.start[0]), y: orig.y + (p[1] - d.start[1]) }
      if (d.kind === 'rotate') {
        const a0 = Math.atan2(d.start[1] - orig.y, d.start[0] - orig.x)
        const a1 = Math.atan2(p[1] - orig.y, p[0] - orig.x)
        return { ...l, rotation: orig.rotation + (a1 - a0) }
      }
      const d0 = Math.max(8, Math.hypot(d.start[0] - orig.x, d.start[1] - orig.y))
      const d1 = Math.max(8, Math.hypot(p[0] - orig.x, p[1] - orig.y))
      return { ...l, scale: clamp(orig.scale * (d1 / d0), 0.05, 10) }
    }))
  }

  const up = (e: React.PointerEvent) => {
    if (drag.current?.pointerId === e.pointerId) drag.current = null
  }

  const stageMove = (e: React.PointerEvent) => {
    const pan = panning.current
    if (pan && pan.pointerId === e.pointerId) {
      setView(v => (v ? { ...v, x: pan.ox + (e.clientX - pan.sx), y: pan.oy + (e.clientY - pan.sy) } : v))
      return
    }
    if (drag.current) move(e)
  }
  const stageUp = (e: React.PointerEvent) => {
    if (panning.current?.pointerId === e.pointerId) panning.current = null
    up(e)
  }

  const patchActive = (patch: Partial<ComposeLayer>, recordHistory = false) => {
    if (!active) return
    if (recordHistory) pushHistory(layersRef.current)
    setLayers(ls => ls.map(l => (l.id === active.id ? { ...l, ...patch } : l)))
  }

  const moveOrder = (id: string, delta: -1 | 1) => {
    const i = layersRef.current.findIndex(l => l.id === id)
    const j = i + delta
    if (i < 0 || j < 0 || j >= layersRef.current.length) return
    pushHistory(layersRef.current)
    setLayers(ls => {
      const next = [...ls]
      const [item] = next.splice(i, 1)
      next.splice(j, 0, item)
      return next
    })
  }

  const fitLayer = () => {
    if (!active) return
    pushHistory(layersRef.current)
    const s = Math.min(W / active.w, H / active.h)
    patchActive({ x: W / 2, y: H / 2, scale: s, rotation: 0 })
  }

  const brushCursor = useMemo(() => {
    if (tool === 'select') return undefined
    const d = clamp(Math.round(brushSize * k * scale), 6, 128)
    const r = d / 2
    const ring = tool === 'mask-hide' ? '%23ff6b6b' : '%23d7f23b'
    const svg = `<svg xmlns='http://www.w3.org/2000/svg' width='${d + 4}' height='${d + 4}' viewBox='0 0 ${d + 4} ${d + 4}'><circle cx='${r + 2}' cy='${r + 2}' r='${Math.max(1, r - 0.5)}' fill='none' stroke='%23000000aa' stroke-width='2.5'/><circle cx='${r + 2}' cy='${r + 2}' r='${Math.max(1, r - 0.5)}' fill='none' stroke='${ring}' stroke-width='1.5'/></svg>`
    return `url("data:image/svg+xml,${svg}") ${r + 2} ${r + 2}, crosshair`
  }, [tool, brushSize, k, scale])

  const save = async () => {
    if (!ready || saving) return
    setSaving(true)
    setErr('')
    try {
      const out = document.createElement('canvas')
      out.width = W; out.height = H
      renderComposite(out.getContext('2d')!, W, H, layersRef.current, imgs.current, scratch.current)
      const blob = await new Promise<Blob | null>(res => out.toBlob(res, 'image/png'))
      if (!blob) throw new Error('无法导出图片')
      const info = await api.uploadAsset(blob)
      onSave(info, { w: W, h: H, layers: layersRef.current })
    } catch (e) {
      setErr((e as Error).message || '保存失败')
      setSaving(false)
    }
  }

  return (
    <div className="mk">
      <div className="mk-bar">
        <div className="mk-tools">
          <button className={tool === 'select' ? 'on' : ''} onClick={() => setTool('select')} title="移动、缩放或旋转当前选中的图层"><Ico>{ICONS.select}</Ico>移动/变换</button>
          <button className={tool === 'mask-hide' ? 'on' : ''} onClick={() => setTool('mask-hide')} title="擦除当前图层的遮罩，隐藏涂抹区域"><Ico>{ICONS.hide}</Ico>遮罩擦除</button>
          <button className={tool === 'mask-show' ? 'on' : ''} onClick={() => setTool('mask-show')} title="用遮罩画笔恢复当前图层被隐藏的区域"><Ico>{ICONS.show}</Ico>遮罩画笔</button>
        </div>
        {tool !== 'select' && (
          <label className="mk-field" title="调整遮罩画笔大小">画笔
            <input type="range" min={2} max={150} value={brushSize} onChange={e => rememberBrush(Number(e.target.value))} />
            <span className="mk-num">{brushSize}</span>
          </label>
        )}
        {active && (
          <label className="mk-field" title="对当前图层的整张遮罩做高斯模糊，边缘自然羽化融合">遮罩模糊
            <input type="range" min={0} max={80} value={Math.round(active.maskBlur)}
                   onPointerDown={() => pushHistory(layersRef.current)}
                   onChange={e => patchActive({ maskBlur: Number(e.target.value) })} />
            <span className="mk-num">{Math.round(active.maskBlur)}</span>
          </label>
        )}
        <button onClick={undo} disabled={saving} title="撤销 Ctrl+Z"><Ico>{ICONS.undo}</Ico>撤销</button>
        <button onClick={redo} disabled={saving} title="重做 Ctrl+Shift+Z"><Ico>{ICONS.redo}</Ico>重做</button>
        <button onClick={resetView} title="滚轮缩放，按住空格拖动画面；点这里回到适应窗口">{Math.round(scale * 100)}%</button>
        <span className="mk-gap" />
        {err && <span className="mk-err">{err}</span>}
        <button onClick={onClose} disabled={saving}>取消</button>
        <button className="primary" disabled={saving || !ready} onClick={() => void save()} title={inPlace ? '更新这张图片合成卡片，保留图层和遮罩以便再次编辑' : '生成合成图片卡片，原图保留不变'}>
          {saving ? '保存中…' : inPlace ? '保存' : '保存为新卡片'}
        </button>
      </div>
      <div className="mk-main">
        <div className="mk-stage" ref={stage} onPointerDown={startPan} onPointerMove={stageMove} onPointerUp={stageUp} onPointerCancel={stageUp}
             style={{ cursor: spaceDown ? (panning.current ? 'grabbing' : 'grab') : undefined }}>
          {!ready && <span className="mk-hint">{err || '加载中…'}</span>}
          <div className="mk-wrap cmp-wrap" style={{ width: W * scale, height: H * scale, display: ready ? 'block' : 'none', left: `calc(50% + ${offsetX - (W * scale) / 2}px)`, top: `calc(50% + ${offsetY - (H * scale) / 2}px)` }}
               onPointerMove={move} onPointerUp={up} onPointerCancel={up} onLostPointerCapture={up}>
            <canvas ref={cv} width={W} height={H} className={`mk-cv tool-${tool === 'select' ? 'select' : 'pen'}`}
                    style={{ width: W * scale, height: H * scale, cursor: spaceDown ? 'inherit' : brushCursor }}
                    onPointerDown={down} />
            {tool === 'select' && active && active.visible && !spaceDown && (
              <div className="mk-selection" style={{
                left: active.x * scale,
                top: active.y * scale,
                width: Math.max(20, active.w * active.scale * scale),
                height: Math.max(20, active.h * active.scale * scale),
                transform: `translate(-50%, -50%) rotate(${active.rotation}rad)`,
              }}>
                <span className="mk-handle mk-handle-rotate" title="拖动旋转图层" onPointerDown={e => startTransform(e, 'rotate', active)} />
                {([0, 1, 2, 3] as const).map(corner => (
                  <span key={corner} className="mk-handle mk-handle-scale" title="拖动等比缩放图层" style={{
                    left: corner % 2 ? '100%' : 0,
                    top: corner >= 2 ? '100%' : 0,
                    cursor: ['nwse-resize', 'nesw-resize', 'nesw-resize', 'nwse-resize'][corner],
                  }} onPointerDown={e => startTransform(e, 'scale', active)} />
                ))}
              </div>
            )}
          </div>
        </div>
        <div className="mk-layers cmp-layers">
          <div className="mk-lh">图层（{layers.length}）· {W}×{H}</div>
          <div className="cmp-list">
            {[...layers].reverse().map((l, revIdx) => {
              const idx = layers.length - 1 - revIdx
              const hasMask = l.maskStrokes.length > 0 || !!l.maskInverted || l.maskBlur > 0
              return (
                <div key={l.id} className={`mk-layer cmp-layer${l.id === active?.id ? ' on' : ''}`} onClick={() => setSel(l.id)}>
                  <button className={`icon cmp-eye${l.visible ? '' : ' off'}`} title={l.visible ? '隐藏图层' : '显示图层'}
                          onClick={e => { e.stopPropagation(); pushHistory(layersRef.current); setLayers(ls => ls.map(x => (x.id === l.id ? { ...x, visible: !x.visible } : x))) }}>
                    {l.visible ? '👁' : '◌'}
                  </button>
                  <img className="layer-thumb" src={assetUrl(l.assetId, 96)} alt="" draggable={false} />
                  <div className="cmp-meta">
                    <span>{l.name || `图层 ${idx + 1}`}</span>
                    {hasMask && <small>{l.maskInverted ? '反相遮罩' : '遮罩'}{l.maskBlur > 0 ? ` · 模糊 ${Math.round(l.maskBlur)}` : ''}</small>}
                  </div>
                  <div className="cmp-ord">
                    <button className="icon" disabled={idx === layers.length - 1} title="上移一层" onClick={e => { e.stopPropagation(); moveOrder(l.id, 1) }}>↑</button>
                    <button className="icon" disabled={idx === 0} title="下移一层" onClick={e => { e.stopPropagation(); moveOrder(l.id, -1) }}>↓</button>
                  </div>
                </div>
              )
            })}
          </div>
          {active && (
            <div className="cmp-props">
              <label className="cmp-prop">
                <span>不透明度<b>{Math.round(active.opacity * 100)}%</b></span>
                <input type="range" min={0} max={100} value={Math.round(active.opacity * 100)}
                       onPointerDown={() => pushHistory(layersRef.current)}
                       onChange={e => patchActive({ opacity: Number(e.target.value) / 100 })} />
              </label>
              <label className="cmp-prop">
                <span>遮罩模糊<b>{Math.round(active.maskBlur)} px</b></span>
                <input type="range" min={0} max={80} value={Math.round(active.maskBlur)}
                       onPointerDown={() => pushHistory(layersRef.current)}
                       onChange={e => patchActive({ maskBlur: Number(e.target.value) })} />
              </label>
              <div className="cmp-actions">
                <button onClick={() => patchActive({ maskInverted: !active.maskInverted }, true)} title="反相遮罩：默认全部隐藏，用「遮罩画笔」涂出可见部分">
                  {active.maskInverted ? '正相遮罩' : '反相遮罩'}
                </button>
                <button onClick={() => patchActive({ maskStrokes: [], maskInverted: false, maskBlur: 0 }, true)} title="清除当前图层的全部遮罩与模糊">
                  重置遮罩
                </button>
                <button onClick={fitLayer} title="将当前图层居中并适应画布">
                  居中适应
                </button>
              </div>
            </div>
          )}
        </div>
      </div>
    </div>
  )
}
