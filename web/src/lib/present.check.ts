import assert from 'node:assert/strict'
import { percentClosed, plural, readable, unlisted } from './present.ts'

const HANDLE = ['0a1b2c3d', '0000', '4000', '8000', '0a1b2c3d4e5f'].join('-')

assert.deepEqual([percentClosed(311, 312), percentClosed(8, 8), percentClosed(0, 8), percentClosed(0, 0), percentClosed(1, 3)], [99, 100, 0, 0, 33],
  'a milestone with open tickets never rounds up to 100%')
assert.deepEqual([percentClosed(312, 312, 3), percentClosed(312, 312, 0)], [99, 100], 'open tickets hold the figure under 100% even when GitHub totals disagree')
assert.deepEqual([plural(1, 'held Feature'), plural(2, 'held Feature'), plural(1, 'account'), plural(5, 'account')],
  ['1 held Feature', '2 held Features', '1 account', '5 accounts'])
assert.equal(readable('Waiting on: operator — 913 run queued in operator inbox; kit paired-84e77f90e9 ready (asked in msg_0a1b2c3d4e5f)'),
  '913 run queued in operator inbox; kit paired-84e77f9 ready', 'the operator prefix the status already says and the message id are dropped')
assert.equal(readable(`Question from term_${HANDLE} is still waiting to be forwarded`),
  'Question from a worker session is still waiting to be forwarded', 'a terminal handle reads as a worker session')
assert.equal(readable('FIX 7848381283 on dd842b6148 asks for a ruling'), 'FIX 7848381283 on dd842b6 asks for a ruling', 'a long commit hash is shortened to seven characters')
assert.equal(readable('Reply to msg_0a1b2c3d4e5f first'), 'Reply to a message first')
assert.equal(readable('Waiting on: operator'), 'Waiting on: operator', 'a bare wait keeps its words')
assert.equal(readable('Run term_1 again at 1234567'), 'Run term_1 again at 1234567', 'short handles and plain numbers stay')
assert.deepEqual(unlisted(['#16', 'X/y#4', '#17'], ['#16', 'x/y#4']), ['#17'], 'a blocker or pull request already named is left out and the others stay')
assert.deepEqual([unlisted(undefined, ['#1']), unlisted(['#31'], [])], [[], ['#31']], 'a pull request named nowhere else is kept')
console.log('present ok')
