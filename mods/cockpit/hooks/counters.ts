import type { Counters } from '../types'

/** The person's own words in the prompt box, which a counter's prompt keeps as its notes. */
export function notesOf(draft: string): string {
  return draft.trim()
}

export const NO_COUNTERS: Counters = { commit: null, push: null, wiki: null, docs: null }

const ACTIONS: Record<keyof Counters, string> = {
  commit: 'Commit the current changes: review the diff, group unrelated changes into separate commits, and write fitting messages.',
  push: 'Push the committed changes and verify the push landed (local and remote HEAD match).',
  wiki: 'Dispatch the wiki agent in Update mode with the decisions, gotchas and context from this session worth keeping.',
  docs: "Dispatch the docs-agent in Capture mode to bring this project's .agent/ docs up to date with this session's changes.",
}

/** The prompt a counter's button writes: the action, then the person's draft as notes. */
export function actionPrompt(kind: keyof Counters, draft: string): string {
  return `${ACTIONS[kind]}\n\nMy notes: ${notesOf(draft)}`
}

/** One more user message for every counter that has started. */
export function bumpCounters(c: Counters): Counters {
  const bump = (n: number | null) => (n === null ? null : n + 1)

  return { commit: bump(c.commit), push: bump(c.push), wiki: bump(c.wiki), docs: bump(c.docs) }
}

const GIT_COMMIT = /(^|[;&|(\s])git(\s+-[cC]\s+\S+)*\s+commit\b/
const GIT_PUSH = /(^|[;&|(\s])git(\s+-[cC]\s+\S+)*\s+push\b/

/** Which counters a successful Bash command resets. */
export function gitEvents(command: string): Array<'commit' | 'push'> {
  const events: Array<'commit' | 'push'> = []
  if (GIT_COMMIT.test(command)) events.push('commit')
  if (GIT_PUSH.test(command)) events.push('push')

  return events
}

/** Which counter an Agent dispatch resets, by its subagent type. */
export function agentEvent(subagentType: string | undefined): 'wiki' | 'docs' | null {
  if (subagentType === 'wiki') return 'wiki'
  if (subagentType === 'docs-agent' || subagentType === 'codebase-doc-curator') return 'docs'

  return null
}
