import { parseHealth, type SystemHealth } from './system-health.ts'
import assert from 'node:assert/strict'
import { chipOf, healthOf, readRunner, type RunnerReport, type SuiteRun } from './health.ts'
import { apply, emptyStore } from './model.ts'

const sha = 'a'.repeat(40)
const run = (o: Partial<SuiteRun> = {}): SuiteRun => ({ sha, started_at: 100, duration: 60, outcome: 'pass', reason: null, red: [], ...o })
const report = (o: Partial<RunnerReport> = {}): RunnerReport => ({ pending: null, run: run(), tickets: [], breaker: null, ...o })
const red = [{ path: 'a.test.ts', error: 'boom' }, { path: 'b.test.ts', error: 'bang' }]

assert.equal(healthOf(undefined, 220), null)
assert.equal(healthOf(report({ run: null }), 220), null)

assert.deepEqual(healthOf(report(), 220), { state: 'pass', sha, when: 'finished 60s ago', reason: null, red: null, tickets: [], breaker: null })

const failed = healthOf(report({ run: run({ outcome: 'fail', red }), tickets: [7, 9] }), 220)!
assert.deepEqual([failed.state, failed.red, failed.tickets], ['fail', 2, [7, 9]])
const unfiled = healthOf(report({ run: run({ outcome: 'fail', red }) }), 220)!
assert.deepEqual([unfiled.red, unfiled.tickets], [2, []])

const skipped = healthOf(report({ run: run({ outcome: 'not run', reason: 'the runner checkout is dirty' }), tickets: [7] }), 220)!
assert.deepEqual([skipped.state, skipped.reason, skipped.red, skipped.tickets], ['not run', 'the runner checkout is dirty', null, []])

const next = 'b'.repeat(40)
const pending = { sha: next, started_at: 190 }
const running = healthOf(report({ pending, run: run({ outcome: 'fail', red }) }), 220)!
assert.deepEqual([running.state, running.sha, running.when, running.red], ['running', next, 'started 30s ago', null])
assert.equal(healthOf(report({ pending, run: null }), 220)!.state, 'running')

assert.equal(healthOf(report({ breaker: { reason: '12 files newly red' } }), 220)!.breaker, '12 files newly red')
const tripped = healthOf(report({ run: null, breaker: { reason: 'host down' } }), 220)!
assert.deepEqual([tripped.state, tripped.sha, tripped.breaker], [null, null, 'host down'])

const chip = (r: RunnerReport | undefined, error?: string) => chipOf(healthOf(r, 220), error)
assert.equal(chip(undefined), null)
assert.deepEqual([chip(report())!.state, chip(report())!.word, chip(report())!.sha], ['pass', 'Pass', sha])
assert.deepEqual([chip(report({ run: run({ outcome: 'fail', red }) }))!.state, chip(report({ run: run({ outcome: 'fail', red }) }))!.detail], ['red', '2 red files'])
assert.equal(chip(report({ pending: { sha, started_at: 200 } }))!.word, 'Running')
const broken = chip(report({ run: null, breaker: { reason: 'the full suite could not run' } }))!
assert.deepEqual([broken.state, broken.word, broken.detail], ['breaker', 'Breaker', 'Breaker: the full suite could not run'])
assert.equal(chip(report({ run: run({ outcome: 'fail', red }), breaker: { reason: 'x' } }))!.state, 'breaker')
const unavailable = chip(report({ run: run({ outcome: 'not run', reason: 'the runner checkout is dirty' }) }))!
assert.deepEqual([unavailable.state, unavailable.word, unavailable.detail], ['unavailable', 'Unavailable', 'the runner checkout is dirty'])
assert.deepEqual([chip(undefined, 'boom')!.state, chip(undefined, 'boom')!.detail], ['unavailable', 'Could not load development health. boom'])

const asked: string[] = []
const replies: Record<string, unknown> = {
  'runner?repo=team%2Fproject&state=1': { pending: null, last_sha: sha },
  [`runner?repo=team%2Fproject&sha=${sha}`]: { runs: [run(), run({ outcome: 'fail' })] },
}
const read = await readRunner(async (path) => (asked.push(path), replies[path]), 'team/project')
assert.deepEqual(read, report())
assert.equal(asked.length, 2)
const none = await readRunner(async () => ({ pending: null, last_sha: null }), 'team/project')
assert.equal(healthOf(none, 220), null)

assert.deepEqual(apply(emptyStore, 'runner', 'team/project', read).runner['team/project'], read)

const system: SystemHealth = {
  scope: 'fleet', status: 'healthy', roadmap_only: true, projects: [],
  checks: [{ name: 'Fleet loop', status: 'healthy', detail: 'Intentionally disabled', recovery: null }],
}
assert.equal(parseHealth(system).roadmap_only, true)
assert.throws(() => parseHealth({ ...system, checks: [] }))
assert.throws(() => parseHealth({ ...system, status: 'critical' }))
const outage = { ...system.checks[0], status: 'critical' as const, recovery: 'Check the loop' }
assert.throws(() => parseHealth({ ...system, checks: [outage] }))
assert.equal(parseHealth({ ...system, status: 'critical', checks: [outage] }).checks[0].recovery, 'Check the loop')
