import { useEffect, useState } from 'react'
import { createPortal } from 'react-dom'
import { copyPlainText, dismissClipHelp } from '../clipboard'

interface Props {
  onClose: () => void
}

type BrowserKind = 'chrome' | 'edge'

function selectElementText(el: HTMLElement) {
  const sel = getSelection()
  if (!sel) return
  const range = document.createRange()
  range.selectNodeContents(el)
  sel.removeAllRanges()
  sel.addRange(range)
}

export function ClipboardHelpModal({ onClose }: Props) {
  const [browser, setBrowser] = useState<BrowserKind>(() => (/\bEdg\//.test(navigator.userAgent) ? 'edge' : 'chrome'))
  const [copiedKey, setCopiedKey] = useState<'flag' | 'origin' | null>(null)

  const origin = window.location.origin
  const flagUrl = browser === 'edge'
    ? 'edge://flags/#unsafely-treat-insecure-origin-as-secure'
    : 'chrome://flags/#unsafely-treat-insecure-origin-as-secure'

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        e.preventDefault()
        onClose()
      }
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [onClose])

  useEffect(() => {
    if (!copiedKey) return
    const t = setTimeout(() => setCopiedKey(null), 1800)
    return () => clearTimeout(t)
  }, [copiedKey])

  const handleCopy = (key: 'flag' | 'origin', text: string) => {
    if (copyPlainText(text)) setCopiedKey(key)
  }

  return createPortal(
    <div className="clip-help-mask" onPointerDown={e => { if (e.target === e.currentTarget) onClose() }}>
      <div className="clip-help-modal" role="dialog" aria-modal="true" aria-label="开启系统剪贴板复制权限">
        <div className="clip-help-head">
          <div>
            <strong>无法直接复制图片到其他软件</strong>
            <p className="clip-help-desc">
              当前通过局域网 HTTP（<code>{origin}</code>）访问，浏览器会拦截向系统剪贴板写入图片；
              已复制到画板内（可直接粘贴回 Terry Flow），如需 Ctrl+C 贴到 Lovart / 微信 / PS，请按下面 3 步开启一次即可：
            </p>
          </div>
          <button className="icon" type="button" title="关闭（Esc）" onClick={onClose}>✕</button>
        </div>

        <div className="clip-help-browser-tabs" role="tablist" aria-label="选择浏览器">
          <button
            type="button"
            role="tab"
            aria-selected={browser === 'chrome'}
            className={browser === 'chrome' ? 'on' : ''}
            onClick={() => setBrowser('chrome')}
          >Chrome</button>
          <button
            type="button"
            role="tab"
            aria-selected={browser === 'edge'}
            className={browser === 'edge' ? 'on' : ''}
            onClick={() => setBrowser('edge')}
          >Edge</button>
        </div>

        <ol className="clip-help-steps">
          <li className="clip-help-step">
            <div className="clip-help-step-title">1. 复制下方设置页地址，新建标签页并粘贴到地址栏打开：</div>
            <div className="clip-help-code-row">
              <code className="clip-help-code" onClick={e => selectElementText(e.currentTarget)}>{flagUrl}</code>
              <button type="button" className="clip-help-copy-btn" onClick={() => handleCopy('flag', flagUrl)}>
                {copiedKey === 'flag' ? '已复制 ✓' : '复制'}
              </button>
            </div>
          </li>

          <li className="clip-help-step">
            <div className="clip-help-step-title">
              2. 将高亮项设为 <strong>Enabled</strong>，再复制下方本站地址填入输入框中：
            </div>
            <div className="clip-help-code-row">
              <code className="clip-help-code" onClick={e => selectElementText(e.currentTarget)}>{origin}</code>
              <button type="button" className="clip-help-copy-btn" onClick={() => handleCopy('origin', origin)}>
                {copiedKey === 'origin' ? '已复制 ✓' : '复制'}
              </button>
            </div>
          </li>

          <li className="clip-help-step">
            <div className="clip-help-step-title">3. 点击浏览器右下角 <strong>Relaunch</strong>（重启浏览器）后永久生效。</div>
          </li>
        </ol>

        <div className="clip-help-tip">
          临时急用：也可以双击图片打开大图预览，再右键点「复制图片」。
        </div>

        <div className="clip-help-foot">
          <button
            type="button"
            className="clip-help-dismiss"
            onClick={() => { dismissClipHelp(); onClose() }}
          >不再提示</button>
          <button type="button" className="primary" onClick={onClose}>知道了</button>
        </div>
      </div>
    </div>,
    document.body,
  )
}
