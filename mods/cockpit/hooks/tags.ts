/**
 * `<copy>…</copy>` and `<reply>…</reply>` in Claude's replies: found outside
 * code (a fence, an inline code span), and turned into links the cockpit
 * answers. A tag that wraps a whole fence counts; one inside code does not.
 */

export type TagKind = 'copy' | 'reply'

/** One tag found: the link it becomes, and the text a press copies or sends. */
export type TagLink = { href: string; kind: TagKind; value: string }

export type Tagged = { text: string; links: TagLink[] }

/** Where the cockpit's links point; `.invalid` never resolves, should a surface open one. */
export const TAG_ORIGIN = 'https://cockpit.invalid'

const FENCE_OPEN = /^ {0,3}(`{3,}|~{3,})/
const CODE_SPAN = /(`+)(?!`)([\s\S]*?[^`])\1(?!`)/g
const TAG = /<(copy|reply)>([\s\S]*?)<\/\1>/g
/** A masked fence or code span: private-use marks around its index. */
const MASK = /(\d+)/g
const ONE_MASK = /^(\d+)$/

type Masked = { kind: 'fence' | 'span'; raw: string; body: string }

/** The text with every fence and inline code span replaced by a mark, and what each mark stands for. */
function mask(text: string): { masked: string; parts: Masked[] } {
  const parts: Masked[] = []
  const mark = (part: Masked) => `${parts.push(part) - 1}`
  const out: string[] = []
  let prose: string[] = []
  const flush = () => {
    if (prose.length === 0) return
    out.push(prose.join('\n').replace(CODE_SPAN, (raw, _ticks: string, body: string) => mark({ kind: 'span', raw, body: body.replace(/^ (.*) $/s, '$1') })))
    prose = []
  }
  const lines = text.split('\n')
  for (let i = 0; i < lines.length; i++) {
    const open = FENCE_OPEN.exec(lines[i] ?? '')
    if (!open) {
      prose.push(lines[i] ?? '')
      continue
    }
    flush()
    const fence = open[1] ?? '```'
    const close = new RegExp(`^ {0,3}${fence[0] === '`' ? '`' : '~'}{${fence.length},}\\s*$`)
    let end = i + 1
    while (end < lines.length && !close.test(lines[end] ?? '')) end++
    // An unclosed fence (a reply still streaming) runs to the end.
    const block = lines.slice(i, Math.min(end + 1, lines.length))
    const body = lines.slice(i + 1, Math.min(end, lines.length))
    out.push(mark({ kind: 'fence', raw: block.join('\n'), body: body.join('\n') }))
    i = end
  }
  flush()

  return { masked: out.join('\n'), parts }
}

function unmask(text: string, parts: Masked[]): string {
  return text.replace(MASK, (_m, n: string) => parts[Number(n)]?.raw ?? '')
}

/**
 * The text rewritten outside its fences and inline code spans: `edit` sees them masked,
 * and `restore` gives back the original of any piece it keeps aside.
 */
export function editOutsideCode(text: string, edit: (masked: string, restore: (piece: string) => string) => string): string {
  const { masked, parts } = mask(text)
  const restore = (piece: string) => unmask(piece, parts)

  return restore(edit(masked, restore))
}

/** A code span for `value` that its own backticks cannot close early. */
function codeSpan(value: string): string {
  const longest = Math.max(0, ...[...value.matchAll(/`+/g)].map(m => m[0].length))
  const ticks = '`'.repeat(longest + 1)
  const pad = value.startsWith('`') || value.endsWith('`') ? ' ' : ''

  return `${ticks}${pad}${value}${pad}${ticks}`
}

const COMMANDS = /^(git|gh|npm|npx|pnpm|yarn|node|uv|uvx|python3?|pip|claude|cd|ls|cat|curl|wget|bash|sh|zsh|docker|make|chezmoi|ssh|scp|rsync|sudo|systemctl|journalctl|kill|tail|grep|rg|find|export|source|df|du|ps|free|mkdir|cp|mv|tmux|herdr|apt|nvidia-smi)\b/

/** Whether a copied value reads as code (a command, a path, a URL, an id) rather than prose. */
export function looksLikeCode(value: string): boolean {
  const v = value.trim()
  if (COMMANDS.test(v) || /^[~./$]/.test(v)) return true

  return !/\s/.test(v) && /[/.:=_~$\-\d]/.test(v)
}

type Found = { kind: TagKind; value: string; display: 'text' | 'code' | 'fence'; fence?: string }

/** Walks the tags outside code, numbering them in order; `draw` says what each becomes. */
function walk(text: string, draw: (found: Found, href: string) => string): Tagged {
  if (!text.includes('<copy>') && !text.includes('<reply>')) return { text, links: [] }
  const { masked, parts } = mask(text)
  const links: TagLink[] = []
  const out = masked.replace(TAG, (whole, kind: TagKind, inner: string) => {
    const trimmed = inner.trim()
    const only = ONE_MASK.exec(trimmed)
    const part = only ? parts[Number(only[1])] : undefined
    let found: Found
    if (part?.kind === 'fence') {
      if (kind !== 'copy') return whole
      found = { kind, value: part.body, display: 'fence', fence: part.raw }
    } else if (part?.kind === 'span') {
      found = { kind, value: part.body, display: kind === 'copy' ? 'code' : 'text' }
    } else {
      // A tag that holds a fence among other text is not one the cockpit can draw.
      if (parts.some((p, n) => p.kind === 'fence' && trimmed.includes(`${n}`))) return whole
      const value = unmask(trimmed, parts)
      if (!value.trim()) return whole
      found = { kind, value, display: kind === 'copy' && looksLikeCode(value) ? 'code' : 'text' }
    }
    const href = `${TAG_ORIGIN}/${kind}/${links.length + 1}`
    links.push({ href, kind, value: found.value })

    return draw(found, href)
  })

  return links.length === 0 ? { text, links } : { text: unmask(out, parts), links }
}

/** The tags found, and the text with them removed (their content kept, a code-like copy as code). */
export function parseTags(text: string): Tagged {
  return walk(text, found => (found.display === 'fence' ? found.fence ?? '' : found.display === 'code' ? codeSpan(found.value) : found.value))
}

/** One clicked tag's identity: the same value in two replies is the same tag. */
export function tagKey(kind: TagKind, value: string): string {
  return `${kind}\u0000${value}`
}

/** One piece of a tagged reply as the transcript draws it: Markdown, or one tag's button. */
export type Segment =
  | { type: 'markdown'; text: string }
  | { type: 'button'; kind: TagKind; value: string; n: number; label: string; isUsed: boolean }

const MARK = /\uE100(\d+)\uE101/g

/** A button's label: what a press does, and once pressed, that it did. */
function buttonLabel(kind: TagKind, value: string, wholeFence: boolean, used: boolean): string {
  const shown = value.replace(/\s+/g, ' ').trim()
  if (kind === 'reply') return used ? `✓ ${shown} · in prompt` : `↩ ${shown}`
  if (wholeFence) return used ? '✓ copied' : '⧉ copy'

  return used ? `✓ copied: ${shown}` : `⧉ copy: ${shown}`
}

/**
 * The reply cut into Markdown and buttons, one button per tag. A terminal
 * that cannot draw hyperlinks (tmux, herdr) prints a link as `text (url)` and
 * keeps the click for itself, so the tags are drawn as buttons, which every
 * surface answers. A tag alone on its line (a list bullet aside) becomes its
 * button there; one inside a sentence keeps its text in place, as code for a
 * code-like copy, and gets its button on the line after. A copied fence keeps
 * the fence, its button under it.
 */
export function segmentTags(text: string, isUsed: (kind: TagKind, value: string) => boolean = () => false): Segment[] {
  const found: Array<{ kind: TagKind; value: string; inline: string; wholeFence: boolean }> = []
  const marked = walk(text, (f, _href) => {
    const n = found.length
    found.push({ kind: f.kind, value: f.value, inline: f.display === 'code' ? codeSpan(f.value) : f.value, wholeFence: f.display === 'fence' })
    const mark = `\uE100${n}\uE101`

    return f.display === 'fence' ? `${f.fence ?? ''}\n${mark}` : mark
  })
  if (found.length === 0) return [{ type: 'markdown', text }]

  const segments: Segment[] = []
  let prose: string[] = []
  const flush = () => {
    const chunk = prose.join('\n').replace(/^\n+|\n+$/g, '')
    if (chunk.trim()) segments.push({ type: 'markdown', text: chunk })
    prose = []
  }
  const button = (n: number) => {
    const f = found[n]
    if (!f) return
    const used = isUsed(f.kind, f.value)
    segments.push({ type: 'button', kind: f.kind, value: f.value, n: n + 1, label: buttonLabel(f.kind, f.value, f.wholeFence, used), isUsed: used })
  }
  for (const line of marked.text.split('\n')) {
    const marks = [...line.matchAll(MARK)].map(m => Number(m[1]))
    if (marks.length === 0) {
      prose.push(line)
      continue
    }
    const rest = line.replace(MARK, '').replace(/^\s*(?:[-*+]|\d+[.)])?\s*/, '').trim()
    if (rest.length > 0) prose.push(line.replace(MARK, (_m, n: string) => found[Number(n)]?.inline ?? ''))
    flush()
    for (const n of marks) button(n)
  }
  flush()

  return segments
}

/** The text a reply link appends to the prompt box: on a new line after a draft. */
export function replyText(value: string, draft: string): string {
  return draft.trim().length > 0 ? `\n${value}` : value
}
