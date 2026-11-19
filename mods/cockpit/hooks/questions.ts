import type { OpenQuestion } from '../types'

/** Open questions kept at most, newest first. */
export const MAX_QUESTIONS = 8
/** A question older than this is no longer shown. */
export const QUESTION_TTL_MS = 24 * 60 * 60 * 1000
const MAX_QUESTION = 120
const MAX_REPLY = 12000
const MAX_TYPED = 4000

export const QUESTIONS_SYSTEM = `You track which questions a coding assistant asked its user are still waiting for the user.
Answer with JSON only, no prose and no code fence: {"answered": string[], "new": string[]}
- answered: the labels (Q1, Q2, ...) of <open_questions> that the user's messages answered, declined or made moot, or that the reply itself settled. [] if none or unsure.
- new: questions the reply asks the user that still need the user's input: a decision, a preference, a fact only the user knows. Leave out rhetorical questions, offers like "let me know if...", and questions the reply answers itself. Skip ones already in <open_questions>. Each short and self-contained (understandable without the reply), at most 120 characters. [] if none.
Use only what the texts say; never invent questions.`

function cutMiddle(text: string, max: number): string {
  return text.length <= max ? text : `${text.slice(0, max / 2)}\n[…]\n${text.slice(-max / 2)}`
}

/** The open questions labelled Q1..Qn, what the user typed since the last check, and the reply. */
export function questionsPrompt(open: OpenQuestion[], typed: string[], reply: string): string {
  const listed = open.map((q, i) => `Q${i + 1}: ${q.text}`).join('\n')
  const said = typed.map(t => cutMiddle(t.trim(), MAX_TYPED)).filter(Boolean).join('\n---\n')

  return `<open_questions>\n${listed}\n</open_questions>\n\n<user_messages>\n${said}\n</user_messages>\n\n<reply>\n${cutMiddle(reply, MAX_REPLY)}\n</reply>`
}

export type QuestionsAnswer = { answered: string[]; new: string[] }

/** The model's JSON answer, validated: labels `Qn` only, questions trimmed, cut to length, deduplicated. Null when it is not one. */
export function parseQuestions(text: string): QuestionsAnswer | null {
  const start = text.indexOf('{')
  const end = text.lastIndexOf('}')
  if (start < 0 || end <= start) return null
  let value: unknown
  try {
    value = JSON.parse(text.slice(start, end + 1))
  } catch {
    return null
  }
  if (typeof value !== 'object' || value === null || Array.isArray(value)) return null
  const v = value as Record<string, unknown>
  const strings = (x: unknown) => (Array.isArray(x) ? x.filter((s): s is string => typeof s === 'string') : [])
  const answered = [...new Set(strings(v.answered).map(s => s.trim().toUpperCase()).filter(s => /^Q\d+$/.test(s)))]
  const seen = new Set<string>()
  const asked = strings(v.new)
    .map(s => s.replace(/\s+/g, ' ').trim())
    .filter(s => s.length > 0)
    .map(s => (s.length > MAX_QUESTION ? `${s.slice(0, MAX_QUESTION - 1)}…` : s))
    .filter(s => {
      const key = normalize(s)
      if (!key || seen.has(key)) return false
      seen.add(key)
      return true
    })
    .slice(0, MAX_QUESTIONS)

  return { answered, new: asked }
}

/** A question as compared: lowercase, letters and digits only. */
export function normalize(text: string): string {
  return text.toLowerCase().replace(/[^a-z0-9äöüß]+/g, ' ').trim()
}

/** The questions the labels name (`Q1` is the first listed to the model), and the rest. */
export function splitAnswered(sent: OpenQuestion[], labels: string[]): { answered: OpenQuestion[]; kept: OpenQuestion[] } {
  const picked = new Set(labels.map(l => Number(l.slice(1)) - 1))

  return { answered: sent.filter((_, i) => picked.has(i)), kept: sent.filter((_, i) => !picked.has(i)) }
}

/**
 * The list after a check: the answered ones (by id, so questions added while
 * the check ran stay) dropped, the new ones ahead unless already open, newest
 * first, capped.
 */
export function applyQuestions(current: OpenQuestion[], answeredIds: Set<string>, incoming: string[], now: number): OpenQuestion[] {
  const kept = current.filter(q => !answeredIds.has(q.id))
  const seen = new Set(kept.map(q => normalize(q.text)))
  const added: OpenQuestion[] = []
  incoming.forEach((text, i) => {
    const key = normalize(text)
    if (!key || seen.has(key)) return
    seen.add(key)
    added.push({ id: `q${now}-${i}`, text, askedAt: now })
  })

  return [...added, ...kept].slice(0, MAX_QUESTIONS)
}

/** The questions still worth showing: asked within the last 24 hours. */
export function freshQuestions(list: OpenQuestion[], now: number): OpenQuestion[] {
  return list.filter(q => now - q.askedAt < QUESTION_TTL_MS)
}

/** What pressing a question appends to the prompt: a quote of it, for the answer to follow. */
export function answerPrompt(question: string, draft: string): string {
  const lead = `Re: "${question}" — `

  return draft.trim().length > 0 ? `\n\n${lead}` : lead
}
