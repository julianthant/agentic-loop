import { awaitsOperator, decisionsOf, fleetWait, isMerged, isOpen, personWait, type Row } from './model.ts'
import { kindOf, liveBlock, statusOf, type Kind } from './roadmap.ts'

const LEAD_LIMIT = 200
export const NO_TEXT = 'The question text is not available'

const FORWARD_WARNING = /^((?:Question|Stop) from .+? is still waiting to be forwarded)\. /
const ISSUE_PREFIX = /^#\d+:\s+/
const LABELLED = /^[*_#\s]*(?:decision|question)(?:\s+(?:needed|requested|required))?[*_]*\s*:[*_]*\s+(\S.*)$/i
const REQUEST = /^(?:please\s+)?(?:decide|approve|confirm|choose|pick|rule)\b/i
const RECOMMENDATION = /(?:^|[.!?)\]"'`*_]\s+)[*_#]*(?:recommendation|recommended)\b[^:.?!]{0,30}:[*_]*\s+(\S.*)$/i
const RECOMMENDS = /^(?:I|we)(?:['’]d| would)?\s+recommend\b/i
const ASKS = /\S\?[)"'`*_\]]*$/
const SENTENCE_END = /(?<=[.!?][)"'`*_\]]*)(?<!\b(?:e\.g|i\.e|vs|cf|no|approx)\.)\s+(?=[^\sa-z])/

export type Lead = { lead: string; full: string | null }
export type Note = Lead & { label: string | null; tone: 'you' | 'blk' | 'muted' }
export type Headline = { label: string; kind: Kind | 'done'; notes: Note[]; counters: string | null; warnings: string[]; question: boolean; fleet: string | null }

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

const recommendationIn = (blocks: string[]) => blocks.map((block) => RECOMMENDATION.exec(block)?.[1]).find(Boolean) ??
  blocks.flatMap((block) => block.split(SENTENCE_END)).find((sentence) => RECOMMENDS.test(sentence))

function readQuestion(text: string) {
  const warning = FORWARD_WARNING.exec(text)
  const said = warning ? text.slice(warning[0].length) : text
  const recommended = recommendationIn(blocksOf(said.trim().replace(ISSUE_PREFIX, '')))
  const { lead, full } = leadOf(said)
  return { lead, full, warning: warning?.[1] ?? null, recommendation: recommended && !lead.includes(recommended) ? clip(recommended) : null }
}

export type DecisionNote = ReturnType<typeof readQuestion> & { id: string }
export const decisionNotes = (row: Row): DecisionNote[] => decisionsOf(row).map(({ id, text }) =>
  ({ id, ...(text?.trim() ? readQuestion(text) : { lead: NO_TEXT, full: null, warning: null, recommendation: null }) }))

export function questionsOf(row: Row) {
  const decided = new Set(decisionsOf(row).map(({ id }) => id))
  return (row.waiting?.questions ?? []).flatMap(({ id, text }) => (text?.trim() && !decided.has(id) ? [readQuestion(text)] : []))
}

const DELIVERY: Record<string, string> = {
  relay: 'Fleet has the answer and still has to relay it to the worker.',
  saved: 'The answer is saved and has not reached the worker yet.',
  pending: 'Fleet is about to wake the worker.',
  claimed: 'Fleet is waking the worker.',
  sent: 'Fleet sent the worker a wake and has no confirmation that it resumed.',
}

function trustWarning(row: Row) {
  const unsure = fleetWait(row) !== null
  if (row.attention?.state === 'stale') return unsure || awaitsOperator(row) ? ['The issue data is out of date, so this may already be settled'] : []
  return row.attention?.state === 'unknown' || (!row.attention && unsure) ? ['Tracking cannot confirm who has to act on this ticket'] : []
}

const SYNC_SECONDS = 90

function syncingWait(row: Row, now: number) {
  if (row.attention?.state !== 'unknown' || row.unknownSince == null || now - row.unknownSince >= SYNC_SECONDS ||
      row.round?.hold || row.round?.blocked || row.waiting?.question_hold || awaitsOperator(row)) return false
  const fresh = row.leases.some(lease => lease.harness?.liveness === 'live' && now - lease.updated_at < SYNC_SECONDS)
  return fresh && (row.waiting?.questions.some(q => !q.text) || row.labels?.some(label => label.name === 'wait:operator'))
}

export function headlineOf(row: Row, halt?: string | null, now = Date.now() / 1000): Headline {
  const kind = isOpen(row) ? kindOf(row) : 'done'
  const status = statusOf(row)
  const signals = row.signals ?? []
  const halted = halt ? [halt] : []
  if (!isOpen(row) && !isMerged(row)) return { label: 'Closed', kind, notes: [], counters: null, warnings: [...signals, ...halted], question: false, fleet: null }

  const syncing = syncingWait(row, now)
  const notes: Note[] = []
  const decisions = decisionNotes(row)
  const asked = isMerged(row) ? [] : questionsOf(row)
  for (const { lead, full, recommendation } of decisions) {
    notes.push({ lead, full, label: notes.length ? 'Another decision' : null, tone: 'you' })
    if (recommendation) notes.push({ lead: recommendation, full: null, label: 'Recommendation', tone: 'muted' })
  }
  for (const { lead, full } of asked) notes.push({ lead, full, label: decisions.length ? 'Worker question' : notes.length ? 'Another question' : null, tone: decisions.length ? 'muted' : 'you' })
  if (!notes.length && status.step) notes.push({ ...excerptOf(status.step), label: null, tone: 'muted' })
  if (!syncing && !notes.length && status.label === 'Worker question') notes.push({ lead: NO_TEXT, full: null, label: null, tone: 'you' })
  const block = isMerged(row) ? null : liveBlock(row)?.trim()
  if (block && block !== status.step?.trim() && !personWait(block) && !decisionsOf(row).some(({ text }) => text?.trim() === block))
    notes.push({ ...excerptOf(block), label: notes.length ? 'Recorded block' : null, tone: 'blk' })
  const delivery = isMerged(row) ? null : row.attention?.delivery
  const fleet = delivery ? DELIVERY[delivery] ?? `Answer delivery: ${delivery}` : status.label === 'Answered' ? 'This is settled and needs nothing from you.' : null
  if (fleet) notes.push({ lead: fleet, full: null, label: notes.length ? 'Delivery' : null, tone: 'muted' })

  const shown = [status.step, block, row.round?.blocked, row.card?.step?.text].filter((text): text is string => !!text?.trim())
  return {
    label: syncing ? 'Syncing status' : status.label, kind: syncing ? 'wait' : kind, notes, counters: status.counters, question: asked.length > 0 && !decisions.length, fleet,
    warnings: [...[...decisions, ...asked].flatMap((q) => q.warning ?? []), ...(syncing ? [] : trustWarning(row)),
      ...signals.filter((signal) => !shown.some((text) => signal.endsWith(`: ${text.trim()}`))), ...halted],
  }
}
