import assert from 'node:assert/strict'
import { staleNotes, type SampleMeta, type Status } from './panels.ts'
import { clock, updateNotice } from './updates.ts'

const now = 1_797_352_000
const REPO = 'o/p'
const stale = (o: SampleMeta = {}): SampleMeta => ({ last_good_at: now - 600, stale: true, error: null, ...o })
const status = (sources: Record<string, SampleMeta>, next: number | null = now + 120): Status => ({ next_poll_at: { [REPO]: next }, sources: { [REPO]: sources } })
const limit = `GitHub rest polling budget reached, retry_at=${now + 900}`

assert.equal(updateNotice(undefined, status({ issues: stale({ stale: false }) }), {}, REPO, now), null)
const same = updateNotice(undefined, status({ issues: stale({ error: limit }), milestones: stale({ error: limit }), runs: stale({ error: limit }) }), {}, REPO, now)!
assert.equal(same.text, `GitHub data is out of date · last read ${clock(now - 600, now)} · retries ${clock(now + 900, now)}`, 'matching warnings are one notice, with the later retry')
assert.equal(same.notes.length, 3, 'each source stays available')
assert.deepEqual(same.notes.map((note) => note.split(' ')[0]), ['Issues', 'Milestones', 'CI'])
assert.doesNotMatch([same.text, ...same.notes].join(' '), /\d{9,}/, 'no raw epoch reaches the page')
assert.doesNotMatch(same.text, /\bin \d/, 'the notice carries no countdown')

const mixed = updateNotice(undefined, status({ issues: stale({ error: 'GitHub answered 502' }), milestones: stale({ error: 'rate limited', last_good_at: now - 60 }) }), {}, REPO, now)!
assert.match(mixed.text, new RegExp(`last read ${clock(now - 600, now)}`), 'the oldest read is the one shown')
assert.match(mixed.notes.join('\n'), /Issues.*502\nMilestones.*rate limited/, 'distinct errors stay distinct')
const unknown = updateNotice(undefined, status({ milestones: stale({ last_good_at: null }) }, null), {}, REPO, now)!
assert.equal(unknown.text, 'GitHub data is out of date · last read unknown')
assert.match(updateNotice(undefined, status({ issues: stale() }, now - 1), {}, REPO, now)!.text, /retrying now$/)
assert.match(updateNotice(undefined, status({ issues: stale({ stale: false, error: 'GitHub answered 502' }) }), {}, REPO, now)!.text, /^GitHub updates are failing/)

const failed = updateNotice(undefined, status({}), { issues: 'issues?repo=o%2Fp answered 503', milestones: 'milestones?repo=o%2Fq answered 503', runs: 'boom' }, REPO, now)!
assert.deepEqual([failed.text, failed.notes], ['Some updates could not load', ['Issues could not load · answered 503']], 'another project’s failure is not shown here')
assert.deepEqual(staleNotes(undefined, status({ issues: stale({ error: limit }) }), REPO, now), [`Issues stale · last read 10m ago · GitHub rest polling budget reached, retry at ${clock(now + 900, now)}`])
assert.equal(updateNotice(undefined, status({ issues: stale({ stale: false }) }), {}, REPO, now), null, 'a good read clears the notice')
console.log('updates ok')
