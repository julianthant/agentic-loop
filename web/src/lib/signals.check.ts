import assert from 'node:assert/strict'
import { liveLabel, loopTrouble, sampleMeta, staleNotes, withSignals, type LoopResult, type LoopState } from './panels.ts'
import type { Row } from './model.ts'
import { statusOf } from './roadmap.ts'

const now = 10_000
const issues = sampleMeta({ data: [], last_good_at: now - 300, age_seconds: 300, stale: true, error: 'GitHub answered 502' })
assert.deepEqual(staleNotes({ issues }, null, 'o/p', now), ['Issues stale · last read 5m ago · GitHub answered 502'])
assert.deepEqual(staleNotes({ issues: sampleMeta({ data: [], last_good_at: now, stale: false, error: null }) }, null, 'o/p', now), [])
assert.deepEqual(staleNotes({ milestones: sampleMeta({ data: null, last_good_at: null, stale: true, error: null }) }, null, 'o/p', now), ['Milestones stale · never read'])
const fresh = { sources: { 'o/p': { issues: { last_good_at: now - 5, stale: false, error: null } } } }
assert.deepEqual(staleNotes({ issues }, fresh, 'o/p', now), [], 'a newer status frame clears a stale read')
const failing = { sources: { 'o/p': { milestones: { last_good_at: now - 7200, stale: true, error: 'rate limited' } } } }
assert.deepEqual(staleNotes(undefined, failing, 'o/p', now), ['Milestones stale · last read 2h ago · rate limited'])
assert.deepEqual(staleNotes(undefined, failing, 'o/q', now), [])
assert.deepEqual(liveLabel(true, []), { healthy: true, label: 'Live' })
assert.deepEqual(liveLabel(true, ['Issues stale · never read']), { healthy: false, label: 'Stale data' })
assert.deepEqual(liveLabel(false, []), { healthy: false, label: 'Reconnecting…' })

const result = (o: Partial<LoopResult> = {}): LoopResult => ({ checked_at: now - 10, next_check_at: now + 50, actions: [], hosts_down: [], ...o })
const loop = (r: LoopResult, orchestrator_status?: string): LoopState => ({ request_id: 1, pending: false, result: r, orchestrator_status })
assert.deepEqual(loopTrouble(loop(result({ paused: true, hosts_down: ['mac2'] }), 'no orchestrator registered'), undefined, now),
  ['Loop paused', 'Hosts down: mac2', 'No orchestrator registered'])
assert.deepEqual(loopTrouble(loop(result(), 'registered'), undefined, now), [])
assert.deepEqual(loopTrouble(loop(result({ checked_at: now - 600, paused: true })), 'boom', now),
  ['Loop status could not load', 'Loop down · Last check 10m ago', 'Loop paused'])
assert.deepEqual(loopTrouble(null, undefined, now), [])

const R = (number: number, o: Partial<Row> = {}): Row => ({
  number, title: `f / t${number}`, state: 'open', milestone: null, parent: null, sub_issues: [], card: { status: { name: 'Todo' } }, leases: [], ...o,
})
const signalled = result({
  decisions: [{ repository: 'O/P', issue: 1, reason: 'Model drift (coder) · lease a, session b' }, { repository: 'o/q', issue: 2, reason: 'other project' }],
  uncertain_replacements: [{ repository: 'o/p', issue: 2873, role: 'coder', reason: 'replacement dispatch exit unconfirmed' }],
})
const marked = withSignals([R(1), R(2), R(2873)], signalled, 'o/p')
assert.deepEqual(marked.map((r) => r.signals ?? []), [['Loop decision: Model drift (coder) · lease a, session b'], [], ['Uncertain replacement (coder): replacement dispatch exit unconfirmed']])
assert.equal(statusOf(marked[2]).signal, 'Uncertain replacement (coder): replacement dispatch exit unconfirmed')
assert.equal(statusOf(marked[1]).signal, undefined)
assert.deepEqual(withSignals([R(1)], null, 'o/p').map((r) => r.signals), [undefined])

const action = { repository: 'O/P', issue: 1, role: 'coder', kind: 'handoff', state: 'failed: private detail' }
const handed = withSignals([R(1), R(2), R(3), R(4)], result({ actions: [action, { ...action, issue: 2, kind: 'move' },
  { ...action, issue: 3, state: 'waiting: open question' }, { ...action, issue: 4, kind: 'start' }] }), 'o/p')
const failedHandoff = ['Handoff failed (coder): check the worker and the loop log before retrying']
assert.deepEqual(handed.map((r) => r.signals), [failedHandoff, failedHandoff, undefined, undefined], 'a failed handoff or move shows on its ticket, without the private detail')

const decisions = [{ id: 'msg_1', text: null }, { id: 'msg_2', text: 'May #546 edit model.ts?' }]
const asking = R(5, {
  attention: { state: 'operator', decisions, blockers: [], delivery: null },
  card: { status: { name: 'In Progress' }, stage: { name: 'Needs you' }, step: { text: 'Waiting on: operator' } },
  waiting: { questions: [{ id: 'msg_1', text: null }, { id: 'msg_2', text: 'May #546 edit model.ts?' }], question_hold: true },
})
assert.equal(statusOf(asking).label, 'Needs you')
assert.equal(statusOf(asking).step, 'May #546 edit model.ts?')
assert.equal(statusOf({ ...asking, attention: { ...asking.attention!, decisions: [{ id: 'card', text: 'Waiting on: operator' }] }, waiting: { questions: [], question_hold: true } }).step, 'Waiting on: operator')
console.log('signals ok')
