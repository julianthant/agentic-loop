import assert from 'node:assert/strict'
import { readdirSync, readFileSync } from 'node:fs'

const src = new URL('../', import.meta.url)
const page = readdirSync(src, { recursive: true, encoding: 'utf8' })
  .filter((file) => file.endsWith('.tsx'))
  .map((file) => readFileSync(new URL(file, src), 'utf8')).join('\n')

for (const gone of [/WSL test slots/i, /\bStrays\b/i, /Needs a decision/i]) assert.doesNotMatch(page, gone)
for (const gone of [/Loop events/, /No events yet/, /<summary[^>]*>Waiting/, /Development health/]) assert.doesNotMatch(page, gone)
const board = readFileSync(new URL('components/board.tsx', src), 'utf8')
assert.doesNotMatch(board, /max-h-80/, 'milestone lists are not clipped in a scroll box')
assert.doesNotMatch(board, /shortTitle/, 'milestone rows keep their area prefix')
assert.match(board, /Show all/, 'long milestone lists offer a show all control')
const app = readFileSync(new URL('App.tsx', src), 'utf8')
assert.match(app, /localStorage/, 'the picked project survives a reload')
assert.match(app, /openingProject\(/, 'with no pick the page opens on the busiest project')
assert.match(app, /tabs=\{\[\s*\{ value: 'active'/, 'the page opens on the Active tab')
assert.doesNotMatch(page, /Next up|NextUp|nextWaiting/, 'the page has no start queue tab or list')
for (const tab of ['Active', 'Roadmap', 'Milestones', 'Outcomes']) assert.match(app, new RegExp(`label: '${tab}'`), `the ${tab} tab stays`)
assert.match(app, /activeView\(/, 'the Active tab and the count strip come from the board status view')
console.log('page ok')
