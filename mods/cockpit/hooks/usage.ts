import type { Forecast, ForecastWindow, SizeHistory, View } from '../types'

/**
 * `v` toggles between the pacing view (both windows) and the value view. The
 * single-window pacing views stay reachable as `/better-usage 5h` and `week`.
 */
export function nextView(current: View): View {
  return current === 'budget' ? 'both' : 'budget'
}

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
