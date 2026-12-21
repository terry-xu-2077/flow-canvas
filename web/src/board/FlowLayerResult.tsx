import { useLayoutEffect, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import { Handle, NodeResizer, Position } from '@xyflow/react'
import { assetUrl, downloadUrl, type ResultFile } from '../api'
import { useCanvas } from '../CanvasContext'
import { DownloadIcon, LayersIcon } from '../icons'
import type { ImageData } from '../types'
import { flowLayerBackground } from './flowLayers'

function VisibilityIcon({ visible }: { visible: boolean }) {
  return <svg className="ico" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.7" strokeLinecap="round" aria-hidden="true">
    <path d="M2 12s3.5-6 10-6 10 6 10 6-3.5 6-10 6S2 12 2 12Z" />
    <circle cx="12" cy="12" r="2.5" />
    {!visible && <path d="m3 3 18 18" />}
  </svg>
}

export function FlowLayerResult({ id, data, layers, selected }: {
  id: string; data: ImageData; layers: ResultFile[]; selected: boolean
}) {
  const canvas = useCanvas()
  const [open, setOpen] = useState(false)
  const cardRef = useRef<HTMLDivElement>(null)
  const panelRef = useRef<HTMLDivElement>(null)
  const buttonRef = useRef<HTMLButtonElement>(null)
  const hidden = data.hiddenResultLayers ?? []
  const backgroundEnabled = data.resultBackgroundEnabled ?? false
  const backgroundColor = data.resultBackgroundColor ?? '#ffffff'
  const panelId = `result-layers-${id}`
  const orderedLayers = layers.map((layer, index) => ({ layer, index, visible: !hidden.includes(index) }))

  useLayoutEffect(() => {
    if (!open) return
    const card = cardRef.current, panel = panelRef.current
    if (!card || !panel) return
    let frame = 0
    const position = () => {
      const rect = card.getBoundingClientRect()
      const rightmost = window.innerWidth - panel.offsetWidth - 8
      panel.style.left = `${Math.max(8, Math.min(rect.right + 10, rightmost))}px`
      panel.style.top = `${Math.max(8, Math.min(rect.bottom - panel.offsetHeight, window.innerHeight - panel.offsetHeight - 8))}px`
      frame = requestAnimationFrame(position)
    }
    const outside = (event: PointerEvent) => {
      const target = event.target
      if (target instanceof Node && !panel.contains(target) && !buttonRef.current?.contains(target)) setOpen(false)
    }
    const escape = (event: KeyboardEvent) => {
      if (event.key !== 'Escape') return
      event.stopPropagation()
      setOpen(false)
      buttonRef.current?.focus()
    }
    position()
    panel.focus({ preventScroll: true })
    document.addEventListener('pointerdown', outside, true)
    document.addEventListener('keydown', escape, true)
    return () => {
      cancelAnimationFrame(frame)
      document.removeEventListener('pointerdown', outside, true)
      document.removeEventListener('keydown', escape, true)
    }
  }, [open])

  return (
    <>
      <NodeResizer minWidth={120} keepAspectRatio isVisible={selected} lineClassName="rz-line" handleClassName="rz-handle" />
      <div className={`card image flow-layer-result${selected ? ' selected' : ''}`} ref={cardRef}>
        <Handle type="target" position={Position.Left} />
        <div className="flow-layer-stack" role="img" aria-label="合成图层预览"
             style={{ background: flowLayerBackground(data) }}
             onDoubleClick={() => { if (!hidden.length && data.assetId) canvas.preview(data.assetId) }}>
          {orderedLayers.map(({ layer, index, visible }) => (
            <img key={index} src={assetUrl(layer.id, 1280)} alt="" draggable={false}
                 style={{ width: `${100 * (layer.w ?? data.w) / data.w}%`,
                   height: `${100 * (layer.h ?? data.h) / data.h}%`, visibility: visible ? undefined : 'hidden' }} />
          ))}
        </div>
        <button ref={buttonRef} className="icon flow-layer-toggle nodrag nopan" title="图层" aria-label="图层"
                aria-expanded={open} aria-controls={open ? panelId : undefined}
                onClick={event => { event.stopPropagation(); setOpen(value => !value) }}>
          <LayersIcon />
        </button>
        {data.assetId && <Handle type="source" position={Position.Right} />}
      </div>
      {open && createPortal(
        <div id={panelId} className="flow-layer-panel nodrag nopan nowheel" ref={panelRef}
             role="dialog" aria-label="图层" tabIndex={-1}
             onPointerDown={event => event.stopPropagation()} onClick={event => event.stopPropagation()}
             onKeyDown={event => event.stopPropagation()}>
          <header>
            <strong>图层</strong>
            <div className="flow-layer-background" role="group" aria-label="预览背景色">
              <label>
                <input type="checkbox" role="switch" checked={backgroundEnabled}
                       onChange={event => canvas.patchNode(id, { resultBackgroundEnabled: event.currentTarget.checked })} />
                <span className="flow-layer-background-switch" aria-hidden="true" />
                背景色
              </label>
              <input type="color" value={backgroundColor} aria-label="选择背景色" title="选择背景色"
                     onChange={event => canvas.patchNode(id, { resultBackgroundColor: event.currentTarget.value })} />
            </div>
            <button className="icon" aria-label="关闭图层面板"
                    onClick={() => { setOpen(false); buttonRef.current?.focus() }}>×</button>
          </header>
          <ul>
            {orderedLayers.reverse().map(({ layer, index, visible }) => (
              <li key={index} className={visible ? '' : 'off'}>
                <button className="icon flow-layer-eye" title={visible ? '隐藏图层' : '显示图层'}
                        aria-label={layer.label} aria-pressed={visible}
                        onClick={() => canvas.patchNode(id, {
                          hiddenResultLayers: visible ? [...hidden, index] : hidden.filter(value => value !== index),
                        })}>
                  <VisibilityIcon visible={visible} />
                </button>
                <img src={assetUrl(layer.id, 96)} alt="" draggable={false} />
                <span>{layer.label}</span>
                <a href={downloadUrl(layer.id, layer.label)} aria-label={`下载${layer.label}`} title="下载图层"><DownloadIcon /></a>
              </li>
            ))}
          </ul>
        </div>, document.body,
      )}
    </>
  )
}
