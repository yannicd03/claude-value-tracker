import { expect, mock, test } from 'claude-code/testing'
import type { TestBody } from 'claude-code/testing'

import type { Forecast, ForecastWindow, SizeHistory } from '../types'
import { Canvas, base64, budget, dayTicks, niceMax, plotHistory, plotWindow, summarize, summarizeHistory, svgHistory, svgWindow, ticks, typicalPath } from './usage-chart'
import { expandHome, nextView, shownHistories, shownWindows, viewFromArgs } from './usage'

const HOUR = 3_600
const START = 1_760_000_400 // a whole hour in UTC

function window(over: Partial<ForecastWindow> = {}): ForecastWindow {
  return {
    kind: 'five_hour',
    scope_model: null,
    label: '5-hour',
    start_ts: START,
    resets_at: START + 5 * HOUR,
    length_s: 5 * HOUR,
    points: [
      [START + 0.5 * HOUR, 10],
      [START + 1 * HOUR, 20],
      [START + 2 * HOUR, 50],
    ],
    last_ts: START + 2 * HOUR,
    last_pct: 50,
    elapsed_pct: 40,
    hours_left: 3,
    avg_rate: 25,
    recent_rate: 30,
    rate_lo: 25,
    rate_mid: 27.5,
    rate_hi: 30,
    pct_at_reset_lo: 125,
    pct_at_reset_mid: 132.5,
    pct_at_reset_hi: 140,
    cap_ts_lo: START + 4 * HOUR,
    cap_ts_mid: START + 2 * HOUR + (50 / 27.5) * HOUR,
    cap_ts_hi: START + 2 * HOUR + (50 / 30) * HOUR,
    safe_rate: 16.7,
    verdict: 'will_cap',
    ghosts: [
      { start_ts: START - 5 * HOUR, resets_at: START, p_end: 60, points: [[0.2, 10], [0.9, 60]] },
      { start_ts: START - 10 * HOUR, resets_at: START - 5 * HOUR, p_end: 40, points: [[0.1, 5], [0.5, 40]] },
    ],
    ...over,
  }
}

const DAY = 86_400

function history(over: Partial<SizeHistory> = {}): SizeHistory {
  const windows = [0, 1, 2, 3, 4].map(i => ({
    start_ts: START - (5 - i) * 7 * DAY,
    end_ts: START - (4 - i) * 7 * DAY,
    c_hat: 200 + i * 10,
    p_end: 60,
    is_live: i === 4,
    contaminated: false,
    from_rejection: false,
  }))
  return {
    label: 'Weekly',
    method: 'upper-envelope-q85',
    windows,
    rolling: windows.slice(2).map((w, i) => ({ ts: w.end_ts, value: 210 + i * 10, ci_lo: 190 + i * 10, ci_hi: 240 + i * 10, n: i + 3, is_early: true })),
    ...over,
  }
}

const FORECAST: Forecast = {
  generated_at: START + 2 * HOUR,
  utc_offset_seconds: 7_200,
  windows: [
    window(),
    window({ kind: 'seven_day', label: 'Weekly', length_s: 7 * 24 * HOUR, resets_at: START + 7 * 24 * HOUR, verdict: 'ok', cap_ts_mid: null }),
    window({ kind: 'seven_day', scope_model: 'fable', label: 'Weekly · fable', last_pct: 0 }),
  ],
  sampler: { last_success: START, is_healthy: true, consecutive_failures: 0 },
  latest_sample_ts: START + 2 * HOUR,
  capacity_history: { five_hour: null, seven_day: history() },
}

test('braille dots land in the right bits and the highest layer wins a cell', () => {
  const c = new Canvas(2, 1)
  c.dot('grid', 0, 0)
  c.dot('grid', 1, 3)
  expect(c.cell(0, 0)).toEqual({ cp: 0x2800 | 0x01 | 0x80, fg: 0x5c5c5c })
  c.dot('used', 0, 1)
  expect(c.cell(0, 0).cp).toBe(0x2800 | 0x02)
  c.text(1, 0, 'x')
  expect(c.cell(1, 0).cp).toBe('x'.charCodeAt(0))
})

test('base64 matches the standard encoding', () => {
  const bytes = new TextEncoder().encode('braille!')
  expect(base64(bytes)).toBe('YnJhaWxsZSE=')
  expect(base64(new Uint8Array([1, 2]))).toBe('AQI=')
})

test('a chart is exactly the asked size and labels the cap and the clock', () => {
  const c = plotWindow(window(), { columns: 60, rows: 10, now: START + 2.2 * HOUR, utcOffset: 7_200, showGhosts: true })
  expect([c.columns, c.rows]).toEqual([60, 10])
  expect(c.encode().length).toBe(Math.ceil((60 * 10 * 12) / 3) * 4)
  const row = (r: number) => Array.from({ length: c.columns }, (_, i) => String.fromCharCode(c.cell(i, r).cp)).join('')
  expect(row(0).startsWith('100%')).toBe(true)
  expect(row(9)).toContain('11:00') // START is 09:00 UTC, shown at UTC+2
})

test('hour ticks for the 5-hour window, day ticks labelled at noon for the week', () => {
  const hourly = ticks(window(), 0)
  expect(hourly.map(t => t.ts - START)).toEqual([0, HOUR, 2 * HOUR, 3 * HOUR, 4 * HOUR, 5 * HOUR])
  const weekly = ticks(window({ length_s: 7 * 24 * HOUR, resets_at: START + 7 * 24 * HOUR }), 0)
  expect(weekly.every(t => t.label.length === 3)).toBe(true)
  expect(weekly.every(t => t.at >= START)).toBe(true)
})

test('the typical past window is the median path, anchored at 0%', () => {
  const path = typicalPath(window().ghosts, 10)
  expect(path[0]).toEqual([0, 0])
  expect(path.at(-1)).toEqual([1, 50]) // both hold their last reading: (60 + 40) / 2
  for (let i = 1; i < path.length; i++) expect(path[i]![1]).toBeGreaterThanOrEqual(path[i - 1]![1])
})

test('the outlook names the cap time when the projection crosses it, the landing otherwise', () => {
  const capping = summarize(window(), START + 2 * HOUR, 0)
  expect(capping.tone).toBe('will_cap')
  expect(capping.outlook).toMatch(/^cap hit ≈ \d\d:\d\d$/)
  const landing = summarize(window({ verdict: 'ok', cap_ts_lo: null, cap_ts_mid: null, cap_ts_hi: null, pct_at_reset_lo: 60, pct_at_reset_mid: 70, pct_at_reset_hi: 80 }), START + 2 * HOUR, 0)
  expect(landing.outlook).toBe('≈ 70% at reset')
  expect(landing.range).toBe('(60%–80%)')
  const empty = summarize(window({ rate_mid: null, verdict: null }), START, 0)
  expect(empty.tone).toBe('unknown')
})

test('the SVG carries the cap marker and stays within the element limit', () => {
  const svg = svgWindow(window(), { width: 640, height: 200, now: START + 2 * HOUR, utcOffset: 0, showGhosts: true })
  expect(svg.startsWith('<svg')).toBe(true)
  expect(svg).toContain('<circle')
  expect(svg.length).toBeLessThan(131_072)
})

test('the window size in dollars is stated, or said to be insufficient, never invented', () => {
  expect(budget(window())).toBe('')
  expect(budget(window({ capacity: { value: 174.7, ci_lo: 152.1, ci_hi: 194.9, n: 33, method: 'q85' } }))).toBe(
    '100% ≈ $175 at API list prices (all 33 windows, 152–195)',
  )
  expect(budget(window({ capacity: { insufficient: { have: 4, need: 12, reason: 'x' } } }))).toBe(
    '$ size: insufficient data (n=4, need >= 12)',
  )
})

test('an early estimate stands in for an insufficient one, saying how early it is', () => {
  const w = window({
    capacity: { insufficient: { have: 4, need: 12, reason: 'x' } },
    capacity_early: { value: 241.4, ci_lo: 180, ci_hi: 300, n: 5, need: 12, method: 'q85 (early)', includes_live: true },
  })
  expect(budget(w)).toBe('100% ≈ $241 early estimate (5 of 12 windows incl. this one, 180–300)')
})

test('the size history draws, says where the estimate stands and how far it moved', () => {
  const h = history()
  const c = plotHistory(h, { columns: 60, rows: 10, now: START, utcOffset: 0 })
  expect([c.columns, c.rows]).toEqual([60, 10])
  const s = summarizeHistory(h, 0)
  expect(s.headline).toBe('Weekly: 100% ≈ $230 (210–260), early: 5 of 12 windows')
  expect(s.detail).toMatch(/^windows ranged \$200–\$240 · \+10% since \d+ \w{3}$/)
  expect(summarizeHistory(history({ rolling: [] }), 0).headline).toBe('Weekly size: insufficient data (5 usable windows, need >= 3)')
  expect(svgHistory(h, { width: 640, height: 200, now: START, utcOffset: 0 })).toContain('stroke-dasharray')
  expect([niceMax(173), niceMax(0), niceMax(1200)]).toEqual([200, 1, 1200])
  expect(dayTicks(START, START + 30 * DAY, 0, 6).length).toBeLessThanOrEqual(6)
})

test('views and arguments', () => {
  expect(shownWindows(FORECAST, 'both').map(w => w.label)).toEqual(['5-hour', 'Weekly'])
  expect(shownWindows(FORECAST, 'seven_day').map(w => w.label)).toEqual(['Weekly'])
  expect([viewFromArgs('week'), viewFromArgs(' 5h '), viewFromArgs(''), viewFromArgs('x'), viewFromArgs('budget')]).toEqual(['seven_day', 'five_hour', null, null, 'budget'])
  expect(shownHistories(FORECAST).map(h => h.label)).toEqual(['Weekly'])
  expect([nextView('both'), nextView('budget'), nextView('five_hour'), nextView('seven_day')]).toEqual(['budget', 'both', 'budget', 'budget'])
  expect(expandHome('~/code/t', '/home/u')).toBe('/home/u/code/t')
})

const PROPS = { title: 'Cockpit', isFocused: false, bodyColumns: 56, placement: 'dock', scroll: { offset: 0, bodyRows: 50 }, view: {} }

/** The engine beneath the sidebar for a usage test: cltrack answers FORECAST, Linear answers nothing. */
function usageBottoms(on: Parameters<TestBody>[1], runs: string[][] = []) {
  mock.store(on)
  mock.clock(on, { now: (START + 2 * HOUR) * 1000 })
  on('process.run', ($, e) => {
    runs.push([...e.argv])
    const stdout = e.argv.includes('forecast') ? JSON.stringify(FORECAST) : ''
    return { value: { exitCode: 0, stdout, stderr: '', isStdoutTruncated: false, isStderrTruncated: false } } as never
  })
  on('ui.open', () => ({ value: { isPlaced: true } }) as never)
  on('command.register', () => ({ value: undefined }) as never)
  on('tool.register', () => ({ value: undefined }) as never)
  on('mcp.call', () => ({ value: { content: [{ type: 'text', text: 'not connected' }], isError: true } }) as never)
  on('env.get', () => ({ value: '/home/u' }) as never)
  on('session.start', ($, e) => ({ cwd: e.cwd }))
}

const mountPane = ($: Parameters<TestBody>[0], surface: 'terminal' | 'desktop') =>
  $.ui.mount({ plugin: 'cockpit', surface, component: 'Pane', requestId: 'cockpit', props: PROPS } as never)

test('/better-usage opens the sidebar on the usage view and draws the charts from cltrack forecast', async ($, on) => {
  const runs: string[][] = []
  usageBottoms(on, runs)
  await $.session.start({ cwd: '/p', surface: 'terminal', isInteractive: true })

  const ran = await $.command.run({ command: 'better-usage', args: 'both' } as never)
  expect(ran.text).toBe('Usage view opened in the cockpit.')

  const terminal = await mountPane($, 'terminal')
  await terminal.press({ key: 'refresh' })
  expect(runs.some(r => r.includes('forecast') && r.includes('--capacity') && r.includes('--ingest') && r.includes('/home/u/code/claude-cockpit'))).toBe(true)
  expect(runs.some(r => r.includes('sample'))).toBe(true)
  expect(await terminal.find({ type: 'Raster' } as never)).toBeDefined()
  expect(await terminal.find({ text: /cap hit ≈/ })).toBeDefined()
  expect(await terminal.find({ text: 'Ready' })).toBeDefined()
  await terminal.unmount()

  const desktop = await mountPane($, 'desktop')
  expect(await desktop.find({ type: 'Svg' } as never)).toBeDefined()
  expect(await desktop.find({ text: 'v: value view' })).toBeDefined()
  await desktop.press({ key: 'view' })
  expect(await desktop.find({ text: 'v: pacing view' })).toBeDefined()
  expect(await desktop.find({ text: /^Weekly: 100% ≈ \$230/ })).toBeDefined()
  await desktop.press({ key: 'view' })
  expect(await desktop.find({ text: 'v: value view' })).toBeDefined()
  await desktop.unmount()
})

test('/better-usage week opens the usage view on the weekly window alone', async ($, on) => {
  usageBottoms(on)
  await $.session.start({ cwd: '/p', surface: 'terminal', isInteractive: true })
  await $.command.run({ command: 'better-usage', args: 'week' } as never)

  const ui = await mountPane($, 'terminal')
  await ui.press({ key: 'refresh' })
  expect(await ui.find({ text: 'Weekly' })).toBeDefined()
  expect(await ui.find({ text: '5-hour' })).toBe(undefined)
  expect(await ui.find({ key: 'help' })).toBe(undefined)
  await ui.unmount()
})

test('movement is measured from the first full estimate once there is one', () => {
  const h = history()
  h.rolling = [
    { ts: START, value: 100, ci_lo: null, ci_hi: null, n: 3, is_early: true },
    { ts: START + DAY, value: 200, ci_lo: null, ci_hi: null, n: 12, is_early: false },
    { ts: START + 2 * DAY, value: 150, ci_lo: null, ci_hi: null, n: 12, is_early: false },
  ]
  expect(summarizeHistory(h, 0).detail).toMatch(/-25% since/)
})
