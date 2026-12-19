import { fleetWait, holdLabel, isFeature, isOpen, isTicket, personWait, settled, type Ref, type Row } from './model.ts'
import { decisionNotes, excerptOf, headlineOf, questionsOf, type DecisionNote, type Headline } from './attention.ts'
import { activeTicket, displayKind, plannedKind } from './ticket-plan.ts'
import { nextUp } from './next-up.ts'
import { KIND_LABEL, statusOf, ticketKind, type Kind } from './roadmap.ts'
import { stepNow } from './standing.ts'

export type BoardStatus = 'Todo' | 'Blocked' | 'Active' | 'Waiting' | 'Held' | 'Done'
export type Entry = { row: Row; reason: string; decisions?: DecisionNote[] }
export type Group = { name: string; number: number | null; rows: Row[] }
export type ActiveView = { groups: Group[]; active: number; counts: Record<Kind, Entry[]>; needsYou: Entry[] }

const STATUSES: BoardStatus[] = ['Todo', 'Blocked', 'Active', 'Waiting', 'Held', 'Done']
const byNumber = (a: Row, b: Row) => a.number - b.number

export function boardStatus(row: Row): BoardStatus {
  if (!isOpen(row)) return 'Done'
  if (activeTicket(row)) return 'Active'
  const kind = plannedKind(row)
  if (kind === 'blk') return 'Blocked'
  if (kind === 'held') return 'Held'
  const name = row.card?.status?.name
  if (name === 'Todo' && holdLabel(row)) return 'Held'
  return STATUSES.find((status) => status === name) ?? 'Todo'
}

export type TicketStatus = Pick<Headline, 'kind' | 'label'> & { detail?: string }
export function ticketStatus(row: Row, head = headlineOf(row)): TicketStatus {
  if (!isOpen(row) || head.kind === 'done') return { kind: 'done', label: 'Done' }
  const kind = displayKind(row, head.kind)
  if (!activeTicket(row)) return { kind, label: KIND_LABEL[kind] }
  if (kind === 'you') return { kind, label: KIND_LABEL.you, detail: head.label === KIND_LABEL.you ? 'Waiting on operator' : head.label }
  return { kind, label: head.kind === 'ready' ? KIND_LABEL[kind] : head.label }
}

export function featureReadiness(feature: Row, tickets: Row[]) {
  const open = tickets.filter(isOpen)
  if (!open.length) return tickets.length || !isOpen(feature) ? 'done' : ticketKind(feature)
  const kinds = open.map(ticketKind)
  return (['you', 'run', 'wait', 'ready', 'blk', 'held'] as const).find(kind => kinds.includes(kind)) ?? 'held'
}

const refName = (ref: Ref, repo: string) => {
  const name = ref.repository?.nameWithOwner ?? ''
  return `${name.toLowerCase() === repo.toLowerCase() ? '' : name}#${ref.number}`
}

const openBlockers = (row: Row, repo: string) => {
  const recorded = (row.attention?.blockers ?? []).map((ref): Ref => ({ number: ref.number, state: 'open', repository: { nameWithOwner: ref.repository } }))
  const refs = [...(row.blocked_by ?? []).filter((ref) => ref.state.toLowerCase() === 'open'), ...recorded]
  return [...new Map(refs.map((ref) => refName(ref, repo)).map((name) => [name.toLowerCase(), name])).values()].join(', ')
}

function reasonOf(row: Row, kind: Kind, repo: string, queue: ReturnType<typeof nextUp>) {
  const step = briefStep(settled(row))
  if (kind === 'blk') {
    const open = row.fleet_ticket?.blockers.join(', ') || openBlockers(row, repo)
    return open ? `Waits on ${open}` : row.fleet_ticket?.reasons.join(' · ') || step || KIND_LABEL.blk
  }
  if (kind === 'wait' && row.parked) return row.parked
  if (kind === 'you') return decisionNotes(row)[0]?.lead ?? questionsOf(row)[0]?.lead ?? statusOf(row).label
  if (kind === 'run') return step || statusOf(row).label
  if ((kind === 'held' || kind === 'wait') && row.card?.status?.name === 'Waiting') return step || decisionNotes(row)[0]?.lead || statusOf(row).label
  if (kind === 'held' || kind === 'wait') {
    const hold = holdLabel(row)
    return hold ? `Labelled ${hold}` : step || row.fleet_ticket?.reasons.join(' · ') || row.fleet_ticket?.pulls.join(', ') || KIND_LABEL[kind]
  }
  if (row.not_started) return excerptOf(row.not_started).lead
  const next = queue.next.indexOf(row)
  if (next >= 0) return `Starts next, #${next + 1} in the queue`
  return queue.waiting.find((w) => w.row === row)?.reason ?? 'In the queue'
}

const briefStep = (row: Row) => {
  const step = stepNow(row, row.card?.step?.text?.trim())
  return step ? excerptOf(step).lead : undefined
}

export function activeView(rows: Row[], repo: string): ActiveView {
  const tickets = rows.filter(row => isOpen(row) && isTicket(row)).sort(byNumber)
  const queue = nextUp(rows, repo)
  const active = tickets.filter((row) => boardStatus(row) === 'Active')
  const groups: Group[] = []
  for (const row of active) {
    const number = row.milestone?.number ?? null
    const group = groups.find((g) => g.number === number)
    if (group) group.rows.push(row)
    else groups.push({ name: row.milestone?.title ?? 'No milestone', number, rows: [row] })
  }
  const counts: ActiveView['counts'] = { you: [], run: [], blk: [], wait: [], held: [], ready: [] }
  for (const row of tickets) {
    const { kind } = ticketStatus(row)
    if (kind !== 'done') counts[kind].push({ row, reason: reasonOf(row, kind, repo, queue) })
  }
  const you = rows.filter((row) => !isFeature(row)).sort(byNumber).flatMap((row) => {
    const step = row.card?.step?.text?.trim()
    const passive = !row.round && !row.leases.length && !row.waiting?.questions.length && personWait(step)
    const decisions = decisionNotes(row).filter(({ id }) => !passive || (id !== 'card' && id !== `wait:${step}`))
    if (decisions.length) return [{ row, reason: decisions[0].lead, decisions }]
    if (!isOpen(row) || fleetWait(row) !== 'Worker question') return []
    const asked = questionsOf(row).map((question, i) => ({ ...question, id: `question:${i}` }))
    return asked.length ? [{ row, reason: asked[0].lead, decisions: asked }] : []
  })
  return { groups, active: active.length, counts, needsYou: you }
}
