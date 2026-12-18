import assert from 'node:assert/strict'
import { activeView, boardStatus, ticketStatus } from './active.ts'
import { KINDS } from './roadmap.ts'
import type { Attention, Ref, Row } from './model.ts'

const REPO = 'o/p'
const A = { number: 1, title: 'A' }
const B = { number: 2, title: 'B' }
const ref = (number: number, state = 'OPEN'): Ref => ({ number, state, repository: { nameWithOwner: REPO } })
const R = (number: number, status: string | null, o: Partial<Row> = {}): Row => ({
  number, title: `t${number}`, state: 'open', milestone: A, parent: null, sub_issues: [], type: { name: 'Task' },
  card: status ? { status: { name: status } } : null, leases: [], blocked_by: [], labels: [], ...o,
})
const attention = (state: Attention['state'], o: Partial<Attention> = {}) => ({ attention: { state, decisions: [], blockers: [], delivery: null, ...o } })
const decides = (...decisions: Attention['decisions']) => attention('operator', { decisions })
const label = (...names: string[]) => names.map((name) => ({ name }))

const rows: Row[] = [
  R(10, 'In Progress', { milestone: B }),
  R(11, 'Active'),
  R(12, 'Active', { milestone: null }),
  R(13, 'Todo'),
  R(14, 'Blocked', { blocked_by: [ref(13), ref(5, 'CLOSED')] }),
  R(15, 'Waiting', { labels: label('wait:ci'), card: { status: { name: 'Waiting' }, step: { text: 'Waiting on: ci' } } }),
  R(16, 'Waiting', { ...decides({ id: 'wait:Waiting on: operator', text: 'Waiting on: operator' }), labels: label('wait:operator'), card: { status: { name: 'Waiting' }, step: { text: 'Waiting on: operator' } } }),
  R(17, 'Held', { labels: label('held') }),
  R(18, 'Done', { state: 'closed' }),
  R(19, 'Todo', { ...decides({ id: 'q1', text: 'Pick the schema' }), waiting: { questions: [{ id: 'q1', text: 'Pick the schema' }], question_hold: true } }),
  R(20, 'Todo', { card: { status: { name: 'Todo' }, stage: { name: 'Needs you' } } }),
  R(21, 'Held', { labels: label('later'), card: { status: { name: 'Held' }, stage: { name: 'Needs you' } } }),
  R(22, 'Active', { type: { name: 'Feature' }, sub_issues: [ref(11)] }),
  R(23, null, { milestone: B }),
]

assert.deepEqual(rows.map((row) => [row.number, boardStatus(row)]), [
  [10, 'Active'], [11, 'Active'], [12, 'Active'], [13, 'Todo'], [14, 'Blocked'], [15, 'Waiting'], [16, 'Waiting'],
  [17, 'Held'], [18, 'Done'], [19, 'Todo'], [20, 'Todo'], [21, 'Held'], [22, 'Active'], [23, 'Todo'],
], 'each row takes the board status, and the legacy In Progress reads as Active')

const view = activeView(rows, REPO)
assert.deepEqual(view.groups.map((g) => [g.name, g.rows.map((row) => row.number)]), [['B', [10]], ['A', [11]], ['No milestone', [12]]],
  'only Active tickets are listed, grouped by milestone in queue order')
assert.equal(view.active, 3)

const listed = (kind: keyof typeof view.counts) => view.counts[kind].map((e) => [e.row.number, e.reason])
assert.deepEqual(Object.keys(view.counts), KINDS, 'the strip counts by the same kinds as the legend and the milestone bars')
const counted = KINDS.flatMap((kind) => view.counts[kind].map((e) => [e.row.number, kind] as const))
assert.deepEqual(counted.map(([n]) => n).sort((a, b) => a - b), [10, 11, 12, 13, 14, 15, 16, 17, 19, 20, 21, 23], 'the strip counts each open ticket once, including active work and missing cards')
assert.ok(counted.every(([n, kind]) => ticketStatus(rows.find((row) => row.number === n)!).kind === kind), 'a ticket sits in the strip under the kind every other status on the page shows')
assert.deepEqual(listed('blk'), [[14, 'Waits on #13']], 'a blocked ticket names its open blocker with the page\'s dependency verb')
assert.deepEqual(listed('held').filter(([n]) => n === 15 || n === 16), [[15, 'Waiting on: ci'], [16, 'Waiting on: operator']], 'a waiting ticket says what it waits on without label slugs')
assert.deepEqual(listed('held').filter(([n]) => n === 17 || n === 21), [[17, 'Labelled held'], [21, 'Labelled later']], 'a held ticket names its hold label')
assert.ok(KINDS.every((kind) => view.counts[kind].every(({ reason }) => typeof reason === 'string' && reason.length > 0 && !/\bwait:/.test(reason))), 'every counted ticket says why, in words')

assert.deepEqual(view.needsYou.map((e) => [e.row.number, e.reason]), [[19, 'Pick the schema']],
  'a passive board note stays with the held ticket while live questions remain visible')
assert.equal(activeView([{ ...rows[6], leases: [{ role: 'coder', stage: 'Coding', restarts: 0, updated_at: 1 }] }], REPO).needsYou.length, 1)
assert.deepEqual(activeView([R(30, 'Done', { state: 'closed', labels: label('wait:operator') })], REPO).needsYou, [], 'a closed ticket never needs you')
assert.deepEqual(activeView([R(31, 'Blocked', { blocked_by: [{ number: 4, state: 'OPEN', repository: { nameWithOwner: 'x/y' } }] })], REPO).counts.blk[0].reason,
  'Waits on x/y#4', 'a blocker in another project keeps its project name')
assert.deepEqual(activeView([], REPO), { groups: [], active: 0, counts: { you: [], run: [], blk: [], wait: [], held: [], ready: [] }, needsYou: [] })

const needs = (...list: Row[]) => activeView(list, REPO).needsYou
const operatorCard = { status: { name: 'Waiting' }, stage: { name: 'Needs you' }, step: { text: 'Waiting on: operator' } }
const old = { labels: label('wait:operator'), card: operatorCard }
const asks = { waiting: { questions: [{ id: 'm1', text: 'May I edit a.py?' }], question_hold: false } }
for (const state of ['none', 'answered', 'orchestrator', 'waiting', 'unknown'] as const)
  assert.deepEqual(needs(R(40, 'Waiting', { ...old, ...attention(state) })), [], `an old operator label and card ask nobody while tracking says ${state}`)
assert.deepEqual(needs(R(40, 'Active', { ...asks, ...attention('orchestrator') })).map((e) => e.reason), ['May I edit a.py?'], 'a worker question is the operator\'s to answer')

const gate = { id: 'gate:g', text: 'gate pending: copy proof' }
const cardWait = { id: 'card', text: 'Waiting on: operator' }
assert.deepEqual(needs(R(47, 'Waiting', { ...old, ...decides(cardWait, gate) })).flatMap(e => e.decisions!.map(d => d.id)), ['gate:g'],
  'the card wait stays in the popover while a separate gate remains actionable')
assert.equal(needs(R(48, 'Waiting', { ...old, ...asks, ...decides(cardWait) })).length, 1, 'a live question keeps its decision')
const linked = { id: 'm2', text: 'Keep A or B?\n\nRecommendation: keep A. It is stored.' }
const [both, ...rest] = needs(R(41, 'Blocked', { blocked_by: [ref(13)], ...attention('operator', { decisions: [linked, gate, linked], blockers: [{ repository: REPO, number: 13 }] }) }))
assert.equal(rest.length, 0, 'a ticket has one row, so it offers one action')
assert.deepEqual(both.decisions!.map((d) => [d.id, d.lead, d.recommendation]), [['m2', 'Keep A or B?', 'keep A. It is stored.'], ['gate:g', 'gate pending: copy proof', null]],
  'one decision shows once and an independent gate stays, even on a blocked ticket')
assert.equal(needs(R(42, 'Active', attention('stale', { decisions: [gate] }))).length, 1, 'a stale read keeps the last known decision')

const first = R(43, 'Waiting', { ...old, ...decides({ id: 'm3', text: 'Use A?' }) })
const answered = { ...first, ...attention('answered', { delivery: 'pending' }) }
const again = { ...first, ...decides({ id: 'm4', text: 'Use A?' }) }
assert.deepEqual([first, first, answered, again].map((row) => needs(row).flatMap((e) => e.decisions!.map((d) => d.id))), [['m3'], ['m3'], [], ['m4']],
  'a refresh repeats nothing, an answer clears the row and a new question returns it')

const waitingReason = (o: Partial<Row>) => activeView([R(44, 'Waiting', { ...old, ...o })], REPO).counts.held[0].reason
assert.equal(activeView([R(44, 'Waiting', attention('waiting', { blockers: [{ repository: REPO, number: 13 }] }))], REPO).counts.blk[0].reason, 'Waits on #13')
assert.equal(waitingReason(attention('answered')), 'Answered')
assert.equal(waitingReason({ ...asks, ...attention('orchestrator') }), 'Worker question')
assert.equal(activeView([R(45, 'Blocked', attention('waiting', { blockers: [{ repository: 'x/y', number: 4 }] }))], REPO).counts.blk[0].reason, 'Waits on x/y#4',
  'a recorded dependency names the blocker without a GitHub link')

const deferred = R(46, 'Held', { labels: label('later'), ...attention('none'),
  card: { status: { name: 'Held' }, stage: { name: 'Needs you' }, step: { text: 'Waiting on: operator (deferred sign-off)' } } })
const heldView = (row: Row) => {
  const { counts, needsYou } = activeView([row], REPO)
  return [counts.held.map((e) => [e.row.number, e.reason]), needsYou.map((e) => e.reason)]
}
assert.deepEqual(heldView(deferred), [[[46, 'Labelled later']], []], 'a deferred ticket counts as Held with its reason and asks nothing')
assert.deepEqual(heldView({ ...deferred, ...decides({ id: 'm5', text: 'Keep A or B?' }) }), [[[46, 'Labelled later']], ['Keep A or B?']],
  'a real question on the same Held ticket still needs action')
for (const hold of ['held', 'later']) {
  const waits = activeView([R(46, 'Todo', { labels: label(hold) })], REPO)
  assert.deepEqual([waits.counts.ready.length, waits.counts.held.map((e) => e.reason)], [0, [`Labelled ${hold}`]], `a Todo ticket labelled ${hold} is held`)
}
console.log('active ok')
