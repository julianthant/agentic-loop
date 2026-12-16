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

export type ChipState = 'pass' | 'red' | 'running' | 'breaker' | 'unavailable'
const CHIP_WORD: Record<ChipState, string> = { pass: 'Pass', red: 'Red', running: 'Running', breaker: 'Breaker', unavailable: 'Unavailable' }

export function chipOf(health: ReturnType<typeof healthOf>, error?: string) {
  if (error && !health) return { state: 'unavailable' as const, word: CHIP_WORD.unavailable, sha: null, when: null, detail: `Could not load development health. ${error}`, red: null, tickets: [] as number[] }
  if (!health) return null
  const state: ChipState = health.breaker ? 'breaker' : health.state === 'running' ? 'running' : health.state === 'fail' ? 'red' : health.state === 'pass' ? 'pass' : 'unavailable'
  const detail = health.breaker ? `Breaker: ${health.breaker}`
    : state === 'unavailable' ? health.reason ?? 'The full suite has not run'
    : state === 'red' ? `${health.red} red ${health.red === 1 ? 'file' : 'files'}`
    : state === 'running' ? 'The full suite is running'
    : 'The full suite passed'
  return { state, word: CHIP_WORD[state], sha: health.sha, when: health.when, detail, red: health.red, tickets: health.tickets }
}
