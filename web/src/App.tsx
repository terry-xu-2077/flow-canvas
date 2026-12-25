import { useCallback, useEffect, useRef, useState } from 'react'
import { api, assetUrl, clearUser, getUser, setUser, type BoardMeta, type UserInfo } from './api'
import { Avatar } from './Avatar'
import { UserMenu } from './UserMenu'
import { NAME_RE, ProfileEditor, resolveAvatar, type AvatarChoice } from './ProfileEditor'
import Board, { type SessionLockMode } from './Board'
import { BrandMark, LockIcon, UnlockIcon } from './icons'
import UsageBadge from './UsageBadge'

function useHashBoard(): [string | null, (id: string | null) => void] {
  const read = () => (location.hash.match(/^#\/b\/([\w-]+)/) || [])[1] ?? null
  const [id, setId] = useState<string | null>(read)
  useEffect(() => {
    const on = () => setId(read())
    window.addEventListener('hashchange', on)
    return () => window.removeEventListener('hashchange', on)
  }, [])
  return [id, (next) => { location.hash = next ? `#/b/${next}` : '#/' }]
}

const GUEST_MODE_KEY = 'fc_guest_mode'
const isGuestSession = (uid: string) => {
  try { return sessionStorage.getItem(GUEST_MODE_KEY) === uid } catch { return false }
}
const setGuestSession = (uid: string | null) => {
  try {
    if (uid) sessionStorage.setItem(GUEST_MODE_KEY, uid)
    else sessionStorage.removeItem(GUEST_MODE_KEY)
  } catch { /* ignore */ }
}

function Login({ onDone }: { onDone: () => void }) {
  const [users, setUsers] = useState<UserInfo[] | null>(null)
  const [error, setError] = useState('')
  const [creating, setCreating] = useState(false)
  const [name, setName] = useState('')
  const [choice, setChoice] = useState<AvatarChoice>({ kind: 'none' })
  const [busy, setBusy] = useState(false)
  const ok = NAME_RE.test(name.trim())
  useEffect(() => { api.users().then(setUsers).catch(() => setUsers([])) }, [])
  const enter = (u: UserInfo) => {
    const isOtherOnline = !!(u.online && !u.holder_is_self)
    setGuestSession(isOtherOnline ? u.id : null)
    setUser(u.id)
    onDone()
  }
  return (
    <div className="center-msg login">
      <div className="login-head">
        <h1><BrandMark size={30} /> Terry Flow</h1>
        <p className="tagline">局域网多人共用 Flow 无限画布</p>
      </div>
      <div className="user-pick">
        {users?.map(u => {
          const lockedByOther = !!(u.online && !u.holder_is_self)
          return (
            <button
              key={u.id}
              className={`user-chip${lockedByOther ? ' online' : ''}`}
              title={lockedByOther ? `该用户正在使用中${u.holder_ip ? `（${u.holder_ip === '127.0.0.1' ? '本机' : u.holder_ip}）` : ''}，点击将以访客只读模式查看其所有画布` : undefined}
              onClick={() => enter(u)}
            >
              <Avatar name={u.name} avatar={u.avatar} size={22} />
              {u.name}
              {lockedByOther && <span className="user-guest-tag"><LockIcon size={11} /> 访客查看</span>}
              <em>{u.boards}</em>
            </button>
          )
        })}
        <button className="user-chip add" onClick={() => { setName(''); setChoice({ kind: 'none' }); setError(''); setCreating(true) }}>＋ 创建用户</button>
      </div>
      {creating && (
        <div className="modal-back" onMouseDown={() => !busy && setCreating(false)}>
          <form className="modal wide" onMouseDown={e => e.stopPropagation()}
                onSubmit={async e => {
                  e.preventDefault()
                  if (!ok || busy) return
                  setBusy(true)
                  try {
                    const created = await api.createUser(name.trim())
                    setGuestSession(null)
                    setUser(created.id)
                    // the avatar needs the new login (uploads and profile updates are per user); failing here must not block entering
                    if (choice.kind !== 'none') { try { await api.updateMe({ avatar: await resolveAvatar(choice) }) } catch { /* keep the initial letter */ } }
                    onDone()
                  } catch (err) { setError((err as Error).message); setBusy(false) }
                }}>
            <strong>创建用户</strong>
            <ProfileEditor name={name} onName={v => { setName(v); setError('') }} choice={choice} onChoice={setChoice} busy={busy} autoFocusName />
            {error && <div className="up-err">{error}</div>}
            <div className="modal-actions">
              <button type="button" disabled={busy} onClick={() => setCreating(false)}>取消</button>
              <button className="primary" disabled={!ok || busy}>创建并进入</button>
            </div>
          </form>
        </div>
      )}
    </div>
  )
}

function BoardList({ onOpen, onLogout, lockMode, holderIp, onTakeover }: {
  onOpen: (id: string) => void
  onLogout: () => void
  lockMode: SessionLockMode
  holderIp: string
  onTakeover: (force: boolean) => Promise<boolean>
}) {
  const [boards, setBoards] = useState<BoardMeta[] | null>(null)
  const [error, setError] = useState('')
  const [importing, setImporting] = useState(false)
  const zipInput = useRef<HTMLInputElement>(null)
  const readOnly = lockMode !== 'writer'
  const refresh = useCallback(() => {
    api.boards().then(setBoards).catch(e => setError(String(e.message || e)))
  }, [])
  useEffect(refresh, [refresh])

  const create = async () => {
    if (readOnly) return
    const name = prompt('画板名称', '未命名画板')
    if (name === null) return
    try {
      const b = await api.createBoard(name.trim() || '未命名画板')
      onOpen(b.id)
    } catch (err) {
      setError(`创建画板失败：${(err as Error).message}`)
    }
  }
  return (
    <div className="list">
      <header>
        <h1><BrandMark size={30} /> Terry Flow</h1>
        <span className="who">
          {lockMode === 'readonly' && (
            <button className="lock-pill locked" onClick={() => void onTakeover(true)}
                    title={`该用户正在另一处编辑${holderIp ? `（${holderIp === '127.0.0.1' ? '本机' : holderIp}）` : ''}，当前为访客只读模式。点击可接管编辑权`}>
              <LockIcon size={13} /> 访客只读 · 接管编辑
            </button>
          )}
          {lockMode === 'available' && (
            <button className="lock-pill free" onClick={() => void onTakeover(false)}
                    title="原编辑窗口已离开，点击可进入编辑模式">
              <UnlockIcon size={13} /> 访客只读 · 点击编辑
            </button>
          )}
          <UsageBadge /><UserMenu readOnly={readOnly} /><button onClick={onLogout}>切换用户</button>
        </span>
      </header>
      {error && <div className="banner">{error}</div>}
      <div className="grid">
        {!readOnly && (
          <>
            <div className="tile new split">
              <button className="split-main" onClick={create}>＋ 新建画板</button>
              <span className="split-sep" aria-hidden>|</span>
              <button className="split-side" disabled={importing} title="导入画板 zip（也可以是一包图片），新建一个画板" onClick={() => zipInput.current?.click()}>
                {importing ? '导入中…' : '⤒ 导入 zip'}
              </button>
            </div>
            <input ref={zipInput} type="file" accept=".zip,application/zip" hidden onChange={async e => {
              const file = e.target.files?.[0]
              e.target.value = ''
              if (!file) return
              setImporting(true)
              try { const b = await api.importBoardZip(file); onOpen(b.id) } catch (err) { alert(`导入失败：${(err as Error).message}`) } finally { setImporting(false) }
            }} />
          </>
        )}
        {boards?.map(b => (
          <div key={b.id} className="tile" onClick={() => onOpen(b.id)}>
            <strong>{b.name}</strong>
            <div className="tile-thumbs">
              {[0, 1].map(i => b.thumbs?.[i]
                ? <img key={i} src={assetUrl(b.thumbs[i], 320)} alt="" loading="lazy" draggable={false} />
                : <span key={i} />)}
            </div>
            <small>{new Date(b.updated * 1000).toLocaleString()}</small>
            <button className="icon tile-dl" title="下载整个画板（zip：画布内容 + 全部图片）" onClick={async e => {
              e.stopPropagation()
              try { await api.downloadBoardZip(b.id, b.name) } catch (err) { alert(`下载失败：${(err as Error).message}`) }
            }}>
              <svg viewBox="0 0 16 16" width="15" height="15" fill="none" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" strokeLinejoin="round">
                <path d="M8 2v8M4.8 7.2L8 10.4l3.2-3.2M2.5 13.5h11" /></svg>
            </button>
            {!readOnly && (
              <button className="icon" title="删除画板" onClick={async e => {
                e.stopPropagation()
                if (!confirm(`删除画板「${b.name}」？此操作无法恢复。`)) return
                try { await api.deleteBoard(b.id); refresh() }
                catch (err) { setError(`删除画板失败：${(err as Error).message}`) }
              }}>✕</button>
            )}
          </div>
        ))}
      </div>
      {boards && boards.length === 0 && <p className="hint">{readOnly ? '该用户还没有画板。' : '还没有画板，点「新建画板」开始。'}</p>}
    </div>
  )
}

export default function App() {
  const [user, setUserState] = useState(getUser())
  const [boardId, openBoard] = useHashBoard()
  const [lockMode, setLockMode] = useState<SessionLockMode>('loading')
  const [holderIp, setHolderIp] = useState('')
  const [serverRev, setServerRev] = useState<{ boardId: string; rev: number } | null>(null)
  const lockModeRef = useRef(lockMode)
  lockModeRef.current = lockMode
  const boardIdRef = useRef(boardId)
  boardIdRef.current = boardId
  const dirtyCheckRef = useRef<(() => boolean) | null>(null)

  // Validate stored login + acquire user-level write lock (second viewer enters guest read-only mode for all boards)
  useEffect(() => {
    if (!user) { setLockMode('loading'); setHolderIp(''); setServerRev(null); return }
    let dead = false
    setLockMode('loading')
    const guestOnly = isGuestSession(user)
    Promise.all([
      api.me().then(u => { setUser(u.id); return u }),
      api.userLock(guestOnly ? 'heartbeat' : 'acquire', boardIdRef.current ?? undefined).catch(() => ({ owner: !guestOnly, locked: guestOnly, holder_ip: '' })),
    ]).then(([me, lock]) => {
      if (dead) return
      if (lock.owner) {
        setGuestSession(null)
        setLockMode('writer')
      } else {
        setGuestSession(me.id)
        setLockMode(lock.locked ? 'readonly' : 'available')
      }
      setHolderIp(lock.holder_ip || '')
    }).catch(e => {
      if (!dead && (e as { status?: number }).status === 401) { setGuestSession(null); clearUser(); setUserState('') }
    })

    const tick = async () => {
      if (dead || lockModeRef.current === 'lost' || lockModeRef.current === 'loading') return
      const curBoard = boardIdRef.current ?? undefined
      const isWriter = lockModeRef.current === 'writer'
      try {
        // Writers use 'acquire' so an expired lease (background tab throttling or server restart) is
        // silently reclaimed when nobody else took it; guests use 'heartbeat' so they never auto-steal.
        const res = await api.userLock(isWriter ? 'acquire' : 'heartbeat', curBoard)
        if (dead) return
        setHolderIp(res.holder_ip || '')
        if (curBoard && typeof res.rev === 'number') setServerRev({ boardId: curBoard, rev: res.rev })
        if (isWriter) {
          if (!res.owner) {
            if (dirtyCheckRef.current?.()) {
              setLockMode('lost')
            } else {
              setLockMode(res.locked ? 'readonly' : 'available')
            }
          }
        } else if (lockModeRef.current === 'readonly' || lockModeRef.current === 'available') {
          setLockMode(res.locked ? 'readonly' : 'available')
        }
      } catch { /* transient error; retry next tick */ }
    }
    let timer: ReturnType<typeof setTimeout> | undefined
    const schedule = () => {
      if (dead) return
      const delay = boardIdRef.current && !document.hidden ? 3000 : 15000
      timer = setTimeout(async () => {
        await tick()
        schedule()
      }, delay)
    }
    schedule()
    const onVis = () => {
      if (document.visibilityState === 'visible') {
        if (timer) clearTimeout(timer)
        void tick().finally(schedule)
      }
    }
    const onHide = () => {
      if (lockModeRef.current === 'writer') void api.userLock('release', undefined, true).catch(() => {})
    }
    document.addEventListener('visibilitychange', onVis)
    window.addEventListener('pagehide', onHide)
    return () => {
      dead = true
      if (timer) clearTimeout(timer)
      document.removeEventListener('visibilitychange', onVis)
      window.removeEventListener('pagehide', onHide)
    }
  }, [user])

  const takeoverOrAcquire = useCallback(async (force: boolean): Promise<boolean> => {
    if (force) {
      const who = holderIp ? `（${holderIp === '127.0.0.1' ? '本机' : holderIp}）` : ''
      if (!window.confirm(`该用户当前正在另一处编辑${who}，接管后对方将转为访客只读。确定接管编辑权吗？`)) return false
    }
    const lock = await api.userLock(force ? 'takeover' : 'acquire', boardIdRef.current ?? undefined)
    setHolderIp(lock.holder_ip || '')
    if (lock.owner) {
      setGuestSession(null)
      setLockMode('writer')
      return true
    }
    setGuestSession(getUser() || null)
    setLockMode(lock.locked ? 'readonly' : 'available')
    return false
  }, [holderIp])

  const logout = useCallback(() => {
    if (lockModeRef.current === 'writer') void api.userLock('release', undefined, true).catch(() => {})
    setGuestSession(null)
    clearUser()
    openBoard(null)
    setUserState('')
  }, [openBoard])

  if (!user) return <Login onDone={() => setUserState(getUser())} />
  if (boardId) {
    return (
      <Board
        key={boardId}
        boardId={boardId}
        onBack={() => openBoard(null)}
        lockMode={lockMode}
        holderIp={holderIp}
        serverRev={serverRev?.boardId === boardId ? serverRev.rev : null}
        dirtyCheckRef={dirtyCheckRef}
        onTakeover={takeoverOrAcquire}
        onLockLost={() => setLockMode('lost')}
        onRefreshLock={async () => {
          const lock = await api.userLock('heartbeat', boardId).catch(() => ({ owner: false, locked: true, holder_ip: '' }))
          if (lock.owner) {
            setGuestSession(null)
            setLockMode('writer')
          } else {
            setGuestSession(getUser() || null)
            setLockMode(lock.locked ? 'readonly' : 'available')
          }
          setHolderIp(lock.holder_ip || '')
        }}
      />
    )
  }
  return <BoardList onOpen={openBoard} onLogout={logout} lockMode={lockMode} holderIp={holderIp} onTakeover={takeoverOrAcquire} />
}
