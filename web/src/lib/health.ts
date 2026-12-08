import { ago } from './panels.ts'

export type SuiteRun = {
  sha: string; started_at: number; duration: number; outcome: 'pass' | 'fail' | 'not run'; reason: string | null
  red: { path: string; error: string }[]
}
type Pending = { sha: string; started_at: number }
type Breaker = { reason: string }
export type RunnerReport = { pending: Pending | null; run: SuiteRun | null; tickets: number[]; breaker: Breaker | null }
type RunnerState = { pending: Pending | null; last_sha: string | null; tickets?: number[]; breaker?: Breaker | null }

export async function readRunner(get: (path: string) => Promise<unknown>, repo: string): Promise<RunnerReport> {
  const route = `runner?repo=${encodeURIComponent(repo)}`
  const state = (await get(`${route}&state=1`)) as RunnerState
  const run = state.last_sha ? ((await get(`${route}&sha=${state.last_sha}`)) as { runs: SuiteRun[] }).runs[0] ?? null : null
  return { pending: state.pending, run, tickets: state.tickets ?? [], breaker: state.breaker ?? null }
}

export function healthOf(report: RunnerReport | undefined, now: number) {
  if (!report || (!report.pending && !report.run && !report.breaker)) return null
  const { pending, run } = report
  const done = pending ? null : run
  const failed = done?.outcome === 'fail'
  return {
    state: pending ? 'running' as const : done?.outcome ?? null,
    sha: (pending ?? run)?.sha ?? null,
    when: pending ? `started ${ago(pending.started_at, now)}` : done ? `finished ${ago(done.started_at + done.duration, now)}` : null,
    reason: done?.outcome === 'not run' ? done.reason : null,
    red: failed ? done.red.length : null,
    tickets: failed ? report.tickets : [],
    breaker: report.breaker?.reason ?? null,
  }
}
