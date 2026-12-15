import assert from 'node:assert/strict'
import { activeView, boardStatus } from './active.ts'
import type { Ref, Row } from './model.ts'

const REPO = 'o/p'
const A = { number: 1, title: 'A' }
const B = { number: 2, title: 'B' }
const ref = (number: number, state = 'OPEN'): Ref => ({ number, state, repository: { nameWithOwner: REPO } })
const R = (number: number, status: string | null, o: Partial<Row> = {}): Row => ({
  number, title: `t${number}`, state: 'open', milestone: A, parent: null, sub_issues: [], type: { name: 'Task' },
  card: status ? { status: { name: status } } : null, leases: [], blocked_by: [], labels: [], ...o,
})
const label = (...names: string[]) => names.map((name) => ({ name }))

const rows: Row[] = [
  R(10, 'In Progress', { milestone: B }),
  R(11, 'Active'),
  R(12, 'Active', { milestone: null }),
  R(13, 'Todo'),
  R(14, 'Blocked', { blocked_by: [ref(13), ref(5, 'CLOSED')] }),
  R(15, 'Waiting', { labels: label('wait:ci'), card: { status: { name: 'Waiting' }, step: { text: 'Waiting on: ci' } } }),
  R(16, 'Waiting', { labels: label('wait:operator'), card: { status: { name: 'Waiting' }, step: { text: 'Waiting on: operator' } } }),
  R(17, 'Held', { labels: label('held') }),
  R(18, 'Done', { state: 'closed' }),
  R(19, 'Todo', { waiting: { questions: [{ id: 'q1', text: 'Pick the schema' }], question_hold: true } }),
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

const listed = (bucket: keyof typeof view.counts) => view.counts[bucket].map((e) => [e.row.number, e.reason])
assert.deepEqual(Object.fromEntries(Object.entries(view.counts).map(([k, v]) => [k, v.length])), { Todo: 4, Blocked: 1, Waiting: 2, Held: 2 },
  'the strip counts Todo, Blocked, Waiting and Held tickets')
assert.deepEqual(listed('Blocked'), [[14, 'Blocked by #13']], 'a blocked ticket names its open blocker')
assert.deepEqual(listed('Waiting'), [[15, 'wait:ci · Waiting on: ci'], [16, 'wait:operator · Waiting on: operator']], 'a waiting ticket names its wait label')
assert.deepEqual(listed('Held'), [[17, 'Labelled held'], [21, 'Labelled later']], 'a held ticket names its hold label')
assert.deepEqual(listed('Todo').map(([n]) => n), [13, 19, 20, 23])
assert.ok(listed('Todo').every(([, reason]) => typeof reason === 'string' && reason.length > 0), 'a Todo ticket says why it is or is not next')

assert.deepEqual(view.needsYou.map((e) => [e.row.number, e.reason]), [[16, 'Waiting on: operator'], [19, 'Pick the schema']],
  'Needs you lists only wait:operator tickets and open decisions')
assert.deepEqual(activeView([R(30, 'Done', { state: 'closed', labels: label('wait:operator') })], REPO).needsYou, [], 'a closed ticket never needs you')
assert.deepEqual(activeView([R(31, 'Blocked', { blocked_by: [{ number: 4, state: 'OPEN', repository: { nameWithOwner: 'x/y' } }] })], REPO).counts.Blocked[0].reason,
  'Blocked by x/y#4', 'a blocker in another project keeps its project name')
assert.deepEqual(activeView([], REPO), { groups: [], active: 0, counts: { Todo: [], Blocked: [], Waiting: [], Held: [] }, needsYou: [] })
console.log('active ok')
