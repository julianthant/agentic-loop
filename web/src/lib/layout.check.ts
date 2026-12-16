import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { trackOf, trackLabel } from './roadmap.ts'
import type { Row } from './model.ts'

const read = (file: string) => readFileSync(new URL(`../${file}`, import.meta.url), 'utf8')
const [app, board, details, active, ui, css] = ['App.tsx', 'components/board.tsx', 'components/details.tsx', 'components/active.tsx', 'components/ui.tsx', 'index.css'].map(read)
const part = (text: string, from: string, to: string) => {
  const start = text.indexOf(from)
  assert.ok(start >= 0, from)
  const end = text.indexOf(to, start + from.length)
  return text.slice(start, end < 0 ? undefined : end)
}

const strip = part(active, 'export function StatusStrip', 'export function ')
assert.match(strip, /aria-expanded=\{open === bucket\}/)
assert.match(strip, /setOpen\(open === bucket \? null : bucket\)/, 'a second click clears the filter')
assert.match(strip, /min-h-8/, 'the count line is 32 pixels tall')
assert.match(strip, /pointer-coarse:min-h-11/, 'the counts keep a 44 pixel touch target')
assert.match(strip, /open === bucket && '[^']*border-b-foreground/, 'the selected filter is underlined')
assert.doesNotMatch(part(strip, 'aria-label="Counts"', '</ul>'), /rounded-xl|divide-x|text-lg|<Mark/, 'the counts have no box, tiles or large marks')

const table = part(board, 'const COLUMNS', 'export function RoadmapGrid')
for (const name of ['Ticket', 'Stage', 'Status', 'Worker']) assert.match(table, new RegExp(`'${name}'`), `${name} is a column`)
assert.match(table, /<table/)
assert.match(table, /scope="col"/)
assert.match(table, /scope="rowgroup"/)
assert.match(table, /lg:hidden/, 'narrow screens list labelled groups')
assert.match(table, /<dt/, 'each narrow group names its value')
assert.doesNotMatch(board + details, />Details<\/button>/, 'the Details button is gone')
assert.doesNotMatch(table + part(board, 'function Status(', 'export function ActiveTable'), /text-xs|text-\[13px\]/, 'the table keeps one 14 pixel size')

const cell = part(board, 'const Title =', 'type Section')
assert.ok(cell.indexOf('<IssueLink') >= 0 && cell.indexOf('<IssueLink') < cell.indexOf('<TicketName'), 'the issue number links to GitHub above the ticket name')
const info = part(details, 'export function Explanation', 'export function ')
assert.match(info, /explain\(row/, 'the explanation is worked out from the current row on every render')
assert.doesNotMatch(info, /useState|useMemo|useRef|StageTrack|Who|Warnings|Notes|StatusBadge|pull_request|dangerouslySetInnerHTML/, 'the explanation holds only the title and bullets')
for (const name of ['export function TicketName', 'export function Square']) assert.match(part(details, name, '\nexport function '), /<Explanation m=\{m\} row=\{row\}/, `${name} opens the shared explanation`)
const square = part(details, 'export function Square', '\nexport function ')
assert.match(square, /<IssueLink row=\{row\}[\s\S]*#\{row\.number\}<\/IssueLink>[\s\S]*<Pop /, 'a wave number links to GitHub beside the title that opens the popover')
assert.doesNotMatch(part(square, '<Pop ', '</Pop>'), /\{row\.number\}<|<IssueLink/, 'the number stays outside the popover trigger')
assert.match(square, /focus-visible:line-clamp-none/, 'a shortened wave title shows in full on focus')
assert.equal((square.match(/pointer-coarse:min-h-11/g) ?? []).length, 2, 'both wave controls keep a 44 pixel touch target')
assert.match(part(details, 'export function TicketButton', '\nexport function '), /<TicketName[\s\S]*<Evidence/, 'a ticket row keeps its evidence apart from its explanation')
assert.match(part(board, 'function Status(', 'function Chain('), /<Evidence/, 'the status opens the full evidence')
assert.match(part(board, 'function FeatureRow', 'function FeaturesView'), /<Details m=\{m\} row=\{f\}/, 'a Feature keeps its dependencies')
assert.doesNotMatch(details + board + ui, /dangerouslySetInnerHTML/)
assert.match(ui, /aria-label=\{label\}/, 'each popover has a name')

assert.match(app, /key=\{repo\}/, 'a project switch closes what was open, so equal issue numbers never share a popover')
assert.match(app, /custodyShown && needsShown && 'md:grid-cols-2'/, 'two panels share the row and one takes all of it')
assert.match(app, /\(custodyShown \|\| needsShown\) &&/, 'no panels leave no gap')
assert.doesNotMatch(app, /staleNotes\(|nextRead\(/, 'the header shows one update status')

const grid = part(board, 'export function RoadmapGrid', 'function note(')
assert.doesNotMatch(grid, /align-middle|items-center gap-0\.5/, 'wave cells do not centre a short stack')
assert.ok((grid.match(/align-top/g) ?? []).length >= 2, 'the Feature name and every wave cell start at the top')
assert.match(grid, /sticky left-0/)
assert.match(grid, /r\.group\.reason/, 'a row with no Feature says why')
assert.match(grid, /m\.coordination/, 'coordination records have their own list')
assert.match(grid, /m\.idle/, 'Features with no open ticket stay on the page')
assert.match(css, /prefers-reduced-motion/)

const row = (o: Partial<Row>): Row => ({ number: 1, title: 't', state: 'open', milestone: null, parent: null, sub_issues: [], card: null, leases: [], ...o })
assert.equal(trackLabel(trackOf(row({ card: { stage: { name: 'CI running' } } }))!), 'Task CI')
assert.equal(trackLabel(trackOf(row({ card: { stage: { name: 'Coding' } } }))!), 'Code')
assert.equal(trackLabel(['done', 'done', 'done', 'done']), 'Merged')
assert.equal(trackLabel(['done', 'pending', 'pending', 'pending']), 'Task CI')
console.log('layout ok')
