import type { LinearIssue, LinearMilestone, LinearProject, NeedsYou } from '../types'

/** The Linear team whose projects the sidebar looks through. */
export const LINEAR_TEAM = 'YAN'
/** The session's Linear MCP server, as /mcp lists it. */
export const LINEAR_SERVER = 'plugin:product-management:linear'
/** The label of issues only the user can do. */
export const MANUAL_LABEL = 'manual'

/** Status types that are no longer open. */
const CLOSED = new Set(['completed', 'canceled', 'cancelled', 'duplicate'])
/** Status types in the order the next items are listed; unknown ones come last. */
const STATUS_ORDER = ['started', 'unstarted', 'backlog', 'triage']

/** A name as matched: lowercase, parenthesised parts dropped, only [a-z0-9] kept. */
export function normalizeName(text: string): string {
  return text
    .toLowerCase()
    .replace(/\([^)]*\)/g, '')
    .replace(/[^a-z0-9]/g, '')
}

/**
 * The project that belongs to a repo: one named by id (`P-YAN-33`) or name
 * (exact after normalizing) when the key is a pin; else the exact normalized
 * match; else the one project whose normalized name contains the key or is
 * contained in it (the longest name when several do); else none.
 */
export function matchProject(projects: LinearProject[], key: string): LinearProject | null {
  const wanted = key.trim()
  if (!wanted) return null
  const byId = projects.find(p => p.id.toLowerCase() === wanted.toLowerCase())
  if (byId) return byId
  const norm = normalizeName(wanted)
  if (!norm) return null
  const exact = projects.find(p => normalizeName(p.name) === norm)
  if (exact) return exact
  const loose = projects.filter(p => {
    const name = normalizeName(p.name)
    return name.length > 0 && (name.includes(norm) || norm.includes(name))
  })
  if (loose.length === 0) return null

  return loose.reduce((best, p) => (normalizeName(p.name).length > normalizeName(best.name).length ? p : best))
}

/** The last path segment of a directory: `claude-value-tracker` of `/home/u/code/claude-value-tracker`. */
export function basename(path: string): string {
  return path.replace(/\/+$/, '').split('/').pop() ?? ''
}

/** The JSON value in an MCP result's text blocks (the first that parses); null when none does. */
export function mcpJson(result: unknown): unknown {
  const content = (result as { content?: unknown } | null)?.content
  if (!Array.isArray(content)) return null
  for (const block of content) {
    const text = (block as { type?: unknown; text?: unknown } | null)?.text
    if (typeof text !== 'string') continue
    try {
      return JSON.parse(text)
    } catch {
      continue
    }
  }

  return null
}

/** The text an MCP error result carries, cut short; a fallback when it has none. */
export function mcpError(result: unknown, fallback: string): string {
  const content = (result as { content?: unknown } | null)?.content
  const text = Array.isArray(content)
    ? content
        .map(b => (b as { text?: unknown } | null)?.text)
        .filter((t): t is string => typeof t === 'string')
        .join(' ')
        .replace(/\s+/g, ' ')
        .trim()
    : ''

  return short(text || fallback)
}

/** A message cut to fit a sidebar line or two. */
export function short(text: string, length = 120): string {
  return text.length > length ? `${text.slice(0, length - 1)}…` : text
}

const str = (v: unknown): string | undefined => (typeof v === 'string' && v.trim() ? v.trim() : undefined)

/** `list_projects`' answer as id/name pairs; malformed entries dropped. */
export function parseProjects(value: unknown): LinearProject[] {
  const list = (value as { projects?: unknown } | null)?.projects
  if (!Array.isArray(list)) return []

  return list.flatMap(p => {
    const id = str((p as { id?: unknown } | null)?.id)
    const name = str((p as { name?: unknown } | null)?.name)
    return id && name ? [{ id, name }] : []
  })
}

/** Linear's priority number from `{ value, name }` or a bare number; 0 (none) otherwise. */
function priorityOf(value: unknown): number {
  const raw = typeof value === 'number' ? value : (value as { value?: unknown } | null)?.value
  return typeof raw === 'number' && Number.isInteger(raw) && raw >= 0 && raw <= 4 ? raw : 0
}

function labelsOf(value: unknown): string[] {
  if (!Array.isArray(value)) return []

  return value.flatMap(l => {
    const name = typeof l === 'string' ? l : (l as { name?: unknown } | null)?.name
    return typeof name === 'string' && name.trim() ? [name.trim()] : []
  })
}

/** An issue's `projectMilestone`: an object's id (else name), or a bare string; null for none. */
function milestoneOf(value: unknown): string | null {
  if (typeof value === 'string') return value.trim() || null
  const m = (value ?? null) as { id?: unknown; name?: unknown } | null

  return str(m?.id) ?? str(m?.name) ?? null
}

/** `list_issues`' answer as issues, and whether more pages follow (with their cursor). */
export function parseIssues(value: unknown): { issues: LinearIssue[]; hasNextPage: boolean; cursor: string | null } {
  const v = (value ?? {}) as { issues?: unknown; hasNextPage?: unknown; cursor?: unknown; nextCursor?: unknown; endCursor?: unknown }
  const list = Array.isArray(v.issues) ? v.issues : []
  const issues = list.flatMap((raw): LinearIssue[] => {
    const i = (raw ?? {}) as Record<string, unknown>
    const id = str(i.id) ?? str(i.identifier)
    const title = str(i.title)
    if (!id || !title) return []
    const status = str(i.status) ?? str((i.status as { name?: unknown } | null)?.name) ?? ''
    const statusType = (str(i.statusType) ?? str((i.status as { type?: unknown } | null)?.type) ?? '').toLowerCase()
    const issue: LinearIssue = {
      id,
      title,
      priority: priorityOf(i.priority),
      status,
      statusType,
      labels: labelsOf(i.labels),
      blocks: 0,
      kind: null,
      milestoneId: milestoneOf(i.projectMilestone),
    }
    const url = str(i.url)
    return [url ? { ...issue, url } : issue]
  })

  return {
    issues,
    hasNextPage: v.hasNextPage === true,
    cursor: str(v.cursor) ?? str(v.nextCursor) ?? str(v.endCursor) ?? null,
  }
}

/** How many issues `get_issue`'s answer says this one blocks; 0 when it cannot be told. */
export function parseBlocks(value: unknown): number {
  const blocks = ((value as { relations?: unknown } | null)?.relations as { blocks?: unknown } | null)?.blocks

  return Array.isArray(blocks) ? blocks.length : 0
}

/** Whether the user is the one to act: a `manual` issue first, else a blocker (blocks others, or urgent). */
export function needsYou(issue: Pick<LinearIssue, 'labels' | 'blocks' | 'priority'>): NeedsYou {
  if (issue.labels.some(l => l.toLowerCase() === MANUAL_LABEL)) return 'manual'
  if (issue.blocks > 0 || issue.priority === 1) return 'blocker'

  return null
}

/** Whether an issue is still open (not completed, canceled or a duplicate). */
export function isOpenIssue(issue: LinearIssue): boolean {
  return !CLOSED.has(issue.statusType)
}

function statusRank(type: string): number {
  const at = STATUS_ORDER.indexOf(type)
  return at < 0 ? STATUS_ORDER.length : at
}

/** Urgent, high, medium, low, then none. */
function priorityRank(p: number): number {
  return p >= 1 && p <= 4 ? p : 5
}

/**
 * The open issues in the order to work on them: started, unstarted, backlog,
 * triage, other; within each, urgent → low before no priority; then as returned.
 */
export function nextIssues(issues: LinearIssue[]): LinearIssue[] {
  return issues
    .map((issue, at) => ({ issue, at }))
    .filter(({ issue }) => isOpenIssue(issue))
    .sort(
      (a, b) =>
        statusRank(a.issue.statusType) - statusRank(b.issue.statusType) ||
        priorityRank(a.issue.priority) - priorityRank(b.issue.priority) ||
        a.at - b.at,
    )
    .map(({ issue }) => issue)
}

/** Issue ids a text names: `YAN-520`, as typed or as the sidebar's own prompts write them. */
const ISSUE_ID = /\b[A-Z][A-Z0-9]*-\d+\b/g

/** The issue ids a text mentions, first mention first, each once. */
export function mentionedIds(text: string): string[] {
  return [...new Set(text.match(ISSUE_ID) ?? [])]
}

/** This session's mentioned ids with a new text's added in front, newest first, each once. */
export function addMentions(ids: string[], text: string, limit = 30): string[] {
  const fresh = mentionedIds(text)
  if (fresh.length === 0) return ids

  return [...new Set([...fresh, ...ids])].slice(0, limit)
}

/**
 * The open issues split for the sections, each shown once: WORKING ON (the ids
 * mentioned this session, newest first, then the started ones), NEEDS YOU
 * (those with a `kind`) and the rest, the LINEAR next list. A mentioned id the
 * issues do not hold is skipped.
 */
export function splitIssues(
  issues: LinearIssue[],
  workingIds: string[] = [],
): { working: LinearIssue[]; needs: LinearIssue[]; next: LinearIssue[] } {
  const byId = new Map(issues.map(i => [i.id, i]))
  const mentioned = workingIds.flatMap(id => byId.get(id) ?? [])
  const working = [...new Set([...mentioned, ...issues.filter(i => i.statusType === 'started')])]
  const busy = new Set(working)
  const rest = issues.filter(i => !busy.has(i))

  return { working, needs: rest.filter(i => i.kind !== null), next: rest.filter(i => i.kind === null) }
}

/**
 * The status mark of an issue row: `▶` started, `○` unstarted, `·` backlog and
 * the rest. Drawn as its own Text before the row's Button: these glyphs are
 * ambiguous-width, and a Button label starting with one gets a 1-cell hitbox.
 */
export function issueMark(issue: LinearIssue): { mark: string; isStarted: boolean } {
  if (issue.statusType === 'started') return { mark: '▶', isStarted: true }
  if (issue.statusType === 'unstarted') return { mark: '○', isStarted: false }

  return { mark: '·', isStarted: false }
}

/** WORKING ON's short status word: `active` for started, else the status name lowercased, at most 8 characters. */
export function statusWord(issue: Pick<LinearIssue, 'status' | 'statusType'>): string {
  return issue.statusType === 'started' ? 'active' : issue.status.toLowerCase().slice(0, 8)
}

/** `!!` urgent, `!` high, else nothing. */
export function priorityFlag(priority: number): string {
  return priority === 1 ? '!!' : priority === 2 ? '!' : ''
}

/** Appended after a draft on its own paragraph; alone in an empty box. */
function afterDraft(text: string, draft: string): string {
  return draft.trim().length > 0 ? `\n\n${text}` : text
}

/** What pressing an issue row puts in the prompt: work on it, or (a manual one the user did) check it. */
export function issuePrompt(issue: Pick<LinearIssue, 'id' | 'title' | 'kind'>, draft: string): string {
  const ask = issue.kind === 'manual' ? `I did ${issue.id} (${issue.title}): verify it and mark it Done in Linear` : `Work on ${issue.id}: ${issue.title}`

  return afterDraft(ask, draft)
}

// ---- Milestones: the LINEAR section browses one at a time ----

/** The view key for open issues with no milestone, and for all of them. */
export const NO_MILESTONE = 'none'
export const ALL_MILESTONES = 'all'

/** `list_milestones`' answer: id, name, progress as a number (`"86%"` → 86), target date. */
export function parseMilestones(value: unknown): LinearMilestone[] {
  const list = (value as { milestones?: unknown } | null)?.milestones
  if (!Array.isArray(list)) return []

  return list.flatMap(raw => {
    const m = (raw ?? {}) as Record<string, unknown>
    const id = str(m.id)
    const name = str(m.name)
    if (!id || !name) return []
    const p = typeof m.progress === 'number' ? m.progress : Number.parseFloat(String(m.progress ?? ''))
    return [{ id, name, progress: Number.isFinite(p) ? p : null, targetDate: str(m.targetDate) ?? null }]
  })
}

/** The number a milestone's name leads with, before a `:` (or `.`, `)`, a dash, the end): `Phase 5: …` → 5, `M3: …` → 3, `3: …` → 3. */
export function milestoneNumber(name: string): number | null {
  const m = /^\s*(?:[A-Za-z]+[\s.-]*)?(\d+(?:\.\d+)?)(?=\s*(?:[:.)]|[-–—]\s))/.exec(name)

  return m?.[1] ? Number(m[1]) : null
}

/** Milestones in order: by their leading numbers when all have one, else by target date when all have one, else as returned. */
export function sortMilestones(list: LinearMilestone[]): LinearMilestone[] {
  const numbers = list.map(m => milestoneNumber(m.name))
  if (list.length > 0 && numbers.every(n => n !== null)) {
    return list.map((m, k) => ({ m, n: numbers[k] ?? 0, k })).sort((a, b) => a.n - b.n || a.k - b.k).map(x => x.m)
  }
  if (list.length > 0 && list.every(m => m.targetDate)) {
    return list.map((m, k) => ({ m, k })).sort((a, b) => (a.m.targetDate ?? '').localeCompare(b.m.targetDate ?? '') || a.k - b.k).map(x => x.m)
  }

  return list
}

/** Issue milestones given by name rewritten to the milestone's id; unknown ones left as they are. */
export function attachMilestones(issues: LinearIssue[], milestones: LinearMilestone[]): LinearIssue[] {
  const byName = new Map(milestones.map(m => [m.name, m.id]))

  return issues.map(i => (i.milestoneId && byName.has(i.milestoneId) ? { ...i, milestoneId: byName.get(i.milestoneId) ?? null } : i))
}

export type MilestoneView = { key: string; name: string; progress: number | null }

/** Whether an issue belongs to no milestone the project lists. */
function isUnassigned(issue: LinearIssue, milestones: LinearMilestone[]): boolean {
  return !issue.milestoneId || !milestones.some(m => m.id === issue.milestoneId)
}

/** The views to step through: the milestones in order, `No milestone` when an open issue has none, then `All`. None without milestones. */
export function milestoneViews(milestones: LinearMilestone[], issues: LinearIssue[]): MilestoneView[] {
  if (milestones.length === 0) return []

  return [
    ...milestones.map(m => ({ key: m.id, name: m.name, progress: m.progress })),
    ...(issues.some(i => isUnassigned(i, milestones)) ? [{ key: NO_MILESTONE, name: 'No milestone', progress: null }] : []),
    { key: ALL_MILESTONES, name: 'All', progress: null },
  ]
}

/** The current view: the first milestone not at 100% with an open issue, else `All`. */
export function currentMilestone(milestones: LinearMilestone[], issues: LinearIssue[]): string {
  const open = milestones.find(m => (m.progress ?? 0) < 100 && issues.some(i => i.milestoneId === m.id))

  return open?.id ?? ALL_MILESTONES
}

/** The issues a view shows: a milestone's, the unassigned ones, or all. */
export function issuesInView(issues: LinearIssue[], view: string, milestones: LinearMilestone[]): LinearIssue[] {
  if (view === ALL_MILESTONES) return issues
  if (view === NO_MILESTONE) return issues.filter(i => isUnassigned(i, milestones))

  return issues.filter(i => i.milestoneId === view)
}
