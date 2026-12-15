import { isOpen, type Ref, type Row } from './model.ts'
import { NO_TEXT, excerptOf, questionsOf } from './attention.ts'
import { nextUp } from './next-up.ts'
import { isFeature } from './roadmap.ts'

export type BoardStatus = 'Todo' | 'Blocked' | 'Active' | 'Waiting' | 'Held' | 'Done'
export const BUCKETS = ['Todo', 'Blocked', 'Waiting', 'Held'] as const
export type Bucket = typeof BUCKETS[number]
export type Entry = { row: Row; reason: string }
export type Group = { name: string; number: number | null; rows: Row[] }
export type ActiveView = { groups: Group[]; active: number; counts: Record<Bucket, Entry[]>; needsYou: Entry[] }

const STATUSES: BoardStatus[] = ['Todo', 'Blocked', 'Active', 'Waiting', 'Held', 'Done']
const HOLD_LABELS = ['held', 'later']
const byNumber = (a: Row, b: Row) => a.number - b.number
const labels = (row: Row) => (row.labels ?? []).map((label) => label.name)

export function boardStatus(row: Row): BoardStatus {
  if (!isOpen(row)) return 'Done'
  const name = row.card?.status?.name
  if (name === 'In Progress') return 'Active'
  return STATUSES.find((status) => status === name) ?? 'Todo'
}

const refName = (ref: Ref, repo: string) => {
  const name = ref.repository?.nameWithOwner ?? ''
  return `${name.toLowerCase() === repo.toLowerCase() ? '' : name}#${ref.number}`
}

function reasonOf(row: Row, bucket: Bucket, repo: string, queue: ReturnType<typeof nextUp>) {
  const step = briefStep(row)
  if (bucket === 'Blocked') {
    const open = (row.blocked_by ?? []).filter((ref) => ref.state.toLowerCase() === 'open')
    return open.length ? `Blocked by ${open.map((ref) => refName(ref, repo)).join(', ')}` : step || 'Blocked'
  }
  if (bucket === 'Waiting') return [...labels(row).filter((name) => name.startsWith('wait:')), step].filter(Boolean).join(' · ') || 'Waiting'
  if (bucket === 'Held') {
    const hold = labels(row).find((name) => HOLD_LABELS.includes(name))
    return hold ? `Labelled ${hold}` : 'Held'
  }
  const next = queue.next.indexOf(row)
  if (next >= 0) return `Starts next, #${next + 1} in the queue`
  return queue.waiting.find((w) => w.row === row)?.reason ?? 'In the queue'
}

const decisionOf = (row: Row) => questionsOf(row)[0]?.lead ?? (row.waiting?.questions.length ? NO_TEXT : null)
const briefStep = (row: Row) => {
  const step = row.card?.step?.text?.trim()
  return step ? excerptOf(step).lead : undefined
}

function needsYou(row: Row): string | null {
  if (!isOpen(row)) return null
  const decision = decisionOf(row)
  if (decision) return decision
  return labels(row).includes('wait:operator') ? briefStep(row) ?? 'wait:operator' : null
}

export function activeView(rows: Row[], repo: string): ActiveView {
  const tickets = rows.filter((row) => !isFeature(row)).sort(byNumber)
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
  const you = tickets.flatMap((row) => {
    const reason = needsYou(row)
    return reason ? [{ row, reason }] : []
  })
  return { groups, active: active.length, counts, needsYou: you }
}
