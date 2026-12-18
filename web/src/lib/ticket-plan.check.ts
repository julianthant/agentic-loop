import assert from 'node:assert/strict'
import { readiness, ticketGroups, ticketRows, type FleetTicket } from './ticket-plan.ts'
import { nextUp } from './next-up.ts'
import { build, kindOf, statusOf } from './roadmap.ts'
import { boardStatus, featureReadiness } from './active.ts'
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
const solo = [14, 15].map(n => ({
  ...row(n, { ...ticket, feature: null, issues: [n], status: 'check' }),
  contract: { record: 'task', stale: [], summary: [], findings: [], parent: { status: 'missing' as const, issue: null } },
}))
const singles = ticketGroups(new Map(solo.map(item => [item.number, item])))
assert.deepEqual(singles.groups[0].features.map(group => [group.id, group.standalone]), [[14, true], [15, true]])
assert.equal(readiness(solo[0]), 'held')
assert.equal(readiness({ ...solo[0], blocked_by: [{ number: 16, state: 'OPEN' }] }), 'blk')
assert.equal(readiness(row(11, { ...ticket, selected: false })), 'ready')
assert.equal(featureReadiness(rows[0], [rows[1], rows[3]]), 'ready')
assert.equal(featureReadiness(rows[0], [rows[1], solo[1]]), 'blk')
assert.equal(readiness(row(11, { ...ticket, status: 'active' })), 'held')
assert.equal(featureReadiness(rows[0], [rows[1], row(11, { ...ticket, status: 'active' })]), 'run')

const parentEntry = { ...row(10), tracking_ticket: 'feature' as const }
const entries = ticketGroups(new Map([parentEntry, rows[3], row(12)].map(item => [item.number, item])))
assert.deepEqual([entries.total, entries.issues, entries.tracking.map(item => item.number)], [1, 2, [10]])
const organizer = { ...row(16), tracking_ticket: 'parent' as const, sub_issues: [{ number: 17, state: 'CLOSED' }] }
assert.equal(build([organizer], [], 'owner/repo').overall.total, 0)

const grouped = ticketRows([
  row(11, ticket), row(12),
  { ...row(13), blocked_by: [{ number: 12, state: 'open' }] },
], 'owner/repo')
assert.deepEqual(grouped.map(item => item.number), [11, 13])
assert.deepEqual(grouped[0].fleet_ticket?.issues, [11, 12])
assert.deepEqual(grouped[1].blocked_by?.map(ref => ref.number), [11])
const internal = ticketRows([
  { ...row(11, ticket), blocked_by: [{ number: 12, state: 'open' }] }, row(12),
], 'owner/repo')
assert.deepEqual(internal[0].blocked_by, [])
assert.deepEqual(ticketRows(internal, 'owner/repo'), internal)

const runnable = { ...ticket, selected: true, rank: 2, priority: 1 }
assert.equal(nextUp([row(11, runnable)]).next.length, 1)
assert.equal(nextUp([row(11, { ...runnable, selected: false })]).next.length, 0)
assert.equal(nextUp([row(11, { ...runnable, rank: null })]).next.length, 0)
assert.deepEqual(nextUp([row(11, runnable), row(13, { ...runnable, issues: [13], rank: 1 })]).next.map(item => item.number), [13, 11])
const projected = build([row(11, ticket), row(12)], [], 'owner/repo')
assert.equal(projected.overall.total, 1)
assert.deepEqual(projected.by.get(11)?.fleet_ticket?.issues, [11, 12])

const parent = { ...row(10), milestone: { number: 1, title: 'Release' }, blocked_by: [{ number: 20, state: 'open' }] }
const inherited = ticketRows([parent, row(11, ticket), row(12)], 'owner/repo')
assert.equal(inherited.find(item => item.number === 11)?.milestone?.number, 1)
assert.deepEqual(inherited.find(item => item.number === 11)?.blocked_by?.map(ref => ref.number), [20])
const busySibling = { ...row(12), leases: [{ role: 'coder', stage: 'Coding', restarts: 0, updated_at: 1 }] }
assert.deepEqual(ticketRows([row(11, ticket), busySibling], 'owner/repo').map(item => item.number), [11, 12])
assert.deepEqual(ticketRows([row(12, ticket)], 'owner/repo').map(item => item.number), [12])

const oldWait = { ...row(24, { ...ticket, issues: [24] }), card: { status: { name: 'Blocked' }, step: { text: 'Waiting for #9' } },
  resolved_wait: { closed: '#9', remaining: '' } }
const cleared = build([oldWait], [], 'owner/repo')
assert.equal(readiness(cleared.by.get(24)!), 'ready')
assert.equal(cleared.sourceBy.get(24)?.card?.status?.name, 'Blocked')
assert.equal(cleared.by.get(24)?.card?.step, null)
const [deferred] = ticketRows([{ ...oldWait, resolved_wait: { closed: '#9', remaining: 'Keep parked' } }], 'owner/repo')
assert.equal(readiness(deferred), 'held')
assert.equal(deferred.card?.step?.text, 'Keep parked')

const dependent: Row = {
  ...row(13, { ...ticket, issues: [13], status: 'blocked' }),
  blocked_by: [{ number: 12, state: 'open' }],
  attention: { state: 'waiting', blockers: [{ repository: 'owner/repo', number: 12 }], decisions: [], delivery: null },
}
const model = build([row(11, ticket), row(12), dependent], [], 'owner/repo')
assert.deepEqual(model.blockers(model.by.get(13)!).map(item => item.number), [11])
assert.equal(model.sourceBy.get(12)?.title, 'Example')
assert.equal(model.holds(11), 1)
const linked = { ...row(21, { ...ticket, issues: [21], status: 'active', selected: false, pulls: ['#31'] }), card: { stage: { name: 'Held' } } }
assert.equal(kindOf(linked), 'run')
assert.equal(boardStatus(linked), 'Active')
assert.equal(statusOf(linked).label, 'In progress')
assert.deepEqual(build([linked], [], 'owner/repo').now.map(item => item.number), [21])
const live = build([row(11, ticket), row(12)], [], 'owner/repo', [], {}, { leases: [{ ...busySibling.leases[0], issue: 12 }] })
assert.equal(live.by.get(12)?.leases.length, 1)
assert.equal(live.inFlight, 1)
