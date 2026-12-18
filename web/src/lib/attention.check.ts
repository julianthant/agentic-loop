import assert from 'node:assert/strict'
import { activeView, ticketStatus } from './active.ts'
import { headlineOf, leadOf } from './attention.ts'
import { apply, emptyStore, type Attention, type Harness, type Round, type Row } from './model.ts'
import { withSignals } from './panels.ts'
import { build, kindOf, trackOf, whoOf, type LiveLease } from './roadmap.ts'

const REPO = 'o/p'
const NOW = 100_000
const round = (o: Partial<Round> = {}): Round => ({ state: 'coding', ci_rounds: 0, fix_rounds: 0, blocked: null, ...o })
const idle: Harness = { liveness: 'live', observed_at: NOW - 5, turn: { phase: 'idle', at: NOW - 7_200, tools: {} } }
const lease = (o: Partial<LiveLease> = {}): LiveLease =>
  ({ role: 'coder', stage: 'Coding', restarts: 0, started_at: NOW - 14_400, updated_at: NOW - 7_200, session: { route: 'claude/claude-opus-5-5/medium', host: 'mac' }, ...o })
const R = (number: number, o: Partial<Row> = {}): Row => ({
  number, title: `area / t${number}`, state: 'open', milestone: { number: 1, title: 'A' }, parent: null, sub_issues: [], type: { name: 'Task' },
  card: { status: { name: 'In Progress' }, stage: { name: 'Coding' } }, leases: [], blocked_by: [], ...o,
})
const attention = (state: Attention['state'], o: Partial<Attention> = {}) => ({ attention: { state, decisions: [], blockers: [], delivery: null, ...o } })
const decides = (text: string | null, id = 'q1') => attention('operator', { decisions: [{ id, text }] })
const times = (row: Row) => whoOf(row, NOW)[0].items.map((item) => item.text)
const warned = (row: Row) => whoOf(row, NOW)[0].items.filter((item) => item.warn).map((item) => item.text)

const path = `src/${'deeply-nested-module/'.repeat(14)}runtime-environment.ts`
const body = `#7: Task CI is red on 05a25cfe7f.\n\n    at ${path}\n\nThe brief owns three paths and the fix needs a fourth.\nMay this ticket also edit ${'`'}fleet/store/leases.py${'`'}?\n\nRecommendation: yes, one import.`
const asking = R(7, {
  ...attention('orchestrator'),
  card: { status: { name: 'In Progress' }, stage: { name: 'Coding' }, step: { text: 'Waiting on: operator' } },
  round: round({ asking: true, ci_rounds: 2, fix_rounds: 1 }), leases: [lease({ harness: idle })],
  waiting: { questions: [{ id: 'q1', text: `Question from term_1 is still waiting to be forwarded. ${body}` }], question_hold: false },
})
const [flagged] = withSignals([asking], { checked_at: 1, next_check_at: 2, actions: [], hosts_down: [],
  uncertain_replacements: [{ repository: REPO, issue: 7, role: 'coder', reason: 'predecessor stop unconfirmed' }] }, REPO)
const question = headlineOf(flagged)
assert.equal(question.label, 'Worker question', 'an unanswered worker message is not a confirmed operator decision')
assert.equal(question.notes[0].lead, 'May this ticket also edit `fleet/store/leases.py`?', 'the decision comes before the report')
assert.equal(question.notes[0].full, body, 'the original message keeps its paragraphs and identifiers')
assert.equal(question.counters, 'CI 2/3 · FIX 1/3')
assert.deepEqual(question.warnings, ['Question from term_1 is still waiting to be forwarded', 'Uncertain replacement (coder): predecessor stop unconfirmed'],
  'Fleet warnings stay apart from the question')
assert.deepEqual(trackOf(flagged), ['waiting', 'pending', 'pending', 'pending'], 'a question is not a failed check')
const listed = activeView([flagged], REPO).needsYou
assert.deepEqual(listed.map((e) => e.reason), ['May this ticket also edit `fleet/store/leases.py`?'], 'a worker question is the operator\'s to answer')

const linked = { ...asking, ...decides(asking.waiting!.questions[0].text), card: { ...asking.card, stage: { name: 'Needs you' } }, round: round({ asking: true, hold: 'question' }) }
assert.equal(headlineOf(linked).label, 'Needs you', 'a question the orchestrator linked to a hold is a confirmed decision')
assert.deepEqual(headlineOf(linked).notes.map((n) => [n.label, n.lead]), [[null, 'May this ticket also edit `fleet/store/leases.py`?'], ['Recommendation', 'yes, one import.']],
  'the decision and its recommendation each show once')
assert.deepEqual(activeView([linked], REPO).needsYou.map((e) => e.reason), ['May this ticket also edit `fleet/store/leases.py`?'], 'the list stays compact')
const hold = R(8, { ...decides('Pick the release window', 'hold:1'), card: { stage: { name: 'Needs you' }, step: { text: 'Pick the release window' } }, round: round({ hold: 'operator' }) })
assert.deepEqual([headlineOf(hold).label, headlineOf(hold).notes[0].lead], ['Needs you', 'Pick the release window'])
assert.equal(headlineOf(R(9, decides('Waiting on: operator — kit paired-84e77f90e9 ready (asked in msg_0a1b2c3d4e5f)', 'w9'))).notes[0].lead, 'kit paired-84e77f9 ready',
  'a decision drops the operator prefix its status already says, and machine ids')
const unrounded = { ...asking, card: { status: { name: 'In Progress' }, stage: { name: 'Coding' } }, round: null }
assert.deepEqual([kindOf(unrounded), headlineOf(unrounded).label], ['you', 'Worker question'], 'a question shows before the first stored round and is the operator\'s')
const textless = { ...asking, card: null, waiting: { questions: [{ id: 'q', text: null }], question_hold: false } }
assert.equal(headlineOf(textless).notes[0].lead, 'The question text is not available')
const two = { ...asking, waiting: { questions: [{ id: 'a', text: 'Use A or B?' }, { id: 'b', text: 'Drop the flag?' }], question_hold: false } }
assert.deepEqual(headlineOf(two).notes.map((n) => [n.label, n.lead]), [[null, 'Use A or B?'], ['Another question', 'Drop the flag?']])
const orchestrator = R(9, { ...attention('orchestrator'), card: { status: { name: 'Waiting' }, step: { text: 'Waiting on: orchestrator (merge slot)' } } })
assert.equal(headlineOf(orchestrator).label, 'Waiting on orchestrator')

assert.deepEqual(leadOf('Decision: keep the old key.\nWhy? It is stored.'), { lead: 'keep the old key.', full: 'Decision: keep the old key.\nWhy? It is stored.' })
assert.deepEqual(leadOf('Pick the schema'), { lead: 'Pick the schema', full: null }, 'a short message needs no second copy')
assert.equal(leadOf('See https://x.test/a?b=1 for logs. Please approve the rerun. It is safe.').lead, 'Please approve the rerun.')
assert.equal(leadOf('The log says:\n> did it fail?\n```\nretry?\n```\nShip v1.2 of a.py now?').lead, 'Ship v1.2 of a.py now?', 'quoted output is not the decision')
const report = `Rebased and reran the suite at 4f9557cb82. ${'The second stall is fixed and pushed. '.repeat(12)}`.trim()
const excerpt = leadOf(report)
assert.ok(excerpt.lead.length <= 201 && excerpt.lead.endsWith('…'))
assert.ok(report.replace('4f9557cb82', '4f9557c').startsWith(excerpt.lead.slice(0, -1)), 'with no decision the lead is an exact excerpt, apart from its shortened commit hash')
assert.equal(excerpt.full, report)

const reason = 'Waiting on: ticket:3160. Installed build exited 1 before attachment.'
const waiting = R(10, { round: round({ blocked: reason, waits_on: [{ repository: REPO, number: 3160 }] }) })
const waits = build([waiting, R(3160)], [], REPO)
const parked = waits.by.get(10)!
assert.deepEqual([headlineOf(parked).label, headlineOf(parked).notes.map((n) => [n.label, n.lead])], ['Waiting', [[null, reason]]], 'a wait shows its recorded reason once')
assert.deepEqual(waits.blockers(parked).map((b) => b.number), [3160])
assert.ok(!trackOf(parked)!.includes('failed'))

const failure = R(11, { round: round({ state: 'ci_failed', ci_rounds: 3, blocked: 'stuck: 3 red CI rounds' }), signals: ['Loop decision: stuck: 3 red CI rounds', 'Loop decision: model drift'] })
assert.deepEqual([headlineOf(failure).label, headlineOf(failure).notes[0].tone, headlineOf(failure).counters], ['Blocked', 'blk', 'CI 3/3 · FIX 0/3'])
assert.deepEqual(headlineOf(failure).warnings, ['Loop decision: model drift'], 'a warning that repeats the reason is shown once')
assert.ok(trackOf(failure)!.includes('failed'))
const failedAsking = { ...failure, ...attention('orchestrator'), round: { ...failure.round!, asking: true }, waiting: { questions: [{ id: 'q', text: 'Skip the flake?' }], question_hold: false } }
assert.deepEqual(headlineOf(failedAsking).notes.map((n) => [n.label, n.lead]), [[null, 'Skip the flake?'], ['Recorded block', 'stuck: 3 red CI rounds']])
assert.ok(trackOf(failedAsking)!.includes('failed'), 'a question does not hide a red check')

assert.deepEqual(times(asking), ['mac', 'On ticket 4h', 'Waiting', 'Last lease update and activity 2h ago'], 'time on the ticket reads apart from the last activity')
assert.deepEqual(warned(asking), [], 'a worker waiting for an answer is not overdue')
const exited: Harness = { liveness: 'dead', observed_at: NOW - 5, output_at: NOW - 3_600 }
const gone = { ...asking, leases: [lease({ harness: exited })] }
assert.deepEqual(times(gone), ['mac', 'On ticket 4h', 'Worker exited', 'Last lease update 2h ago', 'Last activity 60m ago'])
assert.deepEqual(warned(gone), ['Worker exited', 'Last lease update 2h ago'])
const working = R(12, { round: round(), leases: [lease({ updated_at: NOW - 30, harness: { liveness: 'live', turn: { phase: 'generating', at: NOW - 400, tools: { t: NOW - 10 } } } })] })
assert.deepEqual(warned(working), ['Tool call overdue'])
assert.deepEqual(warned(R(13, { round: round(), leases: [lease({ harness: idle })] })), ['Last lease update and activity 2h ago'], 'an idle worker with nothing to wait for is overdue')

const custody = [{ resource: 'timing-window', host: null, retired: false, holder: null, queue: [{ issue: 14, since: 1 }] }]
const queued = build([R(14, { round: round(), leases: [lease({ harness: idle })] })], [], REPO, custody).by.get(14)!
assert.equal(headlineOf(queued).notes[0].lead, 'Queued for timing-window, #1')
assert.deepEqual([times(queued), warned(queued)], [['mac', 'On ticket 4h', 'Waiting', 'Last activity 2h ago'], []], 'the queue wait shows once, in the status, not again under Who')
assert.equal(headlineOf(asking).question, true, 'a worker question is marked as one')
assert.equal(headlineOf(failure).question, false, 'a Fleet warning is not a worker question')

const unleased = R(15)
assert.deepEqual([whoOf(unleased, NOW), kindOf(unleased), headlineOf(unleased).notes], [[], 'ready', []], 'a ticket with no lease claims no worker')

const operatorStep = { card: { status: { name: 'Waiting' }, stage: { name: 'Needs you' }, step: { text: 'Waiting on: operator' } }, labels: [{ name: 'wait:operator' }] }
const parkedRound = { round: round({ blocked: 'Waiting on: operator', needs_person: true }) }
const says = (row: Row) => { const h = headlineOf(row); return [h.label, h.kind, h.notes.map((n) => n.lead)] }
const on2 = { blockers: [{ repository: REPO, number: 2 }] }
for (const extra of [{}, parkedRound, { leases: [lease({ harness: idle })], round: round() }]) {
  const m = build([R(1, { ...operatorStep, ...extra, ...attention('waiting', on2) }), R(2, { html_url: 'https://github.com/o/p/issues/2' })], [], REPO)
  const row = m.by.get(1)!
  assert.deepEqual(says(row), ['Waiting', 'wait', ['Waits on o/p#2']], 'an answered dependent waits on the issue that blocks it')
  assert.deepEqual(m.blockers(row).map((b) => b.html_url), ['https://github.com/o/p/issues/2'], 'the blocker has a link')
  assert.deepEqual([m.you, m.waiting.map((t) => t.number)], [0, [1]], 'the counts agree that nobody is asked')
}
const faraway = build([R(1, attention('waiting', { blockers: [{ repository: 'x/y', number: 4 }] }))], [], REPO)
assert.deepEqual(faraway.blockers(faraway.by.get(1)!).map((b) => b.html_url), ['https://github.com/x/y/issues/4'], 'a blocker outside the feed still has a link')

for (const [delivery, text] of [['relay', /relay/], ['saved', /saved/], ['pending', /about to wake/], ['claimed', /is waking/], ['sent', /no confirmation/]] as const) {
  const waking = build([R(1, { ...operatorStep, ...parkedRound, ...attention('answered', { delivery }), signals: ['Loop decision: Waiting on: operator'] })], [], REPO)
  const head = headlineOf(waking.by.get(1)!)
  assert.deepEqual([head.label, waking.you], ['Answered', 0], 'an answer is settled while the worker wakes')
  assert.match(head.fleet!, text)
  assert.deepEqual(head.notes.map((n) => n.lead), [head.fleet], 'the old wait is not asked again')
  assert.deepEqual(head.warnings, [], 'a loop line that repeats the settled wait is not a warning')
}
const stuckDelivery = headlineOf(R(1, attention('operator', { decisions: [{ id: 'n', text: 'Ship it?' }], delivery: 'sent' })))
assert.deepEqual([stuckDelivery.label, stuckDelivery.notes.map((n) => n.label)], ['Needs you', [null, 'Delivery']], 'a new question keeps the earlier delivery visible')
const sideQuestion = headlineOf({ ...asking, ...decides('gate pending: copy proof', 'gate:g') })
assert.deepEqual(sideQuestion.notes.map((n) => n.label), [null, 'Worker question'], 'a worker question beside a gate stays marked as one')

const unsure = { ...operatorStep, ...parkedRound }
const [stale, missing] = [headlineOf(R(1, { ...unsure, ...attention('stale') })), headlineOf(R(1, { ...unsure, ...attention('unknown') }))]
assert.deepEqual([stale.label, missing.label, stale.kind, missing.kind], ['Unconfirmed', 'Unconfirmed', 'wait', 'wait'])
assert.match(stale.warnings[0], /out of date/)
assert.match(missing.warnings[0], /cannot confirm/)
assert.deepEqual(headlineOf(R(1, { round: round({ state: 'reviewing' }), ...attention('stale') })).label, 'Reviewing', 'a stale read keeps the stage of a ticket that asks nothing')
const lastKnown = headlineOf(R(1, { ...unsure, ...attention('stale', { decisions: [{ id: 'w', text: 'Waiting on: operator' }] }) }))
assert.deepEqual([lastKnown.label, lastKnown.warnings.length], ['Needs you', 1], 'a last known decision stays, marked as out of date')

const gated = build([R(1, { round: round({ blocked: 'gate pending: copy proof' }), ...attention('operator', { ...on2, decisions: [{ id: 'gate:g', text: 'gate pending: copy proof' }] }) }), R(2)], [], REPO)
assert.deepEqual(says(gated.by.get(1)!), ['Needs you', 'you', ['gate pending: copy proof']], 'a protected gate stays visible on a blocked ticket')
assert.deepEqual([gated.you, gated.blockers(gated.by.get(1)!).map((b) => b.number)], [1, [2]])

const frames = [decides('Use A?', 'm1'), attention('answered', { delivery: 'saved' }), attention('none'), decides('Use A?', 'm2'), decides('Use A?', 'm2')]
assert.deepEqual(frames.map((frame) => {
  const m = build([R(1, { ...operatorStep, ...frame })], [], REPO)
  return [m.you, activeView([...m.by.values()], REPO).needsYou.length]
}), [[1, 1], [0, 0], [0, 0], [1, 1], [1, 1]], 'the roadmap count and Needs you agree after every refresh')

const deferred = R(1, { ...operatorStep, labels: [{ name: 'held' }], card: { ...operatorStep.card, status: { name: 'Held' } }, ...attention('none') })
const roadmapOf = (row: Row) => { const m = build([row], [], REPO); return [kindOf(m.by.get(1)!), m.you, headlineOf(m.by.get(1)!).label] }
assert.deepEqual(roadmapOf(deferred), ['held', 0, 'Held'], 'a deferred ticket reads as Held on the roadmap')
assert.deepEqual(roadmapOf({ ...deferred, ...decides('Use A?') }), ['you', 1, 'Needs you'], 'a question on a Held ticket still reads as Needs you')
const display = (row: Row) => ticketStatus(row, headlineOf(row))
assert.deepEqual(display(R(31, { leases: [lease()] })), { kind: 'run', label: 'Coding' })
assert.deepEqual(display(R(32, { round: round({ state: 'ci_pending' }) })), { kind: 'run', label: 'Task CI running' })
assert.deepEqual(display(R(33, { round: round({ state: 'reviewing' }) })), { kind: 'run', label: 'Reviewing' })
assert.deepEqual(display(linked), { kind: 'you', label: 'Needs you', detail: 'Waiting on operator' })
assert.deepEqual(display(deferred), { kind: 'held', label: 'Held' })
assert.deepEqual(display(R(34, { card: { status: { name: 'Todo' } } })), { kind: 'ready', label: 'Available' })

const forwarding = R(35, { ...attention('unknown'), ...operatorStep, leases: [lease({ harness: idle, updated_at: NOW })],
  waiting: { questions: [{ id: 'q', text: null }], question_hold: false }, signals: ['Worker replacement failed'] })
const first = apply(emptyStore, 'issues', REPO, [forwarding], undefined, NOW)
const refreshed = { ...forwarding, leases: [lease({ harness: idle, updated_at: NOW + 50 })] }
const refresh = apply(first, 'issues', REPO, [refreshed], undefined, NOW + 50)
const pending = headlineOf(refresh.issues[REPO][0], null, NOW + 55)
assert.equal(pending.label, 'Syncing status')
assert.deepEqual(pending.warnings, ['Worker replacement failed'], 'only the temporary ownership warning waits')
assert.match(headlineOf(refresh.issues[REPO][0], null, NOW + 91).warnings[0], /cannot confirm/, 'refresh cannot extend the grace period')
const resolved = apply(refresh, 'issues', REPO, [{ ...forwarding, ...decides('Approve the window?') }], undefined, NOW + 56)
assert.deepEqual([display(resolved.issues[REPO][0]).label, display(resolved.issues[REPO][0]).detail], ['Needs you', 'Waiting on operator'])
const resuming = { ...forwarding, leases: [lease({ harness: idle, updated_at: NOW + 120 })], waiting: null, labels: [{ name: 'wait:operator' }], card: { status: { name: 'Waiting' }, step: { text: 'Preparing the copy' } } }
const resumed = apply(resolved, 'issues', REPO, [resuming], undefined, NOW + 120)
assert.equal(headlineOf(resumed.issues[REPO][0], null, NOW + 121).label, 'Syncing status')
assert.match(headlineOf({ ...resumed.issues[REPO][0], leases: [] }, null, NOW + 121).warnings[0], /cannot confirm/)
console.log('attention ok')
