import { awaitsOperator, isMerged, isOpen, type Row } from './model.ts'

export type LoopAction = { repository: string; issue: number; role: string; kind: string; state: string; tier?: string; account?: string }
export type OverThreshold = { agent: string; account: string; reason: string }
export type LoopFlag = { repository: string; issue: number; reason: string; role?: string }
export type LoopResult = {
  checked_at: number; next_check_at: number; actions: LoopAction[]; hosts_down: string[]; paused?: boolean
  handoffs_needed?: number
  over_threshold?: OverThreshold[]; decisions?: LoopFlag[]; uncertain_replacements?: LoopFlag[]
}
export type Check = { request_id: number; pending: boolean; result: { checked_at: number } | null }
export type LoopState = Omit<Check, 'result'> & { result: LoopResult | null; orchestrator_status?: string }
export type Window = { name: string; used_percent: number; resets_at: number | null }
export type Usage = {
  key: { host: string; agent: string; account: string }; available: boolean; reason: string | null
  windows: Window[]; observed_at: number | null; quota_until: number | null
}
export type AccountsState = { last_checked_at: number | null; usage: Usage[] }
export type Run = { id: number; name: string; head_branch: string; status: string; conclusion: string | null; event: string; html_url?: string; created_at: string }
export type ProjectInfo = { repository: string; staging_branch?: string | null; production_branch?: string | null }
export type CustodyEntry = { issue: number; since: number } | { issue: null; owner: 'operator'; reason: string; since: number }
export type CustodyResource = { resource: string; host: string | null; retired: boolean; holder: CustodyEntry | null; queue: CustodyEntry[] }
export type SampleMeta = { last_good_at?: number | null; age_seconds?: number | null; stale?: boolean; error?: string | null }
export type Status = { next_poll_at?: Record<string, number | null>; sources?: Record<string, Record<string, SampleMeta>> }

export const LOOP_DOWN_AFTER = 120
const RED = new Set(['failure', 'timed_out', 'startup_failure'])

export function span(seconds: number) {
  const s = Math.max(0, Math.round(seconds))
  return s < 90 ? `${s}s` : s < 5400 ? `${Math.round(s / 60)}m` : s < 172800 ? `${Math.round(s / 3600)}h` : `${Math.round(s / 86400)}d`
}
export const ago = (at: number | null | undefined, now: number) => (at == null ? 'never' : `${span(now - at)} ago`)
export const until = (at: number | null | undefined, now: number) => (at == null ? '—' : at <= now ? 'due' : `in ${span(at - now)}`)

export function loopHealth(loop: LoopState | null, now: number): { up: boolean; why: string } {
  const at = loop?.result?.checked_at
  if (at == null) return { up: false, why: 'No check has run yet' }
  return now - at > LOOP_DOWN_AFTER ? { up: false, why: `Last check ${ago(at, now)}` } : { up: true, why: `Last check ${ago(at, now)}` }
}

export function resetOf(usage: Usage, now: number) {
  const times = [usage.quota_until, ...usage.windows.filter((w) => w.used_percent >= 100).map((w) => w.resets_at)]
  const open = times.filter((t): t is number => t != null && t > now)
  return open.length ? Math.max(...open) : null
}


export function redRuns(runs: Run[], info: ProjectInfo | undefined) {
  const branches = [info?.staging_branch, info?.production_branch].filter((b): b is string => !!b)
  return branches.flatMap((branch) => {
    const done = runs
      .filter((r) => r.head_branch === branch && r.event !== 'pull_request' && r.status === 'completed' && r.conclusion !== 'cancelled' && r.conclusion !== 'skipped')
      .sort((a, b) => Date.parse(b.created_at) - Date.parse(a.created_at))[0]
    return done && done.conclusion && RED.has(done.conclusion) ? [{ branch, run: done }] : []
  })
}

export type IssueRef = { repository: string | null; number: number }

export function refState({ repository, number }: IssueRef, row: Row, rows: Row[], repo: string, otherProjects: Record<string, Row[]>) {
  const project = (repository ?? repo).toLowerCase()
  const issue = (project === repo.toLowerCase() ? rows
    : Object.entries(otherProjects).find(([key]) => key.toLowerCase() === project)?.[1])?.find((r) => r.number === number)
  const linked = row.blocked_by?.find((r) =>
    r.number === number && (r.repository?.nameWithOwner ?? repo).toLowerCase() === project)
  return issue?.state ?? linked?.state.toLowerCase()
}

export function parkedReason(row: Row, rows: Row[], resources: CustodyResource[], repo: string, otherProjects: Record<string, Row[]>) {
  const round = row.round
  if (!round || !isOpen(row) || isMerged(row) || awaitsOperator(row)) return null
  const resource = resources.find((r) => r.queue.some((entry) => entry.issue === row.number))
  const queued = resource ? `Queued for ${resource.resource}, #${resource.queue.findIndex((entry) => entry.issue === row.number) + 1}` : null
  if (row.leases.length) return queued
  const waitsOnOpen = round.waits_on?.some((ref) => refState(ref, row, rows, repo, otherProjects) === 'open')
  const blocked = round.blocked?.trim()
  if (blocked && (round.needs_person || waitsOnOpen)) return blocked
  return queued
}

export const loopNotes = (result: LoopResult) => [
  ...(result.paused ? ['Loop paused'] : []),
  ...(result.hosts_down.length ? [`Hosts down: ${result.hosts_down.join(', ')}`] : []),
]

export function loopTrouble(loop: LoopState | null, error: string | undefined, now: number) {
  const notes = error ? ['Loop status could not load'] : []
  if (!loop) return notes
  const health = loopHealth(loop, now)
  if (!health.up) notes.push(`Loop down · ${health.why}`)
  if (loop.result) notes.push(...loopNotes(loop.result))
  if (loop.orchestrator_status && loop.orchestrator_status !== 'registered') notes.push('No orchestrator registered')
  return notes
}

export const sampleMeta = (body: unknown): SampleMeta => {
  const { last_good_at, age_seconds, stale, error } = (body ?? {}) as SampleMeta
  return { last_good_at, age_seconds, stale, error }
}

const SAMPLED = { issues: 'Issues', milestones: 'Milestones', runs: 'CI results' } as const

export function clock(at: number, now: number) {
  const [when, today] = [new Date(at * 1000), new Date(now * 1000)]
  const time = when.toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' })
  return when.toDateString() === today.toDateString() ? time : `${when.toLocaleDateString([], { month: 'short', day: 'numeric' })}, ${time}`
}

export const staleSources = (samples: Record<string, SampleMeta> | undefined, status: Status | null, repo: string) =>
  Object.entries(SAMPLED).flatMap(([name, label]) => {
    const meta = status?.sources?.[repo]?.[name] ?? samples?.[name]
    return meta && (meta.stale || meta.error) ? [{ name, label, meta }] : []
  })

const readable = (error: string | null | undefined, now: number) =>
  error?.replace(/\b(\w+_at)=(\d{9,11})(?:\.\d+)?/g, (_, name: string, at: string) => `${name.replace('_', ' ')} ${clock(Number(at), now)}`)

export const staleNotes = (samples: Record<string, SampleMeta> | undefined, status: Status | null, repo: string, now: number) =>
  staleSources(samples, status, repo).map(({ label, meta }) => {
    const age = meta.last_good_at != null ? `last read ${ago(meta.last_good_at, now)}`
      : meta.age_seconds != null ? `${span(meta.age_seconds)} old` : 'never read'
    return [`${label} ${meta.stale ? 'stale' : 'error'}`, age, readable(meta.error, now)].filter(Boolean).join(' · ')
  })

export const liveLabel = (live: boolean, stale: string[]) =>
  !live ? { healthy: false, label: 'Reconnecting…' } : stale.length ? { healthy: false, label: 'Stale data' } : { healthy: true, label: 'Live' }

export function withSignals(rows: Row[], result: LoopResult | null | undefined, repo: string): Row[] {
  const signals = new Map<number, string[]>()
  const mark = (flags: LoopFlag[] | undefined, text: (flag: LoopFlag) => string) => {
    for (const flag of flags ?? []) {
      if (flag.repository.toLowerCase() !== repo.toLowerCase()) continue
      const list = signals.get(flag.issue) ?? []
      if (!list.includes(text(flag))) signals.set(flag.issue, [...list, text(flag)])
    }
  }
  mark(result?.decisions, (flag) => `Loop decision: ${flag.reason}`)
  mark(result?.uncertain_replacements, (flag) => `Uncertain replacement (${flag.role}): ${flag.reason}`)
  mark(result?.actions.filter(({ kind, state }) => (kind === 'handoff' || kind === 'move') && state.startsWith('failed'))
    .map(({ repository, issue, role }) => ({ repository, issue, role, reason: 'check the worker and the loop log before retrying' })),
    (flag) => `Handoff failed (${flag.role}): ${flag.reason}`)
  return signals.size ? rows.map((row) => (signals.has(row.number) ? { ...row, signals: signals.get(row.number) } : row)) : rows
}

export const thresholds = (result: LoopResult | null | undefined) =>
  (result?.over_threshold ?? []).map((over) => ({
    ...over, moves: result!.actions.filter((a) => a.kind === 'move' && a.account === over.account),
  }))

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

export const HOLD_LIMIT = 2 * 3600

export const custodyLines = (resources: CustodyResource[] | undefined, rows: Row[], now: number) =>
  (resources ?? []).map((r) => {
    const named = (entry: CustodyEntry) => entry.issue === null
      ? { issue: null, owner: entry.owner, reason: entry.reason }
      : { issue: entry.issue, title: rows.find((row) => row.number === entry.issue)?.title ?? null }
    return {
      resource: r.resource, host: r.host, retired: r.retired,
      holder: r.holder && { ...named(r.holder), held: span(now - r.holder.since), over: now - r.holder.since > HOLD_LIMIT },
      queue: r.queue.map(named),
    }
  })

export function custodyView<L extends { holder: unknown; queue: unknown[] }>(lines: L[]) {
  const busy = lines.filter((line) => line.holder || line.queue.length)
  return { busy, free: lines.filter((line) => !busy.includes(line)), idle: busy.length === 0 }
}
