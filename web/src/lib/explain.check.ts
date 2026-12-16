import assert from 'node:assert/strict'
import { explain, readableTitle } from './explain.ts'
import { apply, emptyStore, type Row } from './model.ts'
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
assert.deepEqual(bullets('a / b: tidy up', null, { parent: 'reports / spring: Report tools' }).at(-1), 'It is part of the Feature “Report tools”.')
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
console.log('explain ok')
