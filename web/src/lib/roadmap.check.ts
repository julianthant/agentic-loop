// Self-check for the roadmap view; model.check.ts runs it.
import assert from 'node:assert/strict'
import type { Milestone, Ref, Row } from './model.ts'
import { build, projectTotals, kindOf, tally, trackOf, whoParts } from './roadmap.ts'

const REPO = 'o/p'
const ref = (number: number, state = 'OPEN', repo = REPO): Ref => ({ number, state, repository: { nameWithOwner: repo } })
const todo = { status: { name: 'Todo' } }
const T = (number: number, o: Partial<Row> = {}): Row => ({
  number, title: `f / lane-${number}`, state: 'open', milestone: { number: 1, title: 'A' }, parent: null, sub_issues: [],
  card: todo, leases: [], type: { name: 'Task' }, blocked_by: [], ...o,
})
const F = (number: number, subs: number[], o: Partial<Row> = {}) => T(number, { type: { name: 'Feature' }, sub_issues: subs.map((n) => ref(n)), ...o })
const M = (number: number, title: string, open = 0, closed = 0): Milestone => ({ number, title, open_issues: open, closed_issues: closed })
const lease = (stage: string, updated_at = 1) => ({ role: 'coder', stage, restarts: 0, updated_at })

// States: Needs you, then a lease or In Progress card, then Held, then open blockers; a closed blocker frees a ticket.
assert.equal(kindOf(T(1, { card: { status: { name: 'Todo' }, stage: { name: 'Needs you' } } })), 'you')
assert.equal(kindOf(T(1, { leases: [lease('Coding')] })), 'run')
assert.equal(kindOf(T(1, { card: { status: { name: 'In Progress' } } })), 'run')
assert.equal(kindOf(T(1, { labels: [{ name: 'later' }], blocked_by: [ref(2)] })), 'held')
assert.equal(kindOf(T(1, { blocked_by: [ref(2)] })), 'blk')
assert.equal(kindOf(T(1, { blocked_by: [ref(2, 'CLOSED')] })), 'ready')

// Stage track: card stage leads, the lease shows where a Needs you ticket stopped, a merged PR finishes it.
assert.equal(trackOf(T(1)), null)
assert.deepEqual(trackOf(T(1, { card: { stage: { name: 'Coding' } } })), ['active', 'pending', 'pending', 'pending'])
assert.deepEqual(trackOf(T(1, { card: { stage: { name: 'CI running' } } })), ['done', 'active', 'pending', 'pending'])
assert.deepEqual(trackOf(T(1, { card: { stage: { name: 'Needs you' } }, leases: [lease('Reviewing')] })), ['done', 'done', 'failed', 'pending'])
assert.deepEqual(trackOf(T(1, { card: { stage: { name: 'Merging' } } })), ['done', 'done', 'done', 'active'])
assert.deepEqual(trackOf(T(1, { card: null, pull_request: { number: 9 } })), ['done', 'active', 'pending', 'pending'])
assert.deepEqual(trackOf(T(1, { card: null, pull_request: { number: 9, merged_at: 'x' } })), ['done', 'done', 'done', 'done'])
assert.equal(trackOf(T(1, { state: 'closed', card: { stage: { name: 'Coding' } } })), null)

// Waves follow blocked_by chains of tickets, open or closed; a cycle ends; another repository's issue is never matched by number.
const chain = [
  F(10, [11, 12, 13, 14]),
  T(11, { parent: ref(10), state: 'closed' }),
  T(12, { parent: ref(10), blocked_by: [ref(11, 'CLOSED')] }),
  T(13, { parent: ref(10), blocked_by: [ref(12), ref(11, 'CLOSED')] }),
  T(14, { parent: ref(10), blocked_by: [ref(13, 'OPEN', 'o/other')] }),
  T(20, { blocked_by: [ref(21)] }), T(21, { blocked_by: [ref(20)] }),
]
const m = build(chain, [M(1, 'A', 6, 1)], REPO)
assert.deepEqual([11, 12, 13, 14].map((n) => m.waveOf(m.by.get(n)!)), [1, 2, 3, 2], 'a blocker outside the feed counts one wave')
assert.ok([2, 3].includes(m.waveOf(m.by.get(20)!)), 'a cycle still ends')
const row10 = m.grid.find((r) => r.feature?.number === 10)!
assert.deepEqual([...row10.cells.entries()].map(([w, c]) => [w, c.done, c.open.map((t) => t.number)]), [[1, 1, []], [2, 0, [12, 14]], [3, 0, [13]]])
assert.equal(m.grid.at(-1)!.feature, null, 'tickets with no Feature sit in the last row')
assert.equal(m.maxWave, 3)
const order = build([F(1, [2]), T(2, { parent: ref(1), labels: [{ name: 'later' }] }), F(3, [4, 5]), T(4, { parent: ref(3) }), T(5, { parent: ref(3) })], [], REPO)
assert.deepEqual(order.grid.map((r) => r.number), [3, 1], 'a Feature whose open tickets are all held sorts after live work')
assert.equal(m.holds(12), 1)

// Feature roll-up: Needs you beats In progress beats Ready beats Blocked beats Held; all closed is done; waits name outside blockers.
const roll = (kids: Partial<Row>[]) => {
  const rows = [F(1, kids.map((_, i) => 2 + i)), ...kids.map((o, i) => T(2 + i, { parent: ref(1), ...o })), T(50)]
  const b = build(rows, [M(1, 'A')], REPO)
  return b.featureState(b.by.get(1)!)
}
assert.equal(roll([{ blocked_by: [ref(50)] }, { leases: [lease('Coding')] }, { card: { stage: { name: 'Needs you' } } }]).kind, 'you')
assert.equal(roll([{ blocked_by: [ref(50)] }, { leases: [lease('Coding')] }]).kind, 'run')
assert.equal(roll([{ blocked_by: [ref(50)] }, {}]).kind, 'ready')
assert.equal(roll([{ blocked_by: [ref(50)] }, { labels: [{ name: 'later' }] }]).kind, 'blk')
assert.equal(roll([{ state: 'closed' }, { state: 'closed' }]).kind, 'done')
const waits = roll([{ blocked_by: [ref(50), ref(3)] }, {}])
assert.deepEqual([waits.waits.map((w) => w.number), waits.done, waits.tickets.length], [[50], 0, 2])
assert.equal(build([F(1, [])], [M(1, 'A')], REPO).featureState(F(1, [])).kind, 'ready', 'a Feature not yet ticketed reads by itself')

// Milestones come from the API in its order; a Feature lists only its tickets in each milestone; gates are blockers in other milestones.
const split = [
  F(1, [2, 3, 4]),
  T(2, { parent: ref(1) }), T(3, { parent: ref(1), state: 'closed' }),
  T(4, { parent: ref(1), milestone: { number: 2, title: 'B' }, blocked_by: [ref(2)] }),
  T(5, { milestone: null, parent: ref(1) }),
]
const sm = build(split, [M(2, 'B', 1, 0), M(1, 'A', 2, 130)], REPO)
assert.deepEqual(sm.milestones.map((v) => v.milestone.title), ['B', 'A'])
// The graph filtered to milestones keeps only that milestone's tickets; waves still count across the project.
const onlyB = sm.graph([2])
assert.deepEqual(onlyB.rows.map((r) => [r.number, [...r.cells.entries()].map(([w, c]) => [w, c.open.map((t) => t.number)])]), [[1, [[2, [4]]]]])
assert.equal(onlyB.maxWave, 2)
assert.deepEqual(sm.graph([7]).rows, [], 'a milestone with no tickets has an empty graph')
assert.deepEqual(sm.graph([1, 2]).rows[0].left, 2, 'two milestones together keep both their tickets')
const [b, a] = sm.milestones
assert.deepEqual(a.features.map((x) => [x.f.number, x.s.tickets.map((t) => t.number), x.s.done]), [[1, [2, 3], 1]])
assert.deepEqual(b.features.map((x) => [x.f.number, x.s.tickets.map((t) => t.number)]), [[1, [4]]])
assert.deepEqual(b.gates.map((g) => g.number), [2])
assert.deepEqual(b.tickets.map((g) => [g.kind, g.rows.map((t) => t.number)]), [['blk', [4]]], 'the Tickets view groups open tickets by state')
assert.deepEqual([a.tickets.map((g) => [g.kind, g.rows.map((t) => t.number)]), a.loose], [[['ready', [2]]], []])
const lone = build([T(1), T(2, { parent: ref(99) })], [M(1, 'A')], REPO).milestones[0]
assert.deepEqual(lone.loose.map((t) => t.number), [1, 2], 'a ticket whose Feature is outside the feed is listed with no Feature')
assert.deepEqual(a.gates, [])
assert.deepEqual([a.closed, a.total, a.open.remaining], [1, 2, 1], 'card counts are the milestone\'s tickets from rows, not GitHub counters or Features')
// Served counts from tracking replace the rows' totals, so closed tickets beyond the served rows still count; segments stay from open rows.
const counted = build([T(1), T(2, { state: 'closed' })], [{ ...M(1, 'A'), tickets: { open: 5, closed: 738 } }], REPO)
const [cm] = counted.milestones
assert.deepEqual([cm.closed, cm.total, cm.open.remaining], [738, 743, 1], 'card totals come from tracking\'s Task and Bug counts')
assert.deepEqual(counted.project, { total: 743, remaining: 5 }, 'the summary adds every milestone\'s totals')
assert.deepEqual(projectTotals([{ closed: 1, total: 2 }], [T(9), T(10, { state: 'closed', milestone: null })]), { total: 4, remaining: 2 }, 'tickets in no milestone join the summary')
assert.equal(sm.msOf(sm.by.get(5)!), null, 'an issue with no milestone takes none from its Feature')

// A project with no Features, no milestones or no rows still builds.
const bare = build([T(1), T(2, { blocked_by: [ref(1)] })], [], REPO)
assert.deepEqual([bare.milestones.length, bare.grid.length, bare.ready.map((t) => t.number), bare.blocked.map((t) => t.number)], [0, 1, [1], [2]])
const none = build([], [], REPO)
assert.deepEqual([none.grid.length, none.now.length, none.sections.length, none.maxWave, none.overall.total], [0, 0, 0, 1, 0])

// Now lists tickets with work on them, grouped by milestone in API order, Needs you first.
const busy = build([T(1, { leases: [lease('Coding')] }), T(2, { card: { status: { name: 'In Progress' }, stage: { name: 'Needs you' } } }), T(3, { milestone: null, leases: [lease('Merging')] }), T(4)], [M(1, 'A')], REPO)
assert.deepEqual(busy.sections.map((s) => [s.name, s.rows.map((t) => t.number)]), [['A', [2, 1]], ['No milestone', [3]]])
assert.deepEqual(tally(busy.now), { total: 3, done: 0, remaining: 3, you: 1, run: 2, blk: 0, held: 0, ready: 0 })
console.log('roadmap ok')

// Who: role and short model on top; account (agent prefix dropped), host, age and restarts below; stale past 10 minutes.
const session = { route: 'claude/claude-sonnet-5-5/medium', account: 'claude-acct-a', host: 'mac' }
const w = whoParts({ ...lease('Coding', 40), restarts: 1, session }, 100)
assert.equal(w.top, 'Coder · Sonnet 5.5 medium')
assert.deepEqual(w.items, ['acct-a', 'mac', '60s ago', '1 restart'])
assert.deepEqual(whoParts({ ...lease('Coding', 40), session: { ...session, account: '' } }, 100).items,
  ['mac', '60s ago'])
assert.equal(w.stale, false)
assert.deepEqual(whoParts({ ...lease('Coding', 40), restarts: 2 }, 100).items, ['60s ago', '2 restarts'])
assert.deepEqual(whoParts(lease('Advising', 40), 100, { ...lease('Coding', 30), restarts: 2, escalations: 1 }).items,
  ['60s ago', '2 restarts', '1 escalation'])
assert.equal(whoParts(lease('Coding', 1), 1000).stale, true)
