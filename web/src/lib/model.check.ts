// Self-check for the model: node src/lib/model.check.ts
import assert from 'node:assert/strict'
import { ago, decisions, loopHealth, mailDecisions, redRuns, resetOf, span, until, type Run, type Usage } from './panels.ts'
import { apply, emptyStore, milestoneViews, remaining, stageOf, strays, ticketOf, type Milestone, type Row } from './model.ts'

const card = { stage: { name: 'Coding' }, step: { text: 'Writing tests' } }
const R = (number: number, o: Partial<Row> = {}): Row => ({
  number, title: `t${number}`, state: 'open', milestone: { number: 1, title: 'A' }, parent: null, sub_issues: [], card, leases: [], ...o,
})
const A = { number: 1, title: 'A', open_issues: 3, closed_issues: 1 }
const B = { number: 2, title: 'B', open_issues: 1, closed_issues: 0 }

// A feature whose sub-issues span two milestones counts only the ones in each milestone.
const rows = [
  R(10, { sub_issues: [{ number: 11, state: 'open' }, { number: 12, state: 'closed' }, { number: 13, state: 'open' }] }),
  R(11), R(12, { state: 'closed' }), R(13, { milestone: { number: 2, title: 'B' } }),
]
const [a, b] = milestoneViews(rows, [A, B], 0)
assert.deepEqual(a.features.map((f) => [f.row.number, f.total, f.done, f.elsewhere]), [[10, 2, 1, 1]])
assert.deepEqual(b.features.map((f) => [f.row.number, f.total, f.done, f.elsewhere]), [[10, 1, 0, 2]])
assert.deepEqual(a.tickets.map((t) => t.row.number), [11, 12], 'a feature is a row, not a ticket')

// A milestone of over 100 issues: the header is GitHub's count even though the list holds only open and recent rows.
const big: Milestone = { number: 1, title: 'A', open_issues: 40, closed_issues: 130 }
const [bigView] = milestoneViews(Array.from({ length: 40 }, (_, i) => R(i + 1)), [big], 0)
assert.deepEqual([bigView.closed, bigView.total, bigView.remaining, bigView.tickets.length], [130, 170, 40, 40])

// Remaining counts open issues; strays are open issues with no card or no milestone.
const mixed = [R(1), R(2, { card: null }), R(3, { milestone: null }), R(4, { state: 'closed', card: null })]
assert.equal(remaining(mixed), 3)
assert.deepEqual(strays(mixed).map((r) => r.number), [2, 3])
assert.deepEqual(strays([R(1), R(2, { state: 'closed', milestone: null })]), [])
assert.equal(stageOf(R(5, { card: null })), 'No card')
assert.equal(stageOf(R(5, { card: { status: { name: 'Todo' } } })), 'Todo')
// A Todo ticket the loop will not start, labelled later or waiting on the operator, reads Held.
assert.equal(stageOf(R(5, { card: { status: { name: 'Todo' } }, labels: [{ name: 'later' }] })), 'Held')
assert.equal(stageOf(R(5, { card: { status: { name: 'Todo' }, stage: { name: 'Needs you' } } })), 'Held')
assert.equal(stageOf(R(5, { card: { status: { name: 'In Progress' }, stage: { name: 'Needs you' } } })), 'Needs you')
assert.equal(stageOf(R(5, { card, labels: [{ name: 'later' }] })), 'Coding')

// Lease age is read from the newest lease row; step comes from the card.
const t = ticketOf(R(6, { leases: [{ role: 'reviewer', stage: 'x', restarts: 0, updated_at: 50 }, { role: 'coder', stage: 'y', restarts: 2, updated_at: 90 }] }), 100)
assert.deepEqual([t.lease, t.step], [{ role: 'coder', age: 10, restarts: 2 }, 'Writing tests'])

// Stream frames replace one project's data; a card frame patches one row; an empty frame keeps the last good rows.
let s = apply(emptyStore, 'issues', 'o/p', rows)
s = apply(s, 'issues', 'o/q', [R(1)])
assert.deepEqual(Object.keys(s.issues), ['o/p', 'o/q'], 'two projects stay apart')
s = apply(s, 'card', 'o/p', { stage: { name: 'Merging' } }, 11)
assert.equal(stageOf(s.issues['o/p'].find((r) => r.number === 11)!), 'Merging')
assert.equal(apply(s, 'issues', 'o/p', null), s)
s = apply(s, 'milestones', 'o/p', { 2: B, 1: A })
assert.deepEqual(s.milestones['o/p'].map((m) => m.number), [1, 2])

// Spans, ages and countdowns: a target in the past reads "due"; a loop with no check for over two minutes is down.
assert.deepEqual([span(5), span(120), span(7200), span(259200)], ['5s', '2m', '2h', '3d'])
assert.deepEqual([ago(90, 100), ago(null, 100), until(130, 100), until(100, 100), until(null, 100)], ['10s ago', 'never', 'in 30s', 'due', '—'])
const res = (checked_at: number, paused = false) => ({ request_id: 0, pending: false, result: { checked_at, next_check_at: checked_at + 60, actions: [], hosts_down: [], paused } })
assert.equal(loopHealth(res(100), 160).up, true)
assert.equal(loopHealth(res(100), 221).up, false)
assert.equal(loopHealth(null, 0).up, false)
assert.equal(loopHealth({ request_id: 0, pending: false, result: null }, 5).why, 'No check has run yet')

// An account's reset is its latest blocking time still ahead; frames for loop and accounts checks merge.
const U = (o: Partial<Usage>): Usage => ({ key: { host: 'h', agent: 'a', account: 'x' }, available: true, reason: null, windows: [], quota_until: null, ...o })
assert.equal(resetOf(U({ windows: [{ name: '5h', used_percent: 100, resets_at: 500 }, { name: '7d', used_percent: 50, resets_at: 900 }] }), 100), 500)
assert.equal(resetOf(U({ quota_until: 50 }), 100), null)
let c = apply(emptyStore, 'accounts', null, { request_id: 1, pending: false, result: null, last_checked_at: 10, usage: [U({})] })
c = apply(c, 'accounts_check', null, { request_id: 2, pending: true, result: null })
assert.deepEqual([c.accounts?.pending, c.accounts?.usage.length, c.accounts?.last_checked_at], [true, 1, 10])
assert.equal(apply(emptyStore, 'loop_check', null, res(5, true)).loop?.result?.paused, true)
assert.equal(apply(emptyStore, 'loop_check', null, res(5)).loop?.result?.checked_at, 5)

// Red CI holds until a later green run on the same branch; PR runs and cancelled runs are ignored.
const run = (id: number, head_branch: string, conclusion: string | null, created_at: string, o: Partial<Run> = {}): Run =>
  ({ id, name: 'ci', head_branch, status: conclusion ? 'completed' : 'in_progress', conclusion, event: 'push', created_at, ...o })
const info = { repository: 'o/p', staging_branch: 'staging', production_branch: 'main' }
const runs = [run(1, 'staging', 'failure', '2026-01-01T00:00:00Z'), run(2, 'main', 'failure', '2026-01-01T00:00:00Z'), run(3, 'main', 'success', '2026-01-02T00:00:00Z'),
  run(4, 'staging', 'cancelled', '2026-01-03T00:00:00Z'), run(5, 'staging', null, '2026-01-04T00:00:00Z'), run(6, 'staging', 'success', '2026-01-05T00:00:00Z', { event: 'pull_request' })]
assert.deepEqual(redRuns(runs, info).map((r) => r.branch), ['staging'])
assert.deepEqual(redRuns([...runs, run(7, 'staging', 'success', '2026-01-06T00:00:00Z')], info), [])
assert.deepEqual(redRuns(runs, undefined), [])

// Needs a decision lists open tickets whose card stage is Needs you, with the step as the reason.
const ask = R(8, { card: { stage: { name: 'Needs you' }, step: { text: 'Pick a route' } } })
assert.deepEqual(decisions([R(7), ask, { ...ask, number: 9, state: 'closed' }]).map((d) => [d.row.number, d.step]), [[8, 'Pick a route']])

// Mail the loop forwarded joins the list from the decisions read and its stream event, and leaves once answered.
const mail = { message_id: 'm1', kind: 'question', sender: 'ctx_1', subject: '#7: which table?', body: 'b', received_at: 5, forward_id: 'f1', answer: null }
const withMail = apply(emptyStore, 'decisions', null, [mail, { ...mail, message_id: 'm2', answer: 'Yes' }])
assert.deepEqual(mailDecisions(withMail.decisions).map((m) => [m.message_id, m.subject]), [['m1', '#7: which table?']])
assert.deepEqual(apply(withMail, 'decisions', null, []).decisions, [])
assert.equal(apply(withMail, 'decisions', null, null).decisions, withMail.decisions, 'a failed read keeps the last list')
assert.deepEqual(mailDecisions(emptyStore.decisions), [])
console.log('model ok')
