import assert from 'node:assert/strict'
import { editAccounts, planGroups, planLimits, setPlanLimit, baseline, handoffGroups, handoffPlan, payload, projectGroup, type Settings } from './worker-settings.ts'

const view: Settings = {
  revision: 'r', writable: true, operator_required: false, agents: { codex: ['seat'] }, plans: {}, baseline: { seat: 5 }, projects: { app: null }, active: { app: 5 }, project_handoffs: [],
  accounts: { seat: { enabled: true, sessions: 2 } }, handoffs: ['1', '3'],
  workers: [1, 2, 3, 4, 5].map((issue) => ({
    account: 'seat', movable: true, can_defer: true, id: String(issue), issue, repository: 'app', role: 'coder', family: null, route: 'agent/model/effort',
  })),
}
assert.equal(handoffGroups(view, 'seat')[0].count, 3)
assert.equal(payload(view), null)
assert.deepEqual(payload({ ...view, handoffs: ['1', '3', '5'] })?.handoffs, ['1', '3', '5'])
assert.equal(payload({ ...view, handoffs: ['1', '2', '3', '5'] }), null)
assert.deepEqual(payload(baseline(view)), { revision: 'r', accounts: { seat: { enabled: true, sessions: 5 } }, projects: { app: null }, handoffs: [], project_handoffs: [] })
const split = { ...view, accounts: { seat: { enabled: true, sessions: { a: 2, b: 1 } } },
  workers: view.workers.map((row) => ({ ...row, family: row.issue > 3 ? 'b' : 'a' })) }
assert.equal(payload(split), null)
assert.deepEqual(payload({ ...split, handoffs: ['1', '4'] })?.handoffs, ['1', '4'])
assert.equal(handoffGroups({ ...view, accounts: { seat: { enabled: false, sessions: 5 } } }, 'seat')[0].count, 5)

const fixed = { ...view, workers: view.workers.map((w) => ({ ...w, movable: w.issue > 2 })) }
assert.deepEqual(handoffGroups(fixed, 'seat')[0].group.map((w) => w.issue), [3, 4, 5])
assert.equal(payload({ ...fixed, handoffs: ['1', '2', '3'] }), null)

const reduction = { ...view, projects: { app: 2 }, handoffs: [] }
assert.equal(projectGroup(reduction, 'app').count, 3)
assert.equal(payload({ ...reduction, project_handoffs: ['1', '2'] }), null)
const three = { ...reduction, project_handoffs: ['1', '3', '5'] }
assert.deepEqual(payload(three)?.handoffs, [])
assert.deepEqual(payload(three)?.project_handoffs, ['1', '3', '5'])
assert.equal(projectGroup({ ...view, projects: { app: 0 } }, 'app').count, 5)
assert.equal(payload({ ...three, project_handoffs: ['1', '3', '5', '2'] }), null)

assert.equal(handoffPlan(baseline(view)).review, false)
assert.equal(handoffPlan(view).review, true)
assert.equal(handoffPlan(reduction).projectsReady, false)
assert.equal(handoffPlan(three).projectsReady, true)
assert.deepEqual(handoffPlan(three).accounts, [])
assert.equal(handoffPlan({ ...three, accounts: { seat: { enabled: false, sessions: 5 } } }).accounts[0].count, 2)
assert.equal(handoffPlan({ ...reduction, workers: [] }).projects[0].remaining, 3)

const roster: Settings = {
  ...view, agents: { codex: ['seat', 'second', 'other', 'legacy'], claude: ['another'] },
  plans: { seat: 'Plus', second: 'Plus', other: 'Pro', another: 'Plus' },
  accounts: { ...view.accounts, second: { enabled: false, sessions: 3 }, other: { enabled: true, sessions: 4 },
    legacy: { enabled: true, sessions: 6 }, another: { enabled: true, sessions: 1 } },
}
const groups = planGroups(roster, 'codex')
assert.deepEqual(groups, [['Plus', ['seat', 'second']], ['Pro', ['other']], ['', ['legacy']]])
const members = groups[0][1]
assert.deepEqual(planLimits(roster, members), [{ family: '', value: null }])
const limited = setPlanLimit(roster, members, '', 2)
assert.deepEqual(planLimits(limited, members), [{ family: '', value: 2 }])
assert.equal(limited.accounts.second.enabled, false)
assert.equal(limited.accounts.another.sessions, 1)
assert.equal(limited.accounts.other.sessions, 4)
assert.deepEqual(limited.handoffs, [])
assert.equal(payload(limited), null)
assert.equal(handoffPlan(limited).accounts[0].count, 3)
const individual = editAccounts(limited, ['second'], entry => ({ ...entry, sessions: 5 }))
assert.equal(individual.accounts.seat.sessions, 2)
assert.equal(individual.accounts.second.sessions, 5)
assert.deepEqual(setPlanLimit(split, ['seat'], 'b', 0).accounts.seat.sessions, { a: 2, b: 0 })
assert.deepEqual(setPlanLimit(split, ['seat'], 'unknown', 2).accounts.seat.sessions, { a: 2, b: 1 })
