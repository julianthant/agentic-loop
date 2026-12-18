import assert from 'node:assert/strict'
import { awaitsOperator, type Ref, type Round, type Row } from './model.ts'
import { build, kindOf, statusOf } from './roadmap.ts'

const REPO = 'o/p'
const ref = (number: number, state = 'OPEN', repo = REPO): Ref => ({ number, state, repository: { nameWithOwner: repo } })
const T = (number: number, o: Partial<Row> = {}): Row => ({
  number, title: `f / lane-${number}`, state: 'open', milestone: { number: 1, title: 'A' }, parent: null, sub_issues: [],
  card: { status: { name: 'Todo' } }, leases: [], type: { name: 'Task' }, blocked_by: [], ...o,
})
const F = (number: number, subs: number[], o: Partial<Row> = {}) => T(number, { type: { name: 'Feature' }, sub_issues: subs.map((n) => ref(n)), ...o })
const M = (number: number, title: string) => ({ number, title, state: 'open' as const, open_issues: 0, closed_issues: 0 })
const lease = (stage: string) => ({ role: 'coder', stage, restarts: 0, updated_at: 1 })
const round = (state: string, o: Partial<Round> = {}): Round => ({ state, ci_rounds: 0, fix_rounds: 0, blocked: null, ...o })
const blockedBy = (number: number, blocked: string) => T(number, { card: { stage: { name: 'Coding' } }, round: round('coding', { blocked }) })

const B = { number: 2, title: 'B' }
const ordered = (late: Partial<Row>, early: Partial<Row>) => build([
  F(1, [2], { milestone: B }), T(2, { parent: ref(1), milestone: B, ...late }),
  F(3, [4]), T(4, { parent: ref(3), ...early }),
  F(5, [6]), T(6, { parent: ref(5) }),
], [M(1, 'A'), M(2, 'B')], REPO).grid.map((r) => r.number)
assert.deepEqual(ordered({}, {}), [3, 5, 1], 'Features sort by milestone, then number')
assert.deepEqual(ordered({ leases: [lease('Coding')] }, { labels: [{ name: 'later' }] }), [3, 5, 1], 'a kind change does not move a Feature row')

const gateText = 'gate pending: operator preview (head 0123456789)'
const operatorGate: Row = { ...blockedBy(2744, gateText), attention: { state: 'operator', decisions: [{ id: `gate:${gateText}`, text: gateText }], blockers: [], delivery: null } }
assert.equal(awaitsOperator(operatorGate), true, 'an operator gate waits on a person')
assert.equal(kindOf(operatorGate), 'you')
assert.equal(statusOf(operatorGate).label, 'Needs you')
assert.equal(awaitsOperator(blockedBy(1, 'gate pending: copy proof (head 0123456789)')), false, 'a gate that is not the operator\'s is not Needs you')
const chained = build([
  operatorGate,
  blockedBy(2875, 'Waiting on: ticket:2744'),
  blockedBy(3160, 'Waiting on: `ticket:2744`'),
  T(3200, { blocked_by: [ref(2875)] }),
  T(3300, { blocked_by: [ref(2744, 'CLOSED')] }),
], [M(1, 'A')], REPO)
assert.equal(chained.you, 1, 'the gated blocker is counted in need you')
assert.equal(chained.blocksText(chained.by.get(2744)!), 'blocks 2: #2875, #3160')
assert.equal(chained.blocksText(chained.by.get(2875)!), 'blocks 1: #3200')
assert.equal(chained.blocksText(chained.by.get(3300)!), null)
assert.equal(chained.waitsText(chained.by.get(2875)!), 'waits on #2744 (Needs action)')
assert.equal(chained.waitsText(chained.by.get(3200)!), 'waits on #2875 (Waiting)')
assert.equal(chained.waitsText(chained.by.get(3300)!), null, 'a closed blocker is not waited on')
assert.deepEqual([2744, 2875, 3200, 3300].map((n) => chained.waveOf(chained.by.get(n)!)), [1, 1, 2, 1], 'a chain of two adds a wave and a closed blocker adds none')
assert.equal(build([T(1, { blocked_by: [ref(2)] }), T(2), T(3), T(4), T(5, { blocked_by: [ref(1), ref(2), ref(3), ref(4)] })], [], REPO).blocksText(T(2)), 'blocks 2: #1, #5')
const many = build([T(1), ...[2, 3, 4, 5, 6].map((n) => T(n, { blocked_by: [ref(1)] }))], [], REPO)
assert.equal(many.blocksText(many.by.get(1)!), 'blocks 5: #2, #3, #4 and 2 more')
console.log('chains ok')

const mixed = build([
  operatorGate, T(1, { leases: [lease('Coding')] }), T(2, { round: round('ci_pending') }),
  T(3, { round: round('ci_failed') }), T(4, { blocked_by: [ref(1)] }),
  blockedBy(5, 'Waiting on: ticket:2744'), T(6, { labels: [{ name: 'held' }] }), T(7),
  T(8, { state: 'closed' }),
], [M(1, 'A')], REPO)
const [card] = mixed.milestones
assert.deepEqual(card.open, { total: 9, done: 1, remaining: 8, you: 1, run: 2, blk: 2, wait: 1, held: 1, ready: 1 })
assert.deepEqual(card.tickets.map(g => [g.kind, g.rows.map(t => t.number)]), [
  ['you', [2744]], ['run', [1, 2]], ['blk', [3, 4]], ['wait', [5]], ['held', [6]], ['ready', [7]],
], 'milestones count each open ticket once using the status shown on its wave')
