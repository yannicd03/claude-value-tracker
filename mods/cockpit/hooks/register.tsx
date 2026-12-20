import { atom, read, update } from 'claude-code'
import type { EngineInterface, Register, RenderSurface } from 'claude-code'

import type { Brief, CockpitMode, Counters, LastTags, LinearIssue, LinearSummary, LintFinding, ProgressLint, Status, TaskEntry, Tracker } from '../types'
import { NO_COUNTERS, actionPrompt, agentEvent, bumpCounters, gitEvents } from './counters'
import {
  LINEAR_SERVER,
  LINEAR_TEAM,
  addMentions,
  attachMilestones,
  parseMilestones,
  sortMilestones,
  basename,
  issuePrompt,
  matchProject,
  mcpError,
  mcpJson,
  needsYou,
  nextIssues,
  parseBlocks,
  parseIssues,
  parseProjects,
  short as cut,
  splitIssues,
  statusWord,
} from './linear'
import {
  POLL_MS,
  SELF_HEALING,
  applyReading,
  bar,
  lintNote,
  lintTrackers,
  parseProgress,
  processGone,
  pruneTrackers,
  trackerDetail,
  trackersText,
} from './progress'
import {
  QUESTIONS_SYSTEM,
  answerPrompt,
  applyQuestions,
  freshQuestions,
  parseQuestions,
  questionsPrompt,
  splitAnswered,
} from './questions'
import { type TagKind, parseTags, replyText, segmentTags, tagKey } from './tags'
import { GIT_FILES, LAST_COMMIT_FORMAT, NOT_A_REPO, changeSummary, fileMark, parseGit, syncText } from './git'
import { DEFAULT_VOICE, type Voice, extractBrief, speakArgv, speakable, voiceFromOptions, voicesUrl } from './speak'
import { displayWidth, fit } from './text'
import { GIST_AS_TYPED, GIST_SYSTEM, READY, afterTurn, describeCall, gistPrompt, parseGist, short, waitsOnUser } from './status'
import { expandHome, nextView, shownHistories, shownWindows, viewFromArgs } from './usage'
import { COLORS, clock, duration, plotHistory, plotWindow, summarize, summarizeHistory, svgHistory, svgWindow } from './usage-chart'

type Engine = EngineInterface

/**
 * The view toggle's icons, two rows each, top right of the pane; it shows the
 * view a press switches to. Braille is narrow everywhere; block glyphs and ☰/📊 are not.
 */
/** A line chart: y-axis, x-axis, a zigzag rising line. */
const USAGE_ICON = ['⡇⢀⠀⡠⠊', '⣗⣁⣑⣀⣀'] as const
/** A clipboard: the clip on top, two checkbox-and-line rows on the paper. */
const TASKS_ICON = ['⡖⡚⣛⣓⢲', '⣇⣂⣒⣒⣸'] as const

const PANE = 'cockpit'
/** The tool Claude sets up and updates progress trackers with. */
const PROGRESS_TOOL = 'progress'
/** Bytes of a tracked log read per look: enough for the last progress lines. */
const TAIL_BYTES = 16384
/** Tool inputs that set something; a call with none of them only lists the trackers. */
const TRACKER_FIELDS = ['label', 'file', 'pid', 'pattern', 'percent', 'done', 'total', 'unit', 'eta', 'note', 'state']
const TITLE = 'Cockpit'
/** Width the pane asks for when docked beside a fullscreen transcript; a dragged width wins. */
const DOCK_COLUMNS = 56
/** How often the usage view re-reads the forecast while it is shown. */
const USAGE_REFRESH_MS = 60_000
/** A turn's end re-reads Linear once the last read is older than this. */
const LINEAR_STALE_MS = 5 * 60_000
/** `list_issues` pages read at most (50 issues each). */
const LINEAR_PAGES = 4
/** `get_issue` calls (for blocking relations) per refresh at most. */
const RELATION_CALLS = 25
/** Rows per Linear section; WORKING ON shows fewer. */
const LINEAR_ROWS = 6
const WORKING_ROWS = 4
/** Whether the turn's last line says `progress: none` when no tracker was about; off keeps quiet turns quiet. */
const LINT_WHEN_EMPTY = false
/** Findings shown under the turn's last line at most. */
const LINT_ROWS = 3
/** Rows of the REPLIES and COPY groups. */
const TAG_ROWS = 5

/**
 * The system prompt section that asks Claude for `<copy>`/`<reply>` tags.
 * One fixed text for every turn and thread: a varying one would break the prompt cache.
 */
const TAGS_SECTION = {
  id: 'cockpit:tags',
  scope: 'session',
  text: [
    '# Clickable tags in replies',
    "The user's interface turns two tags in your replies into things the user clicks:",
    '- Wrap a short literal the user is likely to copy elsewhere in <copy>…</copy>: a shell command the user must run themselves, a path, a URL, an id or a value. Not code the user only reads.',
    '- Put anything longer the user will paste elsewhere in a fenced code block wrapped whole in <copy>: <copy> on the line before the fence, </copy> on the line after it. This covers a multi-line command and every text you draft for the user to send: a message, an email, a comment, a post (use a ```text fence for prose).',
    '- When you ask the user a question, add a few likely answers right after it, each as <reply>…</reply>. Each must be a complete answer the user could send as-is; keep them short.',
    '- Use both sparingly. Never put a tag inside a code block or inline code, except a <copy> that wraps a whole fenced block.',
  ].join('\n'),
} as const

/**
 * The system prompt section that asks for a spoken summary of each final answer: the pane's SUMMARY,
 * read aloud on request. Fixed text, like TAGS_SECTION, so the prompt cache holds.
 */
const BRIEF_SECTION = {
  id: 'cockpit:brief',
  scope: 'session',
  text: [
    '# Spoken summary of final answers',
    "The user's interface shows a short summary of each final answer in a sidebar and can read it aloud with text-to-speech.",
    '- End every final answer of a turn (your last message before the user takes over, not progress notes between tool calls) with a management summary wrapped in <brief>…</brief>, on its own lines at the very end.',
    '- One to three short sentences, about 60 words at most: what was done or found, the outcome, and what the user needs to decide or do next, if anything.',
    '- Write it to be heard: plain spoken prose with no markdown, code, file paths, URLs, commands, lists or other tags inside it; say numbers and symbols the way a person would say them aloud.',
    '- The interface hides the tag from the transcript, so the answer itself must still say everything; never mention the summary.',
  ].join('\n'),
} as const

const tasks = atom({ plugin: 'cockpit', key: 'tasks' } as const, [])
const isHelpOpen = atom({ plugin: 'cockpit', key: 'isHelpOpen' } as const, false)
const counters = atom({ plugin: 'cockpit', key: 'counters' } as const, NO_COUNTERS)
const trackers = atom({ plugin: 'cockpit', key: 'trackers' } as const, [])
const status = atom({ plugin: 'cockpit', key: 'status' } as const, READY)
const mode = atom({ plugin: 'cockpit', key: 'mode' } as const, 'tasks')
const usage = atom({ plugin: 'cockpit', key: 'usage' } as const, null)
const usageError = atom({ plugin: 'cockpit', key: 'usageError' } as const, null)
const usageBusy = atom({ plugin: 'cockpit', key: 'usageBusy' } as const, false)
const usageFetchedAt = atom({ plugin: 'cockpit', key: 'usageFetchedAt' } as const, 0)
const usageView = atom({ plugin: 'cockpit', key: 'usageView' } as const, 'both')
const usageGhosts = atom({ plugin: 'cockpit', key: 'usageGhosts' } as const, true)
const linear = atom({ plugin: 'cockpit', key: 'linear' } as const, null)
const linearError = atom({ plugin: 'cockpit', key: 'linearError' } as const, null)
const linearBusy = atom({ plugin: 'cockpit', key: 'linearBusy' } as const, false)
const linearConnecting = atom({ plugin: 'cockpit', key: 'linearConnecting' } as const, false)
const workingIds = atom({ plugin: 'cockpit', key: 'workingIds' } as const, [])
const questions = atom({ plugin: 'cockpit', key: 'questions' } as const, [])
const isCheckingQuestions = atom({ plugin: 'cockpit', key: 'isCheckingQuestions' } as const, false)
const progressLint = atom({ plugin: 'cockpit', key: 'progressLint' } as const, null)
const lastTags = atom({ plugin: 'cockpit', key: 'lastTags' } as const, { replies: [], copies: [] })
const usedTags = atom({ plugin: 'cockpit', key: 'usedTags' } as const, [])
const brief = atom({ plugin: 'cockpit', key: 'brief' } as const, null)
const isSpeaking = atom({ plugin: 'cockpit', key: 'isSpeaking' } as const, false)
const autoRead = atom({ plugin: 'cockpit', key: 'autoRead' } as const, false)
const git = atom({ plugin: 'cockpit', key: 'git' } as const, null)

/** The how-to the `?` button opens: command, then what it does. */
const HELP: Array<[string, string]> = [
  ['● green · orange · red', 'ready for you · working (the request, then the step in hand) · blocked: waiting on your OK or answer, or stopped by an error'],
  [`${USAGE_ICON[0]} ${TASKS_ICON[0]}`, 'top right: switches to the view it shows: the usage forecast (chart) or this tasks view (clipboard); also /cockpit usage, /cockpit tasks'],
  ['/better-usage [5h|week|both|budget]', 'open the cockpit on the usage view, optionally on one window or the value view'],
  ['r  v  p', 'usage view: refresh · pacing ↔ value view · past windows on/off'],
  ['commit push wiki docs', 'ask Claude to do it; numbers = your messages since the last one'],
  ['WORKING ON', 'Linear issues in progress, and ones named in this session'],
  ['NEEDS YOU', 'Linear issues only you can do (label manual: click = "I did it, verify") or that block others or are urgent (click = work on it)'],
  ['OPEN QUESTIONS', 'what Claude asked you and you have not answered yet (Haiku keeps track); click one to quote it in the prompt, [x] drops it'],
  ['SUMMARY', "the last answer's spoken summary: ▶ read aloud, ■ stop, auto ●/○ reads each new one as its turn ends. Voice: /config (cockpit · TTS model, TTS voice, TTS speed); /cockpit voices lists the model's voices"],
  ['GIT', 'branch, ahead ↑/behind ↓ its upstream, changed files (git status -s marks), stashes and the last commit; re-read after each edit, git command and turn, ⟲ now'],
  ['/cockpit linear <project>', 'pin the Linear project behind WORKING ON and NEEDS YOU (name or P-YAN-id); no name unpins and matches the folder name again'],
  ['progress', 'shown while a long job runs: Claude sets it up, it follows the log; x hides one. Checked at every turn\'s end: the line under the reply says ✓ or what is stale, ⚠ n in the header'],
  ['<reply> <copy> in replies', 'click ↩ under a reply to add a suggested answer to the prompt, ⧉ to copy; a ✓ marks what you used. The REPLIES and COPY sections do the same'],
  ['/sidebar', 'the old name of /cockpit, same subcommands'],
]

let cwd = ''
let home = ''

function arg(e: object, name: string): string | undefined {
  const value = (e as Record<string, unknown>)[name]

  return typeof value === 'string' ? value : undefined
}

function absolute(path: string): string {
  if (path.startsWith('~/')) return `${home}/${path.slice(2)}`
  if (path.startsWith('/')) return path

  return `${cwd}/${path}`
}

async function saveCounters($: Engine, fn: (c: Counters) => Counters) {
  await update($, counters, fn)
  await $.store.set(`counters:${cwd}`, await read($, counters))
}

/**
 * The trackers as stored, which outrank the drawn copy: an edit made outside
 * this session's sidebar (another session, Claude's tool call) is what the
 * next change builds on.
 */
async function storedTrackers($: Engine): Promise<Tracker[]> {
  const stored = await $.store.get(`progress:${cwd}`)

  return Array.isArray(stored) ? (stored as Tracker[]) : await read($, trackers)
}

async function saveTrackers($: Engine, fn: (list: Tracker[]) => Tracker[]) {
  const next = fn(await storedTrackers($))
  await update($, trackers, () => next)
  await $.store.set(`progress:${cwd}`, next)
}

/** The end of a log: `tail`, else the whole file read and cut (a host without `$.process`). */
async function tailOf($: Engine, path: string): Promise<string | null> {
  try {
    const ran = await $.process.run(['tail', '-c', String(TAIL_BYTES), path], { timeoutMs: 5000 })
    if (ran.exitCode === 0) return ran.stdout
  } catch {
    // fall through to fs
  }
  try {
    return (await $.fs.read(path)).slice(-TAIL_BYTES)
  } catch {
    return null
  }
}

/** Whether a process still runs; null when that cannot be told. */
async function isAlive($: Engine, pid: number): Promise<boolean | null> {
  try {
    return (await $.process.run(['kill', '-0', String(pid)], { timeoutMs: 5000 })).exitCode === 0
  } catch {
    return null
  }
}

/** One look at a running tracker: its log's newest progress, then whether its process lives. */
async function refresh($: Engine, t: Tracker, now: number): Promise<Tracker> {
  let next: Tracker = { ...t, checkedAt: now }
  if (t.file) {
    const text = await tailOf($, absolute(t.file))
    if (text !== null) next = applyReading(next, parseProgress(text, t.pattern), now)
  }
  if (next.state === 'running' && t.pid) {
    // The log was read first, so a last 100% line before the exit counts as done.
    if ((await isAlive($, t.pid)) === false) next = processGone(next, now)
  }

  return next
}

let ticker: { cancel: () => void } | null = null

/** Looks at every running tracker, toasts the ones that finished, drops stale finished ones. */
async function poll($: Engine) {
  const now = await $.clock.now()
  const before = await storedTrackers($)
  const looked = new Map<string, Tracker>()
  for (const t of before) if (t.state === 'running') looked.set(t.id, await refresh($, t, now))
  await saveTrackers($, list =>
    pruneTrackers(
      list.map(t => (t.state === 'running' ? looked.get(t.id) ?? t : t)),
      now,
    ),
  )
  for (const [id, t] of looked) {
    if (t.state === 'running' || before.find(b => b.id === id)?.state !== 'running') continue
    $.ui.toast(t.state === 'done' ? `${t.label}: done` : `${t.label}: process ended at ${t.percent !== undefined ? `${Math.round(t.percent)}%` : 'unknown progress'}`)
  }
  const left = await storedTrackers($)
  if (left.length === 0 && ticker) {
    ticker.cancel()
    ticker = null
  }
}

/** Starts the poll while any tracker is shown; `poll` stops it once none is. */
function ensureTicker($: Engine) {
  if (!ticker) ticker = $.clock.every(POLL_MS, () => void poll($).catch(() => undefined))
}

function promptToast(isFilled: boolean) {
  return isFilled
    ? '✓ In the prompt: Esc or click the prompt to add notes, Enter to send'
    : 'The prompt box is busy; close the open dialog and try again'
}

/** Asks Claude to commit, push, or dispatch the wiki or docs agent; a draft becomes the notes. */
async function requestAction($: Engine, kind: keyof Counters) {
  const box = await $.prompt.read()
  const filled = await $.prompt.fill({ text: actionPrompt(kind, box.text), mode: 'replace' })
  $.ui.toast(promptToast(filled.isFilled))
}

/** Appends a Linear issue's ask to the prompt box, after any draft. */
async function sendIssue($: Engine, issue: LinearIssue) {
  const box = await $.prompt.read()
  const filled = await $.prompt.fill({ text: issuePrompt(issue, box.text), mode: 'append' })
  if (!filled.isFilled) $.ui.toast('The prompt box is busy; close the open dialog and try again')
  else $.ui.toast('Added to the prompt: Esc or click the prompt to add notes, Enter to send')
}

async function setStatus($: Engine, fn: (s: Status) => Status) {
  await update($, status, fn)
}

/** A few words on what a long request is about, from Haiku; the typed text stands until it lands. */
async function gist($: Engine, text: string, turnId: string) {
  try {
    const reply = await $.model.complete({
      model: 'haiku',
      system: GIST_SYSTEM,
      prompt: gistPrompt(text),
      maxTokens: 40,
      timeoutMs: 15000,
    })
    const phrase = reply.isAnswered ? parseGist(reply.text) : null
    if (phrase) await setStatus($, s => (s.turnId === turnId ? { ...s, gist: phrase } : s))
  } catch {
    // The shortened request stays as the gist.
  }
}

// ---- Open questions: what Claude asked that waits for the user ----

/** What the user typed since the last question check, oldest first. */
const typedSinceCheck: string[] = []

/**
 * One Haiku look at a finished reply: which open questions the user's messages
 * (or the reply) settled, and which new ones the reply asks. Labels index the
 * list as sent, so questions added meanwhile are left alone.
 */
async function checkQuestions($: Engine, answer: string, typed: string[]) {
  let isDone = false
  try {
    await update($, isCheckingQuestions, () => true)
    const sent = await read($, questions)
    const reply = await $.model.complete({
      model: 'haiku',
      system: QUESTIONS_SYSTEM,
      prompt: questionsPrompt(sent, typed, answer),
      maxTokens: 400,
      timeoutMs: 30000,
    })
    const found = reply.isAnswered ? parseQuestions(reply.text) : null
    if (found) {
      const answeredIds = new Set(splitAnswered(sent, found.answered).answered.map(q => q.id))
      const now = await $.clock.now()
      await update($, questions, list => applyQuestions(list, answeredIds, found.new, now))
      isDone = true
    }
  } catch {
    // A refused or failed call leaves the list as it was.
  } finally {
    // What the user typed is weighed again at the next check when this one failed.
    if (!isDone) typedSinceCheck.unshift(...typed)
    await update($, isCheckingQuestions, () => false).catch(() => undefined)
  }
}

/** Quotes a question into the prompt box, for the user to type the answer after it. */
async function answerQuestion($: Engine, text: string) {
  const box = await $.prompt.read()
  const filled = await $.prompt.fill({ text: answerPrompt(text, box.text), mode: 'append' })
  $.ui.toast(promptToast(filled.isFilled))
}

// ---- Usage view: `cltrack forecast` from the claude-cockpit checkout ----

type Runner = { uv: string; repo: string }

async function cltrack($: Engine, runner: Runner, args: string[]) {
  const repo = expandHome(runner.repo, await $.env.get('HOME'))
  return $.process.run([runner.uv, 'run', '--project', repo, '--quiet', 'cltrack', ...args], { timeoutMs: 45_000 })
}

/** Takes a sample when the tracker's own gate allows one, then re-reads the forecast. */
async function refreshUsage($: Engine, runner: Runner): Promise<void> {
  if (await read($, usageBusy)) return
  await update($, usageBusy, () => true)
  try {
    // `cltrack sample` is gated by the tracker's min interval and 429 backoff,
    // so asking every refresh never polls the usage endpoint harder than its hook does.
    await cltrack($, runner, ['sample']).catch(() => undefined)
    const ran = await cltrack($, runner, ['forecast', '--json', '--capacity', '--ingest', '--history', '6'])
    if (ran.exitCode !== 0) {
      const why = (ran.stderr.trim().split('\n').pop() ?? '').slice(0, 300)
      await update($, usageError, () => `cltrack forecast exited ${ran.exitCode}${why ? `: ${why}` : ''}`)
      return
    }
    const parsed = JSON.parse(ran.stdout)
    await update($, usage, () => parsed)
    await update($, usageError, () => null)
    const at = Math.floor((await $.clock.now()) / 1000)
    await update($, usageFetchedAt, () => at)
  } catch (err) {
    await update($, usageError, () => (err instanceof Error ? err.message : String(err)).slice(0, 300))
  } finally {
    await update($, usageBusy, () => false)
  }
}

/** Whether the sidebar pane is open: set where it is opened or drawn, cleared on `ui.close`. */
let isPaneOpen = false
let usageTicker: { cancel: () => void } | null = null

/** Runs the 60 s forecast refresh only while the usage view is shown in an open pane. */
async function syncUsageTicker($: Engine, runner: Runner) {
  const wanted = isPaneOpen && (await read($, mode)) === 'usage'
  if (wanted && !usageTicker) {
    usageTicker = $.clock.every(USAGE_REFRESH_MS, () => void refreshUsage($, runner).catch(() => undefined))
  } else if (!wanted && usageTicker) {
    usageTicker.cancel()
    usageTicker = null
  }
}

/** Switches the pane's view, remembered for every project; the usage view re-reads the forecast. */
async function setMode($: Engine, runner: Runner, next: CockpitMode) {
  await update($, mode, () => next)
  await $.store.set('mode', next)
  await syncUsageTicker($, runner)
  if (next === 'usage') void refreshUsage($, runner).catch(() => undefined)
}

async function openPane($: Engine, runner: Runner) {
  isPaneOpen = true
  await $.ui.open({ id: PANE, title: TITLE, columns: DOCK_COLUMNS })
  await syncUsageTicker($, runner)
}

// ---- Linear: the project's open issues, from the session's Linear MCP server ----

/** Waits before each retry while the Linear server is still connecting (session start). */
const CONNECT_RETRY_MS = [5_000, 15_000, 45_000]
/** An error that says the server, or its tools, are not connected (yet). */
const NOT_CONNECTED = /no connected MCP|not connected|no (?:MCP )?server named|is not connected|still connecting/i

/** Linear's server or tools are not there yet: retried, not shown. */
class LinearConnectError extends Error {}

/** The name `$.mcp.call` takes, as `$.mcp.connect` answered it. */
let linearServer = LINEAR_SERVER
let isLinearConnected = false
let connectAttempt = 0
let connectRetry: { cancel: () => void } | null = null

/** Connects the Linear server before the first call; a host without `$.mcp.connect` goes straight to the call. */
async function connectLinear($: Engine) {
  if (isLinearConnected) return
  let answer: Awaited<ReturnType<Engine['mcp']['connect']>>
  try {
    answer = await $.mcp.connect(LINEAR_SERVER)
  } catch {
    return
  }
  if (answer.isConnected) {
    linearServer = answer.server
    isLinearConnected = true
    return
  }
  if (answer.reason === 'failed' || answer.reason === 'unlisted') throw new LinearConnectError(answer.message)
  throw new Error(answer.message)
}

/** One Linear tool's JSON answer; an error result throws its text, a missing server or tool a LinearConnectError. */
async function linearCall($: Engine, tool: string, args: Record<string, unknown>): Promise<unknown> {
  let result: Awaited<ReturnType<Engine['mcp']['call']>>
  try {
    result = await $.mcp.call(linearServer, tool, args)
  } catch (err) {
    const message = err instanceof Error ? err.message : String(err)
    if (NOT_CONNECTED.test(message)) {
      isLinearConnected = false
      throw new LinearConnectError(message)
    }
    throw err
  }
  if (result.isError) throw new Error(mcpError(result, `Linear ${tool} failed`))

  return mcpJson(result)
}

/** How many issues `id` blocks; 0 when the call fails. */
async function blocksOf($: Engine, id: string): Promise<number> {
  try {
    return parseBlocks(await linearCall($, 'get_issue', { id, fields: ['id', 'relations'] }))
  } catch {
    return 0
  }
}

/** The project (pinned, else matched to the folder name) and its open issues, ordered and classified. */
async function fetchLinear($: Engine): Promise<LinearSummary> {
  const pinned = await $.store.get(`linear:${cwd}`)
  await connectLinear($)
  const projects = parseProjects(await linearCall($, 'list_projects', { team: LINEAR_TEAM, fields: ['id', 'name', 'status'], limit: 50 }))
  const project = matchProject(projects, typeof pinned === 'string' && pinned.trim() ? pinned : basename(cwd))
  const fetchedAt = await $.clock.now()
  if (!project) return { project: null, issues: [], milestones: [], hasMore: false, fetchedAt }

  // Milestones are read beside the issues; a project without them, or a failed read, has none.
  const milestonesRead = linearCall($, 'list_milestones', { project: project.id })
    .then(value => sortMilestones(parseMilestones(value)))
    .catch(() => [])
  const all: LinearIssue[] = []
  let hasMore = false
  let cursor: string | null = null
  for (let page = 0; page < LINEAR_PAGES; page++) {
    const got = parseIssues(
      await linearCall($, 'list_issues', {
        project: project.id,
        limit: 50,
        fields: ['id', 'title', 'priority', 'status', 'statusType', 'url', 'labels', 'projectMilestone'],
        ...(cursor ? { cursor } : {}),
      }),
    )
    all.push(...got.issues)
    hasMore = got.hasNextPage
    if (!got.hasNextPage || !got.cursor) break
    cursor = got.cursor
  }
  const milestones = await milestonesRead
  const open = attachMilestones(nextIssues(all), milestones)
  const blocks = await Promise.all(open.slice(0, RELATION_CALLS).map(i => blocksOf($, i.id)))
  const issues = open.map((i, k) => {
    const n = blocks[k] ?? 0
    return { ...i, blocks: n, kind: needsYou({ ...i, blocks: n }) }
  })

  return { project, issues, milestones, hasMore, fetchedAt }
}


/** When Linear was last asked, ok or not: the turn-end refresh waits LINEAR_STALE_MS after either. */
let linearTriedAt = 0

/** Re-reads Linear into the sidebar and its cache; a failure keeps the last summary and shows why. */
async function refreshLinear($: Engine) {
  try {
    if (await read($, linearBusy)) return
    await update($, linearBusy, () => true)
    linearTriedAt = await $.clock.now()
    const summary = await fetchLinear($)
    connectAttempt = 0
    connectRetry?.cancel()
    connectRetry = null
    await update($, linear, () => summary)
    await update($, linearError, () => null)
    await update($, linearConnecting, () => false)
    await $.store.set(`linearcache:${cwd}`, summary)
  } catch (err) {
    const message = cut(err instanceof Error ? err.message : String(err))
    if (err instanceof LinearConnectError) {
      // Not Linear's failure: the turn-end refresh is not held off for it.
      linearTriedAt = 0
      const wait = CONNECT_RETRY_MS[connectAttempt]
      if (wait !== undefined) {
        connectAttempt++
        await update($, linearConnecting, () => true).catch(() => undefined)
        await update($, linearError, () => null).catch(() => undefined)
        connectRetry?.cancel()
        try {
          connectRetry = $.clock.after(wait, () => void refreshLinear($).catch(() => undefined))
        } catch {
          connectRetry = null
        }
        return
      }
    }
    await update($, linearConnecting, () => false).catch(() => undefined)
    await update($, linearError, () => message).catch(() => undefined)
  } finally {
    await update($, linearBusy, () => false).catch(() => undefined)
  }
}

async function refreshLinearIfStale($: Engine) {
  try {
    const now = await $.clock.now()
    if (now - linearTriedAt >= LINEAR_STALE_MS) await refreshLinear($)
  } catch {
    // Tried again at the next turn's end.
  }
}

// ---- The turn-end lint of PROGRESS ----

/** Whether a tracker was listed or set up during this turn (so an empty list still reports). */
let sawTrackers = false
/** Findings already told to Claude, `id:kind`; told once while they last. */
const toldFindings = new Set<string>()
/** Each TurnDuration row's lint, by the row's requestId: an older row keeps the lint of its own turn. */
const lintRows = new Map<string, ProgressLint>()
/** The lint (by `at`) a row has taken; a newer lint goes to the next row drawn. */
const boundLints = new Set<number>()

/**
 * At a turn's end: one poll, then the lint, then the mends (restart the poll,
 * end a tracker whose process is gone, prune a finished one past its time).
 * What cannot be mended is told to Claude once, as a row it reads next turn.
 */
async function lintProgress($: Engine) {
  const lastChecked: Record<string, number | undefined> = {}
  let before: Tracker[] = []
  try {
    before = await storedTrackers($)
    for (const t of before) lastChecked[t.id] = t.checkedAt
  } catch {
    // linted from what the poll leaves
  }
  try {
    if (before.some(t => t.state === 'running')) await poll($)
  } catch {
    // the lint says so if the poll is stuck
  }
  let list: Tracker[] = before
  let findings: LintFinding[] = []
  let now = 0
  try {
    now = await $.clock.now()
    list = await storedTrackers($)
    const logMtime: Record<string, number | null> = {}
    const alive: Record<string, boolean | null> = {}
    for (const t of list) {
      if (t.state !== 'running') continue
      if (t.file) {
        try {
          logMtime[t.id] = (await $.fs.stat(absolute(t.file))).mtimeMs
        } catch {
          logMtime[t.id] = null
        }
      }
      if (t.pid) alive[t.id] = await isAlive($, t.pid)
    }
    findings = lintTrackers(list, now, { logMtime, alive, lastChecked })
  } catch {
    // no lint this turn
  }
  try {
    const kinds = new Set(findings.map(f => f.kind))
    if (kinds.has('frozen-poll')) {
      ticker?.cancel()
      ticker = null
      ensureTicker($)
    }
    const gone = new Set(findings.filter(f => f.kind === 'dead-process').map(f => f.id))
    if (gone.size > 0 || kinds.has('lingering')) {
      await saveTrackers($, all => pruneTrackers(all.map(t => (gone.has(t.id) ? processGone(t, now) : t)), now))
    }
    findings = findings.map(f => (SELF_HEALING.has(f.kind) ? { ...f, isFixed: true } : f))
    list = await storedTrackers($)
  } catch {
    // mends left for the next turn
  }
  const lint: ProgressLint = {
    at: now,
    running: list.filter(t => t.state === 'running').length,
    seen: Math.max(list.length, before.length, sawTrackers ? 1 : 0),
    findings,
  }
  await update($, progressLint, () => lint)
  try {
    const open = findings.filter(f => !SELF_HEALING.has(f.kind))
    const keys = new Set(open.map(f => `${f.id}:${f.kind}`))
    for (const key of toldFindings) if (!keys.has(key)) toldFindings.delete(key)
    const fresh = open.filter(f => !toldFindings.has(`${f.id}:${f.kind}`))
    if (fresh.length > 0) {
      await $.session.append({ message: { type: 'user', content: [{ type: 'text', text: lintNote(fresh) }] } })
      for (const f of fresh) toldFindings.add(`${f.id}:${f.kind}`)
    }
  } catch {
    // told through the progress tool's answer instead
  }
}

// ---- Tags in replies: <copy> copies, <reply> goes to the prompt ----

/** Clicked tags kept for the ✓ marks; older ones fall off. */
const USED_TAGS_KEPT = 100

/** Marks a tag as clicked: its link and its pane row redraw with a ✓. */
async function markUsed($: Engine, kind: TagKind, value: string) {
  const key = tagKey(kind, value)
  await update($, usedTags, keys => [key, ...keys.filter(k => k !== key)].slice(0, USED_TAGS_KEPT))
}

/** Appends a suggested answer to the prompt box, on a new line after a draft. */
async function sendReply($: Engine, value: string) {
  const box = await $.prompt.read()
  const filled = await $.prompt.fill({ text: replyText(value, box.text), mode: 'append' })
  if (filled.isFilled) await markUsed($, 'reply', value)
  $.ui.toast(promptToast(filled.isFilled))
}

async function copyValue($: Engine, value: string, surface: RenderSurface) {
  const copied = await $.ui.copy({ text: value, surface })
  if (copied.isCopied) await markUsed($, 'copy', value)
  $.ui.toast(copied.isCopied ? `✓ Copied: ${short(value, 40)}` : `Not copied: ${copied.reason}`)
}

/** How long after session start `/sidebar` is claimed: the other plugins' starts have run by then. */
const ALIAS_DELAY_MS = 2_000
let ownsSidebarAlias = false

/** Registers `/sidebar` as an alias of `/cockpit`, unless another plugin (the old sidebar mod) has the name. */
async function registerAlias($: Engine) {
  const taken = (await $.command.list()).some(c => c.name === 'sidebar' && c.plugin !== undefined && c.plugin !== 'cockpit')
  if (taken) return
  await $.command.register({
    name: 'sidebar',
    description: 'The cockpit under its old name: open it; `usage`, `tasks`, `linear <project>` as for /cockpit',
    argumentHint: '[usage|tasks|linear <project>]',
  })
  ownsSidebarAlias = true
}

/** `/cockpit` and its old name `/sidebar`: open the pane, switch its view, or pin the Linear project. */
// ---- SUMMARY: the spoken brief ----

/** The TTS endpoint, model, voice and player: the mod's options, read in `register`. */
let voice: Voice = DEFAULT_VOICE
/** This plugin's folder, where `bin/speak.py` lives (CLAUDE_PLUGIN_ROOT). */
let pluginRoot = ''
/** The client reading a summary now; its pid once its first line said it. */
let speaker: { stream: AsyncGenerator<unknown, unknown>; pid: number | null } | null = null

async function stopSpeaking($: Engine) {
  const s = speaker
  speaker = null
  if (s?.pid) await $.process.run(['kill', String(s.pid)], { timeoutMs: 5000 }).catch(() => undefined)
  if (s) void s.stream.return(undefined).catch(() => undefined)
  await update($, isSpeaking, () => false)
}

/** Reads `text` aloud: stops what is playing, then streams it through `bin/speak.py` into the player. */
async function speak($: Engine, text: string) {
  const said = speakable(text)
  if (!said) return
  await stopSpeaking($)
  if (!pluginRoot) {
    $.ui.toast('Read aloud: the cockpit cannot find its folder (CLAUDE_PLUGIN_ROOT)')
    return
  }
  const stream = $.process.spawn({ argv: speakArgv(`${pluginRoot}/bin/speak.py`, voice), input: said })
  const me: { stream: AsyncGenerator<unknown, unknown>; pid: number | null } = { stream, pid: null }
  speaker = me
  await update($, isSpeaking, () => true)
  let errors = ''
  try {
    for await (const piece of stream) {
      if (piece.stream === 'stdout' && me.pid === null) me.pid = Number.parseInt(piece.text, 10) || null
      else if (piece.stream === 'stderr') errors += piece.text
    }
    const ended = await stream.result.catch(() => null)
    const last = errors.trim().split('\n').pop() ?? ''
    if (speaker === me && last && (ended?.code ?? 0) !== 0) $.ui.toast(`Read aloud: ${short(last, 140)}`)
    else if (speaker === me && last.includes('default voice')) $.ui.toast(`Read aloud: ${short(last, 140)}`)
  } catch (err) {
    if (speaker === me) $.ui.toast(`Read aloud failed: ${short(String(err), 140)}`)
  } finally {
    if (speaker === me) {
      speaker = null
      await update($, isSpeaking, () => false)
    }
  }
}

async function setAutoRead($: Engine, on: boolean) {
  await update($, autoRead, () => on)
  await $.store.set('autoRead', on)
  $.ui.toast(on ? 'Auto read on: each new summary is read aloud as its turn ends' : 'Auto read off')
}

/** `/cockpit voices`: the configured model's voices, from the endpoint next to the speech one. */
async function listVoices($: Engine): Promise<string> {
  const now = `TTS: model ${voice.model}, voice ${voice.voice || "(the model's default)"}, speed ${voice.speed}.`
  try {
    const res = await $.http.fetch(voicesUrl(voice))
    if (!res.ok) return `${now} The voices endpoint answered ${res.status}: ${short(res.text, 200)}`
    const body = JSON.parse(res.text) as { voices?: string[]; default?: string }
    const list = (body.voices ?? []).join(', ')

    return `${now}\nVoices of ${voice.model}${body.default ? ` (default ${body.default})` : ''}: ${list}\nChange model and voice in /config (cockpit: TTS model, TTS voice).`
  } catch (err) {
    return `${now} The voices could not be read: ${short(String(err), 200)}`
  }
}

// ---- GIT ----

/** Edits and git commands come in bursts: one read after they settle. */
const GIT_DEBOUNCE_MS = 1500
let gitTimer: { cancel: () => void } | null = null

async function refreshGit($: Engine) {
  if (!cwd) return
  try {
    const [st, log] = await Promise.all([
      // --no-optional-locks: a read must never hold the index lock a git command of Claude's wants
      $.process.run(['git', '--no-optional-locks', 'status', '--porcelain=v2', '--branch', '--show-stash'], { cwd, timeoutMs: 10_000 }),
      $.process.run(['git', '--no-optional-locks', 'log', '-1', LAST_COMMIT_FORMAT], { cwd, timeoutMs: 10_000 }),
    ])
    const at = await $.clock.now()
    await update($, git, () => (st.exitCode === 0 ? parseGit(st.stdout, log.exitCode === 0 ? log.stdout : '', at) : NOT_A_REPO(at)))
  } catch {
    // git missing or slow: the next refresh tries again
  }
}

function scheduleGitRefresh($: Engine) {
  gitTimer?.cancel()
  gitTimer = $.clock.after(GIT_DEBOUNCE_MS, () => void refreshGit($).catch(() => undefined))
}

async function runCommand($: Engine, runner: Runner, args: string) {
  const [sub = '', ...rest] = args.trim().split(/\s+/)
  if (sub === 'usage' || sub === 'tasks') {
    await setMode($, runner, sub)
    await openPane($, runner)

    return { text: `Cockpit: ${sub} view.` }
  }
  if (sub === 'voices' || sub === 'voice') return { text: await listVoices($) }
  if (sub === 'linear') {
    const name = rest.join(' ').trim()
    if (name) await $.store.set(`linear:${cwd}`, name)
    else await $.store.delete(`linear:${cwd}`)
    await refreshLinear($)
    const failure = await read($, linearError)
    if (failure) return { text: `Linear: ${failure}` }
    const summary = await read($, linear)
    const project = summary?.project

    return {
      text: project
        ? `Cockpit Linear project: ${project.name} (${project.id}), ${summary.issues.length}${summary.hasMore ? '+' : ''} open issues.`
        : `No Linear project in team ${LINEAR_TEAM} matches ${name || basename(cwd)}.`,
    }
  }
  await openPane($, runner)

  return { text: 'Cockpit opened.' }
}

const hex = (c: number) => `#${c.toString(16).padStart(6, '0')}`

const TONE: Record<string, number> = {
  ok: 0x66bb6a,
  tight: COLORS.proj,
  will_cap: COLORS.cap,
  capped: COLORS.cap,
  unknown: COLORS.label,
}

export const register: Register = (on, options) => {
  const runner: Runner = { uv: String(options.uv ?? 'uv'), repo: String(options.repo ?? '~/code/claude-cockpit') }
  const repoOption = runner.repo
  voice = voiceFromOptions(options)

  on('session.start', async ($, e, next) => {
    // The project root, not the shell's directory: a `cd` in Bash, and the hot
    // reload that follows an edit, must not start a new list.
    try {
      cwd = await $.session.root()
    } catch {
      cwd = e.cwd
    }
    home = (await $.env.get('HOME')) ?? ''
    try {
      pluginRoot = (await $.process.hookEnv()).CLAUDE_PLUGIN_ROOT ?? ''
    } catch {
      pluginRoot = ''
    }
    if ((await $.store.get('autoRead')) === true) await update($, autoRead, () => true)
    void refreshGit($).catch(() => undefined)
    await $.command.register({
      name: 'cockpit',
      description: 'Open the cockpit; `usage` or `tasks` switches its view, `voices` lists the TTS voices, `linear <project>` pins the Linear project, `linear` unpins',
      argumentHint: '[usage|tasks|voices|linear <project>]',
    })
    // /sidebar, the old name, once every plugin's start has run and only if no other plugin (the old sidebar mod) has it.
    try {
      $.clock.after(ALIAS_DELAY_MS, () => void registerAlias($).catch(() => undefined))
    } catch {
      void registerAlias($).catch(() => undefined)
    }
    await $.command.register({
      name: 'better-usage',
      description: 'The cockpit on its usage view: the 5-hour and weekly limits with an extrapolated path to the cap',
      argumentHint: '[5h|week|both|budget]',
    })
    const savedCounters = await $.store.get(`counters:${cwd}`)
    if (savedCounters && typeof savedCounters === 'object') {
      await update($, counters, () => ({ ...NO_COUNTERS, ...(savedCounters as Partial<Counters>) }))
    }
    const savedMode = await $.store.get('mode')
    if (savedMode === 'usage' || savedMode === 'tasks') await update($, mode, () => savedMode)
    const cached = await $.store.get(`linearcache:${cwd}`)
    if (cached && typeof cached === 'object' && Array.isArray((cached as LinearSummary).issues)) {
      await update($, linear, () => cached as LinearSummary)
    }
    await $.tool.register({
      name: PROGRESS_TOOL,
      description:
        'Shows a progress tracker in the cockpit pane for long-running work: downloads, model training, large builds or data jobs, ' +
        'long test runs, anything you start in the background that takes more than a minute or so. Set one up right after ' +
        'starting the job. Give `file` (the log or output it writes progress to, e.g. a run_in_background output file or a ' +
        '`... > /tmp/x.log 2>&1` log) and `pid`, and the cockpit follows it by itself every few seconds with no further calls: ' +
        'it reads percent, x/y counts, ETA and rate from the newest progress line (tqdm, wget, curl -#, "step 450/1000") and ' +
        'notices when the process exits. `pattern` (regex; named groups percent, done, total, eta, rate, or one group = percent, ' +
        'two = done/total) handles other formats. Without a file, update it yourself with `done`/`total` or `percent`, and ' +
        '`state` when it ends. The same `id` updates a tracker; `remove: true` drops it. Finished trackers leave by themselves ' +
        'after 10 minutes. With only `id` (or nothing), answers the current trackers.',
      inputSchema: {
        type: 'object',
        properties: {
          id: { type: 'string', description: 'Short stable name, e.g. "llama-download"' },
          label: { type: 'string', description: 'What the user sees, e.g. "Download Llama 3 8B"' },
          file: { type: 'string', description: 'Log file to follow (absolute, ~/, or relative to the project)' },
          pid: { type: 'number', description: 'Process id; its exit ends the tracker' },
          pattern: { type: 'string', description: 'Regex for the progress line, when the default shapes miss it' },
          percent: { type: 'number' },
          done: { type: 'number' },
          total: { type: 'number' },
          unit: { type: 'string', description: 'Unit of done/total, e.g. "files", "epochs"' },
          eta: { type: 'string' },
          note: { type: 'string', description: 'Short extra detail, e.g. "loss 0.31"' },
          state: { type: 'string', enum: ['running', 'done', 'failed'] },
          remove: { type: 'boolean' },
        },
      },
      isDeferred: false,
    })
    await update($, trackers, () => [])
    const savedTrackers = await $.store.get(`progress:${cwd}`)
    if (Array.isArray(savedTrackers) && savedTrackers.length > 0) {
      await update($, trackers, () => savedTrackers as Tracker[])
      ensureTicker($)
    }
    isPaneOpen = true
    void $.ui.open({ id: PANE, title: TITLE, columns: DOCK_COLUMNS })
    await syncUsageTicker($, runner)
    if ((await read($, mode)) === 'usage') void refreshUsage($, runner).catch(() => undefined)
    void refreshLinear($).catch(() => undefined)

    return next(e)
  })

  on('command.run', { command: 'cockpit' }, ($, e) => runCommand($, runner, e.args))
  // The old sidebar mod's own /sidebar, while it is loaded, is its to answer.
  on('command.run', { command: 'sidebar' }, ($, e, next) => (ownsSidebarAlias ? runCommand($, runner, e.args) : next(e)))

  on('command.run', { command: 'better-usage' }, async ($, e) => {
    const picked = viewFromArgs(e.args)
    if (picked) await update($, usageView, () => picked)
    await openPane($, runner)
    await setMode($, runner, 'usage')

    return { text: 'Usage view opened in the cockpit.' }
  })

  on('ui.close', ($, e, next) => {
    if (e.id === PANE) {
      isPaneOpen = false
      void syncUsageTicker($, runner).catch(() => undefined)
    }
    return next(e)
  }).catch(($, e, next) => next(e))

  // Asks for <copy>/<reply> tags and the <brief> where something draws them; fixed sections, so the prompt cache holds.
  on('prompt.compose', async ($, e, next) => {
    const composed = await next(e)
    if (e.traits.includes('bare') || e.traits.includes('print') || e.surfaces.length === 0) return composed
    const missing = [TAGS_SECTION, BRIEF_SECTION].filter(added => !composed.sections.some(section => section.id === added.id))
    if (missing.length === 0) return composed

    return { sections: [...composed.sections, ...missing] }
  }).catch(($, e, next) => next(e))

  // A reply's tags become buttons: ↩ to the prompt, ⧉ to the clipboard, ✓ once pressed.
  // Buttons, not links: a terminal without hyperlinks (tmux, herdr) keeps a link's click for itself.
  on('ui.render', { component: 'AssistantMessage' }, async ($, received, next) => {
    if (received.props.isSummary) return next(received)
    // The <brief> lives in the pane's SUMMARY, not in the transcript.
    const shown = extractBrief(received.props.text).text
    const e = shown === received.props.text ? received : { ...received, props: { ...received.props, text: shown } }
    const used = new Set(await read($, usedTags))
    const segments = segmentTags(e.props.text, (kind, value) => used.has(tagKey(kind, value)))
    if (!segments.some(s => s.type === 'button')) return next(e)
    const { Box, Text, Markdown, Button } = $.ui.resolve(e)
    const body = (
      <Box flexDirection="column">
        {segments.map((s, i) =>
          s.type === 'markdown' ? (
            <Markdown key={`cockpit-md-${i}`} text={s.text} />
          ) : (
            // a blank line after the last button of a group, before more text
            <Box flexDirection="row" marginBottom={segments[i + 1]?.type === 'markdown' ? 1 : 0}>
              <Button
                key={`cockpit-tag-${s.n}`}
                plain
                onPress={press => (s.kind === 'copy' ? copyValue($, s.value, press.surface) : sendReply($, s.value))}
              >
                <Text color={s.isUsed ? 'success' : 'claude'}>{s.label}</Text>
              </Button>
            </Box>
          ),
        )}
      </Box>
    )
    // The engine's row draws the reply's bullet; a tree of our own draws it the same way on the terminal.
    if (e.surface !== 'terminal') return body

    return e.props.isFirstOfReply ? (
      <Box flexDirection="row">
        <Box width={2} flexShrink={0}>
          <Text>⏺</Text>
        </Box>
        <Box flexGrow={1} flexShrink={1}>
          {body}
        </Box>
      </Box>
    ) : (
      <Box paddingLeft={2}>{body}</Box>
    )
  }).catch(($, e, next) => next(e))

  on('turn.start', async ($, e, next) => {
    // A subagent's run, or a side run such as the Haiku questions check after a reply: its
    // turn.complete leaves NOW alone, so its start must too, or NOW stays orange.
    if (e.agentId !== undefined) return next(e)
    const text = e.text.trim()
    // A slash command: a local one (/cockpit tasks, /config) never ends in a turn.complete, so it
    // must not turn NOW orange. One that does start work (a skill) turns it orange at its first tool call.
    if (text.startsWith('/')) {
      await update($, workingIds, ids => addMentions(ids, text))
      return next(e)
    }
    // A turn with no typed text (a continuation, a background result) keeps the request's gist.
    await setStatus($, s => ({
      state: 'working',
      gist: text ? short(text, 90) : s.gist,
      step: 'thinking',
      turnId: text ? e.turnId : s.turnId,
    }))
    if (text.length > GIST_AS_TYPED) void gist($, text, e.turnId)
    try {
      sawTrackers = (await storedTrackers($)).length > 0
    } catch {
      sawTrackers = false
    }
    if (text.length > 0) {
      await saveCounters($, bumpCounters)
      await update($, workingIds, ids => addMentions(ids, text))
      await update($, lastTags, () => ({ replies: [], copies: [] }))
      await update($, brief, () => null)
      typedSinceCheck.push(text)
    }

    return next(e)
  })

  // A permission dialog (this loop's or a subagent's) holds the work until the user answers.
  on('classic.PermissionRequest', async ($, e, next) => {
    await setStatus($, s => ({ ...s, state: 'blocked', step: `Needs your OK: ${describeCall(e.tool_name, e.tool_input)}` }))

    return next(e)
  }).catch(($, e, next) => next(e))

  on('classic.Notification', async ($, e, next) => {
    if (e.notification_type === 'elicitation_dialog') {
      await setStatus($, s => ({ ...s, state: 'blocked', step: short(e.message || 'An MCP server asks for input', 90) }))
    }

    return next(e)
  }).catch(($, e, next) => next(e))

  on('tool.call', async ($, e, next) => {
    // NOW: the main loop's step in hand, red while a call waits on the user. Only the model's
    // own calls (origin "engine"): a plugin's $.mcp.call, such as another mod's Linear refresh
    // after a reply, runs on the main loop too and would turn NOW orange with no turn to end it.
    const isMain = e.agentId === undefined && next.origin.plugin === 'engine'
    if (isMain) {
      const waiting = waitsOnUser(e.tool, e)
      await setStatus($, s => ({ ...s, state: waiting ? 'blocked' : 'working', step: waiting ?? describeCall(e.tool, e) }))
    }
    if (e.tool === 'Agent') {
      const kind = agentEvent(arg(e, 'subagent_type'))
      if (kind) await saveCounters($, c => ({ ...c, [kind]: 0 }))
    }

    const result = await next(e)
    if (isMain) await setStatus($, s => (s.state === 'ready' ? s : { ...s, state: 'working', step: 'thinking' }))
    if (result.deny !== undefined || result.isError === true) return result

    if (e.tool === 'Edit' || e.tool === 'Write' || e.tool === 'NotebookEdit' || (e.tool === 'Bash' && /\bgit\b/.test(arg(e, 'command') ?? ''))) {
      scheduleGitRefresh($)
    }
    if (e.tool === 'Bash') {
      const events = gitEvents(arg(e, 'command') ?? '')
      if (events.length > 0) await saveCounters($, c => ({ ...c, ...Object.fromEntries(events.map(k => [k, 0])) }))
    }

    if (e.agentId !== undefined) return result
    if (e.tool === 'TaskCreate') {
      const task = (result.result as { task?: { id?: string; subject?: string } } | undefined)?.task
      if (task?.id) {
        const entry: TaskEntry = { id: task.id, subject: task.subject ?? arg(e, 'subject') ?? '', status: 'pending' }
        await update($, tasks, list => [...list.filter(t => t.id !== entry.id), entry])
      }
    } else if (e.tool === 'TaskUpdate') {
      const taskId = arg(e, 'taskId')
      const status = arg(e, 'status')
      const subject = arg(e, 'subject')
      await update($, tasks, list =>
        status === 'deleted'
          ? list.filter(t => t.id !== taskId)
          : list.map(t =>
              t.id === taskId
                ? {
                    ...t,
                    subject: subject ?? t.subject,
                    status: status === 'pending' || status === 'in_progress' || status === 'completed' ? status : t.status,
                  }
                : t,
            ),
      )
    } else if (e.tool === 'TodoWrite') {
      const todos = (e as { todos?: Array<{ content: string; status: TaskEntry['status'] }> }).todos ?? []
      await update($, tasks, () => todos.map((t, i) => ({ id: `todo-${i}`, subject: t.content, status: t.status })))
    }

    return result
  }).catch(($, e, next) => next(e))

  on('tool.call', { tool: `mcp__cockpit__${PROGRESS_TOOL}` }, async ($, e) => {
    const input = e as Record<string, unknown>
    const str = (k: string) => (typeof input[k] === 'string' && (input[k] as string).trim() ? (input[k] as string).trim() : undefined)
    const num = (k: string) => (typeof input[k] === 'number' && Number.isFinite(input[k]) ? (input[k] as number) : undefined)
    const id = str('id')
    const now = await $.clock.now()
    if (id && input.remove === true) {
      await saveTrackers($, list => list.filter(t => t.id !== id))
    } else if (id && TRACKER_FIELDS.some(k => input[k] !== undefined)) {
      const existing = (await storedTrackers($)).find(t => t.id === id)
      let t: Tracker = existing ?? { id, label: id, state: 'running', startedAt: now, changedAt: now }
      const done = num('done')
      const total = num('total')
      const state = str('state')
      t = {
        ...t,
        label: str('label') ?? t.label,
        file: str('file') ?? t.file,
        pid: num('pid') ?? t.pid,
        pattern: str('pattern') ?? t.pattern,
        unit: str('unit') ?? t.unit,
        eta: str('eta') ?? t.eta,
        note: str('note') ?? t.note,
      }
      if (done !== undefined || total !== undefined || num('percent') !== undefined) {
        const d = done ?? Number(t.count?.split('/')[0] ?? NaN)
        const n = total ?? Number(t.count?.split('/')[1] ?? NaN)
        const count = Number.isFinite(d) && Number.isFinite(n) ? `${d}/${n}` : t.count
        const percent = num('percent') ?? (Number.isFinite(d) && n > 0 ? (d / n) * 100 : t.percent)
        t = applyReading(t, { percent, count }, now)
      }
      if (state === 'running' && t.state !== 'running') t = { ...t, state: 'running', endedAt: undefined, startedAt: now }
      if (state === 'done' || state === 'failed') t = { ...t, state, endedAt: t.endedAt ?? now }
      if (t.state === 'running' && (t.file || t.pid)) t = await refresh($, t, now)
      const tracker: Tracker = { ...t, updatedAt: now }
      sawTrackers = true
      await saveTrackers($, list => (existing ? list.map(x => (x.id === id ? tracker : x)) : [...list, tracker]))
      ensureTicker($)
    }

    return { result: trackersText(await storedTrackers($), (await read($, progressLint))?.findings ?? []) }
  })

  on('turn.complete', async ($, e, next) => {
    const result = await next(e)
    if (e.agentId !== undefined) return result
    await setStatus($, s => afterTurn(s, e.reason, e.isAborted))

    // SUMMARY: the reply's <brief>, read aloud at once when auto read is on.
    const briefed = extractBrief(e.answer)
    if (briefed.brief) {
      const said: Brief = { text: briefed.brief, turnId: e.turnId }
      await update($, brief, () => said)
      if (!e.isAborted && (await read($, autoRead))) void speak($, said.text).catch(() => undefined)
    }
    void refreshGit($).catch(() => undefined)

    // The reply's <reply>/<copy> values, for REPLIES and COPY.
    const tagged = parseTags(briefed.text)
    await update($, lastTags, () => ({
      replies: tagged.links.filter(l => l.kind === 'reply').map(l => l.value),
      copies: tagged.links.filter(l => l.kind === 'copy').map(l => l.value),
    }))
    void refreshLinearIfStale($)
    // OPEN QUESTIONS: the second Haiku call of a turn (the gist is the first), unawaited.
    const reply = tagged.text.trim()
    if (!e.isAborted && reply.length > 0) void checkQuestions($, reply, typedSinceCheck.splice(0)).catch(() => undefined)
    // PROGRESS: a poll, the lint and its mends, for the line under the reply.
    try {
      await lintProgress($)
    } catch {
      // the next turn lints again
    }

    return result
  })

  // Under the turn's last line: how the progress trackers stand, after the lint that turn's end ran.
  on('ui.render', { component: 'TurnDuration' }, async ($, e, next) => {
    const drawn = await next(e)
    let lint = lintRows.get(e.requestId)
    if (!lint) {
      const latest = await read($, progressLint)
      if (latest && !boundLints.has(latest.at)) {
        boundLints.add(latest.at)
        lintRows.set(e.requestId, latest)
        lint = latest
      }
    }
    if (!lint || (lint.seen === 0 && !LINT_WHEN_EMPTY)) return drawn
    const { Box, Text } = $.ui.resolve(e)
    let rows
    if (lint.seen === 0) {
      rows = [<Text dimColor>progress: none</Text>]
    } else if (lint.findings.length === 0) {
      rows = [<Text dimColor>{`progress ✓ ${lint.running} running, all fresh`}</Text>]
    } else {
      rows = lint.findings.slice(0, LINT_ROWS).map(f => (
        <Text wrap="truncate-end" color="warning">
          {`progress ⚠ ${f.label}: ${f.text}${f.isFixed ? ' · fixed' : ''}`}
        </Text>
      ))
      if (lint.findings.length > LINT_ROWS) rows.push(<Text color="warning">{`progress ⚠ +${lint.findings.length - LINT_ROWS} more`}</Text>)
    }

    return (
      <Box flexDirection="column">
        {drawn}
        {rows}
      </Box>
    )
  }).catch(($, e, next) => next(e))

  on('ui.render', { component: 'Pane', requestId: PANE }, async ($, e) => {
    const ui = $.ui.resolve(e)
    const { Box, Text, Button } = ui
    const shown = await read($, mode)
    const now = await read($, status)
    const bodyColumns = e.props.bodyColumns ?? 40
    const bodyRows = e.props.scroll?.bodyRows ?? 40
    if (!isPaneOpen) {
      // Drawn means open, however it was opened.
      isPaneOpen = true
      await syncUsageTicker($, runner)
    }

    const header = (text: string, color = 'claude') => (
      <Text bold color={color}>
        {text}
      </Text>
    )
    const line = (text: string, props: { color?: string; dimColor?: boolean; bold?: boolean } = {}) => (
      <Text wrap="truncate-end" {...props}>
        {text}
      </Text>
    )

    // NOW: the dot, then the request, then the step (or what it is blocked on); the view toggle right
    const nowTint = now.state === 'ready' ? 'success' : now.state === 'working' ? 'warning' : 'error'
    const nowWord = now.state === 'ready' ? 'Ready' : now.state === 'working' ? 'Working' : 'Blocked'
    const nowRows =
      now.state === 'ready'
        ? [line(now.gist ? `last: ${now.gist}` : 'waiting for your next message', { dimColor: true }), ...(now.step ? [line(now.step, { dimColor: true })] : [])]
        : now.state === 'working'
          ? [...(now.gist ? [<Text wrap="wrap">{now.gist}</Text>] : []), line(now.step, { dimColor: true })]
          : [<Text wrap="wrap" color="error">{now.step}</Text>, ...(now.gist ? [line(now.gist, { dimColor: true })] : [])]
    // One button, two rows tall: the icon of the view a press switches to.
    const other: CockpitMode = shown === 'usage' ? 'tasks' : 'usage'
    const icon = other === 'usage' ? USAGE_ICON : TASKS_ICON
    const nowBlock = (
      <Box flexDirection="row">
        <Box flexDirection="column" flexGrow={1} flexShrink={1}>
          <Box flexDirection="row" columnGap={1}>
            <Text color={nowTint}>●</Text>
            <Text bold color={nowTint}>
              {nowWord}
            </Text>
          </Box>
          <Box flexDirection="column" paddingLeft={2}>
            {nowRows}
          </Box>
        </Box>
        <Box marginLeft={1} marginRight={1} flexShrink={0}>
          <Button key="mode-toggle" plain onPress={() => setMode($, runner, other)}>
            <Text color="claude">{icon.join('\n')}</Text>
          </Button>
        </Box>
      </Box>
    )

    if (shown === 'usage') {
      const data = await read($, usage)
      const failure = await read($, usageError)
      const busy = await read($, usageBusy)
      const which = await read($, usageView)
      const ghosts = await read($, usageGhosts)
      const fetched = await read($, usageFetchedAt)
      const nowSec = Math.floor((await $.clock.now()) / 1000)
      const columns = Math.max(30, bodyColumns)
      // The NOW block above takes a few rows of the pane.
      const rowsLeft = bodyRows - 4

      const controls = (
        <Box flexDirection="row" flexWrap="wrap" columnGap={2}>
          <Button key="refresh" hotkey="r" plain label={busy ? 'r: refreshing…' : 'r: refresh'} onPress={() => refreshUsage($, runner)} />
          <Button
            key="view"
            hotkey="v"
            plain
            label={which === 'budget' ? 'v: pacing view' : 'v: value view'}
            onPress={() => update($, usageView, nextView)}
          />
          <Button key="ghosts" hotkey="p" plain label={ghosts ? 'p: hide past' : 'p: show past'} onPress={() => update($, usageGhosts, g => !g)} />
        </Box>
      )

      let body
      if (!data) {
        body = (
          <Box flexDirection="column">
            {failure ? (
              <Text wrap="wrap" color={hex(COLORS.cap)}>
                {failure}
              </Text>
            ) : (
              <Text dimColor>Reading the gauge history…</Text>
            )}
            {failure && (
              <Text wrap="wrap" dimColor>
                Is `{repoOption}` the claude-cockpit checkout? Set it in /config → cockpit.
              </Text>
            )}
            {controls}
          </Box>
        )
      } else {
        const off = data.utc_offset_seconds
        const age = data.latest_sample_ts === null ? null : nowSec - data.latest_sample_ts
        const sampler = data.sampler === null ? '' : data.sampler.is_healthy ? ' · sampler ok' : ' · sampler unhealthy'
        const footer = (
          <Text wrap="wrap" dimColor>
            {`updated ${fetched ? clock(fetched, off) : '–'} · last sample ${age === null ? 'none' : `${duration(age)} ago`}${sampler}`}
            {failure ? ` · ${failure}` : ''}
          </Text>
        )

        if (which === 'budget') {
          const histories = shownHistories(data)
          const rows = Math.max(6, Math.min(16, Math.floor((rowsLeft - 4 - histories.length * 3) / Math.max(1, histories.length))))
          body = (
            <Box flexDirection="column">
              {histories.length === 0 && <Text wrap="wrap" dimColor>No size history yet: it needs the ledger and at least one window at 20% or more.</Text>}
              {histories.map(hist => {
                const s = summarizeHistory(hist, off)
                const key = `size-${hist.label}`
                const chart =
                  e.surface === 'terminal' && 'Raster' in ui ? (
                    (() => {
                      const canvas = plotHistory(hist, { columns, rows, now: nowSec, utcOffset: off })
                      const { Raster } = ui
                      return <Raster key={key} columns={canvas.columns} rows={canvas.rows} cells={canvas.encode()} />
                    })()
                  ) : 'Svg' in ui ? (
                    (() => {
                      const { Svg } = ui
                      const height = Math.max(160, rows * 18)
                      return <Svg source={svgHistory(hist, { width: 640, height, now: nowSec, utcOffset: off })} alt={`${s.headline}; ${s.detail}`} width={640} height={height} />
                    })()
                  ) : null
                return (
                  <Box flexDirection="column" marginBottom={1}>
                    <Text wrap="wrap" bold>
                      {s.headline}
                    </Text>
                    <Text wrap="wrap" dimColor>
                      {s.detail}
                    </Text>
                    {chart}
                  </Box>
                )
              })}
              <Text wrap="wrap">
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
        } else {
          const windows = shownWindows(data, which)
          const chartRows = Math.max(6, Math.min(16, Math.floor((rowsLeft - 4 - windows.length * 4) / Math.max(1, windows.length))))
          const cards = windows.map(w => {
            const s = summarize(w, nowSec, off)
            const chart =
              e.surface === 'terminal' && 'Raster' in ui ? (
                (() => {
                  const canvas = plotWindow(w, { columns, rows: chartRows, now: nowSec, utcOffset: off, showGhosts: ghosts })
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
                      source={svgWindow(w, { width, height, now: nowSec, utcOffset: off, showGhosts: ghosts })}
                      alt={`${w.label}: ${s.used}, ${s.outlook}`}
                      width={width}
                      height={height}
                    />
                  )
                })()
              ) : null
            return (
              <Box flexDirection="column" marginBottom={1}>
                <Text wrap="wrap">
                  <Text bold>{w.label}</Text>
                  {'  '}
                  <Text bold color={hex(TONE[s.tone] ?? COLORS.label)}>
                    {s.used}
                  </Text>
                  <Text dimColor>{`  ·  ${s.elapsed}  ·  ${s.resets}`}</Text>
                </Text>
                <Text wrap="wrap">
                  <Text color={hex(s.tone === 'will_cap' || s.tone === 'capped' ? COLORS.cap : COLORS.proj)}>{s.outlook}</Text>
                  {s.range && <Text dimColor>{` ${s.range}`}</Text>}
                  {s.pace && <Text dimColor>{`  ·  ${s.pace}`}</Text>}
                </Text>
                {s.budget && (
                  <Text wrap="wrap" dimColor>
                    {s.budget}
                  </Text>
                )}
                {chart}
              </Box>
            )
          })

          body = (
            <Box flexDirection="column">
              {windows.length === 0 && <Text dimColor>No live limit window in the gauge history.</Text>}
              {cards}
              <Text wrap="wrap">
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
        }
      }

      return (
        <Box flexDirection="column" gap={1}>
          {nowBlock}
          {body}
        </Box>
      )
    }

    // ---- Tasks view ----
    const todo = await read($, tasks)
    const cnt = await read($, counters)
    const jobs = await read($, trackers)
    const helpOpen = await read($, isHelpOpen)
    const summary = await read($, linear)
    const linearFailure = await read($, linearError)
    const linearRefreshing = await read($, linearBusy)
    const mentioned = await read($, workingIds)
    const tags = await read($, lastTags)
    const used = new Set(await read($, usedTags))
    const lastLint = await read($, progressLint)
    const allAsked = await read($, questions)
    const asked = allAsked.length > 0 ? freshQuestions(allAsked, await $.clock.now()) : []
    const checking = await read($, isCheckingQuestions)
    const lintProblems = lastLint?.findings.length ?? 0
    const barWidth = Math.max(10, Math.min(40, bodyColumns - 6))
    // Rows are cut to one line here, from the pane's width; a cell spare for ambiguous-width marks.
    const rowCols = Math.max(24, bodyColumns - 1)
    const linearConnectingNow = await read($, linearConnecting)
    const tone = (n: number | null) => (n === null ? 'inactive' : n >= 15 ? 'error' : n >= 6 ? 'warning' : 'success')

    const { working, needs, next } = splitIssues(summary?.issues ?? [], mentioned)
    const more = (n: number, shownRows: number) => (n > shownRows ? [line(`+${n - shownRows} more`, { dimColor: true })] : [])

    // SUMMARY: the last answer's spoken brief, with read/stop and the auto read switch
    const said = await read($, brief)
    const speakingNow = await read($, isSpeaking)
    const autoNow = await read($, autoRead)
    const summaryBlock = (
      <Box flexDirection="column">
        <Box flexDirection="row" columnGap={1}>
          <Box flexGrow={1} flexShrink={1}>
            {header('SUMMARY')}
          </Box>
          {speakingNow ? (
            <Button key="brief-stop" plain onPress={() => void stopSpeaking($)}>
              <Text color="warning">■ stop</Text>
            </Button>
          ) : (
            <Button key="brief-read" plain onPress={() => (said ? void speak($, said.text) : $.ui.toast('No summary yet: the next answer ends with one'))}>
              <Text color={said ? 'claude' : 'inactive'}>▶ read</Text>
            </Button>
          )}
          <Box marginRight={1}>
            <Button key="brief-auto" plain onPress={() => void setAutoRead($, !autoNow)}>
              <Text color={autoNow ? 'success' : 'inactive'}>{autoNow ? 'auto ●' : 'auto ○'}</Text>
            </Button>
          </Box>
        </Box>
        {said ? (
          <Text wrap="wrap">{said.text}</Text>
        ) : (
          line('none yet: the next answer ends with one', { dimColor: true })
        )}
      </Box>
    )

    // GIT: branch and upstream, what changed, the last commit
    const repo = await read($, git)
    let gitRows = [line('reading git…', { dimColor: true })]
    if (repo && !repo.isRepo) {
      gitRows = [line('not a git repository', { dimColor: true })]
    } else if (repo) {
      const sync = syncText(repo)
      gitRows = [
        <Box flexDirection="row" columnGap={1}>
          <Box flexShrink={1}>
            <Text wrap="truncate-end" color="claude">
              {repo.branch}
            </Text>
          </Box>
          <Box flexShrink={0}>
            <Text color={repo.behind > 0 ? 'warning' : repo.ahead > 0 ? 'claude' : undefined} dimColor={repo.ahead === 0 && repo.behind === 0}>
              {sync}
            </Text>
          </Box>
        </Box>,
        line(changeSummary(repo), { color: repo.conflicted > 0 ? 'error' : undefined, dimColor: repo.files.length === 0 && repo.stash === 0 }),
        ...repo.files.slice(0, GIT_FILES).map(f => (
          <Text wrap="truncate-start">
            <Text color={f.x === 'U' ? 'error' : f.x === '?' ? undefined : f.x !== '.' ? 'success' : 'warning'} dimColor={f.x === '?'}>
              {fileMark(f)}
            </Text>{' '}
            {f.path}
          </Text>
        )),
        ...more(repo.files.length, GIT_FILES),
        ...(repo.last ? [line(`last: ${repo.last.hash} ${repo.last.subject} · ${repo.last.age}`, { dimColor: true })] : []),
      ]
    }

    // Tasks: open ones first, a few finished ones after
    const openTasks = todo.filter(t => t.status !== 'completed')
    const doneTasks = todo.filter(t => t.status === 'completed')
    const taskRows = [
      ...openTasks.map(t =>
        t.status === 'in_progress' ? line(`▶ ${t.subject}`, { color: 'claude' }) : line(`☐ ${t.subject}`),
      ),
      ...doneTasks.slice(-3).map(t => line(`✓ ${t.subject}`, { dimColor: true })),
    ]

    return (
      <Box flexDirection="column" gap={1}>
        {summaryBlock}

        {nowBlock}

        {working.length > 0 && (
          <Box flexDirection="column">
            {header(`WORKING ON ${working.length}`)}
            {working.slice(0, WORKING_ROWS).map(issue => {
              const word = statusWord(issue)
              // `> ` + id + space, title, then space + status word
              const room = rowCols - 2 - displayWidth(issue.id) - 1 - (displayWidth(word) + 1)
              return (
                <Box flexDirection="row">
                  <Box flexShrink={0}>
                    <Text>
                      <Text color="claude">{'> '}</Text>
                      <Text dimColor>{issue.id}</Text> {fit(issue.title, room)}
                    </Text>
                  </Box>
                  <Box flexGrow={1} />
                  <Box flexShrink={0} marginLeft={1}>
                    <Text dimColor>{word}</Text>
                  </Box>
                </Box>
              )
            })}
            {more(working.length, WORKING_ROWS)}
          </Box>
        )}

        <Box flexDirection="row" flexWrap="wrap" columnGap={1}>
          <Text dimColor>msgs since</Text>
          {(['commit', 'push', 'wiki', 'docs'] as const).map(kind => (
            <Box flexDirection="row">
              <Button key={`action-${kind}`} label={kind} plain onPress={() => requestAction($, kind)} />
              <Text color={tone(cnt[kind])}> {cnt[kind] ?? '–'}</Text>
            </Box>
          ))}
        </Box>

        {needs.length > 0 && (
          <Box flexDirection="column">
            {header(`NEEDS YOU ${needs.length}`, 'warning')}
            {needs.slice(0, LINEAR_ROWS).map(issue => (
              <Box flexShrink={0}>
                <Button key={`needs-${issue.id}`} plain onPress={() => sendIssue($, issue)}>
                  <Text color="warning">{issue.kind === 'manual' ? 'you' : 'blocks'}</Text> <Text dimColor>{issue.id}</Text>{' '}
                  <Text>{fit(issue.title, rowCols - (issue.kind === 'manual' ? 4 : 7) - displayWidth(issue.id) - 1)}</Text>
                </Button>
              </Box>
            ))}
            {more(needs.length, LINEAR_ROWS)}
          </Box>
        )}

        {asked.length > 0 && (
          <Box flexDirection="column">
            {header(`OPEN QUESTIONS ${asked.length}${checking ? ' · checking…' : ''}`)}
            {asked.map(q => (
              <Box flexDirection="row" columnGap={1}>
                <Box flexShrink={0}>
                  <Button key={`q-done-${q.id}`} label="[x]" plain dimColor onPress={() => update($, questions, list => list.filter(x => x.id !== q.id))} />
                </Box>
                <Box flexShrink={0}>
                  <Button key={`q-${q.id}`} label={fit(q.text, rowCols - 4)} plain onPress={() => answerQuestion($, q.text)} />
                </Box>
              </Box>
            ))}
          </Box>
        )}

        {jobs.length > 0 && (
          <Box flexDirection="column">
            {header(`PROGRESS ${jobs.filter(t => t.state === 'running').length} running${lintProblems > 0 ? ` ⚠ ${lintProblems}` : ''}`)}
            {jobs.map(t => {
              const mark = t.state === 'running' ? '▶' : t.state === 'done' ? '✓' : '■'
              const tint = t.state === 'running' ? 'claude' : t.state === 'done' ? 'success' : t.state === 'failed' ? 'error' : 'warning'
              const right =
                t.state === 'running'
                  ? t.percent !== undefined
                    ? `${Math.floor(t.percent)}%`
                    : ''
                  : t.state === 'ended'
                    ? `ended${t.percent !== undefined ? ` at ${Math.floor(t.percent)}%` : ''}`
                    : t.state
              const detail = trackerDetail(t)

              return (
                <Box flexDirection="column">
                  <Box flexDirection="row" columnGap={1}>
                    <Box flexGrow={1} flexShrink={1}>
                      <Text wrap="truncate-end" color={tint}>
                        {mark} {t.label}
                      </Text>
                    </Box>
                    <Text color={tint}>{right}</Text>
                    <Button key={`progress-x-${t.id}`} label="x" plain dimColor onPress={() => saveTrackers($, list => list.filter(x => x.id !== t.id))} />
                  </Box>
                  {t.state === 'running' && t.percent !== undefined && <Text color="claude">  {bar(t.percent, barWidth)}</Text>}
                  {detail && line(`  ${detail}`, { dimColor: true })}
                </Box>
              )
            })}
          </Box>
        )}

        <Box flexDirection="column">
          <Box flexDirection="row" columnGap={1}>
            <Box flexGrow={1} flexShrink={1}>
              <Text wrap="truncate-end" bold color="claude">
                GIT
              </Text>
            </Box>
            <Button key="git-refresh" label="⟲" plain dimColor onPress={() => void refreshGit($)} />
            <Box marginRight={1}>
              <Button key="help" label={helpOpen ? '(×)' : '(?)'} plain dimColor onPress={() => update($, isHelpOpen, open => !open)} />
            </Box>
          </Box>
          {helpOpen && (
            <Box flexDirection="column" borderStyle="round" borderDimColor paddingX={1} marginBottom={1}>
              {HELP.map(([command, what]) => (
                <Box flexDirection="column">
                  <Text color="claude">{command}</Text>
                  <Text wrap="wrap" dimColor>
                    {'  '}
                    {what}
                  </Text>
                </Box>
              ))}
            </Box>
          )}
          {gitRows}
        </Box>

        {taskRows.length > 0 && (
          <Box flexDirection="column">
            {header(`TASKS ${doneTasks.length}/${todo.length}`)}
            {taskRows}
          </Box>
        )}

        {tags.replies.length > 0 && (
          <Box flexDirection="column">
            {header(`REPLIES ${tags.replies.length}`)}
            {tags.replies.slice(0, TAG_ROWS).map((value, k) => (
              <Box flexDirection="row" columnGap={1}>
                <Box flexShrink={0} width={2}>
                  {used.has(tagKey('reply', value)) ? <Text color="success">✓</Text> : <Text dimColor>↩</Text>}
                </Box>
                <Box flexShrink={0}>
                  <Button key={`reply-${k}`} label={fit(value, rowCols - 3)} plain onPress={() => sendReply($, value)} />
                </Box>
              </Box>
            ))}
            {more(tags.replies.length, TAG_ROWS)}
          </Box>
        )}

        {tags.copies.length > 0 && (
          <Box flexDirection="column">
            {header(`COPY ${tags.copies.length}`)}
            {tags.copies.slice(0, TAG_ROWS).map((value, k) => (
              <Box flexDirection="row" columnGap={1}>
                <Box flexShrink={0} width={2}>
                  {used.has(tagKey('copy', value)) ? <Text color="success">✓</Text> : <Text dimColor>⧉</Text>}
                </Box>
                <Box flexShrink={0}>
                  <Button key={`copy-${k}`} label={fit(value.split('\n')[0] ?? value, rowCols - 3)} plain onPress={press => copyValue($, value, press.surface)} />
                </Box>
              </Box>
            ))}
            {more(tags.copies.length, TAG_ROWS)}
          </Box>
        )}

      </Box>
    )
  })
}
