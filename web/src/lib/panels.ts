// Data-to-view functions for the loop, accounts, decisions and red-CI panels.
import type { Row } from './model.ts'

export type LoopAction = { repository: string; issue: number; role: string; kind: string; state: string; tier?: string; account?: string }
export type OverThreshold = { agent: string; account: string; reason: string }
type Backstop = { repository: string; issue: number; tier: string; condition: string; reason: string }
export type LoopResult = {
  checked_at: number; next_check_at: number; actions: LoopAction[]; hosts_down: string[]; paused?: boolean
  over_threshold?: OverThreshold[]; decisions?: Backstop[]
}
export type Check = { request_id: number; pending: boolean; result: { checked_at: number } | null }
export type LoopState = Omit<Check, 'result'> & { result: LoopResult | null }
export type Window = { name: string; used_percent: number; resets_at: number | null }
export type Usage = {
  key: { host: string; agent: string; account: string }; available: boolean; reason: string | null
  windows: Window[]; observed_at: number | null; quota_until: number | null
}
export type AccountsState = { last_checked_at: number | null; usage: Usage[] }
export type Run = { id: number; name: string; head_branch: string; status: string; conclusion: string | null; event: string; html_url?: string; created_at: string }
export type ProjectInfo = { repository: string; staging_branch?: string | null; production_branch?: string | null }
// One mail item the loop forwarded to the orchestrator: a question or a failed final report.
export type Mail = {
  message_id: string; kind: string; sender: string; subject: string; body: string
  received_at: number; forward_id: string | null; answer: string | null
}
export type Status = { next_poll_at?: Record<string, number | null> }

export const LOOP_DOWN_AFTER = 120 // seconds without a check, the same limit tracking uses to reopen the loop tab
const RED = new Set(['failure', 'timed_out', 'startup_failure'])

export function span(seconds: number) {
  const s = Math.max(0, Math.round(seconds))
  return s < 90 ? `${s}s` : s < 5400 ? `${Math.round(s / 60)}m` : s < 172800 ? `${Math.round(s / 3600)}h` : `${Math.round(s / 86400)}d`
}
export const ago = (at: number | null | undefined, now: number) => (at == null ? 'never' : `${span(now - at)} ago`)
// A countdown past its target reads "due" until the next check lands.
export const until = (at: number | null | undefined, now: number) => (at == null ? '—' : at <= now ? 'due' : `in ${span(at - now)}`)

export function loopHealth(loop: LoopState | null, now: number): { up: boolean; why: string } {
  const at = loop?.result?.checked_at
  if (at == null) return { up: false, why: 'No check has run yet' }
  return now - at > LOOP_DOWN_AFTER ? { up: false, why: `Last check ${ago(at, now)}` } : { up: true, why: `Last check ${ago(at, now)}` }
}

// The nearest reset among the windows that block the account, or null.
export function resetOf(usage: Usage, now: number) {
  const times = [usage.quota_until, ...usage.windows.filter((w) => w.used_percent >= 100).map((w) => w.resets_at)]
  const open = times.filter((t): t is number => t != null && t > now)
  return open.length ? Math.max(...open) : null
}


// Staging and production are red while the newest finished run on the branch failed; a later green run clears it.
export function redRuns(runs: Run[], info: ProjectInfo | undefined) {
  const branches = [info?.staging_branch, info?.production_branch].filter((b): b is string => !!b)
  return branches.flatMap((branch) => {
    const done = runs
      .filter((r) => r.head_branch === branch && r.event !== 'pull_request' && r.status === 'completed' && r.conclusion !== 'cancelled' && r.conclusion !== 'skipped')
      .sort((a, b) => Date.parse(b.created_at) - Date.parse(a.created_at))[0]
    return done && done.conclusion && RED.has(done.conclusion) ? [{ branch, run: done }] : []
  })
}

export const decisions = (rows: Row[], flags: Backstop[] = []) =>
  rows.filter((row) => row.state === 'open').flatMap((row) => [
    ...(row.card?.stage?.name === 'Needs you' ? [{ row, step: row.card?.step?.text ?? null, key: `${row.number}:card` }] : []),
    ...flags.filter((flag) => flag.issue === row.number).map((flag) => ({
      row, step: flag.reason, key: `${row.number}:${flag.tier}:${flag.condition}`,
    })),
  ])
// Forwarded mail waits on a decision until the orchestrator answers it; the loop then relays the answer.
export const mailDecisions = (mail: Mail[] | null) => (mail ?? []).filter((m) => m.answer == null)

// Accounts over their one-session threshold, each with the sessions the loop is moving off it.
export const thresholds = (result: LoopResult | null | undefined) =>
  (result?.over_threshold ?? []).map((over) => ({
    ...over, moves: result!.actions.filter((a) => a.kind === 'move' && a.account === over.account),
  }))

// Per-account usage is its fullest window; an agent shows its least-used available account and that account's next reset.
export const usedOf = (u: Usage) => Math.max(0, ...u.windows.map((w) => w.used_percent))
export function byAgent(usage: Usage[], now: number) {
  const agents = new Map<string, Usage[]>()
  for (const u of usage) agents.set(u.key.agent, [...(agents.get(u.key.agent) ?? []), u])
  return [...agents].map(([agent, accounts]) => {
    const sorted = [...accounts].sort((a, b) => usedOf(a) - usedOf(b))
    const best = sorted.find((u) => u.available) ?? sorted[0]
    const resets = best.windows.map((w) => w.resets_at).filter((t): t is number => t != null && t > now)
    return { agent, accounts: sorted, used: usedOf(best), reset: resets.length ? Math.min(...resets) : null }
  }).sort((a, b) => b.used - a.used)
}
