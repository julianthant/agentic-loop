import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { actionToast, readReply, unreachable, type ActionToast } from './action.ts'

const html = '<!DOCTYPE html><html><head><title>502 Bad Gateway</title></head><body><h1>Bad Gateway</h1><pre>Traceback (most recent call last)</pre></body></html>'
const gateway = readReply('loop/check', 502, 'text/html; charset=utf-8', html)
assert.equal(gateway.ok, false)
if (!gateway.ok) {
  assert.equal(gateway.failure.status, 502, 'the real status is kept')
  assert.match(gateway.failure.detail, /loop\/check answered 502/)
  assert.match(gateway.failure.detail, /text\/html/)
  for (const text of [gateway.failure.message, gateway.failure.next, gateway.failure.detail]) {
    assert.doesNotMatch(text, /<|>|DOCTYPE|Traceback|Bad Gateway/, 'no server markup or exception text reaches the page')
  }
}

const empty = readReply('loop/check', 500, '', '')
assert.ok(!empty.ok && empty.failure.status === 500 && /empty/.test(empty.failure.detail), 'an empty body is not parsed as JSON')
const json = readReply('loop/check', 409, 'application/json', JSON.stringify({ error: 'a check is already pending' }))
assert.ok(!json.ok && json.failure.status === 409)
if (!json.ok) assert.match(json.failure.detail, /a check is already pending/, 'a JSON error message stays in the diagnostics')
const huge = readReply('loop/check', 500, 'application/json', JSON.stringify({ error: 'x'.repeat(5000) }))
assert.ok(!huge.ok && huge.failure.detail.length <= 240, 'diagnostics stay short')
const bad = readReply('loop/check', 200, 'application/json', '{not json')
assert.ok(!bad.ok && bad.failure.status === 200 && /could not be read/.test(bad.failure.detail), 'a success status with an unreadable body is a failure')
const html200 = readReply('loop/check', 200, 'text/html', html)
assert.ok(!html200.ok, 'an HTML page in place of the result is a failure')
const good = readReply('loop/check', 200, 'application/json', JSON.stringify({ request_id: 2, pending: true, result: null }))
assert.ok(good.ok && (good.body as { request_id: number }).request_id === 2)

const offline = unreachable('loop/check', new TypeError('Failed to fetch'))
assert.equal(offline.status, null)
assert.match(offline.message, /could not reach/i)
assert.match(offline.detail, /loop\/check did not answer/)

assert.ok(gateway.ok === false && /server/i.test(gateway.failure.message), 'a 5xx says the server had a problem')
assert.ok(!gateway.ok && gateway.failure.next.length > 0, 'every failure names a next step')

let toast: ActionToast | null = null
toast = actionToast(toast, { type: 'failed', failure: offline, at: 100 })
assert.equal(toast?.count, 1)
const first = toast!.id
toast = actionToast(toast, { type: 'failed', failure: offline, at: 105 })
assert.equal(toast?.count, 2, 'a repeated failure refreshes one notice')
assert.notEqual(toast!.id, first, 'a refresh restarts the dismiss timer')
toast = actionToast(toast, { type: 'dismissed' })
assert.equal(toast, null)
toast = actionToast(actionToast(null, { type: 'failed', failure: offline, at: 110 }), { type: 'succeeded' })
assert.equal(toast, null, 'a working check clears stale feedback')

const part = (text: string, from: string, to: string) => text.slice(text.indexOf(from), text.indexOf(to, text.indexOf(from) + from.length))
const read = (file: string) => readFileSync(new URL(`../${file}`, import.meta.url), 'utf8')
const [panels, toastView, data] = ['panels.tsx', 'components/toast.tsx', 'lib/use-data.ts'].map(read)
const loopButton = panels.slice(panels.indexOf('export function LoopButton'), panels.indexOf('export function CiPanel'))
assert.doesNotMatch(loopButton, /actionError|toast/i, 'the header row carries no action failure')
assert.doesNotMatch(part(data, 'const check = useCallback', 'return { ...feed'), /\.json\(\)/, 'a Check loop reply is never assumed to be JSON')
assert.match(part(data, 'const check = useCallback', 'return { ...feed'), /readReply\(/)
assert.match(toastView, /aria-live="polite"/, 'the notice is announced')
assert.match(toastView, /fixed/)
assert.match(toastView, /bottom-/)
assert.match(toastView, /sm:right-/)
assert.match(toastView, /inset-x-/, 'on phones the notice is inset to fit')
assert.match(toastView, /Escape/, 'the notice dismisses from the keyboard')
assert.match(toastView, /onMouseEnter/)
assert.match(toastView, /onFocus/)
assert.doesNotMatch(toastView, /autoFocus/, 'the notice never takes focus')
assert.doesNotMatch(part(toastView, '  useEffect(() =>', '\n  return (\n'), /\.focus\(/, 'a notice appearing or refreshing never moves focus')
assert.match(part(toastView, 'const close', 'useEffect'), /getElementById\(RETURN_FOCUS_ID\)\?\.focus/, 'dismissing from inside the notice returns focus to Check loop')
assert.match(loopButton, /id=\{RETURN_FOCUS_ID\}/)
console.log('action ok')
