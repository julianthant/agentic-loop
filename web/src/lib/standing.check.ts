import assert from 'node:assert/strict'
import { activeView } from './active.ts'
import { headlineOf } from './attention.ts'
import type { Round, Row } from './model.ts'
import type { CustodyResource, LoopAction, LoopState } from './panels.ts'
import { build, kindOf, statusOf, trackOf, type LiveLease } from './roadmap.ts'

const REPO = 'o/p'
const NOW = 100_000
const round = (o: Partial<Round> = {}): Round => ({ state: 'coding', ci_rounds: 0, fix_rounds: 0, blocked: null, ...o })
const lease = (o: Partial<LiveLease> = {}): LiveLease =>
  ({ role: 'coder', stage: 'Coding', restarts: 0, started_at: NOW - 600, updated_at: NOW - 30, session: { route: 'claude/claude-opus-5-5/medium', host: 'mac' },
    harness: { liveness: 'live', observed_at: NOW - 5, turn: { phase: 'idle', at: NOW - 60, tools: {} } }, ...o })
const R = (number: number, o: Partial<Row> = {}): Row => ({
  number, title: `area / t${number}`, state: 'open', milestone: { number: 1, title: 'A' }, parent: null, sub_issues: [], type: { name: 'Task' },
  card: { status: { name: 'Todo' } }, leases: [], blocked_by: [], labels: [], ...o,
})
const coding = (number: number, step: string, blocked: string | null = null) => R(number, {
  card: { status: { name: 'In Progress' }, stage: { name: 'Coding' }, step: { text: step } },
  round: round({ blocked }), leases: [lease()],
})
const window = (holder: number | null, queue: number[]): CustodyResource[] => [{
  resource: 'timing-window', host: 'mac', retired: false,
  holder: holder === null ? null : { issue: holder, since: NOW - 300 }, queue: queue.map((issue) => ({ issue, since: NOW - 200 })),
}]
const loopWith = (actions: LoopAction[], paused = false): LoopState =>
  ({ request_id: 1, pending: false, result: { checked_at: NOW, next_check_at: NOW + 60, actions, hosts_down: [], paused } })
const start = (issue: number, state: string): LoopAction => ({ repository: REPO, issue, role: 'coder', kind: 'start', state, tier: 'normal' })
const ready = (number: number, o: Partial<Row> = {}) => R(number, {
  fleet_ticket: { selected: true, priority: 0, rank: 1, issues: [number], batch_label: null, feature: null, milestone: 1, status: 'ready',
    blockers: [], reasons: [], pulls: [], branch: `task/${number}`, commits: [], pr_title: '', pr_body: '' }, ...o,
})
const lead = (row: Row) => headlineOf(row, null, NOW).notes.map((note) => [note.lead, note.tone])
const reasonIn = (m: ReturnType<typeof build>, number: number) =>
  Object.values(activeView([...m.by.values()], REPO).counts).flat().find((entry) => entry.row.number === number)?.reason

const queuedStep = 'Waiting on: custody timing-window; number 1 in the queue'
const queue = build([coding(2, 'Implementing the probe'), coding(3, queuedStep, queuedStep)], [], REPO, window(2, [3]))
const waiter = queue.by.get(3)!
assert.equal(waiter.parked, 'Queued behind #2 for timing-window', 'a queued coder names the ticket holding the resource')
assert.equal(kindOf(waiter), 'wait', 'a custody queue is a wait')
assert.deepEqual([statusOf(waiter).label, statusOf(waiter).blocked], ['Waiting', null])
assert.deepEqual(lead(waiter), [['Queued behind #2 for timing-window', 'muted']], 'the queue wait is neutral and is not repeated as a recorded block')
assert.ok(!trackOf(waiter)!.includes('failed'), 'a queue wait is not a failure on the stage track')
assert.equal(reasonIn(queue, 3), 'Queued behind #2 for timing-window')

const byOperator = build([coding(3, queuedStep)], [], REPO, [{ ...window(null, [3])[0], holder: { issue: null, owner: 'operator', reason: 'Measure', since: NOW - 60 } }])
assert.equal(byOperator.by.get(3)!.parked, 'Queued behind the operator for timing-window')
assert.equal(build([coding(3, queuedStep)], [], REPO, window(null, [3])).by.get(3)!.parked, 'Queued for timing-window', 'a queue with no holder names only the resource')

for (const holder of [coding(2, queuedStep), coding(2, queuedStep, queuedStep), coding(2, 'waiting: timing-window held by o/p#9; you are number 1 in the queue.')]) {
  const held = build([holder], [], REPO, window(2, [])).by.get(2)!
  assert.equal(kindOf(held), 'run', 'the holder is working, not waiting')
  assert.equal(statusOf(held).label, 'Coding')
  assert.deepEqual(lead(held), [['Holds timing-window', 'muted']], 'the holder shows what it is doing now, not the stale queue step')
  assert.equal(reasonIn(build([holder], [], REPO, window(2, [])), 2), 'Holds timing-window')
}
const working = build([coding(2, 'Implementing the probe')], [], REPO, window(2, [])).by.get(2)!
assert.deepEqual(lead(working), [['Implementing the probe', 'muted']], 'a holder with a current step keeps it')

const notStarted = (row: Row, actions: LoopAction[] = [], paused = false) => {
  const m = build([row], [], REPO, [], {}, { loop: loopWith(actions, paused) })
  const shown = m.by.get(row.number)!
  return { kind: kindOf(shown), notes: lead(shown).map(([text]) => text), reason: reasonIn(m, row.number) }
}
const seatWait = start(5, 'waiting: claude/claude-opus-5-5/medium: no free session; codex/gpt-5/high: usage window full')
for (const [row, actions, paused, text] of [
  [ready(5), [seatWait], false, 'No free seat'],
  [ready(5), [start(5, 'waiting: project stopped')], false, 'Project is stopped'],
  [ready(5), [start(5, 'waiting: project execution paused or ticket on hold')], false, 'Project is paused or the ticket is on hold'],
  [ready(5), [start(5, 'waiting: project ticket limit')], false, 'Project is at its ticket limit'],
  [ready(5), [start(5, 'waiting: host down')], false, 'Host is down'],
  [ready(5), [start(5, 'waiting: host quiet for a custody grant')], false, 'Host is held for a custody grant'],
  [ready(5), [], true, 'Loop paused'],
  [ready(5, { start_problem: 'Project is paused.', fleet_ticket: { ...ready(5).fleet_ticket!, rank: null } }), [], false, 'Project is paused'],
] as const) {
  const shown = notStarted(row, [...actions], paused)
  assert.equal(shown.kind, 'ready', `${text}: the ticket is still ready`)
  assert.deepEqual(shown.notes, [text], `${text}: the row says why the loop is not starting it`)
  assert.equal(shown.reason, text, `${text}: the count strip gives the same reason`)
}
assert.deepEqual(notStarted(ready(5), [start(5, 'starting')]).notes, [], 'a ticket the loop is starting has no wait reason')
assert.deepEqual(notStarted(ready(5), [start(6, 'waiting: host down')]).notes, [], 'another ticket\'s wait is not this one\'s')
assert.deepEqual(notStarted(ready(5), [{ ...start(5, 'waiting: host down'), repository: 'o/other' }]).notes, [], 'another project\'s wait is not this one\'s')
console.log('standing ok')
