import assert from 'node:assert/strict'
import { healthView, parseHealth, type SystemHealth } from './system-health.ts'

type Row = SystemHealth['checks'][number]
const row = (name: string, group: string, status: SystemHealth['status'] = 'healthy', recovery: string | null = null): Row =>
  ({ name, group, status, detail: `${name} detail`, recovery })
const report = (checks: Row[], alerts: Row[] = []): SystemHealth =>
  ({ scope: 'fleet', status: 'healthy', roadmap_only: false, checks, alerts, projects: [] })

const all = [row('Roadmap', 'Service'), row('Databases', 'Service'), row('Fleet loop', 'Loop'), row('Workers', 'Loop'),
  row('GitHub REST', 'GitHub'), row('Accounts', 'Accounts')]
const calm = healthView(report(all, [row('Stuck tickets', 'Tickets', 'degraded', 'Review them')]))
assert.equal(calm.summary, '4 of 4 healthy', 'the popover leads with healthy groups, not checks')
assert.deepEqual(calm.groups.map((g) => [g.name, g.status, g.failing.length]),
  [['Service', 'healthy', 0], ['Loop', 'healthy', 0], ['GitHub', 'healthy', 0], ['Accounts', 'healthy', 0]], 'groups keep a fixed order')
assert.ok(!JSON.stringify(calm).includes('Stuck tickets'), 'ticket alerts are not part of Fleet health')

const down = healthView(report([...all.slice(0, 4), row('GitHub REST', 'GitHub', 'degraded', 'Wait for the reset'), row('GitHub', 'GitHub'),
  row('Accounts', 'Accounts'), row('Roadmap servers', 'Service', 'critical', 'Inspect ps')]))
assert.equal(down.summary, '2 of 4 healthy')
assert.deepEqual(down.groups.map((g) => g.status), ['critical', 'healthy', 'degraded', 'healthy'], 'a group is as bad as its worst check')
assert.deepEqual(down.groups[2].failing.map((c) => [c.name, c.recovery]), [['GitHub REST', 'Wait for the reset']], 'an unhealthy group names the failing check and what to do')
assert.equal(down.groups[0].count, 3)

const legacy = healthView({ ...report([]), checks: [{ name: 'Roadmap', status: 'healthy', detail: 'Running', recovery: null }] })
assert.deepEqual(legacy.groups.map((g) => g.name), ['Service'], 'a check with no group counts as Service')

assert.equal(parseHealth({ ...report(all), alerts: [row('Lease expired', 'Tickets', 'degraded', 'Verify')] }).status, 'healthy', 'alerts do not raise the status')
console.log('system health ok')
