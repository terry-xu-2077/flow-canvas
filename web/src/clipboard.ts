import { assetUrl } from './api'

/** Re-encode any browser-readable image as PNG (the only image type the async clipboard API accepts). */
async function toPng(blob: Blob): Promise<Blob> {
  if (blob.type === 'image/png') return blob
  const bmp = await createImageBitmap(blob)
  const c = document.createElement('canvas')
  c.width = bmp.width; c.height = bmp.height
  c.getContext('2d')!.drawImage(bmp, 0, 0)
  return new Promise((res, rej) => c.toBlob(b => (b ? res(b) : rej(new Error('转换失败'))), 'image/png'))
}

/** Old-style copy for pages that are not a secure context (http://192.168.x.x has no navigator.clipboard):
 *  put the image into a hidden editable element, select it and run the copy command. */
async function copyViaSelection(blob: Blob, nonce?: string): Promise<void> {
  const url = await new Promise<string>((res, rej) => {
    const fr = new FileReader()
    fr.onload = () => res(String(fr.result)); fr.onerror = () => rej(new Error('图片读取失败')); fr.readAsDataURL(blob)
  })
  const prevFocus = document.activeElement as HTMLElement | null
  const holder = document.createElement('div')
  holder.contentEditable = 'true'
  holder.tabIndex = -1
  holder.style.cssText = 'position:fixed;left:-10000px;top:0;opacity:0;pointer-events:none'
  const img = document.createElement('img')
  if (nonce) img.dataset.fcClip = nonce
  holder.appendChild(img)
  document.body.appendChild(holder)
  try {
    await new Promise<void>((res, rej) => { img.onload = () => res(); img.onerror = () => rej(new Error('图片加载失败')); img.src = url })
    holder.focus({ preventScroll: true })
    const sel = getSelection()!
    const prev = Array.from({ length: sel.rangeCount }, (_, i) => sel.getRangeAt(i))
    const range = document.createRange()
    range.selectNode(img)
    sel.removeAllRanges(); sel.addRange(range)
    const ok = document.execCommand('copy')
    sel.removeAllRanges(); prev.forEach(r => sel.addRange(r))
    if (!ok) throw new Error('浏览器拒绝了复制')
  } finally {
    holder.remove()
    prevFocus?.focus?.({ preventScroll: true })
  }
}

async function fetchAssetBlob(assetId: string): Promise<Blob> {
  const res = await fetch(assetUrl(assetId))
  if (!res.ok) throw new Error('图片读取失败')
  return res.blob()
}

export function canWriteSystemImageClipboard(): boolean {
  return Boolean(window.isSecureContext && navigator.clipboard && 'ClipboardItem' in window)
}

/** Copy plain text synchronously on plain HTTP pages as well as HTTPS pages. */
export function copyPlainText(text: string): boolean {
  if (window.isSecureContext && navigator.clipboard?.writeText) {
    void navigator.clipboard.writeText(text).catch(() => {})
  }
  const prevFocus = document.activeElement as HTMLElement | null
  const ta = document.createElement('textarea')
  ta.value = text
  ta.setAttribute('readonly', '')
  ta.style.cssText = 'position:fixed;left:-10000px;top:0;opacity:0'
  document.body.appendChild(ta)
  try {
    ta.focus({ preventScroll: true })
    ta.select()
    ta.setSelectionRange(0, text.length)
    return document.execCommand('copy')
  } catch {
    return false
  } finally {
    ta.remove()
    prevFocus?.focus?.({ preventScroll: true })
  }
}

const CLIP_HELP_KEY = 'fc_clip_help_hide_'
export const isClipHelpDismissed = (): boolean => localStorage.getItem(CLIP_HELP_KEY + window.location.origin) === '1'
export const dismissClipHelp = (): void => localStorage.setItem(CLIP_HELP_KEY + window.location.origin, '1')

/** Copy the original picture of an asset to the system clipboard as an image. */
export async function copyAssetImage(assetId: string, nonce?: string): Promise<Blob> {
  const blobPromise = fetchAssetBlob(assetId)
  if (window.isSecureContext && navigator.clipboard && 'ClipboardItem' in window) {
    const pngPromise = blobPromise.then(toPng)
    try {
      // Pass Promise<Blob> synchronously inside the user gesture so transient activation never expires while fetching/transcoding.
      await navigator.clipboard.write([new ClipboardItem({ 'image/png': pngPromise })])
      return await pngPromise
    } catch { /* Browser without Promise<Blob> support or transient permission failure; retry below */ }
    const png = await pngPromise
    try {
      await navigator.clipboard.write([new ClipboardItem({ 'image/png': png })])
      return png
    } catch { /* permission denied or unsupported: try the selection method below */ }
    await copyViaSelection(png, nonce)
    return png
  }
  const blob = await blobPromise
  await copyViaSelection(blob, nonce)
  return blob
}

/** Pictures and canvas nodes copied inside the app are also remembered here, so Ctrl+V works on any board
 *  even when the browser refuses to put data on the system clipboard (plain http pages on the LAN). */
const KEY = 'fc_clip'
export interface CopiedImage { id: string; w: number; h: number }
export interface CopiedNode {
  id: string
  type: string
  position: { x: number; y: number }
  width?: number
  height?: number
  data: Record<string, unknown>
}
export interface CopiedEdge {
  id: string
  source: string
  target: string
  className?: string
}
export interface CopiedClip {
  items: CopiedImage[]
  nodes?: CopiedNode[]
  edges?: CopiedEdge[]
  nonce: string
  ts: number
  sysCopied?: boolean
  sysText?: boolean
  pngSize?: number
}

export function rememberCopied(items: CopiedImage[], nodes?: CopiedNode[], edges?: CopiedEdge[]): string {
  const nonce = `${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 8)}`
  const clip: CopiedClip = {
    items,
    ...(nodes?.length ? { nodes } : {}),
    ...(edges?.length ? { edges } : {}),
    nonce,
    ts: Date.now(),
  }
  localStorage.setItem(KEY, JSON.stringify(clip))
  return nonce
}

export function markCopiedSystem(nonce: string, pngSize: number): void {
  const clip = recallCopiedClip()
  if (!clip || clip.nonce !== nonce) return
  localStorage.setItem(KEY, JSON.stringify({ ...clip, sysCopied: true, sysText: false, pngSize }))
}

export function markCopiedText(nonce: string): void {
  const clip = recallCopiedClip()
  if (!clip || clip.nonce !== nonce) return
  localStorage.setItem(KEY, JSON.stringify({ ...clip, sysCopied: false, sysText: true, pngSize: undefined }))
}

export function recallCopiedClip(): CopiedClip | null {
  try {
    const v = JSON.parse(localStorage.getItem(KEY) || 'null')
    if (Array.isArray(v)) {
      const items = v.filter((x): x is CopiedImage => !!x && typeof x.id === 'string')
      return items.length ? { items, nonce: '', ts: 0 } : null
    }
    if (v && typeof v === 'object') {
      const items = Array.isArray(v.items)
        ? v.items.filter((x: unknown): x is CopiedImage => !!x && typeof (x as CopiedImage).id === 'string')
        : []
      const nodes = Array.isArray(v.nodes)
        ? v.nodes.filter((x: unknown): x is CopiedNode => !!x && typeof (x as CopiedNode).id === 'string' && typeof (x as CopiedNode).type === 'string')
        : undefined
      const edges = Array.isArray(v.edges)
        ? v.edges.filter((x: unknown): x is CopiedEdge => !!x && typeof (x as CopiedEdge).source === 'string' && typeof (x as CopiedEdge).target === 'string')
        : undefined
      if (!items.length && !nodes?.length) return null
      return {
        items,
        ...(nodes?.length ? { nodes } : {}),
        ...(edges?.length ? { edges } : {}),
        nonce: String(v.nonce || ''),
        ts: Number(v.ts || 0),
        sysCopied: !!v.sysCopied,
        sysText: !!v.sysText,
        pngSize: Number(v.pngSize || 0) || undefined,
      }
    }
    return null
  } catch { return null }
}

export function recallCopied(): CopiedImage[] {
  return recallCopiedClip()?.items ?? []
}

export function clipNonceFromHtml(html: string): string | null {
  const m = html.match(/data-fc-clip=["']([^"']+)["']/i)
  return m ? m[1] : null
}

/** The picture inside a pasted HTML fragment (data: URLs only), as a File. */
export async function imageFromHtml(html: string): Promise<File | null> {
  const m = html.match(/<img[^>]+src=["']data:(image\/[a-z0-9.+-]+);base64,([^"']+)["']/i)
  if (!m) return null
  const bin = atob(m[2].replace(/\s+/g, ''))
  const bytes = new Uint8Array(bin.length)
  for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i)
  const mime = m[1].toLowerCase()
  const ext = (mime.split('/')[1] || 'png').replace('+xml', '')
  return new File([bytes], `pasted.${ext}`, { type: mime })
}
