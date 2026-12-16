import { useEffect, useLayoutEffect, useRef, useState, type ReactNode } from 'react'

export type ContextMenuItem =
  | { sep: true }
  | {
      label: string
      icon?: ReactNode
      shortcut?: string
      danger?: boolean
      disabled?: boolean
      href?: string
      onClick?: () => void
    }

interface Props {
  x: number
  y: number
  title?: string
  items: ContextMenuItem[]
  onClose: () => void
}

export function ContextMenu({ x, y, title, items, onClose }: Props) {
  const ref = useRef<HTMLDivElement>(null)
  const [pos, setPos] = useState({ left: x, top: y })

  useLayoutEffect(() => {
    const el = ref.current
    if (!el) return
    const { width, height } = el.getBoundingClientRect()
    const pad = 8
    setPos({
      left: Math.max(pad, Math.min(x, window.innerWidth - width - pad)),
      top: Math.max(pad, Math.min(y, window.innerHeight - height - pad)),
    })
  }, [x, y, items.length])

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        e.preventDefault()
        onClose()
      }
    }
    const onBlur = () => onClose()
    window.addEventListener('keydown', onKey)
    window.addEventListener('blur', onBlur)
    return () => {
      window.removeEventListener('keydown', onKey)
      window.removeEventListener('blur', onBlur)
    }
  }, [onClose])

  return (
    <>
      <div
        className="ctx-backdrop"
        onPointerDown={e => { e.stopPropagation(); onClose() }}
        onContextMenu={e => { e.preventDefault(); e.stopPropagation(); onClose() }}
      />
      <div
        ref={ref}
        className="ctx-menu"
        role="menu"
        style={{ left: pos.left, top: pos.top }}
        onContextMenu={e => e.preventDefault()}
      >
        {title && <div className="ctx-title">{title}</div>}
        {items.map((item, i) => {
          if ('sep' in item) return <div key={`sep-${i}`} className="ctx-sep" role="separator" />
          const cls = `ctx-item${item.danger ? ' danger' : ''}`
          const inner = (
            <>
              <span className="ctx-ico">{item.icon}</span>
              <span className="ctx-lbl">{item.label}</span>
              {item.shortcut && <kbd className="ctx-kbd">{item.shortcut}</kbd>}
            </>
          )
          if (item.href && !item.disabled) {
            return (
              <a
                key={`${item.label}-${i}`}
                role="menuitem"
                className={cls}
                href={item.href}
                download
                onClick={() => { item.onClick?.(); onClose() }}
              >
                {inner}
              </a>
            )
          }
          return (
            <button
              key={`${item.label}-${i}`}
              type="button"
              role="menuitem"
              className={cls}
              disabled={item.disabled}
              onClick={() => {
                if (item.disabled) return
                item.onClick?.()
                onClose()
              }}
            >
              {inner}
            </button>
          )
        })}
      </div>
    </>
  )
}
