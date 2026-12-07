// Self-check for the model: node src/lib/model.check.ts
import assert from 'node:assert/strict'
import { eventLine, mergeEvents, loopMeta, loopNotes, ago, byAgent, decisions, thresholds, loopHealth, mailDecisions, redRuns, resetOf, span, until, type Run, type Usage } from './panels.ts'
import { apply, emptyStore, remaining, stageOf, strays, ticketOf, type Row } from './model.ts'
import './roadmap.check.ts'

const slots = { capacity: 2, holders: [{ repository: 'team/project', issue: 7, taken_at: 50 }] }
const withSlots = apply(emptyStore, 'test-slots', null, slots)
assert.deepEqual(withSlots.testSlots, slots)
assert.deepEqual(apply(withSlots, 'test-slots', null, { capacity: 2, holders: [] }).testSlots, { capacity: 2, holders: [] })

const card = { stage: { name: 'Coding' }, step: { text: 'Writing tests' } }
const R = (number: number, o: Partial<Row> = {}): Row => ({
  number, title: `t${number}`, state: 'open', milestone: { number: 1, title: 'A' }, parent: null, sub_issues: [], card, leases: [], ...o,
})
const A = { number: 1, title: 'A', open_issues: 3, closed_issues: 1 }
const B = { number: 2, title: 'B', open_issues: 1, closed_issues: 0 }
const rows = [R(10, { sub_issues: [{ number: 11, state: 'open' }] }), R(11)]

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
const U = (o: Partial<Usage>): Usage => ({ key: { host: 'h', agent: 'a', account: 'x' }, available: true, reason: null, windows: [], observed_at: null, quota_until: null, ...o })
assert.equal(resetOf(U({ windows: [{ name: '5h', used_percent: 100, resets_at: 500 }, { name: '7d', used_percent: 50, resets_at: 900 }] }), 100), 500)
assert.equal(resetOf(U({ quota_until: 50 }), 100), null)
const c = apply(emptyStore, 'accounts', null, { last_checked_at: 10, usage: [U({})] })
assert.deepEqual([c.accounts?.usage.length, c.accounts?.last_checked_at], [1, 10])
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
const flag = { repository: 'team/project', issue: 7, tier: 'normal', condition: 'fix', reason: 'stuck: 3 FIX rounds' }
assert.deepEqual(decisions([R(7), ask], [flag]).map((d) => [d.row.number, d.step]), [[7, flag.reason], [8, 'Pick a route']])

// Mail the loop forwarded joins the list from the decisions read and its stream event, and leaves once answered.
const mail = { message_id: 'm1', kind: 'question', sender: 'ctx_1', subject: '#7: which table?', body: 'b', received_at: 5, forward_id: 'f1', answer: null }
const withMail = apply(emptyStore, 'decisions', null, [mail, { ...mail, message_id: 'm2', answer: 'Yes' }])
assert.deepEqual(mailDecisions(withMail.decisions).map((m) => [m.message_id, m.subject]), [['m1', '#7: which table?']])
assert.deepEqual(apply(withMail, 'decisions', null, []).decisions, [])
assert.equal(apply(withMail, 'decisions', null, null).decisions, withMail.decisions, 'a failed read keeps the last list')
assert.deepEqual(mailDecisions(emptyStore.decisions), [])
console.log('model ok')

// An account over its threshold lists the sessions being moved off it, and no other account's.
const moving = { repository: 'o/r', issue: 7, role: 'coder', kind: 'move', account: 'plus', state: 'resting: plus: one session at 5-hour 87% >= 85%; no route' }
const check = { checked_at: 1, next_check_at: 2, hosts_down: [], over_threshold: [{ agent: 'codex', account: 'plus', reason: '5-hour 87% >= 85%' }],
  actions: [moving, { ...moving, issue: 8, account: 'plusplus', state: 'moving: plusplus: one session at weekly 91% >= 90%' }, { ...moving, issue: 9, kind: 'prompt', state: 'started' }] }
assert.deepEqual(thresholds(check).map((t) => [t.account, t.moves.map((m) => m.issue)]), [['plus', [7]]])
assert.deepEqual(thresholds(null), [])

// Agents sort by used share; an agent shows its least-used available account.
const Acct = (agent: string, account: string, available: boolean, used: number, resets_at: number | null = null) =>
  U({ key: { host: 'h', agent, account }, available, windows: [{ name: '5h', used_percent: used, resets_at }] })
assert.deepEqual(byAgent([Acct('codex', 'a', true, 20), Acct('claude', 'b', false, 5), Acct('claude', 'c', true, 90, 500), Acct('claude', 'd', true, 60, 300)], 100)
  .map((g) => [g.agent, g.used, g.reset]), [['claude', 60, 300], ['codex', 20, null]])

const loopRes = { checked_at: 100, next_check_at: 160, actions: [], hosts_down: ['wsl'], over_threshold: [{ agent: 'codex', account: 'a1', reason: 'x' }] }
assert.deepEqual(loopNotes(loopRes), ['Hosts down: wsl'])
assert.deepEqual(loopNotes({ ...loopRes, hosts_down: [] }), [])
const ev = (id: number, kind: string, repository = 'team/project') => ({ id, at: id, repository, issue: 9, role: 'coder', kind, route: 'codex / sol', account: null })
assert.deepEqual(mergeEvents([ev(1, 'started')], [ev(2, 'ended'), ev(1, 'started')]).map((e) => e.id), [2, 1], 'newest first, no repeats')
assert.deepEqual(mergeEvents([], [ev(3, 'prompt'), ev(4, 'interrupt'), ev(5, 'restarted')]).map((e) => e.id), [5], 'prompts and interrupts never show')
assert.equal(mergeEvents([], Array.from({ length: 150 }, (_, i) => ev(i + 1, 'started'))).length, 100)
assert.deepEqual(eventLine(ev(7, 'handed_off'), 'team/project'), { key: 7, at: 7, href: 'https://github.com/team/project/issues/9', label: '#9', kind: 'handed off', detail: 'coder · codex / sol' })
assert.equal(eventLine(ev(7, 'started', 'other/repo'), 'team/project').label, 'other/repo#9')
assert.equal(loopMeta({ request_id: 1, pending: false, result: loopRes }, 160), 'Running · checked 60s ago')
assert.equal(loopMeta({ request_id: 1, pending: false, result: { ...loopRes, paused: true } }, 130), 'Paused · checked 30s ago')
assert.equal(loopMeta(null, 1), undefined)
