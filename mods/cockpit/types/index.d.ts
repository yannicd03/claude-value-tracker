export type TaskEntry = {
  id: string
  subject: string
  status: 'pending' | 'in_progress' | 'completed'
}

/** User messages since each event was last seen in this project; null = never seen. */
export type Counters = {
  commit: number | null
  push: number | null
  wiki: number | null
  docs: number | null
}

/** What one look at a log yields: any of percent, `450/1000`, ETA, rate. */
export type Reading = {
  percent?: number
  count?: string
  eta?: string
  rate?: string
}

/**
 * A long-running job Claude set up a tracker for: a download, a training run.
 * With `file` and/or `pid` the sidebar follows it by itself; else Claude updates it.
 */
export type Tracker = Reading & {
  id: string
  label: string
  /** Log the job writes progress to; its tail is read every POLL_MS. */
  file?: string
  /** Regex for the log's progress line (named groups percent/done/total/eta/rate). */
  pattern?: string
  /** Process to watch; its exit ends the tracker. */
  pid?: number
  unit?: string
  note?: string
  /** `ended`: the process exited short of 100%, or with no percent known. */
  state: 'running' | 'done' | 'failed' | 'ended'
  startedAt: number
  /** When the reading last moved (for the stall warning). */
  changedAt: number
  /** When the cockpit last looked. */
  checkedAt?: number
  /** When Claude last set or updated it through the progress tool. */
  updatedAt?: number
  endedAt?: number
}

/** One changed file as `git status --porcelain=v2` gives it: X = index, Y = worktree (`.` unchanged, `?` untracked, `U` conflict). */
export type GitFile = { path: string; x: string; y: string }

/** The GIT section: the project's branch, its upstream, what changed and the last commit. */
export type GitInfo = {
  /** False when the project folder is not in a git repository (the section says so). */
  isRepo: boolean
  /** The branch, or `detached at <hash>`. */
  branch: string
  upstream: string | null
  ahead: number
  behind: number
  staged: number
  modified: number
  untracked: number
  conflicted: number
  stash: number
  /** Changed files, conflicts first, then staged, modified, untracked. */
  files: GitFile[]
  last: { hash: string; subject: string; age: string } | null
  /** When it was read, epoch ms. */
  at: number
}

/** The last final answer's spoken summary (`<brief>`), shown at the top of the pane. */
export type Brief = { text: string; turnId: string }

/** The live NOW row: green ready, orange working, red blocked on the user or an error. */
export type Status = {
  state: 'ready' | 'working' | 'blocked'
  /** What the current (or last) request is about, a few words. */
  gist: string
  /** The step in hand: a tool call, `thinking`, or why it is blocked. */
  step: string
  /** The turn the gist belongs to, so a late gist never overwrites a newer one. */
  turnId: string
}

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

/** One Linear issue as the sidebar lists it. */
export type LinearIssue = {
  id: string
  title: string
  /** Linear's priority: 1 urgent, 2 high, 3 medium, 4 low, 0 none. */
  priority: number
  status: string
  /** `started`, `unstarted`, `backlog`, `triage`, `completed`, `canceled`, ... */
  statusType: string
  url?: string
  /** Label names, as `list_issues` gives them with `labels` in `fields`. */
  labels: string[]
  /** Issues this one blocks; 0 when unknown (relations not read, or the read failed). */
  blocks: number
  /** Why it is in NEEDS YOU, null when it is not (see `needsYou`). */
  kind: NeedsYou
  /** The project milestone it belongs to (its id; a name when Linear gave only that), null for none. */
  milestoneId: string | null
}

/** A project milestone, as `list_milestones` gives it. */
export type LinearMilestone = {
  id: string
  name: string
  /** Percent done, `"86%"` read as 86; null when not given. */
  progress: number | null
  targetDate: string | null
}

/** `manual`: only the user can do it (label `manual`); `blocker`: blocks others, or urgent. */
export type NeedsYou = 'manual' | 'blocker' | null

export type LinearProject = { id: string; name: string }

/** The next open issues of this repo's Linear project, as last fetched. */
export type LinearSummary = {
  /** null: no Linear project matched this repo. */
  project: LinearProject | null
  /** Open issues only, in the order the sections show them; NEEDS YOU takes those with a `kind`. */
  issues: LinearIssue[]
  /** The project's milestones in order (see `sortMilestones`); [] for none, and in a summary cached before milestones. */
  milestones?: LinearMilestone[]
  /** More issues than the pages read; the count is then a lower bound. */
  hasMore: boolean
  /** `$.clock.now()` ms. */
  fetchedAt: number
}

/** What the cockpit pane shows below NOW: the usage forecast or the tasks view. */
export type CockpitMode = 'tasks' | 'usage'

export type LintKind = 'frozen-poll' | 'dead-process' | 'stale-log' | 'stalled' | 'unattended' | 'lingering'

/** One thing wrong with a tracker, found at a turn's end. */
export type LintFinding = {
  id: string
  label: string
  kind: LintKind
  text: string
  /** The cockpit mended it (restarted the poll, ended the tracker, pruned it). */
  isFixed: boolean
}

/** The last turn-end lint of PROGRESS. */
export type ProgressLint = {
  /** `$.clock.now()` ms. */
  at: number
  running: number
  /** Trackers listed, or seen during the turn; 0 means nothing to report. */
  seen: number
  findings: LintFinding[]
}

/** A question Claude asked the user that the user has not answered yet. */
export type OpenQuestion = { id: string; text: string; askedAt: number }

/** The last reply's `<reply>` and `<copy>` values, for the REPLIES and COPY groups. */
export type LastTags = { replies: string[]; copies: string[] }

declare module 'claude-code' {
  interface PluginState {
    cockpit: {
      tasks: TaskEntry[]
      /** The how-to box under the GIT header is open. */
      isHelpOpen: boolean
      counters: Counters
      /** Progress trackers of long-running jobs; the section shows only while any exist. */
      trackers: Tracker[]
      status: Status
      /** Which view the pane shows; kept in the store under `mode`. */
      mode: CockpitMode
      /** The last `cltrack forecast`, null until one arrived. */
      usage: Forecast | null
      usageError: string | null
      usageBusy: boolean
      /** When the forecast arrived, epoch seconds; 0 never. */
      usageFetchedAt: number
      usageView: View
      /** Past windows drawn behind the live one. */
      usageGhosts: boolean
      /** This repo's Linear project and its next issues, null until the first fetch. */
      linear: LinearSummary | null
      linearError: string | null
      linearBusy: boolean
      /** Linear's server is not connected yet: a retry is waiting (shown as `connecting to Linear…`). */
      linearConnecting: boolean
      /** Issue ids typed this session (`turn.start`), newest first: WORKING ON shows the open ones. */
      workingIds: string[]
      /** The last reply's tags; emptied when the person types the next request. */
      lastTags: LastTags
      /** Tags the person clicked this session (`tagKey`), newest first: drawn with a ✓ in the transcript and the pane. */
      usedTags: string[]
      /** The last turn-end lint of PROGRESS, null before the first. */
      progressLint: ProgressLint | null
      /** Questions Claude asked that wait for the user, newest first; this session only. */
      questions: OpenQuestion[]
      /** Haiku is checking the last reply for answered and new questions. */
      isCheckingQuestions: boolean
      /** The last final answer's `<brief>`; null before the first and once the person types the next request. */
      brief: Brief | null
      /** A summary is being read aloud: the read button shows stop. */
      isSpeaking: boolean
      /** Read each new summary aloud as its turn ends; kept in the store under `autoRead`. */
      autoRead: boolean
      /** The GIT section, null until first read. */
      git: GitInfo | null
    }
  }
}
