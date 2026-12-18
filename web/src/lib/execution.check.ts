import assert from 'node:assert/strict'
import { begin, canWrite, cancel, executionStatus, failure, idle, modeControls, parseExecution, settle, type Execution } from './execution.ts'

const state = (o: Partial<Execution> = {}): Execution => ({ revision: 'r1', mode: 'running', writable: true, roadmap_only: false, operator_required: false, tickets: {}, ...o })
const enabled = (s: Execution | null, o: { busy?: boolean; token?: string } = {}) =>
  modeControls(s, { busy: false, token: '', ...o }).filter((c) => !c.disabled).map((c) => c.mode)

assert.deepEqual(modeControls(state(), { busy: false, token: '' }).map((c) => [c.mode, c.label, c.current]),
  [['running', 'Running', true], ['paused', 'Paused', false], ['stopped', 'Stopped', false]])
assert.deepEqual(enabled(state()), ['paused', 'stopped'], 'running offers pause and stop')
assert.deepEqual(enabled(state({ mode: 'paused' })), ['running', 'stopped'], 'paused offers run and stop')
assert.deepEqual(enabled(state({ mode: 'stopped' })), ['running', 'paused'], 'stopped offers run and pause')
assert.deepEqual(enabled(state({ mode: 'stopped', roadmap_only: true })), ['paused'], 'roadmap only never starts the scheduler')
assert.deepEqual(enabled(state({ writable: false })), [], 'a read-only connection changes nothing')
assert.deepEqual(enabled(null), [], 'nothing is enabled before the first load')
assert.deepEqual(enabled(state(), { busy: true }), [], 'nothing is enabled while a change is in flight')
assert.deepEqual(enabled(state({ operator_required: true })), [], 'an operator token is entered before a change')
assert.deepEqual(enabled(state({ operator_required: true }), { token: '   ' }), [], 'a blank token is no token')
assert.deepEqual(enabled(state({ operator_required: true }), { token: 'secret' }), ['paused', 'stopped'])

const hint = (s: Execution | null, mode: string, o: { busy?: boolean; token?: string } = {}) =>
  modeControls(s, { busy: false, token: '', ...o }).find((c) => c.mode === mode)!.hint
assert.match(hint(state(), 'paused'), /current work finishes/i, 'each control says what it does')
assert.match(hint(state(), 'stopped'), /handoffs/i)
assert.match(hint(state(), 'running'), /^Current mode/)
assert.match(hint(state({ writable: false }), 'paused'), /read-only/i, 'a disabled control says why')
assert.match(hint(state({ roadmap_only: true, mode: 'paused' }), 'running'), /Roadmap-only/)
assert.match(hint(state({ operator_required: true }), 'paused'), /operator token/i)
assert.match(hint(state(), 'paused', { busy: true }), /Saving/)
assert.match(hint(null, 'paused'), /Loading/)
assert.deepEqual(modeControls(state(), { busy: false, token: '' }).map((c) => c.confirm !== null), [false, false, true], 'only Stop asks for confirmation')

assert.equal(canWrite(state(), false, ''), true)
assert.equal(canWrite(state(), true, ''), false)
assert.equal(canWrite(null, false, ''), false)
assert.equal(canWrite(state({ writable: false }), false, 'x'), false)
assert.equal(canWrite(state({ operator_required: true }), false, ''), false, 'ticket selection also waits for the operator token')
assert.equal(canWrite(state({ operator_required: true }), false, 'x'), true)

assert.deepEqual(failure(409, { error: 'Refresh GitHub data before activating work.' }, 'save'),
  { message: 'Refresh GitHub data before activating work.', reload: true, keepToken: true }, 'the server reason is shown and a conflict reloads the revision')
assert.deepEqual(failure(409, null, 'save'), { message: 'The plan or settings changed. The latest state is loaded; review it and try again.', reload: true, keepToken: true })
assert.deepEqual(failure(403, { error: 'A separate operator token is required' }, 'save'), { message: 'A separate operator token is required', reload: false, keepToken: false })
assert.deepEqual(failure(500, 'not json', 'load'), { message: 'Could not load execution state (500).', reload: false, keepToken: true }, 'a failed read is not called an update')
assert.deepEqual(failure(502, {}, 'save'), { message: 'Could not change execution (502).', reload: false, keepToken: true })
assert.deepEqual(failure(null, null, 'save'), { message: 'Could not reach the tracking service.', reload: false, keepToken: true })

assert.equal(executionStatus(null, ''), 'Loading')
assert.equal(executionStatus(null, 'boom'), 'Unavailable', 'a failed first load does not say Loading forever')
assert.equal(executionStatus(state({ roadmap_only: true }), ''), 'Roadmap only')
assert.equal(executionStatus(state({ writable: false }), ''), 'Read-only')
assert.equal(executionStatus(state(), 'boom'), null)

assert.deepEqual(parseExecution(state()), state())
assert.throws(() => parseExecution({ ...state(), mode: 'fast' }))
assert.throws(() => parseExecution({ ...state(), revision: 3 }))
assert.throws(() => parseExecution(null))

const loading = begin(idle, 'load')
assert.equal(loading.request, 1)
const saving = begin(loading.flight, 'save')
assert.equal(saving.request, 2, 'a save supersedes a read in flight')
assert.equal(settle(saving.flight, 1, 'load').accept, false, 'a read that started before the save cannot overwrite its result')
assert.equal(begin(saving.flight, 'save').request, null, 'a double click sends one change')
const live = begin(saving.flight, 'load')
assert.equal(live.request, null)
assert.equal(live.flight.queued, true, 'a live update during a save is kept for later')
const saved = settle(live.flight, 2, 'save')
assert.deepEqual([saved.accept, saved.reload, saved.flight.saving, saved.flight.queued], [true, true, false, false], 'the queued update reloads once the save lands')
assert.equal(settle(settle(saving.flight, 2, 'save').flight, 2, 'save').reload, false)
assert.equal(begin(saved.flight, 'save').request, 3, 'the next change can start after the save settles')
const gone = cancel(saving.flight)
assert.deepEqual([settle(gone, 2, 'save').accept, gone.saving], [false, false], 'nothing lands after the project changes')
console.log('execution ok')
