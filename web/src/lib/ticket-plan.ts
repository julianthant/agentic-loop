import type { Row } from './model.ts'

export type FleetTicket = {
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

export function ticketGroups(by: Map<number, Row>) {
  const milestones = new Map<number | null, Map<number | null, FleetTicket[]>>()
  let total = 0
  let issues = 0
  for (const row of by.values()) {
    const ticket = row.fleet_ticket
    if (!ticket) continue
    const features = milestones.get(ticket.milestone) ?? new Map<number | null, FleetTicket[]>()
    const tickets = features.get(ticket.feature) ?? []
    tickets.push(ticket)
    features.set(ticket.feature, tickets)
    milestones.set(ticket.milestone, features)
    total++
    issues += ticket.issues.length
  }
  const order = ([a]: [number | null, unknown], [b]: [number | null, unknown]) => (a ?? Infinity) - (b ?? Infinity)
  const groups = [...milestones].sort(order).map(([number, entries]) => ({
    number,
    features: [...entries].sort(order).map(([id, tickets]) => ({
      id, parent: id == null ? null : by.get(id), tickets: tickets.sort((a, b) => a.issues[0] - b.issues[0]),
    })),
  }))
  return { total, issues, groups }
}
