import { isMerged, isOpen, type Row } from './model.ts'
import { kindOf, liveBlock, statusOf, type Kind } from './roadmap.ts'

const LEAD_LIMIT = 200
export const NO_TEXT = 'The question text is not available'

const FORWARD_WARNING = /^((?:Question|Stop) from .+? is still waiting to be forwarded)\. /
const ISSUE_PREFIX = /^#\d+:\s+/
const LABELLED = /^[*_#\s]*(?:decision|question)(?:\s+(?:needed|requested|required))?[*_]*\s*:[*_]*\s+(\S.*)$/i
const REQUEST = /^(?:please\s+)?(?:decide|approve|confirm|choose|pick|rule)\b/i
const ASKS = /\S\?[)"'`*_\]]*$/
const SENTENCE_END = /(?<=[.!?][)"'`*_\]]*)(?<!\b(?:e\.g|i\.e|vs|cf|no|approx)\.)\s+(?=[^\sa-z])/

export type Lead = { lead: string; full: string | null }
export type Note = Lead & { label: string | null; tone: 'you' | 'blk' | 'muted' }
export type Headline = { label: string; kind: Kind | 'done'; notes: Note[]; counters: string | null; warnings: string[]; question: boolean }

function blocksOf(text: string) {
  const prose = text.replace(/^\s*(`{3,}|~{3,})[^\n]*\n[\s\S]*?(?:\n\s*\1[^\n]*|$)/gm, '\n\n').replace(/^\s*>.*$/gm, '\n')
  return prose.split(/\n\s*\n|\n(?=\s*(?:[-*•]|\d+[.)])\s)/)
    .map((block) => block.replace(/^\s*(?:[-*•]|\d+[.)])\s+/, '').replace(/\s+/g, ' ').trim()).filter(Boolean)
}

function clip(text: string) {
  if (text.length <= LEAD_LIMIT) return text
  const space = text.lastIndexOf(' ', LEAD_LIMIT)
  return `${text.slice(0, space > LEAD_LIMIT / 2 ? space : LEAD_LIMIT)}…`
}

function decisionIn(blocks: string[]) {
  const sentences = blocks.flatMap((block) => block.split(SENTENCE_END))
  const labelled = sentences.map((sentence) => LABELLED.exec(sentence)?.[1]).find(Boolean)
  return labelled ?? sentences.find((s) => ASKS.test(s)) ?? sentences.find((s) => REQUEST.test(s))
}

function leadFrom(text: string, pick: (blocks: string[]) => string | undefined): Lead {
  const full = text.trim()
  const said = full.replace(ISSUE_PREFIX, '')
  const blocks = blocksOf(said)
  const lead = clip(pick(blocks) ?? blocks[0] ?? said.replace(/\s+/g, ' '))
  return { lead, full: lead === said ? null : full }
}

export const leadOf = (text: string) => leadFrom(text, decisionIn)
export const excerptOf = (text: string) => leadFrom(text, () => undefined)

export function questionsOf(row: Row) {
  return (row.waiting?.questions ?? []).flatMap(({ text }) => {
    if (!text?.trim()) return []
    const warning = FORWARD_WARNING.exec(text)
    return [{ ...leadOf(warning ? text.slice(warning[0].length) : text), warning: warning?.[1] ?? null }]
  })
}

export function headlineOf(row: Row, halt?: string | null): Headline {
  const kind = isOpen(row) ? kindOf(row) : 'done'
  const status = statusOf(row)
  const signals = row.signals ?? []
  const halted = halt ? [halt] : []
  if (!isOpen(row) && !isMerged(row)) return { label: 'Closed', kind, notes: [], counters: null, warnings: [...signals, ...halted], question: false }

  const notes: Note[] = []
  const asked = kind === 'you' ? questionsOf(row) : []
  const asking = kind === 'you' && (!!row.round?.asking || !!row.waiting?.questions.length)
  for (const { lead, full } of asked) notes.push({ lead, full, label: notes.length ? 'Another question' : null, tone: 'you' })
  if (!notes.length && status.step) notes.push({ ...excerptOf(status.step), label: null, tone: kind === 'you' ? 'you' : 'muted' })
  if (!notes.length && asking) notes.push({ lead: NO_TEXT, full: null, label: null, tone: 'you' })
  const block = isMerged(row) ? null : liveBlock(row)?.trim()
  if (block && block !== status.step?.trim()) notes.push({ ...excerptOf(block), label: notes.length ? 'Recorded block' : null, tone: 'blk' })

  const shown = [status.step, block].filter((text): text is string => !!text?.trim())
  return {
    label: status.label, kind, notes, counters: status.counters, question: asked.length > 0,
    warnings: [...asked.flatMap((q) => q.warning ?? []), ...signals.filter((signal) => !shown.some((text) => signal.endsWith(`: ${text.trim()}`))), ...halted],
  }
}
