import assert from 'node:assert/strict'
import { healthView, type SystemHealth } from './system-health.ts'

const row = (name: string, status: SystemHealth['status'] = 'healthy', recovery: string | null = null) => ({ name, status, detail: `${name} detail`, recovery })
const report = (checks: SystemHealth['checks']): SystemHealth => ({ scope: 'fleet', status: 'healthy', roadmap_only: false, checks, projects: [] })

const calm = healthView(report([row('Roadmap'), row('GitHub'), row('Code')]))
assert.deepEqual(calm.attention, [], 'a healthy fleet has nothing to call out')
assert.deepEqual(calm.healthy, ['Roadmap', 'GitHub', 'Code'], 'healthy checks collapse to their names')
assert.equal(calm.summary, 'All 3 checks healthy')

const mixed = healthView(report([row('Roadmap'), row('Lease expired', 'degraded', 'Restart it'), row('GitHub'), row('Databases', 'critical'), row('Workers', 'degraded')]))
assert.deepEqual(mixed.attention.map((r) => r.name), ['Databases', 'Lease expired', 'Workers'], 'critical first, then degraded, in report order')
assert.equal(mixed.attention[1].recovery, 'Restart it', 'a problem keeps its detail and recovery')
assert.deepEqual(mixed.healthy, ['Roadmap', 'GitHub'])
assert.equal(mixed.summary, '2 of 5 checks healthy')
console.log('system health ok')
