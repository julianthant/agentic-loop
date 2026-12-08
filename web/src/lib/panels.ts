import { isMerged, isOpen, type Row } from './model.ts'

export type LoopAction = { repository: string; issue: number; role: string; kind: string; state: string; tier?: string; account?: string }
export type OverThreshold = { agent: string; account: string; reason: string }
type Backstop = { repository: string; issue: number; tier: string; condition: string; reason: string }
export type LoopResult = {
  checked_at: number; next_check_at: number; actions: LoopAction[]; hosts_down: string[]; paused?: boolean
  over_threshold?: OverThreshold[]; decisions?: Backstop[]
}
export type SessionEvent = { id: number; at: number; repository: string; issue: number; role: string; kind: string; route: string | null; account: string | null; dispatch?: string | null; text?: string | null }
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
export type Mail = {
  message_id: string; kind: string; sender: string; subject: string; body: string
  received_at: number; forward_id: string | null; answer: string | null
}
export type CustodyEntry = { issue: number; since: number }
export type CustodyResource = { resource: string; host: string | null; retired: boolean; holder: CustodyEntry | null; queue: CustodyEntry[] }
export type Status = { next_poll_at?: Record<string, number | null> }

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

const landingFlag = (row: Row, flag: Backstop) => flag.condition === 'landing-round' || !!row.round?.state.startsWith('landing')

const humanWait = /\b(?:operator|orchestrator|approval|approved?|approves|ruling|permission)\b/i
const issueWait = /^Waiting on:\s*(?:issue|ticket):\s*/i
const issueRef = /^(?:https:\/\/github\.com\/([\w.-]+\/[\w.-]+)\/issues\/|(?:([\w.-]+\/[\w.-]+)?#)?)([1-9]\d*)\b/i
const nextRef = /^(?:\s*[,/]\s*(?:and\s+)?|\s+(?:and\s+)?)(?:(?:issue|ticket):\s*)?/i
const custodyOnly = /^Waiting on:\s*(?:custody|(?:the )?(?:copy|timing) (?:turn|window))(?:\s+(?:for|on)\s+[^.!?;,]*)?\.?$/i
const custodyTurn = /^\s*The (?:copy|timing|custody)[\w ]*? waits? for (?:its|their|the) (?:turn|window)\.?\s*$/i

const unreadRef = /[\d#]|:\/\/|\b(?:issue|ticket)\s*:|\b(?:operator|orchestrator)\b/i

function issueWaits(row: Row, rows: Row[], repo: string, otherProjects: Record<string, Row[]>) {
  const reason = row.round?.blocked?.trim() ?? ''
  if (row.round?.state !== 'coding' || !issueWait.test(reason)) return null
  let detail = reason.replace(issueWait, '').replaceAll('`', '')
  let hasOpen = false
  let match = issueRef.exec(detail)
  while (match) {
    const project = (match[1] ?? match[2] ?? repo).toLowerCase()
    const number = Number(match[3])
    const issue = (project === repo.toLowerCase() ? rows
      : Object.entries(otherProjects).find(([key]) => key.toLowerCase() === project)?.[1])?.find((r) => r.number === number)
    const linked = row.blocked_by?.find((r) =>
      r.number === number && (r.repository?.nameWithOwner ?? repo).toLowerCase() === project)
    const state = issue?.state ?? linked?.state.toLowerCase()
    if (state !== 'open' && state !== 'closed') return null
    hasOpen ||= state === 'open'
    detail = detail.slice(match[0].length)
    const rest = detail.replace(nextRef, '')
    match = nextRef.test(detail) ? issueRef.exec(rest) : null
    if (match) detail = rest
  }
  if (unreadRef.test(detail) || humanWait.test(detail)) return null
  return { open: hasOpen, tail: detail.replace(/^\s*\.\s*/, '') }
}

const textWait = (row: Row, rows: Row[], repo: string, otherProjects: Record<string, Row[]>) => {
  const blocked = row.round?.blocked?.trim()
  if (!blocked) return null
  const dependency = issueWaits(row, rows, repo, otherProjects)
  const custody = dependency ? custodyTurn.test(dependency.tail) : !humanWait.test(blocked) && custodyOnly.test(blocked)
  return custody || dependency?.open ? blocked : null
}

const waitReason = (row: Row, rows: Row[], resources: CustodyResource[], repo: string, otherProjects: Record<string, Row[]>) => {
  const text = textWait(row, rows, repo, otherProjects)
  if (text) return text
  const resource = resources.find((r) => r.queue.some((entry) => entry.issue === row.number))
  return resource ? `Waiting for ${resource.resource}` : null
}

export const waitingItems = (rows: Row[], resources: CustodyResource[] = [], repo = '', otherProjects: Record<string, Row[]> = {}) =>
  rows.filter((row) => isOpen(row) && !isMerged(row)).flatMap((row) => {
    const step = waitReason(row, rows, resources, repo, otherProjects)
    return step ? [{ row, key: `${row.number}:wait`, step }] : []
  })

export const decisions = (rows: Row[], flags: Backstop[] = [], resources: CustodyResource[] = [], repo = '',
  otherProjects: Record<string, Row[]> = {}) =>
  rows.filter(isOpen).flatMap((row) => {
    const item = (key: string, kind: string, text?: string | null) => ({ row, key: `${row.number}:${key}`, step: text?.trim() || kind })
    const operatorHold = !isMerged(row) && row.card?.stage?.name === 'Needs you' && !row.waiting?.question_hold
    const blocked = row.round?.blocked?.trim()
    const wait = isMerged(row) ? null : waitReason(row, rows, resources, repo, otherProjects)
    const activeFlags = flags.filter((flag) => flag.issue === row.number && !(wait && flag.condition === 'ci-round' &&
      flag.reason === wait))
    const operatorWait = !isMerged(row) && !operatorHold && !textWait(row, rows, repo, otherProjects) && blocked && humanWait.test(blocked) &&
      /^Waiting on:/i.test(blocked) && !activeFlags.some((flag) => flag.reason === blocked)
    return [
      ...(row.waiting?.questions ?? []).map((q) => item(q.id, 'Unanswered question', q.text)),
      ...(operatorHold ? [item('hold', 'Operator hold')] : []),
      ...(operatorWait ? [item('operator', blocked)] : []),
      ...activeFlags.map((flag) =>
        item(`${flag.tier}:${flag.condition}`, landingFlag(row, flag) ? 'Merge needs a person' : 'Loop flag', flag.reason)),
    ]
  })
export const mailDecisions = (mail: Mail[] | null) => (mail ?? []).filter((m) => m.answer == null)

export const loopMeta = (loop: LoopState | null, now: number) =>
  loop?.result ? `${loop.result.paused ? 'Paused' : 'Running'} · checked ${ago(loop.result.checked_at, now)}` : undefined

const EVENT_WORDS: Record<string, string> = {
  started: 'started', ended: 'ended', restarted: 'restarted', rerouted: 'rerouted', handed_off: 'handed off',
  switched_account: 'switched account', moved: 'moved', released: 'released', reviewer_started: 'reviewer started',
  verdict_posted: 'verdict', worker_exited: 'worker exited',
}
export const FEED_LIMIT = 100

export function mergeEvents(current: SessionEvent[], incoming: SessionEvent[]) {
  const seen = new Set<number>()
  return [...incoming, ...current]
    .filter((e) => e.kind in EVENT_WORDS && !seen.has(e.id) && !!seen.add(e.id))
    .sort((x, y) => y.id - x.id)
    .slice(0, FEED_LIMIT)
}

export const eventLine = (e: SessionEvent, repo: string | undefined) => ({
  key: e.id,
  at: e.at,
  href: `https://github.com/${e.repository}/issues/${e.issue}`,
  label: e.repository === repo ? `#${e.issue}` : `${e.repository}#${e.issue}`,
  kind: EVENT_WORDS[e.kind] ?? e.kind,
  detail: [e.role, e.route, e.account].filter((x): x is string => !!x).join(' · '),
})

export const loopNotes = (result: LoopResult) =>
  result.hosts_down.length ? [`Hosts down: ${result.hosts_down.join(', ')}`] : []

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
    const named = (entry: CustodyEntry) => ({ issue: entry.issue, title: rows.find((row) => row.number === entry.issue)?.title ?? null })
    return {
      resource: r.resource, host: r.host, retired: r.retired,
      holder: r.holder && { ...named(r.holder), held: span(now - r.holder.since), over: now - r.holder.since > HOLD_LIMIT },
      queue: r.queue.map(named),
    }
  })
