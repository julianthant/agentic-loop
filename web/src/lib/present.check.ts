import assert from 'node:assert/strict'
import { percentClosed, plural, readable } from './present.ts'

assert.deepEqual([percentClosed(311, 312), percentClosed(8, 8), percentClosed(0, 8), percentClosed(0, 0), percentClosed(1, 3)], [99, 100, 0, 0, 33],
  'a milestone with open tickets never rounds up to 100%')
assert.deepEqual([plural(1, 'held Feature'), plural(2, 'held Feature'), plural(1, 'account'), plural(5, 'account')],
  ['1 held Feature', '2 held Features', '1 account', '5 accounts'])
assert.equal(readable('Waiting on: operator — 913 run queued in operator inbox; kit paired-84e77f90e9 ready (asked in msg_80975170be77)'),
  '913 run queued in operator inbox; kit paired-84e77f9 ready', 'the operator prefix the status already says and the message id are dropped')
assert.equal(readable('Question from term_6ee28a66-70d2-42a9-935f-6a4496b5a23e is still waiting to be forwarded'),
  'Question from a worker session is still waiting to be forwarded', 'a terminal handle reads as a worker session')
assert.equal(readable('FIX 7848381283 on dd842b6148 asks for a ruling'), 'FIX 7848381283 on dd842b6 asks for a ruling', 'a long commit hash is shortened to seven characters')
assert.equal(readable('Reply to msg_80975170be77 first'), 'Reply to a message first')
assert.equal(readable('Waiting on: operator'), 'Waiting on: operator', 'a bare wait keeps its words')
assert.equal(readable('Run term_1 again at 1234567'), 'Run term_1 again at 1234567', 'short handles and plain numbers stay')
