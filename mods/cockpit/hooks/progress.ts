import type { LintFinding, LintKind, Reading, Tracker } from '../types'

/** How often a running tracker's log and process are looked at. */
export const POLL_MS = 5000
/** How long a finished tracker stays before it leaves the cockpit by itself. */
export const KEEP_MS = 10 * 60 * 1000
/** A running tracker whose reading has not moved for this long is flagged. */
export const STALL_MS = 5 * 60 * 1000

const TQDM = /(\d{1,3}(?:\.\d+)?)%\|[^|]*\|\s*([\d.]+\s?[kMGTP]?i?B?)\/([\d.]+\s?[kMGTP]?i?B?)\s*\[([\d:]+)<([\d:?]+)(?:,\s*([^\]]+))?\]/
const PERCENT = /(\d{1,3}(?:\.\d+)?)\s?%/g
const COUNT = /(?<![\d./-])(\d+(?:\.\d+)?)\s?\/\s?(\d+(?:\.\d+)?)(?![\d./-])/g
const ETA = /\beta[:=\s]+((?:\d+[hms]\s?)+|\d+(?::\d+)+)/i
const RATE = /(\d+(?:\.\d+)?\s?(?:[kMGT]i?B\/s|B\/s|it\/s|s\/it|samples\/s|tok(?:ens)?\/s))/i

function trimNumber(n: number): string {
  return Number.isInteger(n) ? String(n) : n.toFixed(1)
}

function clampPercent(n: number): number {
  return Math.max(0, Math.min(100, n))
}

/** A reading from one line with the caller's regex: named groups, or 1 group = percent, 2 = done/total. */
function readWith(line: string, pattern: RegExp): Reading | null {
  const m = line.match(pattern)
  if (!m) return null
  const g = m.groups ?? {}
  const percent = g.percent ?? (m.length === 2 ? m[1] : undefined)
  const done = g.done ?? (m.length === 3 ? m[1] : undefined)
  const total = g.total ?? (m.length === 3 ? m[2] : undefined)
  const reading: Reading = {}
  if (done !== undefined && total !== undefined) {
    reading.count = `${done}/${total}`
    if (Number(total) > 0) reading.percent = clampPercent((Number(done) / Number(total)) * 100)
  }
  if (percent !== undefined && !Number.isNaN(Number(percent))) reading.percent = clampPercent(Number(percent))
  if (g.eta) reading.eta = g.eta
  if (g.rate) reading.rate = g.rate

  return reading.percent !== undefined || reading.count ? reading : null
}

/** A reading from one line by the usual shapes: tqdm, wget/curl-style percent, `step 450/1000`. */
function readLine(line: string): Reading | null {
  const tq = line.match(TQDM)
  if (tq) {
    return {
      percent: clampPercent(Number(tq[1])),
      count: `${(tq[2] ?? '').trim()}/${(tq[3] ?? '').trim()}`,
      ...(tq[5] && tq[5] !== '?' ? { eta: tq[5] } : {}),
      ...(tq[6] ? { rate: tq[6].split(',')[0]?.trim() } : {}),
    }
  }
  const reading: Reading = {}
  const percents = [...line.matchAll(PERCENT)].map(m => Number(m[1])).filter(n => n <= 100)
  if (percents.length > 0) reading.percent = percents[percents.length - 1]
  // The last x/y with x <= y: `Epoch 3/10 step 450/1000` reads the step; dates fail x <= y or the guards.
  const counts = [...line.matchAll(COUNT)]
    .map(m => [Number(m[1]), Number(m[2]), m[0]] as const)
    .filter(([done, total]) => total > 0 && done <= total)
  const count = counts[counts.length - 1]
  if (count) {
    reading.count = `${trimNumber(count[0])}/${trimNumber(count[1])}`
    if (reading.percent === undefined) reading.percent = clampPercent((count[0] / count[1]) * 100)
  }
  if (reading.percent === undefined) return null
  const eta = line.match(ETA)
  if (eta?.[1]) reading.eta = eta[1].trim()
  const rate = line.match(RATE)
  if (rate?.[1]) reading.rate = rate[1]

  return reading
}

/**
 * The newest progress in a log's tail: lines split on `\n` and `\r` (progress
 * bars redraw with `\r`), read from the last one back to the first that has one.
 */
export function parseProgress(text: string, pattern?: string): Reading | null {
  let custom: RegExp | null = null
  if (pattern) {
    try {
      custom = new RegExp(pattern)
    } catch {
      custom = null
    }
  }
  const lines = text.split(/[\r\n]+/)
  for (let i = lines.length - 1; i >= 0; i--) {
    const line = lines[i]?.trim()
    if (!line) continue
    const found = custom ? readWith(line, custom) : readLine(line)
    if (found) return found
  }

  return null
}

/** Folds a reading into a tracker; `changedAt` moves only when the numbers do. */
export function applyReading(t: Tracker, r: Reading | null, now: number): Tracker {
  if (!r) return t
  const moved = r.percent !== t.percent || r.count !== t.count
  const next: Tracker = { ...t, ...r, changedAt: moved ? now : t.changedAt }
  if (next.percent !== undefined && next.percent >= 100 && !t.pid && next.state === 'running') {
    return { ...next, state: 'done', endedAt: now }
  }

  return next
}

/** A tracker whose process has exited: done at 100%, else ended short of it (or unknown). */
export function processGone(t: Tracker, now: number): Tracker {
  if (t.state !== 'running') return t

  return { ...t, state: t.percent !== undefined && t.percent >= 100 ? 'done' : 'ended', endedAt: now }
}

/** Drops finished trackers older than KEEP_MS. */
export function pruneTrackers(list: Tracker[], now: number): Tracker[] {
  return list.filter(t => t.state === 'running' || now - (t.endedAt ?? now) < KEEP_MS)
}

export function bar(percent: number, width: number): string {
  const filled = Math.round((clampPercent(percent) / 100) * width)

  return '█'.repeat(filled) + '░'.repeat(width - filled)
}

/** `45s`, `12m`, `3h 5m`. */
export function duration(ms: number): string {
  const s = Math.max(0, Math.round(ms / 1000))
  if (s < 60) return `${s}s`
  const m = Math.floor(s / 60)
  if (m < 60) return `${m}m`

  return `${Math.floor(m / 60)}h ${m % 60}m`
}

/** The detail line under a tracker: count, rate, ETA, elapsed, a stall warning. */
export function trackerDetail(t: Tracker): string {
  const now = t.checkedAt ?? t.changedAt
  const parts = [
    t.count && `${t.count}${t.unit ? ` ${t.unit}` : ''}`,
    t.rate,
    t.state === 'running' && t.eta && `ETA ${t.eta}`,
    t.state === 'running' ? duration(now - t.startedAt) : t.endedAt && `took ${duration(t.endedAt - t.startedAt)}`,
    t.state === 'running' && (t.file || t.pid) && now - t.changedAt >= STALL_MS && `no change for ${duration(now - t.changedAt)}`,
    t.note,
  ]

  return parts.filter(Boolean).join(' · ')
}

/** The tool's answer: every tracker on one line each, then what the last lint found that is still open. */
export function trackersText(list: Tracker[], findings: LintFinding[] = []): string {
  if (list.length === 0) return 'No progress trackers.'
  const ids = new Set(list.map(t => t.id))
  const note = lintNote(findings.filter(f => ids.has(f.id)))

  return list
    .map(t => {
      const pct = t.percent !== undefined ? ` ${trimNumber(t.percent)}%` : ''
      const detail = trackerDetail(t)

      return `- ${t.id}: ${t.label} [${t.state}]${pct}${detail ? ` (${detail})` : ''}${t.file ? ` ← ${t.file}` : ''}`
    })
    .join('\n')
    .concat(note ? `\n${note}` : '')
}

// ---- The turn-end lint: a tracker that sits stale or frozen is said so ----

/** The poll has stopped when a running tracker was last looked at longer ago than this. */
export const FROZEN_MS = 3 * POLL_MS
/** A followed log that has not been written for this long is stale. */
export const STALE_LOG_MS = 10 * 60 * 1000
/** A tracker Claude updates by hand (no file, no pid) is unattended after this long without an update. */
export const UNATTENDED_MS = 15 * 60 * 1000

/** What the lint learns outside the list: each followed log's mtime (null: missing), each pid's life, the look before this one. */
export type LintInfo = {
  logMtime?: Record<string, number | null>
  alive?: Record<string, boolean | null>
  /** `checkedAt` before the turn-end poll moved it, so a stopped poll still shows. */
  lastChecked?: Record<string, number | undefined>
}

/** Kinds the cockpit mends by itself; the rest are told to Claude. */
export const SELF_HEALING: ReadonlySet<LintKind> = new Set(['frozen-poll', 'dead-process', 'lingering'])

/**
 * What is wrong with the trackers: a poll that stopped, a process gone, a log
 * not written, a reading that does not move, a hand-kept tracker not updated,
 * a finished one past its time. Each finding says whether the cockpit can mend it.
 */
export function lintTrackers(list: Tracker[], now: number, info: LintInfo = {}): LintFinding[] {
  const found: LintFinding[] = []
  const add = (t: Tracker, kind: LintKind, text: string) =>
    found.push({ id: t.id, label: t.label, kind, text, isFixed: false })
  for (const t of list) {
    if (t.state !== 'running') {
      if (now - (t.endedAt ?? now) >= KEEP_MS) add(t, 'lingering', `finished ${duration(now - (t.endedAt ?? now))} ago, still listed`)
      continue
    }
    const checked = info.lastChecked && t.id in info.lastChecked ? info.lastChecked[t.id] : t.checkedAt
    const lastLook = checked ?? t.startedAt
    if (now - lastLook >= FROZEN_MS) add(t, 'frozen-poll', `not looked at for ${duration(now - lastLook)}`)
    if (t.pid && info.alive?.[t.id] === false) {
      add(t, 'dead-process', `process ${t.pid} is gone`)
      continue
    }
    if (t.file && info.logMtime && t.id in info.logMtime) {
      const mtime = info.logMtime[t.id]
      if (mtime === null) add(t, 'stale-log', `log ${t.file} is missing`)
      else if (mtime !== undefined && now - mtime >= STALE_LOG_MS) add(t, 'stale-log', `log not written for ${duration(now - mtime)}`)
    }
    if (t.file || t.pid) {
      if (now - t.changedAt >= STALL_MS) add(t, 'stalled', `no change for ${duration(now - t.changedAt)}`)
    } else {
      const touched = Math.max(t.updatedAt ?? 0, t.changedAt)
      if (now - touched >= UNATTENDED_MS) add(t, 'unattended', `not updated for ${duration(now - touched)}`)
    }
  }

  return found
}

/** The findings Claude should hear of: the ones the cockpit cannot mend. */
export function lintNote(findings: LintFinding[]): string {
  const told = findings.filter(f => !SELF_HEALING.has(f.kind))
  if (told.length === 0) return ''

  return `Progress trackers need a look:\n${told.map(f => `- ${f.id} (${f.label}): ${f.text} [${f.kind}]`).join('\n')}\nUpdate them with the progress tool, or remove ones that no longer apply (remove: true).`
}
