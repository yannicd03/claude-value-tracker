/** One past window's trajectory: `[fraction of the window elapsed, percent]`. */
export type Ghost = {
  start_ts: number
  resets_at: number
  p_end: number
  points: [number, number][]
}

export type Capacity =
  | { value: number; ci_lo: number | null; ci_hi: number | null; n: number; method: string }
  | { insufficient: { have: number; need: number; reason: string } }

/** One live limit window as `cltrack forecast --json` reports it. */
export type ForecastWindow = {
  kind: string
  scope_model: string | null
  label: string
  start_ts: number
  resets_at: number
  length_s: number
  points: [number, number][]
  last_ts: number
  last_pct: number
  elapsed_pct: number
  hours_left: number
  avg_rate: number | null
  recent_rate: number | null
  rate_lo: number | null
  rate_mid: number | null
  rate_hi: number | null
  pct_at_reset_lo: number | null
  pct_at_reset_mid: number | null
  pct_at_reset_hi: number | null
  cap_ts_lo: number | null
  cap_ts_mid: number | null
  cap_ts_hi: number | null
  safe_rate: number | null
  verdict: 'ok' | 'tight' | 'will_cap' | 'capped' | null
  ghosts: Ghost[]
  capacity?: Capacity | null
  /** A provisional size from fewer windows than the main estimate needs. */
  capacity_early?: EarlyCapacity | null
}

export type EarlyCapacity = {
  value: number
  ci_lo: number | null
  ci_hi: number | null
  n: number
  need: number
  method: string
  includes_live: boolean
}

/** One window's implied size: list-price dollars behind 100% of it. */
export type SizePoint = {
  start_ts: number
  end_ts: number
  c_hat: number
  p_end: number
  is_live: boolean
  contaminated: boolean
  from_rejection: boolean
}

/** The size estimate over the trailing (up to 12) windows ending at `ts`. */
export type RollingSize = {
  ts: number
  value: number
  ci_lo: number | null
  ci_hi: number | null
  n: number
  is_early: boolean
}

export type SizeHistory = {
  label: string
  method: string
  windows: SizePoint[]
  rolling: RollingSize[]
}

export type Forecast = {
  generated_at: number
  utc_offset_seconds: number
  windows: ForecastWindow[]
  sampler: { last_success: number | null; is_healthy: boolean; consecutive_failures: number } | null
  latest_sample_ts: number | null
  capacity_history?: { five_hour: SizeHistory | null; seven_day: SizeHistory | null } | null
}

/** Which windows the pane charts. */
export type View = 'both' | 'five_hour' | 'seven_day' | 'budget'

declare module 'claude-code' {
  interface PluginState {
    'better-usage': {
      forecast: Forecast | null
      error: string | null
      isBusy: boolean
      fetchedAt: number
      view: View
      showGhosts: boolean
      isOpen: boolean
    }
  }
}
