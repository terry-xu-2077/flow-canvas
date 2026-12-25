import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import {
  Background, BackgroundVariant, getBezierPath, Position, ControlButton, Controls, MiniMap, Panel, ReactFlow, ReactFlowProvider, SelectionMode, ViewportPortal,
  addEdge, useEdgesState, useNodesState, useReactFlow, useViewport,
  type Connection, type Edge, type EdgeChange, type NodeChange,
} from '@xyflow/react'
import '@xyflow/react/dist/style.css'
import { api, assetUrl, downloadUrl, getTabClientId, type JobInfo, type LibraryItem, type ModelInfo, type UpscaleInfo, type UpscaleOption } from './api'
import { CanvasContext } from './CanvasContext'
import {
  canWriteSystemImageClipboard, clipNonceFromHtml, copyAssetImage, copyPlainText, imageFromHtml, isClipHelpDismissed,
  markCopiedSystem, markCopiedText, recallCopiedClip, rememberCopied, type CopiedEdge, type CopiedImage, type CopiedNode,
} from './clipboard'
import { AudioIcon, BananaIcon, BrandMark, CollectionIcon, CopyIcon, DownloadIcon, ImageIcon, LayersIcon, LockIcon, MarkIcon, SparkleIcon, TrashIcon, UnlockIcon, VideoIcon, WaveIcon, WhiteboardIcon } from './icons'
import MarkupEditor from './MarkupEditor'
import ComposeEditor from './ComposeEditor'
import AudioEditor, { type AudioEditorSaveResult } from './AudioEditor'
import { FALLBACK_AUDIO_MODELS } from './AudioNodes'
import { nodeTypes } from './nodes'
import { pickQuality } from './quality'
import { edgeTypes } from './DeletableEdge'
import UsageBadge from './UsageBadge'
import CloudBadge from './CloudBadge'
import { UserMenu } from './UserMenu'
import { Library } from './Library'
import { ContextMenu, type ContextMenuItem } from './board/ContextMenu'
import { ClipboardHelpModal } from './board/ClipboardHelpModal'
import { LayersPanel } from './board/LayersPanel'
import { flowResultLayers, snapshotFlowLayers } from './board/flowLayers'
import {
  edgeBase, FINAL, findFree, GEN_EST_HEIGHT, type Guides, imgHeight, MAX_CARD_WIDTH, NO_GUIDES,
  nodeBox, ratioSize, RESULT_WIDTH, resultHeight, resultWidth, SIZE_LONG, snapToNodes, uid, videoRatio,
} from './board/geometry'
import { collectRefs, numberedRefs, prepareRefs, serialize } from './board/refs'
import {
  AGEN_HEIGHT, AGEN_WIDTH, AUDIO_HEIGHT, AUDIO_WIDTH, GEN_HEIGHT, GEN_WIDTH, IMAGE_WIDTH, REFSET_WIDTH, VIDEO_WIDTH,
  type AGenNodeType, type AudioEditData, type AudioGenSpec, type AudioNodeType,
  type VGenNodeType, type VideoNodeType, type CanvasActions, type RefsetNodeType, type Slot, type CanvasNode, type GenNodeType, type ImageNodeType, type JobState, type Markup, type ComposeData, type ComposeLayer, type ImageGenSpec, type VideoGenSpec, type UpscaleSpec,
} from './types'

const WHITEBOARD_W = 1280
const WHITEBOARD_H = 720
const WHITEBOARD_CARD_W = 320

let blankWhiteboardPromise: Promise<{ id: string; w: number; h: number }> | null = null
function ensureBlankWhiteboard() {
  if (!blankWhiteboardPromise) {
    blankWhiteboardPromise = (async () => {
      const c = document.createElement('canvas')
      c.width = WHITEBOARD_W
      c.height = WHITEBOARD_H
      const ctx = c.getContext('2d')!
      ctx.fillStyle = '#ffffff'
      ctx.fillRect(0, 0, WHITEBOARD_W, WHITEBOARD_H)
      const blob = await new Promise<Blob>((ok, no) =>
        c.toBlob(b => (b ? ok(b) : no(new Error('创建白板失败'))), 'image/png'),
      )
      const info = await api.uploadAsset(blob)
      return { id: info.id, w: info.w, h: info.h }
    })().catch(e => {
      blankWhiteboardPromise = null
      throw e
    })
  }
  return blankWhiteboardPromise
}

type ContextMenuState =
  | { kind: 'pane'; x: number; y: number; flowPos: { x: number; y: number } }
  | { kind: 'node'; x: number; y: number; nodeId: string }
  | { kind: 'selection'; x: number; y: number }

const VP_KEY = (id: string) => `fc_vp_${id}`
function loadLocalViewport(id: string): { x: number; y: number; zoom: number } | null {
  try {
    const raw = localStorage.getItem(VP_KEY(id))
    if (!raw) return null
    const v = JSON.parse(raw)
    if (v && typeof v.x === 'number' && typeof v.y === 'number' && typeof v.zoom === 'number') return v
  } catch { /* ignore */ }
  return null
}
function saveLocalViewport(id: string, vp: { x: number; y: number; zoom: number }) {
  try { localStorage.setItem(VP_KEY(id), JSON.stringify(vp)) } catch { /* ignore */ }
}
function hydrateNodes(raw: unknown[]): CanvasNode[] {
  return (raw as CanvasNode[]).map(n => {
    const width = n.width ?? (n.type === 'image' ? IMAGE_WIDTH : n.type === 'video' ? VIDEO_WIDTH : n.type === 'audio' ? AUDIO_WIDTH : n.type === 'agen' ? AGEN_WIDTH : n.type === 'refset' ? REFSET_WIDTH : GEN_WIDTH)
    const height = n.height ?? (n.type === 'image' || n.type === 'video' ? Math.round((width * n.data.h) / n.data.w) : n.type === 'audio' ? AUDIO_HEIGHT : n.type === 'agen' ? AGEN_HEIGHT : n.type === 'refset' ? 220 : GEN_HEIGHT)
    if (n.type === 'audio' && (height === 180 || height === 250)) return { ...n, width, height: AUDIO_HEIGHT } as CanvasNode
    if (n.type === 'image' && width > 1000 && n.data.w && n.data.h) {
      return { ...n, width: MAX_CARD_WIDTH, height: Math.round((MAX_CARD_WIDTH * n.data.h) / n.data.w) } as CanvasNode
    }
    return { ...n, width, height } as CanvasNode
  })
}
export type SessionLockMode = 'loading' | 'writer' | 'readonly' | 'available' | 'lost'

interface BoardProps {
  boardId: string
  onBack: () => void
  lockMode: SessionLockMode
  holderIp: string
  serverRev: number | null
  dirtyCheckRef: React.MutableRefObject<(() => boolean) | null>
  onTakeover: (force: boolean) => Promise<boolean>
  onLockLost: () => void
  onRefreshLock: () => Promise<void>
}

function BoardInner({ boardId, onBack, lockMode, holderIp, serverRev, dirtyCheckRef, onTakeover, onLockLost, onRefreshLock }: BoardProps) {
  const rf = useReactFlow()
  const [nodes, setNodes, onNodesChange] = useNodesState<CanvasNode>([])
  const [edges, setEdges, onEdgesChange] = useEdgesState<Edge>([])
  const [models, setModels] = useState<ModelInfo[]>([])
  const modelsRef = useRef<ModelInfo[]>([])
  const submittingRef = useRef<Set<string>>(new Set())   // cards whose 生成 request is still on its way
  const [submitting, setSubmitting] = useState<ReadonlySet<string>>(new Set())
  modelsRef.current = models
  const [maxCount, setMaxCount] = useState(4)
  const [upscale, setUpscale] = useState<UpscaleInfo>({ enabled: false, options: [] })
  const [modelError, setModelError] = useState('')
  const [name, setName] = useState('')
  const [loaded, setLoaded] = useState(false)
  const [loadError, setLoadError] = useState('')
  const [saveState, setSaveState] = useState<'saved' | 'saving' | 'error' | 'conflict'>('saved')
  const [previewId, setPreviewId] = useState<string | null>(null)
  const [clipHelpOpen, setClipHelpOpen] = useState(false)
  const [audioEditId, setAudioEditId] = useState<string | null>(null)
  const [busyUploads, setBusyUploads] = useState(0)
  const [layersOpen, setLayersOpen] = useState(false)
  const [libOpen, setLibOpen] = useState(false)
  const closeLib = useCallback(() => setLibOpen(false), [])
  const [toast, setToast] = useState<{ text: string; err?: boolean; n: number } | null>(null)
  const showToast = useCallback((text: string, err = false) => setToast(t => ({ text, err, n: (t?.n ?? 0) + 1 })), [])
  useEffect(() => {
    if (!toast) return
    const t = setTimeout(() => setToast(null), 2200)
    return () => clearTimeout(t)
  }, [toast])
  const [dropMenu, setDropMenu] = useState<{ files: File[]; at?: { x: number; y: number }; x: number; y: number } | null>(null)
  const [ctxMenu, setCtxMenu] = useState<ContextMenuState | null>(null)
  const rightDown = useRef<{ x: number; y: number } | null>(null)
  const uploadAtRef = useRef<{ x: number; y: number } | undefined>(undefined)
  const [snapOn, setSnapOn] = useState(() => localStorage.getItem('fc_snap') === '1')
  const [guides, setGuides] = useState<Guides>(NO_GUIDES)
  const nodesRef = useRef<CanvasNode[]>([])
  const edgesRef = useRef<Edge[]>([])
  const viewportRef = useRef<{ x: number; y: number; zoom: number }>({ x: 0, y: 0, zoom: 1 })
  const lastSaved = useRef('')
  const boardRev = useRef<number | 'conflict' | null>(null)   // the revision this tab last loaded / saved
  const lockModeRef = useRef(lockMode)
  lockModeRef.current = lockMode
  const [conflictSaving, setConflictSaving] = useState(false)
  const readOnly = lockMode !== 'writer'
  const readOnlyRef = useRef(readOnly)
  readOnlyRef.current = readOnly
  useEffect(() => { if (readOnly) setLibOpen(false) }, [readOnly])
  const dragging = useRef(false)   // no autosave (serialising the whole board) while a node is being dragged
  const saveChain = useRef<Promise<void>>(Promise.resolve())
  const savingCountRef = useRef(0) // in-flight saves; suppresses false heartbeat rev-mismatch conflicts
  const fileInput = useRef<HTMLInputElement>(null)
  nodesRef.current = nodes
  edgesRef.current = edges

  const applyServerBoard = useCallback((b: { name: string; data: any; rev?: number }, restoreViewport: boolean) => {
    const d = b.data || {}
    const loadedNodes = hydrateNodes(d.nodes || [])
    const loadedEdges = (d.edges || []) as Edge[]
    setName(b.name)
    boardRev.current = typeof b.rev === 'number' ? b.rev : null
    setNodes(loadedNodes)
    setEdges(loadedEdges.map(e => ({ ...edgeBase, ...e })))
    if (restoreViewport) {
      const vp = loadLocalViewport(boardId) ?? d.viewport
      if (vp) { viewportRef.current = vp; rf.setViewport(vp) }
    }
    lastSaved.current = JSON.stringify(serialize(loadedNodes, loadedEdges))
  }, [boardId, rf, setEdges, setNodes])

  // ---- load board + models
  const loadModels = useCallback(() => {
    api.models().then(r => { setModels(r.models); setMaxCount(r.max_count); if (r.upscale) setUpscale(r.upscale); setModelError('') })
      .catch(e => setModelError(String(e.message || e)))
  }, [])
  useEffect(() => { loadModels() }, [loadModels])
  useEffect(() => {
    let dead = false
    api.getBoard(boardId).then(b => {
      if (dead) return
      applyServerBoard(b, true)
      setLoaded(true)
    }).catch(e => { if (!dead) setLoadError(String(e.message || e)) })
    return () => { dead = true }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [boardId])

  // Let App's user-level heartbeat check whether this board has unsaved local edits before dropping write mode.
  useEffect(() => {
    dirtyCheckRef.current = () => !!lastSaved.current && JSON.stringify(serialize(nodesRef.current, edgesRef.current)) !== lastSaved.current
    return () => { dirtyCheckRef.current = null }
  }, [dirtyCheckRef])

  const backupLocalBoard = useCallback(() => {
    try {
      const payload = serialize(nodesRef.current, edgesRef.current)
      localStorage.setItem(`fc_backup_${boardId}`, JSON.stringify({ name, savedAt: Date.now(), data: payload }))
    } catch { /* ignore */ }
  }, [boardId, name])

  useEffect(() => {
    if (lockMode === 'lost') {
      backupLocalBoard()
      boardRev.current = 'conflict'
      setSaveState('conflict')
    }
  }, [lockMode, backupLocalBoard])

  // ---- autosave (debounced; skips when nothing meaningful changed; only the user lock holder writes)
  const saveNow = useCallback((keepalive = false) => {
    savingCountRef.current += 1
    saveChain.current = saveChain.current.then(async () => {
      if (lockModeRef.current !== 'writer' || boardRev.current === 'conflict' || !lastSaved.current) return
      const payload = serialize(nodesRef.current, edgesRef.current)
      const text = JSON.stringify(payload)
      if (text === lastSaved.current) return
      setSaveState('saving')
      try {
        const res = await api.saveBoard(boardId, payload, boardRev.current ?? undefined, keepalive)
        if (typeof res.rev === 'number') {
          boardRev.current = res.rev
          try {
            const ch = typeof BroadcastChannel !== 'undefined' ? new BroadcastChannel('fc_board_sync') : null
            if (ch) { ch.postMessage({ boardId, rev: res.rev, tabId: getTabClientId() }); ch.close() }
          } catch { /* ignore */ }
        }
        lastSaved.current = text
        setSaveState('saved')
        if (res.merged && !keepalive) {
          try {
            const fresh = await api.getBoard(boardId)
            applyServerBoard(fresh, false)
          } catch { /* next heartbeat will sync */ }
        }
      } catch (e) {
        if ((e as { status?: number }).status === 409) {
          // Same-IP multi-tab editing shares lock ownership: pull latest revision instead of locking out this tab.
          try {
            const lock = await api.userLock('heartbeat', boardId)
            if (lock.owner) {
              const fresh = await api.getBoard(boardId)
              applyServerBoard(fresh, false)
              setSaveState('saved')
              return
            }
          } catch { /* fall through to conflict handling */ }
          backupLocalBoard()
          boardRev.current = 'conflict'
          setSaveState('conflict')
          onLockLost()
        } else setSaveState('error')
      }
    }).finally(() => {
      savingCountRef.current = Math.max(0, savingCountRef.current - 1)
    })
    return saveChain.current
  }, [boardId, backupLocalBoard, applyServerBoard, onLockLost])

  // Instant cross-tab sync within the same browser: when another tab saves this board, pull latest immediately.
  useEffect(() => {
    if (!loaded || typeof BroadcastChannel === 'undefined') return
    const ch = new BroadcastChannel('fc_board_sync')
    const selfId = getTabClientId()
    let dead = false
    ch.onmessage = (ev) => {
      const msg = ev.data as { boardId?: string; rev?: number; tabId?: string } | null
      if (!msg || msg.boardId !== boardId || msg.tabId === selfId) return
      if (dragging.current || savingCountRef.current > 0) return
      const curRev = typeof boardRev.current === 'number' ? boardRev.current : -1
      if (curRev < 0 || (typeof msg.rev === 'number' && msg.rev <= curRev)) return
      api.getBoard(boardId).then(fresh => {
        if (!dead && !dragging.current) applyServerBoard(fresh, false)
      }).catch(() => {})
    }
    return () => { dead = true; ch.close() }
  }, [loaded, boardId, applyServerBoard])

  // Auto-sync latest board content whenever App's heartbeat reports a newer revision.
  useEffect(() => {
    if (!loaded || serverRev === null) return
    const curRev = typeof boardRev.current === 'number' ? boardRev.current : -1
    if (curRev < 0 || serverRev <= curRev) return
    if (lockMode === 'readonly' || lockMode === 'available') {
      let dead = false
      api.getBoard(boardId).then(fresh => { if (!dead) applyServerBoard(fresh, false) }).catch(() => {})
      return () => { dead = true }
    }
    if (lockMode === 'writer') {
      // Ignore heartbeat rev bumps while dragging or while our own save is in flight.
      if (dragging.current || savingCountRef.current > 0) return
      const dirty = !!lastSaved.current && JSON.stringify(serialize(nodesRef.current, edgesRef.current)) !== lastSaved.current
      if (dirty) {
        // Still the lock owner: let saveNow() attempt a server-side merge with Agent edits (or pull latest if same-IP tab edited).
        void saveNow()
      } else {
        let dead = false
        api.getBoard(boardId).then(fresh => { if (!dead && !dragging.current) applyServerBoard(fresh, false) }).catch(() => {})
        return () => { dead = true }
      }
    }
  }, [loaded, serverRev, lockMode, boardId, applyServerBoard, saveNow])
  useEffect(() => {
    if (!loaded || readOnly) return
    const t = setTimeout(() => { if (!dragging.current) void saveNow() }, 800)
    return () => clearTimeout(t)
  }, [nodes, edges, loaded, readOnly, saveNow])
  // Leaving the board flushes pending edits (the user-level lock itself stays held while browsing other boards).
  useEffect(() => () => { if (lockModeRef.current === 'writer') void saveNow(true) }, [saveNow])
  useEffect(() => {
    const flush = () => { if (lockModeRef.current === 'writer') void saveNow(true) }
    window.addEventListener('pagehide', flush)
    return () => window.removeEventListener('pagehide', flush)
  }, [saveNow])

  const acquireOrTakeover = useCallback(async (force: boolean) => {
    try {
      const ok = await onTakeover(force)
      if (!ok) {
        if (!force) showToast('其他窗口刚刚获取了编辑权', true)
        return
      }
      const fresh = await api.getBoard(boardId)
      applyServerBoard(fresh, false)
      setSaveState('saved')
      showToast(force ? '已接管编辑权' : '已进入编辑模式')
    } catch (e) {
      showToast(`获取编辑权失败：${(e as Error).message}`, true)
    }
  }, [boardId, onTakeover, applyServerBoard, showToast])

  const saveConflictAsCopy = useCallback(async () => {
    setConflictSaving(true)
    try {
      const d = new Date()
      const stamp = `${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')} ${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}`
      const copyName = `${(name.trim() || '画板').slice(0, 60)} (副本 ${stamp})`
      const created = await api.createBoard(copyName, true)
      const payload = serialize(nodesRef.current, edgesRef.current)
      await api.saveBoard(created.id, payload, 0, false, true)
      try { localStorage.removeItem(`fc_backup_${boardId}`) } catch { /* ignore */ }
      location.hash = `#/b/${created.id}`
    } catch (e) {
      showToast(`另存为失败：${(e as Error).message}`, true)
      setConflictSaving(false)
    }
  }, [boardId, name, showToast])

  const refreshAfterConflict = useCallback(async () => {
    setConflictSaving(true)
    try {
      const [fresh] = await Promise.all([api.getBoard(boardId), onRefreshLock()])
      applyServerBoard(fresh, false)
      setSaveState('saved')
      showToast('已刷新为服务器最新版本')
    } catch (e) {
      showToast(`刷新失败：${(e as Error).message}`, true)
    } finally {
      setConflictSaving(false)
    }
  }, [boardId, onRefreshLock, applyServerBoard, showToast])

  // Settings the admin switched off in config.json (model / resolution / count) are replaced by valid ones.
  useEffect(() => {
    if (!loaded || !models.length || readOnly) return
    setNodes(ns => {
      let changed = false
      const next = ns.map(n => {
        if (n.type !== 'gen') return n
        const d = (n as GenNodeType).data
        const m = models.find(x => x.key === d.model) ?? models.find(x => x.legacy === d.model || (d.model === 'gpt-image' && x.provider === 'chatgpt')) ?? models[0]
        const ratio = m.ratios.includes(d.ratio) ? d.ratio : (m.ratios.includes('16:9') ? '16:9' : m.ratios[0])
        const size = m.sizes.includes(d.size) ? d.size : m.sizes[0]
        const count = Math.min(Math.max(1, d.count || 1), maxCount)
        if (m.key === d.model && ratio === d.ratio && size === d.size && count === d.count) return n
        changed = true
        return { ...n, data: { ...d, model: m.key, ratio, size, count } } as CanvasNode
      })
      return changed ? next : ns
    })
  }, [loaded, models, maxCount, setNodes])

  // Remember the numbering of every reference connected to a card (new ones get the next free number).
  // Dragging only changes node positions, never `data` objects or the edge list, so those frames are skipped cheaply.
  const refSeen = useRef<{ edges: Edge[]; data: Map<string, unknown> }>({ edges: [], data: new Map() })
  useEffect(() => {
    if (!loaded) return
    const seen = refSeen.current
    const unchanged = seen.edges === edges && seen.data.size === nodes.length && nodes.every(n => seen.data.get(n.id) === n.data)
    if (unchanged) return
    refSeen.current = { edges, data: new Map(nodes.map(n => [n.id, n.data])) }
    const updates = new Map<string, { refIds: string[]; prompt: string }>()
    for (const n of nodes) {
      if (n.type !== 'gen' && n.type !== 'vgen') continue
      const known = (n as GenNodeType).data.refIds
      const keys = collectRefs(n.id, nodes, edges).map(r => r.key)
      const fresh = keys.filter(k => !(known ?? []).includes(k))
      // Numbers stay stable while a prompt still mentions them, but a disconnected reference nobody mentions is
      // dropped and the rest close ranks (so 3 connected images read 图1-3, not 图10).
      const prompt = (n as GenNodeType).data.prompt
      const mentioned = new Set(Array.from(prompt.matchAll(/<Picture\s+(\d+)>/gi), m => Number(m[1])))
      const all = [...(known ?? []), ...fresh]
      const keep = all.map((k, i) => keys.includes(k) || mentioned.has(i + 1))
      if (known === undefined || fresh.length || keep.some(k => !k)) {
        const map = new Map<number, number>()
        let to = 0
        all.forEach((_, i) => { if (keep[i]) { to++; if (to !== i + 1) map.set(i + 1, to) } })
        const nextPrompt = map.size ? prompt.replace(/<Picture\s+(\d+)>/gi, (m, d) => (map.has(Number(d)) ? `<Picture ${map.get(Number(d))}>` : m)) : prompt
        updates.set(n.id, { refIds: all.filter((_, i) => keep[i]), prompt: nextPrompt })
      }
    }
    if (updates.size) setNodes(ns => ns.map(n => (updates.has(n.id) ? ({ ...n, data: { ...n.data, ...updates.get(n.id) } } as CanvasNode) : n)))
  }, [loaded, nodes, edges, setNodes])

  const toggleSnap = useCallback(() => {
    setSnapOn(on => { localStorage.setItem('fc_snap', on ? '0' : '1'); return !on })
    setGuides(NO_GUIDES)
  }, [])

  // With alignment on, a single node being dragged snaps to the edges/centres of the others (guide lines shown).
  const handleNodesChange = useCallback((changes: NodeChange<CanvasNode>[]) => {
    if (readOnlyRef.current) {
      const allowed = changes.filter(c => c.type === 'select' || c.type === 'dimensions')
      if (allowed.length) onNodesChange(allowed)
      return
    }
    if (snapOn) {
      // the drop itself arrives as a (dragging: false) position change, so it has to be snapped too
      const moves = changes.filter((c): c is Extract<NodeChange<CanvasNode>, { type: 'position' }> => c.type === 'position' && !!c.position)
      if (moves.length === 1) {
        const c = moves[0]
        const moving = nodesRef.current.find(n => n.id === c.id)
        if (moving) {
          const others = nodesRef.current.filter(n => n.id !== c.id && !n.selected)
          const { snapped, guides: g } = snapToNodes(moving, c.position!, others, 8 / rf.getZoom())
          c.position = snapped
          setGuides(c.dragging ? g : NO_GUIDES)
        }
      } else if (changes.some(c => c.type === 'position' && c.dragging === false)) setGuides(NO_GUIDES)
    }
    onNodesChange(changes)
  }, [snapOn, onNodesChange, rf])

  // ---- node helpers
  const patchNode = useCallback((id: string, patch: Record<string, unknown>) => {
    if (readOnlyRef.current) return
    setNodes(ns => ns.map(n => (n.id === id ? ({ ...n, data: { ...n.data, ...patch } } as CanvasNode) : n)))
  }, [setNodes])

  const editSlots = useCallback((id: string, fn: (slots: Slot[]) => Slot[]) => {
    if (readOnlyRef.current) return
    setNodes(ns => {
      const old = ns.find(n => n.id === id && n.type === 'refset') as RefsetNodeType | undefined
      if (!old) return ns
      const slots = fn(old.data.slots)
      // When slots are reordered, the cards fed by this collection renumber so that every image keeps its tag
      // text in the prompt but the number follows the image's new position (图3 -> 图1 when it moved to the front).
      const oldKeys = old.data.slots.filter(s => s.assetId).map(s => `s:${s.id}`)
      const newKeys = slots.filter(s => s.assetId).map(s => `s:${s.id}`)
      const sameSet = oldKeys.length === newKeys.length && oldKeys.every(k => newKeys.includes(k))
      const reordered = sameSet && oldKeys.some((k, i) => k !== newKeys[i])
      const fed = new Set(edgesRef.current.filter(e => e.source === id).map(e => e.target))
      return ns.map(n => {
        if (n.id === id) return { ...n, data: { ...n.data, slots } } as CanvasNode
        if (!reordered || (n.type !== 'gen' && n.type !== 'vgen') || !fed.has(n.id)) return n
        const ids = (n as GenNodeType).data.refIds
        if (!ids) return n
        const mine = ids.map((k, i) => (oldKeys.includes(k) ? i : -1)).filter(i => i >= 0)
        const order = newKeys.filter(k => ids.includes(k))
        if (mine.length !== order.length) return n
        const nextIds = [...ids]
        mine.forEach((pos, j) => { nextIds[pos] = order[j] })
        const map = new Map<number, number>()
        ids.forEach((k, i) => { const to = nextIds.indexOf(k); if (to !== i) map.set(i + 1, to + 1) })
        const prompt = (n as GenNodeType).data.prompt.replace(/<Picture\s+(\d+)>/gi, (m, d) => {
          const to = map.get(Number(d))
          return to ? `<Picture ${to}>` : m
        })
        return { ...n, data: { ...n.data, refIds: nextIds, prompt } } as CanvasNode
      })
    })
  }, [setNodes])

  const newGenNode = useCallback((x: number, y: number, prompt = ''): GenNodeType => {
    const m = models[0]
    return {
      id: uid('g'), type: 'gen', position: { x, y }, width: GEN_WIDTH, height: GEN_HEIGHT,
      data: {
        prompt, model: m?.key ?? '', ratio: m?.ratios.includes('16:9') ? '16:9' : (m?.ratios[0] ?? '16:9'),
        size: m?.sizes[0] ?? '1K', count: 1, jobs: [], handled: [],
      },
    }
  }, [models])

  const newVideoGenNode = useCallback((x: number, y: number): VGenNodeType => ({
    id: uid('v'), type: 'vgen', position: { x, y }, width: GEN_WIDTH, height: GEN_HEIGHT,
    data: { prompt: '', model: '', ratio: '16:9', resolution: '', duration: 0, sound: true, mode: 'auto', count: 1, jobs: [], handled: [] },
  }), [])

  const newAudioGenNode = useCallback((x: number, y: number): AGenNodeType => ({
    id: uid('a'), type: 'agen', position: { x, y }, width: AGEN_WIDTH, height: AGEN_HEIGHT,
    data: {
      text: '', voiceDesc: '', model: FALLBACK_AUDIO_MODELS[0].key, seed: -1, streamPreview: false, count: 1,
      jobs: [], handled: [],
    },
  }), [])

  const newImageNode = (assetId: string, w: number, h: number, x: number, y: number, prompt?: string): ImageNodeType => ({
    id: uid('i'), type: 'image', position: { x, y }, width: IMAGE_WIDTH, height: imgHeight(w, h), data: { assetId, w, h, prompt },
  })

  const addRefset = useCallback((slots: Slot[] = [], at?: { x: number; y: number }): string => {
    const el = document.querySelector('.react-flow')?.getBoundingClientRect()
    const c = at ?? rf.screenToFlowPosition({ x: (el?.left ?? 0) + (el?.width ?? 800) / 2 - REFSET_WIDTH / 2, y: (el?.top ?? 0) + (el?.height ?? 600) / 3 })
    const spot = findFree(nodesRef.current, c.x, c.y, REFSET_WIDTH, 220)
    const node: RefsetNodeType = {
      id: uid('r'), type: 'refset', position: spot, width: REFSET_WIDTH, height: 220,
      data: { slots: slots.length ? slots : [{ id: uid('s') }, { id: uid('s') }, { id: uid('s') }] },
    }
    setNodes(ns => [...ns.map(n => (n.selected ? { ...n, selected: false } : n)), { ...node, selected: true } as CanvasNode])
    return node.id
  }, [rf, setNodes])

  // Replace the chosen images by one collection at their place; edges and <Picture N> numbering move to the slots.
  const mergeIntoRefset = useCallback((imageIds: string[]) => {
    const images = nodesRef.current.filter((n): n is ImageNodeType => n.type === 'image' && imageIds.includes(n.id))
    if (!images.length) return
    const slots: Slot[] = images.map(i => ({ id: uid('s'), assetId: i.data.assetId, w: i.data.w, h: i.data.h }))
    const keyMap: Record<string, string> = {}
    images.forEach((img, i) => { keyMap[`n:${img.id}`] = `s:${slots[i].id}` })
    const gone = new Set(images.map(i => i.id))
    const rest = nodesRef.current.filter(n => !gone.has(n.id))
    const spot = findFree(rest, Math.min(...images.map(i => i.position.x)), Math.min(...images.map(i => i.position.y)), REFSET_WIDTH, 220)
    const node: RefsetNodeType = { id: uid('r'), type: 'refset', position: spot, width: REFSET_WIDTH, height: 220, data: { slots } }
    setNodes(ns => [
      ...ns.filter(n => !gone.has(n.id)).map(n => {
        if ((n.type === 'gen' || n.type === 'vgen') && n.data.refIds) return { ...n, selected: false, data: { ...n.data, refIds: n.data.refIds.map(k => keyMap[k] ?? k) } } as CanvasNode
        return n.selected ? { ...n, selected: false } : n
      }),
      { ...node, selected: true } as CanvasNode,
    ])
    setEdges(es => {
      const kept: Edge[] = []
      const wired = new Set<string>()
      for (const e of es) {
        if (gone.has(e.source)) {
          if (!gone.has(e.target) && !wired.has(e.target)) {
            wired.add(e.target)
            kept.push({ ...edgeBase, id: uid('e'), source: node.id, target: e.target } as Edge)
          }
        } else if (!gone.has(e.target)) kept.push(e)
      }
      return kept
    })
  }, [setNodes, setEdges])

  // Split a collection back into loose image nodes; every card it fed keeps the same references and numbers.
  const dissolve = useCallback((id: string) => {
    const rs = nodesRef.current.find(n => n.id === id) as RefsetNodeType | undefined
    if (!rs) return
    const rest = nodesRef.current.filter(n => n.id !== id)
    const created: ImageNodeType[] = []
    const keyMap: Record<string, string> = {}
    rs.data.slots.filter(s => s.assetId).forEach((s, i) => {
      const w = s.w || 1024, h = s.h || 1024
      const spot = findFree([...rest, ...created], rs.position.x + (i % 3) * (IMAGE_WIDTH + 24),
        rs.position.y + Math.floor(i / 3) * (imgHeight(w, h) + 24), IMAGE_WIDTH, imgHeight(w, h))
      const node = newImageNode(s.assetId!, w, h, spot.x, spot.y)
      created.push(node)
      keyMap[`s:${s.id}`] = `n:${node.id}`
    })
    setNodes(ns => [
      ...ns.filter(n => n.id !== id).map(n => ((n.type === 'gen' || n.type === 'vgen') && n.data.refIds
        ? ({ ...n, data: { ...n.data, refIds: n.data.refIds.map(k => keyMap[k] ?? k) } } as CanvasNode) : n)),
      ...created.map(n => ({ ...n, selected: false })),
    ])
    setEdges(es => es.flatMap(e => {
      if (e.target === id) return []
      if (e.source !== id) return [e]
      return created.map(c => ({ ...edgeBase, id: uid('e'), source: c.id, target: e.target } as Edge))
    }))
  }, [setNodes, setEdges])

  // Copy cards: generation cards keep settings/prompt and incoming reference lines (no jobs); result cards keep their asset & metadata.
  // `at` gives the new positions; without it the copy goes into free space next to the original.
  const cloneGens = useCallback((ids: string[], at?: Record<string, { x: number; y: number }>, keepSelection = false) => {
    const src = nodesRef.current.filter((n): n is GenNodeType | AGenNodeType | VGenNodeType | ImageNodeType | VideoNodeType | AudioNodeType => {
      if (!ids.includes(n.id)) return false
      if (n.type === 'gen' || n.type === 'agen' || n.type === 'vgen') return true
      if (n.type === 'image' || n.type === 'video' || n.type === 'audio') return !n.data.pending
      return false
    })
    const made: Record<string, string> = {} // original id -> copy id
    if (!src.length) return made
    const placed: CanvasNode[] = []
    const copies: CanvasNode[] = []
    const edges: Edge[] = []
    for (const o of src) {
      const b = nodeBox(o)
      const pos = at?.[o.id] ?? findFree([...nodesRef.current, ...placed], o.position.x + b.w + 40, o.position.y, b.w, b.h)
      let copy: CanvasNode
      if (o.type === 'agen') {
        const { text, voiceDesc, model, seed, streamPreview, count, modelOptions } = o.data
        copy = {
          id: uid('a'), type: 'agen', position: pos, width: o.width ?? b.w, height: o.height ?? b.h, selected: !keepSelection,
          data: { text, voiceDesc, model, seed, streamPreview, count, modelOptions: modelOptions ? structuredClone(modelOptions) : undefined, jobs: [], handled: [] },
        }
      } else if (o.type === 'vgen') {
        const { prompt, model, ratio, resolution, duration, sound, mode, count, refIds, onlyRefs } = o.data
        copy = {
          id: uid('v'), type: 'vgen', position: pos, width: o.width ?? b.w, height: o.height ?? b.h, selected: !keepSelection,
          data: { prompt, model, ratio, resolution, duration, sound, mode, count, jobs: [], handled: [], refIds: refIds ? [...refIds] : undefined, onlyRefs },
        }
        for (const e of edgesRef.current) {
          if (e.target === o.id && e.className !== 'out') edges.push({ ...edgeBase, id: uid('e'), source: e.source, target: copy.id } as Edge)
        }
      } else if (o.type === 'gen') {
        const { prompt, model, ratio, size, quality, count, refIds, onlyRefs } = o.data
        copy = {
          id: uid('g'), type: 'gen', position: pos, width: o.width ?? b.w, height: o.height ?? b.h, selected: !keepSelection,
          data: { prompt, model, ratio, size, quality, count, jobs: [], handled: [], refIds: refIds ? [...refIds] : undefined, onlyRefs },
        }
        for (const e of edgesRef.current) {
          if (e.target === o.id && e.className !== 'out') edges.push({ ...edgeBase, id: uid('e'), source: e.source, target: copy.id } as Edge)
        }
      } else if (o.type === 'image') {
        const d = o.data
        copy = {
          id: uid('i'), type: 'image', position: pos, width: o.width ?? b.w, height: o.height ?? b.h, selected: !keepSelection,
          data: {
            assetId: d.assetId, w: d.w, h: d.h, prompt: d.prompt, label: d.label, whiteboard: d.whiteboard,
            resultBackgroundEnabled: d.resultBackgroundEnabled, resultBackgroundColor: d.resultBackgroundColor,
            resultFiles: d.resultFiles ? structuredClone(d.resultFiles) : undefined,
            hiddenResultLayers: d.hiddenResultLayers ? [...d.hiddenResultLayers] : undefined,
            markup: d.markup ? structuredClone(d.markup) : undefined,
            compose: d.compose ? structuredClone(d.compose) : undefined,
            genSpec: d.genSpec ? structuredClone(d.genSpec) : undefined,
          },
        }
      } else if (o.type === 'video') {
        const d = o.data
        copy = {
          id: uid('vid'), type: 'video', position: pos, width: o.width ?? b.w, height: o.height ?? b.h, selected: !keepSelection,
          data: { assetId: d.assetId, w: d.w, h: d.h, label: d.label, prompt: d.prompt, genSpec: d.genSpec ? structuredClone(d.genSpec) : undefined },
        }
      } else {
        const d = o.data
        copy = {
          id: uid('aud_'), type: 'audio', position: pos, width: o.width ?? b.w, height: o.height ?? b.h, selected: !keepSelection,
          data: {
            assetId: d.assetId, fileName: d.fileName, duration: d.duration, sampleRate: d.sampleRate, channels: d.channels,
            seed: d.seed, text: d.text, voiceDesc: d.voiceDesc, label: d.label,
            genSpec: d.genSpec ? structuredClone(d.genSpec) : undefined,
            audioEdit: d.audioEdit ? structuredClone(d.audioEdit) : undefined,
          },
        }
      }
      made[o.id] = copy.id
      placed.push(copy)
      copies.push(copy)
    }
    setNodes(ns => [...(keepSelection ? ns : ns.map(n => (n.selected ? { ...n, selected: false } : n))), ...copies] as CanvasNode[])
    if (edges.length) setEdges(es => [...es, ...edges])
    return made
  }, [setNodes, setEdges])

  // Alt + drag a card: the card you hold turns into a translucent ghost that follows the pointer, while a
  // solid card stays where it was. On drop the copy takes the ghost's place; the original keeps its results.
  const altDrag = useRef<{ start: Record<string, { x: number; y: number }>; copy: Record<string, string> } | null>(null)
  const onNodeDragStart = useCallback((e: MouseEvent | TouchEvent, _node: unknown, dragged: CanvasNode[]) => {
    setCtxMenu(null)
    dragging.current = true
    altDrag.current = null
    const gens = dragged.filter(n =>
      n.type === 'gen' || n.type === 'agen' || n.type === 'vgen'
      || ((n.type === 'image' || n.type === 'video' || n.type === 'audio') && !n.data.pending),
    )
    if (!(e as MouseEvent).altKey || !gens.length) return
    const start = Object.fromEntries(gens.map(n => [n.id, { ...n.position }]))
    const copy = cloneGens(gens.map(n => n.id), start, true)
    altDrag.current = { start, copy }
    setNodes(ns => ns.map(n => (start[n.id] ? { ...n, className: 'alt-moving' } : n)) as CanvasNode[])
  }, [cloneGens, setNodes])
  const onNodeDragStop = useCallback((_e: MouseEvent | TouchEvent, _node: unknown, dragged: CanvasNode[]) => {
    dragging.current = false
    const drag = altDrag.current
    altDrag.current = null
    if (!drag) return
    const { start, copy } = drag
    const at: Record<string, { x: number; y: number }> = {}
    for (const n of dragged) if (start[n.id]) at[n.id] = { ...n.position }
    const moved = Object.keys(start).some(id => at[id] && (at[id].x !== start[id].x || at[id].y !== start[id].y))
    const copyIds = new Set(Object.values(copy))
    setNodes(ns => {
      if (!moved) return ns.filter(n => !copyIds.has(n.id)).map(n => (start[n.id] ? { ...n, className: undefined } : n)) as CanvasNode[]
      const byCopy = Object.fromEntries(Object.entries(copy).map(([o, c]) => [c, o]))
      return ns.map(n => {
        if (start[n.id]) return { ...n, position: start[n.id], className: undefined, selected: false }
        const o = byCopy[n.id]
        return o ? { ...n, position: at[o] ?? start[o], selected: true } : n
      }) as CanvasNode[]
    })
    if (!moved) setEdges(es => es.filter(e => !copyIds.has(e.target)))
  }, [setNodes, setEdges])

  const addGenCard = useCallback((at?: { x: number; y: number }) => {
    const el = document.querySelector('.react-flow')?.getBoundingClientRect()
    const origin = at ?? rf.screenToFlowPosition({ x: (el?.left ?? 0) + (el?.width ?? 800) / 2, y: (el?.top ?? 0) + (el?.height ?? 600) / 2 })
    const x = at ? origin.x : origin.x - GEN_WIDTH / 2
    const y = at ? origin.y : origin.y - GEN_EST_HEIGHT / 2
    const spot = findFree(nodesRef.current, x, y, GEN_WIDTH, GEN_EST_HEIGHT)
    setNodes(ns => [...ns.map(n => (n.selected ? { ...n, selected: false } : n)), { ...newGenNode(spot.x, spot.y), selected: true }] as CanvasNode[])
  }, [rf, setNodes, newGenNode])

  const addVideoCard = useCallback((at?: { x: number; y: number }) => {
    const el = document.querySelector('.react-flow')?.getBoundingClientRect()
    const origin = at ?? rf.screenToFlowPosition({ x: (el?.left ?? 0) + (el?.width ?? 800) / 2, y: (el?.top ?? 0) + (el?.height ?? 600) / 2 })
    const x = at ? origin.x : origin.x - GEN_WIDTH / 2
    const y = at ? origin.y : origin.y - GEN_EST_HEIGHT / 2
    const spot = findFree(nodesRef.current, x, y, GEN_WIDTH, GEN_EST_HEIGHT)
    setNodes(ns => [...ns.map(n => (n.selected ? { ...n, selected: false } : n)), { ...newVideoGenNode(spot.x, spot.y), selected: true }] as CanvasNode[])
  }, [rf, setNodes, newVideoGenNode])

  const addAudioCard = useCallback((at?: { x: number; y: number }) => {
    const el = document.querySelector('.react-flow')?.getBoundingClientRect()
    const origin = at ?? rf.screenToFlowPosition({ x: (el?.left ?? 0) + (el?.width ?? 800) / 2, y: (el?.top ?? 0) + (el?.height ?? 600) / 2 })
    const x = at ? origin.x : origin.x - AGEN_WIDTH / 2
    const y = at ? origin.y : origin.y - AGEN_HEIGHT / 2
    const spot = findFree(nodesRef.current, x, y, AGEN_WIDTH, AGEN_HEIGHT)
    setNodes(ns => [...ns.map(n => (n.selected ? { ...n, selected: false } : n)), { ...newAudioGenNode(spot.x, spot.y), selected: true }] as CanvasNode[])
  }, [rf, setNodes, newAudioGenNode])

  const addWhiteboard = useCallback(async (at?: { x: number; y: number }) => {
    try {
      const info = await ensureBlankWhiteboard()
      if (!mountedRef.current) return
      const cardH = Math.round((WHITEBOARD_CARD_W * info.h) / info.w)
      const el = document.querySelector('.react-flow')?.getBoundingClientRect()
      const origin = at ?? rf.screenToFlowPosition({ x: (el?.left ?? 0) + (el?.width ?? 800) / 2, y: (el?.top ?? 0) + (el?.height ?? 600) / 2 })
      const x = at ? origin.x : origin.x - WHITEBOARD_CARD_W / 2
      const y = at ? origin.y : origin.y - cardH / 2
      const spot = findFree(nodesRef.current, x, y, WHITEBOARD_CARD_W, cardH + 40)
      const node: ImageNodeType = {
        id: uid('i'),
        type: 'image',
        position: spot,
        width: WHITEBOARD_CARD_W,
        height: cardH,
        selected: true,
        data: {
          assetId: info.id,
          w: info.w,
          h: info.h,
          whiteboard: true,
          label: '白板',
          markup: { base: info.id, w: info.w, h: info.h, shapes: [] },
        },
      }
      setNodes(ns => [...ns.map(n => (n.selected ? { ...n, selected: false } : n)), node] as CanvasNode[])
    } catch (e) {
      if (mountedRef.current) showToast(`新建白板失败：${(e as Error).message}`, true)
    }
  }, [rf, setNodes, showToast])

  // ---- uploads (button, drag & drop, paste)
  const mountedRef = useRef(true)
  useEffect(() => {
    mountedRef.current = true
    return () => { mountedRef.current = false }
  }, [])
  const addToRefset = useCallback(async (id: string, files: File[]) => {
    const images = files.filter(f => f.type.startsWith('image/'))
    if (!images.length) return
    const errs: string[] = []
    let next = 0
    const worker = async () => {
      while (next < images.length) {
        const file = images[next++]
        try {
          const info = await api.uploadAsset(file)
          if (!mountedRef.current) return
          const fill = { assetId: info.id, w: info.w, h: info.h, name: file.name }
          editSlots(id, ss => {
            const free = ss.findIndex(s => !s.assetId)
            return free >= 0 ? ss.map((s, i) => (i === free ? { ...s, ...fill } : s)) : [...ss, { id: uid('s'), ...fill }]
          })
        } catch (e) { errs.push((e as Error).message) }
      }
    }
    await Promise.all(Array.from({ length: Math.min(3, images.length) }, worker))
    if (mountedRef.current && errs.length) showToast(`上传失败（${errs.length} 张）：${errs[0]}`, true)
  }, [editSlots, showToast])

  const addImages = useCallback(async (files: File[], at?: { x: number; y: number }) => {
    const images = files.filter(f => f.type.startsWith('image/'))
    if (!images.length) return
    setBusyUploads(c => c + images.length)
    const errs: string[] = []
    let next = 0
    const worker = async () => {
      while (next < images.length) {
        const idx = next++
        const file = images[idx]
        try {
          const info = await api.uploadAsset(file)
          if (!mountedRef.current) return
          const base = at ?? rf.screenToFlowPosition({ x: window.innerWidth / 2 - 140, y: window.innerHeight / 2 - 100 })
          const spot = findFree(nodesRef.current, base.x + idx * 30, base.y, IMAGE_WIDTH, imgHeight(info.w, info.h) + 40)
          setNodes(ns => [...ns, newImageNode(info.id, info.w, info.h, spot.x, spot.y)])
        } catch (e) {
          errs.push((e as Error).message)
        } finally {
          if (mountedRef.current) setBusyUploads(c => c - 1)
        }
      }
    }
    await Promise.all(Array.from({ length: Math.min(3, images.length) }, worker))
    if (mountedRef.current && errs.length) showToast(`上传失败（${errs.length} 张）：${errs[0]}`, true)
  }, [rf, setNodes, showToast])

  // an asset that already exists on the server (recycle bin) goes onto the canvas without uploading,
  // carrying back its generation parameters so "生成同款" still works for image, audio, and video.
  const placeAsset = useCallback((item: LibraryItem) => {
    if (readOnlyRef.current) { showToast('当前为只读模式，请先解锁或接管编辑', true); return }
    const kind = item.kind || (item.mime?.startsWith('audio/') ? 'audio' : item.mime?.startsWith('video/') ? 'video' : 'image')
    const base = rf.screenToFlowPosition({ x: window.innerWidth / 2 - 140, y: window.innerHeight / 2 - 100 })
    let node: CanvasNode
    if (kind === 'audio') {
      const spot = findFree(nodesRef.current, base.x, base.y, AUDIO_WIDTH, AUDIO_HEIGHT + 30)
      const audioModel = item.model ? item.model.replace(/^audio:/, '') : ''
      const genSpec: AudioGenSpec | undefined = audioModel ? {
        kind: 'audio',
        model: audioModel,
        text: item.prompt || '',
        voiceDesc: item.voice_desc || '',
        seed: typeof item.seed === 'number' ? item.seed : -1,
        usedSeed: item.used_seed,
        streamPreview: false,
        options: item.audio_options || {},
      } : undefined
      node = {
        id: uid('aud_'), type: 'audio', position: spot, width: AUDIO_WIDTH, height: AUDIO_HEIGHT,
        data: {
          assetId: item.asset,
          text: item.prompt || undefined,
          label: item.label || undefined,
          duration: item.duration,
          sampleRate: item.sample_rate,
          channels: item.channels,
          ...(genSpec ? { genSpec } : {}),
        },
      }
    } else if (kind === 'video') {
      const w = item.w || 1280
      const h = item.h || 720
      const vh = Math.round((VIDEO_WIDTH * h) / w)
      const spot = findFree(nodesRef.current, base.x, base.y, VIDEO_WIDTH, vh + 40)
      const vModel = item.model ? item.model.replace(/^cloud:/, '') : ''
      const genSpec: VideoGenSpec | undefined = vModel ? {
        kind: 'video',
        model: vModel,
        prompt: item.prompt || '',
        ratio: item.ratio || '16:9',
        resolution: item.resolution || '',
        duration: typeof item.duration === 'number' ? item.duration : 0,
        sound: item.sound ?? true,
        mode: 'auto',
        refs: item.refs || [],
        ...(item.ref_metas?.length ? { refMetas: item.ref_metas } : {}),
      } : undefined
      node = {
        id: uid('v'), type: 'video', position: spot, width: VIDEO_WIDTH, height: vh,
        data: { assetId: item.asset, w, h, prompt: item.prompt, ...(genSpec ? { genSpec } : {}) },
      }
    } else {
      const spot = findFree(nodesRef.current, base.x, base.y, IMAGE_WIDTH, imgHeight(item.w, item.h) + 40)
      const genSpec: ImageGenSpec | undefined = (item.model || item.prompt) ? {
        kind: 'image',
        model: item.model || '',
        prompt: item.prompt || '',
        ratio: item.ratio || '16:9',
        size: item.size || '2K',
        ...(item.quality ? { quality: item.quality } : {}),
        refs: item.refs || [],
        ...(item.ref_metas?.length ? { refMetas: item.ref_metas } : {}),
      } : undefined
      const imgNode = newImageNode(item.asset, item.w, item.h, spot.x, spot.y, item.prompt)
      if (genSpec) imgNode.data = { ...imgNode.data, genSpec }
      node = imgNode
    }
    setNodes(ns => [...ns.map(n => (n.selected ? { ...n, selected: false } : n)), { ...node, selected: true } as CanvasNode])
    setLibOpen(false)
    requestAnimationFrame(() => {
      void rf.fitView({ nodes: [{ id: node.id }], duration: 250, padding: 0.6, maxZoom: 1 })
    })
    showToast('已放到画布')
  }, [rf, setNodes, showToast])

  // One image goes straight onto the canvas; several ask first (loose images or one collection).
  const placeImages = useCallback((files: File[], at?: { x: number; y: number }, screen?: { x: number; y: number }) => {
    const audios = files.filter(f => f.type.startsWith('audio/') || /\.(wav|mp3|flac|ogg|m4a)$/i.test(f.name))
    if (audios.length) {
      audios.forEach((f, idx) => {
        void api.uploadAudio(f, f.name).then(info => {
          if (!mountedRef.current) return
          const base = at ?? rf.screenToFlowPosition({ x: window.innerWidth / 2 - AUDIO_WIDTH / 2, y: window.innerHeight / 2 - AUDIO_HEIGHT / 2 })
          const spot = findFree(nodesRef.current, base.x + idx * 30, base.y, AUDIO_WIDTH, AUDIO_HEIGHT + 30)
          const node: AudioNodeType = {
            id: uid('aud_'), type: 'audio', position: spot, width: AUDIO_WIDTH, height: AUDIO_HEIGHT,
            data: { assetId: info.id, fileName: info.file_name, duration: info.duration, sampleRate: info.sample_rate, channels: info.channels, label: info.file_name },
          }
          setNodes(ns => [...ns, node])
        }).catch(e => showToast(`上传音频失败：${(e as Error).message}`, true))
      })
    }
    const imgs = files.filter(f => f.type.startsWith('image/'))
    if (!imgs.length) return
    if (imgs.length < 2) { void addImages(imgs, at); return }
    setDropMenu({ files: imgs, at, x: screen?.x ?? innerWidth / 2 - 130, y: screen?.y ?? innerHeight / 2 - 60 })
  }, [addImages, rf, setNodes, showToast])

  const addAsRefset = useCallback((files: File[], at?: { x: number; y: number }) => {
    const id = addRefset(files.map(() => ({ id: uid('s') })), at)
    void addToRefset(id, files)
  }, [addRefset, addToRefset])

  const sanitizeNodeForCopy = useCallback((o: CanvasNode): CopiedNode | null => {
    const b = nodeBox(o)
    const base = { id: o.id, type: o.type, position: { x: o.position.x, y: o.position.y }, width: o.width ?? b.w, height: o.height ?? b.h }
    if (o.type === 'agen') {
      const { text, voiceDesc, model, seed, streamPreview, count, modelOptions } = o.data
      return {
        ...base,
        data: { text, voiceDesc, model, seed, streamPreview, count, modelOptions: modelOptions ? structuredClone(modelOptions) : undefined, jobs: [], handled: [] },
      }
    }
    if (o.type === 'vgen') {
      const { prompt, model, ratio, resolution, duration, sound, mode, count, refIds, onlyRefs } = o.data
      return {
        ...base,
        data: { prompt, model, ratio, resolution, duration, sound, mode, count, jobs: [], handled: [], refIds: refIds ? [...refIds] : undefined, onlyRefs },
      }
    }
    if (o.type === 'gen') {
      const { prompt, model, ratio, size, quality, count, refIds, onlyRefs } = o.data
      return {
        ...base,
        data: { prompt, model, ratio, size, quality, count, jobs: [], handled: [], refIds: refIds ? [...refIds] : undefined, onlyRefs },
      }
    }
    if (o.type === 'image') {
      if (o.data.pending || !o.data.assetId) return null
      const d = o.data
      return {
        ...base,
        data: {
          assetId: d.assetId, w: d.w, h: d.h, prompt: d.prompt, label: d.label, whiteboard: d.whiteboard,
          resultBackgroundEnabled: d.resultBackgroundEnabled, resultBackgroundColor: d.resultBackgroundColor,
          resultFiles: d.resultFiles ? structuredClone(d.resultFiles) : undefined,
          hiddenResultLayers: d.hiddenResultLayers ? [...d.hiddenResultLayers] : undefined,
          markup: d.markup ? structuredClone(d.markup) : undefined,
          compose: d.compose ? structuredClone(d.compose) : undefined,
          genSpec: d.genSpec ? structuredClone(d.genSpec) : undefined,
        },
      }
    }
    if (o.type === 'video') {
      if (o.data.pending || !o.data.assetId) return null
      const d = o.data
      return {
        ...base,
        data: { assetId: d.assetId, w: d.w, h: d.h, label: d.label, prompt: d.prompt, genSpec: d.genSpec ? structuredClone(d.genSpec) : undefined },
      }
    }
    if (o.type === 'audio') {
      if (o.data.pending || !o.data.assetId) return null
      const d = o.data
      return {
        ...base,
        data: {
          assetId: d.assetId, fileName: d.fileName, duration: d.duration, sampleRate: d.sampleRate, channels: d.channels,
          seed: d.seed, text: d.text, voiceDesc: d.voiceDesc, label: d.label,
          genSpec: d.genSpec ? structuredClone(d.genSpec) : undefined,
          audioEdit: d.audioEdit ? structuredClone(d.audioEdit) : undefined,
        },
      }
    }
    if (o.type === 'refset') {
      const d = o.data
      return {
        ...base,
        data: {
          collapsed: d.collapsed,
          slots: (d.slots || []).map(s => ({ ...s })),
        },
      }
    }
    return null
  }, [])

  const pasteCopiedImages = useCallback((copied: CopiedImage[], sets: CanvasNode[], copiedNodes?: CopiedNode[], copiedEdges?: CopiedEdge[]) => {
    if (sets.length === 1 && copied.length) {
      editSlots(sets[0].id, ss => [...ss, ...copied.map(c => ({ id: uid('s'), assetId: c.id, w: c.w, h: c.h }))])
      showToast(`已粘贴 ${copied.length} 张图片`)
      return
    }
    if (copiedNodes?.length) {
      let minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity
      for (const n of copiedNodes) {
        const w = n.width ?? IMAGE_WIDTH
        const h = n.height ?? 160
        minX = Math.min(minX, n.position.x)
        minY = Math.min(minY, n.position.y)
        maxX = Math.max(maxX, n.position.x + w)
        maxY = Math.max(maxY, n.position.y + h)
      }
      const center = rf.screenToFlowPosition({ x: window.innerWidth / 2, y: window.innerHeight / 2 })
      let dx = center.x - (minX + maxX) / 2
      let dy = center.y - (minY + maxY) / 2
      // If pasting onto the same board and a node already sits right at the target position, nudge slightly
      const overlaps = copiedNodes.some(n => {
        const tx = n.position.x + dx
        const ty = n.position.y + dy
        return nodesRef.current.some(e => Math.abs(e.position.x - tx) < 12 && Math.abs(e.position.y - ty) < 12)
      })
      if (overlaps) { dx += 40; dy += 40 }

      const nodeIdMap: Record<string, string> = {}
      const slotIdMap: Record<string, string> = {}
      const idPrefix: Record<string, string> = { gen: 'g', vgen: 'v', agen: 'a', image: 'i', video: 'vid', audio: 'aud_', refset: 'r' }
      for (const n of copiedNodes) {
        nodeIdMap[n.id] = uid(idPrefix[n.type] || 'n')
        if (n.type === 'refset' && Array.isArray(n.data.slots)) {
          for (const s of n.data.slots as { id?: string }[]) {
            if (s?.id) slotIdMap[s.id] = uid('s')
          }
        }
      }
      const remapRefIds = (raw: unknown): string[] | undefined => {
        if (!Array.isArray(raw)) return undefined
        return raw.map(item => {
          if (typeof item !== 'string') return ''
          if (item.startsWith('n:')) {
            const mapped = nodeIdMap[item.slice(2)]
            return mapped ? `n:${mapped}` : item
          }
          if (item.startsWith('s:')) {
            const mapped = slotIdMap[item.slice(2)]
            return mapped ? `s:${mapped}` : item
          }
          return item
        }).filter(Boolean)
      }
      const made: CanvasNode[] = copiedNodes.map(n => {
        const data = structuredClone(n.data)
        if (n.type === 'gen' || n.type === 'vgen') {
          data.jobs = []
          data.handled = []
          const remapped = remapRefIds(data.refIds)
          if (remapped) data.refIds = remapped
        } else if (n.type === 'agen') {
          data.jobs = []
          data.handled = []
        } else if (n.type === 'refset' && Array.isArray(data.slots)) {
          data.slots = (data.slots as Record<string, unknown>[]).map(s => ({
            ...s,
            id: typeof s.id === 'string' && slotIdMap[s.id] ? slotIdMap[s.id] : uid('s'),
          }))
        }
        return {
          id: nodeIdMap[n.id],
          type: n.type,
          position: { x: Math.round(n.position.x + dx), y: Math.round(n.position.y + dy) },
          ...(n.width ? { width: n.width } : {}),
          ...(n.height ? { height: n.height } : {}),
          selected: true,
          data,
        } as CanvasNode
      })
      const newEdges: Edge[] = (copiedEdges || [])
        .filter(e => nodeIdMap[e.source] && nodeIdMap[e.target])
        .map(e => ({
          ...edgeBase,
          id: uid('e'),
          source: nodeIdMap[e.source],
          target: nodeIdMap[e.target],
          ...(e.className ? { className: e.className } : {}),
        } as Edge))
      setNodes(ns => [...ns.map(n => (n.selected ? { ...n, selected: false } : n)), ...made] as CanvasNode[])
      if (newEdges.length) setEdges(es => [...es, ...newEdges])
      showToast(`已粘贴 ${made.length} 个元素${newEdges.length ? `（含 ${newEdges.length} 条连线）` : ''}`)
      return
    }
    const base = rf.screenToFlowPosition({ x: window.innerWidth / 2 - 140, y: window.innerHeight / 2 - 100 })
    const added: ImageNodeType[] = []
    copied.forEach((c, i) => {
      const spot = findFree([...nodesRef.current, ...added], base.x + i * 30, base.y, IMAGE_WIDTH, imgHeight(c.w, c.h) + 40)
      added.push(newImageNode(c.id, c.w, c.h, spot.x, spot.y))
    })
    setNodes(ns => [...ns.map(n => (n.selected ? { ...n, selected: false } : n)), ...added.map(n => ({ ...n, selected: true }))] as CanvasNode[])
    showToast(`已粘贴 ${copied.length} 张图片`)
  }, [editSlots, rf, setNodes, setEdges, showToast])

  const copyImages = useCallback((imgs: ImageNodeType[]) => {
    if (!imgs.length) return
    const sorted = [...imgs].sort((a, b) => a.position.y - b.position.y || a.position.x - b.position.x)
    const serializedNodes = sorted.map(n => sanitizeNodeForCopy(n)).filter((x): x is CopiedNode => !!x)
    const nonce = rememberCopied(sorted.map(n => ({ id: n.data.assetId, w: n.data.w, h: n.data.h })), serializedNodes)
    if (!canWriteSystemImageClipboard()) {
      if (!isClipHelpDismissed()) {
        setClipHelpOpen(true)
        return
      }
      copyAssetImage(sorted[0].data.assetId, nonce)
        .finally(() => showToast(imgs.length > 1 ? `已复制 ${imgs.length} 张图片到画板（局域网 HTTP 无法写入系统剪贴板）` : '已复制到画板（局域网 HTTP 无法写入系统剪贴板）'))
      return
    }
    copyAssetImage(sorted[0].data.assetId, nonce)
      .then(blob => {
        markCopiedSystem(nonce, blob.size)
        showToast(imgs.length > 1 ? `已复制 ${imgs.length} 张图片（粘贴回画板是全部，粘贴到其他软件只有第一张）` : '已复制图片')
      })
      .catch(() => showToast('复制失败，请检查浏览器剪贴板权限或重试', true))
  }, [sanitizeNodeForCopy, showToast])

  const copySelectedNodes = useCallback((selected: CanvasNode[]) => {
    const serializedNodes = selected.map(n => sanitizeNodeForCopy(n)).filter((x): x is CopiedNode => !!x)
    if (!serializedNodes.length) return
    const idSet = new Set(serializedNodes.map(n => n.id))
    const internalEdges: CopiedEdge[] = edgesRef.current
      .filter(e => idSet.has(e.source) && idSet.has(e.target))
      .map(e => ({ id: e.id, source: e.source, target: e.target, ...(e.className ? { className: e.className } : {}) }))
    const allImages = serializedNodes.every(n => n.type === 'image')
    if (allImages && !internalEdges.length) {
      copyImages(selected.filter((n): n is ImageNodeType => n.type === 'image' && !n.data.pending && !!n.data.assetId))
      return
    }
    const imgItems: CopiedImage[] = serializedNodes
      .filter(n => n.type === 'image' && typeof n.data.assetId === 'string')
      .map(n => ({ id: String(n.data.assetId), w: Number(n.data.w || 0), h: Number(n.data.h || 0) }))
    const nonce = rememberCopied(imgItems, serializedNodes, internalEdges)
    if (copyPlainText(`tf-nodes:${nonce}`)) {
      markCopiedText(nonce)
    }
    showToast(`已复制 ${serializedNodes.length} 个元素${internalEdges.length ? `（含 ${internalEdges.length} 条连线）` : ''}，可在任意画布按 Ctrl+V 粘贴`)
  }, [sanitizeNodeForCopy, copyImages, showToast])

  useEffect(() => {
    const onPaste = (e: ClipboardEvent) => {
      if (readOnlyRef.current) return
      const t = e.target as HTMLElement | null
      if (t && (t.tagName === 'TEXTAREA' || t.tagName === 'INPUT' || t.isContentEditable)) return
      const cd = e.clipboardData
      const files = Array.from(cd?.files ?? [])
      const sets = nodesRef.current.filter(n => n.selected && n.type === 'refset')
      const put = (list: File[]) => { if (sets.length === 1) void addToRefset(sets[0].id, list); else placeImages(list) }
      const clip = recallCopiedClip()
      const imgFiles = files.filter(f => f.type.startsWith('image/'))
      const hasAudio = files.some(f => f.type.startsWith('audio/') || /\.(wav|mp3|flac|ogg|m4a)$/i.test(f.name))
      const text = cd?.getData('text/plain') ?? ''
      if (clip && text === `tf-nodes:${clip.nonce}` && clip.nodes?.length) {
        e.preventDefault()
        pasteCopiedImages(clip.items, sets, clip.nodes, clip.edges)
        return
      }
      if (imgFiles.length || hasAudio) {
        e.preventDefault()
        if (!hasAudio && clip?.sysCopied && clip.pngSize && imgFiles.length === 1 && imgFiles[0].type === 'image/png' && imgFiles[0].size === clip.pngSize) {
          pasteCopiedImages(clip.items, sets, clip.nodes, clip.edges)
        } else {
          put(files)
        }
        return
      }
      const html = cd?.getData('text/html') ?? ''
      if (html.includes('<img')) {
        e.preventDefault()
        const htmlNonce = clipNonceFromHtml(html)
        if (htmlNonce && clip && clip.nonce === htmlNonce) {
          pasteCopiedImages(clip.items, sets, clip.nodes, clip.edges)
          return
        }
        void imageFromHtml(html).then(f => {
          if (!f) return
          if (clip?.sysCopied && clip.pngSize && f.size === clip.pngSize) pasteCopiedImages(clip.items, sets, clip.nodes, clip.edges)
          else put([f])
        }).catch(() => showToast('无法读取粘贴的图片', true))
        return
      }
      const canUseClip = !!clip && (!!clip.nodes?.length || !text.trim() || !clip.sysCopied)
      if (!canUseClip || (!clip.items.length && !clip.nodes?.length)) return
      // items copied inside the app: paste them without uploading anything
      e.preventDefault()
      pasteCopiedImages(clip.items, sets, clip.nodes, clip.edges)
    }
    window.addEventListener('paste', onPaste)
    return () => window.removeEventListener('paste', onPaste)
  }, [placeImages, addToRefset, pasteCopiedImages, showToast])

  // Ctrl/Cmd+C on selected pictures copies the picture itself (as an image) to the system clipboard.
  // ---- undo for deletions (Ctrl+Z): every delete (key, ✕ button, menu) is remembered with its lines
  const undoStack = useRef<{ nodes: CanvasNode[]; edges: Edge[] }[]>([])
  const onDeleted = useCallback(({ nodes: ns, edges: es }: { nodes: CanvasNode[]; edges: Edge[] }) => {
    if (!ns.length && !es.length) return
    // a result placeholder (or a card with running jobs) that is deleted must not keep queueing: the server drops those jobs
    for (const n of ns) {
      if (n.type === 'image' && (n as ImageNodeType).data.pending && (n as ImageNodeType).data.jobId) api.cancelJob((n as ImageNodeType).data.jobId!).catch(() => {})
      if (n.type === 'video' && n.data.pending && n.data.jobId) api.cancelJob(n.data.jobId).catch(() => {})
      if (n.type === 'audio' && n.data.pending && n.data.jobId) api.cancelJob(n.data.jobId).catch(() => {})
      if (n.type === 'gen' || n.type === 'vgen' || n.type === 'agen') (n as GenNodeType).data.jobs.filter(j => !FINAL.has(j.status)).forEach(j => { api.cancelJob(j.id).catch(() => {}) })
    }
    undoStack.current = [...undoStack.current.slice(-29), { nodes: ns.filter(n => !((n.type === 'image' || n.type === 'video' || n.type === 'audio') && n.data.pending)), edges: es }]
    showToast(ns.length ? `已删除 ${ns.length} 个节点，Ctrl+Z 撤销` : '已删除连线，Ctrl+Z 撤销')
  }, [showToast])
  const undoDelete = useCallback(() => {
    const last = undoStack.current.pop()
    if (!last) { showToast('没有可撤销的删除'); return }
    const have = new Set(nodesRef.current.map(n => n.id))
    const back = last.nodes.filter(n => !have.has(n.id))
    const ids = new Set([...have, ...back.map(n => n.id)])
    setNodes(ns => [...ns.map(n => (n.selected ? { ...n, selected: false } : n)), ...back.map(n => ({ ...n, selected: true }) as CanvasNode)])
    setEdges(es => {
      const known = new Set(es.map(e => e.id))
      return [...es, ...last.edges.filter(e => !known.has(e.id) && ids.has(e.source) && ids.has(e.target)).map(e => ({ ...e, selected: false }))]
    })
    showToast('已撤销删除')
  }, [setNodes, setEdges, showToast])

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (!(e.ctrlKey || e.metaKey) || e.altKey || e.shiftKey || e.key.toLowerCase() !== 'c') return
      const t = e.target as HTMLElement | null
      if (t && (['TEXTAREA', 'INPUT', 'SELECT'].includes(t.tagName) || t.isContentEditable)) return
      if (getSelection()?.toString()) return // the user is copying selected text
      const selected = nodesRef.current.filter(n => !!n.selected)
      if (!selected.length) return
      e.preventDefault()
      copySelectedNodes(selected)
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [copySelectedNodes])

  const fitAll = useCallback(() => { void rf.fitView({ duration: 250, padding: 0.2, maxZoom: 1 }) }, [rf])
  const focusNode = useCallback((id: string) => {
    setNodes(ns => ns.map(n => (n.selected === (n.id === id) ? n : { ...n, selected: n.id === id })))
    void rf.fitView({ nodes: [{ id }], duration: 250, padding: 0.6, maxZoom: 1 })
  }, [rf, setNodes])

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      const t = e.target as HTMLElement | null
      if (t && (['TEXTAREA', 'INPUT', 'SELECT'].includes(t.tagName) || t.isContentEditable)) return
      const k = e.key.toLowerCase()
      if (k === 'escape') { setPreviewId(null); setClipHelpOpen(false); setDropMenu(null); setCtxMenu(null); return }
      if (previewId || audioEditId || clipHelpOpen) return
      if (!e.ctrlKey && !e.metaKey && !e.altKey) {
        if (k === 'f') { e.preventDefault(); fitAll(); return }
        if (k === 'l') { e.preventDefault(); setLayersOpen(o => !o); return }
      }
      if (readOnlyRef.current) return
      if ((e.ctrlKey || e.metaKey) && !e.altKey && !e.shiftKey && k === 'z') { e.preventDefault(); undoDelete(); return }
      if ((e.ctrlKey || e.metaKey) && !e.altKey && !e.shiftKey && k === 'd') {
        const ids = nodesRef.current.filter(n =>
          n.selected && (
            n.type === 'gen' || n.type === 'agen' || n.type === 'vgen'
            || ((n.type === 'image' || n.type === 'video' || n.type === 'audio') && !n.data.pending)
          ),
        ).map(n => n.id)
        if (ids.length) { e.preventDefault(); cloneGens(ids) }
        return
      }
      if (e.ctrlKey || e.metaKey || e.altKey) return
      if (k === 'a') { e.preventDefault(); addGenCard() }
      else if (k === 'u') { e.preventDefault(); uploadAtRef.current = undefined; fileInput.current?.click() }
      else if (k === 'r') { e.preventDefault(); addRefset() }
      else if (k === 'v') { e.preventDefault(); addVideoCard() }
      else if (k === 's') { e.preventDefault(); addAudioCard() }
      else if (k === 'w') { e.preventDefault(); void addWhiteboard() }
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [addGenCard, addRefset, addVideoCard, addAudioCard, addWhiteboard, fitAll, previewId, audioEditId, clipHelpOpen, cloneGens, undoDelete])

  // ---- image editing: save the exported image and the editable source together
  const [markupFor, setMarkupFor] = useState<{ id: string; base: string } | null>(null)
  const markupRequest = useRef(0)
  const markupNode = markupFor ? nodes.find((n): n is ImageNodeType => n.id === markupFor.id && n.type === 'image') : undefined
  const saveMarkup = useCallback((src: ImageNodeType, info: { id: string; w: number; h: number }, markup: Markup) => {
    const inPlace = !!src.data.markup
    const width = inPlace ? nodeBox(src).w : IMAGE_WIDTH
    const ratioChanged = info.w * src.data.h !== src.data.w * info.h
    const scale = Math.min(width / info.w, MAX_CARD_WIDTH / info.h)
    const resized = ratioChanged ? { width: Math.max(1, Math.round(info.w * scale)), height: Math.max(1, Math.round(info.h * scale)) } : undefined
    if (inPlace) {
      const label = src.data.whiteboard ? '白板' : '已编辑'
      setNodes(ns => ns.map(n => (n.id === src.id ? ({ ...n, ...resized, data: { ...n.data, assetId: info.id, w: info.w, h: info.h, markup, label } } as CanvasNode) : n)))
      setMarkupFor(null)
      return
    }
    const spot = findFree(nodesRef.current, src.position.x + nodeBox(src).w + 60, src.position.y, resized?.width ?? IMAGE_WIDTH, (resized?.height ?? imgHeight(info.w, info.h)) + 40)
    const node = { ...newImageNode(info.id, info.w, info.h, spot.x, spot.y), ...resized }
    node.data = { ...node.data, markup, label: '已编辑', prompt: src.data.prompt }
    setNodes(ns => [...ns.map(n => (n.selected ? { ...n, selected: false } : n)), { ...node, selected: true } as CanvasNode])
    setMarkupFor(null)
  }, [setNodes])

  // ---- image composition: multi-layer PS-style blend with blurred masks (non-destructive, re-editable)
  const [composeDraft, setComposeDraft] = useState<{ nodeId?: string; anchor?: { x: number; y: number }; data: ComposeData } | null>(null)
  const openCompose = useCallback((imageIds: string[]) => {
    const images = nodesRef.current
      .filter((n): n is ImageNodeType => n.type === 'image' && imageIds.includes(n.id) && !n.data.pending && !!n.data.assetId)
      .sort((a, b) => a.position.x - b.position.x || a.position.y - b.position.y)
    if (images.length < 2) return
    const W = images[0].data.w || 1024
    const H = images[0].data.h || 1024
    const layers: ComposeLayer[] = images.map((n, i) => ({
      id: uid('l'),
      assetId: n.data.assetId,
      w: n.data.w || W,
      h: n.data.h || H,
      name: `图层 ${i + 1}`,
      x: W / 2,
      y: H / 2,
      scale: Math.min(W / (n.data.w || W), H / (n.data.h || H)),
      rotation: 0,
      opacity: 1,
      visible: true,
      maskBlur: 0,
      maskStrokes: [],
    }))
    const anchor = {
      x: Math.max(...images.map(i => i.position.x + nodeBox(i).w)) + 60,
      y: Math.min(...images.map(i => i.position.y)),
    }
    setComposeDraft({ anchor, data: { w: W, h: H, layers } })
  }, [])
  const openComposeEdit = useCallback((node: ImageNodeType) => {
    if (node.data.compose) setComposeDraft({ nodeId: node.id, data: node.data.compose })
  }, [])
  const saveCompose = useCallback((info: { id: string; w: number; h: number }, compose: ComposeData) => {
    const draft = composeDraft
    if (!draft) return
    if (draft.nodeId) {
      setNodes(ns => ns.map(n => {
        if (n.id !== draft.nodeId || n.type !== 'image') return n
        const width = nodeBox(n).w
        const ratioChanged = info.w * n.data.h !== n.data.w * info.h
        const scale = Math.min(width / info.w, MAX_CARD_WIDTH / info.h)
        const resized = ratioChanged ? { width: Math.max(1, Math.round(info.w * scale)), height: Math.max(1, Math.round(info.h * scale)) } : undefined
        return { ...n, ...resized, data: { ...n.data, assetId: info.id, w: info.w, h: info.h, compose, label: '图片合成' } } as CanvasNode
      }))
      setComposeDraft(null)
      return
    }
    const ax = draft.anchor?.x ?? 200, ay = draft.anchor?.y ?? 200
    const spot = findFree(nodesRef.current, ax, ay, IMAGE_WIDTH, imgHeight(info.w, info.h) + 40)
    const node = newImageNode(info.id, info.w, info.h, spot.x, spot.y)
    node.data = { ...node.data, compose, label: '图片合成' }
    setNodes(ns => [...ns.map(n => (n.selected ? { ...n, selected: false } : n)), { ...node, selected: true } as CanvasNode])
    setComposeDraft(null)
  }, [composeDraft, setNodes])

  // ---- continue from images: new generation card(s) wired to the chosen images
  const continueFrom = useCallback((imageIds: string[]) => {
    const images = nodesRef.current.filter((n): n is ImageNodeType => n.type === 'image' && imageIds.includes(n.id))
    if (!images.length) return
    const x = Math.max(...images.map(i => i.position.x)) + IMAGE_WIDTH + 120
    const y = images.reduce((s, i) => s + i.position.y, 0) / images.length
    const spot = findFree(nodesRef.current, x, y, GEN_WIDTH, GEN_EST_HEIGHT)
    const gen = newGenNode(spot.x, spot.y)
    setNodes(ns => [...ns, gen])
    setEdges(es => [...es, ...images.map(img => ({ ...edgeBase, id: uid('e'), source: img.id, target: gen.id } as Edge)),])
  }, [newGenNode, setNodes, setEdges])

  // ---- generation
  const generate = useCallback(async (genId: string) => {
    const node = nodesRef.current.find(n => n.id === genId) as GenNodeType | undefined
    if (!node) return
    try {
      // what the card shows is what is sent: a model / size / quality this user may not use falls back to the first allowed one
      const m = modelsRef.current.find(x => x.key === node.data.model) ?? modelsRef.current.find(x => x.legacy === node.data.model) ?? modelsRef.current[0]
      const onlyRefs = m?.tool ? false : node.data.onlyRefs
      const { refs, refMetas, prompt: preparedPrompt, dropped } = prepareRefs(node, nodesRef.current, edgesRef.current, onlyRefs ?? false)
      const prompt = m?.tool === 'upsample' || m?.tool === 'segments' ? '' : preparedPrompt
      if ((!m?.tool || m.tool === 'svg') && !prompt) return
      const modelKey = m?.key ?? node.data.model
      const size = m?.sizes.includes(node.data.size) ? node.data.size : (m?.sizes[0] ?? (m?.tool ? '' : node.data.size))
      const ratio = m?.tool && !m.ratios.includes(node.data.ratio) ? (m.ratios[0] ?? '') : node.data.ratio
      const quality = pickQuality(m, size, node.data.quality)
      const ids = await api.createJobs({
        board: boardId, node: genId, model: modelKey, ratio, size,
        prompt, refs, count: m?.tool ? 1 : node.data.count, quality,
      })
      const genSpec: ImageGenSpec = {
        kind: 'image', model: modelKey, prompt, ratio, size, quality,
        refs, refMetas, onlyRefs,
      }
      const [rw, rh] = ratioSize(ratio)
      const pw = resultWidth(SIZE_LONG[size] ?? 2752, 0)
      const placeholders: ImageNodeType[] = []
      ids.forEach((jobId) => {
        const spot = findFree([...nodesRef.current, ...placeholders], node.position.x + (node.width ?? GEN_WIDTH) + 110,
          node.position.y, pw, resultHeight(rw, rh, pw) + 40)
        placeholders.push({
          id: `img_${jobId}`, type: 'image', position: spot, width: pw, height: resultHeight(rw, rh, pw),
          data: { assetId: '', w: rw, h: rh, prompt: node.data.prompt, genSpec, pending: true, jobId, status: 'queued', progress: '' },
        })
      })
      setNodes(ns => [
        ...ns.map(n => (n.id === genId ? ({ ...n, data: {
          // earlier batches that are still running stay in the list so their results keep landing on their cards
          ...n.data, jobs: [...(n as GenNodeType).data.jobs.filter(j => !FINAL.has(j.status)), ...ids.map<JobState>(id => ({ id, status: 'queued', progress: '' }))],
          handled: [...(n as GenNodeType).data.handled, ...ids],
          notice: dropped ? `提示词里有 ${dropped} 处引用的参考图已不存在，提交时已忽略` : '',
        } } as CanvasNode) : n)),
        ...placeholders,
      ])
      setEdges(es => [...es, ...placeholders.map(p => ({ ...edgeBase, id: `out_${p.data.jobId}`, source: genId, target: p.id, className: 'out' } as Edge))])
    } catch (e) {
      const keep = ((nodesRef.current.find(n => n.id === genId) as GenNodeType | undefined)?.data.jobs ?? []).filter(j => !FINAL.has(j.status))
      patchNode(genId, { jobs: [...keep, { id: uid('x'), status: 'failed', progress: '', error: (e as Error).message }] })
    }
  }, [boardId, patchNode, setNodes, setEdges])

  const generateVideo = useCallback(async (genId: string) => {
    const node = nodesRef.current.find(n => n.id === genId) as VGenNodeType | undefined
    if (!node) return
    const { refs, refMetas, prompt, dropped } = prepareRefs(node, nodesRef.current, edgesRef.current)
    if (!prompt && !refs.length) return
    try {
      const ids = await api.createVideoJobs({
        board: boardId, node: genId, model: node.data.model, prompt, ratio: node.data.ratio, resolution: node.data.resolution,
        duration: node.data.duration, sound: node.data.sound, mode: node.data.mode, refs, count: node.data.count,
      })
      const genSpec: VideoGenSpec = {
        kind: 'video', model: node.data.model, prompt, ratio: node.data.ratio, resolution: node.data.resolution,
        duration: node.data.duration, sound: node.data.sound, mode: node.data.mode, refs, refMetas, onlyRefs: node.data.onlyRefs,
      }
      const [rw, rh] = videoRatio(node.data.ratio)
      const pw = VIDEO_WIDTH, ph = Math.round((pw * rh) / rw)
      const placeholders: VideoNodeType[] = []
      ids.forEach(jobId => {
        const spot = findFree([...nodesRef.current, ...placeholders], node.position.x + (node.width ?? GEN_WIDTH) + 110, node.position.y, pw, ph + 40)
        placeholders.push({
          id: `vid_${jobId}`, type: 'video', position: spot, width: pw, height: ph,
          data: { assetId: '', w: rw, h: rh, prompt: node.data.prompt, genSpec, pending: true, jobId, status: 'queued', progress: '' },
        })
      })
      setNodes(ns => [
        ...ns.map(n => (n.id === genId ? ({ ...n, data: {
          ...n.data, jobs: [...(n as VGenNodeType).data.jobs.filter(j => !FINAL.has(j.status)), ...ids.map<JobState>(id => ({ id, status: 'queued', progress: '' }))],
          handled: [...(n as VGenNodeType).data.handled, ...ids],
          notice: dropped ? `提示词里有 ${dropped} 处引用的参考图已不存在，提交时已忽略` : '',
        } } as CanvasNode) : n)),
        ...placeholders,
      ])
      setEdges(es => [...es, ...placeholders.map(p => ({ ...edgeBase, id: `out_${p.data.jobId}`, source: genId, target: p.id, className: 'out' } as Edge))])
    } catch (e) {
      const keep = ((nodesRef.current.find(n => n.id === genId) as VGenNodeType | undefined)?.data.jobs ?? []).filter(j => !FINAL.has(j.status))
      patchNode(genId, { jobs: [...keep, { id: uid('x'), status: 'failed', progress: '', error: (e as Error).message }] })
    }
  }, [boardId, patchNode, setNodes, setEdges])

  // Job updates of video cards: the placeholder next to the card is filled in place with the finished video.
  const applyVideoUpdates = useCallback((updates: JobInfo[]) => {
    let next = nodesRef.current
    const removed = new Set<string>()
    for (const info of updates) {
      const idx = next.findIndex(n => n.id === info.node)
      if (idx < 0) continue
      const card = next[idx] as VGenNodeType
      const jobs = card.data.jobs.map(j => (j.id === info.id ? { id: j.id, status: info.status, progress: info.progress, error: info.error } : j))
      const vidId = `vid_${info.id}`
      if (info.status === 'cancelled') removed.add(vidId)
      else {
        next = next.map(n => {
          if (n.id !== vidId || n.type !== 'video') return n
          const d = n.data
          if (info.status === 'done' && info.result_asset) return { ...n, data: { assetId: info.result_asset, w: d.w, h: d.h, prompt: d.prompt, genSpec: d.genSpec, label: info.label || undefined } } as CanvasNode
          return { ...n, data: { ...d, status: info.status, progress: info.progress, error: info.error } } as CanvasNode
        })
      }
      next = next.map((n, i) => (i === idx ? ({ ...n, data: { ...n.data, jobs } } as CanvasNode) : n))
    }
    if (removed.size) next = next.filter(n => !removed.has(n.id))
    setNodes(next)
    if (removed.size) setEdges(es => es.filter(e => !removed.has(e.target)))
  }, [setNodes, setEdges])

  const generateAudio = useCallback(async (genId: string) => {
    const node = nodesRef.current.find(n => n.id === genId) as AGenNodeType | undefined
    if (!node) return
    const text = node.data.text.trim()
    if (!text) return
    const model = node.data.model || FALLBACK_AUDIO_MODELS[0].key
    const seed = typeof node.data.seed === 'number' ? node.data.seed : -1
    const streamPreview = Boolean(node.data.streamPreview)
    const count = 1
    const modelDef = FALLBACK_AUDIO_MODELS.find(m => m.key === model)
    const options = { ...(modelDef?.defaults ?? {}), ...(node.data.modelOptions?.[model] ?? {}) }
    // One-click regenerate: if this card already has an active generation/preview, cancel it and remove its
    // pending placeholder immediately (which stops live preview audio right away) before starting the new draw.
    const activeIds = node.data.jobs.filter(j => !FINAL.has(j.status)).map(j => j.id)
    const dropNodes = new Set(activeIds.map(id => `aud_${id}`))
    if (activeIds.length) {
      const dropEdges = new Set(activeIds.map(id => `out_${id}`))
      setNodes(ns => ns
        .filter(n => !dropNodes.has(n.id))
        .map(n => (n.id === genId ? ({ ...n, data: { ...n.data, jobs: (n as AGenNodeType).data.jobs.filter(j => !activeIds.includes(j.id)) } } as CanvasNode) : n)))
      setEdges(es => es.filter(e => !dropEdges.has(e.id) && !dropNodes.has(e.target)))
      await Promise.allSettled(activeIds.map(id => api.cancelJob(id)))
    }
    try {
      const ids = await api.createAudioJobs({
        board: boardId,
        node: genId,
        model,
        text,
        voice_desc: node.data.voiceDesc.trim(),
        count,
        seed,
        stream_preview: streamPreview,
        options,
      })
      const genSpec: AudioGenSpec = {
        kind: 'audio',
        model,
        text,
        voiceDesc: node.data.voiceDesc.trim(),
        seed,
        streamPreview,
        options,
      }
      const existing = nodesRef.current.filter(n => !dropNodes.has(n.id))
      const placeholders: AudioNodeType[] = []
      ids.forEach(jobId => {
        const spot = findFree([...existing, ...placeholders], node.position.x + (node.width ?? AGEN_WIDTH) + 110, node.position.y, AUDIO_WIDTH, AUDIO_HEIGHT + 30)
        placeholders.push({
          id: `aud_${jobId}`,
          type: 'audio',
          position: spot,
          width: AUDIO_WIDTH,
          height: AUDIO_HEIGHT,
          data: {
            assetId: '',
            text,
            voiceDesc: node.data.voiceDesc.trim(),
            genSpec,
            streamPreview,
            pending: true,
            jobId,
            status: 'queued',
            progress: '',
          },
        })
      })
      setNodes(ns => [
        ...ns.map(n => (n.id === genId ? ({
          ...n,
          data: {
            ...n.data,
            jobs: [...(n as AGenNodeType).data.jobs.filter(j => !FINAL.has(j.status)), ...ids.map<JobState>(id => ({ id, status: 'queued', progress: '' }))],
            handled: [...(n as AGenNodeType).data.handled, ...ids],
            notice: '',
          },
        } as CanvasNode) : n)),
        ...placeholders,
      ])
      setEdges(es => [...es, ...placeholders.map(p => ({ ...edgeBase, id: `out_${p.data.jobId}`, source: genId, target: p.id, className: 'out' } as Edge))])
    } catch (e) {
      const keep = ((nodesRef.current.find(n => n.id === genId) as AGenNodeType | undefined)?.data.jobs ?? []).filter(j => !FINAL.has(j.status))
      patchNode(genId, { jobs: [...keep, { id: uid('x'), status: 'failed', progress: '', error: (e as Error).message }] })
    }
  }, [boardId, patchNode, setNodes, setEdges])

  const applyAudioUpdates = useCallback((updates: JobInfo[]) => {
    let next = nodesRef.current
    const removed = new Set<string>()
    for (const info of updates) {
      const idx = next.findIndex(n => n.id === info.node)
      if (idx < 0) continue
      const card = next[idx] as AGenNodeType
      const jobs = card.data.jobs.map(j => (j.id === info.id ? { id: j.id, status: info.status, progress: info.progress, error: info.error } : j))
      const audId = `aud_${info.id}`
      if (info.status === 'cancelled') removed.add(audId)
      else {
        next = next.map(n => {
          if (n.id !== audId || n.type !== 'audio') return n
          const d = n.data
          if (info.status === 'done' && info.result_asset) {
            const am = info.audio_meta
            const nextSpec = d.genSpec ? { ...d.genSpec, usedSeed: am?.seed } : undefined
            return {
              ...n,
              data: {
                assetId: info.result_asset,
                duration: am?.duration,
                sampleRate: am?.sample_rate,
                channels: am?.channels,
                seed: am?.seed,
                text: d.text,
                voiceDesc: d.voiceDesc,
                label: info.label || am?.model_name || undefined,
                genSpec: nextSpec,
              },
            } as CanvasNode
          }
          return { ...n, data: { ...d, status: info.status, progress: info.progress, error: info.error } } as CanvasNode
        })
      }
      next = next.map((n, i) => (i === idx ? ({ ...n, data: { ...n.data, jobs } } as CanvasNode) : n))
    }
    if (removed.size) next = next.filter(n => !removed.has(n.id))
    setNodes(next)
    if (removed.size) setEdges(es => es.filter(e => !removed.has(e.target)))
  }, [setNodes, setEdges])

  // ---- enlarge (ComfyUI): a placeholder next to the picture is filled in place when the job is done
  const upscaleImage = useCallback(async (nodeId: string, size: string) => {
    const src = nodesRef.current.find(n => n.id === nodeId) as ImageNodeType | undefined
    if (!src || src.data.pending || !src.data.assetId) return
    try {
      const { jobs: [jobId] } = await api.upscale(src.data.assetId, boardId, size)
      const width = src.width ?? IMAGE_WIDTH
      const height = Math.round((width * src.data.h) / src.data.w)
      const spot = findFree(nodesRef.current, src.position.x + width + 110, src.position.y, width, height + 40)
      const originSpec = src.data.genSpec?.kind === 'image' ? src.data.genSpec : undefined
      const genSpec: UpscaleSpec = { kind: 'upscale', asset: src.data.assetId, size, originSpec }
      const ph: ImageNodeType = {
        id: `img_${jobId}`, type: 'image', position: spot, width, height,
        data: { assetId: '', w: src.data.w, h: src.data.h, prompt: src.data.prompt, genSpec, pending: true, upscale: true, upscaleSize: size, jobId, status: 'queued', progress: '放大排队中…' },
      }
      setNodes(ns => [...ns, ph])
      setEdges(es => [...es, { ...edgeBase, id: `out_${jobId}`, source: src.id, target: ph.id, className: 'out' } as Edge])
    } catch (e) {
      showToast(`放大失败：${(e as Error).message}`)
    }
  }, [boardId, setNodes, setEdges, showToast])

  /** Progress of standalone / orphan pending placeholders (enlarge jobs, or retried cards whose source card was deleted). */
  const applyUpscaleUpdates = useCallback((updates: JobInfo[]) => {
    const gone = new Set(updates.filter(u => u.status === 'cancelled').flatMap(u => [`img_${u.id}`, `vid_${u.id}`, `aud_${u.id}`]))
    setNodes(ns => ns.map(n => {
      const info = updates.find(u => `img_${u.id}` === n.id || `vid_${u.id}` === n.id || `aud_${u.id}` === n.id)
      if (!info || gone.has(n.id)) return n
      if (n.type === 'audio') {
        const d = (n as AudioNodeType).data
        if (info.status === 'done' && info.result_asset) {
          const am = info.audio_meta
          const nextSpec = d.genSpec ? { ...d.genSpec, usedSeed: am?.seed } : undefined
          return {
            ...n,
            data: {
              assetId: info.result_asset,
              duration: am?.duration,
              sampleRate: am?.sample_rate,
              channels: am?.channels,
              seed: am?.seed,
              text: d.text,
              voiceDesc: d.voiceDesc,
              label: info.label || am?.model_name || undefined,
              genSpec: nextSpec,
            },
          } as CanvasNode
        }
        return { ...n, data: { ...d, status: info.status, progress: info.progress, error: info.error } } as CanvasNode
      }
      if (n.type === 'video') {
        const d = (n as VideoNodeType).data
        if (info.status === 'done' && info.result_asset) {
          return { ...n, data: { assetId: info.result_asset, w: d.w, h: d.h, prompt: d.prompt, genSpec: d.genSpec, label: info.label || undefined } } as CanvasNode
        }
        return { ...n, data: { ...d, status: info.status, progress: info.progress, error: info.error } } as CanvasNode
      }
      if (n.type !== 'image') return n
      const d = (n as ImageNodeType).data
      if (info.status === 'done' && (info.result_asset || info.result_files?.length)) {
        const w = info.result_w || d.w, h = info.result_h || d.h
        const width = d.upscale
          ? Math.min(MAX_CARD_WIDTH, Math.round((n.width ?? IMAGE_WIDTH) * (Math.max(w, h) / Math.max(d.w, d.h))))
          : Math.max(n.width ?? RESULT_WIDTH, resultWidth(w, h))
        const keepSpec = d.genSpec?.kind === 'upscale' ? d.genSpec.originSpec : d.genSpec
        return { ...n, width, height: Math.round((width * h) / w), data: { assetId: info.result_asset ?? '', resultFiles: info.result_files, w, h, prompt: d.prompt, genSpec: keepSpec, label: info.label || undefined } } as CanvasNode
      }
      return { ...n, data: { ...d, status: info.status, progress: info.progress, error: info.error } } as CanvasNode
    }).filter(n => !gone.has(n.id)))
    if (gone.size) setEdges(es => es.filter(e => !gone.has(e.target)))
    if (updates.some(u => u.status === 'done')) window.dispatchEvent(new Event('fc-usage'))
  }, [setNodes, setEdges])

  const retryNode = useCallback(async (nodeId: string) => {
    const failedNode = nodesRef.current.find(n => n.id === nodeId)
    if (!failedNode || (failedNode.type !== 'image' && failedNode.type !== 'video' && failedNode.type !== 'audio') || !failedNode.data.pending) return
    const spec = failedNode.data.genSpec
    if (!spec) {
      showToast('该失败卡片缺少提交记录，无法直接重试')
      return
    }
    const inEdge = edgesRef.current.find(e => e.target === nodeId)
    const oldJobId = failedNode.data.jobId
    const rewire = (newId: string, newJobId: string) => {
      setEdges(es => es.map(e => {
        if (e.target === nodeId) return { ...e, id: `out_${newJobId}`, target: newId }
        if (e.source === nodeId) return { ...e, source: newId }
        return e
      }))
    }
    try {
      if (spec.kind === 'upscale') {
        const { jobs: [jobId] } = await api.upscale(spec.asset, boardId, spec.size)
        const newId = `img_${jobId}`
        setNodes(ns => ns.map(n => (n.id === nodeId ? ({
          ...n, id: newId,
          data: { ...(n as ImageNodeType).data, jobId, status: 'queued', progress: '放大排队中…', error: null },
        } as CanvasNode) : n)))
        rewire(newId, jobId)
        return
      }
      if (spec.kind === 'image') {
        const parentGen = inEdge ? nodesRef.current.find(n => n.id === inEdge.source && n.type === 'gen') : undefined
        const [jobId] = await api.createJobs({
          board: boardId, node: parentGen?.id ?? null, model: spec.model, ratio: spec.ratio, size: spec.size,
          prompt: spec.prompt, refs: spec.refs, count: 1, quality: spec.quality,
        })
        const newId = `img_${jobId}`
        setNodes(ns => ns.map(n => {
          if (n.id === nodeId) {
            return { ...n, id: newId, data: { ...(n as ImageNodeType).data, jobId, status: 'queued', progress: '', error: null } } as CanvasNode
          }
          if (parentGen && n.id === parentGen.id) {
            const g = n as GenNodeType
            return { ...n, data: {
              ...g.data,
              jobs: [...g.data.jobs.filter((j: JobState) => j.id !== oldJobId && !FINAL.has(j.status)), { id: jobId, status: 'queued', progress: '' }],
              handled: [...g.data.handled, jobId],
            } } as CanvasNode
          }
          return n
        }))
        rewire(newId, jobId)
        return
      }
      if (spec.kind === 'audio') {
        const parentAGen = inEdge ? nodesRef.current.find(n => n.id === inEdge.source && n.type === 'agen') : undefined
        const [jobId] = await api.createAudioJobs({
          board: boardId,
          node: parentAGen?.id ?? null,
          model: spec.model,
          text: spec.text,
          voice_desc: spec.voiceDesc,
          count: 1,
          seed: spec.seed,
          stream_preview: spec.streamPreview,
          options: spec.options,
        })
        const newId = `aud_${jobId}`
        setNodes(ns => ns.map(n => {
          if (n.id === nodeId) {
            return { ...n, id: newId, data: { ...(n as AudioNodeType).data, jobId, status: 'queued', progress: '', error: null } } as CanvasNode
          }
          if (parentAGen && n.id === parentAGen.id) {
            const g = n as AGenNodeType
            return { ...n, data: {
              ...g.data,
              jobs: [...g.data.jobs.filter((j: JobState) => j.id !== oldJobId && !FINAL.has(j.status)), { id: jobId, status: 'queued', progress: '' }],
              handled: [...g.data.handled, jobId],
            } } as CanvasNode
          }
          return n
        }))
        rewire(newId, jobId)
        return
      }
      const parentVGen = inEdge ? nodesRef.current.find(n => n.id === inEdge.source && n.type === 'vgen') : undefined
      const [jobId] = await api.createVideoJobs({
        board: boardId, node: parentVGen?.id ?? null, model: spec.model, prompt: spec.prompt, ratio: spec.ratio, resolution: spec.resolution,
        duration: spec.duration, sound: spec.sound, mode: spec.mode, refs: spec.refs, count: 1,
      })
      const newId = `vid_${jobId}`
      setNodes(ns => ns.map(n => {
        if (n.id === nodeId) {
          return { ...n, id: newId, data: { ...(n as VideoNodeType).data, jobId, status: 'queued', progress: '', error: null } } as CanvasNode
        }
        if (parentVGen && n.id === parentVGen.id) {
          const g = n as VGenNodeType
          return { ...n, data: {
            ...g.data,
            jobs: [...g.data.jobs.filter((j: JobState) => j.id !== oldJobId && !FINAL.has(j.status)), { id: jobId, status: 'queued', progress: '' }],
            handled: [...g.data.handled, jobId],
          } } as CanvasNode
        }
        return n
      }))
      rewire(newId, jobId)
    } catch (e) {
      const msg = (e as Error).message
      patchNode(nodeId, { status: 'failed', error: msg })
      showToast(`重试失败：${msg}`)
    }
  }, [boardId, patchNode, setNodes, setEdges, showToast])

  /** Extract a reusable generation spec from a finished result card (own snapshot first, falling back to wired source card for legacy boards). */
  const resolveRecreateSpec = useCallback((node: CanvasNode): ImageGenSpec | VideoGenSpec | AudioGenSpec | null => {
    if (node.type === 'audio') {
      if (node.data.pending || !node.data.assetId) return null
      if (node.data.genSpec?.kind === 'audio') return node.data.genSpec
      return null
    }
    if (node.type === 'image') {
      if (node.data.pending || !node.data.assetId) return null
      if (node.data.genSpec?.kind === 'image') return node.data.genSpec
      if (node.data.genSpec?.kind === 'upscale' && node.data.genSpec.originSpec) return node.data.genSpec.originSpec
      const inEdge = edgesRef.current.find(e => e.target === node.id)
      const src = inEdge ? nodesRef.current.find(n => n.id === inEdge.source) : undefined
      if (src?.type === 'gen') {
        const { refs, refMetas, prompt } = prepareRefs(src, nodesRef.current, edgesRef.current)
        const m = modelsRef.current.find(x => x.key === src.data.model) ?? modelsRef.current.find(x => x.legacy === src.data.model) ?? modelsRef.current[0]
        const size = m?.sizes.includes(src.data.size) ? src.data.size : (m?.sizes[0] ?? src.data.size)
        return { kind: 'image', model: m?.key ?? src.data.model, prompt, ratio: src.data.ratio, size, quality: pickQuality(m, size, src.data.quality), refs, refMetas, onlyRefs: src.data.onlyRefs }
      }
      return null
    }
    if (node.type === 'video') {
      if (node.data.pending || !node.data.assetId) return null
      if (node.data.genSpec?.kind === 'video') return node.data.genSpec
      const inEdge = edgesRef.current.find(e => e.target === node.id)
      const src = inEdge ? nodesRef.current.find(n => n.id === inEdge.source) : undefined
      if (src?.type === 'vgen') {
        const { refs, refMetas, prompt } = prepareRefs(src, nodesRef.current, edgesRef.current)
        return { kind: 'video', model: src.data.model, prompt, ratio: src.data.ratio, resolution: src.data.resolution, duration: src.data.duration, sound: src.data.sound, mode: src.data.mode, refs, refMetas, onlyRefs: src.data.onlyRefs }
      }
      return null
    }
    return null
  }, [])

  /** Create a new generation card (plus its reference image cards wired in order) near a finished result card. */
  const recreateFrom = useCallback((nodeId: string) => {
    const target = nodesRef.current.find(n => n.id === nodeId)
    if (!target) return
    const spec = resolveRecreateSpec(target)
    if (!spec) {
      showToast('该卡片没有可复用的生成信息')
      return
    }
    if (spec.kind === 'audio') {
      const box = nodeBox(target)
      const spot = findFree(nodesRef.current, target.position.x, target.position.y + box.h + 80, AGEN_WIDTH, AGEN_HEIGHT)
      const agenNode: AGenNodeType = {
        id: uid('a'),
        type: 'agen',
        position: spot,
        width: AGEN_WIDTH,
        height: AGEN_HEIGHT,
        selected: true,
        data: {
          text: spec.text,
          voiceDesc: spec.voiceDesc,
          model: spec.model,
          seed: spec.seed,
          streamPreview: spec.streamPreview,
          count: 1,
          modelOptions: { [spec.model]: { ...spec.options } },
          jobs: [],
          handled: [],
        },
      }
      setNodes(ns => [...ns.map(n => (n.selected ? { ...n, selected: false } : n)), agenNode] as CanvasNode[])
      return
    }
    const refItems = spec.refs.map((assetId, idx) => {
      const meta = spec.refMetas?.[idx]
      return { assetId, w: meta?.w || 1024, h: meta?.h || 1024, name: meta?.name }
    })
    const refGap = 24
    const refColGap = 110
    const refHeights = refItems.map(r => imgHeight(r.w, r.h))
    const refsTotalH = refHeights.length ? refHeights.reduce((a, b) => a + b, 0) + refGap * (refHeights.length - 1) : 0
    const groupW = refItems.length ? IMAGE_WIDTH + refColGap + GEN_WIDTH : GEN_WIDTH
    const groupH = Math.max(GEN_EST_HEIGHT, refsTotalH)
    const box = nodeBox(target)
    const spot = findFree(nodesRef.current, target.position.x, target.position.y + box.h + 80, groupW, groupH)

    const refNodes: ImageNodeType[] = []
    let curY = spot.y + Math.max(0, Math.round((groupH - refsTotalH) / 2))
    refItems.forEach((r, idx) => {
      const h = refHeights[idx]
      refNodes.push({
        id: uid('i'), type: 'image', position: { x: spot.x, y: curY }, width: IMAGE_WIDTH, height: h,
        data: { assetId: r.assetId, w: r.w, h: r.h, prompt: r.name },
      })
      curY += h + refGap
    })
    const genX = refItems.length ? spot.x + IMAGE_WIDTH + refColGap : spot.x
    const genY = spot.y + Math.max(0, Math.round((groupH - GEN_HEIGHT) / 2))
    const refIds = refNodes.length ? refNodes.map(r => `n:${r.id}`) : undefined

    const genNode: GenNodeType | VGenNodeType = spec.kind === 'image'
      ? {
          id: uid('g'), type: 'gen', position: { x: genX, y: genY }, width: GEN_WIDTH, height: GEN_HEIGHT, selected: true,
          data: {
            prompt: spec.prompt, model: spec.model, ratio: spec.ratio, size: spec.size, quality: spec.quality,
            count: 1, jobs: [], handled: [], refIds, onlyRefs: spec.onlyRefs,
          },
        }
      : {
          id: uid('v'), type: 'vgen', position: { x: genX, y: genY }, width: GEN_WIDTH, height: GEN_HEIGHT, selected: true,
          data: {
            prompt: spec.prompt, model: spec.model, ratio: spec.ratio, resolution: spec.resolution,
            duration: spec.duration, sound: spec.sound, mode: spec.mode,
            count: 1, jobs: [], handled: [], refIds, onlyRefs: spec.onlyRefs,
          },
        }
    setNodes(ns => [
      ...ns.map(n => (n.selected ? { ...n, selected: false } : n)),
      ...refNodes,
      genNode,
    ] as CanvasNode[])
    if (refNodes.length) {
      setEdges(es => [...es, ...refNodes.map(r => ({ ...edgeBase, id: uid('e'), source: r.id, target: genNode.id } as Edge))])
    }
  }, [resolveRecreateSpec, setNodes, setEdges, showToast])

  const cancelJobs = useCallback((genId: string) => {
    const node = nodesRef.current.find(n => n.id === genId) as GenNodeType | VGenNodeType | AGenNodeType | undefined
    node?.data.jobs.filter(j => !FINAL.has(j.status)).forEach(j => { api.cancelJob(j.id).catch(() => {}) })
  }, [])

  const cancelNode = useCallback((nodeId: string) => {
    const node = nodesRef.current.find(n => n.id === nodeId)
    if (!node || (node.type !== 'image' && node.type !== 'video' && node.type !== 'audio')) return
    const jobId = node.data.jobId || nodeId.replace(/^(img|vid|aud)_/, '')
    if (!jobId) return
    patchNode(nodeId, { progress: '取消中…' })
    api.cancelJob(jobId).catch(() => {})
  }, [patchNode])

  const applyJobUpdates = useCallback((updates: JobInfo[]) => {
    // Computed from the latest snapshot (not inside a state updater) so edge creation stays idempotent.
    let next = nodesRef.current
    const added: CanvasNode[] = []
    const addedEdges: Edge[] = []
    const removed = new Set<string>()
    for (const info of updates) {
      const idx = next.findIndex(n => n.id === info.node)
      if (idx < 0) continue
      const gen = next[idx] as GenNodeType
      const jobs = gen.data.jobs.map(j => j.id === info.id
        ? { id: j.id, status: info.status, progress: info.progress, error: info.error } : j)
      let handled = gen.data.handled
      const imgId = `img_${info.id}`
      if (next.some(n => n.id === imgId)) {
        if (info.status === 'cancelled') {
          removed.add(imgId)
        } else {
          next = next.map(n => {
            if (n.id !== imgId) return n
            const d = (n as ImageNodeType).data
            if (info.status === 'done' && (info.result_asset || info.result_files?.length)) {
              const w = info.result_w || 1024, h = info.result_h || 1024
              const width = Math.max(n.width ?? RESULT_WIDTH, resultWidth(w, h))
              return { ...n, width, height: Math.round((width * h) / w), data: { assetId: info.result_asset ?? '', resultFiles: info.result_files, w, h, prompt: d.prompt, genSpec: d.genSpec, label: info.label || undefined } } as CanvasNode
            }
            return { ...n, data: { ...d, status: info.status, progress: info.progress, error: info.error } } as CanvasNode
          })
        }
      }
      if (info.status === 'done' && (info.result_asset || info.result_files?.length) && !handled.includes(info.id)) {
        handled = [...handled, info.id]
        if (![...next, ...added].some(n => n.id === imgId)) {
          const w = info.result_w || 1024, h = info.result_h || 1024
          // results go to the first free spot in a column right of the card (earlier results that were moved away leave room)
          const spot = findFree([...next, ...added], gen.position.x + (gen.width ?? GEN_WIDTH) + 110,
            gen.position.y, resultWidth(w, h), resultHeight(w, h, resultWidth(w, h)) + 40)
          added.push({
            id: imgId, type: 'image', position: spot, width: resultWidth(w, h), height: resultHeight(w, h, resultWidth(w, h)),
            data: { assetId: info.result_asset ?? '', resultFiles: info.result_files, w, h, prompt: gen.data.prompt },
          } as ImageNodeType)
          addedEdges.push({ ...edgeBase, id: `out_${info.id}`, source: gen.id, target: imgId, className: 'out' } as Edge)
        }
      }
      next = next.map((n, i) => (i === idx ? ({ ...n, data: { ...n.data, jobs, handled } } as CanvasNode) : n))
    }
    if (removed.size) next = next.filter(n => !removed.has(n.id))
    setNodes(added.length ? [...next, ...added] : next)
    if (removed.size) setEdges(es => es.filter(e => !removed.has(e.target)))
    if (updates.some(u => u.status === 'done')) window.dispatchEvent(new Event('fc-usage'))
    if (addedEdges.length) setEdges(es => [...es, ...addedEdges.filter(e => !es.some(x => x.id === e.id))])
  }, [setNodes, setEdges])

  // Job polling: one request chain (the next round is scheduled when the previous one has finished), slower while the tab
  // is hidden, backing off after errors. Jobs the server does not know any more are marked failed instead of waiting forever.
  useEffect(() => {
    if (!loaded) return
    let stopped = false
    let timer: ReturnType<typeof setTimeout> | undefined
    let failures = 0
    const missing = new Map<string, number>()
    const cardJobs = () => nodesRef.current.flatMap(n => (n.type === 'gen' || n.type === 'vgen' || n.type === 'agen' ? (n as GenNodeType).data.jobs.map(j => ({ ...j, node: n.id })) : []))
    const tick = async () => {
      let delay = document.hidden ? 5000 : 1500
      try {
        const activeCardIds = new Set(cardJobs().filter(j => !FINAL.has(j.status)).map(j => j.id))
        const upIds = nodesRef.current.flatMap(n => {
          const d = (n.type === 'image' || n.type === 'video' || n.type === 'audio') ? n.data : null
          return d && d.pending && d.jobId && !FINAL.has(d.status ?? '') && !activeCardIds.has(d.jobId) ? [d.jobId] : []
        })
        const wanted = [...activeCardIds, ...upIds]
        if (wanted.length) {
          const all: JobInfo[] = []
          for (let i = 0; i < wanted.length; i += 64) all.push(...await api.jobs(wanted.slice(i, i + 64)))
          failures = 0
          const known = new Set(all.map(u => u.id))
          for (const id of wanted) {
            if (known.has(id)) { missing.delete(id); continue }
            const n = (missing.get(id) ?? 0) + 1
            missing.set(id, n)
            if (n >= 4) {
              all.push({ id, node: cardJobs().find(j => j.id === id)?.node ?? null, status: 'failed', progress: '', error: '任务已不存在（服务器上没有这条记录）',
                         result_asset: null, model: '', result_w: null, result_h: null })
              missing.delete(id)
            }
          }
          const mine = new Set(upIds)
          const upUpdates = all.filter(u => mine.has(u.id))
          if (upUpdates.length) applyUpscaleUpdates(upUpdates)
          const jobById = new Map(cardJobs().map(j => [j.id, j]))
          const changed = all.filter(u => {
            if (mine.has(u.id)) return false
            const cur = jobById.get(u.id)
            return cur && (cur.status !== u.status || cur.progress !== u.progress || u.status === 'done')
          })
          const videoCards = new Set(nodesRef.current.filter(n => n.type === 'vgen').map(n => n.id))
          const audioCards = new Set(nodesRef.current.filter(n => n.type === 'agen').map(n => n.id))
          const videoChanged = changed.filter(u => u.node && videoCards.has(u.node))
          const audioChanged = changed.filter(u => u.node && audioCards.has(u.node))
          const imageChanged = changed.filter(u => !(u.node && (videoCards.has(u.node) || audioCards.has(u.node))))
          if (imageChanged.length) applyJobUpdates(imageChanged)
          if (videoChanged.length) applyVideoUpdates(videoChanged)
          if (audioChanged.length) applyAudioUpdates(audioChanged)
        }
      } catch {
        failures++   // transient network error (or the server restarting): back off a little, then try again
        delay = Math.min(15000, 1500 * 2 ** Math.min(failures, 4))
      }
      if (!stopped) timer = setTimeout(tick, delay)
    }
    timer = setTimeout(tick, 1500)
    return () => { stopped = true; if (timer) clearTimeout(timer) }
  }, [loaded, applyJobUpdates, applyUpscaleUpdates, applyVideoUpdates, applyAudioUpdates])

  // ---- canvas wiring
  const isValidConnection = useCallback((c: Connection | Edge) => {
    const s = nodesRef.current.find(n => n.id === c.source)
    const t = nodesRef.current.find(n => n.id === c.target)
    if ((s?.type !== 'image' && s?.type !== 'refset') || (t?.type !== 'gen' && t?.type !== 'vgen')) return false
    if (s.type === 'image' && s.data.resultFiles?.length && !s.data.assetId) return false
    return !edgesRef.current.some(e => e.source === c.source && e.target === c.target)
  }, [])
  const onConnect = useCallback((c: Connection) => setEdges(es => addEdge({ ...edgeBase, ...c }, es)), [setEdges])
  // Releasing a line anywhere on a node (not just on its small handle) connects to it: dragging from a card's
  // left side onto a reference image, or from an image's right side onto a card, both create the same edge.
  const shiftDrag = useRef(false)
  // While Shift is held on an image's output, its whole bundle of lines is "picked up": they leave the original
  // spot and follow the pointer, snapping onto the output of another image when the pointer is over it.
  const [bundle, setBundle] = useState<{ from: string; x: number; y: number; snap: string | null } | null>(null)
  const connectCleanupRef = useRef<(() => void) | null>(null)
  useEffect(() => () => { connectCleanupRef.current?.() }, [])
  const onConnectStart = useCallback((event: MouseEvent | TouchEvent, p: { nodeId: string | null; handleType: string | null }) => {
    connectCleanupRef.current?.()
    shiftDrag.current = 'shiftKey' in event && event.shiftKey
    const a = nodesRef.current.find(n => n.id === p.nodeId)
    if (!shiftDrag.current || p.handleType !== 'source' || a?.type !== 'image' ||
        !edgesRef.current.some(e => e.source === a.id && e.className !== 'out')) return
    const move = (ev: MouseEvent) => {
      const pos = rf.screenToFlowPosition({ x: ev.clientX, y: ev.clientY })
      const id = document.elementFromPoint(ev.clientX, ev.clientY)?.closest('.react-flow__node')?.getAttribute('data-id')
      const b = id && id !== a.id ? nodesRef.current.find(n => n.id === id) : undefined
      const ok = b?.type === 'image' && !!b.data.assetId && !b.data.pending
      setBundle({ from: a.id, x: pos.x, y: pos.y, snap: ok ? b!.id : null })
    }
    const up = () => {
      window.removeEventListener('mousemove', move)
      window.removeEventListener('mouseup', up)
      window.removeEventListener('blur', up)
      window.removeEventListener('pointercancel', up)
      connectCleanupRef.current = null
      setBundle(null)
    }
    connectCleanupRef.current = up
    window.addEventListener('mousemove', move)
    window.addEventListener('mouseup', up)
    window.addEventListener('blur', up)
    window.addEventListener('pointercancel', up)
    const o = rf.getNode(a.id)
    if (o) { const bx = nodeBox(o as CanvasNode); setBundle({ from: a.id, x: o.position.x + bx.w, y: o.position.y + bx.h / 2, snap: null }) }
  }, [rf])
  const shownEdges = useMemo(() => (bundle ? edges.map(e => (e.source === bundle.from && e.className !== 'out' ? { ...e, hidden: true } : e)) : edges), [edges, bundle])
  const bundleLines = (() => {
    if (!bundle) return null
    let hx = bundle.x, hy = bundle.y
    const sn = bundle.snap ? nodes.find(n => n.id === bundle.snap) : undefined
    if (sn) { const b = nodeBox(sn); hx = sn.position.x + b.w; hy = sn.position.y + b.h / 2 }
    const paths: string[] = []
    for (const e of edges) {
      if (e.source !== bundle.from || e.className === 'out') continue
      const t = nodes.find(n => n.id === e.target)
      if (!t) continue
      const tb = nodeBox(t)
      paths.push(getBezierPath({ sourceX: hx, sourceY: hy, sourcePosition: Position.Right, targetX: t.position.x, targetY: t.position.y + tb.h / 2, targetPosition: Position.Left })[0])
    }
    return { paths, hx, hy, snapped: !!sn }
  })()
  const onConnectEnd = useCallback((event: MouseEvent | TouchEvent, state: { isValid: boolean | null; fromNode: { id: string } | null; fromHandle: { type: string } | null }) => {
    const shift = shiftDrag.current
    shiftDrag.current = false
    if (state.isValid || !state.fromNode || !state.fromHandle) return
    const pt = 'changedTouches' in event ? event.changedTouches[0] : event
    const el = document.elementFromPoint(pt.clientX, pt.clientY)?.closest('.react-flow__node')
    const otherId = el?.getAttribute('data-id')
    if (!otherId || otherId === state.fromNode.id) return
    // Shift + drag an image's output onto another image: every card that referenced the first one now references
    // the second, in the same position of its numbering (<Picture N> keeps pointing at the same slot).
    if (shift && state.fromHandle.type === 'source') {
      const a = nodesRef.current.find(n => n.id === state.fromNode!.id)
      const b = nodesRef.current.find(n => n.id === otherId)
      if (a?.type === 'image' && b?.type === 'image' && b.data.assetId && !b.data.pending) {
        const gens = new Set(edgesRef.current.filter(e => e.source === a.id && e.className !== 'out').map(e => e.target))
        if (!gens.size) return
        const had = new Set(edgesRef.current.filter(e => e.source === b.id && gens.has(e.target)).map(e => e.target))
        setEdges(es => es.flatMap(e => {
          if (e.source !== a.id || e.className === 'out' || !gens.has(e.target)) return [e]
          return had.has(e.target) ? [] : [{ ...e, source: b.id, selected: false }]
        }))
        setNodes(ns => ns.map(n => {
          if (!gens.has(n.id) || (n.type !== 'gen' && n.type !== 'vgen') || !n.data.refIds || had.has(n.id)) return n
          return { ...n, data: { ...n.data, refIds: n.data.refIds.map(k => (k === `n:${a.id}` ? `n:${b.id}` : k)) } } as CanvasNode
        }))
        return
      }
    }
    // An image line released on a collection moves the picture into a slot (the one under the pointer when it is
    // empty, else the first empty one, else a new slot); the image's own incoming line is cut.
    const from = nodesRef.current.find(n => n.id === state.fromNode!.id)
    const to = nodesRef.current.find(n => n.id === otherId)
    if (state.fromHandle.type === 'source' && from?.type === 'image' && to?.type === 'refset' && from.data.assetId && !from.data.pending) {
      const { assetId, w, h } = from.data
      const hit = document.elementFromPoint(pt.clientX, pt.clientY)?.closest('.rs-slot')?.getAttribute('data-slot')
      editSlots(to.id, ss => {
        const target = ss.find(s => s.id === hit && !s.assetId) ?? ss.find(s => !s.assetId)
        const fill = { assetId, w, h }
        return target ? ss.map(s => (s.id === target.id ? { ...s, ...fill } : s)) : [...ss, { id: uid('s'), ...fill }]
      })
      setEdges(es => es.filter(e => e.target !== from.id))
      return
    }
    const c: Connection = state.fromHandle.type === 'target'
      ? { source: otherId, target: state.fromNode.id, sourceHandle: null, targetHandle: null }
      : { source: state.fromNode.id, target: otherId, sourceHandle: null, targetHandle: null }
    if (isValidConnection(c)) onConnect(c)
  }, [isValidConnection, onConnect, editSlots, setEdges, setNodes])

  // A box-select that catches no node but crosses some lines selects those lines.
  const marqueeStart = useRef<{ x: number; y: number } | null>(null)
  const onSelectionEnd = useCallback((e: MouseEvent | React.MouseEvent) => {
    const a = marqueeStart.current
    marqueeStart.current = null
    if (!a) return
    const x0 = Math.min(a.x, e.clientX), x1 = Math.max(a.x, e.clientX), y0 = Math.min(a.y, e.clientY), y1 = Math.max(a.y, e.clientY)
    if (x1 - x0 < 4 && y1 - y0 < 4) return
    setTimeout(() => {
      if (rf.getNodes().some(n => n.selected)) return
      const hit = new Set<string>()
      document.querySelectorAll<SVGPathElement>('.react-flow__edge-path').forEach(path => {
        const id = path.closest('.react-flow__edge')?.getAttribute('data-id')
        const m = path.getScreenCTM()
        if (!id || !m) return
        const len = path.getTotalLength()
        const step = Math.max(len / 200, 2)
        for (let l = 0; l <= len; l += step) {
          const pt = path.getPointAtLength(l)
          const x = m.a * pt.x + m.c * pt.y + m.e, y = m.b * pt.x + m.d * pt.y + m.f
          if (x >= x0 && x <= x1 && y >= y0 && y <= y1) { hit.add(id); break }
        }
      })
      if (hit.size) setEdges(es => es.map(ed => ({ ...ed, selected: hit.has(ed.id) })))
    }, 0)
  }, [rf, setEdges])

  // While a box-select is being dragged, React Flow also selects the lines between the boxed nodes; ignore that.
  const handleEdgesChange = useCallback((changes: EdgeChange[]) => {
    if (readOnlyRef.current) {
      const allowed = changes.filter(c => c.type === 'select')
      if (allowed.length) onEdgesChange(marqueeStart.current ? allowed.filter(c => !c.selected) : allowed)
      return
    }
    onEdgesChange(marqueeStart.current ? changes.filter(c => !(c.type === 'select' && c.selected)) : changes)
  }, [onEdgesChange])

  const duplicate = useCallback((id: string) => cloneGens([id]), [cloneGens])
  // Read from refs (not from state) so these functions, and with them the context value, stay the same while nodes are
  // dragged; a card that needs fresh numbers re-renders from its own signature of incoming lines (see useRefSignature).
  const refsOf = useCallback((genId: string) => {
    const gen = nodesRef.current.find(n => n.id === genId) as GenNodeType | undefined
    return numberedRefs(gen?.data.refIds, collectRefs(genId, nodesRef.current, edgesRef.current))
  }, [])
  const refCount = useCallback((genId: string) => collectRefs(genId, nodesRef.current, edgesRef.current).length, [])

  // One request per card at a time: the button answers at once ("提交中…") and a second click while it is on its way is ignored
  const once = useCallback((run: (id: string) => Promise<void>) => async (genId: string) => {
    if (readOnlyRef.current) return
    if (submittingRef.current.has(genId)) return
    submittingRef.current.add(genId)
    setSubmitting(new Set(submittingRef.current))
    try { await run(genId) } finally {
      submittingRef.current.delete(genId)
      setSubmitting(new Set(submittingRef.current))
    }
  }, [])
  const generateOnce = useMemo(() => once(generate), [once, generate])
  const generateVideoOnce = useMemo(() => once(generateVideo), [once, generateVideo])
  const generateAudioOnce = useMemo(() => once(generateAudio), [once, generateAudio])
  const retryOnce = useMemo(() => once(retryNode), [once, retryNode])

  const editAudio = useCallback((id: string) => {
    const node = nodesRef.current.find(n => n.id === id && n.type === 'audio') as AudioNodeType | undefined
    if (!node || node.data.pending || !node.data.assetId) return
    setAudioEditId(id)
  }, [])

  const audioEditNode = audioEditId ? nodes.find((n): n is AudioNodeType => n.id === audioEditId && n.type === 'audio') : undefined
  const saveAudioEdit = useCallback((src: AudioNodeType, result: AudioEditorSaveResult, edit: AudioEditData, saveAsNew: boolean) => {
    const label = src.data.label?.replace(/\s*·\s*已编辑$/, '') || '已编辑音频'
    if (!saveAsNew) {
      setNodes(ns => ns.map(n => (n.id === src.id ? ({
        ...n,
        data: {
          ...n.data,
          assetId: result.id,
          duration: result.duration,
          sampleRate: result.sampleRate,
          channels: result.channels,
          audioEdit: edit,
          label,
        },
      } as CanvasNode) : n)))
      setAudioEditId(null)
      showToast('已更新音频卡片')
      return
    }
    const spot = findFree(nodesRef.current, src.position.x + nodeBox(src).w + 80, src.position.y, AUDIO_WIDTH, AUDIO_HEIGHT + 30)
    const nextNode: AudioNodeType = {
      id: uid('aud_'),
      type: 'audio',
      position: spot,
      width: AUDIO_WIDTH,
      height: AUDIO_HEIGHT,
      selected: true,
      data: {
        assetId: result.id,
        fileName: src.data.fileName,
        duration: result.duration,
        sampleRate: result.sampleRate,
        channels: result.channels,
        seed: src.data.seed,
        text: src.data.text,
        voiceDesc: src.data.voiceDesc,
        label,
        genSpec: src.data.genSpec,
        audioEdit: edit,
      },
    }
    setNodes(ns => [...ns.map(n => (n.selected ? { ...n, selected: false } : n)), nextNode] as CanvasNode[])
    setEdges(es => [...es, { ...edgeBase, id: uid('e'), source: src.id, target: nextNode.id, className: 'out' } as Edge])
    setAudioEditId(null)
    showToast('已保存为新音频卡片')
  }, [setNodes, setEdges, showToast])

  const editImage = useCallback(async (id: string) => {
    const node = nodesRef.current.find(n => n.id === id && n.type === 'image') as ImageNodeType | undefined
    if (!node || node.data.pending || !node.data.assetId) return
    const request = ++markupRequest.current
    if (node.data.compose) {
      openComposeEdit(node)
      return
    }
    const layers = node.data.markup ? [] : flowResultLayers(node.data)
    try {
      const base = layers.length ? await snapshotFlowLayers(node.data, layers) : node.data.assetId
      if (markupRequest.current === request) setMarkupFor({ id, base })
    } catch (error) {
      if (markupRequest.current === request) showToast(`打开编辑失败：${(error as Error).message}`)
    }
  }, [openComposeEdit, showToast])

  const actions = useMemo<CanvasActions>(() => ({
    submitting, models, maxCount, patchNode, editSlots, dissolve, generate: generateOnce, generateVideo: generateVideoOnce, generateAudio: generateAudioOnce, retryNode: retryOnce, cancelNode, recreateFrom, cancelJobs, duplicate, continueFrom, editImage, editAudio, preview: setPreviewId, refCount, refsOf,
  }), [submitting, models, maxCount, patchNode, editSlots, dissolve, generateOnce, generateVideoOnce, generateAudioOnce, retryOnce, cancelNode, recreateFrom, cancelJobs, duplicate, continueFrom, editImage, editAudio, refCount, refsOf])

  const wasRightDrag = (e: { clientX: number; clientY: number }) => {
    const d = rightDown.current
    rightDown.current = null
    return !!d && Math.hypot(e.clientX - d.x, e.clientY - d.y) > 5
  }

  const onNodeContextMenu = useCallback((e: React.MouseEvent, node: CanvasNode) => {
    const target = e.target as HTMLElement | null
    if (target?.closest('input, textarea, [contenteditable="true"]')) return
    e.preventDefault()
    e.stopPropagation()
    if (wasRightDrag(e)) return
    setDropMenu(null)
    if (!node.selected) {
      setNodes(ns => ns.map(n => (n.selected === (n.id === node.id) ? n : { ...n, selected: n.id === node.id })))
    }
    setCtxMenu({ kind: 'node', x: e.clientX, y: e.clientY, nodeId: node.id })
  }, [setNodes])

  const onSelectionContextMenu = useCallback((e: React.MouseEvent) => {
    e.preventDefault()
    e.stopPropagation()
    if (wasRightDrag(e)) return
    setDropMenu(null)
    setCtxMenu({ kind: 'selection', x: e.clientX, y: e.clientY })
  }, [])

  // ReactFlow skips onPaneContextMenu when panOnDrag includes button 2 (right-drag pan),
  // so handle blank-canvas right-click here after filtering out drags and UI overlays.
  const onBoardContextMenu = useCallback((e: React.MouseEvent) => {
    const target = e.target as HTMLElement | null
    if (!target) return
    if (!target.closest('.react-flow, .empty')) return
    if (target.closest('.react-flow__node, .react-flow__nodesselection, .react-flow__panel, .react-flow__controls, .react-flow__minimap, .selbar, .ctx-menu, .drop-menu, input, textarea, [contenteditable="true"]')) return
    e.preventDefault()
    if (wasRightDrag(e)) return
    setDropMenu(null)
    setCtxMenu({ kind: 'pane', x: e.clientX, y: e.clientY, flowPos: rf.screenToFlowPosition({ x: e.clientX, y: e.clientY }) })
  }, [rf])

  const ctxMenuView = useMemo((): { x: number; y: number; title?: string; items: ContextMenuItem[] } | null => {
    if (!ctxMenu) return null
    if (ctxMenu.kind === 'pane') {
      const at = ctxMenu.flowPos
      return {
        x: ctxMenu.x,
        y: ctxMenu.y,
        title: '新建卡片',
        items: [
          { label: '新建白板', icon: <WhiteboardIcon />, shortcut: 'W', onClick: () => { void addWhiteboard(at) } },
          { label: '图片生成卡片', icon: <BananaIcon />, shortcut: 'A', disabled: !models.length, onClick: () => addGenCard(at) },
          { label: '视频生成卡片', icon: <VideoIcon />, shortcut: 'V', onClick: () => addVideoCard(at) },
          { label: '音频生成卡片', icon: <AudioIcon />, shortcut: 'S', onClick: () => addAudioCard(at) },
          { label: '集合卡片', icon: <CollectionIcon />, shortcut: 'R', onClick: () => { addRefset([], at) } },
          { sep: true },
          { label: '上传图片', icon: <ImageIcon />, shortcut: 'U', onClick: () => { uploadAtRef.current = at; fileInput.current?.click() } },
        ],
      }
    }
    const selectedAll = nodes.filter(n => n.selected)
    const clicked = ctxMenu.kind === 'node' ? nodes.find(n => n.id === ctxMenu.nodeId) : undefined
    const active = ctxMenu.kind === 'selection'
      ? selectedAll
      : (clicked?.selected && selectedAll.length > 1 ? selectedAll : clicked ? [clicked] : [])
    if (!active.length) return null

    if (active.length > 1) {
      const imgs = active.filter((n): n is ImageNodeType => n.type === 'image' && !n.data.pending && !!n.data.assetId)
      const items: ContextMenuItem[] = []
      if (imgs.length >= 1) {
        items.push(
          { label: '复制图片', icon: <CopyIcon />, shortcut: 'Ctrl+C', onClick: () => copyImages(imgs) },
          { label: '作为参考', icon: <BananaIcon />, onClick: () => continueFrom(imgs.map(n => n.id)) },
        )
      }
      if (imgs.length >= 2) {
        items.push(
          { label: '合并为集合', icon: <CollectionIcon />, onClick: () => mergeIntoRefset(imgs.map(n => n.id)) },
          { label: '图片合成', icon: <LayersIcon />, onClick: () => openCompose(imgs.map(n => n.id)) },
        )
      }
      if (items.length) items.push({ sep: true })
      items.push({
        label: `删除所选 (${active.length})`,
        icon: <TrashIcon />,
        danger: true,
        shortcut: 'Del',
        onClick: () => { void rf.deleteElements({ nodes: active.map(n => ({ id: n.id })) }) },
      })
      return { x: ctxMenu.x, y: ctxMenu.y, title: `已选 ${active.length} 张卡片`, items }
    }

    const node = active[0]
    const delItem: ContextMenuItem = {
      label: '删除',
      icon: <TrashIcon />,
      danger: true,
      shortcut: 'Del',
      onClick: () => { void rf.deleteElements({ nodes: [{ id: node.id }] }) },
    }
    if (node.type === 'image') {
      if (node.data.pending || !node.data.assetId) {
        return { x: ctxMenu.x, y: ctxMenu.y, items: [delItem] }
      }
      const d = node.data
      const canRecreate = !!resolveRecreateSpec(node)
      return {
        x: ctxMenu.x,
        y: ctxMenu.y,
        items: [
          {
            label: d.whiteboard ? '编辑白板' : '编辑',
            icon: d.compose ? <LayersIcon /> : <MarkIcon />,
            onClick: () => editImage(node.id),
          },
          { label: '下载', icon: <DownloadIcon />, href: downloadUrl(d.assetId, d.prompt || d.label) },
          { label: '作为参考', icon: <BananaIcon />, onClick: () => continueFrom([node.id]) },
          ...(canRecreate ? [{ label: '生成同款', icon: <SparkleIcon />, onClick: () => recreateFrom(node.id) }] : []),
          {
            label: '复制图片',
            icon: <CopyIcon />,
            shortcut: 'Ctrl+C',
            onClick: () => copyImages([node]),
          },
          { label: '复制卡片', icon: <CopyIcon />, shortcut: 'Ctrl+D', onClick: () => duplicate(node.id) },
          { sep: true },
          delItem,
        ],
      }
    }
    if (node.type === 'video') {
      const items: ContextMenuItem[] = []
      if (!node.data.pending && node.data.assetId) {
        if (resolveRecreateSpec(node)) {
          items.push({ label: '生成同款', icon: <SparkleIcon />, onClick: () => recreateFrom(node.id) })
        }
        items.push(
          { label: '复制卡片', icon: <CopyIcon />, shortcut: 'Ctrl+D', onClick: () => duplicate(node.id) },
          { label: '下载', icon: <DownloadIcon />, href: downloadUrl(node.data.assetId, node.data.prompt || node.data.label) },
          { sep: true },
        )
      }
      items.push(delItem)
      return { x: ctxMenu.x, y: ctxMenu.y, items }
    }
    if (node.type === 'audio') {
      const items: ContextMenuItem[] = []
      if (!node.data.pending && node.data.assetId) {
        items.push({ label: node.data.audioEdit ? '再次编辑' : '编辑音频', icon: <WaveIcon />, onClick: () => editAudio(node.id) })
        if (resolveRecreateSpec(node)) {
          items.push({ label: '生成同款', icon: <SparkleIcon />, onClick: () => recreateFrom(node.id) })
        }
        items.push(
          { label: '复制卡片', icon: <CopyIcon />, shortcut: 'Ctrl+D', onClick: () => duplicate(node.id) },
          { label: '下载', icon: <DownloadIcon />, href: downloadUrl(node.data.assetId, node.data.text || node.data.fileName || node.data.label) },
          { sep: true },
        )
      }
      items.push(delItem)
      return { x: ctxMenu.x, y: ctxMenu.y, items }
    }
    if (node.type === 'gen' || node.type === 'agen' || node.type === 'vgen') {
      return {
        x: ctxMenu.x,
        y: ctxMenu.y,
        items: [
          { label: '复制卡片', icon: <CopyIcon />, shortcut: 'Ctrl+D', onClick: () => duplicate(node.id) },
          { sep: true },
          delItem,
        ],
      }
    }
    if (node.type === 'refset') {
      return {
        x: ctxMenu.x,
        y: ctxMenu.y,
        items: [
          { label: '添加空槽位', icon: <CollectionIcon />, onClick: () => editSlots(node.id, ss => [...ss, { id: uid('s') }]) },
          { label: '解散集合', icon: <ImageIcon />, onClick: () => dissolve(node.id) },
          { sep: true },
          delItem,
        ],
      }
    }
    return { x: ctxMenu.x, y: ctxMenu.y, items: [delItem] }
  }, [ctxMenu, nodes, models.length, addWhiteboard, addGenCard, addVideoCard, addAudioCard, addRefset, continueFrom, copyImages, mergeIntoRefset, openCompose, editImage, editAudio, recreateFrom, resolveRecreateSpec, duplicate, editSlots, dissolve, rf])

  const selectedImages = nodes.filter(n => n.selected && n.type === 'image' && !n.data.pending && n.data.assetId)
  const selectedImageIsWhiteboard = !!(selectedImages[0] as ImageNodeType | undefined)?.data.whiteboard
  const selectedImageIsEdited = !!(selectedImages[0] as ImageNodeType | undefined)?.data.markup
  const viewport = useViewport()
  const selBar = (() => {
    if (!selectedImages.length) return null
    let x1 = Infinity, y1 = Infinity, x2 = -Infinity, y2 = -Infinity
    for (const n of selectedImages) {
      const b = nodeBox(n)
      x1 = Math.min(x1, n.position.x); y1 = Math.min(y1, n.position.y)
      x2 = Math.max(x2, n.position.x + b.w); y2 = Math.max(y2, n.position.y + b.h)
    }
    const below = y2 * viewport.zoom + viewport.y + 14
    const above = y1 * viewport.zoom + viewport.y - 14 - 46
    return {
      left: Math.min(Math.max(((x1 + x2) / 2) * viewport.zoom + viewport.x, 230), innerWidth - 230),
      top: below + 46 > innerHeight - 80 ? Math.max(8, above) : below,
    }
  })()

  const audioSel = nodes.filter((n): n is AudioNodeType => n.type === 'audio' && !!n.selected && !n.data.pending && !!n.data.assetId)
  const audioBar = (() => {
    if (audioSel.length !== 1 || selectedImages.length) return null
    const n = audioSel[0]
    const b = nodeBox(n)
    const below = (n.position.y + b.h) * viewport.zoom + viewport.y + 14
    const above = n.position.y * viewport.zoom + viewport.y - 14 - 46
    return {
      node: n,
      left: Math.min(Math.max(((n.position.x + b.w / 2) * viewport.zoom) + viewport.x, 190), innerWidth - 190),
      top: below + 46 > innerHeight - 80 ? Math.max(8, above) : below,
    }
  })()

  const onDrop = (e: React.DragEvent) => {
    e.preventDefault()
    if (readOnlyRef.current) return
    const files = Array.from(e.dataTransfer.files)
    if (files.length) placeImages(files, rf.screenToFlowPosition({ x: e.clientX, y: e.clientY }), { x: e.clientX, y: e.clientY })
  }

  if (loadError) return <div className="center-msg">打开画板失败：{loadError} <button onClick={onBack}>返回</button></div>

  return (
    <CanvasContext.Provider value={actions}>
      <div
        className={`board${bundle ? ' lifting' : ''}${readOnly ? ' readonly' : ''}`}
        onDrop={onDrop}
        onDragOver={e => e.preventDefault()}
        onPointerDownCapture={e => { if (e.button === 2) rightDown.current = { x: e.clientX, y: e.clientY } }}
        onContextMenu={readOnly ? e => e.preventDefault() : onBoardContextMenu}
      >
        <ReactFlow
          nodes={nodes} edges={shownEdges} nodeTypes={nodeTypes} edgeTypes={edgeTypes}
          onNodesChange={handleNodesChange} onEdgesChange={handleEdgesChange}
          onNodeDragStart={onNodeDragStart} onNodeDragStop={onNodeDragStop}
          onNodeClick={e => {
            const t = e.target as HTMLElement | null
            if (!t?.closest('input, textarea, select, [contenteditable="true"], .status-out')) {
              getSelection()?.removeAllRanges()
            }
          }}
          nodesDraggable={!readOnly} nodesConnectable={!readOnly}
          onConnect={readOnly ? undefined : onConnect} onConnectStart={readOnly ? undefined : onConnectStart} onConnectEnd={readOnly ? undefined : onConnectEnd} isValidConnection={isValidConnection}
          onMoveStart={() => setCtxMenu(null)}
          onMoveEnd={(_e, vp) => { viewportRef.current = vp; saveLocalViewport(boardId, vp) }}
          onNodeContextMenu={readOnly ? undefined : onNodeContextMenu}
          onSelectionContextMenu={readOnly ? undefined : onSelectionContextMenu}
          minZoom={0.1} maxZoom={2} selectionOnDrag selectionMode={SelectionMode.Partial} panOnDrag={[1, 2]} panActivationKeyCode="Space"
          selectionKeyCode={null} multiSelectionKeyCode={['Shift', 'Meta', 'Control']}
          onSelectionStart={e => { marqueeStart.current = { x: e.clientX, y: e.clientY } }} onSelectionEnd={onSelectionEnd}
          elevateEdgesOnSelect onDelete={readOnly ? undefined : onDeleted}
          deleteKeyCode={readOnly ? null : ['Delete', 'Backspace']} proOptions={{ hideAttribution: true }}
          colorMode="dark" fitView={false}
        >
          <Background variant={BackgroundVariant.Dots} gap={22} size={1.4} />
          <Controls showInteractive={false}>
            <ControlButton className={snapOn ? 'on' : ''} onClick={toggleSnap}
                           title={snapOn ? '自动对齐：已开启（拖动节点时吸附到其他节点的边缘和中心）' : '自动对齐：已关闭（点击开启）'}>
              <svg viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" strokeWidth="1.4" strokeLinecap="round">
                <path d="M2 1.5v13M14 1.5v13" /><rect x="4.5" y="3.5" width="7" height="3" rx="1" /><rect x="3.5" y="9.5" width="9" height="3" rx="1" />
              </svg>
            </ControlButton>
          </Controls>
          {snapOn && (
            <ViewportPortal>
              {guides.v.map((g, i) => <div key={`v${i}`} className="guide" style={{ left: g.x, top: g.y1, width: 0, height: g.y2 - g.y1 }} />)}
              {guides.h.map((g, i) => <div key={`h${i}`} className="guide" style={{ left: g.x1, top: g.y, width: g.x2 - g.x1, height: 0 }} />)}
            </ViewportPortal>
          )}
          {bundleLines && (
            <ViewportPortal>
              <svg style={{ position: 'absolute', left: 0, top: 0, width: 1, height: 1, overflow: 'visible', pointerEvents: 'none' }}>
                {bundleLines.paths.map((d, i) => <path key={i} d={d} fill="none" stroke="var(--accent)" strokeWidth={2.5} strokeDasharray={bundleLines.snapped ? undefined : '7 5'} />)}
                <circle cx={bundleLines.hx} cy={bundleLines.hy} r={bundleLines.snapped ? 9 : 7} fill="var(--accent)" stroke="#10140a" strokeWidth={2} />
              </svg>
            </ViewportPortal>
          )}
          <MiniMap pannable zoomable nodeStrokeWidth={2} />
          <Panel position="top-left" className="toolbar">
            <button className="brand-btn" onClick={onBack} title="返回画板列表"><BrandMark size={32} /></button>
            <input className="board-name" value={name} readOnly={readOnly} onChange={e => !readOnly && setName(e.target.value)}
                   onBlur={() => { if (!readOnly && name.trim()) api.renameBoard(boardId, name.trim()).catch(e => showToast(`重命名失败：${(e as Error).message}`, true)) }} />
            {lockMode === 'writer' && (
              <span className={`save ${saveState}`}>{saveState === 'saved' ? '已保存' : saveState === 'saving' ? '保存中…' : saveState === 'conflict' ? '编辑冲突' : '保存失败'}</span>
            )}
            {lockMode === 'readonly' && (
              <button className="lock-pill locked" onClick={() => void acquireOrTakeover(true)}
                      title={`该用户正在另一处编辑${holderIp ? `（${holderIp === '127.0.0.1' ? '本机' : holderIp}）` : ''}，当前为访客只读模式（自动同步最新画面）。点击可接管编辑权`}>
                <LockIcon size={13} /> 访客只读 · 接管编辑
              </button>
            )}
            {lockMode === 'available' && (
              <button className="lock-pill free" onClick={() => void acquireOrTakeover(false)}
                      title="原编辑窗口已离开，点击可进入编辑模式">
                <UnlockIcon size={13} /> 访客只读 · 点击编辑
              </button>
            )}
            {lockMode === 'lost' && (
              <span className="save error"><LockIcon size={13} /> 编辑权已变更</span>
            )}
          </Panel>
          <Panel position="top-right" className="toolbar who"><UsageBadge /><CloudBadge /><UserMenu readOnly={readOnly} /></Panel>
          {layersOpen && <LayersPanel nodes={nodes} onClose={() => setLayersOpen(false)} onFocus={focusNode} />}
          <Panel position="bottom-center" className="dock">
            {!readOnly ? (
              <>
                <button className="primary" onClick={() => addGenCard()} disabled={!models.length} title="新建图片生成卡片（A）">
                  <BananaIcon /> 图片生成 <kbd>A</kbd>
                </button>
                <button onClick={() => addVideoCard()} title="新建视频生成卡片（V）：用小云雀 / LibTV / Lovart 生成视频，可连图作为首帧、尾帧或参考图">
                  <VideoIcon /> 视频生成 <kbd>V</kbd>
                </button>
                <button onClick={() => addAudioCard()} title="新建音频生成卡片（S）：使用本地 Qwen3-TTS / Breeze TTS 2 生成语音，支持变速变调编辑">
                  <AudioIcon /> 音频生成 <kbd>S</kbd>
                </button>
                <button onClick={() => addRefset()} title="新建参考集合（R）：把多张参考图放在一起，连给任意图片生成卡片">
                  <CollectionIcon /> 参考集合 <kbd>R</kbd>
                </button>
                <button onClick={() => void addWhiteboard()} title="新建白板（W）：可涂鸦、写字的空白画布卡片">
                  <WhiteboardIcon /> 白板 <kbd>W</kbd>
                </button>
                <span className="sep" />
                <button onClick={fitAll} title="适应画面（F）">适应画面 <kbd>F</kbd></button>
                <button className={layersOpen ? 'on' : ''} onClick={() => setLayersOpen(o => !o)} title="图层（L）">图层 <kbd>L</kbd></button>
                <span className="sep" />
                <button className={libOpen ? 'on' : ''} onClick={() => setLibOpen(true)} title="回收站：之前生成和上传的内容，可下载或再次放到画布上（会不定期清理）">
                  回收站{busyUploads ? `（${busyUploads}）` : ''}
                </button>
              </>
            ) : (
              <>
                <span className="dock-lock-hint">
                  <LockIcon size={14} /> {lockMode === 'available' ? '访客只读（可点击进入编辑）' : `访客只读中${holderIp ? ` · ${holderIp === '127.0.0.1' ? '本机' : holderIp} 编辑中` : ''}`}
                </span>
                <span className="sep" />
                <button onClick={fitAll} title="适应画面（F）">适应画面 <kbd>F</kbd></button>
                <button className={layersOpen ? 'on' : ''} onClick={() => setLayersOpen(o => !o)} title="图层（L）">图层 <kbd>L</kbd></button>
                <span className="sep" />
                {lockMode === 'available' ? (
                  <button className="primary" onClick={() => void acquireOrTakeover(false)}><UnlockIcon size={14} /> 进入编辑</button>
                ) : (
                  <button onClick={() => void acquireOrTakeover(true)}><LockIcon size={14} /> 接管编辑</button>
                )}
              </>
            )}
            <input ref={fileInput} type="file" accept="image/*" multiple hidden
                   onChange={e => { const at = uploadAtRef.current; uploadAtRef.current = undefined; placeImages(Array.from(e.target.files ?? []), at); e.target.value = '' }} />
          </Panel>
          {modelError && (
            <Panel position="top-center" className="banner">
              无法读取模型列表：{modelError} <button onClick={loadModels}>重试</button>
            </Panel>
          )}
        </ReactFlow>
        {loaded && nodes.length === 0 && (
          <div className="empty">
            {readOnly ? '当前画板暂无内容（访客只读模式）' : <>点「＋ 图片生成」写提示词开始生成<br />也可以把图片拖进来、或 Ctrl+V 粘贴，再从图片右侧圆点连线到卡片作为参考图</>}
          </div>
        )}
        {!readOnly && libOpen && <Library onClose={closeLib} onPlace={placeAsset} onPreview={setPreviewId} />}
        {!readOnly && selBar && (
          <div className="selbar selbar-float" style={{ left: selBar.left, top: selBar.top }}>
            已选 {selectedImages.length} 张图
            <button className="primary" onClick={() => continueFrom(selectedImages.map(n => n.id))}
                    title="在右侧新建一张图片生成卡片，并把选中的图作为它的参考图（已连好线）">
              <BananaIcon />作为参考
            </button>
            {selectedImages.length === 1 && resolveRecreateSpec(selectedImages[0]) && (
              <button onClick={() => recreateFrom(selectedImages[0].id)}
                      title="在附近新建一张相同参数的生成卡片，并附带原参考图">
                <SparkleIcon />生成同款
              </button>
            )}
            {selectedImages.length === 1 && (selectedImages[0] as ImageNodeType).data.compose ? (
              <button onClick={() => openComposeEdit(selectedImages[0] as ImageNodeType)}
                      title="继续编辑合成图层和遮罩，保存后更新这张卡片">
                <LayersIcon />再次编辑
              </button>
            ) : selectedImages.length === 1 && (
              <button onClick={() => void editImage(selectedImages[0].id)}
                      title={selectedImageIsWhiteboard ? '在白板上涂鸦、写字或调整比例，保存后更新这张卡片' : selectedImageIsEdited ? '继续编辑裁剪和标记，保存后更新这张卡片' : '裁剪图片或添加标记，保存为新卡片'}>
                <MarkIcon />{selectedImageIsWhiteboard ? '编辑白板' : selectedImageIsEdited ? '再次编辑' : '添加编辑'}
              </button>
            )}
            {selectedImages.length === 1 && upscale.enabled && (() => {
              // the next step above the picture's current size (an image that is already 4K offers 6K, a 6K one nothing)
              const d = (selectedImages[0] as ImageNodeType).data
              const next: UpscaleOption | undefined = upscale.options.find(o => o.target > Math.max(d.w, d.h) * 1.02)
              return next && (
                <button onClick={() => void upscaleImage(selectedImages[0].id, next.size)} title={`用 ComfyUI 把这张图放大到 ${next.size}（长边 ${next.target} 像素），结果放在右边的新图里`}>
                  放大到 {next.size}
                </button>
              )
            })()}
            {selectedImages.length === 1 ? (() => {
              const selImg = selectedImages[0] as ImageNodeType
              return <a className="btn" href={downloadUrl(selImg.data.assetId, selImg.data.prompt || selImg.data.label)} title="下载原图">下载</a>
            })() : (
              <>
                <button onClick={() => mergeIntoRefset(selectedImages.map(n => n.id))} title="把选中的图放进一个参考集合，之后可一次连给多个图片生成卡片">
                  <CollectionIcon />合并为集合
                </button>
                <span className="selbar-sep" aria-hidden />
                <button onClick={() => openCompose(selectedImages.map(n => n.id))} title="将选中的多张图片叠加合成，并用遮罩控制各层可见区域">
                  <LayersIcon />图片合成
                </button>
              </>
            )}
          </div>
        )}
        {!readOnly && audioBar && (
          <div className="selbar selbar-float" style={{ left: audioBar.left, top: audioBar.top }}>
            <button className="primary" onClick={() => editAudio(audioBar.node.id)} title="打开配音变速变调工作台（PR 时间重映射）">
              <WaveIcon />{audioBar.node.data.audioEdit ? '再次编辑' : '编辑音频'}
            </button>
            {resolveRecreateSpec(audioBar.node) && (
              <button onClick={() => recreateFrom(audioBar.node.id)} title="在附近新建一张相同参数的音频生成卡片">
                <SparkleIcon />生成同款
              </button>
            )}
            <a className="btn" href={downloadUrl(audioBar.node.data.assetId, audioBar.node.data.text || audioBar.node.data.fileName || audioBar.node.data.label)} title="下载音频">下载</a>
          </div>
        )}
        {markupNode && markupFor && (
          <MarkupEditor
            markup={markupNode.data.markup ?? { base: markupFor.base, w: markupNode.data.w, h: markupNode.data.h, shapes: [] }}
            inPlace={!!markupNode.data.markup}
            whiteboard={!!markupNode.data.whiteboard}
            onClose={() => setMarkupFor(null)}
            onSave={(info, mk) => saveMarkup(markupNode, info, mk)} />
        )}
        {composeDraft && (
          <ComposeEditor
            compose={composeDraft.data}
            inPlace={!!composeDraft.nodeId}
            onClose={() => setComposeDraft(null)}
            onSave={saveCompose} />
        )}
        {audioEditNode && (
          <AudioEditor
            assetId={audioEditNode.data.assetId}
            fileName={audioEditNode.data.fileName || `${audioEditNode.data.label || 'voiceover'}.wav`}
            initialEdit={audioEditNode.data.audioEdit}
            inPlace={!!audioEditNode.data.audioEdit}
            onClose={() => setAudioEditId(null)}
            onSave={(res, edit, saveAsNew) => saveAudioEdit(audioEditNode, res, edit, saveAsNew)}
          />
        )}
        {toast && <div key={toast.n} className={`toast${toast.err ? ' err' : ''}`}>{toast.text}</div>}
        {dropMenu && (
          <>
            <div className="drop-backdrop" onPointerDown={() => setDropMenu(null)} />
            <div className="drop-menu" style={{ left: Math.max(8, Math.min(dropMenu.x, innerWidth - 292)), top: Math.max(8, Math.min(dropMenu.y, innerHeight - 150)) }}>
              <div className="dm-title">放入 {dropMenu.files.length} 张图片</div>
              <button onClick={() => { void addImages(dropMenu.files, dropMenu.at); setDropMenu(null) }}>
                <ImageIcon className="ico-image" /><span>散开<small>每张一个图片节点</small></span>
              </button>
              <button className="primary" onClick={() => { addAsRefset(dropMenu.files, dropMenu.at); setDropMenu(null) }}>
                <CollectionIcon /><span>集合<small>放进一个参考集合</small></span>
              </button>
            </div>
          </>
        )}
        {ctxMenuView && (
          <ContextMenu
            x={ctxMenuView.x}
            y={ctxMenuView.y}
            title={ctxMenuView.title}
            items={ctxMenuView.items}
            onClose={() => setCtxMenu(null)}
          />
        )}
        {clipHelpOpen && <ClipboardHelpModal onClose={() => setClipHelpOpen(false)} />}
        {previewId && (() => {
          const pn = nodes.find(n => (n.type === 'image' || n.type === 'video' || n.type === 'audio') && n.data.assetId === previewId)
          const pname = pn?.type === 'audio' ? (pn.data.text || pn.data.fileName || pn.data.label) : (pn?.type === 'image' || pn?.type === 'video') ? (pn.data.prompt || pn.data.label) : undefined
          return (
            <div className="lightbox" onClick={() => setPreviewId(null)}>
              <img src={assetUrl(previewId)} alt="" />
              <a href={downloadUrl(previewId, pname)} onClick={e => e.stopPropagation()}>下载原图</a>
            </div>
          )
        })()}
        {lockMode === 'lost' && (
          <div className="modal-back">
            <div className="modal wide" onMouseDown={e => e.stopPropagation()}>
              <strong><LockIcon size={16} /> 画板编辑权已变更，当前改动未保存</strong>
              <p className="conflict-msg">
                这块画板在另一处{holderIp ? `（${holderIp === '127.0.0.1' ? '本机' : holderIp}）` : ''}被修改或接管了编辑权。
                为避免覆盖对方的内容，当前页面已停止保存，你刚才的改动仍安全保留在当前页面中。
              </p>
              <div className="modal-actions">
                <button type="button" disabled={conflictSaving} onClick={() => void refreshAfterConflict()}>放弃本地改动并刷新</button>
                <button type="button" className="primary" disabled={conflictSaving} onClick={() => void saveConflictAsCopy()}>
                  {conflictSaving ? '正在另存…' : '另存为新画板（推荐）'}
                </button>
              </div>
            </div>
          </div>
        )}
      </div>
    </CanvasContext.Provider>
  )
}

export default function Board(props: BoardProps) {
  return <ReactFlowProvider><BoardInner {...props} /></ReactFlowProvider>
}
