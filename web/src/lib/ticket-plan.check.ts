import assert from 'node:assert/strict'
import { ticketGroups, type FleetTicket } from './ticket-plan.ts'
import type { Row } from './model.ts'

function row(number: number, fleet_ticket?: FleetTicket): Row {
  return { number, title: 'Example', state: 'open', parent: null, sub_issues: [], card: null, leases: [], milestone: null, fleet_ticket }
}

const ticket: FleetTicket = {
  issues: [11, 12], batch_label: 'fleet:batch:example', milestone: 1, feature: 10, status: 'ready', blockers: [], reasons: [], pulls: [],
  branch: 'feat/10-11-12-example', commits: [], pr_title: 'feat(app): add example (#10)', pr_body: 'Closes #11\nCloses #12',
}
const rows = [row(10), row(13, { ...ticket, issues: [13], status: 'blocked' }), row(12), row(11, ticket)]
const plan = ticketGroups(new Map(rows.map((item) => [item.number, item])))
assert.deepEqual([plan.total, plan.issues], [2, 3])
assert.equal(plan.groups[0].features[0].parent?.number, 10)
assert.deepEqual(plan.groups[0].features[0].tickets.map((item) => item.issues), [[11, 12], [13]])
assert.deepEqual(ticketGroups(new Map()).groups, [])
