/** The GIT section: `git status --porcelain=v2 --branch --show-stash` and the last commit, read into one value. */
import type { GitFile, GitInfo } from '../types'

/** Files listed in the section; the rest are counted. */
export const GIT_FILES = 5

const SEP = '\u001f'
/** `git log -1` format: short hash, subject, relative date, separated by SEP. */
export const LAST_COMMIT_FORMAT = `--format=%h%x1f%s%x1f%cr`

/** One porcelain v2 status line read into a file entry, or null for a header line. */
function fileOf(line: string): GitFile | null {
  if (line.startsWith('? ')) return { path: line.slice(2), x: '?', y: '?' }
  if (line.startsWith('u ')) {
    // u XY sub m1 m2 m3 mW h1 h2 h3 path
    const f = line.split(' ')
    return { path: f.slice(10).join(' '), x: 'U', y: 'U' }
  }
  if (line.startsWith('1 ')) {
    // 1 XY sub mH mI mW hH hI path
    const f = line.split(' ')
    const xy = f[1] ?? '..'
    return { path: f.slice(8).join(' '), x: xy[0] ?? '.', y: xy[1] ?? '.' }
  }
  if (line.startsWith('2 ')) {
    // 2 XY sub mH mI mW hH hI Xscore path<TAB>origPath
    const f = line.split(' ')
    const xy = f[1] ?? '..'
    return { path: (f.slice(9).join(' ').split('\t')[0] ?? ''), x: xy[0] ?? '.', y: xy[1] ?? '.' }
  }

  return null
}

/** Reads `git status --porcelain=v2 --branch --show-stash` and `git log -1 LAST_COMMIT_FORMAT` output. */
export function parseGit(status: string, lastCommit: string, at: number): GitInfo {
  let oid = ''
  let head = ''
  let upstream: string | null = null
  let ahead = 0
  let behind = 0
  let stash = 0
  const files: GitFile[] = []
  for (const line of status.split('\n')) {
    if (!line) continue
    if (line.startsWith('# ')) {
      const [key = '', ...rest] = line.slice(2).split(' ')
      const value = rest.join(' ')
      if (key === 'branch.oid') oid = value
      else if (key === 'branch.head') head = value
      else if (key === 'branch.upstream') upstream = value
      else if (key === 'branch.ab') {
        const m = /\+(\d+) -(\d+)/.exec(value)
        if (m) {
          ahead = Number(m[1])
          behind = Number(m[2])
        }
      } else if (key === 'stash') stash = Number(value) || 0
      continue
    }
    const file = fileOf(line)
    if (file) files.push(file)
  }
  const [hash = '', subject = '', age = ''] = lastCommit.trim().split(SEP)
  const conflicted = files.filter(f => f.x === 'U' || f.y === 'U').length
  const untracked = files.filter(f => f.x === '?').length

  return {
    isRepo: true,
    branch: head === '(detached)' ? `detached at ${oid.slice(0, 7)}` : head,
    upstream,
    ahead,
    behind,
    staged: files.filter(f => f.x !== '.' && f.x !== '?' && f.x !== 'U').length,
    modified: files.filter(f => f.y !== '.' && f.y !== '?' && f.y !== 'U').length,
    untracked,
    conflicted,
    stash,
    // conflicts first, then staged, modified, untracked: what needs the person most comes first
    files: [...files].sort((a, b) => rank(a) - rank(b)),
    last: hash ? { hash, subject, age } : null,
    at,
  }
}

function rank(f: GitFile): number {
  if (f.x === 'U') return 0
  if (f.x !== '.' && f.x !== '?') return 1
  if (f.y !== '.' && f.y !== '?') return 2
  return 3
}

export const NOT_A_REPO = (at: number): GitInfo => ({
  isRepo: false,
  branch: '',
  upstream: null,
  ahead: 0,
  behind: 0,
  staged: 0,
  modified: 0,
  untracked: 0,
  conflicted: 0,
  stash: 0,
  files: [],
  last: null,
  at,
})

/** The two-letter mark a file row starts with: what `git status -s` would show. */
export function fileMark(f: GitFile): string {
  if (f.x === '?') return '??'
  return `${f.x === '.' ? ' ' : f.x}${f.y === '.' ? ' ' : f.y}`
}

/** The section's summary line: `3 staged · 5 modified · 2 untracked`, or `clean`. */
export function changeSummary(g: GitInfo): string {
  const parts = [
    g.conflicted > 0 ? `${g.conflicted} conflicted` : '',
    g.staged > 0 ? `${g.staged} staged` : '',
    g.modified > 0 ? `${g.modified} modified` : '',
    g.untracked > 0 ? `${g.untracked} untracked` : '',
    g.stash > 0 ? `${g.stash} stashed` : '',
  ].filter(Boolean)

  return parts.length > 0 ? parts.join(' · ') : 'clean'
}

/** Ahead/behind the upstream: `↑2 ↓1`, `in sync`, or `no upstream`. */
export function syncText(g: GitInfo): string {
  if (!g.upstream) return 'no upstream'
  if (g.ahead === 0 && g.behind === 0) return 'in sync'

  return [g.ahead > 0 ? `↑${g.ahead}` : '', g.behind > 0 ? `↓${g.behind}` : ''].filter(Boolean).join(' ')
}
