import assert from 'node:assert/strict'
import { explain, placementOf, readableTitle } from './explain.ts'
import { activeView, ticketStatus } from './active.ts'
import { apply, emptyStore, isOpen, type Contract, type Milestone, type Ref, type Row } from './model.ts'
import { build } from './roadmap.ts'

const R = (number: number, title: string, body: string | null | undefined, o: Partial<Row> = {}): Row => ({
  number, title, state: 'open', milestone: null, parent: null, sub_issues: [], card: null, leases: [], type: { name: 'Task' }, body, ...o,
})
const bullets = (title: string, body: string | null | undefined, context = {}) => explain(R(1, title, body), context).bullets
const brief = (outcome: string, acceptance: string[] = [], extra = '') => [
  `Outcome: ${outcome}`, 'Stop when: the reviewer clears it and it is merged.', 'Owned paths: web/src/lib/a.ts, docs/', 'Branch: `task/a/b`',
  'Checks: GitHub Actions only.', 'Milestone: Tools', 'Parent: none', 'Blocked by: #4', extra, 'Do not touch: the scheduler.', 'Acceptance:',
  ...acceptance.map((item) => `- [ ] ${item}`), '', 'Skills: tdd', 'Tier: hard', 'Kind: ui', 'Gate: none',
].filter(Boolean).join('\r\n')

assert.equal(readableTitle('page / layout: make tickets easy to scan'), 'Make tickets easy to scan')
assert.equal(readableTitle('reliability-1208: the loop runs unattended'), 'The loop runs unattended')
assert.equal(readableTitle('exports / csv-download'), 'Csv download')
assert.equal(readableTitle('Plain title with a Note: kept'), 'Plain title with a Note: kept')
assert.equal(readableTitle('cli / verbs: `fleet stop` ends a round'), 'Fleet stop ends a round')
assert.equal(readableTitle('page:'), 'Page:')

const normal = bullets('exports / csv: download a report as CSV', brief('People can keep a copy of any report. Today they paste rows by hand.', [
  'Add a download control beside each report. (seam: report header)', 'Large reports arrive in parts without losing rows (test).', 'Show a clear message when the file cannot be made.',
]))
assert.deepEqual(normal, ['People can keep a copy of any report.', 'Add a download control beside each report.', 'Large reports arrive in parts without losing rows.'],
  'purpose first, then concrete work, with brief fields, checkboxes and seam notes left out')

assert.deepEqual(bullets('a / b: download a report', `Summary:\n- Reports can be saved.\n- Saved files open in a spreadsheet.\n\n${brief('Something else entirely happens here.')}`),
  ['Reports can be saved.', 'Saved files open in a spreadsheet.'], 'an authored summary wins')
assert.deepEqual(bullets('a / b: download a report', '## Summary\nReports can be saved.\n\n## Symptom\nNothing can be saved today.'), ['Reports can be saved.'])

const long = `The loop checks every member of a batch before assembly and again before merge, ${'including the pinned head, the base and the open blockers of each one, '.repeat(6)}so nothing unsafe lands.`
const title = 'landing / admission: the loop checks every member of a batch before assembly and again before merge'
const technical = bullets(title, brief(long, ['Hold the batch when a check has no answer.']))
assert.ok(technical.length >= 1 && technical.length <= 3)
assert.ok(technical.every((text) => !text.toLowerCase().includes('every member of a batch before assembly and again before merge')), 'a long Outcome never repeats the title')
assert.ok(technical.includes('Hold the batch when a check has no answer.'))
const onlyLong = bullets('a / b: quick saves', brief(`Reports are kept ${'in a place everyone on the team can reach '.repeat(12)}without any setup.`))
assert.equal(onlyLong.length, 1)
assert.ok(onlyLong[0].length <= 221 && onlyLong[0].endsWith('…'), 'a shortened sentence says that it is shortened')
assert.deepEqual(bullets('a / b: check every member before merge', brief('Check every member before merge.', ['Hold the batch when a check has no answer.'])), ['Hold the batch when a check has no answer.'])

const noisy = bullets('a / b: tidy up', [
  'Outcome: Old reports disappear after a month (`src/jobs/clean.ts:40-52`).', '', '```', 'Error: boom', '    at run (src/jobs/clean.ts:9:1)', '```', '<!-- hidden note -->',
  'Acceptance:', '- [ ] Edit src/jobs/clean.ts and src/jobs/list.ts.', '- [ ] ~~Keep them for a year.~~', '- [ ] Old reports disappear after one month.',
  '- [ ] [Read the rule](https://example.com/x) before a report is removed.', '- [ ] <img src=x onerror=alert(1)> stays text in **every** report.',
].join('\n'))
assert.deepEqual(noisy, ['Old reports disappear after a month.', 'Read the rule before a report is removed.', '<img src=x onerror=alert(1)> stays text in every report.'],
  'paths, logs, comments, struck text and near duplicates are dropped, and markup stays plain text')

for (const empty of [null, undefined, '', '   ', brief('')]) {
  const missing = bullets('a / b: tidy up', empty)
  assert.equal(missing.length, 1)
  assert.match(missing[0], /no description|does not describe/i, 'a brief with no text says so')
  assert.doesNotMatch(missing[0], /tidy up/i)
}
assert.deepEqual(bullets('Old style', 'Reports time out on large teams.\n\nSplit the query into pages.'), ['Reports time out on large teams.', 'Split the query into pages.'], 'an older brief with no fields still explains itself')
const sized = bullets('a / b: many', brief('One thing becomes simpler.', Array.from({ length: 9 }, (_, i) => `Distinct ${['apple', 'bridge', 'candle', 'dragon', 'engine', 'forest', 'garden', 'harbor', 'island'][i]} behaviour works.`)), { stale: '2:32 PM' })
assert.equal(sized.length, 3)
assert.match(sized[2], /out of date.*2:32 PM/, 'stale text says when it was read')

const open = (store: typeof emptyStore, repo: string) => explain(build(store.issues[repo], [], repo).by.get(7)!)
let store = apply(emptyStore, 'issues', 'o/p', [R(7, 'a / b: one', brief('Reports can be saved.'))])
store = apply(store, 'issues', 'o/q', [R(7, 'c / d: two', brief('Invoices can be printed.'))])
assert.deepEqual([open(store, 'o/p'), open(store, 'o/q')].map((e) => [e.title, e.bullets[0]]), [['One', 'Reports can be saved.'], ['Two', 'Invoices can be printed.']],
  'the same number in two projects keeps its own text')
store = apply(store, 'issues', 'o/p', [R(7, 'a / b: one', brief('Reports can be shared.'))])
assert.deepEqual(open(store, 'o/p').bullets, ['Reports can be shared.'], 'a changed brief replaces the old text')
assert.deepEqual(open(store, 'o/q').bullets, ['Invoices can be printed.'])

const REPO = 'o/p'
const contract = (record: string, status: Contract['parent']['status'] = 'none', o: Partial<Contract> = {}): Contract =>
  ({ record, stale: [], summary: [], parent: { status, issue: null }, findings: [], ...o })
const link = (number: number, repo = REPO, state = 'OPEN'): Ref => ({ number, state, repository: { nameWithOwner: repo } })

const told = R(7, 'a / b: save a report', brief('Reports can be saved.'), { contract: contract('task', 'ok', { summary: ['`Teams` keep a copy.', 'See web/src/lib/a.ts for the format.'] }) })
assert.deepEqual(explain(told).bullets, ['Teams keep a copy.', 'See web/src/lib/a.ts for the format.'], 'the tracked summary is shown as written, whatever the body says elsewhere')
assert.equal(explain({ ...told, contract: contract('task', 'ok', { summary: ['One.', 'Two.', 'Three.', 'Four.'] }) }).bullets.length, 3)
assert.deepEqual(explain({ ...told, contract: contract('task', 'ok') }).bullets, ['Reports can be saved.'], 'an older brief with no summary falls back to its body')
assert.match(explain(R(7, 'a / b: tidy up', null, { contract: contract('task', 'ok') })).bullets[0], /no description/)
let edited = apply(emptyStore, 'issues', REPO, [told])
edited = apply(edited, 'issues', REPO, [{ ...told, contract: contract('task', 'ok', { summary: ['Teams share one copy.'] }) }])
assert.deepEqual(open(edited, REPO).bullets, ['Teams share one copy.'], 'an edited summary replaces the old one')

const A = { number: 1, title: 'A' }
const work = (number: number, c: Contract | undefined, o: Partial<Row> = {}) => R(number, `lane ${number}`, null, { milestone: A, contract: c, ...o })
const finding = (field: string, code: string, conclusive = true, message = '') => ({ field, code, message, conclusive })
const feature = (number: number, subs: number[], o: Partial<Row> = {}) =>
  work(number, contract('feature'), { type: { name: 'Feature' }, sub_issues: subs.map((n) => link(n)), ...o })
const feed = [
  feature(10, [11, 12, 27]), work(11, contract('task', 'ok'), { parent: link(10) }),
  work(12, contract('bug', 'ok'), { parent: link(10), blocked_by: [link(11), link(30)] }),
  feature(13, []),
  work(20, contract('standalone')),
  work(21, contract('task', 'missing')),
  work(22, contract('task', 'missing', { findings: [finding('Standalone', 'untrusted', true, 'the issue author cannot approve a standalone ticket')] })),
  work(23, contract('task', 'closed'), { parent: link(90, REPO, 'CLOSED') }),
  work(24, contract('task', 'wrong-type'), { parent: link(21) }),
  work(25, contract('task', 'unknown'), { parent: link(5, 'x/y') }),
  work(26, contract('task', 'unknown')),
  work(27, contract('unclassified', 'ok'), { parent: link(10), type: null }),
  work(28, contract('task', 'missing', { stale: ['issue_details'], findings: [finding('Parent', 'missing', false)] })),
  work(29, contract('task', 'ok'), { parent: link(6, 'o/q') }),
  work(30, contract('coordination'), { sub_issues: [link(31)] }), work(31, contract('task', 'ok'), { parent: link(30) }),
  work(32, undefined),
  work(33, contract('task', 'missing'), { title: 'lane 21', sub_issues: [link(34)] }), work(34, contract('task', 'closed'), { state: 'closed', parent: link(90) }),
]
const others = { 'o/q': [feature(6, [], { title: 'q / area: Shared reports' })] }
const m = build(feed, [{ ...A, state: 'open', open_issues: 0, closed_issues: 0 }], REPO, [], others)
const grouped = m.grid.filter((r) => !r.feature).map((r) => [r.group!.title, [...r.cells.values()].flatMap((c) => c.open.map((t) => t.number))])
assert.deepEqual(grouped, [
  ['Shared reports', [29]], ['Lane 20', [20]], ['Lane 21', [21]], ['Lane 22', [22]], ['Lane 28, last known', [28]], ['Lane 21', [33]],
  ['Parent #90 is closed', [23]], ['Parent #21 is not a Feature', [24]], ['Parent x/y#5 is not confirmed', [25]], ['Parent not read yet', [26]],
  ['Unclassified', [27]], ['Not classified yet', [32]],
], 'each grouping problem has its own row, even when the parent is outside the feed')
const why = (number: number) => m.placementOf(m.by.get(number)!)
assert.equal(why(11), null)
assert.match(why(22)!.reason, /^The issue author cannot approve/)
assert.match(why(28)!.reason, /out of date/)
assert.equal(why(25)!.url, 'https://github.com/x/y/issues/5', 'the parent stays one click away')
assert.equal(why(20)!.repair, false)
assert.equal(why(21)!.reason, '')
assert.ok(m.grid.some(r => r.group?.key === why(21)!.key && r.held))
const waves = build([
  feature(40, [41, 42]),
  work(41, contract('task', 'ok'), { parent: link(40), round: { state: 'ci_pending', ci_rounds: 0, fix_rounds: 0, blocked: null } }),
  work(42, contract('task', 'ok'), { parent: link(40), card: { status: { name: 'Held' } } }),
  work(43, contract('standalone'), { card: { stage: { name: 'Coding' } }, leases: [{ role: 'coder', stage: 'Coding', restarts: 0, updated_at: 1 }] }),
  work(44, contract('standalone'), { card: { status: { name: 'Held' } } }),
  work(45, contract('standalone'), { blocked_by: [link(41)] }),
], [{ ...A, state: 'open', open_issues: 6, closed_issues: 0 }], REPO)
assert.deepEqual(waves.graph([1]).rows.filter(r => r.held).map(r => r.group?.title), ['Lane 44'],
  'hiding held features keeps active standalone tickets and features with CI in progress')
const [waveMilestone] = waves.milestones
assert.deepEqual(waveMilestone.tickets.map(g => [g.kind, g.rows.map(r => r.number)]),
  [['run', [41, 43]], ['blk', [45]], ['held', [42, 44]]])
const waveStatus = (n: number) => ticketStatus(waves.by.get(n)!)
assert.deepEqual([41, 42, 43, 44, 45].map(waveStatus).map(s => s.kind), ['run', 'held', 'run', 'held', 'blk'])
assert.deepEqual([41, 43].map(waveStatus).map(s => s.label), ['Task CI running', 'Coding'])
assert.equal(placementOf(work(1, contract('task', 'missing'), { title: 'ci-tools / verify-gate: run checks' }), REPO, () => undefined)!.title, 'CI tools · Verify gate')
assert.equal(placementOf(work(1, contract('unclassified', 'none', { findings: [finding('Type', 'unclassified', false)] })), REPO, () => undefined)!.title, 'Unclassified, last known')

assert.deepEqual(m.coordination.map((r) => r.number), [30])
assert.deepEqual(m.idle.map((r) => r.number), [13])
const headed = m.grid.flatMap((r) => (r.feature && !m.coordination.includes(r.feature) ? [r.feature.number] : []))
const placed = m.grid.flatMap((r) => [...r.cells.values()].flatMap((c) => c.open.map((t) => t.number)))
assert.deepEqual([...headed, ...placed, ...m.coordination.map((r) => r.number), ...m.idle.map((r) => r.number)].sort((a, b) => a - b),
  feed.filter(isOpen).map((r) => r.number), 'every open record is on the roadmap once')
assert.deepEqual(m.grid.filter((r) => r.feature).map((r) => r.number), [10, 30])
assert.equal(m.overall.remaining, 15, 'Features and coordination records are not work')
assert.equal(m.waveOf(m.by.get(12)!), 2, 'a coordination blocker adds no wave')
const [view] = m.milestones
assert.equal(view.open.remaining, 15)
const listed = [...view.features.flatMap((f) => f.s.tickets.filter(isOpen)), ...view.groups.flatMap((g) => g.rows)].map((r) => r.number)
assert.deepEqual(listed.sort((a, b) => a - b), [...placed].sort((a, b) => a - b), 'the Features view lists the same work once')
const counts: Milestone = { ...A, state: 'open', open_issues: 0, closed_issues: 0, tickets: { open: 4, closed: 2 } }
assert.equal(build([work(1, contract('coordination'))], [counts], REPO).milestones[0].total, 5, 'a coordination record typed Task leaves the milestone total')
const asked = { state: 'operator', decisions: [{ id: 'd', text: 'Pick one' }], blockers: [], delivery: null } as const
const strip = activeView([work(1, contract('coordination'), { attention: { ...asked, decisions: [...asked.decisions], blockers: [] } }), work(2, contract('task', 'missing'))], REPO)
assert.deepEqual([strip.counts.held.map((e) => e.row.number), strip.needsYou.map((e) => e.row.number)], [[2], [1]], 'a coordination record is no work, but its decision still reaches the operator')
console.log('explain ok')
