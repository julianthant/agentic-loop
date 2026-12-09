import assert from 'node:assert/strict'
import { openStream, retryDelay, type Source } from './stream.ts'

assert.deepEqual([0, 1, 2, 5, 9].map(retryDelay), [1_000, 2_000, 4_000, 30_000, 30_000])

const made: Array<Source & { closed: boolean }> = []
const create = () => {
  const s = { readyState: 0, onopen: null, onerror: null, closed: false, addEventListener() {}, close() { this.closed = true } } as Source & { closed: boolean }
  made.push(s)
  return s
}
const queue: Array<{ fn: () => void; ms: number; id: number }> = []
let ids = 0
const timers = { set: (fn: () => void, ms: number) => { queue.push({ fn, ms, id: ++ids }); return ids }, clear: (id: unknown) => { const i = queue.findIndex((q) => q.id === id); if (i >= 0) queue.splice(i, 1) } }
const live: boolean[] = []
let reopens = 0
const stop = openStream({ create, names: ['issues'], onFrame() {}, onLive: (v) => live.push(v), onReset() {}, onReopen: () => { reopens++ }, timers })

assert.equal(made.length, 1)
made[0].onopen!()
assert.deepEqual(live, [true])
assert.equal(reopens, 0)

made[0].readyState = 0
made[0].onerror!()
assert.equal(queue.length, 0, 'a connecting source retries on its own')

made[0].readyState = 2
made[0].onerror!()
assert.deepEqual(live, [true, false, false])
assert.equal(queue.length, 1)
assert.equal(queue[0].ms, 1_000)
made[0].onerror!()
assert.equal(queue.length, 1, 'one retry pending at a time')

queue.shift()!.fn()
assert.equal(made.length, 2)
assert.equal(made[0].closed, true)
made[1].readyState = 2
made[1].onerror!()
assert.equal(queue[0].ms, 2_000, 'backoff grows while the stream stays down')

queue.shift()!.fn()
made[2].onopen!()
assert.equal(reopens, 1, 'data is reloaded once the stream is back')
made[2].readyState = 2
made[2].onerror!()
assert.equal(queue[0].ms, 1_000, 'backoff resets after a successful open')

stop()
assert.equal(queue.length, 0, 'stopping cancels the pending retry')
assert.equal(made[2].closed, true)
