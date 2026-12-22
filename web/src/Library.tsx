import { useCallback, useEffect, useRef, useState } from 'react'
import { api, assetUrl, downloadUrl, type LibraryItem } from './api'
import { AudioIcon, ChevronIcon, TrashIcon, VideoIcon } from './icons'

type Tab = 'generated' | 'uploaded'

function itemTimestamp(it: LibraryItem): number {
  return Math.max(it.deleted_at || 0, it.created || 0)
}

function dateGroupKey(tsSec: number): { key: string; label: string } {
  if (!tsSec) return { key: 'unknown', label: '更早' }
  const d = new Date(tsSec * 1000)
  const y = d.getFullYear(), m = d.getMonth(), day = d.getDate()
  const key = `${y}-${String(m + 1).padStart(2, '0')}-${String(day).padStart(2, '0')}`
  const now = new Date()
  const todayStart = new Date(now.getFullYear(), now.getMonth(), now.getDate()).getTime()
  const itemStart = new Date(y, m, day).getTime()
  const diffDays = Math.round((todayStart - itemStart) / 86400000)
  if (diffDays === 0) return { key, label: '今天' }
  if (diffDays === 1) return { key, label: '昨天' }
  if (y === now.getFullYear()) return { key, label: `${m + 1}月${day}日` }
  return { key, label: `${y}年${m + 1}月${day}日` }
}

/** Recycle bin: centered pop-up with everything the user generated or uploaded before: download, put on canvas, or batch-delete. */
export function Library({ onClose, onPlace, onPreview, readOnly = false }: {
  onClose: () => void; onPlace: (item: LibraryItem) => void; onPreview: (asset: string) => void; readOnly?: boolean
}) {
  const [data, setData] = useState<{ generated: LibraryItem[]; uploaded: LibraryItem[] } | null>(null)
  const [tab, setTab] = useState<Tab>('generated')
  const [error, setError] = useState('')
  const [notice, setNotice] = useState('')
  const [managing, setManaging] = useState(false)
  const [selected, setSelected] = useState<Set<string>>(() => new Set())
  const [collapsed, setCollapsed] = useState<Set<string>>(() => new Set())
  const [deleting, setDeleting] = useState(false)
  const [confirmDelete, setConfirmDelete] = useState<string[] | null>(null)
  const [marquee, setMarquee] = useState<{ left: number; top: number; width: number; height: number } | null>(null)
  const lastIdxRef = useRef<number | null>(null)
  const cardElsRef = useRef<Map<string, HTMLDivElement>>(new Map())
  const justDraggedRef = useRef(false)
  const selectedRef = useRef(selected)
  selectedRef.current = selected

  const reload = useCallback(() => {
    api.library().then(setData).catch(e => setError(String(e.message || e)))
  }, [])
  useEffect(() => { reload() }, [reload])
  useEffect(() => { if (readOnly) { setManaging(false); setSelected(new Set()) } }, [readOnly])
  useEffect(() => {
    const k = (e: KeyboardEvent) => {
      if (e.key !== 'Escape' || document.querySelector('.lightbox')) return
      if (confirmDelete) { if (!deleting) setConfirmDelete(null); return }
      onClose()
    }
    window.addEventListener('keydown', k)
    return () => window.removeEventListener('keydown', k)
  }, [onClose, confirmDelete, deleting])

  const items = data?.[tab] ?? []
  const deletable = items.filter(it => !it.in_use)
  const allDeletableSelected = deletable.length > 0 && deletable.every(it => selected.has(it.asset))
  const groups: { key: string; label: string; entries: { item: LibraryItem; idx: number }[] }[] = []
  items.forEach((item, idx) => {
    const { key, label } = dateGroupKey(itemTimestamp(item))
    const last = groups[groups.length - 1]
    if (last && last.key === key) last.entries.push({ item, idx })
    else groups.push({ key, label, entries: [{ item, idx }] })
  })

  const toggleGroupCollapse = (key: string) => {
    setCollapsed(prev => {
      const next = new Set(prev)
      if (next.has(key)) next.delete(key)
      else next.add(key)
      return next
    })
  }

  const toggleGroup = (entries: { item: LibraryItem; idx: number }[]) => {
    const ids = entries.filter(e => !e.item.in_use).map(e => e.item.asset)
    if (!ids.length) return
    setSelected(prev => {
      const next = new Set(prev)
      const allOn = ids.every(id => next.has(id))
      for (const id of ids) {
        if (allOn) next.delete(id)
        else next.add(id)
      }
      return next
    })
    lastIdxRef.current = null
  }

  const switchTab = (next: Tab) => {
    setTab(next)
    setSelected(new Set())
    lastIdxRef.current = null
  }

  const toggleManage = () => {
    setManaging(m => !m)
    setSelected(new Set())
    lastIdxRef.current = null
    setNotice('')
  }

  const toggleSelect = (idx: number, shiftKey: boolean) => {
    const it = items[idx]
    if (!it || it.in_use) return
    setSelected(prev => {
      const next = new Set(prev)
      if (shiftKey && lastIdxRef.current !== null && lastIdxRef.current !== idx) {
        const [a, b] = lastIdxRef.current < idx ? [lastIdxRef.current, idx] : [idx, lastIdxRef.current]
        const targetState = !prev.has(it.asset)
        for (let i = a; i <= b; i++) {
          if (!items[i].in_use) {
            if (targetState) next.add(items[i].asset)
            else next.delete(items[i].asset)
          }
        }
      } else if (next.has(it.asset)) {
        next.delete(it.asset)
      } else {
        next.add(it.asset)
      }
      return next
    })
    lastIdxRef.current = idx
  }

  const toggleSelectAll = () => {
    if (allDeletableSelected) {
      setSelected(new Set())
    } else {
      setSelected(new Set(deletable.map(it => it.asset)))
    }
    lastIdxRef.current = null
  }

  const requestBatchDelete = () => {
    const ids = Array.from(selected)
    if (!ids.length || deleting) return
    setConfirmDelete(ids)
  }

  const runBatchDelete = async () => {
    const ids = confirmDelete
    if (!ids?.length || deleting) return
    setDeleting(true)
    setError('')
    setNotice('')
    try {
      const res = await api.deleteLibraryItems(ids)
      const mb = res.freed_bytes > 0 ? `（释放 ${(res.freed_bytes / 1048576).toFixed(1)} MB）` : ''
      const skipMsg = res.skipped > 0 ? `，另有 ${res.skipped} 项仍在画布使用中已跳过` : ''
      setNotice(`已删除 ${res.deleted} 项${mb}${skipMsg}`)
      setSelected(new Set())
      setConfirmDelete(null)
      lastIdxRef.current = null
      reload()
    } catch (e) {
      setError(`删除失败：${(e as Error).message}`)
      setConfirmDelete(null)
    } finally {
      setDeleting(false)
    }
  }

  const onBodyPointerDown = (e: React.PointerEvent<HTMLDivElement>) => {
    if (!managing || e.button !== 0) return
    if ((e.target as HTMLElement).closest('button')) return
    const startX = e.clientX
    const startY = e.clientY
    const additive = e.ctrlKey || e.metaKey || e.shiftKey
    const base = additive ? new Set(selectedRef.current) : new Set<string>()
    let active = false

    const onMove = (ev: PointerEvent) => {
      const dx = ev.clientX - startX
      const dy = ev.clientY - startY
      if (!active && Math.hypot(dx, dy) < 6) return
      active = true
      justDraggedRef.current = true
      const left = Math.min(startX, ev.clientX)
      const top = Math.min(startY, ev.clientY)
      const right = Math.max(startX, ev.clientX)
      const bottom = Math.max(startY, ev.clientY)
      setMarquee({ left, top, width: right - left, height: bottom - top })
      const next = new Set(base)
      cardElsRef.current.forEach((el, assetId) => {
        const r = el.getBoundingClientRect()
        if (r.right > left && r.left < right && r.bottom > top && r.top < bottom) {
          next.add(assetId)
        }
      })
      setSelected(next)
    }

    const onUp = () => {
      window.removeEventListener('pointermove', onMove)
      window.removeEventListener('pointerup', onUp)
      window.removeEventListener('pointercancel', onUp)
      setMarquee(null)
      if (active) {
        setTimeout(() => { justDraggedRef.current = false }, 0)
      }
    }

    window.addEventListener('pointermove', onMove)
    window.addEventListener('pointerup', onUp)
    window.addEventListener('pointercancel', onUp)
  }

  return (
    <div className="lib-back" onClick={onClose}>
      <div className={`lib${managing ? ' managing' : ''}`} onClick={e => e.stopPropagation()}>
        <div className="lib-head">
          <strong>回收站</strong>
          <div className="seg lib-tabs">
            <button className={tab === 'generated' ? 'on' : ''} onClick={() => switchTab('generated')}>生成内容{data ? ` · ${data.generated.length}` : ''}</button>
            <button className={tab === 'uploaded' ? 'on' : ''} onClick={() => switchTab('uploaded')}>上传内容{data ? ` · ${data.uploaded.length}` : ''}</button>
          </div>
          <span className="lib-gap" />
          {!readOnly && (
            <button className={managing ? 'on' : ''} onClick={toggleManage} title="多选并批量删除未在画布上使用的素材">
              {managing ? '完成' : '管理'}
            </button>
          )}
          <button className="icon" onClick={onClose}>✕</button>
        </div>
        {managing ? (
          <div className="lib-manage-bar">
            <button type="button" onClick={toggleSelectAll} disabled={!deletable.length || deleting}>
              {allDeletableSelected ? '取消全选' : `全选可删（${deletable.length}）`}
            </button>
            <span className="lib-sel-info">已选 {selected.size} 项（可拖拽框选或按住 Shift 连选，画布使用中的素材不可删）</span>
            <span className="lib-gap" />
            <button
              type="button"
              className="lib-del-btn"
              disabled={!selected.size || deleting}
              onClick={requestBatchDelete}
            >
              <TrashIcon size={13} /> {deleting ? '删除中…' : `批量删除${selected.size ? ` (${selected.size})` : ''}`}
            </button>
          </div>
        ) : (
          <div className="lib-note">这里的内容会不定期被清理，需要保留的请及时下载，或放回画布。</div>
        )}
        <div className="lib-body" onPointerDown={onBodyPointerDown}>
          {error && <div className="banner">{error}</div>}
          {notice && <div className="lib-ok">{notice}</div>}
          {!data && !error && <div className="hint">加载中…</div>}
          {data && items.length === 0 && <div className="hint">{tab === 'generated' ? '还没有生成过内容' : '还没有上传过素材'}</div>}
          {groups.map(g => {
            const gDeletable = g.entries.filter(e => !e.item.in_use)
            const gAllSel = gDeletable.length > 0 && gDeletable.every(e => selected.has(e.item.asset))
            const isCollapsed = collapsed.has(g.key)
            return (
              <section key={g.key} className={`lib-group${isCollapsed ? ' collapsed' : ''}`}>
                <div className="lib-group-head">
                  <button
                    type="button"
                    className="lib-group-toggle"
                    aria-expanded={!isCollapsed}
                    onClick={() => toggleGroupCollapse(g.key)}
                  >
                    <span className={`lib-group-caret${isCollapsed ? ' closed' : ''}`}><ChevronIcon size={15} /></span>
                    <span className="lib-group-title">{g.label}</span>
                    <span className="lib-group-count">{g.entries.length} 项</span>
                  </button>
                  {managing && gDeletable.length > 0 && (
                    <button type="button" className="lib-group-sel" onClick={() => toggleGroup(g.entries)}>
                      {gAllSel ? '取消当天' : '选中当天'}
                    </button>
                  )}
                </div>
                {!isCollapsed && (
                <div className="lib-grid">
                  {g.entries.map(({ item: it, idx }) => {
                    const kind = it.kind || (it.mime?.startsWith('audio/') ? 'audio' : it.mime?.startsWith('video/') ? 'video' : 'image')
                    const isSel = managing && selected.has(it.asset)
                    const lockedUse = managing && !!it.in_use
                    return (
                      <div
                        key={it.asset}
                        ref={el => {
                          if (el && !lockedUse) cardElsRef.current.set(it.asset, el)
                          else cardElsRef.current.delete(it.asset)
                        }}
                        className={`lib-item${kind === 'audio' ? ' lib-audio' : ''}${managing ? ' lib-managing' : ''}${isSel ? ' lib-selected' : ''}${lockedUse ? ' lib-in-use' : ''}`}
                        title={lockedUse ? '该素材仍在画布上使用，请先从画布移除后再删除' : (it.prompt || it.label)}
                        onClick={e => {
                          if (justDraggedRef.current) return
                          if (managing) { toggleSelect(idx, e.shiftKey); return }
                          if (kind === 'image') onPreview(it.asset)
                        }}
                      >
                        {kind === 'audio' ? (
                          <div className="lib-audio-body" onClick={e => { if (!managing) e.stopPropagation() }}>
                            <div className="lib-audio-ico"><AudioIcon size={24} /><span>{it.label || '音频'}</span></div>
                            {it.prompt ? <div className="lib-audio-text">{it.prompt}</div> : null}
                            {!managing && <audio controls preload="none" src={assetUrl(it.asset)} />}
                          </div>
                        ) : kind === 'video' ? (
                          <>
                            <video src={assetUrl(it.asset)} muted playsInline preload="metadata" />
                            <span className="lib-size"><VideoIcon size={11} /> {it.w && it.h ? `${it.w}×${it.h}` : '视频'}</span>
                          </>
                        ) : (
                          <>
                            <img src={assetUrl(it.asset, 320)} alt="" loading="lazy" draggable={false} />
                            <span className="lib-size">{it.w}×{it.h}</span>
                          </>
                        )}
                        {lockedUse && <span className="lib-use-tag">画布使用中</span>}
                        {managing && !lockedUse && (
                          <span className={`lib-check${isSel ? ' on' : ''}`} aria-hidden>{isSel ? '✓' : ''}</span>
                        )}
                        {!managing && (
                          <div className="lib-actions" onClick={e => e.stopPropagation()}>
                            {!readOnly && <button className="primary" onClick={() => onPlace(it)}>放到画布</button>}
                            <a className="btn" href={downloadUrl(it.asset, it.prompt || it.label)}>下载</a>
                          </div>
                        )}
                      </div>
                    )
                  })}
                </div>
                )}
              </section>
            )
          })}
        </div>
      </div>
      {marquee && <div className="lib-marquee" style={marquee} />}
      {confirmDelete && (
        <div className="modal-back" onClick={e => { e.stopPropagation(); if (!deleting) setConfirmDelete(null) }}>
          <div className="modal" onClick={e => e.stopPropagation()} onMouseDown={e => e.stopPropagation()}>
            <strong>确认删除素材</strong>
            <p className="conflict-msg">确定永久删除选中的 {confirmDelete.length} 个素材吗？此操作无法恢复。</p>
            <div className="modal-actions">
              <button type="button" disabled={deleting} onClick={() => setConfirmDelete(null)}>取消</button>
              <button type="button" className="lib-del-btn" disabled={deleting} onClick={() => void runBatchDelete()}>
                <TrashIcon size={13} /> {deleting ? '删除中…' : '确认删除'}
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  )
}
