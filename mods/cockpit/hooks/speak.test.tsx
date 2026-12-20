import { expect, mock, test } from 'claude-code/testing'
import type { TestBody } from 'claude-code/testing'

import { changeSummary, fileMark, NOT_A_REPO, parseGit, syncText } from './git'
import { DEFAULT_VOICE, extractBrief, speakable, speakArgv, voiceFromOptions, voicesUrl } from './speak'

type On = Parameters<TestBody>[1]

// ---- the brief ------------------------------------------------------------------------------------

test('the brief is cut out of the reply: the last one wins, code is left alone, a streaming one is hidden', async () => {
  expect(extractBrief('Done.\n\n<brief>The tests pass. Nothing to decide.</brief>\n')).toEqual({
    brief: 'The tests pass. Nothing to decide.',
    text: 'Done.',
  })
  expect(extractBrief('No brief here.')).toEqual({ brief: null, text: 'No brief here.' })
  expect(extractBrief('<brief>first</brief> middle <brief>second</brief>').brief).toBe('second')
  // shown as code: not a brief
  const code = 'Write it as `<brief>x</brief>` or:\n```\n<brief>y</brief>\n```'
  expect(extractBrief(code)).toEqual({ brief: null, text: code })
  // still streaming: the opened tag and what follows are hidden, nothing is a brief yet
  expect(extractBrief('All set.\n\n<brief>The tests pa')).toEqual({ brief: null, text: 'All set.' })
  // an empty brief is no brief, but is still hidden
  expect(extractBrief('Ok.\n<brief>  </brief>')).toEqual({ brief: null, text: 'Ok.' })
})

test('speakable text drops markdown, links, code and tags', async () => {
  expect(speakable('**Done**: see [the docs](https://x.y/z) and `npm test`.\n- one\n- two')).toBe('Done: see the docs and npm test. one two')
  expect(speakable('Visit https://example.com now')).toBe('Visit a link now')
  expect(speakable('Before\n```\ncode\n```\nafter <copy>v</copy>')).toBe('Before after v')
  expect(speakable('   ')).toBe('')
})

test('the voice comes from the options: defaults, overrides, bad speeds fall back, an empty voice means the default', async () => {
  expect(voiceFromOptions({})).toEqual(DEFAULT_VOICE)
  const v = voiceFromOptions({ ttsModel: 'kitten-mini', ttsVoice: ' Danny ', ttsSpeed: '1.2', ttsUrl: 'http://h:1/v1/audio/speech', ttsPlayer: 'aplay -r {rate}' })
  expect(v).toEqual({ url: 'http://h:1/v1/audio/speech', model: 'kitten-mini', voice: 'Danny', speed: 1.2, player: 'aplay -r {rate}' })
  expect(voiceFromOptions({ ttsSpeed: 'fast' }).speed).toBe(1)
  expect(voiceFromOptions({ ttsSpeed: '9' }).speed).toBe(1)
  expect(voiceFromOptions({ ttsVoice: '' }).voice).toBe('')
  expect(speakArgv('/p/bin/speak.py', { ...DEFAULT_VOICE, voice: '' })).not.toContain('--voice')
  expect(speakArgv('/p/bin/speak.py', DEFAULT_VOICE)).toEqual([
    'python3', '-I', '/p/bin/speak.py', '--url', DEFAULT_VOICE.url, '--model', 'kokoro', '--speed', '1', '--player', DEFAULT_VOICE.player, '--voice', 'af_heart',
  ])
  expect(voicesUrl(DEFAULT_VOICE)).toBe('http://127.0.0.1:8080/v1/audio/voices?model=kokoro')
})

// ---- git ------------------------------------------------------------------------------------------

const STATUS = [
  '# branch.oid 0123456789abcdef',
  '# branch.head feat/tts',
  '# branch.upstream origin/feat/tts',
  '# branch.ab +2 -1',
  '# stash 1',
  '1 .M N... 100644 100644 100644 aaa bbb hooks/register.tsx',
  '1 A. N... 000000 100644 100644 000 ccc hooks/speak.ts',
  '2 R. N... 100644 100644 100644 ddd eee R100 docs/new name.md\tdocs/old.md',
  'u UU N... 100644 100644 100644 100644 f1 f2 f3 conflict.txt',
  '? bin/speak.py',
  '',
].join('\n')

test('git status (porcelain v2) is read into branch, sync, counts and files, conflicts first', async () => {
  const g = parseGit(STATUS, 'abc1234\u001fAdd the brief\u001f2 hours ago\n', 5)
  expect(g).toMatchObject({ isRepo: true, branch: 'feat/tts', upstream: 'origin/feat/tts', ahead: 2, behind: 1, stash: 1, at: 5 })
  expect([g.staged, g.modified, g.untracked, g.conflicted]).toEqual([2, 1, 1, 1])
  expect(g.files.map(f => f.path)).toEqual(['conflict.txt', 'hooks/speak.ts', 'docs/new name.md', 'hooks/register.tsx', 'bin/speak.py'])
  expect(g.files.map(fileMark)).toEqual(['UU', 'A ', 'R ', ' M', '??'])
  expect(g.last).toEqual({ hash: 'abc1234', subject: 'Add the brief', age: '2 hours ago' })
  expect(changeSummary(g)).toBe('1 conflicted · 2 staged · 1 modified · 1 untracked · 1 stashed')
  expect(syncText(g)).toBe('↑2 ↓1')
})

test('a clean, detached or upstream-less checkout reads as such', async () => {
  const clean = parseGit('# branch.oid 0123456789abcdef\n# branch.head main\n# branch.upstream origin/main\n# branch.ab +0 -0\n', '', 1)
  expect([changeSummary(clean), syncText(clean), clean.last]).toEqual(['clean', 'in sync', null])
  const detached = parseGit('# branch.oid 0123456789abcdef\n# branch.head (detached)\n', '', 1)
  expect([detached.branch, syncText(detached)]).toEqual(['detached at 0123456', 'no upstream'])
  expect(NOT_A_REPO(3)).toMatchObject({ isRepo: false, files: [], at: 3 })
})

// ---- in the session -------------------------------------------------------------------------------

const PANE_PROPS = {
  title: 'Cockpit',
  isFocused: false,
  bodyColumns: 56,
  placement: 'dock' as const,
  scroll: { offset: 0, bodyRows: 60 },
  view: {},
}

/** A session whose engine answers what the cockpit asks: store, git, the speech client, the voices endpoint. */
function session(on: On, opts: { isRepo?: boolean; stored?: Record<string, unknown> } = {}) {
  const store = new Map<string, unknown>(Object.entries(opts.stored ?? {}))
  on('store.get', ($, e) => ({ value: store.has(e.key) ? JSON.parse(JSON.stringify(store.get(e.key))) : undefined }) as never)
  on('store.set', ($, e) => {
    store.set(e.key, e.value)
    return { value: undefined } as never
  })
  on('store.delete', ($, e) => {
    store.delete(e.key)
    return { value: undefined } as never
  })
  mock.env(on, { HOME: '/home/u' })
  mock.clock(on, { now: 1_000_000 })
  const toasts: string[] = []
  on('ui.toast', ($, e) => {
    toasts.push(String((e as { text?: unknown }).text ?? e))
    return { value: undefined } as never
  })
  on('ui.open', () => ({ value: undefined }) as never)
  on('command.register', () => ({ value: undefined }) as never)
  on('tool.register', () => ({ value: undefined }) as never)
  on('session.start', ($, e) => ({ cwd: e.cwd }))
  on('turn.start', ($, e) => ({ turnId: e.turnId }))
  on('turn.complete', () => ({ text: '' }))
  on('mcp.connect', () => ({ deny: 'no Linear here' }) as never)
  on('mcp.call', () => ({ value: { content: [{ type: 'text', text: 'Linear is not connected' }], isError: true } }) as never)
  on('model.complete', () => ({ value: { isAnswered: false, text: '', usage: { input_tokens: 0, output_tokens: 0, cache_read_input_tokens: 0, cache_creation_input_tokens: 0 } } }) as never)
  on('process.hookEnv', () => ({ value: { CLAUDE_PLUGIN_ROOT: '/plug' } }) as never)

  const runs: string[][] = []
  on('process.run', ($, e) => {
    runs.push([...e.argv])
    const ok = (stdout: string) => ({ value: { exitCode: 0, stdout, stderr: '', isStdoutTruncated: false, isStderrTruncated: false } }) as never
    if (e.argv[0] === 'git') {
      if (opts.isRepo === false) return { value: { exitCode: 128, stdout: '', stderr: 'not a git repository', isStdoutTruncated: false, isStderrTruncated: false } } as never
      return ok(e.argv.includes('status') ? STATUS : 'abc1234\u001fAdd the brief\u001f2 hours ago\n')
    }
    return ok('')
  })
  const spawns: Array<{ argv: string[]; input?: string }> = []
  let hold: (() => void) | null = null
  on('process.spawn', async function* (_$: unknown, e: { argv: readonly string[]; input?: string }) {
    spawns.push({ argv: [...e.argv], input: e.input })
    yield { stream: 'stdout', text: '4242\n' }
    // the speech plays until the test lets it end (or the stop button kills pid 4242)
    await new Promise<void>(resolve => {
      hold = resolve
    })
    return { value: { code: 0, signal: null } }
  } as never)
  const fetched: string[] = []
  on('http.fetch', ($, e) => {
    fetched.push(e.url)
    return { value: { status: 200, ok: true, headers: {}, text: JSON.stringify({ voices: ['af_heart', 'bm_george'], default: 'af_heart' }) } } as never
  })

  return { store, toasts, runs, spawns, fetched, finish: () => hold?.() }
}

const ANSWER = 'I fixed the parser and the tests pass.\n\n<brief>The parser is fixed and all tests pass. **Nothing** to decide.</brief>'

test('the brief lands at the top of the pane and leaves the transcript; the next request clears it', async ($, on) => {
  session(on)
  await $.session.start({ cwd: '/home/u/code/app', surface: 'terminal', isInteractive: true })
  for (const surface of ['terminal', 'desktop'] as const) {
    const before = await $.ui.mount({ plugin: 'cockpit', surface, component: 'Pane', requestId: 'cockpit', props: PANE_PROPS })
    expect(await before.find({ text: 'SUMMARY' })).toBeDefined()
    expect(await before.find({ text: /none yet/ })).toBeDefined()
    await before.unmount()
  }

  await $.turn.complete({ answer: ANSWER, durationMs: 1000, isAborted: false, turnId: 't1', reason: 'answer' })
  const ui = await $.ui.mount({ plugin: 'cockpit', surface: 'terminal', component: 'Pane', requestId: 'cockpit', props: PANE_PROPS })
  expect(await ui.find({ text: 'The parser is fixed and all tests pass. **Nothing** to decide.' })).toBeDefined()
  expect(await ui.find({ key: 'brief-read' })).toBeDefined()
  await ui.unmount()

  // the transcript: the reply without its brief
  const message = await $.ui.mount({ plugin: 'cockpit', surface: 'terminal', component: 'AssistantMessage', requestId: 'm1', props: { text: ANSWER, isFirstOfReply: true } } as never)
  expect(await message.find({ text: /The parser is fixed/ })).toBe(undefined)
  expect(await message.find({ text: /<brief>/ })).toBe(undefined)
  await message.unmount()

  await $.turn.start({ text: 'Next, the docs', turnId: 't2' })
  const after = await $.ui.mount({ plugin: 'cockpit', surface: 'terminal', component: 'Pane', requestId: 'cockpit', props: PANE_PROPS })
  expect(await after.find({ text: /none yet/ })).toBeDefined()
  await after.unmount()
})

test('read speaks the brief through bin/speak.py with the configured voice; stop kills it', async ($, on) => {
  const s = session(on)
  await $.session.start({ cwd: '/home/u/code/app', surface: 'terminal', isInteractive: true })
  await $.turn.complete({ answer: ANSWER, durationMs: 1000, isAborted: false, turnId: 't1', reason: 'answer' })
  const ui = await $.ui.mount({ plugin: 'cockpit', surface: 'terminal', component: 'Pane', requestId: 'cockpit', props: PANE_PROPS })
  await ui.press({ key: 'brief-read' })
  expect(s.spawns).toHaveLength(1)
  expect(s.spawns[0]?.argv).toEqual(speakArgv('/plug/bin/speak.py', DEFAULT_VOICE))
  // spoken: the markdown marks gone
  expect(s.spawns[0]?.input).toBe('The parser is fixed and all tests pass. Nothing to decide.')
  expect(await ui.find({ key: 'brief-stop' })).toBeDefined()

  await ui.press({ key: 'brief-stop' })
  expect(s.runs).toContainEqual(['kill', '4242'])
  expect(await ui.find({ key: 'brief-read' })).toBeDefined()
  s.finish()
  await ui.unmount()
})

test('the voice options reach the client', { options: { ttsModel: 'kitten-mini', ttsVoice: 'Max', ttsSpeed: '1.3' } }, async ($, on) => {
  const s = session(on)
  await $.session.start({ cwd: '/home/u/code/app', surface: 'terminal', isInteractive: true })
  await $.turn.complete({ answer: ANSWER, durationMs: 1000, isAborted: false, turnId: 't1', reason: 'answer' })
  const ui = await $.ui.mount({ plugin: 'cockpit', surface: 'terminal', component: 'Pane', requestId: 'cockpit', props: PANE_PROPS })
  await ui.press({ key: 'brief-read' })
  const argv = s.spawns[0]?.argv ?? []
  expect(argv[argv.indexOf('--model') + 1]).toBe('kitten-mini')
  expect(argv[argv.indexOf('--voice') + 1]).toBe('Max')
  expect(argv[argv.indexOf('--speed') + 1]).toBe('1.3')
  s.finish()
  await ui.unmount()
})

test('auto read is a kept switch: on, each new brief is spoken as its turn ends', async ($, on) => {
  const s = session(on)
  await $.session.start({ cwd: '/home/u/code/app', surface: 'terminal', isInteractive: true })
  const ui = await $.ui.mount({ plugin: 'cockpit', surface: 'terminal', component: 'Pane', requestId: 'cockpit', props: PANE_PROPS })
  expect((await ui.find({ key: 'brief-auto' }))?.text).toBe('auto ○')
  await $.turn.complete({ answer: ANSWER, durationMs: 1000, isAborted: false, turnId: 't1', reason: 'answer' })
  expect(s.spawns).toHaveLength(0)

  await ui.press({ key: 'brief-auto' })
  expect(s.store.get('autoRead')).toBe(true)
  expect((await ui.find({ key: 'brief-auto' }))?.text).toBe('auto ●')
  await $.turn.complete({ answer: ANSWER, durationMs: 1000, isAborted: false, turnId: 't2', reason: 'answer' })
  expect(s.spawns).toHaveLength(1)
  // an aborted turn is not read
  await $.turn.complete({ answer: ANSWER, durationMs: 1000, isAborted: true, turnId: 't3', reason: 'answer' })
  expect(s.spawns).toHaveLength(1)
  s.finish()
  await ui.unmount()
})

test('auto read stays on in the next session', async ($, on) => {
  const s = session(on, { stored: { autoRead: true } })
  await $.session.start({ cwd: '/home/u/code/app', surface: 'terminal', isInteractive: true })
  await $.turn.complete({ answer: ANSWER, durationMs: 1000, isAborted: false, turnId: 't1', reason: 'answer' })
  expect(s.spawns).toHaveLength(1)
  s.finish()
})

test('GIT shows the branch, its sync, the changes, files and the last commit; LINEAR is gone', async ($, on) => {
  session(on)
  await $.session.start({ cwd: '/home/u/code/app', surface: 'terminal', isInteractive: true })
  for (const surface of ['terminal', 'desktop'] as const) {
    const ui = await $.ui.mount({ plugin: 'cockpit', surface, component: 'Pane', requestId: 'cockpit', props: PANE_PROPS })
    expect(await ui.find({ text: 'GIT' })).toBeDefined()
    expect(await ui.find({ text: 'feat/tts' })).toBeDefined()
    expect(await ui.find({ text: '↑2 ↓1' })).toBeDefined()
    expect(await ui.find({ text: '1 conflicted · 2 staged · 1 modified · 1 untracked · 1 stashed' })).toBeDefined()
    expect(await ui.find({ text: /conflict\.txt/ })).toBeDefined()
    expect(await ui.find({ text: /last: abc1234 Add the brief · 2 hours ago/ })).toBeDefined()
    expect(await ui.find({ text: /^LINEAR/ })).toBe(undefined)
    expect(await ui.find({ key: 'git-refresh' })).toBeDefined()
    await ui.unmount()
  }
})

test('outside a repository GIT says so', async ($, on) => {
  session(on, { isRepo: false })
  await $.session.start({ cwd: '/home/u/notes', surface: 'terminal', isInteractive: true })
  const ui = await $.ui.mount({ plugin: 'cockpit', surface: 'terminal', component: 'Pane', requestId: 'cockpit', props: PANE_PROPS })
  expect(await ui.find({ text: 'not a git repository' })).toBeDefined()
  await ui.unmount()
})

test('/cockpit voices lists the configured model\'s voices', async ($, on) => {
  const s = session(on)
  await $.session.start({ cwd: '/home/u/code/app', surface: 'terminal', isInteractive: true })
  const ran = await $.command.run({ command: 'cockpit', args: 'voices' } as never)
  expect(s.fetched).toEqual(['http://127.0.0.1:8080/v1/audio/voices?model=kokoro'])
  expect(ran.text).toContain('model kokoro, voice af_heart')
  expect(ran.text).toContain('af_heart, bm_george')
})
