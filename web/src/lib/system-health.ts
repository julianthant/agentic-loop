export type Severity = 'healthy' | 'degraded' | 'critical'
export type SystemHealth = {
  scope: 'fleet'
  status: Severity
  roadmap_only: boolean
  checks: { name: string; group?: string; status: Severity; detail: string; recovery: string | null }[]
  alerts?: { name: string; group?: string; status: Severity; detail: string; recovery: string | null }[]
  projects: { repository: string; mode: string; selected: number }[]
}

const levels = ['healthy', 'degraded', 'critical']
export function parseHealth(report: SystemHealth): SystemHealth {
  if (report?.scope !== 'fleet' || typeof report.roadmap_only !== 'boolean' ||
    !Array.isArray(report.projects) || !report.projects.every((item) => typeof item?.repository === 'string' &&
      ['running', 'paused', 'stopped'].includes(item.mode) && Number.isInteger(item.selected)) ||
    !Array.isArray(report.checks) || !report.checks.length ||
    !report.checks.every((row) => typeof row?.name === 'string' && typeof row.detail === 'string' &&
      levels.includes(row.status) && (row.recovery === null || typeof row.recovery === 'string')) ||
    levels.indexOf(report.status) !== Math.max(...report.checks.map((row) => levels.indexOf(row.status)))) {
    throw new Error('Invalid health report')
  }
  return report
}

const GROUPS = ['Service', 'Loop', 'GitHub', 'Accounts']

export function healthView(report: SystemHealth) {
  const byGroup = new Map<string, SystemHealth['checks']>()
  for (const row of report.checks) {
    const name = row.group ?? 'Service'
    byGroup.set(name, [...(byGroup.get(name) ?? []), row])
  }
  const order = (name: string) => (GROUPS.includes(name) ? GROUPS.indexOf(name) : GROUPS.length)
  const groups = [...byGroup].sort(([a], [b]) => order(a) - order(b)).map(([name, rows]) => ({
    name, count: rows.length,
    status: levels[Math.max(...rows.map((row) => levels.indexOf(row.status)))] as Severity,
    failing: rows.filter((row) => row.status !== 'healthy').sort((a, b) => levels.indexOf(b.status) - levels.indexOf(a.status)),
  }))
  const healthy = groups.filter((group) => group.status === 'healthy').length
  return { groups, summary: `${healthy} of ${groups.length} healthy` }
}
