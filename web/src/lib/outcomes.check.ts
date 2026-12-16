import assert from 'node:assert/strict'
import { apply, emptyStore } from './model.ts'
import { median, outcomeLines, type Outcome } from './outcomes.ts'

const DAY = 86_400
const now = 100 * DAY
const outcome = (o: Partial<Outcome>): Outcome => ({
  issue: 1, tier: 'normal', kind: 'backend', skills: null, routes: ['codex / gpt / high'], route: 'codex / gpt / high',
  sessions: 1, ci_rounds: 0, fix_verdicts: 0, reviews: 1, started_at: now - 2 * DAY, closed_at: now - DAY, merged: true, ...o,
})

assert.equal(median([3]), 3)
assert.equal(median([4, 1, 2]), 2)
assert.equal(median([1, 2, 3, 10]), 2.5)

assert.deepEqual(outcomeLines([], 7, now), { closed: 0, lines: [] })

const closed = [
  outcome({ issue: 1, ci_rounds: 0, fix_verdicts: 1, started_at: now - DAY - 3600 }),
  outcome({ issue: 2, ci_rounds: 3, fix_verdicts: 0, started_at: now - DAY - 7200 }),
  outcome({ issue: 3, tier: 'top', route: 'claude / opus / medium', ci_rounds: 1, fix_verdicts: 2 }),
  outcome({ issue: 4, tier: null, route: 'claude / opus / medium' }),
  outcome({ issue: 5, tier: 'hard', closed_at: now - 20 * DAY, started_at: now - 21 * DAY }),
]

const week = outcomeLines(closed, 7, now)
assert.equal(week.closed, 4)
assert.deepEqual(week.lines.map((line) => [line.tier, line.route, line.closed]), [
  ['normal', 'codex / gpt / high', 2], ['top', 'claude / opus / medium', 1], ['no tier', 'claude / opus / medium', 1],
])
assert.deepEqual(week.lines[0], { tier: 'normal', route: 'codex / gpt / high', closed: 2, ci: '1.5', fixes: '0.5', time: '2h' })
assert.deepEqual([week.lines[1].ci, week.lines[1].fixes, week.lines[1].time], ['1', '2', '24h'])

const month = outcomeLines(closed, 30, now)
assert.equal(month.closed, 5)
assert.deepEqual(month.lines.map((line) => line.tier), ['normal', 'hard', 'top', 'no tier'])

const loaded = apply(emptyStore, 'outcomes', 'team/project', { outcomes: closed })
assert.deepEqual(loaded.outcomes['team/project'], closed)
assert.equal(apply(emptyStore, 'outcomes', 'team/project', { nothing: [] }).outcomes['team/project'], undefined)
