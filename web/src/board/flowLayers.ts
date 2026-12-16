import { api, assetUrl, type ResultFile } from '../api'
import type { ImageData } from '../types'

export function flowResultLayers(data: ImageData) {
  return data.resultFiles?.filter(file => file.mime.startsWith('image/') && file.mime !== 'image/svg+xml') ?? []
}

export function flowLayerBackground(data: ImageData) {
  return data.resultBackgroundEnabled ? data.resultBackgroundColor ?? '#ffffff' : undefined
}

export async function snapshotFlowLayers(data: ImageData, layers: ResultFile[]): Promise<string> {
  const visible = layers.filter((_, index) => !data.hiddenResultLayers?.includes(index))
  const background = flowLayerBackground(data)
  if (!background && visible.length === 1 && visible[0].w === data.w && visible[0].h === data.h) {
    return visible[0].id
  }

  const imageCanvas = document.createElement('canvas')
  imageCanvas.width = data.w
  imageCanvas.height = data.h
  const ctx = imageCanvas.getContext('2d')
  if (!ctx) throw new Error('无法创建图层预览')
  if (background) {
    ctx.fillStyle = background
    ctx.fillRect(0, 0, data.w, data.h)
  }

  const images = await Promise.all(visible.map(async layer => {
    const image = new Image()
    image.src = assetUrl(layer.id)
    await image.decode()
    return image
  }))
  visible.forEach((layer, index) => {
    ctx.drawImage(images[index], 0, 0, layer.w ?? data.w, layer.h ?? data.h)
  })

  const blob = await new Promise<Blob>((resolve, reject) => {
    imageCanvas.toBlob(image => image ? resolve(image) : reject(new Error('无法导出图层预览')), 'image/png')
  })
  return (await api.uploadAsset(blob)).id
}
