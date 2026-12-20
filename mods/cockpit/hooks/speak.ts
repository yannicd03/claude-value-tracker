/**
 * The spoken summary: `<brief>…</brief>` at the end of a final answer, shown at the top of the
 * pane and read aloud through a local OpenAI-compatible TTS endpoint (`bin/speak.py`).
 */
import { editOutsideCode } from './tags'

const BRIEF = /<brief>([\s\S]*?)<\/brief>/g
/** An opened brief not yet closed: a reply still streaming. */
const OPEN_BRIEF = /<brief>[\s\S]*$/

/**
 * The reply's last brief, and the reply without any brief (a half-streamed one cut off too).
 * Only tags outside code count, so a reply that shows `<brief>` in a code block keeps it.
 */
export function extractBrief(text: string): { brief: string | null; text: string } {
  if (!text.includes('<brief>')) return { brief: null, text }
  let brief: string | null = null
  const out = editOutsideCode(text, (masked, restore) =>
    masked
      .replace(BRIEF, (_whole, inner: string) => {
        const said = restore(inner).trim()
        if (said) brief = said
        return ''
      })
      .replace(OPEN_BRIEF, ''),
  )
  if (out === text) return { brief, text }

  return { brief, text: out.replace(/\n{3,}/g, '\n\n').replace(/\s+$/, '') }
}

/**
 * Text as a voice should say it: Markdown marks, links and code dropped or reduced to their words.
 * The brief is asked for as plain prose; this catches what slips through.
 */
export function speakable(text: string): string {
  return text
    .replace(/```[\s\S]*?```/g, ' ')
    .replace(/<\/?(copy|reply|brief)>/g, '')
    .replace(/!?\[([^\]]*)\]\([^)]*\)/g, '$1')
    .replace(/https?:\/\/\S+/g, 'a link')
    .replace(/`([^`]*)`/g, '$1')
    .replace(/(\*\*|__|\*|_|~~)(?=\S)([^*_~]*?\S)\1/g, '$2')
    .replace(/^\s{0,3}(#{1,6}|[-*+]|\d+[.)]|>)\s+/gm, '')
    .replace(/\s+/g, ' ')
    .trim()
}

/** How the cockpit reaches the TTS endpoint and the player: the mod's options. */
export type Voice = {
  url: string
  model: string
  /** Empty: the model's own default voice. */
  voice: string
  speed: number
  /** The player command; `{rate}` becomes the sample rate the endpoint reports. */
  player: string
}

export const DEFAULT_VOICE: Voice = {
  url: 'http://127.0.0.1:8080/v1/audio/speech',
  model: 'kokoro',
  voice: 'af_heart',
  speed: 1,
  player: 'pw-play --raw --format s16 --rate {rate} --channels 1 -',
}

/** The options as the manifest declares them (strings), read into a Voice; bad values fall back. */
export function voiceFromOptions(options: Record<string, unknown>): Voice {
  const str = (key: string, fallback: string) => {
    const v = options[key]
    return typeof v === 'string' && v.trim() ? v.trim() : fallback
  }
  const speed = Number.parseFloat(str('ttsSpeed', '1'))

  return {
    url: str('ttsUrl', DEFAULT_VOICE.url),
    model: str('ttsModel', DEFAULT_VOICE.model),
    voice: typeof options.ttsVoice === 'string' ? options.ttsVoice.trim() : DEFAULT_VOICE.voice,
    speed: Number.isFinite(speed) && speed >= 0.25 && speed <= 4 ? speed : 1,
    player: str('ttsPlayer', DEFAULT_VOICE.player),
  }
}

/** The client's command line: `python3 -I speak.py …`, the text going to its stdin. */
export function speakArgv(script: string, v: Voice): string[] {
  const argv = ['python3', '-I', script, '--url', v.url, '--model', v.model, '--speed', String(v.speed), '--player', v.player]
  if (v.voice) argv.push('--voice', v.voice)

  return argv
}

/** The voices endpoint next to the speech one: `/v1/audio/speech` → `/v1/audio/voices?model=…`. */
export function voicesUrl(v: Voice): string {
  return `${v.url.replace(/\/speech\/?$/, '/voices')}?model=${encodeURIComponent(v.model)}`
}
