import type { Status } from '../types'

export const READY: Status = { state: 'ready', gist: '', step: '', turnId: '' }

export const GIST_SYSTEM = `You label what a coding assistant is working on, for a status line the user glances at.
Given the user's request, answer with one -ing phrase of at most 8 words, e.g. "Adding a status dot to the sidebar".
The phrase only: no quotes, no full stop, no preamble.`

/** Requests at most this long are shown as typed; longer ones get a Haiku gist. */
export const GIST_AS_TYPED = 60

export function short(text: string, length: number): string {
  const flat = text.replace(/\s+/g, ' ').trim()

  return flat.length > length ? `${flat.slice(0, length - 1)}…` : flat
}

/** The request as sent for a gist: its head, enough to say what it is about. */
export function gistPrompt(text: string): string {
  return `<request>\n${text.slice(0, 4000)}\n</request>`
}

/** The model's phrase, one line, trimmed; null when there is none. */
export function parseGist(text: string): string | null {
  const line = text
    .split('\n')
    .map(l => l.replace(/^["'“\s]+|["'”.\s]+$/g, ''))
    .find(l => l.length > 0)

  return line ? short(line, 70) : null
}

function str(input: unknown, name: string): string | undefined {
  const value = (input as Record<string, unknown> | null)?.[name]

  return typeof value === 'string' && value.trim() ? value : undefined
}

function base(path: string): string {
  return path.split('/').filter(Boolean).pop() ?? path
}

/** One line saying what a tool call does: `Edit register.tsx`, `Bash: Run the tests`. */
export function describeCall(tool: string, input: unknown): string {
  switch (tool) {
    case 'Bash':
      return `Bash: ${str(input, 'description') ?? short(str(input, 'command') ?? '', 60)}`
    case 'Read':
    case 'Edit':
    case 'Write':
    case 'MultiEdit':
    case 'NotebookEdit':
      return `${tool} ${base(str(input, 'file_path') ?? str(input, 'notebook_path') ?? '')}`
    case 'Grep':
    case 'Glob':
      return `${tool} ${short(str(input, 'pattern') ?? '', 40)}`
    case 'Agent':
      return `Agent: ${str(input, 'description') ?? str(input, 'subagent_type') ?? ''}`
    case 'Skill':
      return `Skill: ${str(input, 'skill') ?? ''}`
    case 'WebSearch':
      return `Search: ${short(str(input, 'query') ?? '', 50)}`
    case 'WebFetch':
      return `Fetch: ${short(str(input, 'url') ?? '', 50)}`
  }
  const mcp = /^mcp__(.+?)__(.+)$/.exec(tool)

  return mcp ? `${mcp[2]} (${mcp[1]})` : tool
}

/** Why a tool call waits on the user rather than on the work, or null when it does not. */
export function waitsOnUser(tool: string, input: unknown): string | null {
  if (tool === 'AskUserQuestion') {
    const first = (input as { questions?: Array<{ question?: string }> } | null)?.questions?.[0]?.question

    return `Waiting for your answer${first ? `: ${short(first, 70)}` : ''}`
  }
  if (tool === 'ExitPlanMode') return 'Waiting for you to approve the plan'

  return null
}

/** How a finished turn leaves the status: an error or refusal blocks, anything else is ready. */
export function afterTurn(s: Status, reason: string, isAborted: boolean): Status {
  if (reason === 'error') return { ...s, state: 'blocked', step: 'Stopped by an API error; send a message to retry' }
  if (reason === 'refusal') return { ...s, state: 'blocked', step: 'The model declined; rephrase or redirect' }

  return { ...s, state: 'ready', step: isAborted ? 'Interrupted' : '' }
}
