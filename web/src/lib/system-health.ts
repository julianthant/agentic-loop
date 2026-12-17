export type Severity = 'healthy' | 'degraded' | 'critical'
export type SystemHealth = {
  scope: 'fleet'
  status: Severity
  roadmap_only: boolean
  checks: { name: string; status: Severity; detail: string; recovery: string | null }[]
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
