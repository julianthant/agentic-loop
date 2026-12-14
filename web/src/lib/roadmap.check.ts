import assert from 'node:assert/strict'
import { awaitsOperator, isOpen, openingProject, type Milestone, type Ref, type Round, type Row } from './model.ts'
import { build, harnessText, nextUp, nextUpNote, projectTotals, kindOf, statusOf, tally, trackOf, waitOf, whoOf, whoParts, type LiveLease } from './roadmap.ts'
import type { LoopState } from './panels.ts'
import fixture from './next-up.fixture.json' with { type: 'json' }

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

assert.equal(kindOf(T(1, { card: { status: { name: 'Todo' }, stage: { name: 'Needs you' } } })), 'you')
assert.equal(kindOf(T(1, { leases: [lease('Coding')] })), 'run')
for (const card of [{ status: { name: 'In Progress' } }, { status: { name: 'In Progress' }, stage: { name: 'Coding' } }]) {
  assert.equal(kindOf(T(1, { card })), 'ready', 'a card with no round and no lease is not running')
}
assert.equal(kindOf(T(1, { labels: [{ name: 'later' }], blocked_by: [ref(2)] })), 'held')
assert.equal(kindOf(T(1, { blocked_by: [ref(2)] })), 'wait')
assert.equal(statusOf(T(1, { blocked_by: [ref(2, 'OPEN', 'other/repo')] })).step, 'Waiting for other/repo#2')
assert.equal(kindOf(T(1, { blocked_by: [ref(2, 'CLOSED')] })), 'ready')

assert.equal(trackOf(T(1)), null)
assert.deepEqual(trackOf(T(1, { card: { stage: { name: 'Coding' } } })), ['active', 'pending', 'pending', 'pending'])
assert.deepEqual(trackOf(T(1, { card: { stage: { name: 'CI running' } } })), ['done', 'active', 'pending', 'pending'])
assert.deepEqual(trackOf(T(1, { card: { stage: { name: 'Needs you' } }, leases: [lease('Reviewing')] })), ['done', 'done', 'failed', 'pending'])
assert.deepEqual(trackOf(T(1, { card: { stage: { name: 'Merging' } } })), ['done', 'done', 'done', 'active'])
assert.deepEqual(trackOf(T(1, { card: null, pull_request: { number: 9 } })), ['done', 'active', 'pending', 'pending'])
assert.deepEqual(trackOf(T(1, { card: null, pull_request: { number: 9, merged_at: 'x' } })), ['done', 'done', 'done', 'done'])
assert.equal(trackOf(T(1, { state: 'closed', card: { stage: { name: 'Coding' } } })), null)

const round = (state: string, o: Partial<Round> = {}): Round => ({ state, ci_rounds: 0, fix_rounds: 0, blocked: null, ...o })
const at = (state: string, o: Partial<Round> = {}, row: Partial<Row> = {}) => T(1, { leases: [lease('Coding')], round: round(state, o), ...row })
for (const [states, track] of [
  [['coding', 'fix'], ['active', 'pending', 'pending', 'pending']],
  [['ci_pending', 'ci_retry'], ['done', 'active', 'pending', 'pending']],
  [['ci_failed'], ['done', 'failed', 'pending', 'pending']],
  [['ci_green', 'reviewing'], ['done', 'done', 'active', 'pending']],
  [['push', 'landing', 'landing_check', 'landing_retry'], ['done', 'done', 'done', 'active']],
] as const) {
  for (const state of states) assert.deepEqual(trackOf(at(state)), track, state)
}
assert.deepEqual(trackOf(at('reviewing', {}, { pull_request: { number: 9, merged_at: 'x' } })), ['done', 'done', 'done', 'done'])
assert.deepEqual(trackOf(at('ci_green', {}, { card: null, leases: [] })), ['done', 'done', 'active', 'pending'])
assert.deepEqual(trackOf(at('landing', { blocked: 'moved' })), ['done', 'done', 'done', 'failed'])
assert.deepEqual(trackOf(at('reviewing', {}, { card: { stage: { name: 'Needs you' } } })), ['done', 'done', 'failed', 'pending'])

const stale = { stage: { name: 'Coding' }, step: { text: 'Waiting on: operator' } }
assert.deepEqual(statusOf(at('ci_pending', { ci_rounds: 1, fix_rounds: 2 }, { card: stale })),
  { label: 'Task CI running', step: null, counters: 'CI 1/3 · FIX 2/3', blocked: null })
const live = { stage: { name: 'Coding' }, step: { text: 'Writing tests' } }
assert.equal(statusOf(at('coding', {}, { card: live })).step, 'Writing tests')
const held = { stage: { name: 'Needs you' }, step: { text: 'Pick one' } }
for (const card of [stale, { stage: { name: 'Coding' }, step: { text: 'Waiting on: operator — Mac2 offline' } }]) {
  const leased = { card, leases: [lease('Coding')] }
  for (const row of [T(1, leased), at('coding', { asking: false }, { card }), at('coding', { asking: true }, { card })]) {
    assert.equal(awaitsOperator(row), true)
    assert.deepEqual([kindOf(row), statusOf(row).label, statusOf(row).step], ['you', 'Needs you', card.step.text])
  }
}
for (const [card, hold] of [[held, 'question']] as const) {
  const before = at('coding', { asking: true, hold }, { card })
  const after = at('coding', { asking: false, hold }, { card })
  assert.deepEqual([kindOf(before), statusOf(before).label, statusOf(before).step], ['you', 'Needs you', card.step.text])
  assert.deepEqual([kindOf(after), statusOf(after).label, statusOf(after).step], ['run', 'Coding', null])
  assert.deepEqual(trackOf(after), ['active', 'pending', 'pending', 'pending'])
}
assert.equal(kindOf(at('reviewing', { hold: 'operator' }, { card: held })), 'you')
assert.equal(statusOf(at('coding', {}, { card: stale, leases: [] })).step, null)
assert.deepEqual(statusOf(at('coding', { blocked: 'no access' }, { card: stale, leases: [] })),
  { label: 'Blocked', step: null, counters: 'CI 0/3 · FIX 0/3', blocked: 'no access' })
assert.deepEqual(statusOf(at('reviewing', {}, { card: { stage: { name: 'Needs you' }, step: { text: 'Pick one' } } })),
  { label: 'Needs you', step: 'Pick one', counters: 'CI 0/3 · FIX 0/3', blocked: null })
assert.deepEqual(statusOf(T(1, { card: stale })), { label: 'Needs you', step: 'Waiting on: operator', counters: null, blocked: null })
assert.deepEqual(statusOf(T(1)), { label: 'Available', step: null, counters: null, blocked: null })

const raw = { number: 9, state: 'MERGED', url: 'https://github.com/o/other/pull/9', repository: { nameWithOwner: 'o/other' } }
for (const pull_request of [{ number: 9, merged_at: 'x' }, raw]) {
  const spent = at('coding', { ci_rounds: 1, fix_rounds: 2, blocked: 'old', asking: true }, { card: held, pull_request })
  const bare = T(1, { card: held, pull_request })
  assert.deepEqual(statusOf(spent), { label: 'Merged', step: null, counters: 'CI 1/3 · FIX 2/3', blocked: null })
  assert.deepEqual(statusOf(bare), { label: 'Merged', step: null, counters: null, blocked: null })
  for (const row of [spent, bare]) {
    assert.deepEqual(trackOf(row), ['done', 'done', 'done', 'done'])
    assert.equal(kindOf(row), 'run')
  }
}

const on = (number: number, repository = REPO) => [{ repository, number }]
const blockedBy = (number: number, blocked: string, o: Partial<Round> = {}, row: Partial<Row> = {}) =>
  T(number, { card: { stage: { name: 'Coding' } }, round: round('coding', { blocked, ...o }), ...row })
const examples = [
  blockedBy(2446, 'Waiting on: issue:2554', { waits_on: on(2554) }),
  blockedBy(2523, 'Waiting on: issue:2530. Merge after the ruling.', { waits_on: on(2530) }),
]
const waiting = (m: ReturnType<typeof build>) => [...m.by.values()].filter((t) => isOpen(t) && kindOf(t) === 'wait').sort((a, b) => a.number - b.number)
const queued = T(4, { round: round('coding') })
const custody = [{ resource: 'test copy', host: null, retired: false, holder: null, queue: [{ issue: 4, since: 1 }] }]
const idle = build([...examples, T(2530, { leases: [lease('Coding')] }), T(2554), queued], [M(1, 'A')], REPO, custody)
assert.deepEqual(waiting(idle).map((t) => t.number), [4, 2446, 2523])
assert.deepEqual(idle.now.map((t) => t.number), [2530])
assert.deepEqual([idle.blocked, idle.overall.blk, idle.overall.wait], [[], 0, 3])
for (const row of waiting(idle)) {
  assert.equal(kindOf(row), 'wait')
  assert.deepEqual([statusOf(row).label, statusOf(row).blocked], ['Waiting', null])
  assert.ok(!trackOf(row)!.includes('failed') && !trackOf(row)!.includes('active'))
}
assert.equal(waiting(idle)[0].parked, 'Queued for test copy, #1')
assert.equal(waiting(idle)[1].parked, 'Waiting on: issue:2554')

const parkedIn = (row: Row, others: Row[] = [], projects: Record<string, Row[]> = {}) =>
  waiting(build([row, ...others], [], REPO, [], projects)).map((t) => t.number)
const dependent = blockedBy(1, 'Waiting on: issue:2', { waits_on: on(2) })
assert.deepEqual(parkedIn(dependent, [T(2)]), [1])
assert.deepEqual(parkedIn(dependent, [T(2, { state: 'closed' })]), [], 'a wait on a closed issue has ended')
const ended = (row: Row, others: Row[]) => build([row, ...others], [M(1, 'A')], REPO).by.get(row.number)!
for (const row of [
  ended(blockedBy(2873, 'Waiting on: issue:2871', { waits_on: on(2871) }), [T(2871, { state: 'closed' })]),
  ended(blockedBy(2873, 'Waiting on: issue:2871'), [T(2871, { state: 'closed' })]),
  blockedBy(2873, 'Waiting on: issue:2871', { waits_on: on(2871) }, { blocked_by: [ref(2871, 'CLOSED')] }),
  ended(blockedBy(2873, 'Waiting on: issue:2871', { waits_on: on(2871) }, { card: { stage: { name: 'Coding' }, step: { text: 'Waiting on: issue:2871' } } }), [T(2871, { state: 'closed' })]),
]) {
  assert.equal(kindOf(row), 'run')
  assert.equal(waitOf(row), null)
  assert.deepEqual(statusOf(row), { label: 'Coding', step: null, counters: 'CI 0/3 · FIX 0/3', blocked: null })
  assert.deepEqual(trackOf(row), ['active', 'pending', 'pending', 'pending'])
}
assert.equal(kindOf(ended(blockedBy(1, 'Waiting on: issue:2 and issue:3'), [T(2, { state: 'closed' }), T(3)])), 'wait', 'one open reference keeps the wait')
for (const stage of ['Coding', 'Waiting']) {
  const step = (text: string, o: Partial<Row> = {}) => T(2834, { card: { status: { name: 'In Progress' }, stage: { name: stage }, step: { text } }, ...o })
  for (const row of [
    ended(step('Waiting on: #3228'), [T(3228, { state: 'closed' })]),
    ended(step('Waiting on: issue:3228'), [T(3228, { state: 'closed' })]),
    step('Waiting on: o/p#3228', { blocked_by: [ref(3228, 'CLOSED')] }),
    ended(step('Waiting on: #3228', { round: round('coding') }), [T(3228, { state: 'closed' })]),
  ]) {
    assert.notEqual(kindOf(row), 'wait', `${stage}: ${row.card?.step?.text}`)
    assert.equal(waitOf(row), null)
    assert.ok(!/3228/.test(statusOf(row).step ?? ''))
  }
  assert.equal(kindOf(ended(step('Waiting on: #3228'), [T(3228)])), 'wait')
}
const shown = build([
  blockedBy(1, 'Waiting on: issue:2', { waits_on: on(2) }), T(2),
  T(3, { card: { ...todo, step: { text: 'Waiting on: #4' } } }), T(4),
  blockedBy(5, 'Waiting on: issue:6', { waits_on: on(6) }), T(6, { state: 'closed' }),
  T(7, { card: { ...todo, step: { text: 'Waiting on: #6' } } }),
], [M(1, 'A')], REPO)
for (const row of shown.by.values()) {
  const said = [statusOf(row).step, waitOf(row)].some((text) => /^waiting on:\s*(?:issue|ticket|#|[\w.-]+\/)/i.test(text ?? ''))
  assert.equal(said, shown.blockers(row).length > 0, `#${row.number} names a wait only when it waits on an open issue`)
}
assert.deepEqual([1, 3].map((n) => shown.blockers(shown.by.get(n)!).map((b) => b.number)), [[2], [4]])
assert.deepEqual(parkedIn(dependent), [1])
assert.deepEqual(parkedIn(blockedBy(1, 'Waiting on: ticket:Team/Other#2', { waits_on: on(2, 'team/other') }), [], { 'Team/Other': [T(2)] }), [1])
assert.deepEqual(parkedIn(blockedBy(1, 'Waiting on: issue:2'), [T(2)]), [1], 'older rounds may lack parsed references')
assert.deepEqual(parkedIn(blockedBy(1, 'x', { needs_person: true }, { leases: [lease('Coding')] })), [])
assert.deepEqual(parkedIn(blockedBy(1, 'x', { needs_person: true, asking: true })), [])

const operator = blockedBy(2554, 'Waiting on: operator (Duo approval)', { needs_person: true })
assert.equal(kindOf(operator), 'you')
assert.deepEqual(statusOf(operator), { label: 'Needs you', step: operator.round!.blocked, counters: 'CI 0/3 · FIX 0/3', blocked: null })
const seat = at('ci_failed', { blocked: 'base conflict: waiting for a coder' }, { leases: [] })
const advisorSeat = blockedBy(1, 'waiting: no free advisor seat')
const custodyWait = blockedBy(1, 'Waiting on: custody for the timing window')
const declaredOnCard = T(1, { card: { ...todo, step: { text: 'Waiting on: ticket:2' } } })
for (const row of [dependent, seat, advisorSeat, custodyWait, declaredOnCard]) {
  const reason = row.round?.blocked ?? row.card?.step?.text
  assert.equal(kindOf(row), 'wait')
  assert.equal(waitOf(row), reason)
  assert.equal(statusOf(row).step, reason)
  assert.equal(statusOf(row).blocked, null)
  assert.ok(!trackOf(row)?.includes('failed'))
}
for (const row of [at('ci_failed', { blocked: 'stuck: 3 red CI rounds' }), at('fix', { blocked: 'stuck: 3 FIX rounds' }),
  at('landing', { blocked: 'Landing CI ended with cancelled.' }), blockedBy(1, 'Refused handback: unknown head'),
  blockedBy(1, 'Waiting on: issue:2 then operator ruling', { waits_on: [] })]) {
  assert.equal(kindOf(row), 'blk')
  assert.equal(statusOf(row).label, 'Blocked')
}

const only = build([
  T(1, { round: round('ci_pending') }), T(2, { card: null, round: round('reviewing') }), T(3, { card: null, round: round('landing') }),
  T(4, { round: round('coding', { blocked: 'no access' }) }), T(5),
], [M(1, 'A')], REPO)
assert.deepEqual(only.now.map((t) => t.number), [3, 2, 1, 4], 'a stored round is work in Now without a lease or a live card')
assert.deepEqual(only.milestones[0].tickets.map((g) => [g.kind, g.rows.map((t) => t.number)]), [['run', [1, 2, 3]], ['blk', [4]], ['ready', [5]]])
assert.deepEqual(statusOf(only.by.get(4)!), { label: 'Blocked', step: null, counters: 'CI 0/3 · FIX 0/3', blocked: 'no access' })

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

const roll = (kids: Partial<Row>[]) => {
  const rows = [F(1, kids.map((_, i) => 2 + i)), ...kids.map((o, i) => T(2 + i, { parent: ref(1), ...o })), T(50)]
  const b = build(rows, [M(1, 'A')], REPO)
  return b.featureState(b.by.get(1)!)
}
assert.equal(roll([{ blocked_by: [ref(50)] }, { leases: [lease('Coding')] }, { card: { stage: { name: 'Needs you' } } }]).kind, 'you')
assert.equal(roll([{ blocked_by: [ref(50)] }, { leases: [lease('Coding')] }]).kind, 'run')
assert.equal(roll([{ blocked_by: [ref(50)] }, {}]).kind, 'ready')
assert.equal(roll([{ blocked_by: [ref(50)] }, { labels: [{ name: 'later' }] }]).kind, 'wait')
assert.equal(roll([{ state: 'closed' }, { state: 'closed' }]).kind, 'done')
const waits = roll([{ blocked_by: [ref(50), ref(3)] }, {}])
assert.deepEqual([waits.waits.map((w) => w.number), waits.done, waits.tickets.length], [[50], 0, 2])
assert.equal(build([F(1, [])], [M(1, 'A')], REPO).featureState(F(1, [])).kind, 'ready', 'a Feature not yet ticketed reads by itself')

const split = [
  F(1, [2, 3, 4]),
  T(2, { parent: ref(1) }), T(3, { parent: ref(1), state: 'closed' }),
  T(4, { parent: ref(1), milestone: { number: 2, title: 'B' }, blocked_by: [ref(2)] }),
  T(5, { milestone: null, parent: ref(1) }),
]
const sm = build(split, [M(2, 'B', 1, 0), M(1, 'A', 2, 130)], REPO)
assert.deepEqual(sm.milestones.map((v) => v.milestone.title), ['B', 'A'])
const onlyB = sm.graph([2])
assert.deepEqual(onlyB.rows.map((r) => [r.number, [...r.cells.entries()].map(([w, c]) => [w, c.open.map((t) => t.number)])]), [[1, [[2, [4]]]]])
assert.equal(onlyB.maxWave, 2)
assert.deepEqual(sm.graph([7]).rows, [], 'a milestone with no tickets has an empty graph')
assert.deepEqual(sm.graph([1, 2]).rows[0].left, 2, 'two milestones together keep both their tickets')
const [b, a] = sm.milestones
assert.deepEqual(a.features.map((x) => [x.f.number, x.s.tickets.map((t) => t.number), x.s.done]), [[1, [2, 3], 1]])
assert.deepEqual(b.features.map((x) => [x.f.number, x.s.tickets.map((t) => t.number)]), [[1, [4]]])
assert.deepEqual(b.gates.map((g) => g.number), [2])
assert.deepEqual(b.tickets.map((g) => [g.kind, g.rows.map((t) => t.number)]), [['wait', [4]]], 'the Tickets view groups open tickets by state')
assert.deepEqual([a.tickets.map((g) => [g.kind, g.rows.map((t) => t.number)]), a.loose], [[['ready', [2]]], []])
const lone = build([T(1), T(2, { parent: ref(99) })], [M(1, 'A')], REPO).milestones[0]
assert.deepEqual(lone.loose.map((t) => t.number), [1, 2], 'a ticket whose Feature is outside the feed is listed with no Feature')
assert.deepEqual(a.gates, [])
assert.deepEqual([a.closed, a.total, a.open.remaining], [1, 2, 1], 'card counts are the milestone\'s tickets from rows, not GitHub counters or Features')
const counted = build([T(1), T(2, { state: 'closed' })], [{ ...M(1, 'A'), tickets: { open: 5, closed: 738 } }], REPO)
const [cm] = counted.milestones
assert.deepEqual([cm.closed, cm.total, cm.open.remaining], [738, 743, 1], 'card totals come from tracking\'s Task and Bug counts')
assert.deepEqual(counted.project, { total: 743, remaining: 5 }, 'the summary adds every milestone\'s totals')
assert.deepEqual(projectTotals([{ closed: 1, total: 2 }], [T(9), T(10, { state: 'closed', milestone: null })]), { total: 4, remaining: 2 }, 'tickets in no milestone join the summary')
assert.equal(sm.msOf(sm.by.get(5)!), null, 'an issue with no milestone takes none from its Feature')

const bare = build([T(1), T(2, { blocked_by: [ref(1)] })], [], REPO)
assert.deepEqual([bare.milestones.length, bare.grid.length, bare.ready.map((t) => t.number), bare.blocked.map((t) => t.number)], [0, 1, [1], []])
assert.deepEqual(waiting(bare).map((t) => t.number), [2])
const none = build([], [], REPO)
assert.deepEqual([none.grid.length, none.now.length, none.sections.length, none.maxWave, none.overall.total], [0, 0, 0, 1, 0])

const busy = build([T(1, { leases: [lease('Coding')] }), T(2, { card: { status: { name: 'In Progress' }, stage: { name: 'Needs you' } } }), T(3, { milestone: null, leases: [lease('Merging')] }), T(4)], [M(1, 'A')], REPO)
assert.deepEqual(busy.sections.map((s) => [s.name, s.rows.map((t) => t.number)]), [['A', [1, 2]], ['No milestone', [3]]], 'a leased row sorts before one with no worker')
assert.deepEqual(tally(busy.now), { total: 3, done: 0, remaining: 3, you: 1, run: 2, blk: 0, wait: 0, held: 0, ready: 0 })

const gateQueue = [{ resource: 'timing-window', host: null, retired: false, holder: { issue: 1, since: 1 }, queue: [{ issue: 8, since: 1 }, { issue: 9, since: 2 }, { issue: 10, since: 3 }] }]
const gate = (n: number, row: Partial<Row> = {}) => blockedBy(n, 'gate pending: copy proof', {}, row)
const gated = build([gate(9, { leases: [lease('Coding', 1)] }), gate(11, { leases: [lease('Coding', 1)] }), gate(10), gate(12)], [M(1, 'A')], REPO, gateQueue)
const byNum = (n: number) => gated.by.get(n)!
assert.equal(kindOf(byNum(9)), 'wait')
assert.equal(byNum(9).parked, 'Queued for timing-window, #2')
assert.deepEqual([statusOf(byNum(9)).label, statusOf(byNum(9)).blocked], ['Waiting', null])
assert.equal(byNum(10).parked, 'Queued for timing-window, #3')
assert.equal(kindOf(byNum(11)), 'blk')
assert.equal(statusOf(byNum(11)).label, 'Blocked')
assert.equal(kindOf(byNum(12)), 'blk')
assert.deepEqual(whoParts(lease('Coding', 1), 100000, lease('Coding', 1), byNum(9).parked).items, ['queued for timing-window, #2'])
assert.equal(whoParts(lease('Coding', 1), 100000, lease('Coding', 1), byNum(9).parked).stale, false)
for (const [state, text] of [['ci_pending', 'Waiting on task CI'], ['ci_retry', 'Waiting on task CI'], ['ci_green', 'Waiting on review'], ['reviewing', 'Waiting on review'], ['coding', null], ['landing', null]] as const)
  assert.equal(waitOf(T(1, { round: round(state) })), text, state)
assert.equal(waitOf(T(1, { round: round('ci_pending'), leases: [lease('Coding')] })), null, 'a lease shows its own route')
assert.equal(waitOf(T(1, { round: round('ci_pending'), state: 'closed' })), null)
assert.equal(waitOf(T(1)), null)
console.log('roadmap ok')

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

assert.equal(harnessText(null, 100), undefined)
assert.equal(harnessText({ liveness: 'live', activity: 'working', output_at: 80, progress_at: 40 }, 100), 'working, active 20s ago')
assert.equal(harnessText({ liveness: 'live', activity: 'idle', waiting: true }, 100), 'waiting')
assert.equal(harnessText({ liveness: 'exited', activity: 'idle', output_at: 30 }, 100), 'exited, active 70s ago')
assert.equal(harnessText({ liveness: 'live', activity: 'working', turn: { phase: 'idle', at: 99, tools: {} } }, 100), 'idle, active 1s ago')
assert.equal(harnessText({ liveness: 'live', turn: { phase: 'generating', at: 80, tools: { call: 100 } } }, 100), 'tool overdue, active 20s ago')
assert.deepEqual(whoParts({ ...lease('Coding', 40), harness: { liveness: 'live', activity: 'idle' } }, 100).items, ['60s ago', 'idle'])

const queuedBatch = T(2874, { labels: [{ name: 'later' }], batch: 3078, card: { ...todo, stage: { name: 'Queued' } } })
assert.equal(kindOf(queuedBatch), 'held')
assert.equal(statusOf(queuedBatch).label, 'Held in batch #3078')
assert.equal(statusOf({ ...queuedBatch, batch: null }).label, 'Held')
assert.equal(statusOf({ ...queuedBatch, card: null }).label, 'Held in batch #3078')

const inBatch = (batch: number | null, o: Partial<Row> = {}) => T(3060, {
  labels: [{ name: 'later' }], card: { status: { name: 'In Progress' }, stage: { name: 'CI running' } },
  round: round('ci_pending', { ci_rounds: 2 }), pull_request: { number: 3060, state: 'closed' }, batch, ...o,
})
assert.equal(kindOf(inBatch(3078)), 'held')
assert.equal(statusOf(inBatch(3078)).label, 'Held in batch #3078')
assert.equal(statusOf(inBatch(null)).label, 'Held')
assert.equal(waitOf(inBatch(3078)), null)
assert.equal(kindOf(inBatch(3078, { leases: [lease('Coding')] })), 'run')
const batchModel = build([inBatch(3078), inBatch(null, { number: 3061 }), T(3062, { round: round('ci_pending'), card: { status: { name: 'In Progress' } } })], [M(1, 'A')], REPO)
assert.equal(waitOf(batchModel.by.get(3062)!), 'Waiting on task CI')
assert.deepEqual(batchModel.now.map((t) => t.number), [3062])
assert.deepEqual(batchModel.held.map((t) => t.number), [3060, 3061])
assert.equal(batchModel.overall.held, 2)
assert.deepEqual(trackOf(inBatch(3078)), ['done', 'pending', 'pending', 'pending'])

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

const leased = (number: number) => T(number, { leases: [lease('Coding')] })
const feeds = { 'o/a': [T(1)], 'o/b': [leased(1), leased(2)], 'o/c': [leased(1)] }
assert.equal(openingProject(['o/a', 'o/b', 'o/c'], null, feeds), 'o/b', 'with no pick the page opens on the project with the most leases')
assert.equal(openingProject(['o/a', 'o/b'], 'o/a', feeds), 'o/a', 'the saved pick survives a reload')
assert.equal(openingProject(['o/a', 'o/b'], 'o/gone', feeds), 'o/b', 'a pick that is no longer configured falls back to the busiest project')
assert.equal(openingProject(['o/a', 'o/c'], null, {}), 'o/a', 'with no leases anywhere the first project opens')
assert.equal(openingProject([], null, {}), undefined)

const ms = (number: number, title: string) => ({ milestone: { number, title } })
const ordered = build([
  T(1, ms(1, 'A')), T(2, ms(2, 'B')), T(3, { ...ms(3, 'C'), leases: [lease('Coding')] }),
  T(4, { ...ms(4, 'D'), card: { status: { name: 'Todo' }, stage: { name: 'Needs you' } } }),
], [M(1, 'A'), M(2, 'B'), M(3, 'C'), M(4, 'D')], REPO)
assert.deepEqual(ordered.milestones.map((v) => v.milestone.title), ['C', 'D', 'A', 'B'], 'milestones with in-flight or needs-you tickets come first, then the rest by number')

const liveLease = (issue: number, o: Partial<ReturnType<typeof lease>> & { started_at?: number; session?: { host?: string; route?: string } } = {}) =>
  ({ ...lease('Coding', 90), issue, repository: REPO, ...o })
const dependencyStep = { status: { name: 'In Progress' }, stage: { name: 'Coding' }, step: { text: 'Waiting on: issue:3228' } }
const leasedWait = T(2834, { card: dependencyStep, round: round('coding'), leases: [lease('Coding')] })
const leasedHeld = T(2835, { labels: [{ name: 'later' }], leases: [lease('Coding')] })
assert.equal(kindOf(leasedWait), 'wait')
assert.equal(kindOf(leasedHeld), 'held')
const kinds = build([leasedWait, leasedHeld], [M(1, 'A')], REPO)
assert.deepEqual(kinds.now.map((t) => t.number), [2834, 2835], 'a leased ticket is in Now whatever its kind')
assert.equal(kinds.inFlight, 2)

const fromFrame = build([T(2834, { card: dependencyStep, round: round('coding') }), T(7, { state: 'closed' }), T(8)], [M(1, 'A')], REPO, [], {},
  { leases: [liveLease(2834), liveLease(7), liveLease(99), { ...liveLease(50), repository: 'other/repo' }] })
assert.deepEqual(fromFrame.now.map((t) => t.number), [99, 7, 2834], 'a lease on a closed or unlisted issue is a Now row')
const unlisted = fromFrame.now.find((t) => t.number === 99)!
assert.match(unlisted.title, /#99/)
assert.equal(unlisted.html_url, 'https://github.com/o/p/issues/99')
assert.equal(fromFrame.inFlight, 3)
assert.equal(fromFrame.by.get(2834)!.leases.length, 1, 'the leases frame fills a listed row')
assert.equal(build([T(1, { leases: [lease('Coding')] })], [], REPO, [], {}, { leases: [] }).inFlight, 0, 'the leases frame is the current set')

const mixedNow = build([
  T(1, { round: round('landing') }), T(2, { leases: [lease('Coding')] }), T(3, { round: round('ci_pending') }),
  T(4, { blocked_by: [ref(9)] }), T(5, { blocked_by: [ref(9)] }), T(9),
], [M(1, 'A')], REPO)
assert.deepEqual(mixedNow.now.map((t) => t.number), [2, 1, 3], 'rows with a lease come before parked rounds')
assert.equal(mixedNow.inFlight, 1, 'in flight counts only leased tickets')
assert.equal(mixedNow.waiting.length, 2)

const coding: LiveLease = { ...lease('Coding', 9_000), started_at: 2_800, session: { route: 'claude/claude-sonnet-5-5/medium', host: 'mac' } }
const reviewing: LiveLease = { ...lease('Reviewing', 9_960), role: 'reviewer', started_at: 9_940 }
const who = whoOf(T(1, { leases: [coding, reviewing] }), 10_000)
assert.deepEqual(who.map((w) => w.top), ['Reviewer', 'Coder · Sonnet 5.5 medium'], 'every lease on the ticket is shown')
assert.deepEqual(who[0].items, ['60s on ticket', '40s ago'])
assert.deepEqual(who[1].items, ['mac', '2h on ticket', '17m ago'])
assert.equal(who[1].items[who[1].ageIndex], '17m ago')

const loopResult = { checked_at: 1, next_check_at: 2, actions: [], hosts_down: ['mac'] }
const onHosts = build([T(1, { leases: [{ ...lease('Coding'), session: { host: 'mac' } }] }), T(2, { leases: [{ ...lease('Coding'), session: { host: 'pc' } }] })],
  [], REPO, [], {}, { loop: { request_id: 1, pending: false, result: loopResult } })
assert.equal(onHosts.haltOf(onHosts.by.get(1)!), 'Host mac is down')
assert.equal(onHosts.haltOf(onHosts.by.get(2)!), null)
const paused = build([T(1, { leases: [lease('Coding')] })], [], REPO, [], {}, { loop: { request_id: 1, pending: false, result: { ...loopResult, hosts_down: [], paused: true } } })
assert.equal(paused.haltOf(paused.by.get(1)!), 'Loop paused')
console.log('now workers ok')
