import { isOpen, type Ref, type Row } from './model.ts'
import type { LoopState } from './panels.ts'

const refOpen = (ref: Ref) => ref.state.toLowerCase() === 'open'
const byNumber = (a: Row, b: Row) => a.number - b.number
const TICKET_TYPES = ['Task', 'Bug']
const SEAT_SHORT = /no free sessions|no configured account|quota|account unavailable/i
type Waiting = { row: Row; reason: string }
const ceilingOf = (row: Row) => (row as Row & { ceiling_files?: string[] }).ceiling_files ?? []
const refName = (ref: Ref, repo: string) => {
  const name = ref.repository?.nameWithOwner ?? ''
  return `${name.toLowerCase() === repo.toLowerCase() ? '' : name}#${ref.number}`
}

function skipReason(row: Row, repo: string) {
  const type = row.type?.name
  if (!type || !TICKET_TYPES.includes(type)) return type ? `A ${type}, not a Task or Bug` : 'No type, not a Task or Bug'
  if (row.labels?.some((label) => label.name === 'later')) return 'Labelled later'
  if (row.card?.stage?.name === 'Needs you') return 'Card is Needs you'
  const status = row.card?.status?.name
  if (status !== 'Todo') return status ? `Card is ${status}, not Todo` : 'No card status, not Todo'
  if (!row.milestone) return 'No milestone'
  const refs = (row.blocked_by ?? []).filter(refOpen)
  return refs.length ? `Blocked by ${refs.map((ref) => refName(ref, repo)).join(', ')}` : null
}

export function nextUp(rows: Row[], repo = '') {
  const open = rows.filter(isOpen).sort(byNumber)
  const busy = new Map<string, number>()
  for (const row of open) if (row.leases.length) for (const file of ceilingOf(row)) busy.set(file, row.number)
  const next: Row[] = [], waiting: Waiting[] = []
  for (const row of open) {
    if (row.leases.length) continue
    const shared = ceilingOf(row).find((file) => busy.has(file))
    const reason = skipReason(row, repo) ?? (shared ? `Shares ${shared} with #${busy.get(shared)}` : null)
    if (reason) {
      if (!row.sub_issues.length) waiting.push({ row, reason })
      continue
    }
    next.push(row)
    for (const file of ceilingOf(row)) busy.set(file, row.number)
  }
  return { next, waiting }
}

export function nextUpNote(next: Row[], loop: LoopState | null, repo: string) {
  if (loop?.result?.paused) return 'The loop is paused, so it starts nothing.'
  if (!next.length) return 'Nothing is ready to start.'
  const seatless = loop?.result?.actions.some((a) => a.repository === repo && a.kind === 'start' && SEAT_SHORT.test(a.state))
  return seatless ? 'No free seat: these start when one frees.' : null
}
