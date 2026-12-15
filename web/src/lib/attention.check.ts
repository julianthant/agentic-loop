import assert from 'node:assert/strict'
import { activeView } from './active.ts'
import { headlineOf, leadOf } from './attention.ts'
import type { Harness, Round, Row } from './model.ts'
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
const times = (row: Row) => whoOf(row, NOW)[0].items.map((item) => item.text)
const warned = (row: Row) => whoOf(row, NOW)[0].items.filter((item) => item.warn).map((item) => item.text)

const path = `src/${'deeply-nested-module/'.repeat(14)}runtime-environment.ts`
const body = `#7: Task CI is red on 05a25cfe7f.\n\n    at ${path}\n\nThe brief owns three paths and the fix needs a fourth.\nMay this ticket also edit ${'`'}fleet/store/leases.py${'`'}?\n\nRecommendation: yes, one import.`
const asking = R(7, {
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
assert.deepEqual(listed.map((e) => e.reason), ['May this ticket also edit `fleet/store/leases.py`?'], 'the list stays compact')

const linked = { ...asking, card: { ...asking.card, stage: { name: 'Needs you' } }, round: round({ asking: true, hold: 'question' }) }
assert.equal(headlineOf(linked).label, 'Needs you', 'a question the orchestrator linked to a hold is a confirmed decision')
const hold = R(8, { card: { stage: { name: 'Needs you' }, step: { text: 'Pick the release window' } }, round: round({ hold: 'operator' }) })
assert.deepEqual([headlineOf(hold).label, headlineOf(hold).notes[0].lead], ['Needs you', 'Pick the release window'])
const unrounded = { ...asking, card: { status: { name: 'In Progress' }, stage: { name: 'Coding' } }, round: null }
assert.deepEqual([kindOf(unrounded), headlineOf(unrounded).label], ['you', 'Worker question'], 'a question shows before the first stored round')
const textless = { ...asking, card: null, waiting: { questions: [{ id: 'q', text: null }], question_hold: false } }
assert.equal(headlineOf(textless).notes[0].lead, 'The question text is not available')
const two = { ...asking, waiting: { questions: [{ id: 'a', text: 'Use A or B?' }, { id: 'b', text: 'Drop the flag?' }], question_hold: false } }
assert.deepEqual(headlineOf(two).notes.map((n) => [n.label, n.lead]), [[null, 'Use A or B?'], ['Another question', 'Drop the flag?']])
const orchestrator = R(9, { card: { status: { name: 'Waiting' }, step: { text: 'Waiting on: orchestrator (merge slot)' } } })
assert.equal(headlineOf(orchestrator).label, 'Waiting on orchestrator')

assert.deepEqual(leadOf('Decision: keep the old key.\nWhy? It is stored.'), { lead: 'keep the old key.', full: 'Decision: keep the old key.\nWhy? It is stored.' })
assert.deepEqual(leadOf('Pick the schema'), { lead: 'Pick the schema', full: null }, 'a short message needs no second copy')
assert.equal(leadOf('See https://x.test/a?b=1 for logs. Please approve the rerun. It is safe.').lead, 'Please approve the rerun.')
assert.equal(leadOf('The log says:\n> did it fail?\n```\nretry?\n```\nShip v1.2 of a.py now?').lead, 'Ship v1.2 of a.py now?', 'quoted output is not the decision')
const report = `Rebased and reran the suite at 4f9557cb82. ${'The second stall is fixed and pushed. '.repeat(12)}`.trim()
const excerpt = leadOf(report)
assert.ok(excerpt.lead.length <= 201 && excerpt.lead.endsWith('…'))
assert.ok(report.startsWith(excerpt.lead.slice(0, -1)), 'with no decision the lead is an exact excerpt')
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
const failedAsking = { ...failure, round: { ...failure.round!, asking: true }, waiting: { questions: [{ id: 'q', text: 'Skip the flake?' }], question_hold: false } }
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
console.log('attention ok')
