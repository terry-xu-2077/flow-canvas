import type { Node } from '@xyflow/react'
import type { ModelInfo, ResultFile } from './api'
import type { CropRatio } from './imageCrop'
import type { RefInfo } from './PromptEditor'

export interface JobState {
  id: string
  status: 'queued' | 'running' | 'done' | 'failed' | 'cancelled'
  progress: string
  error?: string | null
}

export interface GenData extends Record<string, unknown> {
  prompt: string
  model: string
  ratio: string
  size: string
  quality?: string // quality tier of the models that have one; empty = the platform's default
  count: number
  jobs: JobState[]
  handled: string[] // job ids whose result image was already placed on the canvas
  refIds?: string[] // stable reference numbering of this card: <Picture N> = refIds[N-1]; entries are never reused
  onlyRefs?: boolean // send only the pictures the prompt mentions (<Picture N>) instead of every connected one
  notice?: string
}

/** Video generation card: same prompt / reference handling as the image card, plus the video settings. */
export interface VGenData extends Record<string, unknown> {
  prompt: string
  model: string // terry2api model id, "provider:name"
  ratio: string
  resolution: string
  duration: number // seconds, 0 = the model's default
  sound: boolean
  mode: 'auto' | 'reference' // auto: 1 picture = first frame, 2 = first + last frame, more = references
  count: number
  jobs: JobState[]
  handled: string[]
  refIds?: string[]
  onlyRefs?: boolean
  notice?: string
}

export interface RefSnapshot {
  assetId: string
  w: number
  h: number
  name?: string
}

export interface ImageGenSpec {
  kind: 'image'
  model: string
  prompt: string
  ratio: string
  size: string
  quality?: string
  refs: string[]
  refMetas?: RefSnapshot[]
  onlyRefs?: boolean
}

export interface VideoGenSpec {
  kind: 'video'
  model: string
  prompt: string
  ratio: string
  resolution: string
  duration: number
  sound: boolean
  mode: 'auto' | 'reference'
  refs: string[]
  refMetas?: RefSnapshot[]
  onlyRefs?: boolean
}

export interface UpscaleSpec {
  kind: 'upscale'
  asset: string
  size: string
  originSpec?: ImageGenSpec
}

export interface AudioGenSpec {
  kind: 'audio'
  model: string
  text: string
  voiceDesc: string
  seed: number
  usedSeed?: number
  streamPreview: boolean
  options: Record<string, unknown>
}

export type CardGenSpec = ImageGenSpec | VideoGenSpec | AudioGenSpec | UpscaleSpec

export interface AudioKeyframe {
  id: number
  t: number
  rampLeft: number
  rampRight: number
  ease?: 'smooth' | 'linear' | 'easeIn' | 'easeOut'
}

export interface AudioTrackCurve {
  segments: number[]
  keyframes: AudioKeyframe[]
}

export interface AudioClip {
  id: number
  start: number
  end: number
}

export interface AudioEditData {
  baseAssetId: string
  clips?: AudioClip[]
  speedTrack: AudioTrackCurve
  pitchTrack: AudioTrackCurve
  autoGain: boolean
  autoGainMode: 'gentle' | 'standard' | 'strong'
  toneDetail: number
}

export interface AGenData extends Record<string, unknown> {
  text: string
  voiceDesc: string
  model: string
  seed: number
  streamPreview: boolean
  count: number
  modelOptions?: Record<string, Record<string, unknown>>
  jobs: JobState[]
  handled: string[]
  notice?: string
}

export interface AudioData extends Record<string, unknown> {
  assetId: string
  fileName?: string
  duration?: number
  sampleRate?: number
  channels?: number
  seed?: number
  text?: string
  voiceDesc?: string
  label?: string
  genSpec?: AudioGenSpec
  audioEdit?: AudioEditData
  streamPreview?: boolean
  pending?: boolean
  jobId?: string
  status?: string
  progress?: string
  error?: string | null
}

export interface VideoData extends Record<string, unknown> {
  assetId: string
  w: number // aspect only (the real pixel size is not known)
  h: number
  label?: string // "厂商 · 模型名" that made the video
  prompt?: string
  genSpec?: VideoGenSpec
  pending?: boolean
  jobId?: string
  status?: string
  progress?: string
  error?: string | null
}

/** One layer of an annotated picture. Coordinates are in pixels of the base image.
 *  pen: all points; arrow / ellipse / rect: [start, end]; text: [position]. `size` is relative (1000 px of the long side = 1). */
export type ShapeKind = 'pen' | 'arrow' | 'ellipse' | 'rect' | 'text'
export interface Shape {
  id: string
  t: ShapeKind
  color: string
  size: number
  pts: [number, number][]
  text?: string
  rotation?: number // radians around the layer's center
  scale?: number // uniform multiplier for geometry, stroke and text
  blur?: number // gaussian blur radius for pen strokes (relative: 1 = 1/1000 of the long side)
}
export interface CropRect { x: number; y: number; w: number; h: number }
/** The editable source of an edited picture. Crop and layer coordinates refer to the untouched base image. */
export interface Markup { base: string; w: number; h: number; shapes: Shape[]; crop?: CropRect; cropRatio?: CropRatio }

/** One stroke on a layer's visibility mask (coordinates are in the layer image's own pixels). */
export interface MaskStroke {
  id: string
  erase: boolean // true = hide (transparent on mask), false = reveal (opaque on mask)
  size: number   // brush diameter in canvas long-side units (1 = 1/1000 of canvas long side)
  pts: [number, number][]
}

/** One image layer in a non-destructive multi-layer composite. */
export interface ComposeLayer {
  id: string
  assetId: string
  w: number
  h: number
  name?: string
  x: number
  y: number
  scale: number
  rotation: number
  opacity: number
  visible: boolean
  maskBlur: number
  maskInverted?: boolean
  maskStrokes: MaskStroke[]
}

/** The editable source of a composited image node (PS-style layers + blurred masks). */
export interface ComposeData {
  w: number
  h: number
  layers: ComposeLayer[] // bottom-to-top
}

export interface ImageData extends Record<string, unknown> {
  assetId: string
  resultFiles?: ResultFile[]
  hiddenResultLayers?: number[]
  resultBackgroundEnabled?: boolean
  resultBackgroundColor?: string
  markup?: Markup // assetId is the exported edit, markup is its editable source
  compose?: ComposeData // assetId is the exported composite, compose is its editable layers & masks
  whiteboard?: boolean // blank canvas card that can be drawn and written on in MarkupEditor
  w: number
  h: number
  prompt?: string
  // a placeholder while its job runs (the node is filled in place when the image is ready)
  pending?: boolean
  jobId?: string
  upscale?: boolean // the placeholder belongs to an enlarge job (not to a generation card)
  upscaleSize?: string // target size ("4K" / "6K") remembered so a failed enlarge card can retry
  genSpec?: ImageGenSpec | UpscaleSpec // submitted request snapshot (for self-contained retry & recreate)
  label?: string // "厂商 · 模型名" that made the picture
  status?: string
  progress?: string
  error?: string | null
}

export interface Slot { id: string; assetId?: string; w?: number; h?: number; name?: string }

export interface RefsetData extends Record<string, unknown> {
  slots: Slot[]
  collapsed?: boolean
}

export type GenNodeType = Node<GenData, 'gen'>
export type ImageNodeType = Node<ImageData, 'image'>
export type RefsetNodeType = Node<RefsetData, 'refset'>
export type VGenNodeType = Node<VGenData, 'vgen'>
export type VideoNodeType = Node<VideoData, 'video'>
export type AGenNodeType = Node<AGenData, 'agen'>
export type AudioNodeType = Node<AudioData, 'audio'>
export type CanvasNode = GenNodeType | ImageNodeType | RefsetNodeType | VGenNodeType | VideoNodeType | AGenNodeType | AudioNodeType

export const GEN_WIDTH = 480
export const GEN_HEIGHT = 280
export const AGEN_WIDTH = 480
export const AGEN_HEIGHT = 340
export const IMAGE_WIDTH = 280
export const REFSET_WIDTH = 420
export const VIDEO_WIDTH = 480
export const AUDIO_WIDTH = 420
export const AUDIO_HEIGHT = 175

export interface CanvasActions {
  submitting: ReadonlySet<string>   // cards whose 生成 request is still on its way (a second click does nothing)
  models: ModelInfo[]
  maxCount: number
  patchNode: (id: string, patch: Record<string, unknown>) => void
  editSlots: (id: string, fn: (slots: Slot[]) => Slot[]) => void
  dissolve: (id: string) => void
  generate: (id: string) => void
  generateVideo: (id: string) => void
  generateAudio: (id: string) => void
  retryNode: (id: string) => void
  cancelNode: (id: string) => void
  recreateFrom: (id: string) => void
  cancelJobs: (id: string) => void
  duplicate: (id: string) => void
  continueFrom: (imageIds: string[]) => void
  editImage: (id: string) => void
  editAudio: (id: string) => void
  preview: (assetId: string) => void
  refCount: (genId: string) => number
  refsOf: (genId: string) => (RefInfo | undefined)[]
}
