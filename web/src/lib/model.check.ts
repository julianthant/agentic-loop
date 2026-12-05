// Self-check for the model: node src/lib/model.check.ts
import assert from 'node:assert/strict'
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
console.log('model ok')
