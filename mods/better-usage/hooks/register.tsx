import { atom, read, update } from 'claude-code'
import type { EngineInterface, Register } from 'claude-code'

import type { Forecast, ForecastWindow, SizeHistory, View } from '../types'
import { COLORS, clock, duration, plotHistory, plotWindow, summarize, summarizeHistory, svgHistory, svgWindow } from './chart'

const PANE = 'better-usage'
const TITLE = 'Usage forecast'
const REFRESH_MS = 60_000

const forecast = atom({ plugin: 'better-usage', key: 'forecast' } as const, null)
const error = atom({ plugin: 'better-usage', key: 'error' } as const, null)
const isBusy = atom({ plugin: 'better-usage', key: 'isBusy' } as const, false)
const fetchedAt = atom({ plugin: 'better-usage', key: 'fetchedAt' } as const, 0)
const view = atom({ plugin: 'better-usage', key: 'view' } as const, 'both')
const showGhosts = atom({ plugin: 'better-usage', key: 'showGhosts' } as const, true)
const isOpen = atom({ plugin: 'better-usage', key: 'isOpen' } as const, false)

/**
 * `v` toggles between the pacing view (both windows) and the value view. The
 * single-window pacing views stay reachable as `/better-usage 5h` and `week`.
 */
export function nextView(current: View): View {
  return current === 'budget' ? 'both' : 'budget'
}
const TONE: Record<string, number> = {
  ok: 0x66bb6a,
  tight: COLORS.proj,
  will_cap: COLORS.cap,
  capped: COLORS.cap,
  unknown: COLORS.label,
}

const hex = (c: number) => `#${c.toString(16).padStart(6, '0')}`

/** The windows a view charts: the pool-wide ones, plus a model-scoped one once it has use. */
export function shownWindows(data: Forecast, which: View): ForecastWindow[] {
  return data.windows.filter(w => {
    if (w.scope_model !== null && w.last_pct <= 0) return false
    if (which === 'both' || which === 'budget') return true
    return which === 'five_hour' ? w.kind === 'five_hour' : w.kind !== 'five_hour'
  })
}

/** The size histories the budget view charts, 5-hour first. */
export function shownHistories(data: Forecast): SizeHistory[] {
  const all = data.capacity_history
  return all ? [all.five_hour, all.seven_day].filter((x): x is SizeHistory => x !== null) : []
}

/** `/better-usage week` and friends. */
export function viewFromArgs(args: string): View | null {
  const a = args.trim().toLowerCase()
  if (a === '') return null
  if (['5h', '5', 'five', 'five_hour', 'session'].includes(a)) return 'five_hour'
  if (['w', 'week', 'weekly', '7d', 'seven_day'].includes(a)) return 'seven_day'
  if (['both', 'all'].includes(a)) return 'both'
  if (['budget', 'size', '$', 'history', 'trend'].includes(a)) return 'budget'
  return null
}

export function expandHome(path: string, home: string | undefined): string {
  return path.startsWith('~/') && home ? `${home}${path.slice(1)}` : path
}

type Runner = { uv: string; repo: string }

async function cltrack($: EngineInterface, runner: Runner, args: string[]) {
  const repo = expandHome(runner.repo, await $.env.get('HOME'))
  return $.process.run([runner.uv, 'run', '--project', repo, '--quiet', 'cltrack', ...args], { timeoutMs: 45_000 })
}

/** Take a sample when the tracker's own gate allows one, then re-read the forecast. */
async function refresh($: EngineInterface, runner: Runner): Promise<void> {
  if (await read($, isBusy)) return
  await update($, isBusy, () => true)
  try {
    // `cltrack sample` is gated by the tracker's min interval and 429 backoff,
    // so asking every refresh never polls the usage endpoint harder than its hook does.
    await cltrack($, runner, ['sample']).catch(() => undefined)
    const ran = await cltrack($, runner, ['forecast', '--json', '--capacity', '--ingest', '--history', '6'])
    if (ran.exitCode !== 0) {
      const why = (ran.stderr.trim().split('\n').pop() ?? '').slice(0, 300)
      await update($, error, () => `cltrack forecast exited ${ran.exitCode}${why ? `: ${why}` : ''}`)
      return
    }
    const parsed = JSON.parse(ran.stdout) as Forecast
    await update($, forecast, () => parsed)
    await update($, error, () => null)
    const at = Math.floor((await $.clock.now()) / 1000)
    await update($, fetchedAt, () => at)
  } catch (err) {
    await update($, error, () => (err instanceof Error ? err.message : String(err)).slice(0, 300))
  } finally {
    await update($, isBusy, () => false)
  }
}

async function refreshIfOpen($: EngineInterface, runner: Runner): Promise<void> {
  if (await read($, isOpen)) await refresh($, runner)
}

export const register: Register = (on, options) => {
  const runner: Runner = { uv: String(options.uv ?? 'uv'), repo: String(options.repo ?? '~/code/claude-value-tracker') }
  const repoOption = runner.repo

  on('session.start', async ($, e, next) => {
    await $.command.register({
      name: 'better-usage',
      description: 'Chart the 5-hour and weekly limits with an extrapolated path to the cap',
      argumentHint: '[5h|week|both|budget]',
    })
    $.clock.every(REFRESH_MS, () => void refreshIfOpen($, runner).catch(() => undefined))
    return next(e)
  })

  on('command.run', { command: 'better-usage' }, async ($, e) => {
    const picked = viewFromArgs(e.args)
    if (picked) await update($, view, () => picked)
    await update($, isOpen, () => true)
    await $.ui.open({ id: PANE, title: TITLE, columns: 78, rows: 34 })
    void refresh($, runner).catch(() => undefined)
    return { text: 'Usage forecast opened.' }
  })

  on('ui.close', ($, e, next) => {
    if (e.id === PANE) void update($, isOpen, () => false).catch(() => undefined)
    return next(e)
  }).catch(($, e, next) => next(e))

  on('ui.render', { component: 'Pane', requestId: PANE }, async ($, e) => {
    const ui = $.ui.resolve(e)
    const { Box, Text, Button } = ui
    const data = await read($, forecast)
    const failure = await read($, error)
    const busy = await read($, isBusy)
    const which = await read($, view)
    const ghosts = await read($, showGhosts)
    const fetched = await read($, fetchedAt)
    const now = Math.floor((await $.clock.now()) / 1000)
    const columns = Math.max(30, e.props.bodyColumns)
    const bodyRows = e.props.scroll.bodyRows

    const controls = (
      <Box flexDirection="row" gap={2}>
        <Button key="refresh" hotkey="r" plain label={busy ? 'r: refreshing…' : 'r: refresh'} onPress={() => void refresh($, runner)} />
        <Button
          key="view"
          hotkey="v"
          plain
          label={which === 'budget' ? 'v: pacing view' : 'v: value view'}
          onPress={() => update($, view, nextView)}
        />
        <Button key="ghosts" hotkey="p" plain label={ghosts ? 'p: hide past' : 'p: show past'} onPress={() => update($, showGhosts, g => !g)} />
      </Box>
    )

    if (!data) {
      return (
        <Box flexDirection="column">
          {failure ? <Text color={hex(COLORS.cap)}>{failure}</Text> : <Text dimColor>Reading the gauge history…</Text>}
          {failure && <Text dimColor>Is `{repoOption}` the claude-value-tracker checkout? Set it in /config → better-usage.</Text>}
          {controls}
        </Box>
      )
    }

    const off = data.utc_offset_seconds
    const age = data.latest_sample_ts === null ? null : now - data.latest_sample_ts
    const sampler = data.sampler === null ? '' : data.sampler.is_healthy ? ' · sampler ok' : ' · sampler unhealthy'
    const footer = (
      <Text dimColor>
        {`updated ${fetched ? clock(fetched, off) : '–'} · last sample ${age === null ? 'none' : `${duration(age)} ago`}${sampler}`}
        {failure ? ` · ${failure}` : ''}
      </Text>
    )

    if (which === 'budget') {
      const histories = shownHistories(data)
      const rows = Math.max(6, Math.min(16, Math.floor((bodyRows - 4 - histories.length * 3) / Math.max(1, histories.length))))
      return (
        <Box flexDirection="column">
          {histories.length === 0 && <Text dimColor>No size history yet: it needs the ledger and at least one window at 20% or more.</Text>}
          {histories.map(hist => {
            const s = summarizeHistory(hist, off)
            const key = `size-${hist.label}`
            const chart =
              e.surface === 'terminal' && 'Raster' in ui ? (
                (() => {
                  const canvas = plotHistory(hist, { columns, rows, now, utcOffset: off })
                  const { Raster } = ui
                  return <Raster key={key} columns={canvas.columns} rows={canvas.rows} cells={canvas.encode()} />
                })()
              ) : 'Svg' in ui ? (
                (() => {
                  const { Svg } = ui
                  const height = Math.max(160, rows * 18)
                  return <Svg source={svgHistory(hist, { width: 640, height, now, utcOffset: off })} alt={`${s.headline}; ${s.detail}`} width={640} height={height} />
                })()
              ) : null
            return (
              <Box flexDirection="column" marginBottom={1}>
                <Text bold>{s.headline}</Text>
                <Text dimColor>{s.detail}</Text>
                {chart}
              </Box>
            )
          })}
          <Text>
            <Text color={hex(COLORS.used)}>⣿ one window</Text>
            {'  '}
            <Text color={hex(COLORS.cap)}>⣿ live window</Text>
            {'  '}
            <Text color={hex(COLORS.proj)}>━ estimate (last 12)</Text>
            {'  '}
            <Text color={hex(COLORS.proj)}>{'╌ early (<12)'}</Text>
            {'  '}
            <Text color={hex(COLORS.band)}>⠢ 95% range</Text>
          </Text>
          {controls}
          {footer}
        </Box>
      )
    }

    const windows = shownWindows(data, which)
    const chartRows = Math.max(6, Math.min(16, Math.floor((bodyRows - 4 - windows.length * 4) / Math.max(1, windows.length))))
    const cards = windows.map(w => {
      const s = summarize(w, now, off)
      const chart =
        e.surface === 'terminal' && 'Raster' in ui ? (
          (() => {
            const canvas = plotWindow(w, { columns, rows: chartRows, now, utcOffset: off, showGhosts: ghosts })
            const { Raster } = ui
            return <Raster key={`chart-${w.kind}-${w.scope_model ?? 'all'}`} columns={canvas.columns} rows={canvas.rows} cells={canvas.encode()} />
          })()
        ) : 'Svg' in ui ? (
          (() => {
            const { Svg } = ui
            const width = 640
            const height = Math.max(160, chartRows * 18)
            return (
              <Svg
                source={svgWindow(w, { width, height, now, utcOffset: off, showGhosts: ghosts })}
                alt={`${w.label}: ${s.used}, ${s.outlook}`}
                width={width}
                height={height}
              />
            )
          })()
        ) : null
      return (
        <Box flexDirection="column" marginBottom={1}>
          <Text>
            <Text bold>{w.label}</Text>
            {'  '}
            <Text bold color={hex(TONE[s.tone] ?? COLORS.label)}>{s.used}</Text>
            <Text dimColor>{`  ·  ${s.elapsed}  ·  ${s.resets}`}</Text>
          </Text>
          <Text>
            <Text color={hex(s.tone === 'will_cap' || s.tone === 'capped' ? COLORS.cap : COLORS.proj)}>{s.outlook}</Text>
            {s.range && <Text dimColor>{` ${s.range}`}</Text>}
            {s.pace && <Text dimColor>{`  ·  ${s.pace}`}</Text>}
          </Text>
          {s.budget && <Text dimColor>{s.budget}</Text>}
          {chart}
        </Box>
      )
    })

    return (
      <Box flexDirection="column">
        {windows.length === 0 && <Text dimColor>No live limit window in the gauge history.</Text>}
        {cards}
        <Text>
          <Text color={hex(COLORS.used)}>━ used</Text>
          {'  '}
          <Text color={hex(COLORS.proj)}>╌ projected</Text>
          {'  '}
          <Text color={hex(COLORS.band)}>⠢ range</Text>
          {'  '}
          <Text color={hex(COLORS.pace)}>⠁ even pace</Text>
          {'  '}
          <Text color={hex(COLORS.cap)}>╌ cap</Text>
          {ghosts && (
            <Text color={hex(COLORS.ghost)}>
              {'  '}━ past windows
            </Text>
          )}
        </Text>
        {controls}
        {footer}
      </Box>
    )
  })
}
