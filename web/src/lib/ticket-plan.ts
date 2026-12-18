import type { Kind } from './roadmap.ts'
import { awaitsOperator, holdLabel, isMerged, isOpen, type Lease, type Row } from './model.ts'

export type FleetTicket = {
  selected?: boolean
  priority?: number
  rank?: number | null
  issues: number[]
  batch_label: string | null
  feature: number | null
  milestone: number | null
  status: 'ready' | 'blocked' | 'active' | 'held' | 'check'
  blockers: string[]
  reasons: string[]
  pulls: string[]
  branch: string
  commits: string[]
  pr_title: string
  pr_body: string
}

export const unlistedRow = (repo: string, number: number, leases: Lease[]): Row => ({
  number, title: `Issue #${number} is not in the issue list`, state: 'open', html_url: `https://github.com/${repo}/issues/${number}`,
  milestone: null, parent: null, sub_issues: [], card: null, leases,
})

export const READINESS = ['ready', 'blk', 'held'] as const
type Readiness = typeof READINESS[number]

export function readiness(row: Row): Readiness {
  const ticket = row.fleet_ticket
  const card = row.card?.status?.name
  if (ticket?.blockers.length || ticket?.status === 'blocked' || row.attention?.blockers.length ||
      Object.values(row.states ?? {}).includes('open') || row.blocked_by?.some(ref => ref.state.toLowerCase() === 'open') || card === 'Blocked') return 'blk'
  if (row.round?.blocked && !row.round.hold && !awaitsOperator(row) && !row.parked && !/^waiting on:/i.test(row.round.blocked)) return 'blk'
  if (ticket ? ticket.status !== 'ready' : !card) return 'held'
  if (row.leases.length || row.round || row.parked || row.batch || holdLabel(row) || isMerged(row) ||
      row.waiting?.questions.length || awaitsOperator(row) || row.card?.stage?.name === 'Needs you' ||
      (row.attention && row.attention.state !== 'none') || (card && card !== 'Todo')) return 'held'
  return 'ready'
}

export function plannedKind(row: Row) {
  const ticket = row.fleet_ticket
  if (!ticket || row.round || row.leases.length) return
  if (ticket.status === 'active') return 'run'
  if (ticket.status === 'check' || ticket.status === 'blocked') return 'blk'
  if (!ticket.selected || ticket.status === 'held') return 'held'
}

export function activeTicket(row: Row) {
  const planned = plannedKind(row)
  if (planned) return planned === 'run'
  const status = row.card?.status?.name
  return !!(row.round || row.leases.length || status === 'In Progress' || status === 'Active')
}

const SYNC_SECONDS = 90

export function syncingWait(row: Row, now: number) {
  if (row.attention?.state !== 'unknown' || row.unknownSince == null || now - row.unknownSince >= SYNC_SECONDS ||
      row.round?.hold || row.round?.blocked || row.waiting?.question_hold || awaitsOperator(row)) return false
  const fresh = row.leases.some(lease => lease.harness?.liveness === 'live' && now - lease.updated_at < SYNC_SECONDS)
  return fresh && (row.waiting?.questions.some(q => !q.text) || row.labels?.some(label => label.name === 'wait:operator'))
}

export function displayKind(row: Row, live: Kind): Kind {
  if (!activeTicket(row)) return readiness(row)
  if (syncingWait(row, Date.now() / 1000)) return 'wait'
  if (live === 'ready') return 'run'
  if (live === 'run' && row.round?.state === 'ci_failed') return 'blk'
  return live
}

export function ticketGroups(by: Map<number, Row>) {
  const milestones = new Map<number | null, Map<number | null, FleetTicket[]>>()
  const seen = new Set<number>()
  const tracking: Row[] = []
  let total = 0
  let issues = 0
  for (const row of by.values()) {
    if (row.tracking_ticket && isOpen(row)) tracking.push(row)
    const ticket = row.fleet_ticket
    if (!ticket || seen.has(ticket.issues[0])) continue
    seen.add(ticket.issues[0])
    const features = milestones.get(ticket.milestone) ?? new Map<number | null, FleetTicket[]>()
    const standalone = row.contract?.record === 'standalone' || row.contract?.parent.status === 'missing'
    const key = ticket.feature ?? (standalone ? ticket.issues[0] : null)
    const tickets = features.get(key) ?? []
    tickets.push(ticket)
    features.set(key, tickets)
    milestones.set(ticket.milestone, features)
    total++
    issues += ticket.issues.length
  }
  const order = ([a]: [number | null, unknown], [b]: [number | null, unknown]) => (a ?? Infinity) - (b ?? Infinity)
  const groups = [...milestones].sort(order).map(([number, entries]) => ({
    number,
    features: [...entries].sort(order).map(([id, tickets]) => ({
      id, parent: id == null ? null : by.get(id), standalone: id != null && tickets[0].feature == null, tickets: tickets.sort((a, b) => a.issues[0] - b.issues[0]),
    })),
  }))
  return { total, issues, groups, tracking: tracking.sort((a, b) => a.number - b.number) }
}

function currentWait(row: Row): Row {
  const resolved = row.resolved_wait
  if (!resolved || !row.card) return row
  const step = resolved.remaining ? { text: resolved.remaining } : null
  return { ...row, card: { ...row.card, status: { name: step ? 'Held' : 'Todo' }, step } }
}

export function ticketRows(rows: Row[], repo: string): Row[] {
  const by = new Map(rows.map(row => [row.number, row]))
  const leaders = new Map<number, number>()
  const plans = rows.flatMap(row => row.fleet_ticket ? [row.fleet_ticket] : [])
  const local = (ref: NonNullable<Row['blocked_by']>[number]) => !ref.repository || ref.repository.nameWithOwner.toLowerCase() === repo.toLowerCase()
  const busy = (row: Row) => row.leases.length > 0 || !!row.round
  for (const plan of plans) {
    if (!by.has(plan.issues[0])) continue
    for (const number of plan.issues) {
      const member = by.get(number)
      if (number === plan.issues[0] || !member || !busy(member)) leaders.set(number, plan.issues[0])
    }
  }
  const translate = (refs: Row['blocked_by']) => refs?.map(ref => local(ref) ? { ...ref, number: leaders.get(ref.number) ?? ref.number } : ref)
  return rows.filter(row => !leaders.has(row.number) || leaders.get(row.number) === row.number).map(currentWait).map(row => {
    const plan = row.fleet_ticket
    if (!plan || plan.issues[0] !== row.number) return { ...row, blocked_by: translate(row.blocked_by) }
    const parent = plan.feature == null ? undefined : by.get(plan.feature)
    const members = plan.issues.flatMap(number => by.get(number) ? [by.get(number)!] : [])
    const refs = [...members, ...(parent ? [parent] : [])].flatMap(member => member.blocked_by ?? []).filter(ref =>
      !local(ref) || !plan.issues.includes(ref.number))
    return { ...row, milestone: row.milestone ?? parent?.milestone ?? null, blocked_by: translate([...new Map(refs.map(ref => [`${ref.repository?.nameWithOwner.toLowerCase() ?? repo.toLowerCase()}#${ref.number}`, ref])).values()]) }
  })
}
