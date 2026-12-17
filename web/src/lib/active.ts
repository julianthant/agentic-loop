import { awaitsOperator, holdLabel, isFeature, isOpen, isTicket, settled, type Ref, type Row } from './model.ts'
import { decisionNotes, excerptOf, type DecisionNote } from './attention.ts'
import { plannedKind } from './ticket-plan.ts'
import { nextUp } from './next-up.ts'
import { statusOf } from './roadmap.ts'

export type BoardStatus = 'Todo' | 'Blocked' | 'Active' | 'Waiting' | 'Held' | 'Done'
export const BUCKETS = ['Todo', 'Blocked', 'Waiting', 'Held'] as const
export type Bucket = typeof BUCKETS[number]
export type Entry = { row: Row; reason: string; decisions?: DecisionNote[] }
export type Group = { name: string; number: number | null; rows: Row[] }
export type ActiveView = { groups: Group[]; active: number; counts: Record<Bucket, Entry[]>; needsYou: Entry[] }

const STATUSES: BoardStatus[] = ['Todo', 'Blocked', 'Active', 'Waiting', 'Held', 'Done']
const byNumber = (a: Row, b: Row) => a.number - b.number
const labels = (row: Row) => (row.labels ?? []).map((label) => label.name)

export function boardStatus(row: Row): BoardStatus {
  if (!isOpen(row)) return 'Done'
  const kind = plannedKind(row)
  if (kind === 'run' || row.leases.length || row.round) return 'Active'
  if (kind === 'blk') return 'Blocked'
  if (kind === 'held') return 'Held'
  const name = row.card?.status?.name
  if (name === 'In Progress') return 'Active'
  if (name === 'Todo' && holdLabel(row)) return 'Held'
  return STATUSES.find((status) => status === name) ?? 'Todo'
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

function reasonOf(row: Row, bucket: Bucket, repo: string, queue: ReturnType<typeof nextUp>) {
  const step = briefStep(settled(row))
  if (bucket === 'Blocked') {
    const open = row.fleet_ticket?.blockers.join(', ') || openBlockers(row, repo)
    return open ? `Blocked by ${open}` : row.fleet_ticket?.reasons.join(' · ') || step || 'Blocked'
  }
  if (bucket === 'Waiting') {
    const open = row.attention?.state === 'waiting' && openBlockers(row, repo)
    const waits = labels(row).filter((name) => name.startsWith('wait:') && (name !== 'wait:operator' || awaitsOperator(row)))
    return [open && `Waiting for ${open}`, ...waits, step].filter(Boolean).join(' · ') || statusOf(row).label
  }
  if (bucket === 'Held') {
    const hold = holdLabel(row)
    return hold ? `Labelled ${hold}` : 'Held'
  }
  const next = queue.next.indexOf(row)
  if (next >= 0) return `Starts next, #${next + 1} in the queue`
  return queue.waiting.find((w) => w.row === row)?.reason ?? 'In the queue'
}

const briefStep = (row: Row) => {
  const step = row.card?.step?.text?.trim()
  return step ? excerptOf(step).lead : undefined
}

export function activeView(rows: Row[], repo: string): ActiveView {
  const tickets = rows.filter(isTicket).sort(byNumber)
  const queue = nextUp(rows, repo)
  const active = tickets.filter((row) => boardStatus(row) === 'Active')
  const groups: Group[] = []
  for (const row of active) {
    const number = row.milestone?.number ?? null
    const group = groups.find((g) => g.number === number)
    if (group) group.rows.push(row)
    else groups.push({ name: row.milestone?.title ?? 'No milestone', number, rows: [row] })
  }
  const counts = Object.fromEntries(BUCKETS.map((bucket) => [bucket,
    tickets.filter((row) => boardStatus(row) === bucket).map((row) => ({ row, reason: reasonOf(row, bucket, repo, queue) }))])) as Record<Bucket, Entry[]>
  const you = rows.filter((row) => !isFeature(row)).sort(byNumber).flatMap((row) => {
    const decisions = decisionNotes(row)
    return decisions.length ? [{ row, reason: decisions[0].lead, decisions }] : []
  })
  return { groups, active: active.length, counts, needsYou: you }
}
