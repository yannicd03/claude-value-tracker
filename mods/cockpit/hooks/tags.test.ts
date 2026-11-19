import { expect, test } from 'claude-code/testing'

import { type Segment, looksLikeCode, parseTags, replyText, segmentTags, tagKey } from './tags'

/** The segments as short strings: `md:<text>` and `btn:<n>:<label>`. */
function shape(segments: Segment[]): string[] {
  return segments.map(s => (s.type === 'markdown' ? `md:${s.text}` : `btn:${s.n}:${s.label}`))
}

test('the tags are found in order, with their values; the stripped text keeps their content', async () => {
  const text = 'Run <copy>npm test</copy> first. Ship it now?\n<reply>Yes, ship it</reply> <reply>No, wait for CI</reply>'
  const { links } = parseTags(text)
  expect(links).toEqual([
    { href: 'https://cockpit.invalid/copy/1', kind: 'copy', value: 'npm test' },
    { href: 'https://cockpit.invalid/reply/2', kind: 'reply', value: 'Yes, ship it' },
    { href: 'https://cockpit.invalid/reply/3', kind: 'reply', value: 'No, wait for CI' },
  ])
  expect(parseTags(text).text).toBe('Run `npm test` first. Ship it now?\nYes, ship it No, wait for CI')
  // the stripped text (what the questions check reads) marks code as code
  expect(parseTags('<copy>~/code/claude-cockpit</copy>').text).toBe('`~/code/claude-cockpit`')
  expect([looksLikeCode('YAN-520'), looksLikeCode('https://x.org/a'), looksLikeCode('git status'), looksLikeCode('yes please')]).toEqual([
    true,
    true,
    true,
    false,
  ])
})

test('a reply becomes Markdown and buttons: a tag inside a sentence keeps its text, its button on the next line', async () => {
  const text = 'Run <copy>npm test</copy> first. Ship it now?\n\n<reply>Yes, ship it</reply> <reply>No, wait for CI</reply>\n\nThanks.'
  expect(shape(segmentTags(text))).toEqual([
    'md:Run `npm test` first. Ship it now?',
    'btn:1:⧉ copy: npm test',
    'btn:2:↩ Yes, ship it',
    'btn:3:↩ No, wait for CI',
    'md:Thanks.',
  ])
  // a tag alone on its line, or a list bullet's, is only its button; prose copies stay plain
  expect(shape(segmentTags('Pick:\n- <reply>Yes</reply>\n- <reply>No</reply>\nName: <copy>Claude Cockpit</copy>'))).toEqual([
    'md:Pick:',
    'btn:1:↩ Yes',
    'btn:2:↩ No',
    'md:Name: Claude Cockpit',
    'btn:3:⧉ copy: Claude Cockpit',
  ])
  // a code span inside a tag is its value
  const span = segmentTags('<copy>`echo hi`</copy>')
  expect(span).toEqual([{ type: 'button', kind: 'copy', value: 'echo hi', n: 1, label: '⧉ copy: echo hi', isUsed: false }])
})

test('a copy that wraps a whole fence keeps the fence, its button under it', async () => {
  const fence = '```bash\ncd ~/code/claude-cockpit\nuv run cltrack forecast\n```'
  const text = `Then:\n<copy>\n${fence}\n</copy>\nDone.`
  expect(shape(segmentTags(text))).toEqual([`md:Then:\n${fence}`, 'btn:1:⧉ copy', 'md:Done.'])
  const button = segmentTags(text)[1]
  expect(button?.type === 'button' && button.value).toBe('cd ~/code/claude-cockpit\nuv run cltrack forecast')
  expect(parseTags(text).text).toBe(`Then:\n${fence}\nDone.`)
  // a reply around a fence, or a tag holding a fence among prose, is not a tag the cockpit draws
  expect(parseTags(`<reply>\n${fence}\n</reply>`).links).toEqual([])
  expect(parseTags(`<copy>see\n${fence}\n</copy>`).links).toEqual([])
})

test('tags inside a fence or a code span are left alone', async () => {
  const text = 'Write it like this:\n```xml\n<copy>ls</copy>\n<reply>yes</reply>\n```\nand `<copy>x</copy>` inline.'
  expect(segmentTags(text)).toEqual([{ type: 'markdown', text }])
  expect(parseTags(text)).toEqual({ text, links: [] })
})

test('no tags, lookalikes and unfinished tags leave the text as it is', async () => {
  for (const text of [
    'Plain reply, no tags.',
    'An <copy-button> element, <Copy>caps</Copy>, <copy attr="x">a</copy> and <reply/>.',
    'Streaming: <reply>Yes, do',
    '<copy></copy> and <reply>   </reply>',
  ]) {
    expect(segmentTags(text)).toEqual([{ type: 'markdown', text }])
    expect(parseTags(text)).toEqual({ text, links: [] })
  }
})

test('a reply goes after a draft on its own line', async () => {
  expect(replyText('Yes', '')).toBe('Yes')
  expect(replyText('Yes', 'my draft')).toBe('\nYes')
})

test('a pressed tag shows a check mark instead of its icon', async () => {
  const text = 'Run <copy>df -h</copy>.\n\nWhich?\n<reply>Yes</reply>\n<reply>No</reply>\n\n<copy>\n```text\nHey Sam\n```\n</copy>'
  const used = new Set([tagKey('copy', 'df -h'), tagKey('reply', 'Yes'), tagKey('copy', 'Hey Sam')])
  expect(shape(segmentTags(text, (kind, value) => used.has(tagKey(kind, value))))).toEqual([
    'md:Run `df -h`.',
    'btn:1:✓ copied: df -h',
    'md:Which?',
    'btn:2:✓ Yes · in prompt',
    'btn:3:↩ No',
    'md:```text\nHey Sam\n```',
    'btn:4:✓ copied',
  ])
  // unpressed by default
  expect(shape(segmentTags(text))[1]).toBe('btn:1:⧉ copy: df -h')
})
