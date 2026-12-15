import assert from 'node:assert/strict'
import type { Milestone, Ref, Row } from './model.ts'
import { build } from './roadmap.ts'
import { nextUp, nextUpNote } from './next-up.ts'
import type { LoopState } from './panels.ts'
import fixture from './next-up.fixture.json' with { type: 'json' }

const REPO = 'o/p'
const ref = (number: number, state = 'OPEN', repo = REPO): Ref => ({ number, state, repository: { nameWithOwner: repo } })
const T = (number: number, o: Partial<Row> = {}): Row => ({
  number, title: `f / lane-${number}`, state: 'open', milestone: { number: 1, title: 'A' }, parent: null, sub_issues: [],
  card: { status: { name: 'Todo' } }, leases: [], type: { name: 'Task' }, blocked_by: [], ...o,
})
const M = (number: number, title: string): Milestone => ({ number, title, open_issues: 0, closed_issues: 0 })
const lease = (stage: string) => ({ role: 'coder', stage, restarts: 0, updated_at: 1 })

const shared = nextUp(fixture.rows as Row[])
assert.deepEqual(shared.next.map((t) => t.number), fixture.next)
assert.deepEqual(Object.fromEntries(shared.waiting.map((w) => [w.row.number, w.reason])), {
  4: 'Card is Backlog, not Todo', 5: 'A Feature, not a Task or Bug', 6: 'No milestone', 8: 'Blocked by #12',
  9: 'Labelled later', 10: 'Card is Needs you', 11: 'No type, not a Task or Bug',
})
assert.deepEqual(build(fixture.rows as Row[], [M(1, 'A'), M(2, 'B')], REPO).next.map((t) => t.number), fixture.next)

const ceiling = (row: Row, files: string[]) => ({ ...row, ceiling_files: files })
const crowded = nextUp([ceiling(T(1, { card: { status: { name: 'In Progress' } }, leases: [lease('Coding')] }), ['a.py']),
  ceiling(T(2), ['a.py']), ceiling(T(3), ['b.py']), ceiling(T(4), ['b.py']), T(5, { leases: [lease('Coding')] })])
assert.deepEqual(crowded.next.map((t) => t.number), [3])
assert.deepEqual(crowded.waiting.map((w) => [w.row.number, w.reason]), [[2, 'Shares a.py with #1'], [4, 'Shares b.py with #3']])
assert.deepEqual(nextUp([T(1, { sub_issues: [ref(2)], type: { name: 'Feature' } })]).waiting, [])
assert.equal(nextUp([T(1, { blocked_by: [ref(2, 'OPEN', 'other/repo')] })], REPO).waiting[0].reason, 'Blocked by other/repo#2')
assert.equal(nextUp([T(1, { blocked_by: [ref(2)] })], REPO).waiting[0].reason, 'Blocked by #2')

const loop = (result: Partial<NonNullable<LoopState['result']>>): LoopState =>
  ({ request_id: 1, pending: false, result: { checked_at: 1, next_check_at: 2, actions: [], hosts_down: [], ...result } })
const seatless = loop({ actions: [{ repository: REPO, issue: 7, role: 'coder', kind: 'start', state: 'waiting: no free sessions' }] })
assert.match(nextUpNote([T(7)], loop({ paused: true }), REPO)!, /loop is paused/)
assert.match(nextUpNote([], loop({ paused: true }), REPO)!, /loop is paused/)
assert.match(nextUpNote([], loop({}), REPO)!, /Nothing is ready/)
assert.match(nextUpNote([], null, REPO)!, /Nothing is ready/)
assert.match(nextUpNote([T(7)], seatless, REPO)!, /No free seat/)
assert.equal(nextUpNote([T(7)], seatless, 'other/repo'), null)
assert.equal(nextUpNote([T(7)], loop({}), REPO), null)
