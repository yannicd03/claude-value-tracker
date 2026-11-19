import { expect, mock, test } from 'claude-code/testing'
import type { TestBody } from 'claude-code/testing'

import type { LinearIssue, Tracker } from '../types'
import { actionPrompt, agentEvent, bumpCounters, gitEvents, NO_COUNTERS, notesOf } from './counters'
import {
  ALL_MILESTONES,
  NO_MILESTONE,
  addMentions,
  currentMilestone,
  issuesInView,
  milestoneNumber,
  milestoneViews,
  parseMilestones,
  sortMilestones,
  basename,
  issuePrompt,
  matchProject,
  mcpJson,
  mentionedIds,
  needsYou,
  nextIssues,
  normalizeName,
  parseBlocks,
  parseIssues,
  parseProjects,
  splitIssues,
  statusWord,
} from './linear'
import { KEEP_MS, POLL_MS, STALL_MS, bar, duration, lintTrackers, parseProgress } from './progress'
import { displayWidth, fit } from './text'
import { answerPrompt, applyQuestions, freshQuestions, parseQuestions, questionsPrompt, splitAnswered } from './questions'
import { afterTurn, describeCall, parseGist, waitsOnUser } from './status'

type On = Parameters<TestBody>[1]

/** A Linear server that is not connected: every call errors, as a session without it would. */
function quietBottoms(on: On) {
  on('mcp.call', () => ({ value: { content: [{ type: 'text', text: 'Linear is not connected' }], isError: true } }) as never)
}

const PANE_PROPS = {
  title: 'Cockpit',
  isFocused: false,
  bodyColumns: 48,
  placement: 'dock' as const,
  scroll: { offset: 0, bodyRows: 40 },
  view: {},
}

test('git commands and agent types map to their counters', async () => {
  expect(gitEvents('git add -A && git commit -m "x" && git push')).toEqual(['commit', 'push'])
  expect(gitEvents('git -C ~/code/x push origin main')).toEqual(['push'])
  expect(gitEvents('git log --grep commit')).toEqual([])
  expect(agentEvent('wiki')).toBe('wiki')
  expect(agentEvent('docs-agent')).toBe('docs')
  expect(agentEvent('Explore')).toBe(null)
  expect(bumpCounters({ ...NO_COUNTERS, commit: 2 })).toEqual({ ...NO_COUNTERS, commit: 3 })
})

test('a git commit resets its counter and shows in the pane', async ($, on) => {
  mock.store(on)
  on('tool.call', () => ({ result: { stdout: '', stderr: '' }, text: '' }))

  await $.tool.call({ tool: 'Bash', command: 'git commit -m "wip"', description: 'Commit work in progress' })

  for (const surface of ['terminal', 'desktop'] as const) {
    const ui = await $.ui.mount({ plugin: 'cockpit', surface, component: 'Pane', requestId: 'cockpit', props: PANE_PROPS })
    expect(await ui.find({ text: 'commit 0' })).toBeDefined()
    await ui.unmount()
  }
})

test('the counter buttons ask for their action and keep a draft as notes', async () => {
  expect(actionPrompt('push', '')).toBe('Push the committed changes and verify the push landed (local and remote HEAD match).\n\nMy notes: ')
  expect(notesOf('  my draft \n')).toBe('my draft')
  expect(actionPrompt('wiki', 'mention the dock gotcha')).toMatch(/^Dispatch the wiki agent in Update mode.*\n\nMy notes: mention the dock gotcha$/s)
})

test('pressing a counter fills the prompt with its action', async ($, on) => {
  mock.store(on)
  mock.env(on, { HOME: '/home/u' })
  mock.clock(on)
  on('ui.open', () => ({ value: undefined }) as never)
  on('command.register', () => ({ value: undefined }) as never)
  on('tool.register', () => ({ value: undefined }) as never)
  quietBottoms(on)
  on('session.start', ($, e) => ({ cwd: e.cwd }))
  let box = 'my draft'
  on('prompt.read', () => ({ value: { text: box, cursor: 0 } }) as never)
  on('prompt.fill', ($, e) => {
    box = e.text
    return { isFilled: true } as never
  })
  await $.session.start({ cwd: '/p', surface: 'terminal', isInteractive: true })

  const ui = await $.ui.mount({ plugin: 'cockpit', surface: 'terminal', component: 'Pane', requestId: 'cockpit', props: PANE_PROPS })
  await ui.press({ key: 'action-commit' })
  expect(box).toMatch(/^Commit the current changes.*\n\nMy notes: my draft$/s)
  await ui.unmount()
})

test('the ? button opens and closes the how-to', async ($, on) => {
  mock.store(on)
  const ui = await $.ui.mount({ plugin: 'cockpit', surface: 'terminal', component: 'Pane', requestId: 'cockpit', props: PANE_PROPS })
  expect(await ui.find({ text: '/cockpit linear <project>' })).toBe(undefined)
  await ui.press({ key: 'help' })
  expect(await ui.find({ text: '/cockpit linear <project>' })).toBeDefined()
  expect(await ui.find({ text: '/better-usage [5h|week|both|budget]' })).toBeDefined()
  expect(await ui.find({ text: '/spec migrate' })).toBe(undefined)
  await ui.press({ key: 'help' })
  expect(await ui.find({ text: '/cockpit linear <project>' })).toBe(undefined)
  await ui.unmount()
})

test('progress lines are read from the newest line back: tqdm, wget, x/y, custom regex', async () => {
  const tqdm = 'Downloading:  10%|#         | 100/1000 [00:05<00:45, 20.0it/s]\rDownloading:  45%|####5     | 450/1000 [00:22<00:27, 20.1it/s]'
  expect(parseProgress(tqdm)).toEqual({ percent: 45, count: '450/1000', eta: '00:27', rate: '20.1it/s' })
  const wget = 'Saving to: model.bin\n model.bin   63%[=======>     ]   2.5G  45.2MB/s    eta 30s\n'
  expect(parseProgress(wget)).toEqual({ percent: 63, eta: '30s', rate: '45.2MB/s' })
  expect(parseProgress('Epoch 3/10\nstep 450/1000 loss=0.31\nsaving checkpoint\n')).toEqual({ percent: 45, count: '450/1000' })
  expect(parseProgress('built on 2026/10/08, 12/3 shards')).toBe(null)
  expect(parseProgress('no numbers here')).toBe(null)
  expect(parseProgress('iter 7 of 20 (eta 1m 5s)', 'iter (?<done>\\d+) of (?<total>\\d+)')).toEqual({ percent: 35, count: '7/20' })
  expect(parseProgress('[####] 3 / 4', '(\\d+) / (\\d+)')).toEqual({ percent: 75, count: '3/4' })
  expect(bar(50, 10)).toBe('█████░░░░░')
  expect([duration(45000), duration(12 * 60000), duration(185 * 60000)]).toEqual(['45s', '12m', '3h 5m'])
})

test('a tracker follows its log, toasts when the process exits, and leaves after 10 minutes', async ($, on) => {
  mock.store(on)
  mock.env(on, { HOME: '/home/u' })
  const clock = mock.clock(on, { now: 1_000_000 })
  on('ui.open', () => ({ value: undefined }) as never)
  on('command.register', () => ({ value: undefined }) as never)
  on('tool.register', () => ({ value: undefined }) as never)
  quietBottoms(on)
  on('session.start', ($, e) => ({ cwd: e.cwd }))
  on('fs.exists', () => ({ value: false }) as never)
  let log = 'step 100/1000\n'
  let alive = true
  on('process.run', ($, e) => {
    const out = e.argv[0] === 'tail' ? log : ''
    const code = e.argv[0] === 'kill' ? (alive ? 0 : 1) : 0
    return { value: { exitCode: code, stdout: out, stderr: '', isStdoutTruncated: false, isStderrTruncated: false } } as never
  })
  const toasts: string[] = []
  on('ui.toast', ($, e) => {
    toasts.push(String((e as { text?: unknown }).text ?? ''))
    return { value: undefined } as never
  })
  await $.session.start({ cwd: '/p', surface: 'terminal', isInteractive: true })

  const ui = await $.ui.mount({ plugin: 'cockpit', surface: 'terminal', component: 'Pane', requestId: 'cockpit', props: PANE_PROPS })
  expect(await ui.find({ text: /PROGRESS/ })).toBe(undefined)

  const set = await $.tool.call({ tool: 'mcp__cockpit__progress', id: 'train', label: 'Train model', file: '/p/train.log', pid: 42 } as never)
  expect(String(set.result)).toContain('- train: Train model [running] 10%')
  const redraw = async () => {
    await ui.press({ key: 'help' })
    await ui.press({ key: 'help' })
  }
  await redraw()
  expect(await ui.find({ text: /PROGRESS 1 running/ })).toBeDefined()
  expect(await ui.find({ text: /10%/ })).toBeDefined()

  log += 'step 1000/1000\n'
  alive = false
  await clock.advance(5000)
  await redraw()
  expect(await ui.find({ text: /✓ Train model/ })).toBeDefined()
  expect(toasts).toContain('Train model: done')

  await clock.advance(11 * 60 * 1000)
  await redraw()
  expect(await ui.find({ text: /PROGRESS/ })).toBe(undefined)
  await ui.unmount()
})

test('a manual tracker takes done/total from Claude and can be removed', async ($, on) => {
  mock.store(on)
  mock.clock(on)
  const set = await $.tool.call({ tool: 'mcp__cockpit__progress', id: 'mig', label: 'Migrate rows', done: 3, total: 12, unit: 'tables' } as never)
  expect(String(set.result)).toContain('- mig: Migrate rows [running] 25% (3/12 tables')
  const listed = await $.tool.call({ tool: 'mcp__cockpit__progress', id: 'mig' } as never)
  expect(String(listed.result)).toContain('[running] 25%')
  const gone = await $.tool.call({ tool: 'mcp__cockpit__progress', id: 'mig', remove: true } as never)
  expect(String(gone.result)).toBe('No progress trackers.')
})

test('NOW describes calls, spots waits on the user, and settles after a turn', async () => {
  expect(describeCall('Bash', { command: 'npm test', description: 'Run the tests' })).toBe('Bash: Run the tests')
  expect(describeCall('Edit', { file_path: '/a/b/register.tsx' })).toBe('Edit register.tsx')
  expect(describeCall('mcp__cockpit__progress', {})).toBe('progress (cockpit)')
  expect(waitsOnUser('AskUserQuestion', { questions: [{ question: 'Which DB?' }] })).toBe('Waiting for your answer: Which DB?')
  expect(waitsOnUser('Read', { file_path: '/x' })).toBe(null)
  const s = { state: 'working' as const, gist: 'Fixing the build', step: 'thinking', turnId: 't' }
  expect(afterTurn(s, 'answer', false)).toEqual({ ...s, state: 'ready', step: '' })
  expect(afterTurn(s, 'answer', true).step).toBe('Interrupted')
  expect(afterTurn(s, 'error', false).state).toBe('blocked')
  expect(parseGist('"Adding a status dot to the sidebar."\n')).toBe('Adding a status dot to the sidebar')
  expect(parseGist('  \n')).toBe(null)
})

test('NOW goes green → orange with the gist and step → red on a permission ask → green', async ($, on) => {
  mock.store(on)
  mock.env(on, { HOME: '/home/u' })
  mock.clock(on)
  on('ui.open', () => ({ value: undefined }) as never)
  on('command.register', () => ({ value: undefined }) as never)
  on('tool.register', () => ({ value: undefined }) as never)
  quietBottoms(on)
  on('session.start', ($, e) => ({ cwd: e.cwd }))
  on('fs.exists', () => ({ value: false }) as never)
  on('ui.toast', () => ({ value: undefined }) as never)
  const asked: string[] = []
  on('model.complete', ($, e) => {
    asked.push(String(e.system))
    return {
      value: {
        isAnswered: true,
        text: 'Adding a status dot to the sidebar',
        usage: { input_tokens: 1, output_tokens: 1, cache_read_input_tokens: 0, cache_creation_input_tokens: 0 },
      },
    } as never
  })
  on('turn.start', ($, e) => ({ turnId: e.turnId }))
  on('turn.complete', () => ({ text: '' }))
  on('classic.PermissionRequest', () => ({}) as never)
  const during: Array<string | undefined> = []
  const mountPane = () => $.ui.mount({ plugin: 'cockpit', surface: 'terminal', component: 'Pane', requestId: 'cockpit', props: PANE_PROPS })
  on('tool.call', async () => {
    const ui = await mountPane()
    during.push((await ui.find({ text: 'Bash: Run the tests' })) ? 'step shown' : undefined)
    await ui.unmount()
    return { result: { stdout: '', stderr: '' }, text: '' }
  })
  await $.session.start({ cwd: '/p', surface: 'terminal', isInteractive: true })

  let ui = await mountPane()
  expect(await ui.find({ text: 'Ready' })).toBeDefined()
  await ui.unmount()

  await $.turn.start({ text: 'please bring back a live section with a small dot that shows what the agent is doing', turnId: 't1' })
  await $.tool.call({ tool: 'Bash', command: 'npm test', description: 'Run the tests' })
  expect(during).toEqual(['step shown'])
  ui = await mountPane()
  for (let i = 0; i < 50 && !(await ui.find({ text: 'Adding a status dot to the sidebar' })); i++) {
    await ui.press({ key: 'help' })
    await ui.press({ key: 'help' })
  }
  expect(await ui.find({ text: 'Working' })).toBeDefined()
  expect(await ui.find({ text: 'Adding a status dot to the sidebar' })).toBeDefined()
  expect(await ui.find({ text: 'thinking' })).toBeDefined()
  await ui.unmount()

  await $.classic.PermissionRequest({ tool_name: 'Bash', tool_input: { command: 'git push', description: 'Push to remote' } })
  ui = await mountPane()
  expect(await ui.find({ text: 'Blocked' })).toBeDefined()
  expect(await ui.find({ text: 'Needs your OK: Bash: Push to remote' })).toBeDefined()
  await ui.unmount()

  await $.turn.complete({ answer: 'Done.', durationMs: 1000, isAborted: false, turnId: 't1', reason: 'answer' })
  ui = await mountPane()
  expect(await ui.find({ text: 'Ready' })).toBeDefined()
  expect(await ui.find({ text: 'last: Adding a status dot to the sidebar' })).toBeDefined()
  await ui.unmount()

  // A side run after the reply (the Haiku questions check, a subagent) starts and ends with an
  // agentId; NOW stays Ready.
  await $.turn.start({ text: '', turnId: 'side', agentId: 'haiku-1' })
  await $.turn.complete({ answer: '', durationMs: 10, isAborted: false, turnId: 'side', reason: 'answer', agentId: 'haiku-1' })
  ui = await mountPane()
  expect(await ui.find({ text: 'Ready' })).toBeDefined()
  expect(await ui.find({ text: 'Working' })).toBeUndefined()
  await ui.unmount()
  // Two Haiku calls a turn: the gist, and the open-questions check of the reply (no digest any more).
  expect(asked).toHaveLength(2)
  expect(asked[0]).toContain('-ing phrase')
  expect(asked[1]).toContain('<open_questions>')
})

// ---- Linear ----

const PROJECTS = [
  { id: 'P-YAN-33', name: 'Claude Value Tracker', status: { name: 'Backlog', type: 'backlog' } },
  { id: 'P-YAN-7', name: 'Claude Value Tracker Mobile (iOS)', status: { name: 'Backlog', type: 'backlog' } },
  { id: 'P-YAN-12', name: 'ORCA', status: { name: 'Started', type: 'started' } },
]

const issue = (id: string, statusType: string, priority = 0, over: Partial<LinearIssue> = {}): LinearIssue => ({
  id,
  title: `Title of ${id}`,
  priority,
  status: statusType,
  statusType,
  labels: [],
  blocks: 0,
  kind: null,
  milestoneId: null,
  ...over,
})

test('a repo finds its Linear project: pinned id, exact name, containment, or none', async () => {
  const projects = parseProjects({ projects: [...PROJECTS, { id: 'x' }, 'junk'], hasNextPage: false })
  expect(projects.map(p => p.id)).toEqual(['P-YAN-33', 'P-YAN-7', 'P-YAN-12'])
  expect(normalizeName('Claude Value Tracker (old)')).toBe('claudevaluetracker')
  expect(basename('/home/u/code/claude-value-tracker/')).toBe('claude-value-tracker')
  // exact after normalizing, though a longer name contains it too
  expect(matchProject(projects, 'claude-value-tracker')?.id).toBe('P-YAN-33')
  // containment either way; the parenthesised part does not count
  expect(matchProject(projects, 'orca-frontend')?.id).toBe('P-YAN-12')
  expect(matchProject(projects, 'value-tracker-mobile')?.id).toBe('P-YAN-7')
  expect(matchProject(projects, 'value')?.id).toBe('P-YAN-7') // several contain it: the longest name wins
  // a pin by id or by name
  expect(matchProject(projects, 'p-yan-12')?.name).toBe('ORCA')
  expect(matchProject(projects, 'Claude Value Tracker Mobile')?.id).toBe('P-YAN-7')
  expect(matchProject(projects, 'dotfiles')).toBe(null)
  expect(matchProject(projects, '')).toBe(null)
})

test('issues are parsed defensively, closed ones dropped, then ordered by state and priority', async () => {
  const raw = {
    issues: [
      { id: 'YAN-520', title: 'Refresh the gauge fixture', priority: { value: 0, name: 'No priority' }, status: 'Backlog', statusType: 'backlog', url: 'u' },
      { id: 'YAN-1', title: 'Low backlog', priority: { value: 4, name: 'Low' }, status: 'Backlog', statusType: 'backlog', labels: ['manual', 'Improvement'] },
      { id: 'YAN-2', title: 'Done one', priority: { value: 1 }, status: 'Done', statusType: 'completed' },
      { id: 'YAN-3', title: 'In progress', priority: { value: 0 }, status: 'In Progress', statusType: 'started' },
      { id: 'YAN-4', title: 'Todo high', priority: { value: 2 }, status: 'Todo', statusType: 'unstarted' },
      { id: 'YAN-5', title: 'Todo none', priority: 0, status: 'Todo', statusType: 'unstarted' },
      { id: 'YAN-6', title: 'Canceled', status: 'Canceled', statusType: 'canceled' },
      { id: 'YAN-7', title: 'Dupe', status: 'Duplicate', statusType: 'duplicate' },
      { id: 'YAN-8', title: 'Triage', status: 'Triage', statusType: 'triage' },
      { title: 'no id' },
    ],
    hasNextPage: true,
    cursor: 'c2',
  }
  const parsed = parseIssues(mcpJson({ content: [{ type: 'text', text: JSON.stringify(raw) }], isError: false }))
  expect(parsed.hasNextPage).toBe(true)
  expect(parsed.cursor).toBe('c2')
  expect(parsed.issues[0]).toEqual({
    id: 'YAN-520',
    title: 'Refresh the gauge fixture',
    priority: 0,
    status: 'Backlog',
    statusType: 'backlog',
    url: 'u',
    labels: [],
    blocks: 0,
    kind: null,
    milestoneId: null,
  })
  expect(parsed.issues[1]?.labels).toEqual(['manual', 'Improvement'])
  expect(nextIssues(parsed.issues).map(i => i.id)).toEqual(['YAN-3', 'YAN-4', 'YAN-5', 'YAN-1', 'YAN-520', 'YAN-8'])
  expect(mcpJson({ content: [{ type: 'text', text: 'not json' }] })).toBe(null)
  expect(parseIssues(null)).toEqual({ issues: [], hasNextPage: false, cursor: null })
})

test('NEEDS YOU takes manual issues, then blockers: blocking others or urgent', async () => {
  expect(needsYou({ labels: ['Manual'], blocks: 2, priority: 1 })).toBe('manual')
  expect(needsYou({ labels: ['bug'], blocks: 1, priority: 0 })).toBe('blocker')
  expect(needsYou({ labels: [], blocks: 0, priority: 1 })).toBe('blocker')
  expect(needsYou({ labels: [], blocks: 0, priority: 2 })).toBe(null)
  expect(parseBlocks({ id: 'YAN-402', relations: { blocks: [{ id: 'YAN-9' }], blockedBy: [], relatedTo: [], duplicateOf: null } })).toBe(1)
  expect(parseBlocks({ id: 'YAN-402', relations: { blocks: [], blockedBy: [] } })).toBe(0)
  expect([parseBlocks(null), parseBlocks({ relations: 'x' })]).toEqual([0, 0])
})

test('issue ids typed in the session are kept newest first; each issue shows in one section only', async () => {
  expect(mentionedIds('Work on YAN-12: x, and YAN-3 then YAN-12 again; not yan-4 or YAN-')).toEqual(['YAN-12', 'YAN-3'])
  expect(addMentions(['YAN-3', 'YAN-1'], 'I did YAN-5 (Rotate key): verify it, also YAN-1')).toEqual(['YAN-5', 'YAN-1', 'YAN-3'])
  expect(addMentions(['YAN-3'], 'no ids here')).toEqual(['YAN-3'])

  const issues = [
    issue('YAN-1', 'started'),
    issue('YAN-2', 'backlog', 0, { kind: 'manual' }),
    issue('YAN-3', 'backlog'),
    issue('YAN-4', 'unstarted', 0, { kind: 'blocker' }),
    issue('YAN-5', 'unstarted'),
  ]
  const { working, needs, next } = splitIssues(issues, ['YAN-4', 'YAN-99'])
  expect(working.map(i => i.id)).toEqual(['YAN-4', 'YAN-1'])
  expect(needs.map(i => i.id)).toEqual(['YAN-2'])
  expect(next.map(i => i.id)).toEqual(['YAN-3', 'YAN-5'])
})

test('pressing an issue asks to work on it, or (a manual one) to verify it is done', async () => {
  const work = issue('YAN-5', 'unstarted')
  expect(issuePrompt(work, '')).toBe('Work on YAN-5: Title of YAN-5')
  expect(issuePrompt(work, 'draft')).toBe('\n\nWork on YAN-5: Title of YAN-5')
  expect(issuePrompt({ ...work, kind: 'manual' }, '')).toBe('I did YAN-5 (Title of YAN-5): verify it and mark it Done in Linear')
})

const LINEAR_ISSUES = [
  { id: 'YAN-1', title: 'Ship the view toggle', priority: { value: 2 }, status: 'In Progress', statusType: 'started', labels: [] },
  { id: 'YAN-2', title: 'Rotate the API key', priority: { value: 0 }, status: 'Backlog', statusType: 'backlog', labels: ['manual'] },
  { id: 'YAN-3', title: 'Refresh the gauge fixture', priority: { value: 0 }, status: 'Backlog', statusType: 'backlog', labels: [] },
  { id: 'YAN-4', title: 'Fix the parser', priority: { value: 3 }, status: 'Todo', statusType: 'unstarted', labels: [] },
  { id: 'YAN-5', title: 'Write the docs', priority: { value: 0 }, status: 'Todo', statusType: 'unstarted', labels: [] },
  { id: 'YAN-6', title: 'An old one', priority: { value: 0 }, status: 'Done', statusType: 'completed', labels: [] },
  { id: 'YAN-7', title: 'Hot fix the gauge', priority: { value: 1 }, status: 'Backlog', statusType: 'backlog', labels: [] },
]

/** A Linear server answering the verified shapes, and a prompt box; returns the calls and the box. */
function linearSession(on: On, issues: unknown[] = LINEAR_ISSUES, seed: Record<string, unknown> = {}, milestones: unknown[] | null = null) {
  // A store the test can read back (mock.store keeps its entries to itself).
  const store = new Map<string, unknown>(Object.entries(seed))
  on('store.get', ($, e) => ({ value: store.has(e.key) ? JSON.parse(JSON.stringify(store.get(e.key))) : undefined }) as never)
  on('store.set', ($, e) => {
    store.set(e.key, JSON.parse(JSON.stringify(e.value)))
    return { value: undefined } as never
  })
  on('store.delete', ($, e) => {
    store.delete(e.key)
    return { value: undefined } as never
  })
  mock.env(on, { HOME: '/home/u' })
  mock.clock(on, { now: 1_000_000 })
  on('ui.open', () => ({ value: undefined }) as never)
  on('command.register', () => ({ value: undefined }) as never)
  on('tool.register', () => ({ value: undefined }) as never)
  on('ui.toast', () => ({ value: undefined }) as never)
  on('session.start', ($, e) => ({ cwd: e.cwd }))
  on('turn.start', ($, e) => ({ turnId: e.turnId }))
  const calls: Array<{ server: string; tool: string; args: Record<string, unknown> }> = []
  const answer = (value: unknown) => ({ value: { content: [{ type: 'text', text: JSON.stringify(value) }], isError: false } }) as never
  on('mcp.call', ($, e) => {
    calls.push({ server: e.server, tool: e.tool, args: e.args })
    if (e.tool === 'list_projects') return answer({ projects: PROJECTS, hasNextPage: false })
    if (e.tool === 'list_issues') return answer({ issues, hasNextPage: false })
    if (e.tool === 'list_milestones' && milestones) return answer({ milestones })
    if (e.tool === 'get_issue') {
      if (e.args.id === 'YAN-5') return { value: { content: [{ type: 'text', text: 'boom' }], isError: true } } as never
      return answer({ id: e.args.id, relations: { blocks: e.args.id === 'YAN-4' ? [{ id: 'YAN-5' }] : [], blockedBy: [], relatedTo: [], duplicateOf: null } })
    }
    return { value: { content: [], isError: true } } as never
  })
  const box = { text: '' }
  on('prompt.read', () => ({ value: { text: box.text, cursor: 0 } }) as never)
  on('prompt.fill', ($, e) => {
    box.text = e.mode === 'append' ? box.text + e.text : e.text
    return { isFilled: true } as never
  })

  return { calls, box, store }
}

const CWD = '/home/u/code/claude-value-tracker'

async function waitFor(ui: { find: (q: never) => Promise<unknown>; press: (q: never) => Promise<unknown> }, text: RegExp) {
  for (let i = 0; i < 50 && !(await ui.find({ text } as never)); i++) {
    await ui.press({ key: 'help' } as never)
    await ui.press({ key: 'help' } as never)
  }
}

test('the Linear sections list the next issues, what needs you, and what is being worked on', async ($, on) => {
  const { calls, box, store } = linearSession(on)
  await $.session.start({ cwd: CWD, surface: 'terminal', isInteractive: true })
  await $.turn.start({ text: 'Have a look at YAN-3 first', turnId: 't1' })

  const ui = await $.ui.mount({ plugin: 'cockpit', surface: 'terminal', component: 'Pane', requestId: 'cockpit', props: PANE_PROPS })
  await waitFor(ui, /LINEAR · Claude Value Tracker · 6 open/)
  expect(await ui.find({ text: 'LINEAR · Claude Value Tracker · 6 open' })).toBeDefined()
  expect(calls[0]).toEqual({
    server: 'plugin:product-management:linear',
    tool: 'list_projects',
    args: { team: 'YAN', fields: ['id', 'name', 'status'], limit: 50 },
  })
  expect(calls.find(c => c.tool === 'list_issues')?.args).toEqual({
    project: 'P-YAN-33',
    limit: 50,
    fields: ['id', 'title', 'priority', 'status', 'statusType', 'url', 'labels', 'projectMilestone'],
  })
  expect(calls.filter(c => c.tool === 'get_issue').map(c => c.args.id).sort()).toEqual(['YAN-1', 'YAN-2', 'YAN-3', 'YAN-4', 'YAN-5', 'YAN-7'])

  // WORKING ON: the started one and the one typed this session
  expect(await ui.find({ text: 'WORKING ON 2' })).toBeDefined()
  expect(await ui.find({ text: 'active' })).toBeDefined()
  // NEEDS YOU: manual YAN-2, blocker YAN-4 (blocks YAN-5), urgent YAN-7
  expect(await ui.find({ text: 'NEEDS YOU 3' })).toBeDefined()
  expect(await ui.find({ key: 'needs-YAN-2' })).toBeDefined()
  expect(await ui.find({ key: 'needs-YAN-4' })).toBeDefined()
  expect(await ui.find({ key: 'needs-YAN-7' })).toBeDefined()
  // LINEAR next: only what is left, nothing twice
  expect(await ui.find({ key: 'issue-YAN-5' })).toBeDefined()
  for (const id of ['YAN-1', 'YAN-2', 'YAN-3', 'YAN-4', 'YAN-6', 'YAN-7']) expect(await ui.find({ key: `issue-${id}` })).toBe(undefined)
  expect(await ui.find({ key: 'needs-YAN-1' })).toBe(undefined)

  await ui.press({ key: 'issue-YAN-5' })
  expect(box.text).toBe('Work on YAN-5: Write the docs')
  await ui.press({ key: 'needs-YAN-2' })
  expect(box.text).toBe('Work on YAN-5: Write the docs\n\nI did YAN-2 (Rotate the API key): verify it and mark it Done in Linear')
  box.text = ''
  await ui.press({ key: 'needs-YAN-4' })
  expect(box.text).toBe('Work on YAN-4: Fix the parser')
  await ui.unmount()

  // The summary is cached for the next session's first drawing.
  expect((store.get(`linearcache:${CWD}`) as { project: { id: string } }).project.id).toBe('P-YAN-33')
})

test('the LINEAR section says when no project matches, no issue is open, or Linear failed', async ($, on) => {
  const { calls, store } = linearSession(on, [{ id: 'YAN-6', title: 'Old', status: 'Done', statusType: 'completed' }])
  await $.session.start({ cwd: '/home/u/code/dotfiles', surface: 'terminal', isInteractive: true })
  const ui = await $.ui.mount({ plugin: 'cockpit', surface: 'terminal', component: 'Pane', requestId: 'cockpit', props: PANE_PROPS })
  await waitFor(ui, /no Linear project for dotfiles/)
  expect(await ui.find({ text: 'no Linear project for dotfiles · /cockpit linear <project>' })).toBeDefined()

  const pinned = await $.command.run({ command: 'cockpit', args: 'linear P-YAN-12' } as never)
  expect(pinned.text).toBe('Cockpit Linear project: ORCA (P-YAN-12), 0 open issues.')
  expect(store.get('linear:/home/u/code/dotfiles')).toBe('P-YAN-12')
  expect(calls.filter(c => c.tool === 'list_issues').at(-1)?.args.project).toBe('P-YAN-12')
  await ui.press({ key: 'help' })
  await ui.press({ key: 'help' })
  expect(await ui.find({ text: 'LINEAR · ORCA · 0 open' })).toBeDefined()
  expect(await ui.find({ text: 'no open issues' })).toBeDefined()

  const unpinned = await $.command.run({ command: 'cockpit', args: 'linear' } as never)
  expect(unpinned.text).toBe('No Linear project in team YAN matches dotfiles.')
  expect(store.has('linear:/home/u/code/dotfiles')).toBe(false)
  await ui.unmount()
})

test('a Linear failure shows its short error in the section', async ($, on) => {
  mock.store(on)
  mock.env(on, { HOME: '/home/u' })
  mock.clock(on)
  on('ui.open', () => ({ value: undefined }) as never)
  on('command.register', () => ({ value: undefined }) as never)
  on('tool.register', () => ({ value: undefined }) as never)
  quietBottoms(on)
  on('session.start', ($, e) => ({ cwd: e.cwd }))
  await $.session.start({ cwd: CWD, surface: 'terminal', isInteractive: true })
  const ui = await $.ui.mount({ plugin: 'cockpit', surface: 'terminal', component: 'Pane', requestId: 'cockpit', props: PANE_PROPS })
  await waitFor(ui, /Linear is not connected/)
  expect(await ui.find({ text: 'Linear is not connected' })).toBeDefined()
  expect(await ui.find({ text: /NEEDS YOU/ })).toBe(undefined)
  expect(await ui.find({ text: /WORKING ON/ })).toBe(undefined)
  await ui.unmount()
})

test('the toggle switches between the usage and the tasks view, and the choice is kept', async ($, on) => {
  const { store } = linearSession(on)
  const runs: string[][] = []
  on('process.run', ($, e) => {
    runs.push([...e.argv])
    return { value: { exitCode: 1, stdout: '', stderr: 'no tracker here', isStdoutTruncated: false, isStderrTruncated: false } } as never
  })
  await $.session.start({ cwd: CWD, surface: 'terminal', isInteractive: true })

  for (const surface of ['terminal', 'desktop'] as const) {
    const ui = await $.ui.mount({ plugin: 'cockpit', surface, component: 'Pane', requestId: 'cockpit', props: PANE_PROPS })
    await waitFor(ui, /LINEAR · Claude Value Tracker/)
    // the toggle shows the view a press switches to: the chart, two rows
    expect((await ui.find({ key: 'mode-toggle' }))?.text).toBe('⡇⢀⠀⡠⠊\n⣗⣁⣑⣀⣀')
    expect(await ui.find({ key: 'refresh' })).toBe(undefined)

    await ui.press({ key: 'mode-toggle' })
    expect(store.get('mode')).toBe('usage')
    expect(runs.some(r => r.includes('forecast'))).toBe(true)
    expect(await ui.find({ key: 'refresh' })).toBeDefined()
    expect(await ui.find({ key: 'view' })).toBeDefined()
    expect(await ui.find({ key: 'ghosts' })).toBeDefined()
    expect(await ui.find({ text: /cltrack forecast exited 1: no tracker here/ })).toBeDefined()
    expect(await ui.find({ text: 'Ready' })).toBeDefined()
    expect(await ui.find({ text: /LINEAR/ })).toBe(undefined)
    expect(await ui.find({ text: /NEEDS YOU/ })).toBe(undefined)
    expect(await ui.find({ key: 'help' })).toBe(undefined)

    expect((await ui.find({ key: 'mode-toggle' }))?.text).toBe('⡖⡚⣛⣓⢲\n⣇⣂⣒⣒⣸')
    await ui.press({ key: 'mode-toggle' })
    expect(store.get('mode')).toBe('tasks')
    expect(await ui.find({ key: 'refresh' })).toBe(undefined)
    expect(await ui.find({ text: /LINEAR · Claude Value Tracker/ })).toBeDefined()
    await ui.unmount()
  }

  const ran = await $.command.run({ command: 'cockpit', args: 'usage' } as never)
  expect(ran.text).toBe('Cockpit: usage view.')
  expect(store.get('mode')).toBe('usage')
})

test('a usage view chosen earlier comes back at session start', async ($, on) => {
  linearSession(on, LINEAR_ISSUES, { mode: 'usage' })
  on('process.run', () => ({ value: { exitCode: 1, stdout: '', stderr: '', isStdoutTruncated: false, isStderrTruncated: false } }) as never)
  await $.session.start({ cwd: CWD, surface: 'terminal', isInteractive: true })
  const ui = await $.ui.mount({ plugin: 'cockpit', surface: 'terminal', component: 'Pane', requestId: 'cockpit', props: PANE_PROPS })
  expect(await ui.find({ key: 'refresh' })).toBeDefined()
  await ui.unmount()
})

// ---- Tags in replies ----

/** A session's bottoms for the tags and lint tests: store, clock, prompt box, clipboard, toasts. */
function tagSession(on: On, now = 1_000_000_000, seed: Record<string, unknown> = {}) {
  mock.store(on, seed)
  mock.env(on, { HOME: '/home/u' })
  const clock = mock.clock(on, { now })
  on('ui.open', () => ({ value: undefined }) as never)
  const registered: string[] = []
  on('command.register', ($, e) => {
    registered.push(e.name)
    return { value: { command: e.name } } as never
  })
  on('tool.register', () => ({ value: undefined }) as never)
  quietBottoms(on)
  on('session.start', ($, e) => ({ cwd: e.cwd }))
  on('turn.start', ($, e) => ({ turnId: e.turnId }))
  on('turn.complete', () => ({ text: '' }))
  const toasts: string[] = []
  on('ui.toast', ($, e) => {
    toasts.push(String((e as { text?: unknown }).text ?? ''))
    return { value: undefined } as never
  })
  const box = { text: '' }
  on('prompt.read', () => ({ value: { text: box.text, cursor: 0 } }) as never)
  on('prompt.fill', ($, e) => {
    box.text = e.mode === 'append' ? box.text + e.text : e.text
    return { isFilled: true } as never
  })
  const copied: Array<{ text: string; surface?: string }> = []
  on('ui.copy', ($, e) => {
    copied.push({ text: e.text, surface: e.surface })
    return { value: { isCopied: true } } as never
  })

  return { box, copied, toasts, clock, registered }
}

const TAGGED = 'Run <copy>npm test</copy> first. Ship it?\n<reply>Yes, ship it</reply> <reply>No, wait</reply>'

test('the system prompt gains one fixed section asking for the tags, where something draws them', async ($, on) => {
  on('prompt.compose', () => ({ sections: [{ id: 'intro', text: 'You are Claude.', scope: 'shared' }] }) as never)
  const facts = { model: 'm', promptModel: 'm', tools: [], outputStyle: null }
  const shown = await $.prompt.compose({ ...facts, surfaces: ['terminal'], traits: [] })
  expect(shown.sections.map(s => s.id)).toEqual(['intro', 'cockpit:tags'])
  const section = shown.sections[1]
  expect(section?.scope).toBe('session')
  expect(section?.text).toContain('<copy>')
  expect(section?.text).toContain('<reply>')
  // the same text every time: the prompt cache holds
  const again = await $.prompt.compose({ ...facts, surfaces: ['terminal'], traits: [] })
  expect(again.sections[1]?.text).toBe(section?.text)
  const headless = await $.prompt.compose({ ...facts, surfaces: [], traits: ['print'] })
  expect(headless.sections.map(s => s.id)).toEqual(['intro'])
})

test('a reply without tags draws as the engine draws it; one with tags as Markdown and buttons that mark their press', async ($, on) => {
  const { box, copied, toasts } = tagSession(on)
  const mountMessage = (text: string, surface: 'terminal' | 'desktop' = 'terminal') =>
    $.ui.mount({ plugin: 'cockpit', surface, component: 'AssistantMessage', requestId: 'm1', props: { text, isFirstOfReply: true } } as never)

  const plain = await mountMessage('No tags here.')
  expect(await plain.find({ type: 'Markdown' } as never)).toBe(undefined)
  await plain.unmount()

  for (const surface of ['terminal', 'desktop'] as const) {
    const ui = await mountMessage(TAGGED, surface)
    const md = await ui.find({ type: 'Markdown' } as never)
    expect(String(md?.props.text)).toBe('Run `npm test` first. Ship it?')
    expect(String(md?.props.text)).not.toContain('<reply>')
    // no links: a terminal without hyperlinks would print their URLs and keep the click
    expect(String(md?.props.text)).not.toContain('cockpit.invalid')
    expect(await ui.find({ key: 'cockpit-tag-1' } as never)).toBeDefined()
    expect(await ui.find({ text: '⧉ copy: npm test' })).toBeDefined()
    expect(await ui.find({ text: '↩ Yes, ship it' })).toBeDefined()
    if (surface === 'terminal') expect(await ui.find({ text: '⏺' })).toBeDefined()
    await ui.unmount()
  }

  const ui = await mountMessage(TAGGED)
  await ui.press({ key: 'cockpit-tag-1' })
  expect(copied).toEqual([{ text: 'npm test', surface: 'terminal' }])
  expect(toasts).toContain('✓ Copied: npm test')
  // the button redraws as done
  expect(await ui.find({ text: '✓ copied: npm test' })).toBeDefined()
  await ui.press({ key: 'cockpit-tag-2' })
  expect(box.text).toBe('Yes, ship it')
  expect(toasts.at(-1)).toMatch(/^✓ In the prompt/)
  expect(await ui.find({ text: '✓ Yes, ship it · in prompt' })).toBeDefined()
  expect(await ui.find({ text: '↩ No, wait' })).toBeDefined()
  await ui.press({ key: 'cockpit-tag-3' })
  expect(box.text).toBe('Yes, ship it\nNo, wait')
  await ui.unmount()
})

test('REPLIES and COPY list the last reply\'s tags; a press fills the prompt or copies; the next request clears them', async ($, on) => {
  const { box, copied } = tagSession(on)
  await $.session.start({ cwd: '/p', surface: 'terminal', isInteractive: true })
  await $.turn.complete({ answer: TAGGED, durationMs: 1000, isAborted: false, turnId: 't1', reason: 'answer' })

  const ui = await $.ui.mount({ plugin: 'cockpit', surface: 'terminal', component: 'Pane', requestId: 'cockpit', props: PANE_PROPS })
  expect(await ui.find({ text: 'REPLIES 2' })).toBeDefined()
  expect(await ui.find({ text: 'COPY 1' })).toBeDefined()
  const checksBefore = (await ui.findAll({ type: 'Text', text: '✓' } as never)).length
  const arrowsBefore = (await ui.findAll({ type: 'Text', text: '↩' } as never)).length
  await ui.press({ key: 'reply-1' })
  expect(box.text).toBe('No, wait')
  await ui.press({ key: 'copy-0' })
  expect(copied.map(c => c.text)).toEqual(['npm test'])
  // Both pressed rows show a green ✓ in place of their icon; the other reply keeps its ↩.
  expect(await ui.findAll({ type: 'Text', text: '✓' } as never)).toHaveLength(checksBefore + 2)
  expect(await ui.findAll({ type: 'Text', text: '↩' } as never)).toHaveLength(arrowsBefore - 1)
  await ui.unmount()

  await $.turn.start({ text: 'No, wait', turnId: 't2' })
  const after = await $.ui.mount({ plugin: 'cockpit', surface: 'terminal', component: 'Pane', requestId: 'cockpit', props: PANE_PROPS })
  expect(await after.find({ text: /REPLIES/ })).toBe(undefined)
  expect(await after.find({ text: /COPY/ })).toBe(undefined)
  await after.unmount()
})

/** A bottom that lists the session's commands. */
function commandList(on: On, listed: Array<{ name: string; plugin?: string }>) {
  on('command.list', () => ({ value: listed.map(c => ({ description: '', source: 'plugin', ...c })) }) as never)
}

test('/sidebar answers as /cockpit once the start is over, when no other plugin has it', async ($, on) => {
  const { clock, registered } = tagSession(on)
  commandList(on, [])
  await $.session.start({ cwd: '/p', surface: 'terminal', isInteractive: true })
  expect(registered).toEqual(['cockpit', 'better-usage'])
  await clock.advance(2_000)
  expect(registered).toContain('sidebar')
  expect((await $.command.run({ command: 'cockpit', args: '' } as never)).text).toBe('Cockpit opened.')
  expect((await $.command.run({ command: 'sidebar', args: 'tasks' } as never)).text).toBe('Cockpit: tasks view.')
})

test('/sidebar is left to the old sidebar mod while it is loaded', async ($, on) => {
  const { clock, registered } = tagSession(on)
  commandList(on, [{ name: 'sidebar', plugin: 'sidebar' }])
  // the old mod's own answer, beneath the plugins
  on('command.run', { command: 'sidebar' } as never, () => ({ text: 'old sidebar' }) as never)
  await $.session.start({ cwd: '/p', surface: 'terminal', isInteractive: true })
  await clock.advance(2_000)
  expect(registered).toEqual(['cockpit', 'better-usage'])
  // its runs pass on beneath the cockpit
  expect((await $.command.run({ command: 'sidebar', args: '' } as never)).text).toBe('old sidebar')
})

test('a slash command does not leave NOW on working', async ($, on) => {
  tagSession(on)
  await $.session.start({ cwd: '/p', surface: 'terminal', isInteractive: true })
  await $.turn.start({ text: '/cockpit tasks', turnId: 't1' })
  await $.command.run({ command: 'cockpit', args: 'tasks' } as never)
  const ui = await $.ui.mount({ plugin: 'cockpit', surface: 'terminal', component: 'Pane', requestId: 'cockpit', props: PANE_PROPS })
  expect(await ui.find({ text: 'Ready' })).toBeDefined()
  expect(await ui.find({ text: 'Working' })).toBe(undefined)
  expect(await ui.find({ text: 'thinking' })).toBe(undefined)
  await ui.unmount()
})

// ---- The turn-end lint of PROGRESS ----

const NOW = 1_000_000_000
const MIN = 60_000

const tracker = (over: Partial<Tracker> = {}): Tracker => ({
  id: 't',
  label: 'Train',
  state: 'running',
  startedAt: NOW - 30 * MIN,
  changedAt: NOW - 1000,
  checkedAt: NOW - 1000,
  ...over,
})

test('the lint names each way a tracker goes stale or frozen', async () => {
  const kinds = (t: Tracker, info = {}) => lintTrackers([t], NOW, info).map(f => f.kind)
  expect(kinds(tracker({ file: '/p/log' }), { logMtime: { t: NOW - 1000 } })).toEqual([])
  expect(kinds(tracker({ checkedAt: NOW - 3 * POLL_MS }))).toEqual(['frozen-poll'])
  // the look before the turn-end poll counts, not the poll's own
  expect(kinds(tracker(), { lastChecked: { t: NOW - 4 * POLL_MS } })).toEqual(['frozen-poll'])
  expect(kinds(tracker({ pid: 42, changedAt: NOW - 60 * MIN }), { alive: { t: false } })).toEqual(['dead-process'])
  expect(kinds(tracker({ file: '/p/log' }), { logMtime: { t: NOW - 11 * MIN } })).toEqual(['stale-log'])
  expect(lintTrackers([tracker({ file: '/p/log' })], NOW, { logMtime: { t: null } })[0]?.text).toBe('log /p/log is missing')
  expect(kinds(tracker({ pid: 42, changedAt: NOW - STALL_MS }), { alive: { t: true } })).toEqual(['stalled'])
  expect(kinds(tracker({ changedAt: NOW - 16 * MIN, updatedAt: NOW - 16 * MIN }))).toEqual(['unattended'])
  expect(kinds(tracker({ changedAt: NOW - 16 * MIN, updatedAt: NOW - MIN }))).toEqual([])
  expect(kinds(tracker({ state: 'done', endedAt: NOW - KEEP_MS }))).toEqual(['lingering'])
  expect(kinds(tracker({ state: 'done', endedAt: NOW - MIN }))).toEqual([])
  expect(lintTrackers([tracker({ file: '/p/log' })], NOW, { logMtime: { t: NOW - 11 * MIN } })[0]).toEqual({
    id: 't',
    label: 'Train',
    kind: 'stale-log',
    text: 'log not written for 11m',
    isFixed: false,
  })
})

/** Bottoms for a lint at turn end: a log of a given age, a process that lives or dies, the rows told to Claude. */
function lintSession(on: On, logAge: number, liveness: () => boolean = () => true, seed: Record<string, unknown> = {}) {
  const s = tagSession(on, NOW, seed)
  on('fs.stat', () => ({ value: { kind: 'file', size: 1, mtimeMs: NOW - logAge, isLink: false } }) as never)
  on('process.run', ($, e) => {
    const out = e.argv[0] === 'tail' ? 'step 5/10\n' : ''
    const code = e.argv[0] === 'kill' ? (liveness() ? 0 : 1) : 0
    return { value: { exitCode: code, stdout: out, stderr: '', isStdoutTruncated: false, isStderrTruncated: false } } as never
  })
  const rows = mock.session(on)

  return { ...s, rows }
}

const turnLine = ($: Parameters<TestBody>[0], requestId: string) =>
  $.ui.mount({ plugin: 'cockpit', surface: 'terminal', component: 'TurnDuration', requestId, props: { word: 'Baked', durationMs: 3000 } } as never)

const finishTurn = ($: Parameters<TestBody>[0], turnId: string) =>
  $.turn.complete({ answer: 'Done.', durationMs: 1000, isAborted: false, turnId, reason: 'answer' })

test('a turn with no trackers leaves its last line as the engine draws it', async ($, on) => {
  lintSession(on, 0)
  await $.session.start({ cwd: '/p', surface: 'terminal', isInteractive: true })
  await finishTurn($, 't1')
  const ui = await turnLine($, 'row-1')
  expect(await ui.find({ text: /progress/ })).toBe(undefined)
  await ui.unmount()
})

test('a healthy tracker reads as fresh under the turn\'s last line', async ($, on) => {
  lintSession(on, 1000)
  await $.session.start({ cwd: '/p', surface: 'terminal', isInteractive: true })
  await $.tool.call({ tool: 'mcp__cockpit__progress', id: 'train', label: 'Train model', file: '/p/train.log', pid: 42 } as never)
  await finishTurn($, 't1')
  const ui = await turnLine($, 'row-1')
  expect(await ui.find({ text: 'progress ✓ 1 running, all fresh' })).toBeDefined()
  await ui.unmount()
})

test('stale trackers are flagged under the line, in the PROGRESS header, and told to Claude once', async ($, on) => {
  const { rows, clock } = lintSession(on, 20 * MIN)
  await $.session.start({ cwd: '/p', surface: 'terminal', isInteractive: true })
  await $.tool.call({ tool: 'mcp__cockpit__progress', id: 'train', label: 'Train model', file: '/p/train.log', pid: 42 } as never)
  await clock.advance(6 * MIN)
  await finishTurn($, 't1')

  const line = await turnLine($, 'row-1')
  expect(await line.find({ text: 'progress ⚠ Train model: log not written for 26m' })).toBeDefined()
  expect(await line.find({ text: 'progress ⚠ Train model: no change for 6m' })).toBeDefined()
  await line.unmount()

  const pane = await $.ui.mount({ plugin: 'cockpit', surface: 'terminal', component: 'Pane', requestId: 'cockpit', props: PANE_PROPS })
  expect(await pane.find({ text: 'PROGRESS 1 running ⚠ 2' })).toBeDefined()
  await pane.unmount()

  const told = () => rows.appended().filter(r => JSON.stringify(r).includes('Progress trackers need a look'))
  expect(told()).toHaveLength(1)
  expect(JSON.stringify(told()[0])).toContain('train (Train model): log not written for 26m [stale-log]')
  await finishTurn($, 't2')
  expect(told()).toHaveLength(1)
  // and the progress tool's answer carries it while it lasts
  const listed = await $.tool.call({ tool: 'mcp__cockpit__progress', id: 'train' } as never)
  expect(String(listed.result)).toContain('Progress trackers need a look')
})

test('the lint mends what it can: a stopped poll and a dead process', async ($, on) => {
  // Alive through the polls while the clock runs on; at the turn's end the poll still sees it, the lint's own look does not.
  let kills = -Infinity
  const { clock } = lintSession(on, 1000, () => ++kills <= 1)
  await $.session.start({ cwd: '/p', surface: 'terminal', isInteractive: true })
  await $.tool.call({ tool: 'mcp__cockpit__progress', id: 'train', label: 'Train model', pid: 42 } as never)
  await clock.advance(2 * MIN)
  kills = 0
  await finishTurn($, 't1')

  const line = await turnLine($, 'row-1')
  expect(await line.find({ text: /^progress ⚠ Train model: process 42 is gone · fixed$/ })).toBeDefined()
  await line.unmount()
  const listed = await $.tool.call({ tool: 'mcp__cockpit__progress' } as never)
  expect(String(listed.result)).toContain('- train: Train model [ended]')
})

test('the lint restarts a poll that stopped, and prunes a finished tracker past its time', async ($, on) => {
  // As a reload might leave them: a running tracker not looked at for 10 minutes, a finished one past its time.
  lintSession(on, 1000, () => true, {
    'progress:/p': [
      tracker({ id: 'train', label: 'Train model', file: '/p/train.log', checkedAt: NOW - 10 * MIN }),
      tracker({ id: 'old', label: 'Old job', state: 'done', percent: 100, endedAt: NOW - KEEP_MS - MIN }),
    ],
  })
  await $.session.start({ cwd: '/p', surface: 'terminal', isInteractive: true })
  await finishTurn($, 't1')
  const line = await turnLine($, 'row-1')
  expect(await line.find({ text: 'progress ⚠ Train model: not looked at for 10m · fixed' })).toBeDefined()
  await line.unmount()
  const listed = String((await $.tool.call({ tool: 'mcp__cockpit__progress' } as never)).result)
  expect(listed).toContain('- train: Train model [running]')
  expect(listed).not.toContain('Old job')
})

test('a finished tracker past its time, with nothing running to poll, is pruned by the lint', async ($, on) => {
  lintSession(on, 1000, () => true, {
    'progress:/p': [tracker({ id: 'old', label: 'Old job', state: 'done', percent: 100, endedAt: NOW - KEEP_MS - MIN })],
  })
  await $.session.start({ cwd: '/p', surface: 'terminal', isInteractive: true })
  await finishTurn($, 't1')
  const line = await turnLine($, 'row-1')
  expect(await line.find({ text: 'progress ⚠ Old job: finished 11m ago, still listed · fixed' })).toBeDefined()
  await line.unmount()
  expect(String((await $.tool.call({ tool: 'mcp__cockpit__progress' } as never)).result)).toBe('No progress trackers.')
})

test('each turn\'s last line keeps its own lint', async ($, on) => {
  const { clock } = lintSession(on, 1000)
  await $.session.start({ cwd: '/p', surface: 'terminal', isInteractive: true })
  await $.tool.call({ tool: 'mcp__cockpit__progress', id: 'train', label: 'Train model', file: '/p/train.log' } as never)
  await finishTurn($, 't1')
  const first = await turnLine($, 'row-1')
  expect(await first.find({ text: 'progress ✓ 1 running, all fresh' })).toBeDefined()
  await first.unmount()
  await clock.advance(6 * MIN)
  await finishTurn($, 't2')
  const second = await turnLine($, 'row-2')
  expect(await second.find({ text: /progress ⚠ Train model: no change/ })).toBeDefined()
  await second.unmount()
  const again = await turnLine($, 'row-1')
  expect(await again.find({ text: 'progress ✓ 1 running, all fresh' })).toBeDefined()
  await again.unmount()
})

// ---- Milestones in LINEAR ----

const ms = (id: string, name: string, progress: number | null = 0, targetDate: string | null = null) => ({ id, name, progress, targetDate })

test('milestones sort by their leading number, else by target date, else as returned', async () => {
  const parsed = parseMilestones({
    milestones: [
      { id: 'a', name: 'Phase 5: Expenses, EÜR and go-live (MVP)', description: '…', targetDate: null, progress: '86%' },
      { id: 'b', name: 'Phase 0: Setup', targetDate: null, progress: '100%' },
      { id: 'c', name: 'Phase 10: Later', targetDate: null, progress: 0 },
      { name: 'no id' },
    ],
  })
  expect(parsed).toEqual([ms('a', 'Phase 5: Expenses, EÜR and go-live (MVP)', 86), ms('b', 'Phase 0: Setup', 100), ms('c', 'Phase 10: Later', 0)])
  expect(sortMilestones(parsed).map(m => m.id)).toEqual(['b', 'a', 'c'])
  expect([milestoneNumber('M3: Beta'), milestoneNumber('3: Beta'), milestoneNumber('Beta 2'), milestoneNumber('Launch')]).toEqual([3, 3, null, null])
  expect(sortMilestones([ms('x', 'Beta', 0, '2026-12-01'), ms('y', 'Alpha', 0, '2026-11-01')]).map(m => m.id)).toEqual(['y', 'x'])
  expect(sortMilestones([ms('x', 'Beta', 0, '2026-12-01'), ms('y', 'Alpha'), ms('z', 'Phase 1')]).map(m => m.id)).toEqual(['x', 'y', 'z'])
  expect(parseMilestones({ milestones: [] })).toEqual([])
})

test('the current milestone is the first unfinished one with open issues; views filter the issues', async () => {
  const milestones = [ms('m0', 'Phase 0', 100), ms('m1', 'Phase 1', 50), ms('m2', 'Phase 2', 0)]
  const issues = [
    issue('YAN-1', 'backlog', 0, { milestoneId: 'm0' }),
    issue('YAN-2', 'backlog', 0, { milestoneId: 'm2' }),
    issue('YAN-3', 'backlog'),
    issue('YAN-4', 'backlog', 0, { milestoneId: 'gone' }),
  ]
  // m0 is done and m1 has nothing open: m2 is current
  expect(currentMilestone(milestones, issues)).toBe('m2')
  expect(currentMilestone(milestones, [issue('YAN-3', 'backlog')])).toBe(ALL_MILESTONES)
  expect(milestoneViews(milestones, issues).map(v => v.name)).toEqual(['Phase 0', 'Phase 1', 'Phase 2', 'No milestone', 'All'])
  expect(milestoneViews(milestones, [issues[0] as LinearIssue]).map(v => v.key)).toEqual(['m0', 'm1', 'm2', 'all'])
  expect(milestoneViews([], issues)).toEqual([])
  expect(issuesInView(issues, 'm2', milestones).map(i => i.id)).toEqual(['YAN-2'])
  expect(issuesInView(issues, NO_MILESTONE, milestones).map(i => i.id)).toEqual(['YAN-3', 'YAN-4'])
  expect(issuesInView(issues, ALL_MILESTONES, milestones)).toHaveLength(4)
})

test('‹ › step LINEAR through the milestones and ⟲ goes back to the current one', async ($, on) => {
  const issues = [
    { id: 'YAN-11', title: 'Old setup step', priority: { value: 0 }, status: 'Backlog', statusType: 'backlog', labels: [], projectMilestone: { id: 'm0', name: 'Phase 0: Setup' } },
    { id: 'YAN-12', title: 'Book expenses', priority: { value: 0 }, status: 'Backlog', statusType: 'backlog', labels: [], projectMilestone: { id: 'm5', name: 'Phase 5: Expenses' } },
    { id: 'YAN-13', title: 'File the EÜR', priority: { value: 0 }, status: 'Todo', statusType: 'unstarted', labels: [], projectMilestone: 'Phase 5: Expenses' },
    { id: 'YAN-14', title: 'Loose end', priority: { value: 0 }, status: 'Backlog', statusType: 'backlog', labels: [], projectMilestone: null },
  ]
  const milestones = [
    { id: 'm5', name: 'Phase 5: Expenses', targetDate: null, progress: '40%' },
    { id: 'm0', name: 'Phase 0: Setup', targetDate: null, progress: '100%' },
  ]
  const { calls, store } = linearSession(on, issues, {}, milestones)
  await $.session.start({ cwd: CWD, surface: 'terminal', isInteractive: true })
  const ui = await $.ui.mount({ plugin: 'cockpit', surface: 'terminal', component: 'Pane', requestId: 'cockpit', props: PANE_PROPS })
  await waitFor(ui, /LINEAR · Claude Value Tracker/)
  expect(calls.find(c => c.tool === 'list_milestones')?.args).toEqual({ project: 'P-YAN-33' })

  // Phase 0 is done: Phase 5 is current, its issues alone listed (by id, and by name)
  expect(await ui.find({ text: 'LINEAR · Claude Value Tracker · 2 open · 4 in project' })).toBeDefined()
  expect(await ui.find({ text: 'Phase 5: Expenses' })).toBeDefined()
  expect(await ui.find({ text: '40%' })).toBeDefined()
  expect(await ui.find({ key: 'issue-YAN-12' })).toBeDefined()
  expect(await ui.find({ key: 'issue-YAN-13' })).toBeDefined()
  expect(await ui.find({ key: 'issue-YAN-14' })).toBe(undefined)
  expect(await ui.find({ key: 'ms-now' })).toBe(undefined)

  await ui.press({ key: 'ms-prev' })
  expect(await ui.find({ text: 'Phase 0: Setup' })).toBeDefined()
  expect(await ui.find({ key: 'issue-YAN-11' })).toBeDefined()
  expect(await ui.find({ key: 'issue-YAN-12' })).toBe(undefined)
  expect(await ui.find({ key: 'ms-prev' })).toBe(undefined)
  expect(store.get(`linearview:${CWD}`)).toBe('m0')

  await ui.press({ key: 'ms-next' })
  await ui.press({ key: 'ms-next' })
  expect(await ui.find({ text: 'No milestone' })).toBeDefined()
  expect(await ui.find({ key: 'issue-YAN-14' })).toBeDefined()
  await ui.press({ key: 'ms-next' })
  expect(await ui.find({ text: 'LINEAR · Claude Value Tracker · 4 open' })).toBeDefined()
  expect(await ui.find({ key: 'ms-next' })).toBe(undefined)

  await ui.press({ key: 'ms-now' })
  expect(await ui.find({ text: 'Phase 5: Expenses' })).toBeDefined()
  expect(store.has(`linearview:${CWD}`)).toBe(false)
  await ui.unmount()
})

test('a project without milestones shows no switcher', async ($, on) => {
  linearSession(on, LINEAR_ISSUES, {}, [])
  await $.session.start({ cwd: CWD, surface: 'terminal', isInteractive: true })
  const ui = await $.ui.mount({ plugin: 'cockpit', surface: 'terminal', component: 'Pane', requestId: 'cockpit', props: PANE_PROPS })
  await waitFor(ui, /LINEAR · Claude Value Tracker · 6 open/)
  expect(await ui.find({ text: 'LINEAR · Claude Value Tracker · 6 open' })).toBeDefined()
  for (const key of ['ms-prev', 'ms-next', 'ms-now']) expect(await ui.find({ key })).toBe(undefined)
  await ui.unmount()
})

// ---- Open questions ----

test('the questions check is asked with the open ones labelled, and its answer is validated', async () => {
  const open = [
    { id: 'a', text: 'Which name should the repo get?', askedAt: 1 },
    { id: 'b', text: 'Keep the old sidebar alias?', askedAt: 2 },
  ]
  const prompt = questionsPrompt(open, ['call it cockpit'], 'Renamed it.')
  expect(prompt).toContain('Q1: Which name should the repo get?\nQ2: Keep the old sidebar alias?')
  expect(prompt).toContain('<user_messages>\ncall it cockpit\n</user_messages>')
  expect(prompt).toContain('<reply>\nRenamed it.\n</reply>')

  expect(parseQuestions('Sure: {"answered":["q1","Q1","x",3],"new":["  Which  port? ","which port?!", 7, ""]}')).toEqual({
    answered: ['Q1'],
    new: ['Which port?'],
  })
  expect(parseQuestions(`{"answered":[],"new":["${'x'.repeat(200)}"]}`)?.new[0]).toHaveLength(120)
  expect([parseQuestions('no json'), parseQuestions('[1,2]'), parseQuestions('{bad json}')]).toEqual([null, null, null])
})

test('answered questions go by the labels as sent; new ones join ahead, deduplicated, capped, and age out', async () => {
  const sent = [
    { id: 'a', text: 'Which name should the repo get?', askedAt: 1 },
    { id: 'b', text: 'Keep the old sidebar alias?', askedAt: 2 },
  ]
  const { answered, kept } = splitAnswered(sent, ['Q2', 'Q9'])
  expect(answered.map(q => q.id)).toEqual(['b'])
  expect(kept.map(q => q.id)).toEqual(['a'])
  // a question added while the check ran (c) stays: answers are by id
  const now = [{ id: 'c', text: 'Ship tonight?', askedAt: 3 }, ...sent]
  const next = applyQuestions(now, new Set(['b']), ['which name should the repo get', 'Port 8080 or 9090?'], 10)
  expect(next.map(q => q.text)).toEqual(['Port 8080 or 9090?', 'Ship tonight?', 'Which name should the repo get?'])
  expect(next[0]).toEqual({ id: 'q10-1', text: 'Port 8080 or 9090?', askedAt: 10 })
  const many = applyQuestions([], new Set(), Array.from({ length: 12 }, (_, i) => `Question ${i}?`), 10)
  expect(many).toHaveLength(8)
  expect(freshQuestions([{ id: 'x', text: 'old', askedAt: 0 }, { id: 'y', text: 'new', askedAt: 23 * 3_600_000 }], 24 * 3_600_000).map(q => q.id)).toEqual(['y'])
  expect(answerPrompt('Ship tonight?', '')).toBe('Re: "Ship tonight?" — ')
  expect(answerPrompt('Ship tonight?', 'draft')).toBe('\n\nRe: "Ship tonight?" — ')
})

test('OPEN QUESTIONS lists what the reply asked, drops what the user answered, quotes on press, dismisses on [x]', async ($, on) => {
  const { box } = tagSession(on)
  const asked: string[] = []
  let answer = '{"answered":[],"new":["Which name should the repo get?","Keep the /sidebar alias?"]}'
  on('model.complete', ($, e) => {
    if (!String(e.system).includes('<open_questions>')) return { value: { isAnswered: false, text: '' } } as never
    asked.push(e.prompt)
    return { value: { isAnswered: true, text: answer, usage: { input_tokens: 1, output_tokens: 1, cache_read_input_tokens: 0, cache_creation_input_tokens: 0 } } } as never
  })
  await $.session.start({ cwd: '/p', surface: 'terminal', isInteractive: true })
  await $.turn.start({ text: 'rename the mod', turnId: 't1' })
  await finishTurn($, 't1')

  const ui = await $.ui.mount({ plugin: 'cockpit', surface: 'terminal', component: 'Pane', requestId: 'cockpit', props: PANE_PROPS })
  await waitFor(ui, /OPEN QUESTIONS 2/)
  expect(await ui.find({ text: 'OPEN QUESTIONS 2' })).toBeDefined()
  expect(asked[0]).toContain('<user_messages>\nrename the mod\n</user_messages>')
  const first = await ui.findAll({ type: 'Button' } as never)
  const questionKeys = first.map(b => b.key ?? '').filter(k => /^q-q/.test(k))
  expect(questionKeys).toHaveLength(2)

  await ui.press({ key: questionKeys[0] ?? '' })
  expect(box.text).toBe('Re: "Which name should the repo get?" — ')
  await ui.press({ key: `q-done-${(questionKeys[1] ?? '').slice(2)}` })
  expect(await ui.find({ text: 'Keep the /sidebar alias?' })).toBe(undefined)
  await ui.unmount()

  // the next turn's typed answer settles Q1
  answer = '{"answered":["Q1"],"new":[]}'
  await $.turn.start({ text: 'call it cockpit', turnId: 't2' })
  await finishTurn($, 't2')
  const after = await $.ui.mount({ plugin: 'cockpit', surface: 'terminal', component: 'Pane', requestId: 'cockpit', props: PANE_PROPS })
  for (let i = 0; i < 50 && (await after.find({ text: /OPEN QUESTIONS/ })); i++) {
    await after.press({ key: 'help' })
    await after.press({ key: 'help' })
  }
  expect(asked[1]).toContain('Q1: Which name should the repo get?')
  expect(asked[1]).toContain('<user_messages>\ncall it cockpit\n</user_messages>')
  expect(await after.find({ text: /OPEN QUESTIONS/ })).toBe(undefined)
  await after.unmount()
})

// ---- Live-test fixes ----

test('Linear connects first, and while its server is not up yet says so and retries at 5 s, 15 s, 45 s', async ($, on) => {
  mock.store(on)
  mock.env(on, { HOME: '/home/u' })
  const clock = mock.clock(on, { now: 1_000_000 })
  on('ui.open', () => ({ value: undefined }) as never)
  on('command.register', () => ({ value: undefined }) as never)
  on('tool.register', () => ({ value: undefined }) as never)
  on('session.start', ($, e) => ({ cwd: e.cwd }))
  const connects: string[] = []
  on('mcp.connect', ($, e) => {
    connects.push(e.server)
    return { value: { isConnected: true, server: 'plugin:product-management:linear' } } as never
  })
  let failures = 2
  const answer = (value: unknown) => ({ value: { content: [{ type: 'text', text: JSON.stringify(value) }], isError: false } }) as never
  on('mcp.call', ($, e) => {
    if (failures > 0) {
      failures--
      return { deny: `$.mcp.call: no connected MCP tool "${e.tool}" on a server named "plugin:product-management:linear"` } as never
    }
    if (e.tool === 'list_projects') return answer({ projects: PROJECTS, hasNextPage: false })
    if (e.tool === 'list_issues') return answer({ issues: LINEAR_ISSUES, hasNextPage: false })
    return answer({})
  })
  await $.session.start({ cwd: CWD, surface: 'terminal', isInteractive: true })
  const ui = await $.ui.mount({ plugin: 'cockpit', surface: 'terminal', component: 'Pane', requestId: 'cockpit', props: PANE_PROPS })
  await waitFor(ui, /connecting to Linear…/)
  expect(await ui.find({ text: 'connecting to Linear…' })).toBeDefined()
  expect(await ui.find({ text: /no connected MCP/ })).toBe(undefined)
  expect(connects[0]).toBe('plugin:product-management:linear')

  await clock.advance(5_000)
  await waitFor(ui, /connecting to Linear…/)
  expect(await ui.find({ text: 'connecting to Linear…' })).toBeDefined()
  await clock.advance(15_000)
  await waitFor(ui, /LINEAR · Claude Value Tracker · 6 open/)
  expect(await ui.find({ text: 'LINEAR · Claude Value Tracker · 6 open' })).toBeDefined()
  expect(await ui.find({ text: 'connecting to Linear…' })).toBe(undefined)
  await ui.unmount()
})

test('widths: wide glyphs count two, a cut text ends in …, whitespace folds to one line', async () => {
  expect([displayWidth('abc'), displayWidth('日本'), displayWidth('é'), displayWidth('🚀x')]).toEqual([3, 4, 1, 3])
  expect(fit('short', 10)).toBe('short')
  expect(fit('a long title that goes on', 10)).toBe('a long ti…')
  expect(displayWidth(fit('日本語のタイトルです', 7))).toBeLessThanOrEqual(7)
  expect(fit('two\nlines', 20)).toBe('two lines')
  expect([statusWord({ status: 'In Progress', statusType: 'started' }), statusWord({ status: 'In Review Queue', statusType: 'unstarted' })]).toEqual([
    'active',
    'in revie',
  ])
})

test('issue, question, reply and copy rows stay one line at the docked width: titles cut, ids and status whole', async ($, on) => {
  const long = 'A very long issue title that would wrap onto a second line in the docked cockpit pane for sure'
  const issues = [
    { id: 'YAN-1222', title: long, priority: { value: 2 }, status: 'In Progress', statusType: 'started', labels: [] },
    { id: 'YAN-1223', title: long, priority: { value: 0 }, status: 'Backlog', statusType: 'backlog', labels: ['manual'] },
    { id: 'YAN-1224', title: long, priority: { value: 1 }, status: 'Todo', statusType: 'unstarted', labels: [] },
    { id: 'YAN-1225', title: long, priority: { value: 2 }, status: 'Todo', statusType: 'unstarted', labels: [] },
  ]
  linearSession(on, issues)
  on('model.complete', () => ({ value: { isAnswered: true, text: `{"answered":[],"new":["${long}?"]}`, usage: { input_tokens: 1, output_tokens: 1, cache_read_input_tokens: 0, cache_creation_input_tokens: 0 } } }) as never)
  on('turn.complete', () => ({ text: '' }))
  await $.session.start({ cwd: CWD, surface: 'terminal', isInteractive: true })
  await $.turn.complete({ answer: `Pick one?\n<reply>${long}</reply>\n<copy>${long}</copy>`, durationMs: 1, isAborted: false, turnId: 't1', reason: 'answer' })
  const cols = 56
  const ui = await $.ui.mount({ plugin: 'cockpit', surface: 'terminal', component: 'Pane', requestId: 'cockpit', props: { ...PANE_PROPS, bodyColumns: cols } })
  await waitFor(ui, /OPEN QUESTIONS 1/)
  await waitFor(ui, /LINEAR · Claude Value Tracker/)
  const row = (cols - 1)
  // each Button's text, with what stands beside it in the row: a mark (2) and space, a `!` flag and space, a glyph (2) and space
  for (const [key, beside] of [['needs-YAN-1223', 0], ['needs-YAN-1224', 0], ['issue-YAN-1225', 3 + 2], ['reply-0', 3], ['copy-0', 3]] as const) {
    const found = await ui.find({ key })
    expect(found).toBeDefined()
    expect(found?.text.endsWith('…')).toBe(true)
    expect(displayWidth(found?.text ?? '') + beside).toBeLessThanOrEqual(row)
  }
  const question = (await ui.findAll({ type: 'Button' } as never)).find(b => /^q-q/.test(b.key ?? ''))
  expect(question?.text.endsWith('…')).toBe(true)
  expect(displayWidth(question?.text ?? '')).toBeLessThanOrEqual(row - 4)
  // WORKING ON: the id and a short status word whole, the title cut between them
  expect(await ui.find({ text: 'YAN-1222' })).toBeDefined()
  expect(await ui.find({ text: 'active' })).toBeDefined()
  const working = (await ui.findAll({ type: 'Text' } as never)).find(t => t.text.startsWith('> YAN-1222 A very long'))
  expect(working?.text.endsWith('…')).toBe(true)
  expect(displayWidth(working?.text ?? '') + 1 + displayWidth('active')).toBeLessThanOrEqual(row)
  await ui.unmount()
})
