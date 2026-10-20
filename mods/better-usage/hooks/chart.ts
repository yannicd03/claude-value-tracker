import type { ForecastWindow, Ghost, SizeHistory } from '../types'

// Colors as 0x00RRGGBB, picked to read on both dark and light terminals.
export const COLORS = {
  used: 0x4fc3f7,
  area: 0x2f7d9c,
  proj: 0xffb74d,
  band: 0xa0782e,
  cap: 0xef5350,
  pace: 0x8c8c8c,
  ghost: 0x7a7aa8,
  grid: 0x5c5c5c,
  now: 0xb0b0b0,
  label: 0x9e9e9e,
} as const

const DEFAULT_COLOR = 0x01000000

// Drawing order, lowest first: a cell shows the highest layer that has a dot in it.
const LAYERS = ['grid', 'ghost', 'pace', 'area', 'band', 'now', 'cap', 'proj', 'used'] as const
export type Layer = (typeof LAYERS)[number]
const LAYER_INDEX = Object.fromEntries(LAYERS.map((l, i) => [l, i])) as Record<Layer, number>

// Braille dot bit for pixel (x & 1, y & 3) inside a 2x4 cell.
const DOT = [
  [0x01, 0x08],
  [0x02, 0x10],
  [0x04, 0x20],
  [0x40, 0x80],
] as const

/** A braille canvas: every terminal cell is 2x4 pixels, one color per cell. */
export class Canvas {
  readonly columns: number
  readonly rows: number
  readonly width: number
  readonly height: number
  private readonly bits: Uint8Array
  private readonly glyphs = new Map<number, { cp: number; fg: number }>()

  constructor(columns: number, rows: number) {
    this.columns = columns
    this.rows = rows
    this.width = columns * 2
    this.height = rows * 4
    this.bits = new Uint8Array(columns * rows * LAYERS.length)
  }

  dot(layer: Layer, x: number, y: number): void {
    const px = Math.round(x)
    const py = Math.round(y)
    if (px < 0 || py < 0 || px >= this.width || py >= this.height) return
    const cell = (py >> 2) * this.columns + (px >> 1)
    this.bits[cell * LAYERS.length + LAYER_INDEX[layer]]! |= DOT[py & 3]![px & 1]!
  }

  /** A line between two pixels; `dash` > 0 draws `dash` pixels on, `dash` off. */
  line(layer: Layer, x0: number, y0: number, x1: number, y1: number, dash = 0): void {
    let x = Math.round(x0)
    let y = Math.round(y0)
    const xe = Math.round(x1)
    const ye = Math.round(y1)
    const dx = Math.abs(xe - x)
    const dy = -Math.abs(ye - y)
    const sx = x < xe ? 1 : -1
    const sy = y < ye ? 1 : -1
    let err = dx + dy
    for (let i = 0; ; i++) {
      if (dash === 0 || Math.floor(i / dash) % 2 === 0) this.dot(layer, x, y)
      if (x === xe && y === ye) break
      const e2 = 2 * err
      if (e2 >= dy) {
        err += dy
        x += sx
      }
      if (e2 <= dx) {
        err += dx
        y += sy
      }
    }
  }

  /** Text over the dots, one ASCII glyph per cell. */
  text(column: number, row: number, value: string, fg: number = COLORS.label): void {
    if (row < 0 || row >= this.rows) return
    for (let i = 0; i < value.length; i++) {
      const c = column + i
      if (c < 0 || c >= this.columns) continue
      this.glyphs.set(row * this.columns + c, { cp: value.charCodeAt(i), fg })
    }
  }

  /** The glyph and color of one cell, for tests and the encoder. */
  cell(column: number, row: number): { cp: number; fg: number } {
    const index = row * this.columns + column
    const glyph = this.glyphs.get(index)
    if (glyph) return glyph
    for (let l = LAYERS.length - 1; l >= 0; l--) {
      const b = this.bits[index * LAYERS.length + l]!
      if (b !== 0) return { cp: 0x2800 | b, fg: COLORS[LAYERS[l]!] }
    }
    return { cp: 0x20, fg: DEFAULT_COLOR }
  }

  /** RasterProps `cells`: base64 of little-endian u32 `[codePoint, fg, bg]` per cell. */
  encode(): string {
    const words = new Uint32Array(this.columns * this.rows * 3)
    for (let r = 0; r < this.rows; r++) {
      for (let c = 0; c < this.columns; c++) {
        const { cp, fg } = this.cell(c, r)
        const at = (r * this.columns + c) * 3
        words[at] = cp
        words[at + 1] = fg
        words[at + 2] = DEFAULT_COLOR
      }
    }
    return base64(new Uint8Array(words.buffer))
  }
}

const B64 = 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/'

export function base64(bytes: Uint8Array): string {
  let out = ''
  for (let i = 0; i < bytes.length; i += 3) {
    const a = bytes[i]!
    const b = bytes[i + 1]
    const c = bytes[i + 2]
    out += B64[a >> 2]
    out += B64[((a & 3) << 4) | ((b ?? 0) >> 4)]
    out += b === undefined ? '=' : B64[((b & 15) << 2) | ((c ?? 0) >> 6)]
    out += c === undefined ? '=' : B64[c & 63]
  }
  return out
}

export type ChartOptions = {
  columns: number
  rows: number
  now: number
  utcOffset: number
  showGhosts: boolean
}

const Y_MAX = 105
const GUTTER = 5

const clamp = (v: number, lo: number, hi: number) => Math.min(hi, Math.max(lo, v))

/**
 * Hour or day boundaries in local time inside the window (`ts`, drawn as
 * gridlines) and where each label sits (`at`: the hour itself, or a day's noon).
 */
export function ticks(w: ForecastWindow, utcOffset: number): { ts: number; at: number; label: string }[] {
  const daily = w.length_s > 86_400
  const step = daily ? 86_400 : 3_600
  const out: { ts: number; at: number; label: string }[] = []
  let local = Math.ceil((w.start_ts + utcOffset) / step) * step
  if (daily) local -= step
  for (; local - utcOffset <= w.resets_at; local += step) {
    const ts = local - utcOffset
    const at = daily ? Math.min(Math.max(ts + step / 2, w.start_ts), w.resets_at) : ts
    if (ts < w.start_ts && at - w.start_ts < 3 * 3_600) continue
    out.push({ ts, at, label: daily ? weekday(local) : `${pad(new Date(local * 1000).getUTCHours())}:00` })
  }
  return out
}

const pad = (n: number) => String(n).padStart(2, '0')
const DAYS = ['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat']
const weekday = (localTs: number) => DAYS[new Date(localTs * 1000).getUTCDay()]!

/** The observed path from the window's start (at 0%) through every reading. */
export function observed(w: ForecastWindow): [number, number][] {
  const pts = [...w.points].sort((a, b) => a[0] - b[0])
  if (pts.length === 0 || pts[0]![0] > w.start_ts + 1) pts.unshift([w.start_ts, 0])
  return pts
}

/**
 * The median trajectory of past windows, as `[fraction elapsed, percent]`.
 *
 * Usage never falls inside a window, so a past window holds its last reading
 * until its end; a fraction counts only once at least two windows reach it.
 */
export function typicalPath(ghosts: Ghost[], steps = 60): [number, number][] {
  const paths = ghosts
    .map(g => {
      const p = [...g.points].sort((a, b) => a[0] - b[0])
      // Every window starts empty: anchor each path at 0% so a late first sample is not a jump.
      if (p.length > 0 && p[0]![0] > 0) p.unshift([0, 0])
      return p
    })
    .filter(p => p.length >= 2)
  if (paths.length < 2) return paths[0] ?? []
  const out: [number, number][] = []
  for (let i = 0; i <= steps; i++) {
    const f = i / steps
    const values = paths
      .map(p => (f >= p[p.length - 1]![0] ? p[p.length - 1]![1] : (at(p, f) ?? 0)))
      .sort((a, b) => a - b)
    if (values.length < 2) continue
    const mid = values.length >> 1
    out.push([f, values.length % 2 ? values[mid]! : (values[mid - 1]! + values[mid]!) / 2])
  }
  return out
}

/** Percent along a polyline at `t`, or null outside it. */
function at(pts: [number, number][], t: number): number | null {
  for (let i = 1; i < pts.length; i++) {
    const [t0, p0] = pts[i - 1]!
    const [t1, p1] = pts[i]!
    if (t >= t0 && t <= t1) return t1 === t0 ? p1 : p0 + ((p1 - p0) * (t - t0)) / (t1 - t0)
  }
  return null
}

/** Where the projection at `rate` %/h stands at `t`, capped at 100. */
function projected(w: ForecastWindow, rate: number, t: number): number {
  return Math.min(100, w.last_pct + (rate * (t - w.last_ts)) / 3600)
}

/** The whole chart of one window as a braille canvas, axis labels included. */
export function plotWindow(w: ForecastWindow, o: ChartOptions): Canvas {
  const columns = clamp(Math.floor(o.columns), GUTTER + 10, 512)
  const rows = clamp(Math.floor(o.rows), 4, 256)
  const canvas = new Canvas(columns, rows)
  const left = GUTTER * 2
  const pw = (columns - GUTTER) * 2
  const ph = (rows - 1) * 4
  const X = (ts: number) => left + ((ts - w.start_ts) / w.length_s) * (pw - 1)
  const Y = (pct: number) => (ph - 1) * (1 - clamp(pct, 0, Y_MAX) / Y_MAX)
  const T = (x: number) => w.start_ts + ((x - left) / (pw - 1)) * w.length_s
  const right = left + pw - 1

  // Grid: 50% dotted, local hour/day boundaries as faint verticals.
  for (let x = left; x <= right; x += 4) canvas.dot('grid', x, Y(50))
  const marks = ticks(w, o.utcOffset)
  for (const tick of marks) if (tick.ts > w.start_ts) for (let y = 0; y < ph; y += 4) canvas.dot('grid', X(tick.ts), y)

  // The cap.
  canvas.line('cap', left, Y(100), right, Y(100), 3)

  // An even burn that lands exactly at 100% when the window resets.
  canvas.line('pace', X(w.start_ts), Y(0), X(w.resets_at), Y(100), 1)

  if (o.showGhosts) {
    const pts = typicalPath(w.ghosts).map(([f, p]) => [X(w.start_ts + f * w.length_s), Y(p)] as const)
    for (let i = 1; i < pts.length; i++) canvas.line('ghost', pts[i - 1]![0], pts[i - 1]![1], pts[i]![0], pts[i]![1])
  }

  // Used so far: a light fill under a solid line.
  const path = observed(w)
  const lastX = X(w.last_ts)
  for (let x = Math.ceil(X(w.start_ts)); x <= lastX; x += 2) {
    const p = at(path, T(x))
    if (p === null) continue
    for (let y = Math.ceil(Y(p)) + 2; y < ph; y += 2) canvas.dot('area', x, y)
  }
  for (let i = 1; i < path.length; i++) {
    canvas.line('used', X(path[i - 1]![0]), Y(path[i - 1]![1]), X(path[i]![0]), Y(path[i]![1]))
  }

  // Projection: the band between the slow and fast rate, and the middle one dashed.
  if (w.rate_lo !== null && w.rate_hi !== null && w.rate_mid !== null && w.last_pct < 100) {
    for (let x = Math.ceil(lastX) + 1; x <= X(w.resets_at); x += 1) {
      const t = T(x)
      const top = Y(projected(w, w.rate_hi, t))
      const bottom = Y(projected(w, w.rate_lo, t))
      for (let y = Math.ceil(top); y <= bottom; y++) if ((x + y) % 2 === 0) canvas.dot('band', x, y)
    }
    const end = w.cap_ts_mid ?? w.resets_at
    canvas.line('proj', lastX, Y(w.last_pct), X(end), Y(projected(w, w.rate_mid, end)), 2)
    if (w.cap_ts_mid !== null) for (let y = Y(100); y < ph; y += 3) canvas.dot('cap', X(w.cap_ts_mid), y)
  }

  // Now.
  if (o.now > w.start_ts && o.now < w.resets_at) for (let y = 0; y < ph; y += 2) canvas.dot('now', X(o.now), y)

  // Axis labels: percent in the gutter, local time along the bottom row.
  canvas.text(0, Math.floor(Y(100) / 4), '100%')
  canvas.text(0, Math.floor(Y(50) / 4), ' 50%')
  canvas.text(0, rows - 2, '  0%')
  let free = GUTTER
  for (const tick of marks) {
    const c = Math.round(X(tick.at) / 2) - Math.floor(tick.label.length / 2)
    const start = clamp(c, GUTTER, columns - tick.label.length)
    if (start < free) continue
    canvas.text(start, rows - 1, tick.label)
    free = start + tick.label.length + 1
  }
  return canvas
}

const hex = (c: number) => `#${c.toString(16).padStart(6, '0')}`

/** The same chart as SVG markup, for the surfaces that draw `Svg`. */
export function svgWindow(w: ForecastWindow, o: { width: number; height: number; now: number; utcOffset: number; showGhosts: boolean }): string {
  const L = 40
  const B = 20
  const T0 = 8
  const R = 8
  const pw = o.width - L - R
  const ph = o.height - T0 - B
  const X = (ts: number) => L + ((ts - w.start_ts) / w.length_s) * pw
  const Y = (pct: number) => T0 + ph * (1 - clamp(pct, 0, Y_MAX) / Y_MAX)
  const f = (n: number) => n.toFixed(1)
  const poly = (pts: [number, number][]) => pts.map(([t, p]) => `${f(X(t))},${f(Y(p))}`).join(' ')
  const parts: string[] = []
  const label = (x: number, y: number, s: string, anchor = 'start') =>
    parts.push(`<text x="${f(x)}" y="${f(y)}" fill="${hex(COLORS.label)}" font-size="11" font-family="ui-monospace,monospace" text-anchor="${anchor}">${s}</text>`)

  for (const p of [0, 50, 100]) label(L - 6, Y(p) + 4, `${p}%`, 'end')
  parts.push(`<line x1="${L}" x2="${L + pw}" y1="${f(Y(50))}" y2="${f(Y(50))}" stroke="${hex(COLORS.grid)}" stroke-dasharray="2 4"/>`)
  for (const tick of ticks(w, o.utcOffset)) {
    if (tick.ts > w.start_ts) parts.push(`<line x1="${f(X(tick.ts))}" x2="${f(X(tick.ts))}" y1="${T0}" y2="${T0 + ph}" stroke="${hex(COLORS.grid)}" stroke-opacity="0.4"/>`)
    label(X(tick.at), o.height - 5, tick.label, 'middle')
  }
  parts.push(`<line x1="${L}" x2="${L + pw}" y1="${f(Y(100))}" y2="${f(Y(100))}" stroke="${hex(COLORS.cap)}" stroke-dasharray="6 4"/>`)
  parts.push(`<line x1="${f(X(w.start_ts))}" y1="${f(Y(0))}" x2="${f(X(w.resets_at))}" y2="${f(Y(100))}" stroke="${hex(COLORS.pace)}" stroke-dasharray="2 3"/>`)
  if (o.showGhosts) {
    for (const g of w.ghosts) {
      const pts = g.points.map(([fr, p]) => [w.start_ts + fr * w.length_s, p] as [number, number])
      parts.push(`<polyline points="${poly(pts)}" fill="none" stroke="${hex(COLORS.ghost)}" stroke-opacity="0.2"/>`)
    }
    const typical = typicalPath(w.ghosts).map(([fr, p]) => [w.start_ts + fr * w.length_s, p] as [number, number])
    if (typical.length > 1) parts.push(`<polyline points="${poly(typical)}" fill="none" stroke="${hex(COLORS.ghost)}" stroke-width="1.5"/>`)
  }
  const path = observed(w)
  parts.push(`<polygon points="${poly([...path, [w.last_ts, 0], [w.start_ts, 0]])}" fill="${hex(COLORS.used)}" fill-opacity="0.15"/>`)
  if (w.rate_lo !== null && w.rate_hi !== null && w.rate_mid !== null && w.last_pct < 100) {
    const steps = 40
    const hi: [number, number][] = []
    const lo: [number, number][] = []
    for (let i = 0; i <= steps; i++) {
      const t = w.last_ts + ((w.resets_at - w.last_ts) * i) / steps
      hi.push([t, projected(w, w.rate_hi, t)])
      lo.push([t, projected(w, w.rate_lo, t)])
    }
    parts.push(`<polygon points="${poly([...hi, ...lo.reverse()])}" fill="${hex(COLORS.proj)}" fill-opacity="0.18"/>`)
    const end = w.cap_ts_mid ?? w.resets_at
    parts.push(`<polyline points="${poly([[w.last_ts, w.last_pct], [end, projected(w, w.rate_mid, end)]])}" fill="none" stroke="${hex(COLORS.proj)}" stroke-width="2" stroke-dasharray="5 4"/>`)
    if (w.cap_ts_mid !== null) {
      parts.push(`<circle cx="${f(X(w.cap_ts_mid))}" cy="${f(Y(100))}" r="4" fill="${hex(COLORS.cap)}"/>`)
    }
  }
  if (o.now > w.start_ts && o.now < w.resets_at) {
    parts.push(`<line x1="${f(X(o.now))}" x2="${f(X(o.now))}" y1="${T0}" y2="${T0 + ph}" stroke="${hex(COLORS.now)}" stroke-dasharray="1 3"/>`)
  }
  parts.push(`<polyline points="${poly(path)}" fill="none" stroke="${hex(COLORS.used)}" stroke-width="2" stroke-linejoin="round"/>`)
  parts.push(`<circle cx="${f(X(w.last_ts))}" cy="${f(Y(w.last_pct))}" r="3.5" fill="${hex(COLORS.used)}"/>`)
  return `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 ${o.width} ${o.height}" width="${o.width}" height="${o.height}">${parts.join('')}</svg>`
}

// ---- words ---------------------------------------------------------------

export function clock(ts: number, utcOffset: number, withDay = false): string {
  const d = new Date((ts + utcOffset) * 1000)
  const hm = `${pad(d.getUTCHours())}:${pad(d.getUTCMinutes())}`
  return withDay ? `${DAYS[d.getUTCDay()]} ${hm}` : hm
}

export function duration(seconds: number): string {
  const s = Math.max(0, Math.round(seconds))
  const d = Math.floor(s / 86_400)
  const h = Math.floor((s % 86_400) / 3_600)
  const m = Math.floor((s % 3_600) / 60)
  if (d > 0) return `${d}d ${h}h`
  if (h > 0) return `${h}h ${m}m`
  return `${m}m`
}

const pct = (v: number) => `${Math.round(v)}%`
const rate = (v: number) => (v >= 10 ? v.toFixed(0) : v.toFixed(1))

export type Summary = {
  tone: 'ok' | 'tight' | 'will_cap' | 'capped' | 'unknown'
  used: string
  elapsed: string
  resets: string
  /** The headline of the projection: where it lands, or when the cap hits. */
  outlook: string
  /** The range behind it, dim. */
  range: string
  pace: string
  /** What 100% of the window is worth at API list prices, or why that is not known yet. */
  budget: string
}

/**
 * The window's estimated size in list-price dollars. An insufficient estimate is
 * said as such, never filled in: the tracker exists to tell a real limit change
 * from noise, and a plausible-looking number that was not earned defeats that.
 */
export function budget(w: ForecastWindow): string {
  const c = w.capacity
  if (!c) return ''
  if ('insufficient' in c) {
    const e = w.capacity_early
    if (!e) return `$ size: insufficient data (n=${c.insufficient.have}, need >= ${c.insufficient.need})`
    const ci = e.ci_lo !== null && e.ci_hi !== null ? `, ${Math.round(e.ci_lo)}–${Math.round(e.ci_hi)}` : ''
    return `100% ≈ $${Math.round(e.value)} early estimate (${e.n} of ${e.need} windows${e.includes_live ? ' incl. this one' : ''}${ci})`
  }
  const ci = c.ci_lo !== null && c.ci_hi !== null ? `, ${Math.round(c.ci_lo)}–${Math.round(c.ci_hi)}` : ''
  return `100% ≈ $${Math.round(c.value)} at API list prices (all ${c.n} windows${ci})`
}

/** The words above one chart. */
export function summarize(w: ForecastWindow, now: number, utcOffset: number): Summary {
  const long = w.length_s > 86_400
  const t = (ts: number) => clock(ts, utcOffset, long && ts - now > 20 * 3_600)
  const resets = `resets ${t(w.resets_at)} (in ${duration(w.resets_at - now)})`
  const ahead = w.last_pct - w.elapsed_pct
  const elapsed = `${pct(w.elapsed_pct)} of window elapsed`
  const base = { used: `${pct(w.last_pct)} used`, elapsed, resets, budget: budget(w) }
  if (w.verdict === 'capped') {
    return { ...base, tone: 'capped', outlook: 'at the cap', range: `until ${t(w.resets_at)}`, pace: '' }
  }
  if (w.rate_mid === null || w.verdict === null) {
    return { ...base, tone: 'unknown', outlook: 'not enough samples to extrapolate yet', range: '', pace: '' }
  }
  const pace =
    `burning ${rate(w.rate_mid)} %/h · budget ${rate(w.safe_rate ?? 0)} %/h · ` +
    (Math.abs(ahead) < 1 ? 'on pace' : `${Math.round(Math.abs(ahead))} pts ${ahead > 0 ? 'ahead of' : 'under'} even pace`)
  if (w.cap_ts_mid !== null) {
    const early = w.cap_ts_hi ?? w.cap_ts_mid
    const late = w.cap_ts_lo === null ? 'reset' : t(w.cap_ts_lo)
    return { ...base, tone: 'will_cap', outlook: `cap hit ≈ ${t(w.cap_ts_mid)}`, range: `(${t(early)} – ${late})`, pace }
  }
  const lo = Math.min(100, w.pct_at_reset_lo ?? 0)
  const hi = Math.min(100, w.pct_at_reset_hi ?? 0)
  return {
    ...base,
    tone: w.verdict,
    outlook: `≈ ${pct(Math.min(100, w.pct_at_reset_mid ?? 0))} at reset`,
    range: Math.round(lo) === Math.round(hi) ? '' : `(${pct(lo)}–${pct(hi)})`,
    pace,
  }
}

// ---- the window's size over time ------------------------------------------

/** A round axis top a little above `v`: 1, 2 or 5 times a power of ten. */
export function niceMax(v: number): number {
  if (!(v > 0)) return 1
  const p = 10 ** Math.floor(Math.log10(v))
  for (const m of [1, 1.2, 1.5, 2, 2.5, 3, 4, 5, 6, 8, 10]) if (m * p >= v) return m * p
  return 10 * p
}

const MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec']

export function dayLabel(ts: number, utcOffset: number): string {
  const d = new Date((ts + utcOffset) * 1000)
  return `${d.getUTCDate()} ${MONTHS[d.getUTCMonth()]}`
}

/** Local midnights between `from` and `to`, thinned to at most `max`, labelled `14 Oct`. */
export function dayTicks(from: number, to: number, utcOffset: number, max: number): { ts: number; label: string }[] {
  const days = (to - from) / 86_400
  const step = [1, 2, 3, 7, 14, 28].find(d => days / d <= Math.max(1, max)) ?? 28
  const out: { ts: number; label: string }[] = []
  let local = Math.ceil((from + utcOffset) / 86_400) * 86_400
  for (; local - utcOffset <= to; local += 86_400) {
    const index = Math.round(local / 86_400)
    if (index % step !== 0) continue
    out.push({ ts: local - utcOffset, label: dayLabel(local - utcOffset, utcOffset) })
  }
  return out
}

function historyFrame(h: SizeHistory, now: number) {
  const from = h.windows.length ? Math.min(...h.windows.map(w => w.end_ts)) : now - 86_400
  const to = Math.max(now, ...h.windows.map(w => w.end_ts))
  const span = Math.max(3_600, to - from)
  const tops = [...h.windows.map(w => w.c_hat), ...h.rolling.map(r => r.ci_hi ?? r.value)]
  return { from: from - span * 0.02, to, top: niceMax(Math.max(1, ...tops) * 1.05) }
}

/** Each window's implied size as a dot, the rolling estimate as a line in its CI band. */
export function plotHistory(h: SizeHistory, o: { columns: number; rows: number; now: number; utcOffset: number }): Canvas {
  const columns = clamp(Math.floor(o.columns), GUTTER + 10, 512)
  const rows = clamp(Math.floor(o.rows), 4, 256)
  const canvas = new Canvas(columns, rows)
  const left = GUTTER * 2
  const pw = (columns - GUTTER) * 2
  const ph = (rows - 1) * 4
  const { from, to, top } = historyFrame(h, o.now)
  const X = (ts: number) => left + ((ts - from) / (to - from)) * (pw - 1)
  const Y = (usd: number) => (ph - 1) * (1 - clamp(usd, 0, top) / top)
  const right = left + pw - 1

  for (let x = left; x <= right; x += 4) canvas.dot('grid', x, Y(top / 2))
  const marks = dayTicks(from, to, o.utcOffset, Math.floor((columns - GUTTER) / 8))
  for (const tick of marks) for (let y = 0; y < ph; y += 4) canvas.dot('grid', X(tick.ts), y)

  // The rolling estimate's CI as a band, then the estimate itself: dashed while early.
  const r = h.rolling
  for (let i = 1; i < r.length; i++) {
    const a = r[i - 1]!
    const b = r[i]!
    for (let x = Math.ceil(X(a.ts)); x <= X(b.ts); x++) {
      const f = X(b.ts) === X(a.ts) ? 1 : (x - X(a.ts)) / (X(b.ts) - X(a.ts))
      const hi = (a.ci_hi ?? a.value) + f * ((b.ci_hi ?? b.value) - (a.ci_hi ?? a.value))
      const lo = (a.ci_lo ?? a.value) + f * ((b.ci_lo ?? b.value) - (a.ci_lo ?? a.value))
      for (let y = Math.ceil(Y(hi)); y <= Y(lo); y++) if ((x + y) % 2 === 0) canvas.dot('band', x, y)
    }
    canvas.line('proj', X(a.ts), Y(a.value), X(b.ts), Y(b.value), b.is_early ? 2 : 0)
  }
  if (r.length === 1) canvas.dot('proj', X(r[0]!.ts), Y(r[0]!.value))

  // Window dots: 2x2 pixels; the live one in the projection color.
  for (const w of h.windows) {
    const layer = w.is_live ? 'cap' : 'used'
    const x = X(w.end_ts)
    const y = Y(w.c_hat)
    canvas.dot(layer, x, y)
    canvas.dot(layer, x + 1, y)
    canvas.dot(layer, x, y + 1)
    canvas.dot(layer, x + 1, y + 1)
  }

  const money = (v: number) => (v >= 1000 ? `$${(v / 1000).toFixed(1)}k` : `$${Math.round(v)}`).padStart(4)
  canvas.text(0, 0, money(top))
  canvas.text(0, Math.floor(Y(top / 2) / 4), money(top / 2))
  canvas.text(0, rows - 2, '  $0')
  let free = GUTTER
  for (const tick of marks) {
    const c = clamp(Math.round(X(tick.ts) / 2) - Math.floor(tick.label.length / 2), GUTTER, columns - tick.label.length)
    if (c < free) continue
    canvas.text(c, rows - 1, tick.label)
    free = c + tick.label.length + 1
  }
  return canvas
}

/** The same as SVG. */
export function svgHistory(h: SizeHistory, o: { width: number; height: number; now: number; utcOffset: number }): string {
  const L = 44
  const B = 20
  const T0 = 8
  const R = 8
  const pw = o.width - L - R
  const ph = o.height - T0 - B
  const { from, to, top } = historyFrame(h, o.now)
  const X = (ts: number) => L + ((ts - from) / (to - from)) * pw
  const Y = (usd: number) => T0 + ph * (1 - clamp(usd, 0, top) / top)
  const f = (n: number) => n.toFixed(1)
  const parts: string[] = []
  const label = (x: number, y: number, s: string, anchor = 'start') =>
    parts.push(`<text x="${f(x)}" y="${f(y)}" fill="${hex(COLORS.label)}" font-size="11" font-family="ui-monospace,monospace" text-anchor="${anchor}">${s}</text>`)
  for (const v of [0, top / 2, top]) {
    label(L - 6, Y(v) + 4, `$${Math.round(v)}`, 'end')
    parts.push(`<line x1="${L}" x2="${L + pw}" y1="${f(Y(v))}" y2="${f(Y(v))}" stroke="${hex(COLORS.grid)}" stroke-opacity="0.4"/>`)
  }
  for (const tick of dayTicks(from, to, o.utcOffset, Math.floor(pw / 60))) {
    parts.push(`<line x1="${f(X(tick.ts))}" x2="${f(X(tick.ts))}" y1="${T0}" y2="${T0 + ph}" stroke="${hex(COLORS.grid)}" stroke-opacity="0.3"/>`)
    label(X(tick.ts), o.height - 5, tick.label, 'middle')
  }
  const r = h.rolling
  if (r.length > 1) {
    const hi = r.map(p => `${f(X(p.ts))},${f(Y(p.ci_hi ?? p.value))}`)
    const lo = [...r].reverse().map(p => `${f(X(p.ts))},${f(Y(p.ci_lo ?? p.value))}`)
    parts.push(`<polygon points="${[...hi, ...lo].join(' ')}" fill="${hex(COLORS.proj)}" fill-opacity="0.15"/>`)
    for (let i = 1; i < r.length; i++) {
      const a = r[i - 1]!
      const b = r[i]!
      const dash = b.is_early ? ' stroke-dasharray="5 4"' : ''
      parts.push(`<line x1="${f(X(a.ts))}" y1="${f(Y(a.value))}" x2="${f(X(b.ts))}" y2="${f(Y(b.value))}" stroke="${hex(COLORS.proj)}" stroke-width="2"${dash}/>`)
    }
  }
  for (const w of h.windows) {
    const color = w.is_live ? COLORS.cap : COLORS.used
    const opacity = w.contaminated ? 0.45 : 0.9
    parts.push(`<circle cx="${f(X(w.end_ts))}" cy="${f(Y(w.c_hat))}" r="3" fill="${hex(color)}" fill-opacity="${opacity}"/>`)
  }
  return `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 ${o.width} ${o.height}" width="${o.width}" height="${o.height}">${parts.join('')}</svg>`
}

/** The words above a size chart: where the estimate stands and how far it moved. */
export function summarizeHistory(h: SizeHistory, utcOffset: number): { headline: string; detail: string } {
  const r = h.rolling
  const sizes = h.windows.map(w => w.c_hat)
  const spread = sizes.length ? `windows ranged $${Math.round(Math.min(...sizes))}–$${Math.round(Math.max(...sizes))}` : 'no window yet'
  if (r.length === 0) {
    return { headline: `${h.label} size: insufficient data (${h.windows.length} usable windows, need >= 3)`, detail: spread }
  }
  const last = r[r.length - 1]!
  const ci = last.ci_lo !== null && last.ci_hi !== null ? ` (${Math.round(last.ci_lo)}–${Math.round(last.ci_hi)})` : ''
  const early = last.is_early ? `, early: ${last.n} of 12 windows` : `, last ${last.n} windows`
  // Movement is measured from the first full estimate: an early one is too noisy to be a baseline.
  const first = r.find(p => !p.is_early) ?? r[0]!
  const moved = first.value > 0 ? ((last.value - first.value) / first.value) * 100 : 0
  const since = first !== last ? ` · ${moved >= 0 ? '+' : ''}${Math.round(moved)}% since ${dayLabel(first.ts, utcOffset)}` : ''
  return { headline: `${h.label}: 100% ≈ $${Math.round(last.value)}${ci}${early}`, detail: `${spread}${since}` }
}
