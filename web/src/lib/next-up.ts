import { awaitsOperator, holdLabel, isOpen, type Ref, type Row } from './model.ts'

const refOpen = (ref: Ref) => ref.state.toLowerCase() === 'open'
const byNumber = (a: Row, b: Row) => a.number - b.number
const TICKET_TYPES = ['Task', 'Bug']
type Waiting = { row: Row; reason: string }
const ceilingOf = (row: Row) => (row as Row & { ceiling_files?: string[] }).ceiling_files ?? []
const refName = (ref: Ref, repo: string) => {
  const name = ref.repository?.nameWithOwner ?? ''
  return `${name.toLowerCase() === repo.toLowerCase() ? '' : name}#${ref.number}`
}

function skipReason(row: Row, repo: string) {
  if (row.fleet_ticket) {
    const ticket = row.fleet_ticket
    if (!ticket.selected) return 'Not activated'
    if (ticket.status !== 'ready') return ticket.reasons.join(' · ') || ticket.status
    if (ticket.rank == null) return 'Waiting for execution admission'
    return null
  }
  const type = row.type?.name
  if (!type || !TICKET_TYPES.includes(type)) return type ? `A ${type}, not a Task or Bug` : 'No type, not a Task or Bug'
  const hold = holdLabel(row)
  if (hold) return `Labelled ${hold}`
  if (row.card?.stage?.name === 'Needs you') return row.attention && !awaitsOperator(row) ? 'Fleet has not cleared the answered card' : 'Card is Needs you'
  const status = row.card?.status?.name
  if (status !== 'Todo') return status ? `Card is ${status}, not Todo` : 'No card status, not Todo'
  if (!row.milestone) return 'No milestone'
  const refs = (row.blocked_by ?? []).filter(refOpen)
  return refs.length ? `Blocked by ${refs.map((ref) => refName(ref, repo)).join(', ')}` : null
}

export function nextUp(rows: Row[], repo = '') {
  const open = rows.filter(isOpen).sort((a, b) => (a.fleet_ticket?.rank ?? Infinity) - (b.fleet_ticket?.rank ?? Infinity) || byNumber(a, b))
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
