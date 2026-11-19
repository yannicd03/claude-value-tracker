/** Code points a terminal draws two cells wide: CJK, Hangul, fullwidth forms, emoji. */
const WIDE: Array<[number, number]> = [
  [0x1100, 0x115f],
  [0x2e80, 0x303e],
  [0x3041, 0x33ff],
  [0x3400, 0x4dbf],
  [0x4e00, 0x9fff],
  [0xa000, 0xa4cf],
  [0xac00, 0xd7a3],
  [0xf900, 0xfaff],
  [0xfe30, 0xfe4f],
  [0xff00, 0xff60],
  [0xffe0, 0xffe6],
  [0x1f300, 0x1f64f],
  [0x1f680, 0x1f6ff],
  [0x1f900, 0x1faff],
  [0x20000, 0x3fffd],
]

/** Combining marks and joiners, drawn in no cell of their own. */
const ZERO = /[̀-ͯ​-‏⃐-⃿︀-️]/

function cellsOf(ch: string): number {
  if (ZERO.test(ch)) return 0
  const cp = ch.codePointAt(0) ?? 0
  if (cp < 0x20) return 0

  return WIDE.some(([lo, hi]) => cp >= lo && cp <= hi) ? 2 : 1
}

/** The cells a one-line text takes on a terminal. */
export function displayWidth(text: string): number {
  let n = 0
  for (const ch of text) n += cellsOf(ch)

  return n
}

/**
 * A text cut to fit `width` cells on one line, ending in `…` when cut;
 * whitespace (newlines too) folded to single spaces first.
 */
export function fit(text: string, width: number): string {
  const flat = text.replace(/\s+/g, ' ').trim()
  if (displayWidth(flat) <= width) return flat
  if (width <= 1) return width === 1 ? '…' : ''
  let out = ''
  let used = 0
  for (const ch of flat) {
    const w = cellsOf(ch)
    if (used + w > width - 1) break
    out += ch
    used += w
  }

  return `${out.trimEnd()}…`
}
