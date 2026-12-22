/* Node icons. Collection and banana are the supplied SVGs (recoloured with currentColor); the mark is the TerryDirector logo. */

interface IconProps { size?: number | string; className?: string }

const wrap = (viewBox: string, children: React.ReactNode, { size = '1em', className }: IconProps) => (
  <svg className={`ico${className ? ` ${className}` : ''}`} viewBox={viewBox} width={size} height={size} fill="currentColor" aria-hidden="true">{children}</svg>
)

/** Reference collection (2x2 grid of frames). */
export const CollectionIcon = (p: IconProps) => wrap('0 0 1024 1024', (
  <path d="M364.3 204.5v159.8H204.5V204.5h159.8M470.8 98H98v372.8h372.8V98zM364.3 661v159.8H204.5V661h159.8m106.5-106.5H98v372.8h372.8V554.5zM819.2 661v159.8H659.4V661h159.8m106.5-106.5H553v372.8h372.8V554.5h-0.1zM820.5 205v160.5H659.9V205h160.6M927.4 98H553v374.5h374.5V98h-0.1z" />
), p)

/** Generation card (banana, as in Nano Banana). */
export const BananaIcon = (p: IconProps) => wrap('0 0 1024 1024', (
  <path d="M951.6 553.8c-19.8-60-65.2-104.5-37.4-161.5 10.4-21-17.5-41.5-17.5-41.5-4.8-0.6-22.7-45.2-33.1-60.7-10.8-15.8-11.7-29.6-20.3-16.1-25.1 39.2-161.9 137-304.3 71.1-142.3-65.8-183.2-162.5-213.9-200.9-30.6-38.4-58.8-55.3-68.7-48-9.7 7.2-24.5 7.1-25 16.9 0 0-40.7 122 39.8 228.3C351.8 447.6 463.1 519 581.9 520.3c10.1 0.1 19.8-0.1 29-0.6-28.9 7.5-60.6 11.2-95 9.1-189.6-11.2-279.8-97.2-331.9-125.5-51.9-28.3-91.4-34.5-98.9-22.7s-24.2 17.6-20.3 28.3c0 0 10.5 146.6 149.5 226.6 139 79.7 296.5 109.7 430.1 62 44.8-16.1 80.2-34.4 107.6-54-20.9 23.9-47.3 44.2-81.7 58.4-174.1 72.1-291.8 34.3-350.5 31.4-58.6-2.8-96.5 8.7-98.2 22.5-1.7 13.8-13.9 26.3-5.8 34.1 0 0 72.9 126.5 231.6 137.9C606 938.9 759.6 897.5 858.2 797c98.8-100.9 113.3-183.3 93.4-243.2z" />
), p)

/** ChatGPT image model: a six-petal flower (three outlined capsules rotated by 60 degrees). */
export const RosetteIcon = (p: IconProps) => wrap('0 0 24 24', (
  <g fill="none" stroke="currentColor" strokeWidth="1.5" strokeLinejoin="round">
    <rect x="8.4" y="2.6" width="7.2" height="18.8" rx="3.6" />
    <rect x="8.4" y="2.6" width="7.2" height="18.8" rx="3.6" transform="rotate(60 12 12)" />
    <rect x="8.4" y="2.6" width="7.2" height="18.8" rx="3.6" transform="rotate(120 12 12)" />
  </g>
), p)

/** Uploaded / generated picture. */
export const ImageIcon = (p: IconProps) => wrap('0 0 16 16', (
  <path fillRule="evenodd" d="M3 2h10a1.5 1.5 0 0 1 1.5 1.5v9A1.5 1.5 0 0 1 13 14H3a1.5 1.5 0 0 1-1.5-1.5v-9A1.5 1.5 0 0 1 3 2Zm0 1.2a.3.3 0 0 0-.3.3v5.6l2.3-2.5a.9.9 0 0 1 1.3 0l2 2.1 1.3-1.2a.9.9 0 0 1 1.2 0l2.2 2V3.5a.3.3 0 0 0-.3-.3H3Zm8.2 1.4a1.1 1.1 0 1 1 0 2.2 1.1 1.1 0 0 1 0-2.2Z" />
), p)

/** Video generation card / video result (a clapper-free play-in-frame glyph). */
export const VideoIcon = (p: IconProps) => wrap('0 0 24 24', (
  <path fillRule="evenodd" d="M4 5h11a2 2 0 0 1 2 2v2.4l3.4-2a.8.8 0 0 1 1.2.7v8.8a.8.8 0 0 1-1.2.7l-3.4-2V17a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V7a2 2 0 0 1 2-2Zm0 1.6a.4.4 0 0 0-.4.4v10c0 .2.2.4.4.4h11c.2 0 .4-.2.4-.4V7a.4.4 0 0 0-.4-.4H4Zm5 2.3 4 3.1-4 3.1V8.9Z" />
), p)

/** Audio generation card / audio result (microphone with sound wave). */
export const AudioIcon = (p: IconProps) => wrap('0 0 24 24', (
  <g fill="none" stroke="currentColor" strokeWidth="1.9" strokeLinecap="round" strokeLinejoin="round">
    <rect x="9" y="3" width="6" height="10" rx="3" />
    <path d="M5 10a7 7 0 0 0 14 0" />
    <path d="M12 17v4M8 21h8" />
  </g>
), p)

/** Waveform / audio edit icon. */
export const WaveIcon = (p: IconProps) => wrap('0 0 24 24', (
  <g fill="none" stroke="currentColor" strokeWidth="1.9" strokeLinecap="round" strokeLinejoin="round">
    <path d="M3 12h2l2-5 3 10 3-13 3 11 2-3h3" />
  </g>
), p)

/** Annotate: a pencil drawing a stroke. */
export const MarkIcon = (p: IconProps) => wrap('0 0 24 24', (
  <path d="M16.9 3.3a2.1 2.1 0 0 1 3 0l.8.8a2.1 2.1 0 0 1 0 3L8.6 19.2 3.5 20.5l1.3-5.1L16.9 3.3Zm1.5 1.5L6.5 16.7l-.5 2.3 2.3-.6L20.2 6.5l-1.8-1.7ZM13 20.2h8v1.6h-8v-1.6Z" />
), p)

/** Whiteboard: blank board with a scribble stroke. */
export const WhiteboardIcon = (p: IconProps) => wrap('0 0 24 24', (
  <g fill="none" stroke="currentColor" strokeWidth="1.9" strokeLinecap="round" strokeLinejoin="round">
    <rect x="3" y="4" width="18" height="14" rx="2.5" />
    <path d="M7.5 12.5c1.5-2.8 3.2-2.8 4.4 0s2.9 2.8 4.6-1.5" />
    <path d="M8 21h8" />
  </g>
), p)

/** Download: downward arrow into a tray. */
export const DownloadIcon = (p: IconProps) => wrap('0 0 24 24', (
  <g fill="none" stroke="currentColor" strokeWidth="1.9" strokeLinecap="round" strokeLinejoin="round">
    <path d="M12 4v11m0 0-4-4m4 4 4-4" />
    <path d="M4 17v2a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-2" />
  </g>
), p)

/** Delete: trash bin. */
export const TrashIcon = (p: IconProps) => wrap('0 0 24 24', (
  <g fill="none" stroke="currentColor" strokeWidth="1.9" strokeLinecap="round" strokeLinejoin="round">
    <path d="M4 7h16" />
    <path d="M9 7V5a1 1 0 0 1 1-1h4a1 1 0 0 1 1 1v2" />
    <path d="M6 7l1 12a2 2 0 0 0 2 2h6a2 2 0 0 0 2-2l1-12" />
    <path d="M10 11v6M14 11v6" />
  </g>
), p)

/** Duplicate / copy: overlapping rectangles. */
export const CopyIcon = (p: IconProps) => wrap('0 0 24 24', (
  <g fill="none" stroke="currentColor" strokeWidth="1.9" strokeLinecap="round" strokeLinejoin="round">
    <rect x="9" y="9" width="11" height="11" rx="2" />
    <path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1" />
  </g>
), p)

/** Expand / fullscreen editor: diagonal outward arrows. */
export const ExpandIcon = (p: IconProps) => wrap('0 0 24 24', (
  <g fill="none" stroke="currentColor" strokeWidth="1.9" strokeLinecap="round" strokeLinejoin="round">
    <path d="M15 3h6v6" />
    <path d="M9 21H3v-6" />
    <path d="M21 3l-7 7" />
    <path d="M3 21l7-7" />
  </g>
), p)

/** Retry: circular reload arrow. */
export const RetryIcon = (p: IconProps) => wrap('0 0 24 24', (
  <g fill="none" stroke="currentColor" strokeWidth="1.9" strokeLinecap="round" strokeLinejoin="round">
    <path d="M21 12a9 9 0 1 1-2.64-6.36L21 8" />
    <path d="M21 3v5h-5" />
  </g>
), p)

/** Composite layers: stacked diamonds. */
export const LayersIcon = (p: IconProps) => wrap('0 0 24 24', (
  <path fill="none" stroke="currentColor" strokeWidth="1.9" strokeLinecap="round" strokeLinejoin="round"
        d="m12.83 2.18a2 2 0 0 0-1.66 0L2.6 6.08a1 1 0 0 0 0 1.83l8.58 3.91a2 2 0 0 0 1.66 0l8.58-3.9a1 1 0 0 0 0-1.83ZM2 12a1 1 0 0 0 .58.91l8.6 3.91a2 2 0 0 0 1.65 0l8.58-3.9A1 1 0 0 0 22 12M2 17a1 1 0 0 0 .58.91l8.6 3.91a2 2 0 0 0 1.65 0l8.58-3.9A1 1 0 0 0 22 17" />
), p)

/** Lightning bolt: credits a generation will cost. */
export const BoltIcon = (p: IconProps) => wrap('0 0 16 16', (
  <path d="M9.2 1 3.5 9h3.7l-.9 6 6.2-8.3H8.4L9.2 1Z" />
), p)

/** Closed padlock: board is open read-only while another window edits it. */
export const LockIcon = (p: IconProps) => wrap('0 0 24 24', (
  <g fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
    <rect x="5" y="11" width="14" height="10" rx="2.2" />
    <path d="M8 11V7.5a4 4 0 0 1 8 0V11" />
  </g>
), p)

/** Open padlock: edit lock is free and can be claimed. */
export const UnlockIcon = (p: IconProps) => wrap('0 0 24 24', (
  <g fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
    <rect x="5" y="11" width="14" height="10" rx="2.2" />
    <path d="M8 11V7.5a4 4 0 0 1 7.6-1.7" />
  </g>
), p)

/** Downward chevron caret (rotate via CSS for right/up). */
export const ChevronIcon = (p: IconProps) => wrap('0 0 16 16', (
  <path fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" d="M4 6l4 4 4-4" />
), p)

/** Sparkle, used on the generate button. */
export const SparkleIcon = (p: IconProps) => wrap('0 0 1024 1024', (
  <path d="M424.106667 801.28L469.333333 938.666667l65.28-180.053334a213.333333 213.333333 0 0 1 121.6-125.44L853.333333 554.666667l-180.053333-64.426667A199.253333 199.253333 0 0 1 554.666667 377.6L469.333333 170.666667 411.733333 320a337.066667 337.066667 0 0 1-218.453333 202.24L85.333333 554.666667l149.333334 52.906666a305.493333 305.493333 0 0 1 189.44 193.706667zM775.253333 298.666667l12.373334 37.546666 17.493333-49.066666a58.453333 58.453333 0 0 1 33.28-34.133334l53.76-21.333333-49.066667-17.493333a56.746667 56.746667 0 0 1-32.426666-29.866667L787.626667 128l-15.786667 42.666667a92.586667 92.586667 0 0 1-59.733333 55.04l-29.44 7.253333 42.666666 14.08A85.333333 85.333333 0 0 1 775.253333 298.666667z" />
), p)

/** TerryDirector brand mark, theme-coloured disc with a dark glyph (the favicon in public/mark.svg matches). */
export const BrandMark = ({ size = 22, className }: IconProps) => (
  <svg className={`ico brand${className ? ` ${className}` : ''}`} viewBox="0 0 300 300" width={size} height={size} aria-label="Terry">
    <circle cx="150" cy="150" r="150" fill="var(--accent)" />
    <g transform="translate(52.5 86) scale(.785)" fill="#10140a">
      <path d="M247.08,26.37h0C242.86,10.46,227.78,0,211.41,0H22.9A15.39,15.39,0,0,0,7.52,15.38h0A15.39,15.39,0,0,0,22.91,30.76l177.48-.1c6.68,0,13.74,4.26,15.48,10.74h0a18.67,18.67,0,0,1-.5,10.47l-4.51,14.4a4.11,4.11,0,0,0,4,5.34l19.74-.19a7.17,7.17,0,0,0,6.79-5.08l4.72-15.41A43.09,43.09,0,0,0,247.08,26.37Z" />
      <path d="M145.05,104.57l-9.79-20.36a10.51,10.51,0,0,0-9.47-6H112.21l6.34-19.17A14.88,14.88,0,0,0,117.83,48h0a14.89,14.89,0,0,0-13.42-8.44h-23A8.83,8.83,0,0,0,73,45.73L38.83,155.37A5.88,5.88,0,0,0,44.44,163H79.85a8.85,8.85,0,0,0,8.45-6.26l14-45.92h38.84A4.35,4.35,0,0,0,145.05,104.57Z" />
      <path d="M177.9,156.32c2.08,4.32,5.82,6.67,9.92,6.67h33.67a5.92,5.92,0,0,0,5.34-8.49l-21.92-45.59h18.44a6.81,6.81,0,0,0,6.52-4.83l6-19.64a4.79,4.79,0,0,0-4.58-6.19h-84a4.35,4.35,0,0,0-3.92,6.24Z" />
      <path d="M35,45.28.26,155.79A5.54,5.54,0,0,0,5.54,163H16.72a8.23,8.23,0,0,0,7.85-5.76L59.32,46.73A5.54,5.54,0,0,0,54,39.52H42.86A8.21,8.21,0,0,0,35,45.28Z" />
    </g>
  </svg>
)
